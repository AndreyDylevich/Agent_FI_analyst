"""Сегменты, операционные показатели, описание бизнеса и сверка форм. Без сети: ответы модели и страницы заданы здесь."""

from datetime import date
from decimal import Decimal

import openpyxl
import pytest

from agent import config, db
from agent.analysis import bridges, industry
from agent.analysis.dynamics import ASK, BAD, GOOD
from agent.extract import activity, operating, segments
from agent.extract.llm import Answer, LLMError
from agent.extract.pdf_text import Page
from agent.metrics.engine import Period
from agent.report import dossier, full_report
from agent.sources.ir_pages import Link
from agent.tools import enrich
from tests.test_full_report import conn  # noqa: F401  (выдуманная компания в базе)

REFRESH = operating.refresh   # в conn он заменён пустышкой, чтобы не ходить в сеть

COLUMNS = """    ИНФОРМАЦИЯ ПО СЕГМЕНТАМ. Отчетные сегменты
                                                                                                          Корпоративный
                                                                               Итого,                           центр и
                                                                             отчетные                    операции между
                                              Связь             Банк         сегменты           Прочее       сегментами            Итого
  Выручка
  Выручка от внешних клиентов                   700              250              950              140               10            1 100
  Выручка от операций между
   сегментами                                    50                5               55               30             (85)                -
  Итого выручка                                 750              255            1 005              170             (75)            1 100
  OIBDA                                         300               20              320             (15)            (70 )              235
"""
ROWS = """   Анализ выручки по отчетным сегментам
                                     Выручка
                                  Итого       между         От внешних
                                            сегментами      покупателей        OIBDA
   Бумага                          410           (10)            400             90
   Фанера и дома,                  620           (20)            600            (55)
    в том числе:
         Фанера                    320           (20)            300            (30)
         Дома                      300              -            300            (25)
   Прочие                          160           (60)            100            200
   Итого                         1 190           (90)          1 100            235
"""
SHAPE = {"layout": "columns", "parts": [{"name": n, "kind": k} for n, k in (("Связь", "segment"), ("Банк", "segment"), ("Итого, отчетные сегменты", "subtotal"),
                                                                             ("Прочее", "other"), ("Корпоративный центр и операции между сегментами", "other"), ("Итого", "total"))]}
ROW_SHAPE = {"layout": "rows", "parts": [{"name": n, "kind": k} for n, k in (("Бумага", "segment"), ("Фанера и дома", "segment"), ("Фанера", "detail"), ("Дома", "detail"),
                                                                             ("Прочие", "other"), ("Итого", "total"))]}


class Model:
    """Отвечает заготовленными ответами и запоминает вопросы."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def ask_json(self, system, text, schema):
        self.asked.append(text)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Answer(answer, 1)


def test_segments_in_columns():
    table = segments.read([Page(28, COLUMNS)], SHAPE, "current", Decimal(1100))
    assert table.result_name == "OIBDA" and table.page == 28
    found = {s.name: (s.revenue, s.turnover, s.result, s.other) for s in table.segments}
    assert found["Связь"] == (700, 750, 300, False)
    assert found["Корпоративный центр и операции между сегментами"] == (10, -75, -70, True)   # «(70 )» — тоже число
    assert sum(s.revenue for s in table.segments) == 1100 and sum(s.result for s in table.segments) == 235


def test_segments_in_rows_without_double_count():
    table = segments.read([Page(12, ROWS)], ROW_SHAPE, "current", Decimal(1100))
    found = {s.name: (s.revenue, s.turnover, s.result) for s in table.segments}
    assert found == {"Бумага": (400, 410, 90), "Фанера и дома": (600, 620, -55), "Прочие": (100, 160, 200)}   # «в том числе» отдельно не берётся


def test_layout_hint_of_model_may_be_wrong():
    assert segments.read([Page(1, COLUMNS)], SHAPE | {"layout": "rows"}, "current", Decimal(1100)) is not None


@pytest.mark.parametrize("change", ["swapped", "missing", "revenue"])
def test_wrong_segments_are_rejected(change):
    parts, revenue = list(SHAPE["parts"]), Decimal(1100)
    if change == "swapped":      # названия перепутаны местами: суммы сошлись бы, но порядок в шапке другой
        parts[0], parts[1] = parts[1], parts[0]
    elif change == "missing":
        del parts[3]
    else:
        revenue = Decimal(1200)  # не выручка группы
    assert segments.read([Page(1, COLUMNS)], {"layout": "columns", "parts": parts}, "current", revenue) is None


def test_torn_numbers_and_header_hint():
    assert [len(r.cells) for r in segments.rows_of("  EBITDA      270   860      35 047      (9)", 3)] == [3]
    assert segments.heads(COLUMNS) == ["Связь", "Банк", "Итого, отчетные сегменты", "Прочее", "Корпоративный центр и операции между сегментами", "Итого"]
    # модель назвала не все столбцы: второй вопрос — с шапкой по столбцам
    model = Model({"layout": "columns", "parts": SHAPE["parts"][:3]}, SHAPE)
    tables, tokens = segments.find([Page(5, COLUMNS)], date(2025, 12, 31), (Decimal(1100), None), model)
    assert len(tables) == 1 and tokens == 2 and "5) Корпоративный центр" in model.asked[1]


def test_model_failure_leaves_report_alive():
    assert segments.find([Page(5, COLUMNS)], date(2025, 12, 31), (Decimal(1100), None), Model(LLMError("нет ответа"))) == ([], 0)
    assert segments.find([Page(5, "Без сегментов")], date(2025, 12, 31), (Decimal(1100), None), Model()) == ([], 0)   # модель даже не спрашиваем


METALS = """
      Производство товарных металлов Группой
              Наименование          3 кв.     2 кв.    изменение     9М        9М      изменение
                                   2026 г.   2026 г.     кв./кв.    2026 г.  2025 г.      г/г
      Никель, тонн                   61 103    43 282        41%    146 131   140 405       4%
      Палладий, тыс. тр. ун.            736       590        25%      1 934     2 016      -4%
      в том числе Забайкальский дивизион
      Медь (в концентрате), тонн     18 765    17 787         5%     55 097    51 940       6%
      Финансовые показатели, млн руб.
      Выручка                       100 000    90 000        11%    200 000   100 000     100%
"""
GOODS = """    Объемыпроизводствапокатегориям
 тыс.тонн                       9мес.2025      9мес.2024       Изм.%
 Фосфорсодержащие удобрения       7 019,5        6 655,0         5,5
 и кормовые фосфаты
 ИТОГОагрохимической              9154,7         8779,1          4,3
 продукции
 Азотные удобрения                1 938,4        1 000,0         1,9
"""


def _metrics(industry_id):
    return config.industries()[industry_id]["metrics"]


def test_release_tables():
    found = {f.name: f for f in operating.from_tables([Page(3, METALS)], _metrics("mining_metals"))}
    assert set(found) == {"Никель", "Палладий", "Медь (в концентрате), Забайкальский дивизион"}   # выручка — не операционный показатель
    assert (found["Никель"].value, found["Никель"].before, found["Никель"].unit) == (146131, 140405, "тонн")   # с начала года, а не квартал
    assert found["Палладий"].unit == "тыс. тр. ун."
    found = {f.name: (f.value, f.unit) for f in operating.from_tables([Page(3, GOODS)], _metrics("fertilizers"))}
    assert found == {"Фосфорсодержащие удобрения и кормовые фосфаты": (Decimal("7019.5"), "тыс. тонн"),
                     "Итого агрохимической продукции": (Decimal("9154.7"), "тыс. тонн")}   # у азотных процент не совпал — строка не взята


def test_release_lists_inherit_meaning():
    text = "Продажи бумаги: 114 тыс. тонн (-21% год к году).\nБумажная упаковка: 355 млн шт. (-1%), спрос ниже.\nОбъем заготовки леса – 3,2 млн м 3 (-22% г/г)."
    found = [(f.metric, f.name, f.value, f.unit, f.change) for f in operating.bullets(text, _metrics("forestry"))]
    assert found == [("sales_volume", "Продажи бумаги", 114, "тыс. тонн", -21), ("sales_volume", "Бумажная упаковка", 355, "млн шт.", -1),
                     ("production_volume", "Объем заготовки леса", Decimal("3.2"), "млн м3", -22)]


def test_model_rows_are_checked_against_sentence():
    sentences = ["Продажи берёзовой фанеры снизились на 7% до 173 тыс. м3.", "Сопоставимые продажи (LFL) сократились на 10%."]
    row = {"n": 1, "metric": "sales_volume", "name": "Берёзовая фанера", "value": "173", "unit": "тыс. м3", "change": "7%"}
    fact = operating.confirm(row, sentences, _metrics("forestry"))
    assert (fact.value, fact.unit, fact.change) == (173, "тыс. м3", -7)   # знак — из слова «снизились»
    for wrong in ({"value": "183"}, {"unit": "тыс. тонн"}, {"name": "Бумага"}, {"n": 5}, {"metric": "production_volume"}):
        assert operating.confirm(row | wrong, sentences, _metrics("forestry")) is None
    lfl = {"n": 2, "metric": "lfl_sales_growth", "name": "LFL", "value": "10", "unit": "%", "change": ""}
    assert operating.confirm(lfl, sentences, _metrics("retail")).value == -10   # падение не превращается в рост


def test_plans_market_and_other_quarters_are_skipped():
    text = ("Компания планирует увеличить GMV до 500 млрд руб.\nОнлайн достиг 55% от общего оборота рынка.\nВ I квартале GMV составил 90 млрд руб.\n"
            "Общие продажи (GMV) составили 418,1 млрд руб.")
    assert operating.candidates(text, _metrics("retail"), "FY") == ["Общие продажи (GMV) составили 418,1 млрд руб."]


def test_excel_operating_section(tmp_path):
    book = openpyxl.Workbook()
    sheet = book.active
    for row in ([None, "Финансы, млн руб.", "3 кв. 25", "2 кв. 26", "3 кв. 26"], [None, "Трафик услуг", 1, 2, 3],
                [None, "Связь, ключевые операционные метрики", "3 кв. 25", "2 кв. 26", "3 кв. 26"], [None, "Абоненты, млн", 83.2, 84.1, 84.4],
                [None, "Количество абонентов, тыс.", None, None, None], [None, "- интернет", 5190, 5512, 5612], [None, "Розничные магазины", 10, 11, 12]):
        sheet.append(row)
    book.save(tmp_path / "t.xlsx")
    facts, period = operating.from_excel(tmp_path / "t.xlsx", _metrics("telecom"), date(2026, 9, 30))
    assert period == "3 кв. 2026"
    assert [(f.name, f.value, f.unit, f.before) for f in facts] == [("Абоненты", Decimal("84.4"), "млн", Decimal("83.2")), ("Количество абонентов: интернет", 5612, "тыс.", 5190)]


def test_refresh_reads_each_release_once(conn, monkeypatch):  # noqa: F811
    company, period, read = config.companies()["PHOR"], Period(date(2025, 1, 1), date(2025, 12, 31), "FY"), []
    links = [Link("https://www.phosagro.ru/a.pdf", "Операционные и финансовые результаты за 12 месяцев 2025"),
             Link("https://www.phosagro.ru/b.pdf", "Операционные и финансовые результаты за 9 месяцев 2025"),
             Link("https://www.phosagro.ru/c.pdf", "Операционные и финансовые результаты за 9 месяцев 2023")]
    monkeypatch.setattr(operating, "read_page", lambda url, hosts: links)

    def release(link, hosts):
        read.append(link.url[-5])
        return [Page(3, GOODS if link.url.endswith("b.pdf") else "Текст без показателей")], link.url
    monkeypatch.setattr(operating, "read_release", release)
    for _ in range(2):
        REFRESH(conn, 1, company, _metrics("fertilizers"), period, Model, today=date(2026, 3, 1))
    assert read == ["a", "b"]   # годовой релиз пустой — взят предыдущий; старый и уже прочитанные не трогаем
    facts = operating.latest(conn, 1)
    assert {f["period"] for f in facts} == {"9 месяцев 2025"} and facts[0]["location"] == "стр. 3"


def test_activity_is_a_quote():
    text = "Группа осуществляет деятельность в условиях рынка. Основным направлением деятельности Группы является производство удобрений и их продажа в России и за рубежом. Далее."
    assert activity.find([Page(12, text)]) == (12, "Основным направлением деятельности Группы является производство удобрений и их продажа в России и за рубежом")
    assert activity.find([Page(1, "Ничего о бизнесе здесь не сказано, только цифры и подписи руководства.")]) is None


def test_enrich_and_report_section(conn, tmp_path):  # noqa: F811
    pages = [Page(12, "Основным направлением деятельности Группы является производство удобрений и продажа их на внутреннем рынке."), Page(28, COLUMNS)]
    conn.execute("UPDATE documents SET source = 'ir_page'")
    for _ in range(2):   # повтор ничего не дублирует
        enrich.add(conn, 1, 2, tmp_path / "2025.pdf", pages, Model(SHAPE, SHAPE))
    assert conn.execute("SELECT count(*) FROM source_values WHERE scope = 'segment'").fetchone()[0] == 12
    facts = [operating.Fact("production_volume", "Удобрения", Decimal("9154.7"), "тыс. тонн", Decimal("8779.1"), None, "строка", 3)]
    operating.save(conn, 1, facts, period="9 месяцев 2025", end=date(2025, 9, 30), url="https://example.com/r.pdf", title="Релиз")
    d = dossier.collect(conn, "PHOR")
    line = d.sector.segments.lines[0]
    assert (line.name, d.sector.segments.share(line), line.margin) == ("Связь", Decimal(700) / 1100 * 100, 40)   # 300 / 750
    texts = " ".join(p.text for p in d.points if p.topic == "segments")
    assert "Больше всего выручки даёт сегмент «Связь» — 63,6%, больше всего OIBDA — он же" in texts
    from pypdf import PdfReader
    text = " ".join("\n".join(p.extract_text() for p in PdfReader(full_report.build(d, tmp_path / "r.pdf")).pages).split())
    for part in ("Чем занимается «Основным направлением", "Сегменты за 2025 год", "9 154,7 тыс. тонн", "+4,3%", "Более свежих данных в релизах на сайте компании нет"):
        assert part in text
    # общие показатели группы сегменты не задевают
    assert dossier.value(d.engine, "revenue", d.period) == 1100 * 10 ** 6


def test_segment_conclusions():
    def line(name, revenue, before, result, result_before):
        return industry.Line(name, False, *(Decimal(v) * 10 ** 9 for v in (revenue, before, revenue, before, result, result_before)))
    found = industry.Segments(Period(date(2025, 1, 1), date(2025, 12, 31), "FY"), "EBITDA", (line("А", 60, 50, 10, 9), line("Б", 40, 50, -2, 3), line("В", 20, 20, 1, -4)), "", "")
    points = {(p.tone, p.text) for p in industry.points(found)}
    assert (BAD, "Сегмент «Б» убыточен: EBITDA −2,0 млрд ₽, годом ранее 3,0 млрд ₽.") in points
    assert (GOOD, "Сегмент «В» вышел из убытка: EBITDA 1,0 млрд ₽ против −4,0 млрд ₽ годом ранее.") in points
    assert any("Быстрее всего растёт выручка сегмента «А»: +20,0%" in t for _, t in points)
    small = industry.Segments(found.period, "EBITDA", (*found.lines, line("Г", 1, 9, 1, 1)), "", "")
    assert any("Среди крупных сегментов сильнее всего снизилась выручка сегмента «Б»" in p.text for p in industry.points(small))   # «Г» упал сильнее, но он крохотный
    assert industry.amount("146131", "тонн") == "146 131 тонн" and industry.amount("32.2", "%") == "32,2%" and industry.amount("355", "млн шт.") == "355 млн шт."


def test_bridges(conn):  # noqa: F811
    engine, period = dossier.engine_for(conn, "PHOR", config.industries())
    equity = bridges.bridge(engine, "equity", period)
    assert equity.other == 0   # 400 + 120 − 60 = 460
    # чистый долг 250 → 360; поток для акционеров 90 − 90 − 5 = −5, дивиденды 60: объяснено 65 из 110
    debt = bridges.bridge(engine, "debt", period)
    assert debt.other == 45 * 10 ** 6
    assert bridges.points(engine, period, bank=False) == []   # 45 — меньше четверти долга
    conn.execute("UPDATE source_values SET value = '760', value_norm = '760000000' WHERE item_id = 'equity_total' AND period_end = '2025-12-31'")
    engine, period = dossier.engine_for(conn, "PHOR", config.industries())
    [point] = bridges.points(engine, period, bank=False)
    assert point.tone == ASK and "Ещё на 0,3 млрд ₽ он вырос не из-за прибыли и дивидендов" in point.text

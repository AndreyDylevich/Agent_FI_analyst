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


TWO_YEARS = """
                                                             Прочие
Год, закончившийся                      «Пере-
31 декабря 2025 года     «Пятёрка»      кресток»            сегменты         Корректировки           Итого
Выручка
 (Примечание 24)            700            300                 100                 −                 1 100
31 декабря 2024 года     «Пятёрка»      кресток»            сегменты         Корректировки           Итого
Выручка
 (Примечание 24)            600            250                  50                 −                   900
"""


def test_name_torn_in_header_and_other_year_is_not_turnover():
    shape = {"layout": "columns", "parts": [{"name": n, "kind": k} for n, k in (
        ("Пятёрка", "segment"), ("Перекресток", "segment"), ("Прочие сегменты", "other"), ("Корректировки", "other"), ("Итого", "total"))]}
    table = segments.read([Page(21, TWO_YEARS)], shape, "current", Decimal(1100))
    # вся выручка — не строка таблицы за 2024 год; пустой столбец «Корректировки» не показываем
    assert [(s.name, s.revenue, s.turnover) for s in table.segments] == [("Пятёрка", 700, 700), ("Перекресток", 300, 300), ("Прочие сегменты", 100, 100)]
    assert [s.revenue for s in segments.read([Page(21, TWO_YEARS)], shape, "previous", Decimal(900)).segments] == [600, 250, 50]


BLOCKS = """
                                        Три месяца                 Шесть месяцев
                                    2026        2025            2026          2025
Поиск и портал:
  Выручка                            300         250             700           600
  Скорректированный показатель EBITDA   100          90             240           200
Электронная коммерция
  Выручка                            250         200             500           400
  Скорректированный показатель EBITDA   (20)        (30)            (40)          (50)
Прочие сервисы:
  Выручка                             10           5              20            10
  Скорректированный показатель EBITDA    (5)          —             (12)           (9)
Итого выручка сегментов:             560         455           1 220         1 010
Межсегментные расчеты:
  Выручка                            (60)        (55)           (120)         (110)
Итого:
  Выручка от третьих сторон          500         400           1 100           900
"""


def test_segments_in_blocks_need_no_model():
    page = Page(12, BLOCKS + "Сегменты и ещё раз сегменты")
    tables, tokens = segments.find([page], date(2026, 6, 30), (Decimal(1100), Decimal(900)), Model())
    now, before = tables
    assert tokens == 0 and now.result_name == "EBITDA" and sum(s.revenue for s in now.segments) == 1100
    assert [(s.name, s.revenue, s.result, s.other) for s in now.segments] == [
        ("Поиск и портал", 700, 240, False), ("Электронная коммерция", 500, -40, False), ("Прочие сервисы", 20, -12, True), ("Межсегментные расчеты", -120, None, True)]
    assert [s.revenue for s in before.segments] == [600, 400, 10, -110]
    assert segments.by_blocks([page], "current", Decimal(1200)) is None   # не выручка группы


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


GOLD = """
      Консолидированные производственные показатели за 1 полугодие 2026 года
                                               1 п/г 26       1 п/г 25      Изм. за год     2 п/г 25     Изм. за п/г
      Добыча руды, тыс. т                        45 356         38 945           16%          40 436          12%
      Общий объем производства золота,          1 286,9        1 310,9           -2%         1 217,9           6%
      тыс. унций2
      Консолидированные финансовые показатели
      $ млн (если не указано иное)             1 п/г 26       1 п/г 25      Изм. за год     2 п/г 25     Изм. за п/г
      Производство золота (тыс. унций)2           1 287          1 311          (2%)           1 218           6%
      Реализация золота (тыс. унций)                950          1 189         (20%)           1 346         (29%)
      Выручка                                     4 674          3 688           27%           5 035          (7%)
"""
SPACE = """    ТОРГОВАЯ ПЛОЩАДЬ, КВ. М    30 СЕНТЯБРЯ 2026     31 ДЕКАБРЯ 2025     ИЗМ.     30 СЕНТЯБРЯ 2025     ИЗМ. Г-К-Г, %
    Пятёрочка12                     10 073 405           9 859 131            2,2      9 667 083            4,2
"""


def test_units_come_from_the_row_itself():
    """«тыс. унций» стоит в скобках или на следующей строке: единица соседней строки («тыс. т») не подходит, а деньги — не объёмы."""
    found = {f.name: (f.metric, f.value, f.unit) for f in operating.from_tables([Page(1, GOLD)], _metrics("mining_metals"))}
    assert found == {"Добыча руды": ("production_volume", 45356, "тыс. т"), "Общий объем производства золота": ("production_volume", Decimal("1286.9"), "тыс. унций"),
                     "Реализация золота": ("sales_volume", 950, "тыс. унций")}


def test_year_ago_is_not_december():
    fact, = operating.from_tables([Page(4, SPACE)], _metrics("retail"))
    assert (fact.name, fact.value, fact.before) == ("Пятёрочка", 10073405, 9667083)


def test_excel_with_unit_column(tmp_path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Operating Results"
    for row in (["Операционные показатели"], [None, "Ед. изм.", "3 кв. 2025", "3 кв. 2026"], ["Чистая розничная выручка"], ["Итого (3)", "млн руб.", 1143241, 1270000],
                ["рост г-к-г,%", "%", 0.18, 0.122], [None], ["LFL - Итого"], ["Продажи", "%", 0.106, 0.074], ["Трафик", "%", 0.004, 0.023], [None],
                ["Количество магазинов"], ["Итого (6)", "#", 29011, 30981], [None], ["Торговая площадь"], ["Итого (6)", "000 кв. м", 11718, 12272.5]):
        sheet.append(row)
    book.save(tmp_path / "t.xlsx")
    facts, _ = operating.from_excel(tmp_path / "t.xlsx", _metrics("retail"), date(2026, 9, 30))
    assert [(f.name, float(f.value), f.unit, float(f.before)) for f in facts] == [
        ("LFL - Итого: Продажи", 7.4, "%", 10.6), ("Количество магазинов: Итого", 30981, "", 29011), ("Торговая площадь: Итого", 12272.5, "тыс. кв. м", 11718)]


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
    # продажи сегментов друг другу вычитает отдельная строка; длинный перечень убыточных — одной фразой
    apart = industry.Line("Межсегментные расчеты", True, *(Decimal(v) * 10 ** 9 for v in (-10, -5, -10, -5, 0, 0)))
    group = industry.Segments(found.period, "EBITDA", (*found.lines, line("Д", 5, 5, -1, -2), line("Е", 5, 5, -3, -2), apart), "", "")
    assert found.mixed is None and group.mixed is apart
    losses = [p.text for p in industry.points(group) if p.tone == BAD]
    assert losses == ["Убыточных сегментов — 3, EBITDA: «Б» −2,0 млрд ₽ (годом ранее 3,0 млрд ₽); «Д» −1,0 млрд ₽ (годом ранее −2,0 млрд ₽); "
                      "«Е» −3,0 млрд ₽ (годом ранее −2,0 млрд ₽)."]
    assert industry.amount("146131", "тонн") == "146 131 тонн" and industry.amount("32.2", "%") == "32,2%" and industry.amount("355", "млн шт.") == "355 млн шт."


def test_deposits_explain_change_of_net_debt():
    period, billion = Period(date(2025, 1, 1), date(2025, 12, 31), "FY"), 10 ** 9
    def ask(end, deposits):   # чистый долг на начало 200, поток и дивиденды его не меняют
        return bridges._debt_point(bridges.Bridge("debt", "Чистый долг", period, ("net_debt", Decimal(200 * billion)), (), Decimal(end * billion)), Decimal(deposits * billion))
    assert ask(240, 0) is None                                # 40 — меньше четверти долга
    assert "Ещё на 120,0 млрд ₽ долг снизился" in ask(80, 0).text and "вложени" not in ask(80, 0).text
    assert ask(80, -100) is None                              # вклады на 100 вернулись на счета: осталось 20
    text = ask(80, -190).text
    assert "Краткосрочные вложения уменьшились на 190,0 млрд ₽" in text and "Ещё на 70,0 млрд ₽ долг вырос" in text
    assert "вложени" not in ask(80, 100).text                 # вклады выросли, а долг снизился: они тут ни при чём


def test_heading_is_cut_from_activity():
    from agent.extract import activity
    text = ("ПАО «НОВАТЭК» Примечания к отчетности (в рублях [табличные значения в миллионах]) 1 ОРГАНИЗАЦИОННАЯ СТРУКТУРА И ОСНОВНЫЕ ВИДЫ ДЕЯТЕЛЬНОСТИ "
            "ПАО «НОВАТЭК» и его дочерние общества являются независимой нефтегазовой компанией, занимающейся добычей газа")
    assert activity._tidy(text) == "ПАО «НОВАТЭК» и его дочерние общества являются независимой нефтегазовой компанией, занимающейся добычей газа"
    plain = "Основным видом деятельности Группы является управление магазинами розничной торговли продовольственными товарами"
    assert activity._tidy(plain) == plain
    assert industry.amount("9.00", "%") == "9,0%"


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


def test_activity_is_about_business_not_accounting():
    """«Группа производит перерасчёт…» — это про учёт; описание бизнеса ищется дальше."""
    accounting = "Группа производит перерасчет обязательства по аренде с использованием пересмотренной ставки дисконтирования на дату изменения."
    business = "Описание деятельности Компания «Пример» – ведущая частная IT-компания, которая создает и развивает сервисы для людей и бизнеса."
    assert activity.find([Page(9, accounting)]) is None
    assert activity.find([Page(9, accounting), Page(12, business)]) == (
        12, "Компания «Пример» – ведущая частная IT-компания, которая создает и развивает сервисы для людей и бизнеса")
    oil = "ПАО «Пример» (далее «Компания») и его дочерние общества (далее совместно именуемые «Группа») является независимой нефтегазовой компанией, занимающейся разведкой недр."
    assert activity.find([Page(12, oil)]) == (12, oil.rstrip("."))


def test_segment_without_sales_has_no_margin():
    """Выручки почти нет, а расходы большие: −4 800% ничего не говорит. Убыток меньше 0,05 млрд ₽ в выводы не идёт."""
    def line(name, revenue, result):
        return industry.Line(name, False, *(Decimal(v) * 10 ** 9 for v in (revenue, revenue, revenue, revenue, result, result)))
    assert line("А", "0.5", "-24").margin is None and line("Б", 100, -20).margin == -20
    found = industry.Segments(Period(date(2025, 1, 1), date(2025, 12, 31), "FY"), "EBITDA", (line("А", 60, 10), line("Б", 40, "-0.02")), "", "")
    assert not any("убыточ" in p.text for p in industry.points(found))


def test_plain_sentences_are_read_when_model_is_silent():
    """GigaChat на некоторые тексты всегда отвечает пусто; простую фразу «добыча составила …» Python читает сам."""
    text = ("За девять месяцев 2026 года добыча углеводородов составила 514,4 млн бнэ, в том числе 64,80 млрд куб. м природного газа и 10,71 млн тонн жидких углеводородов.\n"
            "По сравнению с аналогичным периодом 2025 года добыча углеводородов выросла на 16,3 млн бнэ или на 3,3%.")
    found = operating.from_text(text, _metrics("oil_gas"), "9M", Model(LLMError("пусто")))
    assert [(f.name, str(f.value), f.unit, f.change) for f in found] == [
        ("Добыча углеводородов", "514.4", "млн бнэ", Decimal("3.3")), ("В том числе природного газа", "64.80", "млрд куб. м", None),
        ("В том числе жидких углеводородов", "10.71", "млн тонн", None)]
    with pytest.raises(LLMError):   # прочитать нечего — релиз останется непрочитанным и будет спрошен снова
        operating.from_text("Добыча газа выросла и достигла за период 64,80 млрд куб. м.", _metrics("oil_gas"), "9M", Model(LLMError("пусто")))


def test_old_segments_are_not_shown_as_fresh(tmp_path):
    """Компания перестала раскрывать сегменты: выводы по отчёту пятилетней давности в свежий отчёт не попадают."""
    conn = db.init_db(tmp_path / "a.db")
    conn.execute("INSERT INTO companies (id, ticker, name) VALUES (1, 'AAA', 'А')")
    conn.execute("INSERT INTO documents (id, company_id, url, doc_type, standard, period_type, period_end, status) "
                 "VALUES (1, 1, 'https://a.example/a.pdf', 'ifrs', 'IFRS', 'FY', '2025-12-31', 'extracted')")
    for name, value in (("А", "60"), ("Б", "40")):
        conn.execute("INSERT INTO source_values (company_id, item_id, original_name, value, unit, value_norm, currency, period_start, period_end, period_type, standard, "
                     "scope, segment_name, document_id, source, location, extracted_by) VALUES (1, 'revenue', 'сегмент', ?, 'млн руб.', ?, 'RUB', '2025-01-01', "
                     "'2025-12-31', 'FY', 'IFRS', 'segment', ?, 1, 'ir_page', 'стр. 5', 'gigachat')", (value, value + "000000", name))
    assert len(industry._segments(conn, 1, date(2026, 9, 30)).lines) == 2
    assert industry._segments(conn, 1, date(2026, 12, 31)) is None

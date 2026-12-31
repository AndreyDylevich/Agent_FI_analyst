"""Банки и биржи: разбор отчёта о прибылях, показатели, сигналы и отчёты на выдуманном банке. Без сети, числа посчитаны вручную."""

from datetime import date
from decimal import Decimal as D

import openpyxl
import pytest
from pypdf import PdfReader

from agent import config, db
from agent.analysis import financial as conclusions, restated
from agent.analysis.alerts import find_alerts, find_positive
from agent.analysis.background import Change, base_date, mentions, sharp_changes
from agent.analysis.dynamics import ASK, BAD, GOOD, PLAIN
from agent.analysis.factors import from_report
from agent.extract import financial, layout, lines, ratios
from agent.extract.pdf_text import Page
from agent.metrics.engine import Period
from agent.metrics.parameters import year_factor
from agent.pipeline import restated_note, settle
from agent.report import dossier, full_report, workbook
from agent.report.short import build
from agent.sources import moex
from agent.sources.news import Article

H1 = Period(date(2026, 1, 1), date(2026, 6, 30), "H1")
INCOME = """
(в миллиардах российских рублей)                               Прим.         2026          2025

Процентные доходы, рассчитанные по методу
эффективной процентной ставки                                     7          900,0         800,0
Прочие процентные доходы                                          7          100,0          90,0
Процентные расходы                                                7         (600,0)       (590,0)
Расходы, непосредственно связанные со страхованием вкладов        7          (20,0)        (20,0)
Чистые процентные доходы                                                     380,0         280,0
Комиссионные доходы                                               8          150,0         140,0
Комиссионные расходы                                              8          (50,0)        (45,0)
Чистые доходы / (расходы) от операций с валютой                               20,0         (15,0)
Чистые расходы от создания резерва под ожидаемые
кредитные убытки по кредитам                                      9         (100,0)        (60,0)
Расходы на содержание персонала и административные расходы       10         (200,0)       (180,0)
Прибыль до налогообложения                                                   200,0         120,0
Расход по налогу на прибыль                                                  (50,0)        (24,0)
Прибыль за период                                                            150,0          96,0
Прибыль, принадлежащая:
- акционерам Банка                                                           145,0          95,0
- неконтролирующим участникам                                                  5,0           1,0
"""


def tenths(text, number=2):
    return layout.to_tenths(Page(number, text))


# ---------- Отчёт о прибылях ----------

def test_income_rows_are_accepted_only_when_they_add_up():
    parts, totals = lines.income_rows([tenths(INCOME)])
    assert [r.label for r in totals] == ["Чистые процентные доходы", "Прибыль до налогообложения", "Прибыль за период"]
    assert sum(r.now for r in parts) == 1500 and sum(r.before for r in parts) == 960   # 150,0 и 96,0 млрд в десятых долях
    assert lines.income_rows([tenths(INCOME.replace("(200,0)", "(210,0)"))]) is None   # одна строка прочитана неверно — разбору не верим


def test_income_items_are_summed_by_meaning():
    income = financial.read_income([tenths(INCOME)])
    got = {k: (r.current, r.previous) for k, r in income.rows.items()}
    assert got["interest_income"] == (10000, 8900)         # 900 + 100; 800 + 90
    assert got["interest_cost"] == (6200, 6100)            # вместе со страхованием вкладов, расход хранится с плюсом
    assert got["net_interest_income"] == (3800, 2800)
    assert got["net_fee_income"] == (1000, 950)
    assert got["credit_losses"] == (1000, 600) and got["operating_expenses"] == (2000, 1800) and got["income_tax"] == (500, 240)
    assert got["net_profit"] == (1500, 960) and got["net_profit_parent"] == (1450, 950)
    assert income.rows["net_interest_income"].label == "Чистые процентные доходы"   # итог напечатан — берётся его подпись
    assert income.rows["interest_cost"].label.startswith("Сумма строк: Процентные расходы + ")
    assert sum(now for _, now, _ in income.parts) == 1500   # из этих частей видно, что изменило прибыль


def test_profit_of_owners_needs_both_rows():
    broken = INCOME.replace("  5,0           1,0", "  4,0           1,0")
    assert "net_profit_parent" not in financial.read_income([tenths(broken)]).rows


def test_sums_with_tenths():
    page = tenths("Итого активов          1 698,6     1 500,0     13,2%\nДолг       67 133,2     (15,0)\nСтавка      7,5%\nСтрока     1 000     2 000,5")
    assert "16 986" in page.text and "15 000" in page.text and "671 332" in page.text and "(150)" in page.text
    assert "13,2" not in page.text and "Ставка      75" not in page.text   # проценты суммами не становятся
    assert "?     20 005" in page.text   # «1 000» без десятых: масштаб неясен
    assert layout.in_tenths([Page(1, INCOME)]) and not layout.in_tenths([Page(1, "Выручка   1 000   2 000\n" * 30)])
    assert "16 986" in tenths("Total assets      1,698.6     1,500.0").text   # английский отчёт


def test_capital_ratios_are_taken_as_printed():
    note = """Управление капиталом                            30 июня        31 декабря
                                                                             2026 года      2025 года
Норматив достаточности собственных средств (капитала)
банковской группы (Н20.0)                                                       9,8%           10,4%
Норматив достаточности капитала Банка (H1.0)                                    9,1%            9,9%"""
    got = financial.capital_ratios([Page(40, note)], H1.end)
    assert {k: (r.current, r.previous, r.page) for k, r in got.items()} == {
        "capital_ratio_group": (D("9.8"), D("10.4"), 40), "capital_ratio_bank": (D("9.1"), D("9.9"), 40)}
    again = Page(41, note.replace("9,8%", "9,7%"))
    assert "capital_ratio_group" not in financial.capital_ratios([Page(40, note), again], H1.end)   # два разных числа — не выбираем
    assert financial.capital_ratios([Page(40, note)], date(2025, 12, 31)) == {}                       # колонки за другой год


# ---------- Показатели, которые компания считает сама ----------

METRICS = config.industries()["banks"]["metrics"]
RELEASE = """Ключевые показатели              9М'26       9М'25      Изм.        3К'26     3К'25     Изм.
Чистая
процентная                       11,5%       10,3%      1,2 п.п.     11,8%     10,6%    1,2 п.п.
маржа
Доля неработающих кредитов        7,0%        7,2%     -0,2 п.п.      7,0%      7,2%   -0,2 п.п."""


def test_ratios_from_release_are_proved_by_printed_difference():
    got = {m["id"]: (now, before) for m, now, before, _, _ in ratios.from_pages([Page(1, RELEASE)], METRICS, "9M")}
    assert got == {"nim": (D("11.5"), D("10.3")), "npl_share": (D("7.0"), D("7.2"))}
    wrong = RELEASE.replace("11,5%", "17,5%").replace("11,8%", "18,8%")   # 17,5 − 10,3 ≠ 1,2: число прочитано неверно
    assert "nim" not in {m["id"] for m, *_ in ratios.from_pages([Page(1, wrong)], METRICS, "9M")}


def test_ratios_from_quarter_only_table_are_not_taken():
    quarter = "Показатели              3 кв. 2026     3 кв. 2025     Изм.\nДоля NPL              7,0%     7,2%   -0,2 п.п."
    assert ratios.from_pages([Page(1, quarter)], METRICS, "9M") == []


def test_ratios_from_excel(tmp_path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["", "3Q 2026", "9M 2026", "9M 2025"])
    sheet.append(["Чистая процентная маржа", 0.031, 0.026, 0.011])
    sheet.append(["NPL, млрд", 5, 6, 7])   # не процент: в показатель доли не попадёт
    for cell in sheet[2][1:]:
        cell.number_format = "0.0%"
    book.save(tmp_path / "a.xlsx")
    (metric, now, before, *_), = ratios.from_book(tmp_path / "a.xlsx", METRICS, date(2026, 9, 30))
    assert (metric["id"], now, before) == ("nim", D("2.6"), D("1.1"))


# ---------- Выдуманный банк, млрд ₽ ----------

NAMES = ("net_interest_income", "net_fee_income", "credit_losses", "operating_expenses", "profit_before_tax", "income_tax", "net_profit", "net_profit_parent",
         "total_assets", "equity_total", "equity_parent", "loans_to_customers", "customer_accounts_retail", "customer_accounts_corporate", "cash_and_equivalents", "capital_ratio_group")
REPORTS = {   # год, вид периода → числа в порядке NAMES
    (2023, "FY"): (450, 140, 90, 280, 330, 66, 264, 258, 9000, 900, 860, 5500, 3500, 2900, 700, "11.2"),
    (2024, "FY"): (500, 160, 100, 300, 360, 72, 288, 280, 10000, 1000, 950, 6000, 4000, 3000, 800, "11.0"),
    (2025, "H1"): (280, 95, 60, 180, 120, 24, 96, 95, 10500, 1050, 1000, 6200, 4200, 3100, 850, "10.6"),
    (2025, "FY"): (600, 190, 200, 360, 330, 66, 264, 255, 11000, 1100, 1040, 6600, 4500, 3300, 900, "10.4"),
    (2026, "H1"): (380, 100, 100, 200, 200, 50, 150, 145, 12000, 1180, 1120, 7400, 4700, 3300, 950, "9.8"),
}


@pytest.fixture
def bank(tmp_path, monkeypatch):
    conn, items = db.init_db(tmp_path / "a.db"), config.line_items()
    conn.execute("INSERT INTO companies (id, ticker, name) VALUES (1, 'VTBR', 'ВТБ')")
    for number, ((year, kind), values) in enumerate(REPORTS.items(), 1):
        end = f"{year}-12-31" if kind == "FY" else f"{year}-06-30"
        conn.execute("INSERT INTO documents (id, company_id, url, doc_type, standard, period_end, period_type, status) VALUES (?, 1, ?, 'ifrs', 'IFRS', ?, ?, 'extracted')",
                     (number, f"https://example.com/{number}.pdf", end, kind))
        for item, amount in zip(NAMES, values):
            stock, percent = config.is_stock(items[item]), items[item].get("unit") == "%"
            conn.execute("INSERT INTO source_values (company_id, item_id, original_name, value, unit, value_norm, currency, period_start, period_end, period_type, standard, "
                         "scope, document_id, source, location, extracted_by, check_status) VALUES (1, ?, ?, ?, ?, ?, 'RUB', ?, ?, ?, 'IFRS', 'group', ?, 'ir_page', 'стр. 7', "
                         "'gigachat', 'проверено_авто')",
                         (item, f"Строка {item}", str(amount), "%" if percent else "млрд руб.", str(amount) if percent else str(amount * 10 ** 9),
                          None if stock else f"{year}-01-01", end, None if stock else kind, number))
    conn.commit()
    monkeypatch.setattr(dossier.moex, "fetch", lambda ticker: moex.Quote((moex.Share("common", D(100), D(10 ** 10), date(2026, 8, 3)),)))   # 1 000 млрд
    monkeypatch.setattr(dossier, "file_date", lambda url: "2026-08-01")
    return conn


def ready(conn):
    return dossier.engine_for(conn, "VTBR", config.industries())


def test_year_factor():
    assert year_factor(date(2026, 1, 1), date(2026, 9, 30)).value * 9 == 12
    assert year_factor(date(2026, 1, 1), date(2026, 6, 30)).value == 2
    assert year_factor(date(2025, 7, 1), date(2026, 6, 30)).value == 1   # последние 12 месяцев уже год


def test_bank_metrics_by_hand(bank):
    engine, period = ready(bank)
    assert period == H1

    def got(metric, p=H1):
        return round(engine.calculate(metric, p).result.value, 4)
    assert got("total_income") == 500 * 10 ** 9            # 200 + 200 + 100
    assert got("cost_to_income") == 40                     # 200 / 500
    assert got("fee_share") == 20                          # 100 / 500
    assert got("total_income_yoy") == D("38.8889")         # 500 / 360 − 1
    assert got("client_funds") == 8000 * 10 ** 9           # 4700 + 3300: общей строки в балансе нет
    assert got("cost_of_risk") == D("2.8571")              # 100 × 2 / ((6600 + 7400) / 2)
    assert got("cost_of_risk", H1.shift_years(-1)) == D("1.9672")   # 60 × 2 / ((6000 + 6200) / 2)
    assert got("net_interest_to_assets") == D("6.6087")    # 380 × 2 / ((11000 + 12000) / 2)
    assert got("loans_to_deposits") == D("92.5")           # 7400 / 8000
    assert got("equity_to_assets") == D("9.8333")          # 1180 / 12000
    assert got("capital_adequacy_group") == D("9.8")
    assert got("roe", H1.ltm()) == D("28.7736")            # (255 + 145 − 95) / ((1000 + 1120) / 2)


def test_corporate_metrics_do_not_exist_for_a_bank(bank):
    engine, _ = ready(bank)
    assert not {"ebitda", "ebitda_margin", "net_debt", "net_debt_to_ebitda", "current_ratio", "fcf_simple", "net_margin"} & set(engine.allowed)
    assert "cost_of_risk" not in config.industries()["exchanges"]["key_metrics"]   # у биржи нет кредитного портфеля


def test_bank_alerts(bank):
    engine, period = ready(bank)
    alerts, unchecked = find_alerts(engine, period)
    assert [a.message for a in alerts] == ["Небольшой запас капитала группы"]   # 9,8% < 10%
    assert not any("Базел" in text or "EBITDA" in text for text in unchecked)   # один норматив проверен — второй не «непроверенный»
    good = [a.message for a in find_positive(engine, period, sharp_changes(engine, period))]
    assert "Рентабельность капитала выше 20%" in good and "Запас капитала вырос" not in good


def test_bank_conclusions(bank):
    points = conclusions.analyse(*ready(bank))
    text = " ".join(p.text for p in points)
    assert "Операционные доходы до резервов за 1 полугодие 2026 года — 500,0 млрд ₽, на 38,9% больше, чем за 1 полугодие 2025 года." in text
    assert "ушло 40,0% операционных доходов против 50,0% годом ранее" in text
    assert "На 100 ₽ средств клиентов выдано 93 ₽ кредитов" in text and "Кредиты растут быстрее вкладов" in text   # +19,4% против +9,6%
    assert "Резервы забрали 20,0% операционных доходов" in text
    tones = {p.text.split(" — ")[0]: p.tone for p in points}
    assert tones["Достаточность капитала группы (Н20.0) на 30.06.2026"] == BAD   # 9,8% против 10,6%
    assert tones["Операционные доходы до резервов за 1 полугодие 2026 года"] == GOOD


def test_other_income_that_moved_the_total_is_a_question(bank):
    bank.execute("UPDATE source_values SET value = '700', value_norm = '700000000000' WHERE item_id = 'profit_before_tax' AND period_end = '2026-06-30'")   # +500 млрд прочих доходов
    asked = [p for p in conclusions.income(*ready(bank)) if p.tone == ASK]
    assert len(asked) == 1 and "повторяются не каждый год" in asked[0].text


def test_bank_short_report(bank):
    engine, period = ready(bank)
    text = build("Бета", engine, period, [], industry=config.industries()["banks"], unit="млрд руб.")
    heads = ["<b>РЕЗУЛЬТАТЫ</b>", "<b>РЕНТАБЕЛЬНОСТЬ И РАСХОДЫ</b>", "<b>КРЕДИТЫ И ВКЛАДЫ</b>", "<b>КАПИТАЛ</b>", "<b>ТРЕВОЖНЫЕ СИГНАЛЫ</b>", "<b>ПОЗИТИВНЫЕ СИГНАЛЫ</b>"]
    places = [text.index(h) for h in heads]
    assert places == sorted(places)
    assert "Баланс и капитал — на 30 июня каждого года" in text
    assert "2026: 7400,0 млрд ₽\n2025: 6200,0 млрд ₽\n(+19,4%)" in text.replace("\u00a0", "").replace("7 400", "7400").replace("6 200", "6200")
    assert text.count("Последний опубликованный баланс — на 30.06.2026") == 1
    for word in ("EBITDA", "Выручка", "Чистый долг", "неприменим", "нет данных"):
        assert word not in text


def test_note_about_newer_balance_replaces_the_usual_line(bank):
    engine, period = ready(bank)
    text = build("Бета", engine, period, [], industry=config.industries()["banks"], newer_balance="Позже есть только краткие таблицы")
    assert "Баланс — на 30.06.2026. Позже есть только краткие таблицы\n" in text and "ещё не раскрыла" not in text


def test_bank_full_report_and_workbook(bank, tmp_path):
    d = dossier.collect(bank, "VTBR")
    assert d.financial and d.base.end == date(2025, 6, 30)
    pdf = full_report.build(d, tmp_path / "a.pdf", date(2026, 9, 1))
    text = " ".join(" ".join(p.extract_text() for p in PdfReader(pdf).pages).split())
    for title in ("4. Прибыльность", "5. Кредиты, вклады и дивиденды", "6. Финансовая устойчивость"):
        assert title in text
    assert "EBITDA" not in text.split("Что не рассчитано")[0]
    assert workbook.build(d, tmp_path / "a.xlsx") == []   # все формулы Excel совпали с расчётом
    labels = {str(c.value) for row in openpyxl.load_workbook(tmp_path / "a.xlsx")["Показатели"].iter_rows() for c in row if c.value}
    assert {"Стоимость риска", "Расходы / доходы", "Кредиты / средства клиентов"} <= labels


# ---------- Пересчитанные прошлые цифры ----------

def restate(conn, item, end, now, document, start=None, kind=None):
    """Более поздний отчёт показал за ту же дату другую цифру."""
    conn.execute("INSERT INTO source_values (company_id, item_id, original_name, value, unit, value_norm, currency, period_start, period_end, period_type, standard, scope, "
                 "document_id, source, location, extracted_by, check_status) VALUES (1, ?, 'Новая строка', ?, 'млрд руб.', ?, 'RUB', ?, ?, ?, 'IFRS', 'group', ?, 'ir_page', "
                 "'стр. 7', 'gigachat', 'проверено_авто')", (item, str(now), str(int(D(str(now)) * 10 ** 9)), start, end, kind, document))
    return settle(conn, document, "млрд руб.", D("0.1"))


def test_comparison_with_old_interim_balance_is_marked_approximate(bank):
    """Кредиты на 31.12.2025 пересчитаны с 6600 до 6400, а на 30.06.2025 новых цифр нет: сравнение с ними примерное."""
    assert restate(bank, "loans_to_customers", "2025-12-31", 6400, 5) == ["loans_to_customers"]
    base = base_date(ready(bank)[0], H1)
    shifted = restated.shifted_items(bank, 1, H1, base)
    assert {k: round(v, 2) for k, v in shifted.items()} == {"loans_to_customers": D("-3.03")}   # 6400 / 6600 − 1
    note, = restated.shifted_note(shifted, base)
    assert "Сравнение с 30.06.2025 примерное" in note and "(на 3,0% меньше)" in note
    assert restated.shifted_items(bank, 1, Period(date(2025, 1, 1), date(2025, 12, 31), "FY"), base) == {}


def test_small_or_older_restatement_needs_no_note(bank):
    restate(bank, "total_assets", "2025-12-31", 11050, 5)          # 0,45% — сравнению не мешает
    restate(bank, "loans_to_customers", "2023-12-31", 5000, 2)     # пересчитано ещё до прошлогоднего полугодия
    assert restated.shifted_items(bank, 1, H1, H1.shift_years(-1)) == {}


def test_last_twelve_months_are_not_mixed_from_old_and_new_rules(bank):
    restate(bank, "operating_expenses", "2025-06-30", 150, 5, "2025-01-01", "H1")   # 180 → 150, а за 2025 год целиком новых цифр нет
    assert restated.mixed_items(bank, 1, H1) == {"operating_expenses"}


def test_rounded_figure_does_not_replace_the_exact_one(bank):
    """Прошлый отчёт в миллионах: 95 432. Новый — в миллиардах с десятыми: 95,4. Это то же число, точная цифра остаётся."""
    bank.execute("UPDATE source_values SET value = '95432', unit = 'млн руб.', value_norm = '95432000000' WHERE item_id = 'net_fee_income' AND period_end = '2025-06-30'")
    assert restate(bank, "net_fee_income", "2025-06-30", "95.4", 5, "2025-01-01", "H1") == []
    row = bank.execute("SELECT value FROM source_values_current WHERE item_id = 'net_fee_income' AND period_end = '2025-06-30'").fetchall()
    assert [r["value"] for r in row] == ["95432"]


# ---------- Мелочи полного отчёта ----------

def test_almost_unchanged_is_neither_good_nor_bad(bank):
    bank.execute("UPDATE source_values SET value = '4030', value_norm = '4030000000000' WHERE item_id = 'customer_accounts_retail' AND period_end = '2026-06-30'")   # 7330 против 7300: +0,4%
    point = next(p for p in conclusions.clients(*ready(bank)) if p.text.startswith("Средства клиентов"))
    assert point.tone == PLAIN and "почти не изменились" in point.text and point.short.endswith("почти не изменились: 7330,0 млрд ₽".replace("7330", "7 330"))


def test_ratio_by_closing_balance_is_starred_on_the_chart(bank):
    """Нет баланса на 30.06.2025 — ROE за 12 месяцев посчитан по остатку на конец, как и 2023 год без баланса на его начало."""
    labels = lambda: [label for label, _ in full_report._series(dossier.collect(bank, "VTBR"), "roe")]
    assert labels() == ["2023*", "2024", "2025", "12 мес."]
    bank.execute("DELETE FROM source_values WHERE period_end = '2025-06-30' AND period_start IS NULL")
    assert labels() == ["2023*", "2024", "2025", "12 мес.*"]


def test_one_reason_for_all_missing_multiples_is_said_at_once(bank, tmp_path):
    """Дивидендов в отчётах нет: причина стоит рядом, отдельная страница приложения не нужна."""
    pdf = full_report.build(dossier.collect(bank, "VTBR"), tmp_path / "a.pdf", date(2026, 9, 1))
    text = " ".join(" ".join(p.extract_text() for p in PdfReader(pdf).pages).split())
    assert "Не показаны: дивидендная доходность; доля прибыли, выплаченная дивидендами. Причина: в отчётах за нужные периоды нет строки «Дивиденды выплаченные»." in text
    assert "Приложение" not in text


def test_interest_income_is_explained_by_what_moved_it(bank):
    """380 против 280: получили 1000 вместо 890, заплатили 620 вместо 610 — разницу дал рост полученных процентов."""
    for item, end, amount in (("interest_income", "2026", 1000), ("interest_income", "2025", 890), ("interest_cost", "2026", 620), ("interest_cost", "2025", 610)):
        bank.execute("INSERT INTO source_values (company_id, item_id, original_name, value, unit, value_norm, currency, period_start, period_end, period_type, standard, scope, document_id, "
                     "source, location, extracted_by, check_status) VALUES (1, ?, 'Проценты', ?, 'млрд руб.', ?, 'RUB', ?, ?, 'H1', 'IFRS', 'group', 5, 'ir_page', 'стр. 7', 'gigachat', 'проверено_авто')",
                     (item, str(amount), str(amount * 10 ** 9), f"{end}-01-01", f"{end}-06-30"))
    engine, period = ready(bank)
    change = Change("net_interest_income", D(380 * 10 ** 9), D(280 * 10 ** 9))
    assert from_report(change, engine, period, [], "млрд руб.").replace("\u00a0", " ") == "процентные доходы: 890,0 → 1 000,0 млрд ₽"
    text = " ".join(p.text for p in conclusions.income(engine, period))
    assert "к получению 1 000,0 млрд ₽ (+110,0 млрд ₽ за год), к уплате — 620,0 млрд ₽ (+10,0 млрд ₽)" in text.replace("\u00a0", " ")


def test_money_of_other_people_on_the_balance_is_explained(bank):
    """Деньги биржи упали на 82%: без пояснения это выглядит как беда, а это деньги участников торгов."""
    bank.execute("UPDATE source_values SET value = '100', value_norm = '100000000000' WHERE item_id = 'cash_and_equivalents' AND period_end = '2026-06-30'")
    engine, period = ready(bank)
    changes = [Change("cash_and_equivalents", D(100 * 10 ** 9), D(850 * 10 ** 9), True)]
    text = build("Бета", engine, period, [], industry=config.industries()["exchanges"], changes=changes)
    block = text[text.index("Денежные средства"):].split("\n\n")[0]
    assert "(−88,2%)" in block and "деньги участников торгов, а не самой биржи" in block   # 100 / 850 − 1


def test_news_about_other_shares_are_not_news_about_the_exchange():
    exchange = config.companies()["MOEX"]
    fits = lambda title: mentions(Article(title, "Интерфакс", date(2026, 12, 1), "l", ""), exchange["news_names"], [], exchange["news_skip"])
    assert not any(map(fits, ("Мосбиржа прекратила торги бумагами «Альфы»", "Мосбиржа объявила делистинг акций «Беты»", "Индекс Мосбиржи вырос на 1%")))
    assert all(map(fits, ("Чистая прибыль Мосбиржи выросла", "Мосбиржа увеличит время торгов", "Мосбиржа запустит торги акциями в выходные")))


def test_ratio_by_closing_balance_says_so_in_the_short_report(bank):
    make = lambda: build("Бета", *ready(bank), [], industry=config.industries()["banks"])
    assert "Рентабельность капитала (ROE) (за 12 месяцев):" in make()
    bank.execute("DELETE FROM source_values WHERE period_end = '2025-06-30' AND period_start IS NULL")
    assert "Рентабельность капитала (ROE) (за 12 месяцев, по остатку на конец периода, а не среднему):" in make()


def test_long_list_of_restated_lines_is_shortened(bank):
    for item in ("total_assets", "equity_total"):
        restate(bank, item, "2025-12-31", 9000, 5)
    assert restated_note(bank, 5) == ["Компания пересчитала прошлые данные, взяты новые: итого активы, итого капитал"]
    for item in ("equity_parent", "loans_to_customers", "customer_accounts_retail", "customer_accounts_corporate", "cash_and_equivalents"):
        restate(bank, item, "2025-12-31", 8000, 5)
    note, = restated_note(bank, 5)
    assert note.endswith("и другие, всего строк: 7") and note.count(",") == 6

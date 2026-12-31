"""Таблицы с лишними колонками и безымянными итогами — без сети."""

from datetime import date
from decimal import Decimal as D

import pytest

from agent.extract.layout import LayoutError, label_totals, section_of, two_columns
from agent.extract.pdf_text import Page, find_pages, tidy
from agent.extract.statements import Extracted, fix_cash_closing, fix_equity_total, split_interest, sum_cost_of_sales
from agent.pipeline import detect_unit


def cut(text, end):
    return [" ".join(line.split()) for line in two_columns(Page(1, text), end).text.splitlines()]


def test_nine_months_are_taken_not_three():
    head = "            Девять месяцев,          Три месяца,\n   Прим.   2026    2025    2026    2025\n"
    row = "Выручка   5    446,061    441,736    164,673    143,180"
    assert cut(head + row, date(2026, 9, 30))[-1] == "Выручка 5 446,061 441,736"
    swapped = head.replace("Девять месяцев,          Три месяца,", "Три месяца,          Девять месяцев,")
    assert cut(swapped + row, date(2026, 9, 30))[-1] == "Выручка 5 164,673 143,180"


def test_scanned_rules_in_header_are_ignored():
    text = "Девять месяцев,   Три месяца,\nПрим. _ 2024 года _ 2023 года _ 2024 года _ 2023 года\nВыручка   5    371,035    328,885    129,472    116,100"
    assert cut(text, date(2024, 9, 30))[-1] == "Выручка 5 371,035 328,885"


def test_third_year_is_dropped_and_dash_kept():
    text = "Прим.   2025   2024   2023\nДивиденды   (1 612)   (130 613)   –\nИнструменты   –   –   10 301"
    assert cut(text, date(2025, 12, 31))[1:] == ["Дивиденды (1 612) (130 613)", "Инструменты – –"]


def test_unclear_columns_give_no_numbers():
    # годы повторяются, а длительность не подписана: лучше пропуск, чем чужой период
    assert cut("2026   2025   2026   2025\nВыручка   10 000   20 000   30 000   40 000", date(2026, 9, 30))[1] == "Выручка"
    with pytest.raises(LayoutError):
        two_columns(Page(1, "Выручка   10 000   20 000   30 000\n" * 5), date(2025, 12, 31))


@pytest.mark.parametrize("head", [
    "             На 31 декабря          На 31 декабря           На 1 января\nПрим.       2024 года               2023 года               2023 года",
    "             31 декабря 2024 года       31 декабря 2023 года       1 января 2023 года"])
def test_opening_balance_column_is_skipped(head):
    """При пересчёте прошлых лет в баланс добавляют третью колонку — на 1 января прошлого года."""
    page = two_columns(Page(8, f"{head}\nОсновные средства      16        230 107         141 953         88 723"), date(2024, 12, 31))
    assert page.text.splitlines()[-1].split("    ")[-2:] == ["230 107", "141 953"]


def test_two_column_page_is_unchanged():
    text = "Прим.   2026 года   2025 года\nВыручка   5   10 000   20 000"
    assert two_columns(Page(1, text), date(2026, 6, 30)).text == text


def test_unnamed_total_is_named_by_section():
    page = Page(1, "Оборотные активы\n  Запасы   324 518   304 572\n     653 688   604 789\nИТОГО АКТИВЫ   1   2")
    assert "Итого Оборотные активы    653 688   604 789" in label_totals(page).text


def test_section_is_found_by_total_below():
    lines = ["Капитал", "Итого капитала   5   6", "Кредиты   1   2", "Долгосрочные обязательства   3   4",
             "Кредиты   7   8", "Краткосрочные обязательства   9   9"]
    assert section_of(lines, 2) == "non_current_liabilities" and section_of(lines, 4) == "current_liabilities"


def test_cost_of_sales_is_summed_only_when_equation_holds():
    page = Page(1, "Выручка   100   90\nСебестоимость продукции   (50)   (40)\nСебестоимость товаров   (10)   (5)\nВаловая прибыль   40   45")
    row = lambda i, a, b, n: Extracted(i, 1, i, D(a), D(b), n)
    rows = [row("revenue", 100, 90, 0), row("cost_of_sales", -50, -40, 1), row("gross_profit", 40, 45, 3)]
    total = {r.item_id: r for r in sum_cost_of_sales(rows, [page])}["cost_of_sales"]
    assert (total.current, total.previous) == (D(60), D(45))
    rows[2] = row("gross_profit", 41, 45, 3)
    broken = {r.item_id: r for r in sum_cost_of_sales([*rows[:2], row("gross_profit", 60, 45, 3)], [page])}
    assert broken["cost_of_sales"].current == D(-50)   # не сходится — ничего не складываем


def test_interest_above_lease_row_is_a_part_not_total():
    row = lambda i, label, n: Extracted(i, 1, label, D(1), D(1), n)
    parts = split_interest([row("interest_expense", "Расходы по процентам", 3), row("lease_interest_expense", "по аренде", 5)])
    assert {r.item_id for r in parts} == {"interest_expense_loans", "lease_interest_expense"}
    total = [row("lease_interest_expense", "по аренде", 3), row("interest_expense", "Процентные расходы", 5)]
    assert split_interest(total) == total


def test_closing_cash_is_the_one_that_reconciles():
    page = Page(1, "Деньги на конец, включая активы для продажи   110   95\nДеньги на конец   110   90")
    row = lambda i, a, b: Extracted(i, 1, i, D(a), D(b), 0)
    rows = [row("cash_opening", 100, 80), row("cfo", 20, 30), row("cfi", -5, -10), row("cff", -5, -5), row("cash_closing", 110, 90)]
    assert {r.item_id: r for r in fix_cash_closing(rows, [page])}["cash_closing"].previous == D(95)


def test_unit_abbreviation_and_foreign_currency():
    assert detect_unit([Page(1, "Млн руб.   Прим.   2026")]) == "млн руб."
    with pytest.raises(ValueError, match="не в рублях"):
        detect_unit([Page(1, "в миллионах долларов США")])


def test_impairment_in_brackets_is_expense_when_costs_are_in_brackets():
    from agent.extract.statements import fix_impairment_sign
    rows = [Extracted("impairment_noncurrent", 1, "Убыток от обесценения", D(-7), D(3), 1)]
    fixed = fix_impairment_sign(rows, [Page(1, "Себестоимость продаж   (50)   (40)\nУбыток от обесценения   (7)   3")])[0]
    assert (fixed.current, fixed.previous) == (D(7), D(-3))   # расход и восстановление
    same = fix_impairment_sign(rows, [Page(1, "Себестоимость продаж   50   40\nУбыток от обесценения   (7)   3")])[0]
    assert same == rows[0]


def test_profit_drivers_have_sign_and_must_sum_to_profit():
    from datetime import date as day
    from pathlib import Path
    from agent.pipeline import Report, profit_drivers
    text = "Выручка   100   90\nСебестоимость   60   20\nРасходы по\n  кредитам   10   30\nДоход от продажи доли   (50)   -\nПрибыль за период   80   40"
    row = lambda i, a, b, n: Extracted(i, 1, i, D(a), D(b), n)
    report = Report(Path("x"), day(2026, 6, 30), "млн руб.", {"revenue": row("revenue", 100, 90, 0), "net_profit": row("net_profit", 80, 40, 5)}, [])
    assert [(d.label, d.now, d.before) for d in profit_drivers(report, [Page(1, text)])] == [
        ("Доход от продажи доли", 50, 0), ("Себестоимость", -60, -20), ("Расходы по кредитам", -10, -30)]
    report.rows["net_profit"] = row("net_profit", 85, 40, 5)
    assert profit_drivers(report, [Page(1, text)]) == []   # сумма строк не сошлась — не показываем


def test_groups_of_different_width():
    head = ("   За девять месяцев,   За три месяца,\n   закончившихся   закончившихся\n"
            "   30.09.2026  30.09.2025   30.09.2026  30.06.2026  30.09.2025\n")
    assert cut(head + "Выручка   61 399   68 326   23 415   20 547   23 491", date(2026, 9, 30))[-1] == "Выручка 61 399 68 326"


@pytest.mark.parametrize("raw,scan,expected", [
    ("Выручка  816'587  (153'487)", False, "Выручка  816 587  (153 487)"), ("ПАО «Х»: д'Артаньян, 5'12", False, "ПАО «Х»: д'Артаньян, 5'12"),
    ("Итого активы   1 917 820    1925 482", True, "Итого активы   1 917 820    1 925 482"), ("Себестоимость  (1710 253)", True, "Себестоимость  (1 710 253)"),
    ("Итого   1 925.482   1 843 135", True, "Итого   1 925 482   1 843 135"), ("Капитал   2 907 269    2 828'67 1", True, "Капитал   2 907 269    2 828 671"),
    ("Запасы   1925 482", False, "Запасы   1925 482"), ("1 января 2025 312 тыс.", True, "1 января 2025 312 тыс.")])
def test_thousands_separators(raw, scan, expected):
    """Апостроф — обычный разделитель; потерянный пробел восстанавливается только на скане и только однозначно."""
    assert tidy(raw, scan=scan) == expected


def test_forms_are_found_despite_logo_and_unusual_note_title():
    rows = "\n".join(f"Строка {i}     {i} 000     {i} 111" for i in range(1, 8))
    logo = Page(5, f"ПАО\nсокращенный консолидированный отчет о\nХБ     финансовом положении\n{rows}", ocr=True)
    note = Page(9, "Примечания к отчетности\n9. ФИНАНСОВЫЕ РАСХОДЫ\nПроценты по кредитам и займам      71 200     64 855\n"
                   "Проценты по обязательствам по аренде      939      942")
    found = find_pages([logo, note, Page(10, "Примечания к отчетности\nПроценты по кредитам капитализируются.")])
    assert found["balance"] == [logo] and found["note_interest"] == [note]


def test_equity_total_is_the_one_that_reconciles():
    page = Page(3, "Итого капитал, относящийся к акционерам     900     800\nИтого капитал     920     815\nИтого капитал и обязательства     1 500     1 400")
    rows = [Extracted(k, 3, k, D(a), D(b)) for k, a, b in (("equity_total", "900", "800"), ("non_current_liabilities", "300", "285"),
                                                          ("current_liabilities", "280", "300"), ("total_equity_and_liabilities", "1500", "1400"))]
    assert next(r for r in fix_equity_total(rows, [page]) if r.item_id == "equity_total").current == D("920")


def test_lost_equity_total_is_added_from_its_parts():
    parts = (("equity_parent", "900", "800"), ("non_controlling_interests", "20", "15"), ("non_current_liabilities", "300", "285"),
             ("current_liabilities", "280", "300"), ("total_equity_and_liabilities", "1500", "1400"))
    rows = [Extracted(k, 3, k, D(a), D(b)) for k, a, b in parts]
    for start in (rows, [*rows, Extracted("equity_total", 3, "Итого капитал", D(900), D(800))]):   # строки нет или взята чужая
        total = next(r for r in fix_equity_total(start, []) if r.item_id == "equity_total")
        assert (total.current, total.previous, total.label) == (D("920"), D("815"), "equity_parent + non_controlling_interests")
    wrong = [r if r.item_id != "non_controlling_interests" else Extracted(r.item_id, 3, r.label, D(50), D(15)) for r in rows]
    assert not [r for r in fix_equity_total(wrong, []) if r.item_id == "equity_total"]   # с балансом не сошлось — не складываем


def test_spoiled_closing_row_is_restored_by_movement():
    page = Page(7, "енежные сре   и их эквиваленты на конец периода      125     55")
    rows = [Extracted(k, 7, k, D(a), D(b)) for k, a, b in (("cash_opening", "178", "67"), ("cfo", "142", "107"), ("cfi", "-96", "-61"), ("cff", "-99", "-58"))]
    assert next(r for r in fix_cash_closing(rows, [page]) if r.item_id == "cash_closing").current == D("125")

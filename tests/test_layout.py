"""Таблицы с лишними колонками и безымянными итогами — без сети."""

from datetime import date
from decimal import Decimal as D

import pytest

from agent.extract.layout import LayoutError, label_totals, section_of, two_columns
from agent.extract.pdf_text import Page
from agent.extract.statements import Extracted, fix_cash_closing, split_interest, sum_cost_of_sales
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

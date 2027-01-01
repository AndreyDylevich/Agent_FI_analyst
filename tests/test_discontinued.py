"""Прекращённая деятельность: какие строки отчёта относятся к одному кругу компаний. Без сети и без модели."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from agent.checks import accounting
from agent.extract import discontinued
from agent.extract.layout import section_of
from agent.extract.pdf_text import Page
from agent.extract.statements import Extracted
from agent.pipeline import Report, profit_drivers, run_checks

INCOME = """Выручка                                                      2 000      1 900
Операционные расходы                                         (900)     (1 100)
Износ и амортизация                                          (200)       (180)
Операционная прибыль                                          900         620
Прибыль до налога на прибыль                                  900         620
Текущий налог на прибыль                                     (150)       (100)
Отложенный налог на прибыль                                   (30)        (20)
Итого расход по налогу на прибыль                            (180)       (120)
Чистая прибыль от продолжающейся деятельности                 720         500
Чистая прибыль от прекращенной деятельности                     -         200
Чистая прибыль                                                720         700
Чистая прибыль от продолжающейся деятельности, относящаяся к:
акционерам компании                                           700         490
неконтролирующим долям                                         20          10
Чистая прибыль, относящаяся к:
акционерам компании                                           700         685
неконтролирующим долям                                         20          15"""


def row(item, now, before, line, page=5):
    return Extracted(item, page, item, D(now), D(before), line)


def report(text=INCOME):
    rows = [row("revenue", 2000, 1900, 0), row("operating_profit", 900, 620, 3), row("profit_before_tax", 900, 620, 4), row("income_tax", 180, 120, 7),
            row("net_profit", 720, 500, 8), row("net_profit_parent", 700, 490, 12), row("d_and_a", 200, 260, 6, page=7)]
    return Report(Path("a.pdf"), date(2026, 6, 30), "млн руб.", {r.item_id: r for r in rows}, []), [Page(5, text)]


def test_profit_includes_gone_business_and_depreciation_does_not():
    r, pages = report()
    found = discontinued.read(r.rows, pages)
    assert {k: (v.current, v.previous) for k, v in found.items()} == {
        "held_for_resale_result": (0, 200), "net_profit": (720, 700), "net_profit_parent": (700, 685), "d_and_a": (200, 180)}
    note = discontinued.note(found, r.rows["d_and_a"], 2026)
    assert "денежный поток и капзатраты за 2025 год — вместе с ней" in note and "остатки на ту же дату прошлого года" in note


def test_nothing_changes_without_gone_business_or_without_proof():
    r, pages = report(INCOME.replace("от прекращенной деятельности                     -         200", "за период"))
    assert discontinued.read(r.rows, pages) == {}
    r, pages = report(INCOME.replace("Чистая прибыль                                                720         700", "Чистая прибыль     720         650"))
    assert discontinued.read(r.rows, pages) == {}   # сумма не сошлась — не гадаем


def test_label_split_into_two_lines():
    r, pages = report(INCOME.replace("Чистая прибыль от прекращенной деятельности                     -         200",
                                     "Чистая прибыль от прекращенной деятельности, за вычетом\nналога        -         200"))
    assert discontinued.read(r.rows, pages)["net_profit"].previous == 700


def test_income_printed_in_brackets_is_still_income():
    r, pages = report(INCOME.replace("деятельности                     -         200", "деятельности                     -        (200)"))
    assert discontinued.read(r.rows, pages)["held_for_resale_result"].previous == 200


def test_equality_counts_gone_business_only_when_it_is_named():
    r, pages = report()
    status = lambda: {c: k.status for c, k in run_checks(r) if k.rule.id == "net_profit"}
    r.rows["net_profit"] = replace(r.rows["net_profit"], previous=D(700))
    assert status() == {"current": accounting.OK, "previous": accounting.MISMATCH}   # обычная ошибка по-прежнему видна
    r.rows |= discontinued.read(report()[0].rows, pages)
    assert status() == {"current": accounting.OK, "previous": accounting.OK}


def test_drivers_skip_subtotals():
    r, pages = report()
    r.rows |= discontinued.read(r.rows, pages)
    labels = [d.label for d in profit_drivers(r, pages)]
    assert "Чистая прибыль от прекращенной деятельности" in labels and "Операционные расходы" in labels
    assert not any("продолжающейся" in x or x.startswith("Итого") for x in labels)


def test_section_without_heading_after_closed_section():
    lines = ["Краткосрочные обязательства", "Кредиторская задолженность  10  12", "Итого краткосрочные обязательства  10  12",
             "Задолженность по кредитам и займам  5  6", "Итого долгосрочные обязательства  5  6"]
    assert section_of(lines, 1) == "current_liabilities" and section_of(lines, 3) == "non_current_liabilities"

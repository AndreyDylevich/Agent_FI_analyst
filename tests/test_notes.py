"""Суммы из примечаний берутся, только если итог таблицы совпал со строкой основной формы. Без сети и без модели."""

from datetime import date
from decimal import Decimal as D

from agent.extract.notes import flow_depreciation, operating_impairment
from agent.extract.pdf_text import Page
from agent.extract.statements import Extracted

END = date(2024, 12, 31)
FORM = Page(10, """Отчет о совокупном доходе
                         2024 год     2023 год
Выручка от продаж          10 700        8 500
Операционные расходы       (9 200)      (8 900)
Прибыль от продаж           1 500         (400)""")
COSTS = Page(52, """Примечания к отчетности
                                               2024 год     2023 год
Амортизация                                       1 300          900
Убыток от обесценения нефинансовых активов          286        1 145
Прочие                                            7 614        6 855
Итого операционные расходы                        9 200        8 900""")
FLOW = Page(54, """Примечания к отчетности
                                               2024 год     2023 год
Прибыль до налогообложения                        1 600         (600)
Амортизация                                       1 377          982
Изменения в оборотном капитале                     (482)       1 914
Чистые денежные средства от операционной деятельности   2 495    2 296""")


def row(item, now, before, line, page=10, label=None):
    return Extracted(item, page, label or item, D(now), D(before), line)


def values(found):
    return {k: (r.page, r.current, r.previous) for k, r in found.items()}


def test_depreciation_is_taken_from_cash_flow_note_when_total_equals_cfo():
    rows = {"cfo": row("cfo", 2495, 2296, 3, page=11)}
    assert values(flow_depreciation(rows, [COSTS, FLOW], END)) == {"d_and_a": (54, D(1377), D(982))}   # не 1 300 из расходов
    assert flow_depreciation({"cfo": row("cfo", 2495, 2299, 3)}, [COSTS, FLOW], END) == {}   # прошлый год не сошёлся
    assert flow_depreciation(rows | {"d_and_a": row("d_and_a", 1, 1, 1)}, [FLOW], END) == {}


def test_impairment_is_taken_from_costs_note_when_total_equals_form():
    rows = {"operating_profit": row("operating_profit", 1500, -400, 4)}
    assert values(operating_impairment(rows, [FORM], [COSTS], END)) == {"impairment_noncurrent": (52, D(286), D(1145))}
    other = Page(52, COSTS.text.replace("9 200", "9 300"))
    assert operating_impairment(rows, [FORM], [other], END) == {}


def test_impairment_already_inside_depreciation_is_not_added_twice():
    """X5: «Амортизация и обесценение …» — 193 032, из них 5 721 — обесценение: вторая строка удвоила бы его в EBITDA."""
    rows = {"operating_profit": row("operating_profit", 1500, -400, 4),
            "d_and_a": row("d_and_a", 1586, 2045, 5, label="Амортизация и обесценение основных средств")}
    assert operating_impairment(rows, [FORM], [COSTS], END) == {}


def test_impairment_sign_follows_total():
    brackets = Page(52, COSTS.text.replace("  286        1 145", "(286)         145").replace("9 200        8 900", "(9 200)      (8 900)"))
    rows = {"operating_profit": row("operating_profit", 1500, -400, 4)}
    assert values(operating_impairment(rows, [FORM], [brackets], END)) == {"impairment_noncurrent": (52, D(286), D(-145))}   # расход и восстановление

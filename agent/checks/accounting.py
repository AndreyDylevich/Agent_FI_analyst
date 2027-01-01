"""Бухгалтерские равенства (docs/requirements.md, раздел 9). Одинаковы для всех компаний.

Каждое равенство: сумма слагаемых слева = значение справа. Допуск — только округление отчёта:
каждая показанная цифра могла быть округлена на половину единицы, поэтому допуск растёт с числом строк.
Если любого значения нет — «недостаточно_данных», а не «сошлось».
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping

OK, MISMATCH, INCOMPLETE = "сошлось", "расхождение", "недостаточно_данных"


@dataclass(frozen=True)
class Rule:
    """Равенство: Σ (знак × статья) = итог."""

    id: str
    name: str
    terms: tuple[tuple[int, str], ...]
    total: str
    optional: tuple[str, ...] = ()   # строка, которой в отчёте может не быть (например, курсовой эффект)


@dataclass(frozen=True)
class CheckResult:
    rule: Rule
    status: str
    difference: Decimal | None = None   # левая часть − итог, в единицах отчёта
    missing: tuple[str, ...] = ()


BALANCE_RULES = (
    Rule("assets_split", "Внеоборотные + оборотные активы = активы",
         ((1, "non_current_assets"), (1, "current_assets")), "total_assets"),
    Rule("balance_sides", "Активы = капитал и обязательства",
         ((1, "total_assets"),), "total_equity_and_liabilities"),
    Rule("liabilities_split", "Капитал + долгосрочные + краткосрочные обязательства = итог пассива",
         ((1, "equity_total"), (1, "non_current_liabilities"), (1, "current_liabilities")),
         "total_equity_and_liabilities"),
    Rule("equity_split", "Капитал акционеров + неконтролирующие доли = итого капитал",
         ((1, "equity_parent"), (1, "non_controlling_interests")), "equity_total"),
)

FLOW_RULES = (
    Rule("gross_profit", "Выручка − себестоимость = валовая прибыль",
         ((1, "revenue"), (-1, "cost_of_sales")), "gross_profit"),
    Rule("net_profit", "Прибыль до налога − налог = чистая прибыль",
         ((1, "profit_before_tax"), (-1, "income_tax")), "net_profit"),
    Rule("cash_movement", "Деньги на начало + CFO + CFI + CFF + влияние курсов = деньги на конец",
         ((1, "cash_opening"), (1, "cfo"), (1, "cfi"), (1, "cff"), (1, "fx_effect_on_cash")), "cash_closing",
         optional=("fx_effect_on_cash",)),
)

WITH_DISCONTINUED = Rule("net_profit", "Прибыль до налога − налог + прекращённая деятельность = чистая прибыль",
                         ((1, "profit_before_tax"), (-1, "income_tax"), (1, "held_for_resale_result")), "net_profit")
_BY_ID = {rule.id: rule for rule in BALANCE_RULES + FLOW_RULES}
FINANCIAL_RULES = (   # банки и биржи: активы не делятся на долгосрочные и краткосрочные
    _BY_ID["balance_sides"],
    Rule("liabilities_total", "Обязательства + капитал = итог пассива",
         ((1, "total_liabilities"), (1, "equity_total")), "total_equity_and_liabilities"),
    _BY_ID["equity_split"],
    Rule("net_profit", "Прибыль до налога − налог + результат компаний для перепродажи = чистая прибыль",
         ((1, "profit_before_tax"), (-1, "income_tax"), (1, "held_for_resale_result")), "net_profit", optional=("held_for_resale_result",)),
)


def check(rule: Rule, values: Mapping[str, Decimal | None], step: Decimal = Decimal("1")) -> CheckResult:
    """Проверяет одно равенство. step — единица округления отчёта (1 для «млн руб.» без дробей)."""
    names = [name for _, name in rule.terms] + [rule.total]
    missing = tuple(name for name in names if values.get(name) is None)
    if set(missing) - set(rule.optional):
        return CheckResult(rule, INCOMPLETE, missing=missing)
    # разница = Σ (знак × слагаемое) − итог
    difference = sum((sign * values[name] for sign, name in rule.terms if name not in missing), Decimal("0")) - values[rule.total]
    tolerance = step * len(names) / 2   # по половине единицы на каждую округлённую строку
    if abs(difference) <= tolerance:
        return CheckResult(rule, OK, difference, missing)
    # не сошлось, но необязательной строки не нашли — возможно, дело в ней
    return CheckResult(rule, INCOMPLETE if missing else MISMATCH, difference, missing)


def check_all(rules: tuple[Rule, ...], values: Mapping[str, Decimal | None],
              step: Decimal = Decimal("1")) -> list[CheckResult]:
    return [check(rule, values, step) for rule in rules]

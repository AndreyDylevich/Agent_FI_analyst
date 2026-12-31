"""Что сильно изменило показатель по данным самого отчёта: простая арифметика из строк отчёта, без догадок модели."""

import re
from decimal import Decimal

from agent.analysis.background import Change, base_date
from agent.metrics.data import UNIT_MULTIPLIERS
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import PeriodRule
from agent.numbers import bln
from agent.pipeline import Driver

SHARE = Decimal("0.2")   # строка заметна, если дала не меньше пятой части изменения показателя
# из чего складывается показатель: (часть, название, знак в формуле)
PARTS = {"fcf_simple": (("cfo", "операционный денежный поток", 1), ("capex", "капитальные затраты", -1)),
         "net_debt": (("debt_long_term", "долгосрочный долг", 1), ("debt_short_term", "краткосрочный долг", 1),
                      ("cash_and_equivalents", "денежные средства", -1)),
         # у банков и бирж: полученное минус уплаченное, поэтому видно, какая сторона сдвинула разницу
         "net_interest_income": (("interest_income", "процентные доходы", 1), ("interest_cost", "проценты к уплате", -1)),
         "net_fee_income": (("fee_income", "комиссии полученные", 1), ("fee_cost", "комиссии уплаченные", -1)),
         "total_income": (("net_interest_income", "чистый процентный доход", 1), ("net_fee_income", "чистый комиссионный доход", 1))}


def _moved(title: str, before: Decimal, now: Decimal) -> str:
    """«капитальные затраты: 94,2 → 124,2 млрд ₽»."""
    return f"{title}: {bln(before).removesuffix(' млрд')} → {bln(now)} ₽"


def _label(text: str) -> str:
    """Подпись строки отчёта внутри предложения: без «Итого» и без заглавных букв."""
    text = re.sub(r"^итого[:, ]+", "", text, flags=re.I)
    return text.lower() if text.isupper() else text[:1].lower() + text[1:]


def _lines(change: Change, drivers: list[Driver], unit: str) -> str | None:
    """Строки ОПУ, которые сдвинули прибыль в ту же сторону. Для операционной прибыли — только стоящие выше неё."""
    scale = UNIT_MULTIPLIERS[unit]
    delta = change.now - change.before
    found = [d for d in drivers if (d.now - d.before) * delta > 0 and abs(d.now - d.before) * scale >= SHARE * abs(delta)
             and (change.metric == "net_profit" or d.operating)
             and not (change.metric == "ebitda" and re.search("амортизац|обесцен", d.label.lower()))]   # в EBITDA их нет
    if not found:
        return None
    def shown(d: Driver) -> tuple[Decimal, Decimal]:
        # расход в обоих периодах — без минуса; если строка бывает и прибылью, и убытком, знак важен
        plain = d.before <= 0 and d.now <= 0 and "прибыл" not in d.label.lower()
        return tuple((abs(v) if plain else v) * scale for v in (d.before, d.now))
    return "; ".join(_moved(_label(d.label), *shown(d)) for d in found[:2])


def from_report(change: Change, engine: Engine, period: Period, drivers: list[Driver], unit: str) -> str | None:
    """Текст фактора или None, если из отчёта он не виден."""
    delta = change.now - change.before
    if change.metric in ("net_profit", "operating_profit", "ebitda"):
        return _lines(change, drivers, unit)
    if change.metric in PARTS:
        found = []
        for name, title, sign in PARTS[change.metric]:
            if change.stock:
                now, before = engine._stock(name, period.end).value, engine._stock(name, base_date(engine, period).end).value
            else:
                now, before = engine._flow(name, period).value, engine._flow(name, period.shift_years(-1)).value
            if None in (now, before):
                return None
            if (now - before) * sign * delta > 0 and abs(now - before) >= SHARE * abs(delta):
                found.append(_moved(title, before, now))
        return "; ".join(found) or None
    if change.metric == "equity_parent":
        base = base_date(engine, period)
        same = base.end == period.shift_years(-1).end   # между датами ровно год — нужна прибыль за 12 месяцев
        rule = PeriodRule.LTM if same else PeriodRule.FLOW
        profit = engine._resolve("net_profit_parent", rule, period).value   # капитал акционеров растёт на их часть прибыли
        profit = engine._resolve("net_profit", rule, period).value if profit is None else profit
        # капитал меняется на прибыль или убыток периода: годится, только если они дают не меньше половины изменения
        if profit is not None and profit * delta > 0 and abs(profit) >= abs(delta) / 2:
            return f"{'прибыль' if profit > 0 else 'убыток'} за {'12 месяцев' if same else 'период'} {bln(abs(profit))} ₽"
        # капитал уменьшают и дивиденды: называем их, если выплачено не меньше половины снижения
        paid = engine._resolve("dividends_paid", PeriodRule.LTM if same else PeriodRule.FLOW, period).value
        if delta < 0 and paid is not None and paid >= -delta / 2:
            return f"дивиденды, выплаченные за {'12 месяцев' if same else 'период'}, — {bln(paid)} ₽" + (f", прибыль за это время — {bln(profit)} ₽" if profit is not None and profit > 0 else "")
    if change.metric in ("debt_long_term", "debt_short_term"):
        other = "debt_short_term" if change.metric == "debt_long_term" else "debt_long_term"
        now, before = engine._stock(other, period.end).value, engine._stock(other, base_date(engine, period).end).value
        if None not in (now, before) and (now - before) * delta < 0 and abs(now - before) >= abs(delta) / 2:
            name = "краткосрочный" if other == "debt_short_term" else "долгосрочный"
            return (f"одновременно {name} долг {'вырос' if now > before else 'снизился'} на {bln(abs(now - before))} ₽: "
                    "возможно, у части долга изменился срок возврата")
    return None

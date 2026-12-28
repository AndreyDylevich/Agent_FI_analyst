"""Короткое сообщение для Telegram. Все числа подставляет Python."""

import re
from decimal import Decimal

from agent.analysis.alerts import find_alerts
from agent.config import line_items
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import MONEY_UNIT, REGISTRY, format_number, get

NAMES = {"Q1": "1 квартал", "H1": "1 полугодие", "9M": "9 месяцев", "FY": "год"}
FLOWS = (("revenue", "Выручка"), ("ebitda", "EBITDA"), ("operating_profit", "Операционная прибыль"),
         ("net_profit", "Чистая прибыль"), ("cfo", "Операционный денежный поток"), ("fcf_simple", "Свободный денежный поток"))
RATIOS = ("net_debt", "net_debt_to_ebitda", "net_debt_incl_leases_to_ebitda", "ebitda_interest_coverage",
          "ebitda_cash_interest_coverage",
          "short_term_debt_share", "cash_to_short_term_debt", "current_ratio")
# Если в группе есть банк, вклады и кредиты клиентов попадают в эти показатели и искажают их
BANK_DISTORTED = {"cfo", "fcf_simple", "current_ratio", "cash_to_short_term_debt"}


def _bln(value: Decimal | None) -> str:
    return "н/д" if value is None else format_number(value / 1000, MONEY_UNIT) + " млрд"


def _reason(text: str) -> str:
    """Причина простыми словами: без технических названий и повторов."""
    names = {k: v["name"] for k, v in line_items().items()} | {k: d.name for k, d in REGISTRY.items()}
    first = re.sub(r"\b[a-z]+(?:_[a-z0-9]+)*\b", lambda m: names.get(m[0], m[0]), text.split(";")[0])
    return first.replace("— показатель неприменим", "").strip()


def _change(now: Decimal | None, before: Decimal | None) -> str:
    """Процент — только при положительной базе; иначе показываем прошлое значение."""
    if now is None or before is None:
        return ""
    if before > 0 and now > 0:
        change = (now / before - 1) * 100
        return f" ({'+' if change >= 0 else ''}{format_number(change, '%')}% г/г)"
    return f" (год назад {_bln(before)})"


def build(name: str, engine: Engine, period: Period, notes: list[str], *, bank: bool = False) -> str:
    def star(metric: str) -> str:
        return " *" if bank and metric in BANK_DISTORTED else ""

    lines = [f"{name}: МСФО, {NAMES[period.kind]} {period.end.year}", ""]
    before = period.shift_years(-1)
    for item, title in FLOWS:
        now = engine._flow(item, period).value
        lines.append(f"• {title}: {_bln(now)}{_change(now, engine._flow(item, before).value)}{star(item)}")
    roe = engine.calculate("roe", period).result
    shown = f"{format_number(roe.value, '%')}%" if roe.value is not None else f"{roe.status.value.replace('_', ' ')} ({_reason(roe.reason)})"
    lines.append(f"• ROE за 12 месяцев: {shown}")
    lines += ["", f"Долг и ликвидность на {period.end:%d.%m.%Y}:"]
    for metric in RATIOS:
        d, r = get(metric), engine.calculate(metric, period).result
        if r.value is None:
            lines.append(f"• {d.name}: {r.status.value.replace('_', ' ')} ({_reason(r.reason)})")
        else:
            shown = _bln(r.value) if d.unit == MONEY_UNIT else f"{format_number(r.value, d.unit)}{d.unit}"
            lines.append(f"• {d.name}: {shown}{star(metric)}")
    alerts, unchecked = find_alerts(engine, period)
    doubtful = [a for a in alerts if star(a.metric)]
    alerts = [a for a in alerts if not star(a.metric)]
    lines += ["", "Тревожные сигналы:"]
    lines += [f"{'🔴' if a.severity == 'critical' else '🟠'} {a.message}" for a in alerts] or ["• по проверенным порогам нет"]
    if doubtful:
        lines.append("Ниже порога, но искажено банком: " + "; ".join(a.message for a in doubtful))
    if unchecked:
        lines.append(f"Не проверено (нет данных): {'; '.join(unchecked)}")
    if bank:
        lines.append("* с операциями банка группы: вклады и кредиты клиентов входят в показатель")
    if notes:
        lines += ["", "Оговорки:"] + [f"• {n}" for n in notes]
    return "\n".join(lines)

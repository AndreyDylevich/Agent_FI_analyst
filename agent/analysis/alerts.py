"""Количественные тревожные сигналы по порогам из config/thresholds.yaml."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from agent.config import load
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import MONEY_UNIT, REGISTRY, PeriodRule, format_number

CONDITIONS = {"gt": lambda v, t: v > t, "lt": lambda v, t: v < t, "le": lambda v, t: v <= t}


@dataclass(frozen=True)
class Alert:
    severity: str
    message: str
    value: Decimal
    metric: str
    means: str = ""      # что это значит, с числами компании
    leads_to: str = ""   # к чему может привести


def _means(signal: dict, value: Decimal) -> str:
    text = signal.get("means_negative") if value < 0 and signal.get("means_negative") else signal.get("means", "")
    return text.format(v=format_number(value, "x"), p=f"{(value * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)}",
                       m=money(abs(value) if signal["id"] == "negative_equity" else value))


def money(value: Decimal) -> str:
    """Рубли → «12,3 млрд ₽»."""
    return format_number(value / 1000, MONEY_UNIT) + " млрд ₽"


def find_alerts(engine: Engine, period: Period) -> tuple[list[Alert], list[str]]:
    """Возвращает сигналы и названия порогов, которые проверить не удалось: молчание не означает «всё хорошо»."""
    alerts, unchecked = [], []
    for signal in load("thresholds")["quantitative"]:
        name, condition = signal["metric"], CONDITIONS.get(signal["condition"])
        if condition is None:
            unchecked.append(signal["message"])   # сравнение с прошлым годом — когда будет история
            continue
        if name in REGISTRY:
            # EBITDA проверяется за 12 месяцев, остаточные показатели — на дату
            flow = REGISTRY[name].result_period is PeriodRule.FLOW
            value = engine.calculate(name, period.ltm() if flow else period).result.value
        else:
            value = engine._stock(name, period.end).value
        if value is None:
            unchecked.append(signal["message"])
        elif condition(value, Decimal(signal["threshold"])):
            alerts.append(Alert(signal["severity"], signal["message"], value, name, _means(signal, value),
                                signal.get("leads_to", "")))
    # если по показателю уже есть критический сигнал, более мягкий по нему же не повторяем
    critical = {a.metric for a in alerts if a.severity == "critical"}
    alerts = [a for a in alerts if a.severity == "critical" or a.metric not in critical]
    alerts.sort(key=lambda a: a.severity != "critical")
    return alerts, unchecked

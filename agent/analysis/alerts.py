"""Количественные тревожные сигналы по порогам из config/thresholds.yaml."""

from dataclasses import dataclass
from decimal import Decimal

from agent.config import load
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import REGISTRY, PeriodRule

CONDITIONS = {"gt": lambda v, t: v > t, "lt": lambda v, t: v < t, "le": lambda v, t: v <= t}


@dataclass(frozen=True)
class Alert:
    severity: str
    message: str
    value: Decimal
    metric: str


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
            alerts.append(Alert(signal["severity"], signal["message"], value, name))
    # если по показателю уже есть критический сигнал, более мягкий по нему же не повторяем
    critical = {a.metric for a in alerts if a.severity == "critical"}
    alerts = [a for a in alerts if a.severity == "critical" or a.metric not in critical]
    alerts.sort(key=lambda a: a.severity != "critical")
    return alerts, unchecked

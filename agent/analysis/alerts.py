"""Тревожные и позитивные сигналы по порогам из config/thresholds.yaml."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from agent.analysis.background import Change, base_date, flow_base
from agent.config import is_stock, line_items, load
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import MONEY_UNIT, REGISTRY, PeriodRule, format_number

CONDITIONS = {"gt": lambda v, t: v > t, "lt": lambda v, t: v < t, "le": lambda v, t: v <= t, "ge": lambda v, t: v >= t}


@dataclass(frozen=True)
class Alert:
    severity: str
    message: str
    value: Decimal | None
    metric: str
    means: str = ""      # что это значит, с числами компании
    leads_to: str = ""   # что это меняет для инвестора
    quote: str = ""      # дословно из отчёта
    source: tuple[str, str] | None = None   # название документа со страницей и ссылка


def _means(signal: dict, value: Decimal) -> str:
    text = signal.get("means_negative") if value < 0 and signal.get("means_negative") else signal.get("means", "")
    return text.format(v=format_number(value, "x"), p=f"{(value * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)}",
                       m=money(abs(value) if signal["id"] == "negative_equity" else value))


def money(value: Decimal) -> str:
    """Рубли → «12,3 млрд ₽»."""
    return format_number(value / 1000, MONEY_UNIT) + " млрд ₽"


def _value(engine: Engine, name: str, period: Period) -> Decimal | None:
    """Поток (EBITDA) — за 12 месяцев, остальное — на дату."""
    if name not in REGISTRY:
        return engine._stock(name, period.end).value
    flow = REGISTRY[name].result_period is PeriodRule.FLOW
    if flow_base(engine) != "revenue" and REGISTRY[name].unit == "%":
        flow = False   # у банков и бирж доли и ставки — с начала года: так же, как они показаны в отчёте
    return engine.calculate(name, period.ltm() if flow and period.kind != "FY" else period).result.value


def _concerns(signal: dict, engine: Engine) -> bool:
    """Сигнал для этой отрасли: у банка нет EBITDA, у завода — норматива капитала."""
    if signal["metric"] in REGISTRY and signal["metric"] not in engine.allowed:
        return False
    return signal.get("only") != "financial" or flow_base(engine) != "revenue"


def find_alerts(engine: Engine, period: Period) -> tuple[list[Alert], list[str]]:
    """Возвращает сигналы и названия порогов, которые проверить не удалось: молчание не означает «всё хорошо»."""
    alerts, unchecked, checked = [], [], set()
    for signal in load("thresholds")["quantitative"]:
        name, condition = signal["metric"], CONDITIONS.get(signal["condition"])
        if not _concerns(signal, engine):
            continue
        value = _value(engine, name, period)
        if signal["condition"] == "increase_gt":   # рост к прошлому году
            start = _value(engine, name, base_date(engine, period))
            value, condition = None if None in (value, start) else value - start, CONDITIONS["gt"]
        elif signal["condition"] == "lt_consecutive":   # тот же период в этом и в прошлом году
            value, before = (engine._flow(name, p).value for p in (period, period.shift_years(-1)))
            condition = CONDITIONS["lt"]
            if value is not None and (before is None or before >= Decimal(signal["threshold"])):
                value = None if before is None else before
        if value is None:
            unchecked.append((signal["message"], signal.get("one_of")))
            continue
        checked.add(signal.get("one_of"))
        if condition(value, Decimal(signal["threshold"])):
            alerts.append(Alert(signal["severity"], signal["message"], value, name, _means(signal, value),
                                signal.get("leads_to", "")))
    # если по показателю уже есть критический сигнал, более мягкий по нему же не повторяем
    critical = {a.metric for a in alerts if a.severity == "critical"}
    alerts = [a for a in alerts if a.severity == "critical" or a.metric not in critical]
    alerts.sort(key=lambda a: a.severity != "critical")
    # one_of — разные нормативы капитала об одном и том же: проверен хотя бы один, значит, вопрос закрыт
    return alerts, [message for message, group in unchecked if group is None or group not in checked]


def _improved(engine: Engine, signal: dict, period: Period, changes: dict[str, Change]) -> Decimal | None:
    """Число для текста, если условие позитивного сигнала выполнено, иначе None."""
    name, condition, change = signal["metric"], signal["condition"], changes.get(signal["metric"])
    if condition in ("sharp_up", "sharp_down"):   # сильное изменение: sharp_changes
        if change is None or (change.now > change.before) != (condition == "sharp_up"):
            return None
        return abs(change.now - change.before) if condition == "sharp_down" or change.now > 0 else None
    if condition == "turned_positive":
        items = line_items()
        if name in items and is_stock(items[name]):
            now, before = engine._stock(name, period.end).value, engine._stock(name, base_date(engine, period).end).value
        else:
            now, before = engine._flow(name, period).value, engine._flow(name, period.shift_years(-1)).value
        return now if None not in (now, before) and before < 0 < now else None
    limit = Decimal(signal["threshold"])
    if condition == "gt_consecutive":   # тот же период в этом и в прошлом году
        values = [engine._flow(name, p).value for p in (period, period.shift_years(-1))]
        return min(values) if None not in values and min(values) > limit else None
    value = _value(engine, name, period)
    if condition in ("decrease_gt", "increase_ge"):   # снижение или рост к той же дате прошлого года
        start = _value(engine, name, base_date(engine, period))
        value = None if None in (value, start) else start - value if condition == "decrease_gt" else value - start
        return value if value is not None and (value > limit if condition == "decrease_gt" else value >= limit) else None
    return value if value is not None and CONDITIONS[condition](value, limit) else None


def find_positive(engine: Engine, period: Period, changes: list[Change] = ()) -> list[Alert]:
    """Позитивные сигналы: только выполненные условия, по одному на показатель (первый в конфиге важнее)."""
    found, sharp = {}, {c.metric: c for c in changes}
    for signal in load("thresholds")["positive"]:
        value = _improved(engine, signal, period, sharp) if _concerns(signal, engine) else None
        if value is not None:
            found.setdefault(signal["metric"], Alert("positive", signal["message"], value, signal["metric"],
                                                     _means(signal, value), signal.get("leads_to", "")))
    return list(found.values())

"""Как числа показываются в отчётах: округление только здесь, при выводе."""

from decimal import ROUND_HALF_UP, Decimal

from agent.metrics.registry import MONEY_UNIT, format_number

NO_PERCENT = 1000   # изменение больше этого процента ничего не говорит: прошлое значение было близко к нулю


def change_percent(now: Decimal, before: Decimal) -> Decimal | None:
    """Изменение в процентах.

    Один знак: (|стало| / |было| − 1) × 100, поэтому выросший убыток — плюс, сократившийся — минус.
    Знак сменился: |стало − было| / |было| × 100, плюс — из минуса в плюс, минус — наоборот."""
    if before == 0:
        return None
    if now * before >= 0:
        change = (abs(now) / abs(before) - 1) * 100
    else:
        change = (now - before) / abs(before) * 100
    return change if abs(change) <= NO_PERCENT else None


def signed(value: Decimal, unit: str) -> str:
    """«+11,8%», «−0,4 п.п.»."""
    rounded = value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) + 0   # + 0 убирает «−0,0»
    return f"{'+' if rounded > 0 else ''}{rounded:f}{unit}".replace(".", ",", 1).replace("-", "−")


def bln(value: Decimal) -> str:
    """Рубли → «12,3 млрд». Ровно ноль — прочерк в отчёте: суммы за период не было."""
    return "0" if value == 0 else format_number(value / 1000, MONEY_UNIT) + " млрд"


def whole(value: Decimal) -> str:
    """До целого: «на 100 ₽ вкладов выдано 87 ₽ кредитов»."""
    return f"{value.quantize(Decimal(1), rounding=ROUND_HALF_UP) + 0:f}".replace("-", "−")


def ratio(value: Decimal, unit: str) -> str:
    """«35,6%», «1,82x», «45 дн.»."""
    digits = {"дн.": "1", "%": "0.1"}.get(unit, "0.01")
    shown = f"{value.quantize(Decimal(digits), rounding=ROUND_HALF_UP) + 0:f}"
    return shown.replace(".", ",").replace("-", "−") + {"дн.": " дн."}.get(unit, unit)

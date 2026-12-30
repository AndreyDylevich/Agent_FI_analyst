"""Столбики по годам для PDF: одна величина — один график, подпись значения у каждого столбика, без второй шкалы."""

from decimal import Decimal

from reportlab.graphics.shapes import Drawing, Line, Rect, String
from reportlab.lib.colors import HexColor

INK, MUTED, BAR, RULE = HexColor("#191919"), HexColor("#666666"), HexColor("#257de0"), HexColor("#c9c9c9")
TITLE, LABELS, TOP = 8.5, 7, 26


def _short(value: Decimal) -> str:
    """Подпись в млрд: крупные — без дробей, мелкие — с одним знаком."""
    shown = f"{value:,.0f}" if abs(value) >= 100 else f"{value:,.1f}"
    return shown.replace(",", " ").replace(".", ",").replace("-", "−")


def columns(title: str, points: list[tuple[str, Decimal | None]], width: float, height: float, fonts: tuple[str, str]) -> Drawing:
    """points: подпись периода → сумма в рублях. Нет значения — место остаётся пустым и подписано «нет»."""
    regular, bold = fonts
    drawing = Drawing(width, height)
    drawing.add(String(0, height - TITLE, title, fontName=bold, fontSize=TITLE, fillColor=INK))
    values = [None if v is None else v / Decimal(10 ** 9) for _, v in points]
    known = [v for v in values if v is not None]
    if not known:
        return drawing
    top, bottom = max(max(known), Decimal(0)), min(min(known), Decimal(0))
    below = 12 + (9 if bottom < 0 else 0)   # место для годов и подписей отрицательных столбиков
    room = height - TOP - below
    scale = Decimal(room) / ((top - bottom) or 1)
    zero = below + float(-bottom * scale)
    step = width / len(points)
    thick = min(step * 0.56, 24)
    for i, (label, value) in enumerate(zip([p[0] for p in points], values)):
        middle = step * (i + 0.5)
        drawing.add(String(middle, 1, label, fontName=regular, fontSize=LABELS, fillColor=MUTED, textAnchor="middle"))
        if value is None:
            drawing.add(String(middle, zero + 3, "нет", fontName=regular, fontSize=LABELS, fillColor=MUTED, textAnchor="middle"))
            continue
        size = float(abs(value) * scale)
        drawing.add(Rect(middle - thick / 2, zero if value >= 0 else zero - size, thick, max(size, 0.6), fillColor=BAR, strokeColor=None))
        place = zero + size + 3 if value >= 0 else zero - size - 8
        drawing.add(String(middle, place, _short(value), fontName=regular, fontSize=LABELS, fillColor=INK, textAnchor="middle"))
    drawing.add(Line(0, zero, width, zero, strokeColor=RULE, strokeWidth=0.6))
    return drawing

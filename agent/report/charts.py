"""Графики для PDF. Одна величина — один график, у каждого столбика подписано значение, второй шкалы нет.

columns — столбики по годам (один или два ряда), bars — сегменты строками, split — из чего складывается целое.
"""

from decimal import Decimal

from reportlab.graphics.shapes import Drawing, Line, Rect, String
from reportlab.lib.colors import HexColor, white
from reportlab.lib.utils import simpleSplit
from reportlab.pdfbase.pdfmetrics import stringWidth

from agent.metrics.registry import MONEY_UNIT

INK, MUTED, RULE = HexColor("#191919"), HexColor("#666666"), HexColor("#c9c9c9")
SERIES = (HexColor("#257de0"), HexColor("#f47230"), HexColor("#00b894"))   # порядок постоянный: соседние цвета различают и дальтоники
TITLE, LABELS = 8.5, 7
TOP = 26        # от верха до самого высокого столбика: заголовок и подпись значения
GAP = 1.5       # просвет между соседними столбиками

Points = list[tuple[str, Decimal | None]]
Fonts = tuple[str, str]   # обычный и жирный


def label(value: Decimal, unit: str = MONEY_UNIT) -> str:
    """Подпись у столбика: суммы — в млрд; крупные числа без дробей, мелкие с одним знаком."""
    number = value / Decimal(10 ** 9) if unit == MONEY_UNIT else value
    shown = f"{number:,.0f}" if abs(number) >= 100 or number == 0 else f"{number:,.1f}"
    if not shown.strip("-0."):
        shown = "0"   # «−0,0»
    return shown.replace(",", " ").replace(".", ",").replace("-", "−") + (unit if unit in ("%", "x") else "")


def _text(drawing: Drawing, x: float, y: float, text: str, font: str, size: float = LABELS, color=INK, anchor: str = "middle") -> None:
    drawing.add(String(x, y, text, fontName=font, fontSize=size, fillColor=color, textAnchor=anchor))


def _key(drawing: Drawing, x: float, y: float, name: str, color, font: str) -> float:
    """Цветной квадратик с названием. Возвращает, где закончилась подпись."""
    drawing.add(Rect(x, y, 6, 6, fillColor=color, strokeColor=None))
    _text(drawing, x + 9, y + 0.5, name, font, color=MUTED, anchor="start")
    return x + 9 + stringWidth(name, font, LABELS) + 12


def columns(title: str, points: Points, width: float, height: float, fonts: Fonts, unit: str = MONEY_UNIT,
            second: Points | None = None, names: tuple[str, str] = ("", "")) -> Drawing:
    """points: подпись периода → число. Нет числа — место пустое, подписано «нет». second — второй ряд в той же единице, names — легенда."""
    regular, bold = fonts
    drawing = Drawing(width, height)
    _text(drawing, 0, height - TITLE, title, bold, TITLE, anchor="start")
    rows = [points] + ([second] if second else [])
    known = [v for row in rows for _, v in row if v is not None]
    if not known:
        return drawing
    if second:
        x = 0.0
        for name, color in zip(names, SERIES):
            x = _key(drawing, x, height - TITLE - 12, name, color, regular)
    top, bottom = max(max(known), Decimal(0)), min(min(known), Decimal(0))
    below = 12 + (9 if bottom < 0 else 0)   # место для годов и подписей отрицательных столбиков
    room = height - TOP - below - (10 if second else 0)
    scale = Decimal(room) / ((top - bottom) or 1)
    zero = below + float(-bottom * scale)
    step = width / len(points)
    thick = min(step * (0.8 if second else 0.56) / len(rows), 24)
    for i, (period, _) in enumerate(points):
        _text(drawing, step * (i + 0.5), 1, period, regular, color=MUTED)
        if all(row[i][1] is None for row in rows):
            _text(drawing, step * (i + 0.5), zero + 3, "нет", regular, color=MUTED)
        for k, row in enumerate(rows):
            value = row[i][1]
            if value is None:
                continue
            middle = step * (i + 0.5) + (k - (len(rows) - 1) / 2) * (thick + GAP)
            size = float(abs(value) * scale)
            if value != 0:
                drawing.add(Rect(middle - thick / 2, zero if value >= 0 else zero - size, thick, max(size, 0.6), fillColor=SERIES[k], strokeColor=None))
            _text(drawing, middle, zero + size + 3 if value >= 0 else zero - size - 8, label(value, unit), regular, LABELS - 0.5 * (len(rows) - 1))
    drawing.add(Line(0, zero, width, zero, strokeColor=RULE, strokeWidth=0.6))
    return drawing


def bars(rows: list[tuple[str, Decimal | None, Decimal | None]], heads: tuple[str, str], width: float, fonts: Fonts) -> Drawing:
    """Сегменты строками: слева название, рядом две полосы в своих колонках — выручка и прибыль. heads[1] пусто — колонка одна."""
    regular, bold = fonts
    side, line = width * 0.27, 17.0
    panels = [h for h in heads if h]
    room = (width - side) / len(panels)
    drawing = Drawing(width, line * len(rows) + 16)
    for k, head in enumerate(panels):
        x, values = side + k * room, [row[k + 1] for row in rows if row[k + 1] is not None]
        _text(drawing, x, drawing.height - TITLE, head, bold, TITLE, anchor="start")
        low, high = min([*values, Decimal(0)]), max([*values, Decimal(0)])
        left = 32 if low < 0 else 0                        # место для подписи отрицательной полосы
        scale = Decimal(room - 44 - left) / ((high - low) or 1)
        zero = x + left + float(-low * scale)
        for i, row in enumerate(rows):
            y, value = drawing.height - 16 - line * (i + 1) + 4, row[k + 1]
            if value is None:
                continue
            size = float(abs(value) * scale)
            if value != 0:
                drawing.add(Rect(zero if value > 0 else zero - size, y, max(size, 0.6), 10, fillColor=SERIES[0], strokeColor=None))
            _text(drawing, zero + size + 3 if value >= 0 else zero - size - 3, y + 2.5, label(value), regular, anchor="start" if value >= 0 else "end")
        drawing.add(Line(zero, 0, zero, drawing.height - 16, strokeColor=RULE, strokeWidth=0.6))
    for i, row in enumerate(rows):
        lines = simpleSplit(row[0], regular, LABELS, side - 8)
        lines = lines[:2] if len(lines) < 3 else [lines[0], lines[1].rstrip(" ,;") + "…"]
        for n, part in enumerate(lines):
            _text(drawing, 0, drawing.height - 16 - line * (i + 1) + (6.5 if len(lines) == 1 else 10 - 8 * n), part, regular, anchor="start")
    return drawing


def split(title: str, parts: list[tuple[str, Decimal]], width: float, fonts: Fonts) -> Drawing:
    """Целое из частей одной полосой. Часть, в которую подпись не помещается, называет сумму в легенде."""
    regular, bold = fonts
    drawing, total, x = Drawing(width, 58), sum((v for _, v in parts), Decimal(0)), 0.0
    _text(drawing, 0, drawing.height - TITLE, title, bold, TITLE, anchor="start")
    legend = 0.0
    for (name, value), color in zip(parts, SERIES):
        size, text = float(value / total) * (width - 2 * (len(parts) - 1)), label(value)
        drawing.add(Rect(x, 16, max(size, 0.6), 24, fillColor=color, strokeColor=None))
        fits = stringWidth(text, bold, 8) + 12 <= size
        if fits:
            _text(drawing, x + 6, 25, text, bold, 8, white, "start")
        legend = _key(drawing, legend, 2, name if fits else f"{name}: {text}", color, regular)
        x += size + 2
    return drawing

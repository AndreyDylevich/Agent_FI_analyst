"""Официальные таблицы компании в Excel → такие же страницы текста, как из PDF.

Компании публикуют формы МСФО и в виде таблиц со многими кварталами. Берутся только листы с балансом, ОПУ и ОДДС
и только две колонки: последняя отчётная дата и прошлый год (для баланса — 31 декабря). Если ОПУ дан по кварталам,
показатель с начала года складывает Python: 9 месяцев = 1 кв. + 2 кв. + 3 кв. Дальше работает общий путь.
Остатки на ту же дату прошлого года, если колонка есть, отдаёт year_ago: в отчёте остатки сравниваются именно с ней.
"""

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import openpyxl

from agent.extract.pdf_text import FORMS, Page, flat

MONTH_NAMES = {3: "марта", 6: "июня", 9: "сентября", 12: "декабря"}
LAST_DAY = {3: 31, 6: 30, 9: 30, 12: 31}
QUARTER = re.compile(r"(?:q([1-4])|([1-4]) ?кв)\.? ?['’]?(\d{4}|\d{2})")
YEAR_TO_DATE = re.compile(r"(3|6|9|12) ?[мm](?:ес\w*)?\.? ?['’]?(\d{4}|\d{2})")   # «9М 2026», «9 мес. 2026», «9М'26»; буква бывает и латинской

# колонка: ("stock", год, месяц), ("ytd", год, месяц) или ("quarter", год, квартал)
Column = tuple[str, int, int]


def column_of(cell: object) -> Column | None:
    """Что за период в шапке колонки; None — это не период."""
    if isinstance(cell, (datetime, date)):
        return ("stock", cell.year, cell.month) if cell.month in MONTH_NAMES else None
    text = flat(str(cell)) if cell is not None else ""
    if m := QUARTER.fullmatch(text):
        return "quarter", int(m[3][-2:]) + 2000, int(m[1] or m[2])
    if m := YEAR_TO_DATE.fullmatch(text):
        return "ytd", int(m[2][-2:]) + 2000, int(m[1])
    return ("ytd", int(text), 12) if re.fullmatch(r"20\d\d", text) else None


def _number(cell: object) -> Decimal | None:
    return Decimal(str(cell)) if isinstance(cell, (int, float)) and not isinstance(cell, bool) else None


def _value(row: tuple, columns: dict[Column, int], kind: str, year: int, month: int) -> Decimal | None:
    """Значение на дату или с начала года. Нет готовой колонки — сумма кварталов, но только если есть все."""
    if (kind, year, month) in columns:
        return _number(row[columns[kind, year, month]])
    parts = [columns.get(("quarter", year, q)) for q in range(1, month // 3 + 1)]
    values = [_number(row[i]) if i is not None else None for i in parts]
    # формула: с начала года = Σ кварталов
    return sum(values, Decimal("0")) if values and None not in values else None


def _whole(value: Decimal) -> Decimal:
    """Целые единицы отчёта: доли в таблицах — остаток от сведения кварталов."""
    return value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def _shown(value: Decimal | None) -> str:
    """Как в отчёте: целые единицы, расход в скобках."""
    if value is None or value == 0:
        return "-"
    text = f"{abs(_whole(value)):,}".replace(",", " ")
    return f"({text})" if value < 0 else text


def _table(rows: list[tuple]) -> tuple[list[str], dict[int, tuple[Decimal, Decimal]]] | None:
    """Строки формы текстом и остатки по номеру строки: (на отчётную дату, на ту же дату прошлого года)."""
    head = flat(" ".join(str(c) for r in rows[:4] for c in r if isinstance(c, str)))
    if not any(re.search(p, head) for p in FORMS.values()):
        return None
    top = next((i for i, r in enumerate(rows[:12]) if sum(column_of(c) is not None for c in r) >= 2), None)
    if top is None:
        return None
    columns = {c: i for i, cell in enumerate(rows[top]) if (c := column_of(cell))}
    kind = "stock" if any(k == "stock" for k, _, _ in columns) else "ytd"
    year, month = max((y, m * 3 if k == "quarter" else m) for k, y, m in columns)
    before = (year - 1, 12) if kind == "stock" else (year - 1, month)
    first, past = min(columns.values()), {}
    lines = [str(c).strip() for r in rows[:top + 1] for c in r[:first] if isinstance(c, str) and c.strip()]
    lines.append("   ".join(["", *(f"{LAST_DAY[m]} {MONTH_NAMES[m]} {y}" for y, m in ((year, month), before))]))
    for row in rows[top + 1:]:
        label = " ".join(str(c).strip() for c in row[:first] if isinstance(c, str) and c.strip())
        if not label:
            continue
        now, old = _value(row, columns, kind, year, month), _value(row, columns, kind, *before)
        if now is None and old is None:
            lines.append(label)   # заголовок раздела
        # доли единицы — рентабельность и прибыль на акцию, а не суммы отчёта
        elif max(abs(now or 0), abs(old or 0)) >= 1 or not (now or old):
            if kind == "stock" and month != 12 and (ago := _value(row, columns, kind, year - 1, month)) is not None:
                past[len(lines)] = _whole(now or Decimal(0)), _whole(ago)
            lines.append(f"{label}    {_shown(now)}    {_shown(old)}")
    return lines, past


def _forms(path: Path) -> dict[int, tuple[list[str], dict[int, tuple[Decimal, Decimal]]]]:
    """Листы с формами отчётности: номер листа книги (с единицы) → таблица."""
    book = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        sheets = [list(sheet.iter_rows(values_only=True)) for sheet in book]
    finally:
        book.close()
    return {n: table for n, rows in enumerate(sheets, 1) if (table := _table(rows))}


def read_excel(path: Path) -> list[Page]:
    """Номер страницы = номер листа книги."""
    return [Page(n, "\n".join(lines)) for n, (lines, _) in _forms(path).items()]


def year_ago(path: Path) -> dict[tuple[int, int], tuple[Decimal, Decimal]]:
    """Остатки на ту же дату прошлого года: (лист, номер строки) → (на отчётную дату, год назад). Пусто — такой колонки нет."""
    return {(n, line): pair for n, (_, past) in _forms(path).items() for line, pair in past.items()}

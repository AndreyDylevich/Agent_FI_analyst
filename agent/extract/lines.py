"""Строки отчёта о прибылях подряд: подпись и два числа. Разбор доказывает арифметика, а не вид таблицы.

Строка, равная сумме нескольких строк над ней в обеих колонках, — промежуточный итог. Остальные строки вместе должны дать чистую
прибыль, тоже в обеих колонках: только тогда разбору можно верить и складывать строки по смыслу (расходы, резервы). Так читаются
отчёты банков и бирж, где расходы и резервы показаны несколькими строками и общего итога у них нет.
"""

import re
from dataclasses import dataclass
from decimal import Decimal

from agent.extract.layout import DAY, NUMBER, header_years
from agent.extract.pdf_text import Page, flat

DETAIL = "•"   # «- по средствам клиентов»: расшифровка строки выше
PROFIT = r"^(?:чистая )?(?:прибыль|\(?убыток\)?)(?: ?/ ?\(?(?:убыток|прибыль)\)?)?(?: за (?:период|год|отчетный период))?$|^net profit$|^profit for the (?:period|year)$"


@dataclass(frozen=True)
class Row:
    """Строка со знаком отчёта: доход > 0, расход < 0."""

    label: str
    now: Decimal
    before: Decimal
    page: int
    line: int


def _read(raw: str) -> Decimal:
    digits = re.sub(r"\D", "", raw)
    return (-1 if raw.strip()[0] in "(-−–" else 1) * Decimal(digits) if digits else Decimal(0)


def _words(line: str) -> str:
    """Подпись без чисел, номеров примечаний и колонки «Изменение» с процентами."""
    mark = f"{DETAIL} " if re.match(r"\s*[-–—•»]\s+[^\W\d]", line) else ""
    text = re.sub(r"\*+|[-−–]?\d+[,.]\d+\s?%|\bн\.п\.", " ", line)
    text = re.sub(r"\s\d{1,2}(?:,\s?\d{1,2})*,?(?=\s{2,}|\s*$)", " ", NUMBER.sub(" ", text))
    return mark + " ".join(text.split()).strip(" ,=•»")


def rows_of(page: Page, *, details: bool = False) -> list[Row]:
    """Все строки с двумя числами; подпись в несколько строк собирается целиком. Расшифровки («- по кредитам») — только с details."""
    found, pending = [], []
    for index, line in enumerate(page.text.splitlines()):
        if not line.strip() or len(header_years(line)) >= 2 or DAY.search(line):   # пустые строки и шапка с датами
            continue
        cells = NUMBER.findall(line)
        words = _words(line)
        if len(cells) < 2 or not re.search(r"\s{2,}\S+(?:[ \u00a0]\d{3})*\)?\s*$", line):
            pending = [] if words.endswith(":") else [*pending, words]
            continue
        # начало подписи — ближайшая строка выше с заглавной буквы или с тире; если сама строка начинается с заглавной, она и есть начало
        own = words[:1].isupper() or words[:1] in ("(", DETAIL) or not pending
        label = words
        if not own:
            start = next((i for i in range(len(pending) - 1, -1, -1) if re.match(r"[А-ЯЁA-Z(•]", pending[i])), 0)
            label = " ".join([*pending[start:], words])
        pending = []
        if label.startswith(DETAIL) and not details:
            continue
        now, before = (_read(c) for c in cells[-2:])
        found.append(Row(label, now, before, page.number, index))
    return found


def _is_sum(row: Row, parts: list[Row]) -> bool:
    slack = Decimal(len(parts) + 1) / 2   # каждая строка могла быть округлена на половину единицы
    return all(abs(sum(getattr(p, c) for p in parts) - getattr(row, c)) <= slack for c in ("now", "before"))


def split_totals(rows: list[Row]) -> tuple[list[Row], list[Row]]:
    """Делит строки на слагаемые и промежуточные итоги: итог равен сумме последних двух или более слагаемых."""
    parts, totals = [], []
    for row in rows:
        if any(_is_sum(row, parts[start:]) for start in range(len(parts) - 1)) and (row.now or row.before):
            totals.append(row)
        else:
            parts.append(row)
    return parts, totals


def income_rows(pages: list[Page], profit: tuple[Decimal, Decimal] | None = None) -> tuple[list[Row], list[Row]] | None:
    """Слагаемые и итоги отчёта о прибылях до чистой прибыли включительно. None — сумма не сошлась, верить разбору нельзя."""
    for page in pages:
        rows = rows_of(page)
        ends = [i for i, r in enumerate(rows) if re.search(PROFIT, flat(r.label).strip(" .*")) or profit == (r.now, r.before)]
        for end in reversed(ends):
            parts, totals = split_totals(rows[:end + 1])
            if len(parts) >= 5 and totals and totals[-1] is rows[end] and _is_sum(rows[end], parts):
                return parts, totals
    return None

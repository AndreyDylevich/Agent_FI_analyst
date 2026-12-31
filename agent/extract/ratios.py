"""Показатели в процентах, которые компания считает сама: процентная маржа, доля неработающих кредитов, покрытие резервами.

Числа читает Python, модель не нужна. Из таблицы релиза число берётся, только если разница «сейчас − год назад» совпала с напечатанной в п.п.;
из таблицы Excel — если колонка подписана нужным периодом, а ячейка хранится как процент. Какие показатели искать — metrics в config/industries.yaml.
"""

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl

from agent.extract.excel import column_of
from agent.extract.pdf_text import Page, flat

PERCENT = r"[-−–]?\d+(?:[.,]\d+)?"
TRIPLE = re.compile(rf"({PERCENT}) ?%\s+({PERCENT}) ?%\s+([+\-−–]?\d+(?:[.,]\d+)?) ?п\. ?п\.")   # «7,0%  7,2%  -0.2 п.п.»
YEAR_TO_DATE = r"\b(?:3|6|9|12) ?(?:[mм]\b|мес)"
QUARTER, DAY = r"\b(?:i{1,3}|iv|[1-4]) ?кв", r"\b3[01] (?:мар|июн|сен|дек)"
AROUND = 2   # сколько соседних строк без чисел может занимать подпись


def _number(raw: str) -> Decimal:
    return Decimal(raw.replace(",", ".").replace("−", "-").replace("–", "-").replace("+", ""))


def _label(lines: list[str], index: int) -> str:
    """Подпись строки: в узкой колонке она переносится вверх и вниз — «Чистая / процентная 12,0% … / маржа»."""
    def near(step: int) -> list[str]:
        found = []
        for i in range(index + step, index + step * (AROUND + 1), step):
            if not 0 <= i < len(lines) or not lines[i].strip() or re.search(r"\d", lines[i]):
                break
            found.append(lines[i].strip())
        return found
    own = re.split(rf"\s{{2,}}|(?={PERCENT} ?%)", lines[index].strip())[0]
    return " ".join([*reversed(near(-1)), own if not re.match(PERCENT, own) else "", *near(1)])


def _place(lines: list[str], index: int, kind: str) -> int | None:
    """Где в строке стоит нужный период: по ближайшей шапке выше. None — такого периода в таблице нет."""
    for line in reversed(lines[:index]):
        low = line.lower().replace("ё", "е")
        if found := re.search(YEAR_TO_DATE, low):
            return found.start()
        if re.search(DAY, low):
            return 0    # остатки на дату: первая тройка — «сейчас, год назад, изменение»
        if re.search(QUARTER, low) and not TRIPLE.search(line):
            return 0 if kind == "Q1" else None   # таблица только по кварталам
    return None


def from_pages(pages: list[Page], metrics: list[dict], kind: str) -> list[tuple[dict, Decimal, Decimal, str, int]]:
    """Показатель, сейчас, год назад, строка таблицы, страница."""
    found: dict[str, tuple] = {}
    wanted = [m for m in metrics if m.get("unit") == "%"]
    for page in pages:
        lines = page.text.splitlines()
        for index, line in enumerate(lines):
            triples = [(m.start(), *map(_number, m.groups())) for m in TRIPLE.finditer(line)]
            triples = [t for t in triples if abs(t[1] - t[2] - t[3]) <= Decimal("0.15")]   # каждое из трёх чисел округлено до 0,1
            if not triples:
                continue
            label = _label(lines, index)
            metric = next((m for m in wanted if m["id"] not in found and re.search(m["words"], flat(label))), None)
            place = _place(lines, index, kind) if metric else None
            if place is not None:
                _, now, before, _ = min(triples, key=lambda t: abs(t[0] - place))
                found[metric["id"]] = (metric, now, before, f"{label}: {' '.join(line.split())}"[:300], page.number)
    return list(found.values())


def from_book(path: Path, metrics: list[dict], end: date) -> list[tuple[dict, Decimal, Decimal | None, str, int]]:
    """То же из таблиц Excel: колонка с начала года, а у остатков — на отчётную дату. Квартальные колонки не берутся."""
    found: dict[str, tuple] = {}
    wanted = [m for m in metrics if m.get("unit") == "%"]
    book = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        for number, sheet in enumerate(book, 1):
            columns: dict = {}
            for row in sheet.iter_rows():
                periods = {c: i for i, cell in enumerate(row) if (c := column_of(cell.value))}
                if len(periods) >= 2:
                    columns = periods
                    continue
                label = next((" ".join(str(c.value).split()) for c in row if isinstance(c.value, str) and c.value.strip()), "")
                metric = next((m for m in wanted if m["id"] not in found and label and re.search(m["words"], flat(label))), None)
                if metric is None:
                    continue
                for kind in ("ytd", "stock"):
                    cells = [row[i] if (i := columns.get((kind, year, end.month))) is not None and i < len(row) else None for year in (end.year, end.year - 1)]
                    now, before = (Decimal(str(c.value)) * 100 if c is not None and isinstance(c.value, (int, float)) and "%" in (c.number_format or "") else None for c in cells)
                    if now is not None:
                        found[metric["id"]] = (metric, now.normalize() + 0, before.normalize() + 0 if before is not None else None, label, number)
                        break
    finally:
        book.close()
    return list(found.values())

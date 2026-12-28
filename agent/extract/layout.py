"""Приведение таблиц отчёта к одному виду: две колонки «текущий период, прошлый период».

В отчётах бывает 3 колонки (2025, 2024, 2023) или 4 (девять месяцев и три месяца за два года).
Лишние колонки убираются здесь, до модели и проверок, чтобы никто не взял число не за тот период.
Если понять колонки нельзя, числа таблицы становятся недоступны: лучше пропуск, чем чужой период.
"""

import re
from dataclasses import replace
from datetime import date

from agent.extract.pdf_text import Page, flat

NUMBER = re.compile(r"(?<![\w.,])\(?[-−–]?\d{1,3}(?:[ ,\u00a0]\d{3})+\)?(?![\w%])|(?<![\w.,])\(?\d+\)?(?![\w.,%])"
                    r"|(?<=\s)[-−–](?=\s|$)")
# ячейка таблицы: число или прочерк, отделённые двумя и более пробелами
CELL = re.compile(r"(?<=\s\s)(\([-−–]?\d(?:[ \u00a0,.]?\d)*\)|[-−–]?\d(?:[ \u00a0,.]?\d)*|[-−–])(?=\s\s|\s*$)")
YEAR_CELL = re.compile(r"(?:.*\s)?(20\d{2})(?:\s?г(?:\.|ода?)?)?")
DURATIONS = {"три": 3, "шесть": 6, "девять": 9, "двенадцать": 12, "3": 3, "6": 6, "9": 9, "12": 12}
DURATION = re.compile(r"\b(три|шесть|девять|двенадцать|3|6|9|12) месяц")
SECTIONS = {
    "non_current_assets": r"внеоборотные активы|долгосрочные активы|non-current assets",
    "current_assets": r"оборотные активы|краткосрочные активы|current assets",
    "equity": r"капитал(?: и резервы)?|собственный капитал|equity|capital and reserves",
    "non_current_liabilities": r"долгосрочные обязательства|non-current liabilities",
    "current_liabilities": r"краткосрочные обязательства|current liabilities",
}


class LayoutError(ValueError):
    pass


def header_years(line: str) -> list[int]:
    """Годы в шапке таблицы: «Прим.   2025   2024   2023» → [2025, 2024, 2023]."""
    cells = [YEAR_CELL.fullmatch(c) for c in re.split(r"\s{2,}", line.strip())]
    return [int(m[1]) for m in cells if m]


def choose_columns(years: list[int], above: list[str], end: date) -> tuple[int, int] | None:
    """Номера колонок с начала года до отчётной даты: текущий год и прошлый. None — определить нельзя."""
    now = [i for i, y in enumerate(years) if y == end.year]
    before = [i for i, y in enumerate(years) if y == end.year - 1]
    if len(now) == 1 and len(before) == 1:
        return now[0], before[0]
    if len(now) != len(before) or not now:
        return None
    # годы повторяются — выбираем группу по длительности: «девять месяцев | три месяца»
    for line in reversed(above):
        spans = [DURATIONS[d] for d in DURATION.findall(flat(line))]
        if len(spans) < 2:
            continue
        if len(spans) == len(years):   # длительность указана над каждой колонкой
            pick = [[i for i in group if spans[i] == end.month] for group in (now, before)]
        elif len(spans) == len(now) and all(b == n + 1 for n, b in zip(now, before)):   # над парой колонок
            pick = [[group[i] for i, s in enumerate(spans) if s == end.month] for group in (now, before)]
        else:
            return None
        return (pick[0][0], pick[1][0]) if len(pick[0]) == len(pick[1]) == 1 else None
    return None


def two_columns(page: Page, end: date, *, strict: bool = True) -> Page:
    """Оставляет в таблицах страницы две нужные колонки. Обычные двухколоночные таблицы не меняются.
    strict=False — для примечаний: на странице бывают посторонние широкие таблицы."""
    lines, count, pick, header_seen = page.text.splitlines(), 2, (0, 1), False
    result, wide = [], 0
    for index, line in enumerate(lines):
        years = header_years(line)
        if len(years) >= 2:
            header_seen, count = True, len(years)
            pick = (0, 1) if count == 2 else choose_columns(years, lines[max(0, index - 5):index], end)
            result.append(line)
            continue
        cells = list(CELL.finditer(line))
        if not header_seen and len(cells) >= 3 and all(len(re.sub(r"\D", "", c[0])) > 3 for c in cells[-3:]):
            wide += 1
        if count > 2 and len(cells) >= 2:
            if pick is None or len(cells) < count:
                line = line[:cells[0].start()].rstrip()   # строка не разобрана — без чисел её не примут
            else:
                values = cells[-count:]
                line = f"{line[:values[0].start()].rstrip()}    {values[pick[0]][0]}    {values[pick[1]][0]}"
        result.append(line)
    if strict and wide >= 5:
        raise LayoutError(f"стр. {page.number}: в таблице больше двух колонок, а шапка с годами не распознана")
    return replace(page, text="\n".join(result))


def label_totals(page: Page) -> Page:
    """Итог раздела баланса без подписи получает её по заголовку раздела: «Оборотные активы: … 653 688»
    → «Итого Оборотные активы 653 688». Правильность итога потом подтверждают бухгалтерские равенства."""
    heading, result = None, []
    for line in page.text.splitlines():
        text = flat(line).rstrip(":")
        if any(re.fullmatch(p, text) for p in SECTIONS.values()):
            heading = line.strip().rstrip(":")
        elif heading and not re.search(r"[^\W\d_]", line) and len(NUMBER.findall(line)) == 2:
            line, heading = f"Итого {heading}    {line.strip()}", None
        result.append(line)
    return replace(page, text="\n".join(result))


def section_of(lines: list[str], index: int) -> str | None:
    """Раздел баланса: заголовок выше строки, а если заголовков нет — ближайший итог раздела ниже."""
    def name_of(line: str) -> str | None:
        text = flat(line).rstrip(":")
        return next((n for n, p in SECTIONS.items() if re.fullmatch(p, text)), None)

    for line in reversed(lines[:index]):
        if name := name_of(line):
            if name != "equity":
                return name
            break   # после капитала идут обязательства; если их заголовков нет, смотрим на итоги ниже
    for line in lines[index + 1:]:
        if NUMBER.search(line) and (name := name_of(re.sub(r"^\s*итого\s+", "", NUMBER.sub(" ", line), flags=re.I))):
            return name
    return None

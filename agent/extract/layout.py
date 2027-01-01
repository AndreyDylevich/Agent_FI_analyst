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
                    r"|(?<=\s)[-−–—](?=\s|$)")
# ячейка таблицы: число или прочерк, отделённые двумя и более пробелами
CELL = re.compile(r"(?<=\s\s)(\([-−–]?\d(?:[ \u00a0,.]?\d)*\)|[-−–]?\d(?:[ \u00a0,.]?\d)*|[-−–—])(?=\s\s|\s*$)")
YEAR_CELL = re.compile(r"(?:.*\s)?(?:\d{2}\.\d{2}\.)?(20\d{2})(?:\s?г(?:\.|ода?)?)?\*{0,3}")   # звёздочка — сноска «данные изменены»
DURATIONS = {"три": 3, "шесть": 6, "девять": 9, "двенадцать": 12, "3": 3, "6": 6, "9": 9, "12": 12}
DURATION = re.compile(r"\b(три|шесть|девять|двенадцать|3|6|9|12) месяц")
SPLIT_DURATION = re.compile(r"(?:за ?(?:три|шесть|девять|двенадцать)\s*){2,}")   # «За девять   За три», а «месяцев» — строкой ниже
TENTH = re.compile(r"(?<![\d,.])(\d{1,3}(?:[ \u00a0]\d{3})+|\d+),(\d)(?![\d,]|\s?%)")          # «1 698,6»
TENTH_POINT = re.compile(r"(?<![\d,.])(\d{1,3}(?:[ ,\u00a0]\d{3})+|\d+)\.(\d)(?![\d.]|\s?%)")   # «1,698.6» в английском отчёте; так же читается запятая на скане
SECTIONS = {
    "non_current_assets": r"внеоборотные активы|долгосрочные активы|non-current assets",
    "current_assets": r"оборотные активы|краткосрочные активы|текущие активы|current assets",
    "equity": r"капитал(?: и резервы)?|собственный капитал|equity|capital and reserves",
    "non_current_liabilities": r"долгосрочные обязательства|non-current liabilities",
    "current_liabilities": r"краткосрочные обязательства|текущие обязательства|current liabilities",
}


class LayoutError(ValueError):
    pass


def in_tenths(pages: list[Page]) -> bool:
    """Суммы в формах напечатаны с одним знаком после запятой: «1 698,6 млрд», «67 133,2 млн»."""
    text = "\n".join(p.text for p in pages)
    return len(TENTH.findall(text)) + len(TENTH_POINT.findall(text)) >= 20


def to_tenths(page: Page) -> Page:
    """«1 698,6» → «16 986»: дальше всё считается в целых десятых долях единицы отчёта, а обратно делит pipeline.
    Число без десятых («1 000» среди «1 000,0») непонятно, поэтому становится недоступным."""
    def whole(found: re.Match) -> str:
        return f"{int(re.sub(r'[^0-9]', '', found[1]) + found[2]):,}".replace(",", " ")
    text = re.sub(r"(?<=\s\s)[-−–(]?\d{1,3}(?: \d{3})*(?:[.,]\d+)?\s?%\)?(?=\s\s|\s*$)", "", page.text, flags=re.M)   # колонка «Изменение, %»
    text = re.sub(r"(?<![\d,.])\d{1,3}(?: \d{3})+(?![\d,.]|\s?%| \d{3})", "?", text)
    text = TENTH.sub(whole, text)
    return replace(page, text=TENTH_POINT.sub(whole, text))


def _groups(cells: list[str]) -> list[int]:
    """Номер группы для каждой колонки. Новая группа начинается там, где заголовок первой колонки повторился:
    «30.09.2026 30.09.2025 | 30.09.2026 30.06.2026 30.09.2025» → [0, 0, 1, 1, 1]."""
    result, group = [], 0
    for index, cell in enumerate(cells):
        group += index > 0 and cell == cells[0]
        result.append(group)
    return result


def header_years(line: str) -> list[int]:
    """Годы в шапке таблицы: «Прим.   2025   2024   2023» → [2025, 2024, 2023]."""
    cells = [YEAR_CELL.fullmatch(c) for c in re.split(r"\s{2,}", line.strip())]
    return [int(m[1]) for m in cells if m]


DAY = re.compile(r"\b(\d{1,2}) (январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр|january|march|june|september|december)", re.I)


def _opening(above: list[str], cells: list[str], count: int) -> set[int]:
    """Колонки на 1 января: третья колонка баланса с начальным остатком, её добавляют при пересчёте прошлых лет."""
    for line in ("   ".join(cells), *reversed(above)):   # даты стоят в самой строке с годами или строкой выше
        days = DAY.findall(flat(line))
        if len(days) == count:
            return {i for i, (day, month) in enumerate(days) if day in ("1", "01") and month.startswith(("январ", "january"))}
    return set()


def _spans(line: str) -> list[int]:
    """Длительности над колонками: «За девять месяцев   За три месяца» → [9, 3]. Слово «месяцев» бывает перенесено на строку ниже."""
    text = flat(line)
    named = re.findall(r"за ?(три|шесть|девять|двенадцать)", text) if SPLIT_DURATION.fullmatch(text) else DURATION.findall(text)
    return [DURATIONS[d] for d in named]


def choose_columns(years: list[int], above: list[str], end: date, cells: list[str] = ()) -> tuple[int, int] | None:
    """Номера колонок с начала года до отчётной даты: текущий год и прошлый. None — определить нельзя."""
    skip = _opening(above, list(cells), len(years))
    now = [i for i, y in enumerate(years) if y == end.year and i not in skip]
    before = [i for i, y in enumerate(years) if y == end.year - 1 and i not in skip]
    if len(now) == 1 and len(before) == 1:
        return now[0], before[0]
    if not now or not before:
        return None
    if len(now) != len(before):
        return _by_groups(years, above, end, cells)
    # годы повторяются — выбираем группу по длительности: «девять месяцев | три месяца»
    for line in reversed(above):
        spans = _spans(line)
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


def _by_groups(years: list[int], above: list[str], end: date, cells: list[str]) -> tuple[int, int] | None:
    """Группы разной ширины: «девять месяцев» — 2 колонки, «три месяца» — 3. Длительностей должно быть столько же, сколько групп."""
    groups = _groups(cells)
    for line in reversed(above):
        spans = _spans(line)
        if len(spans) < 2:
            continue
        if not groups or len(spans) != groups[-1] + 1 or spans.count(end.month) != 1:
            return None
        inside = [i for i, g in enumerate(groups) if g == spans.index(end.month)]
        pick = [[i for i in inside if years[i] == y] for y in (end.year, end.year - 1)]
        return (pick[0][0], pick[1][0]) if len(pick[0]) == len(pick[1]) == 1 else None
    return None


def two_columns(page: Page, end: date, *, strict: bool = True) -> Page:
    """Оставляет в таблицах страницы две нужные колонки. Обычные двухколоночные таблицы не меняются.
    strict=False — для примечаний: на странице бывают посторонние широкие таблицы."""
    # линейки таблицы распознавание превращает в «_»: «_ 2024 года _ 2023 года»
    lines, count, pick, header_seen = page.text.replace("_", " ").splitlines(), 2, (0, 1), False
    result, wide = [], 0
    for index, line in enumerate(lines):
        years = header_years(line)
        if len(years) >= 2:
            header_seen, count = True, len(years)
            pick = (0, 1) if count == 2 else choose_columns(
                years, lines[max(0, index - 5):index], end, [c for c in re.split(r"\s{2,}", line.strip()) if YEAR_CELL.fullmatch(c)])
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
    heading, result, lines = None, [], page.text.splitlines()
    whole = next((i for i, line in enumerate(lines) if re.match(r"\s*(?:итого|всего) (?:собственн\w+ )?капитал\s", line, re.I) and NUMBER.search(line)), -1)
    for index, line in enumerate(lines):
        text = flat(line).rstrip(":")
        if any(re.fullmatch(p, text) for p in SECTIONS.values()):
            heading = line.strip().rstrip(":")
        elif heading and not re.search(r"[^\W\d_]", line) and len(NUMBER.findall(line)) == 2:
            # общий итог капитала подписан ниже — значит, безымянная сумма перед ним относится к акционерам
            name = "капитал акционеров" if index < whole and re.fullmatch(SECTIONS["equity"], flat(heading)) else heading
            line, heading = f"Итого {name}    {line.strip()}", None
        result.append(line)
    return replace(page, text="\n".join(result))


def section_of(lines: list[str], index: int) -> str | None:
    """Раздел баланса: заголовок выше строки, а если заголовков нет — ближайший итог раздела ниже."""
    def name_of(line: str) -> str | None:
        text = flat(line).rstrip(":")
        return next((n for n, p in SECTIONS.items() if re.fullmatch(p, text)), None)

    def total_of(line: str) -> str | None:
        return name_of(re.sub(r"^\s*итого\s+", "", NUMBER.sub(" ", line), flags=re.I)) if NUMBER.search(line) else None

    for line in reversed(lines[:index]):
        if re.match(r"\s*итого\s", line, re.I) and total_of(line):
            break   # предыдущий раздел уже закрыт своим итогом, а заголовка у следующего нет
        if name := name_of(line):
            if name != "equity":
                return name
            break   # после капитала идут обязательства; если их заголовков нет, смотрим на итоги ниже
    for line in lines[index + 1:]:
        if name := total_of(line):
            return name
    return None

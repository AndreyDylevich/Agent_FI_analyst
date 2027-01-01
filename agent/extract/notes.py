"""Суммы из примечаний, когда в основной форме их нет. Таблица примечания принимается, только если её итог совпал со строкой основной
формы в обеих колонках: значит, это расшифровка именно той суммы. Общие правила, без компаний."""

import re
from datetime import date
from decimal import Decimal

from agent.extract.discontinued import rows_of
from agent.extract.layout import LayoutError, two_columns
from agent.extract.pdf_text import NOT_A_FORM, Page, flat
from agent.extract.statements import Extracted

ROUNDING = Decimal("1")
IMPAIRMENT = r"обесценени\w*.{0,30} (?:нефинансовых|внеоборотных) активов"


def _tables(pages: list[Page], end: date) -> list[tuple[Page, list[tuple[int, str, Decimal, Decimal]]]]:
    """Страницы примечаний: строки с двумя числами — за отчётный период и за прошлый."""
    found = []
    for page in pages:
        if re.search(NOT_A_FORM, flat(page.text)[:400]):
            try:
                found.append((page, rows_of(two_columns(page, end, strict=False))))
            except LayoutError:
                continue
    return found


def _same(row: tuple[int, str, Decimal, Decimal], other: Extracted) -> bool:
    return None not in (other.current, other.previous) and all(abs(abs(a) - abs(b)) <= ROUNDING for a, b in zip(row[2:], (other.current, other.previous)))


def flow_depreciation(rows: dict[str, Extracted], pages: list[Page], end: date) -> dict[str, Extracted]:
    """Операционный поток одной строкой, а его расчёт — в примечании: амортизация берётся оттуда. Итог примечания обязан равняться CFO."""
    cfo = rows.get("cfo")
    if cfo is None or "d_and_a" in rows:
        return {}
    for page, lines in _tables(pages, end):
        total = next((r for r in lines if _same(r, cfo)), None)
        own = [r for r in lines if total and r[0] < total[0] and re.match(r"(?:износ и )?амортизаци|depreciation", flat(r[1])) and r[2] > 0 and r[3] > 0]
        if len(own) == 1:
            return {"d_and_a": Extracted("d_and_a", page.number, own[0][1], own[0][2], own[0][3], own[0][0])}
    return {}


def operating_impairment(rows: dict[str, Extracted], form: list[Page], pages: list[Page], end: date) -> dict[str, Extracted]:
    """Обесценение внутри операционных расходов: в форме его не видно, оно в расшифровке этих расходов. Итог расшифровки обязан равняться
    строке расходов в форме. Иначе EBITDA оказалась бы занижена на списания, за которые никто не платил деньгами."""
    operating, depreciation = rows.get("operating_profit"), rows.get("d_and_a")
    page = next((p for p in form if operating and p.number == operating.page), None)
    # «Амортизация и обесценение …» одной строкой: обесценение в EBITDA уже прибавлено, второй раз его брать нельзя
    if page is None or "impairment_noncurrent" in rows or depreciation and re.search(r"обесценени|impairment", flat(depreciation.label)):
        return {}
    costs = [Extracted("", page.number, r[1], r[2], r[3], r[0]) for r in rows_of(page) if r[0] < operating.line and re.search(r"расход|затрат|expenses", flat(r[1]))]
    for note, lines in _tables(pages, end):
        total = next((r for r in lines for c in costs if _same(r, c)), None)
        own = [r for r in lines if total and r[0] < total[0] and re.search(IMPAIRMENT, flat(r[1])) and not re.search(r"\bи (?:другие|прочие)", flat(r[1]))]
        if len(own) == 1:
            sign = 1 if total[2] > 0 else -1   # расход того же знака, что и итог расходов; обратный знак — восстановление
            return {"impairment_noncurrent": Extracted("impairment_noncurrent", note.number, own[0][1], own[0][2] * sign, own[0][3] * sign, own[0][0])}
    return {}

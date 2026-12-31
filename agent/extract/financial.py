"""Отчётность банков и бирж: статьи отчёта о прибылях и нормативы капитала.

У них нет ни выручки, ни общего итога расходов: резервы и расходы показаны несколькими строками. Поэтому строки складывает Python —
но только если все строки отчёта вместе дали чистую прибыль в обеих колонках (lines.income_rows). Какие слова к какой статье
относятся, написано в config/line_items.yaml (find). Правил под конкретную компанию здесь нет.
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from agent.config import items_for
from agent.extract.layout import header_years
from agent.extract.lines import DETAIL, Row, income_rows, rows_of
from agent.extract.pdf_text import Page, flat
from agent.extract.statements import Extracted

BEFORE_TAX = r"до (?:вычета |уплаты )?налог|before (?:income )?tax"
TAX = r"налог\w* на прибыль|income tax"
OWNERS = r"акционер|собственник|участник\w* (?:компании|банка)|shareholders|owners"
OTHERS = r"неконтрол|миноритар|non-controlling"
SPENDING = {"interest_cost", "fee_cost", "credit_losses", "other_provisions", "operating_expenses", "income_tax"}   # в отчёте с минусом, у нас с плюсом


@dataclass(frozen=True)
class Income:
    """Прочитанный отчёт о прибылях: статьи и то, из чего сложилась прибыль (доход > 0, расход < 0) — по этому списку видно, что её изменило."""

    rows: dict[str, Extracted]
    parts: list[tuple[str, Decimal, Decimal]]


def _sum(item_id: str, rows: list[Row]) -> Extracted:
    """Сумма строк одной статьи; в подписи видно, из чего она сложена."""
    sign = -1 if item_id in SPENDING else 1
    label = rows[0].label if len(rows) == 1 else "Сумма строк: " + " + ".join(r.label for r in rows)
    return Extracted(item_id, rows[0].page, label, sum(r.now for r in rows) * sign, sum(r.before for r in rows) * sign, rows[-1].line)


def _less(item_id: str, plus: Extracted, minus: Extracted | None, printed: list[Row]) -> Extracted:
    """Доход − расход. Если компания сама печатает такой итог, берётся её подпись и место."""
    now, before = plus.current - (minus.current if minus else 0), plus.previous - (minus.previous if minus else 0)
    same = next((r for r in printed if (r.now, r.before) == (now, before)), None)
    label = same.label if same else f"{plus.label} − {minus.label}" if minus else plus.label
    return Extracted(item_id, same.page if same else plus.page, label, now, before, same.line if same else plus.line)


def read_income(pages: list[Page]) -> Income | None:
    """Статьи отчёта о прибылях. None — сумма строк не дала чистую прибыль, складывать их нельзя."""
    found = income_rows(pages)
    if found is None:
        return None
    parts, totals = found
    *_, profit = totals
    tax = next((r for r in reversed(parts) if re.search(TAX, flat(r.label))), None)
    before_tax = next((r for r in reversed(totals) if re.search(BEFORE_TAX, flat(r.label)) and (not tax or (r.page, r.line) < (tax.page, tax.line))), None)
    if tax is None or before_tax is None:
        return None
    rows = {"net_profit": Extracted("net_profit", profit.page, profit.label, profit.now, profit.before, profit.line),
            "profit_before_tax": Extracted("profit_before_tax", before_tax.page, before_tax.label, before_tax.now, before_tax.before, before_tax.line),
            "income_tax": _sum("income_tax", [tax])}
    named: dict[str, list[Row]] = {}
    patterns = {k: v["find"] for k, v in items_for("financial").items() if "find" in v}
    for part in parts:
        if item := next((k for k, p in patterns.items() if re.search(p, flat(part.label))), None):
            named.setdefault(item, []).append(part)
    rows |= {k: _sum(k, group) for k, group in named.items()}
    if "interest_income" in rows:
        rows["net_interest_income"] = _less("net_interest_income", rows["interest_income"], rows.get("interest_cost"), totals)
    if "fee_income" in rows:
        rows["net_fee_income"] = _less("net_fee_income", rows["fee_income"], rows.get("fee_cost"), totals)
    return Income(rows | _owners(pages, profit), _moves(rows, parts, named))


def _moves(rows: dict[str, Extracted], parts: list[Row], named: dict[str, list[Row]]) -> list[tuple[str, Decimal, Decimal]]:
    """Слагаемые прибыли. Проценты полученные и уплаченные растут и падают вместе со ставкой, поэтому берётся их разница, как и у комиссий."""
    items, used, found = items_for("financial"), set(), []
    for total, group in (("net_interest_income", ("interest_income", "interest_cost")), ("net_fee_income", ("fee_income", "fee_cost")),
                         ("credit_losses", ("credit_losses",)), ("operating_expenses", ("operating_expenses",))):
        inside = [r for k in group for r in named.get(k, [])]
        if total in rows and inside:
            found.append((items[total]["name"], sum(r.now for r in inside), sum(r.before for r in inside)))
            used |= {id(r) for r in inside}
    return found + [(r.label, r.now, r.before) for r in parts if id(r) not in used]


def _owners(pages: list[Page], profit: Row) -> dict[str, Extracted]:
    """Под чистой прибылью: сколько досталось акционерам, сколько — другим владельцам. Две строки вместе равны чистой прибыли."""
    below = [r for p in pages for r in rows_of(p, details=True) if (r.page, r.line) > (profit.page, profit.line)]
    for own, other in zip(below, below[1:]):
        if (re.search(OWNERS, flat(own.label)) and re.search(OTHERS, flat(other.label))
                and all(abs(getattr(own, c) + getattr(other, c) - getattr(profit, c)) <= 1 for c in ("now", "before"))):
            return {"net_profit_parent": Extracted("net_profit_parent", own.page, own.label.strip(f"{DETAIL} "), own.now, own.before, own.line)}
    return {}


# ---------- Нормативы капитала ----------

RATIOS = {   # буква Н в отчётах бывает и русской, и латинской
    "capital_ratio_group": r"(?:норматив достаточности|ratio).{0,80}[нhn]20\.0",
    "capital_ratio_bank": r"(?:норматив достаточности|adequacy ratio).{0,80}[нhn]1\.0",
    "capital_ratio_basel": r"коэффициент достаточности (?:общего )?капитала \(\s?(?:общий|итого) капитал ?/|^total capital adequacy ratio \(total capital ?/",
}
PERCENTS = re.compile(r"\s{2,}(\d{1,2}[.,]\d{1,3})\s?%?\s{2,}(\d{1,2}[.,]\d{1,3})\s?%?\s*$")


def capital_ratios(pages: list[Page], end: date) -> dict[str, Extracted]:
    """Напечатанные в примечаниях нормативы капитала на отчётную дату и на 31 декабря прошлого года. Сами их не считаем (CLAUDE.md, раздел 7)."""
    found: dict[str, dict[tuple[Decimal, Decimal], Extracted]] = {}
    for page in pages:
        if not re.search(r"достаточност|adequacy", page.text, re.I):
            continue
        lines, years, label = page.text.splitlines(), [], []
        for index, line in enumerate(lines):
            years = [*years, *header_years(line)][-2:]
            numbers = PERCENTS.search(line)
            words = " ".join((line[:numbers.start()] if numbers else line).split())
            if not numbers:   # подпись бывает в три строки
                label = [*label, words][-2:] if words else label
                continue
            full = " ".join([*label, words])   # берём от последнего начала строки таблицы, чтобы не захватить соседнюю подпись
            full = full[max(0, *(flat(full).rfind(w) for w in ("норматив достаточности", "коэффициент достаточности", "total capital adequacy", "tier 1 capital adequacy"))):]
            if years == [end.year, end.year - 1]:
                for item_id, pattern in RATIOS.items():
                    if re.search(pattern, flat(full)):
                        now, before = (Decimal(n.replace(",", ".")) for n in numbers.groups())
                        found.setdefault(item_id, {}).setdefault((now, before), Extracted(item_id, page.number, full, now, before, index))
            label = []
    return {k: next(iter(v.values())) for k, v in found.items() if len(v) == 1}   # два разных числа — неясно, какое верное

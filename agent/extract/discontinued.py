"""Прекращённая деятельность: бизнес, который компания продала или потеряла (МСФО 5).

Выручка, расходы и операционная прибыль обоих лет показаны уже без него, а чистая прибыль, баланс прошлого года и движение денег —
вместе с ним. Поэтому из отчёта берутся строки, которые относятся к одному и тому же кругу компаний. Каждая замена доказывается
равенством в обеих колонках; не сошлось — остаётся то, что прочитано раньше.
"""

import re
from decimal import Decimal

from agent.extract.layout import NUMBER
from agent.extract.pdf_text import Page, flat
from agent.extract.statements import DEPRECIATION, Extracted, parse_number

GONE = r"прекращенн\w+ деятельност|discontinued operation"
GOING = r"продолжающ\w+ деятельност|continuing operation"
WHOLE = r"(?:чист\w+ )?(?:прибыль|убыток|\(?убыток\)?/?прибыль)(?: ?/? ?\(?(?:убыток|прибыль)\)?)?(?: за (?:период|год|отчетный (?:период|год)))?"
STEP = Decimal("2")   # три округлённые цифры: расхождение до полутора единиц — не ошибка


def rows_of(page: Page) -> list[tuple[int, str, Decimal, Decimal]]:
    """Строки с двумя числами: (номер, подпись, сейчас, было). Прочерк — ноль. Подпись, перенесённая на вторую строку, склеивается."""
    found, above = [], ""
    for index, line in enumerate(page.text.splitlines()):
        numbers, words = NUMBER.findall(line)[-2:], " ".join(NUMBER.sub(" ", line).split())
        if len(numbers) == 2:
            now, before = (parse_number(n) or Decimal("0") for n in numbers)
            found.append((index, f"{above} {words}".strip() if words[:1].islower() else words, now, before))
        above = words if len(numbers) < 2 else ""
    return found


def read(rows: dict[str, Extracted], pages: list[Page]) -> dict[str, Extracted]:
    """Результат прекращённого бизнеса, чистая прибыль вместе с ним и амортизация без него. Пусто, если такого бизнеса в отчёте нет."""
    before_tax, tax, profit = (rows.get(k) for k in ("profit_before_tax", "income_tax", "net_profit"))
    page = next((p for p in pages if before_tax and p.number == before_tax.page), None)
    if page is None or tax is None or profit is None or None in (before_tax.current, before_tax.previous, tax.current, tax.previous):
        return {}
    lines = [r for r in rows_of(page) if r[0] > before_tax.line]
    # прибыль продолжающейся деятельности = прибыль до налога − налог
    going = before_tax.current - abs(tax.current), before_tax.previous - abs(tax.previous)
    gone = next((r for r in lines if re.search(GONE, flat(r[1])) and not re.search(GOING, flat(r[1])) and (r[2] or r[3])), None)
    if gone is None:
        return {}
    # часть компаний печатает расходы без скобок, а доходы в скобках: «Прибыль от прекращённой деятельности (19 781)» — знак выбирает равенство
    proved = [(r, sign) for sign in (1, -1) for r in lines if re.fullmatch(WHOLE, flat(r[1]))
              and abs(going[0] + sign * gone[2] - r[2]) <= STEP and abs(going[1] + sign * gone[3] - r[3]) <= STEP]
    if not proved:
        return {}
    whole, sign = proved[0]
    gone = (gone[0], gone[1], sign * gone[2] + 0, sign * gone[3] + 0)   # «+ 0» убирает минус у нуля
    found = {"held_for_resale_result": Extracted("held_for_resale_result", page.number, gone[1], gone[2], gone[3], gone[0]),
             "net_profit": Extracted("net_profit", page.number, whole[1], whole[2], whole[3], whole[0])}
    # доля акционеров: строка, которая вместе со следующей строкой «неконтролирующим долям» даёт всю прибыль
    for owner, minority in zip(lines, lines[1:]):
        if re.search(r"неконтролир|non-controlling", flat(minority[1])) and abs(owner[2] + minority[2] - whole[2]) <= STEP and abs(owner[3] + minority[3] - whole[3]) <= STEP:
            found["net_profit_parent"] = Extracted("net_profit_parent", page.number, owner[1], owner[2], owner[3], owner[0])
            break
    # амортизация из отчёта о прибылях: в движении денег она ещё вместе с прекращённым бизнесом
    operating, flow = rows.get("operating_profit"), rows.get("d_and_a")
    if operating and operating.page == page.number:
        own = [r for r in rows_of(page) if r[0] < operating.line and re.match(rf"(?:{DEPRECIATION})", flat(r[1]))]
        if len(own) == 1 and own[0][2] and own[0][3] and (flow is None or flow.current is None or abs(own[0][2]) <= abs(flow.current)):
            found["d_and_a"] = Extracted("d_and_a", page.number, own[0][1], abs(own[0][2]), abs(own[0][3]), own[0][0])
    return found


def note(rows: dict[str, Extracted], flow_depreciation: Extracted | None, year: int) -> str:
    """Оговорка о том, какие цифры с прекращённым бизнесом, а какие без него."""
    gone, own = rows["held_for_resale_result"], rows.get("d_and_a")
    years = "обоих лет" if gone.current and gone.previous else f"за {year if gone.current else year - 1} год"
    wide = flow_depreciation and own and (flow_depreciation.current, flow_depreciation.previous) != (own.current, own.previous)
    return (f"Часть бизнеса выбыла: выручка, расходы и операционная прибыль обоих лет показаны без неё, а чистая прибыль{', денежный поток и капзатраты' if wide else ''} "
            f"{years} — вместе с ней" + ("; остатки на ту же дату прошлого года тоже могут её включать" if gone.previous else ""))

"""Динамика и выводы для полного отчёта: рост, рентабельность, деньги, дивиденды, долг за 3–5 лет.

Все выводы делает Python по правилам, одинаковым для всех компаний: каждая фраза собрана из рассчитанных чисел,
модель здесь не участвует. Нет числа — нет и вывода. Плохой знак рядом с хорошим не опускается: рост прибыли
при падении денежного потока и долги покупателей, растущие быстрее выручки, показываются всегда
(docs/requirements.md, разделы 6 и 9.6).
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from agent.analysis.background import base_date, by_end
from agent.config import is_stock, line_items
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import REGISTRY, PeriodRule, get
from agent.numbers import bln, change_percent, ratio, signed, whole

GOOD, BAD, PLAIN, ASK = "good", "bad", "plain", "ask"   # хорошо, плохо, просто факт, вопрос для проверки
PACE = Decimal(3)      # ускорение или замедление роста заметно от 3 п.п.
MARGIN = Decimal(1)    # рентабельность изменилась заметно — от 1 п.п.
NO_MEANING = Decimal(1000)   # ROE в тысячи процентов значит, что капитал близок к нулю


@dataclass(frozen=True)
class Point:
    """Один вывод. main — войдёт в итоговое резюме; short — он же одной фразой для списков и резюме."""

    topic: str     # growth, margin, returns, cash, capex, dividends, debt, working, one_off
    tone: str
    text: str
    main: bool = False
    short: str = ""
    charted: bool = False   # то же видно на графике или в таблице: в списках и резюме остаётся, в тексте раздела не повторяется


def period_name(period: Period) -> str:
    """«9 месяцев 2026 года», «2025 год», «12 месяцев до 30.09.2026»."""
    year = period.end.year
    return {"FY": f"{year} год", "9M": f"9 месяцев {year} года", "H1": f"1 полугодие {year} года",
            "Q1": f"1 квартал {year} года", "LTM": f"12 месяцев до {period.end:%d.%m.%Y}"}[period.kind]


def fiscal(year: int) -> Period:
    return Period(date(year, 1, 1), date(year, 12, 31), "FY")


def value(engine: Engine, name: str, period: Period) -> Decimal | None:
    """Статья или показатель за период (поток) либо на его конец (остаток)."""
    if name in REGISTRY:
        return engine.calculate(name, period).result.value if name in engine.allowed else None
    stock = is_stock(line_items()[name])
    return engine._stock(name, period.end).value if stock else engine._resolve(name, PeriodRule.FLOW, period).value


def last_year(period: Period) -> int:
    """Последний полный год, за который может быть годовой отчёт."""
    return period.end.year if period.kind == "FY" else period.end.year - 1


def history(engine: Engine, name: str, period: Period, count: int = 5) -> dict[int, Decimal]:
    """Последние годы, за которые значение известно."""
    end = last_year(period)
    found = {year: value(engine, name, fiscal(year)) for year in range(end - count + 1, end + 1)}
    return {year: v for year, v in found.items() if v is not None}


def _growth(now: Decimal | None, before: Decimal | None) -> Decimal | None:
    """(стало / было − 1) × 100; только для положительных значений."""
    return None if None in (now, before) or before <= 0 or now < 0 else (now / before - 1) * 100


def _pace(percent: Decimal) -> str:
    return signed(percent, "%")


def _moved(percent: Decimal, up: str = "выросла", down: str = "снизилась") -> str:
    """«выросла на 14,5%», «снизилась на 3,0%», «почти не изменилась»."""
    if abs(percent) < Decimal("0.5"):
        return "почти не изменилась"
    return f"{up if percent > 0 else down} на {ratio(abs(percent), '%')}"


def _to(percent: Decimal) -> str:
    """«выросла на 10%, до …», «почти не изменилась, …»."""
    return "до" if abs(percent) >= Decimal("0.5") else "это"


def readable(text: str) -> str:
    """Внутренние имена в причинах («нет данных: ebitda_after_leases») заменяет названиями."""
    names = {k: v["name"] for k, v in line_items().items()} | {k: d.name for k, d in REGISTRY.items()}
    return re.sub(r"[a-z][a-z0-9_]{2,}", lambda m: f"«{names[m[0]]}»" if m[0] in names else m[0], text)


def _span(years: dict[int, Decimal]) -> str:
    """«за 2021–2025 годы», а если какого-то года нет — «за 2021–2025 годы (кроме 2024)»."""
    lost = [str(y) for y in range(min(years), max(years)) if y not in years]
    return f"за {min(years)}–{max(years)} годы" + (f" (кроме {', '.join(lost)}: данных нет)" if lost else "")


def growth(engine: Engine, period: Period) -> list[Point]:
    now, before = value(engine, "revenue", period), value(engine, "revenue", period.shift_years(-1))
    percent, points = _growth(now, before), []
    if percent is not None:
        word = "больше" if percent >= 0 else "меньше"
        points.append(Point("growth", GOOD if percent > 0 else BAD,
                            f"Выручка за {period_name(period)} — {bln(now)} ₽, на {ratio(abs(percent), '%')} {word}, чем за {period_name(period.shift_years(-1))}.", True,
                            f"выручка {_moved(percent)}, {_to(percent)} {bln(now)} ₽", charted=True))
        # темп сравниваем с прошлым полным годом, а для годового отчёта — с позапрошлым
        year = last_year(period) - (period.kind == "FY")
        past = _growth(value(engine, "revenue", fiscal(year)), value(engine, "revenue", fiscal(year - 1)))
        if past is not None and abs(percent - past) >= PACE:
            if percent >= 0 and past >= 0:
                text = "Рост ускорился" if percent > past else "Рост замедлился"
            elif percent < 0 and past < 0:
                text = "Падение замедлилось" if percent > past else "Падение ускорилось"
            else:
                text = "Рост сменился падением" if percent < 0 else "Падение сменилось ростом"
            tone = PLAIN if percent > 0 and past > 0 and percent < past else GOOD if percent > past else BAD
            points.append(Point("growth", tone, f"{text}: {_pace(percent)} за {period_name(period)} против {_pace(past)} за {year} год.",
                                short=f"{text.lower()}: {_pace(percent)} против {_pace(past)}"))
    for metric, years in (("revenue_cagr_5y", 5), ("revenue_cagr_3y", 3)):
        end = last_year(period)
        cagr = value(engine, metric, fiscal(end))
        if cagr is not None:
            points.append(Point("growth", PLAIN, f"За {years} {'лет' if years == 5 else 'года'} ({end - years}–{end}) выручка "
                                f"{'росла' if cagr >= 0 else 'снижалась'} в среднем на {ratio(abs(cagr), '%')} в год."))
    return points


def margins(engine: Engine, period: Period) -> list[Point]:
    points, before_period = [], period.shift_years(-1)
    now, before = value(engine, "ebitda_margin", period), value(engine, "ebitda_margin", before_period)
    if now is not None:
        text, tone = f"Рентабельность EBITDA за {period_name(period)} — {ratio(now, '%')}", PLAIN
        if now < 0:
            text, tone = f"EBITDA за {period_name(period)} отрицательная: основной бизнес не покрывает свои расходы даже без учёта износа", BAD
        elif before is not None:
            moved = now - before
            tone = PLAIN if abs(moved) < MARGIN else GOOD if moved > 0 else BAD
            text += f" против {ratio(before, '%')} годом ранее" + (" (почти без изменений)" if tone == PLAIN else f" ({signed(moved, ' п.п.')})")
        short = "EBITDA отрицательная" if now < 0 else f"рентабельность EBITDA {ratio(now, '%')}" + (f" против {ratio(before, '%')} годом ранее" if before is not None else "")
        points.append(Point("margin", tone, text + ".", True, short))
    years = history(engine, "ebitda_margin", period)
    if len(years) >= 3:
        best, worst = max(years, key=years.get), min(years, key=years.get)
        first, last = min(years), max(years)
        tone = GOOD if years[last] - years[first] >= MARGIN else BAD if years[first] - years[last] >= MARGIN else PLAIN
        points.append(Point("margin", tone, f"По годам рентабельность EBITDA изменилась с {ratio(years[first], '%')} ({first}) до {ratio(years[last], '%')} ({last}). "
                            f"Лучший год — {best} ({ratio(years[best], '%')}), худший — {worst} ({ratio(years[worst], '%')}).",
                            short=f"рентабельность EBITDA за {first}–{last} годы: {ratio(years[first], '%')} → {ratio(years[last], '%')}", charted=True))
    # расходы против выручки: одинаковые периоды
    sales = _growth(value(engine, "revenue", period), value(engine, "revenue", before_period))
    profit = _growth(value(engine, "ebitda", period), value(engine, "ebitda", before_period))
    if None not in (sales, profit) and abs(profit - sales) >= PACE:
        better = profit > sales
        why = ("прибыль росла быстрее продаж — расходы росли медленнее выручки или помогли разовые доходы" if better and sales >= 0 else
               "расходы росли быстрее выручки" if sales >= 0 else
               "расходы сократились сильнее выручки" if better else "расходы сократились слабее выручки")
        points.append(Point("margin", GOOD if better else BAD, f"EBITDA {_moved(profit)}, выручка {_moved(sales)}: {why}."))
    # амортизация в EBITDA не входит, поэтому при её скачке EBITDA и операционная прибыль расходятся
    worn, result = (_growth(value(engine, name, period), value(engine, name, before_period)) for name in ("d_and_a", "operating_profit"))
    if None not in (profit, worn, result) and abs(worn) >= 20 and abs(profit - result) >= PACE:
        label = next((f.label for f in engine.facts if f.item_id == "d_and_a" and f.end == period.end), "")
        what = "Амортизация вместе со списаниями (обесценением)" if re.search(r"обесценени|impairment", label.lower()) else "Амортизация"
        points.append(Point("margin", PLAIN, f"{what} {_moved(worn)}. В EBITDA эта строка не входит, поэтому EBITDA {_moved(profit)}, "
                            f"а операционная прибыль {_moved(result)}."))
    return points + profit_point(engine, period)


def profit_point(engine: Engine, period: Period) -> list[Point]:
    """Чистая прибыль или убыток против прошлого года."""
    now, before = value(engine, "net_profit", period), value(engine, "net_profit", period.shift_years(-1))
    if None in (now, before):
        return []
    kind = "Чистая прибыль" if now >= 0 else "Чистый убыток"
    past = "прибыль" if before >= 0 else "убыток"
    return [Point("margin", GOOD if now > before else BAD if now < before else PLAIN,
                  f"{kind} — {bln(abs(now))} ₽, годом ранее {past} {bln(abs(before))} ₽.", True,
                  f"{kind.lower()} {bln(abs(now))} ₽ против {f'{bln(before)} ₽' if now * before >= 0 and before >= 0 else f'убытка {bln(abs(before))} ₽' if before < 0 and now >= 0 else f'прибыли {bln(before)} ₽' if before >= 0 else f'{bln(-before)} ₽'} годом ранее", charted=True)]


def returns(engine: Engine, period: Period) -> list[Point]:
    points = []
    for metric, name, meaning in (("roe", "ROE", "столько прибыли приходится на рубль капитала акционеров"),
                                  ("roic", "ROIC", "столько операционной прибыли после налога приносит рубль, вложенный в бизнес"),
                                  ("roa", "ROA", "столько прибыли приходится на рубль активов")):
        now, before = value(engine, metric, period), value(engine, metric, base_date(engine, period))
        if now is None:
            continue
        if before is not None and by_end(engine, metric, period) != by_end(engine, metric, base_date(engine, period)):
            before = None   # одно по среднему остатку, другое по остатку на конец: не сравниваем
        if abs(now) > NO_MEANING:
            points.append(Point("returns", PLAIN, f"{name} показывать нет смысла: капитал близок к нулю."))
            continue
        text, tone = f"{name} за 12 месяцев: {ratio(now, '%')}" + (f" — {meaning}" if now > 0 else ""), PLAIN
        if before is not None and abs(before) <= NO_MEANING:
            text += f". На {base_date(engine, period).end:%d.%m.%Y} было {ratio(before, '%')}"
            tone = PLAIN if abs(now - before) < MARGIN else GOOD if now > before else BAD
        points.append(Point("returns", tone, text + ".", short=f"{name} {ratio(now, '%')}" + (f" против {ratio(before, '%')} годом ранее" if tone != PLAIN else ""), charted=True))
    equity = value(engine, "equity_total", period)
    if equity is not None and equity <= 0:
        points.append(Point("returns", BAD, "ROE не рассчитывается: капитал отрицательный, прибыль на него делить нельзя.", short="капитал отрицательный"))
    return points


def cash(engine: Engine, period: Period, bank: bool) -> list[Point]:
    points, year, short = [], period.ltm(), ""
    note = " В поток входят вклады и кредиты банка группы, поэтому он сильно колеблется." if bank else ""
    cfo, profit, capex = (engine._resolve(n, PeriodRule.LTM, period).value for n in ("cfo", "net_profit", "capex"))
    span = f"за {period_name(year if period.kind != 'FY' else period)}"
    if None not in (cfo, profit):
        if profit > 0:
            share = cfo / profit * 100
            text = f"На 100 ₽ чистой прибыли {span} пришлось {whole(share)} ₽ операционного денежного потока ({bln(cfo)} ₽ против {bln(profit)} ₽)"
            if cfo <= 0:
                text, tone = f"Прибыль {bln(profit)} ₽ {span} деньгами не подтверждена: операционный денежный поток отрицательный ({bln(cfo)} ₽)", BAD
                short = "прибыль не подтверждена деньгами: операционный поток отрицательный"
            elif share < 80:
                text, tone = text + ": прибыль подтверждена деньгами не полностью", BAD
                short = f"прибыль подтверждена деньгами не полностью: на 100 ₽ прибыли — {whole(share)} ₽ операционного потока"
            else:
                text, tone = text + ": прибыль подтверждена деньгами", GOOD
                short = f"прибыль подтверждена деньгами: на 100 ₽ прибыли — {whole(share)} ₽ операционного потока"
        elif cfo > 0:
            text, tone = f"При чистом убытке {bln(-profit)} ₽ {span} операционный денежный поток положительный: {bln(cfo)} ₽. Часть расходов — неденежные", PLAIN
            short = f"несмотря на убыток, операционный поток положительный: {bln(cfo)} ₽ за 12 месяцев"
        else:
            text, tone = f"И прибыль, и операционный денежный поток {span} отрицательные: убыток {bln(-profit)} ₽, отток {bln(-cfo)} ₽", BAD
            short = f"бизнес забирает деньги: отток {bln(-cfo)} ₽ за 12 месяцев"
        points.append(Point("cash", tone if not bank else PLAIN if tone == GOOD else ASK, text + "." + note, True, short))
    # обязательный контрсигнал: прибыль растёт, а денег от бизнеса меньше
    before_period = period.shift_years(-1)
    profits = [value(engine, "net_profit", p) for p in (period, before_period)]
    flows = [value(engine, "cfo", p) for p in (period, before_period)]
    if None not in (*profits, *flows) and profits[0] > profits[1] and flows[0] < flows[1]:
        points.append(Point("cash", BAD if not bank else ASK, f"Чистая прибыль за {period_name(period)} лучше прошлогодней, а операционный денежный поток хуже: "
                            f"{bln(flows[0])} ₽ против {bln(flows[1])} ₽. Стоит проверить, что задержало деньги.{note}", True,
                            "прибыль лучше прошлогодней, а денег от бизнеса меньше" if not bank else "прибыль лучше прошлогодней, а денег меньше: из-за самого бизнеса или из-за банка группы?"))
    if None not in (cfo, capex) and capex > 0:
        if cfo >= capex:
            points.append(Point("capex", GOOD, f"Инвестиции {bln(capex)} ₽ {span} оплачены из операционного потока {bln(cfo)} ₽.",
                                short="инвестиции оплачены из операционного потока"))
        elif not bank:
            points.append(Point("capex", BAD, f"Операционного потока {bln(cfo)} ₽ {span} не хватило на инвестиции {bln(capex)} ₽: разницу дают запас денег или новые долги."
                                if cfo > 0 else f"Операционный поток {span} отрицательный, поэтому инвестиции {bln(capex)} ₽ оплачены из запаса денег или новых долгов.",
                                short="инвестиции больше операционного потока"))
    now, usual = value(engine, "capex_to_revenue", period), history(engine, "capex_to_revenue", period, 3)
    if now is not None and len(usual) == 3:
        average = sum(usual.values()) / 3
        moved = "" if abs(now - average) < MARGIN else ": компания вкладывает больше обычного" if now > average else ": компания вкладывает меньше обычного"
        points.append(Point("capex", PLAIN, f"Капитальные затраты за {period_name(period)} — {ratio(now, '%')} выручки, в среднем за {min(usual)}–{max(usual)} годы — {ratio(average, '%')}{moved}."))
    years = history(engine, "fcf_simple", period)
    if len(years) >= 3:
        negative = [str(y) for y, v in years.items() if v < 0]
        text = f"Свободный денежный поток {_span(years)} в сумме {bln(sum(years.values()))} ₽"
        text += f"; отрицательным он был в {', '.join(negative)}" if negative else "; отрицательным не был ни разу"
        points.append(Point("cash", (BAD if len(negative) * 2 >= len(years) else PLAIN if negative else GOOD) if not bank else PLAIN, text + "." + note,
                            short=f"свободный денежный поток {_span(years)} в сумме {bln(sum(years.values()))} ₽"))
    return points


def dividends(engine: Engine, period: Period, bank: bool) -> list[Point]:
    paid = history(engine, "dividends_paid", period)
    if not paid:
        return []
    end, points = last_year(period), []
    text = "Выплаченные дивиденды по годам: " + ", ".join(f"{y} — {f'{bln(v)} ₽' if v else 'не платила'}" for y, v in paid.items()) + "."
    if end not in paid:
        text += f" В отчёте за {end} год такой строки нет."
    points.append(Point("dividends", PLAIN, text, charted=True))
    free = value(engine, "fcf_to_equity", fiscal(end))
    if end in paid and free is not None and paid[end] > 0:
        enough = free >= paid[end]
        points.append(Point("dividends", PLAIN if bank else GOOD if enough else BAD, f"За {end} год после инвестиций, процентов и аренды осталось {bln(free)} ₽, а дивидендов выплачено {bln(paid[end])} ₽: "
                            f"{'денег на выплату хватило' if enough else 'выплата шла из запаса денег или в долг'}." + (" Но в этот поток входят вклады клиентов банка группы." if bank else ""), not enough,
                            "дивиденды оплачены свободным потоком" if enough else f"дивиденды за {end} год больше свободного потока"))
    return points


def debt(engine: Engine, period: Period, leases_matter: bool) -> list[Point]:
    points, order = [], ("net_debt_to_ebitda", "net_debt_incl_leases_to_ebitda")
    now, base = value(engine, "net_debt", period), base_date(engine, period)
    before = value(engine, "net_debt", base)
    if now is None and None not in (whole := [value(engine, "total_debt", p) for p in (period, base)]):   # остаток денег не раскрыт
        percent, word = change_percent(*whole), "вырос" if whole[0] > whole[1] else "снизился"
        since = "за год" if base.end == period.shift_years(-1).end else f"с {base.end:%d.%m.%Y}"
        points.append(Point("debt", BAD if whole[0] > whole[1] else GOOD, f"Долг (кредиты, займы, облигации) на {period.end:%d.%m.%Y} — {bln(whole[0])} ₽: {since} {word} на {bln(abs(whole[0] - whole[1]))} ₽"
                            f"{f' ({signed(percent, chr(37))})' if percent is not None else ''}. Остаток денег компания не раскрыла, поэтому чистый долг не посчитать.", True,
                            f"долг {word} {since} на {bln(abs(whole[0] - whole[1]))} ₽, до {bln(whole[0])} ₽"))
    if None not in (now, before):
        percent = change_percent(now, before)
        word = "вырос" if now > before else "снизился"
        points.append(Point("debt", BAD if now > before else GOOD, f"Чистый долг на {period.end:%d.%m.%Y} — {bln(now)} ₽: за год {word} на {bln(abs(now - before))} ₽"
                            f"{f' ({signed(percent, chr(37))})' if percent is not None and now * before > 0 else ''}.", True,
                            f"чистый долг {word} за год на {bln(abs(now - before))} ₽, до {bln(now)} ₽")
                      if base.end == period.shift_years(-1).end else
                      Point("debt", PLAIN, f"Чистый долг на {period.end:%d.%m.%Y} — {bln(now)} ₽, на {base.end:%d.%m.%Y} — {bln(before)} ₽.", True, f"чистый долг {bln(now)} ₽"))
    order = tuple(reversed(order)) if leases_matter else order
    # вариант, который можно посчитать на последнюю дату; если нельзя ни один — основной для отрасли
    metric = next((m for m in order if value(engine, m, period) is not None), order[0])
    load, years, name = value(engine, metric, period), history(engine, metric, period), get(metric).name
    if load is not None or len(years) >= 2:
        parts = [f"{y} — {ratio(v, 'x')}" for y, v in years.items()]
        if load is not None and period.kind != "FY":
            parts.append(f"на {period.end:%d.%m.%Y} — {ratio(load, 'x')}")
        text = f"{name}: {', '.join(parts)}."
        if load is None:
            text += f" На {period.end:%d.%m.%Y} показатель не считается: EBITDA отрицательная." if (value(engine, "ebitda", period.ltm()) or 0) < 0 else ""
        points.append(Point("debt", PLAIN, text, load is not None,
                            f"это {ratio(load, 'x')} EBITDA" + (" с учётом аренды" if metric != "net_debt_to_ebitda" else "") if load is not None else "", load is not None))
    cover = history(engine, "ebitda_interest_coverage", period)
    if len(cover) >= 3:
        first, last = min(cover), max(cover)
        worse = cover[last] < cover[first]
        fresh = value(engine, "ebitda_interest_coverage", period) if period.kind != "FY" else None   # за 12 месяцев до отчётной даты
        turned = fresh is not None and (fresh > cover[last]) == worse and abs(fresh - cover[last]) >= Decimal("0.5")
        points.append(Point("debt", BAD if worse else GOOD, f"EBITDA к процентным расходам: {ratio(cover[first], 'x')} в {first} году и {ratio(cover[last], 'x')} в {last}. "
                            + (f"За 12 месяцев до {period.end:%d.%m.%Y} — {ratio(fresh, 'x')}: платить проценты {'снова легче' if worse else 'снова труднее'}." if turned else
                               f"Проценты забирают {'всё большую' if worse else 'меньшую'} часть заработанного."),
                            short=f"EBITDA к процентам: {ratio(cover[first], 'x')} в {first} году, {ratio(cover[last], 'x')} в {last}"))
    return points


def working(engine: Engine, period: Period) -> list[Point]:
    """Долги покупателей и запасы против выручки за те же 12 месяцев."""
    base, points = base_date(engine, period), []
    if base.end != period.shift_years(-1).end:
        return []
    sales = _growth(*(engine._resolve("revenue", PeriodRule.LTM, p).value for p in (period, base)))   # выручка за 12 месяцев
    if sales is None:
        return []
    revenue = engine._resolve("revenue", PeriodRule.LTM, period).value
    for item, name, why in (("trade_receivables", "Долги покупателей", "Возможные причины: отсрочки покупателям, крупные продажи в конце периода или задержки оплаты"),
                            ("inventories", "Запасы", "Возможные причины: закупки впрок, подорожавшее сырьё или замедление продаж")):
        now, before = value(engine, item, period), value(engine, item, base)
        percent = _growth(now, before)
        # заметно: растут быстрее выручки на 10 п.п. и прибавка — не меньше 1% выручки
        if percent is not None and percent - sales >= 10 and now - before >= revenue / 100:
            points.append(Point("working", ASK, f"{name} за год выросли на {ratio(percent, '%')} ({bln(before)} → {bln(now)} ₽), а выручка {_moved(sales)}. {why}.", True,
                                f"почему {name.lower()} выросли на {ratio(percent, '%')}, если выручка {_moved(sales)}?"))
    return points


def one_off(engine: Engine, period: Period) -> list[Point]:
    """Обесценение активов — разовый расход, который искажает прибыль."""
    points = []
    for p in dict.fromkeys((period, fiscal(last_year(period)))):
        loss, revenue = value(engine, "impairment_noncurrent", p), value(engine, "revenue", p)
        if None not in (loss, revenue) and revenue > 0 and loss * 50 >= revenue:   # не меньше 2% выручки
            points.append(Point("one_off", PLAIN, f"Разовая статья: обесценение активов {bln(loss)} ₽ за {period_name(p)}. В EBITDA оно не входит, а операционную и чистую прибыль уменьшает."))
    return points


def analyse(engine: Engine, period: Period, *, bank: bool = False, leases_matter: bool = False) -> list[Point]:
    return [*growth(engine, period), *margins(engine, period), *returns(engine, period), *cash(engine, period, bank),
            *dividends(engine, period, bank), *debt(engine, period, leases_matter), *working(engine, period), *one_off(engine, period)]

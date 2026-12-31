"""Выводы полного отчёта для банков и бирж: доходы, расходы и резервы, кредиты и вклады, капитал.

Выручки, EBITDA и чистого долга у них нет, а денежный поток состоит из денег клиентов, поэтому выводы свои.
Правила те же, что в dynamics.py: фразы собраны из рассчитанных чисел, нет числа — нет вывода, плохое не опускается.
"""

from agent.analysis.background import base_date
from agent.analysis.dynamics import (ASK, BAD, GOOD, MARGIN, PACE, PLAIN, Point, _growth, _pace, dividends, fiscal, history, last_year, period_name,
                                     profit_point, returns, value)
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import get
from agent.numbers import bln, ratio, signed, whole

CAPITAL = ("capital_adequacy_group", "capital_adequacy_basel", "capital_adequacy_bank")   # берётся первый, который раскрыла компания
RISK_STEP = MARGIN / 2     # стоимость риска изменилась заметно — от 0,5 п.п.


def _moved(percent, up: str = "выросли", down: str = "снизились") -> str:
    """«выросли на 14,5%», «почти не изменились»."""
    if abs(percent) * 2 < 1:
        return "почти не изменились"
    return f"{up if percent > 0 else down} на {ratio(abs(percent), '%')}"


def _tone(percent) -> str:
    return PLAIN if abs(percent) * 2 < 1 else GOOD if percent > 0 else BAD


def _reached(moved: str, amount) -> str:
    """«выросли на 4,2%, до 49 975,0 млрд ₽», но «почти не изменились: 49 132,8 млрд ₽»."""
    return f"{moved}{':' if moved.startswith('почти') else ', до'} {bln(amount)} ₽"


def income(engine: Engine, period: Period) -> list[Point]:
    """Сколько заработано до резервов и расходов, за счёт чего и быстрее ли, чем раньше."""
    before_period, points = period.shift_years(-1), []
    now, before = value(engine, "total_income", period), value(engine, "total_income", before_period)
    percent = _growth(now, before)
    if percent is None:
        return []
    word = "больше" if percent >= 0 else "меньше"
    points.append(Point("growth", _tone(percent), f"Операционные доходы до резервов за {period_name(period)} — {bln(now)} ₽, на {ratio(abs(percent), '%')} {word}, "
                        f"чем за {period_name(before_period)}.", True, f"операционные доходы {_reached(_moved(percent), now)}", charted=True))
    year = last_year(period) - (period.kind == "FY")
    past = _growth(value(engine, "total_income", fiscal(year)), value(engine, "total_income", fiscal(year - 1)))
    if past is not None and abs(percent - past) >= PACE:
        if percent >= 0 and past >= 0:
            text = "Рост доходов ускорился" if percent > past else "Рост доходов замедлился"
        elif percent < 0 and past < 0:
            text = "Падение доходов замедлилось" if percent > past else "Падение доходов ускорилось"
        else:
            text = "Рост доходов сменился падением" if percent < 0 else "Падение доходов сменилось ростом"
        tone = PLAIN if percent > 0 and past > 0 and percent < past else GOOD if percent > past else BAD
        points.append(Point("growth", tone, f"{text}: {_pace(percent)} за {period_name(period)} против {_pace(past)} за {year} год.", short=f"{text.lower()}: {_pace(percent)} против {_pace(past)}"))
    # из чего складываются доходы и какая часть дала изменение
    parts = [(name, value(engine, item, period), value(engine, item, before_period)) for item, name in
             (("net_interest_income", "чистый процентный доход"), ("net_fee_income", "чистый комиссионный доход"))]
    if all(None not in (a, b) for _, a, b in parts) and now > 0:
        rest, rest_before = now - sum(a for _, a, _ in parts), before - sum(b for _, _, b in parts)
        parts.append(("остальные доходы", rest, rest_before))
        listed = ", ".join(f"{name} — {bln(a)} ₽ ({'+' if a >= b else '−'}{bln(abs(a - b))} ₽)" for name, a, b in parts)
        name, a, b = max(parts, key=lambda p: abs(p[1] - p[2]))
        points.append(Point("growth", PLAIN, f"Из чего сложились доходы и как изменилась каждая часть за год: {listed}. Сильнее всего на итог повлияли {name}."
                            if name.startswith("остальные") else
                            f"Из чего сложились доходы и как изменилась каждая часть за год: {listed}. Сильнее всего на итог повлиял {name}."))
        if name.startswith("остальные") and abs(a - b) * 10 >= now:   # прочие доходы — переоценка, валюта, покупка бизнеса: повторятся ли они, неясно
            points.append(Point("growth", ASK, f"Больше всего доходы изменили не проценты и не комиссии, а остальные доходы: {bln(b)} → {bln(a)} ₽. "
                                "Обычно это операции с ценными бумагами и валютой, переоценка и разовые сделки: они повторяются не каждый год.", False,
                                f"из чего сложились остальные доходы ({bln(a)} ₽ против {bln(b)} ₽ годом ранее) и повторятся ли они?"))
    got, paid = ((value(engine, m, period), value(engine, m, before_period)) for m in ("interest_income", "interest_cost"))
    if None not in (*got, *paid) and paid[0] > 0:   # одна и та же разница получается и при высоких ставках, и при низких: видно, что её сдвинуло
        points.append(Point("growth", PLAIN, "Чистый процентный доход — это разница: процентов начислено к получению {} ₽ ({} ₽ за год), к уплате — {} ₽ ({} ₽).".format(
            *(text for a, b in (got, paid) for text in (bln(a), ("+" if a >= b else "−") + bln(abs(a - b)))))))
    return points


def spending(engine: Engine, period: Period) -> list[Point]:
    """Какая часть доходов уходит на работу компании и на плохие кредиты и что осталось."""
    before_period, points = period.shift_years(-1), []
    now, before = value(engine, "cost_to_income", period), value(engine, "cost_to_income", before_period)
    if now is not None:
        text, tone = f"На расходы за {period_name(period)} ушло {ratio(now, '%')} операционных доходов", PLAIN
        if before is not None:
            moved = now - before
            tone = PLAIN if abs(moved) < MARGIN else BAD if moved > 0 else GOOD   # меньше — лучше
            text += f" против {ratio(before, '%')} годом ранее" + (" (почти без изменений)" if tone == PLAIN else f" ({signed(moved, ' п.п.')})")
        points.append(Point("margin", tone, text + ".", True, f"на расходы уходит {ratio(now, '%')} доходов" + (f" против {ratio(before, '%')} годом ранее" if before is not None else "")))
    costs, earned = (_growth(value(engine, m, period), value(engine, m, before_period)) for m in ("operating_expenses", "total_income"))
    if None not in (costs, earned) and abs(costs - earned) >= PACE:
        faster = costs > earned
        points.append(Point("margin", BAD if faster else GOOD, f"Операционные расходы {_moved(costs)}, а доходы {_moved(earned)}: "
                            f"{'расходы росли быстрее' if faster and costs > 0 else 'расходы снизились слабее доходов' if faster else 'доходы росли быстрее расходов' if earned > 0 else 'расходы снизились сильнее доходов'}."))
    points += _risk(engine, period, before_period)
    years = history(engine, "cost_to_income", period)
    if len(years) >= 3:
        first, last, best, worst = min(years), max(years), min(years, key=years.get), max(years, key=years.get)
        tone = GOOD if years[first] - years[last] >= MARGIN else BAD if years[last] - years[first] >= MARGIN else PLAIN
        points.append(Point("margin", tone, f"По годам доля расходов в доходах изменилась с {ratio(years[first], '%')} ({first}) до {ratio(years[last], '%')} ({last}). "
                            f"Лучший год — {best} ({ratio(years[best], '%')}), худший — {worst} ({ratio(years[worst], '%')}).",
                            short=f"доля расходов в доходах за {first}–{last} годы: {ratio(years[first], '%')} → {ratio(years[last], '%')}", charted=True))
    return points + profit_point(engine, period)


def _risk(engine: Engine, period: Period, before_period: Period) -> list[Point]:
    """Резервы: сколько забрали из доходов и сколько приходится на 100 ₽ кредитов."""
    points = []
    now, before = value(engine, "cost_of_risk", period), value(engine, "cost_of_risk", before_period)
    lost, earned = value(engine, "credit_losses", period), value(engine, "total_income", period)
    if now is None:
        return []
    text, tone = f"Стоимость риска за {period_name(period)} — {ratio(now, '%')} годовых: столько банк откладывает на возможные потери с каждых 100 ₽ кредитов", PLAIN
    if before is not None:
        moved = now - before
        tone = PLAIN if abs(moved) < RISK_STEP else BAD if moved > 0 else GOOD
        text += f". Годом ранее было {ratio(before, '%')}"
    if None not in (lost, earned) and earned > 0 and lost > 0:
        text += f". Резервы забрали {ratio(lost / earned * 100, '%')} операционных доходов"
    points.append(Point("margin", tone, text + ".", True, f"стоимость риска {ratio(now, '%')}" + (f" против {ratio(before, '%')} годом ранее" if before is not None else "")))
    return points


def clients(engine: Engine, period: Period) -> list[Point]:
    """Кредиты и деньги клиентов: что растёт быстрее и хватает ли вкладов на кредиты."""
    base, points = base_date(engine, period), []
    since = "за год" if base.end == period.shift_years(-1).end else f"с {base.end:%d.%m.%Y}"
    pairs = {m: (value(engine, m, period), value(engine, m, base)) for m in ("loans_to_customers", "client_funds")}
    loans, funds = (_growth(*pairs[m]) for m in ("loans_to_customers", "client_funds"))
    if loans is not None:
        points.append(Point("clients", _tone(loans), f"Кредиты клиентам на {period.end:%d.%m.%Y} — {bln(pairs['loans_to_customers'][0])} ₽: {since} {_moved(loans)}.", True,
                            f"кредиты клиентам {since} {_reached(_moved(loans), pairs['loans_to_customers'][0])}", charted=True))
    if funds is not None:
        points.append(Point("clients", _tone(funds), f"Средства клиентов — {bln(pairs['client_funds'][0])} ₽: {since} {_moved(funds)}.", True,
                            f"средства клиентов {since} {_reached(_moved(funds), pairs['client_funds'][0])}", charted=True))
    share = value(engine, "loans_to_deposits", period)
    if share is not None:
        text = f"На 100 ₽ средств клиентов выдано {whole(share)} ₽ кредитов: " + ("денег клиентов хватает на весь портфель" if share <= 100 else "разницу банк покрывает капиталом и займами")
        if None not in (loans, funds) and abs(loans - funds) >= PACE:
            text += f". {'Кредиты растут быстрее вкладов, запас уменьшается' if loans > funds else 'Средства клиентов растут быстрее кредитов, запас увеличивается'}"
        points.append(Point("clients", PLAIN, text + ".", short=f"кредиты — {ratio(share, '%')} средств клиентов"))
    return points


def capital(engine: Engine, period: Period) -> list[Point]:
    """Капитал и норматив: сколько запаса, чтобы пережить потери, расти и платить дивиденды."""
    base, points = base_date(engine, period), []
    since = "за год" if base.end == period.shift_years(-1).end else f"с {base.end:%d.%m.%Y}"
    now, before = value(engine, "equity_total", period), value(engine, "equity_total", base)
    percent = _growth(now, before)
    if percent is not None:
        moved = _moved(percent, "вырос", "снизился").replace("изменились", "изменился")
        points.append(Point("capital", _tone(percent), f"Капитал на {period.end:%d.%m.%Y} — {bln(now)} ₽: {since} {moved}.", True,
                            f"капитал {since} {_reached(moved, now)}", charted=True))
    metric = next((m for m in CAPITAL if value(engine, m, period) is not None), None)
    if metric:
        now, before, name = value(engine, metric, period), value(engine, metric, base), get(metric).name
        tone, text = PLAIN, f"{name} на {period.end:%d.%m.%Y} — {ratio(now, '%')}"
        if before is not None:
            tone = PLAIN if abs(now - before) < RISK_STEP else GOOD if now > before else BAD
            text += f" против {ratio(before, '%')} на {base.end:%d.%m.%Y}"
        points.append(Point("capital", tone, text + ". Чем выше число, тем больше потерь банк выдержит и тем свободнее он в кредитах и дивидендах.", True,
                            f"{name[:1].lower() + name[1:]} {ratio(now, '%')}" + (f" против {ratio(before, '%')}" if before is not None else "")))
    share = value(engine, "equity_to_assets", period)
    if share is not None:
        points.append(Point("capital", PLAIN, f"Свои деньги — {ratio(share, '%')} всех активов, остальное — деньги клиентов и кредиторов."))
    return points


def analyse(engine: Engine, period: Period) -> list[Point]:
    return [*income(engine, period), *spending(engine, period), *returns(engine, period), *clients(engine, period), *dividends(engine, period, False), *capital(engine, period)]

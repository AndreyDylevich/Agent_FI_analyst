"""Сверка форм между собой: что связывает баланс с прибылью и движением денег (docs/requirements.md, раздел 9).

Деньги:  на начало + операционный, инвестиционный и финансовый потоки + курсовая разница = на конец.
Капитал: на начало + чистая прибыль − дивиденды + прочее = на конец.
Чистый долг: на начало − свободный поток для акционеров + дивиденды + прочее = на конец.
Первое равенство обязано сойтись. В двух других «прочее» — не ошибка, а то, чего прибыль и деньги не объясняют:
выпуск акций, обмен долга на акции, покупка компаний, переоценка. Крупное «прочее» стоит проверить.
"""

from dataclasses import dataclass
from decimal import Decimal

from agent.analysis.background import flow_base
from agent.analysis.dynamics import ASK, Point, fiscal, last_year, period_name, value
from agent.metrics.engine import Engine, Period
from agent.numbers import bln

NOTABLE_EQUITY = Decimal("0.10")   # «прочее» в капитале — от 10% активов, у банков и бирж — от 10% капитала
NOTABLE_DEBT = Decimal("0.25")     # в чистом долге — от четверти долга на начало


@dataclass(frozen=True)
class Bridge:
    id: str                                      # cash, equity, debt
    name: str
    period: Period
    start: tuple[str, Decimal]                   # статья и значение на начало года
    moves: tuple[tuple[str, int, Decimal], ...]  # статья, знак, значение
    end: Decimal

    @property
    def other(self) -> Decimal:
        """Конец − (начало + все известные движения)."""
        return self.end - self.start[1] - sum((sign * v for _, sign, v in self.moves), Decimal(0))


# id: название, остаток, обязательные движения, движения, которых в отчёте может не быть
SHAPES = {
    "cash": ("Деньги", "cash_and_equivalents", (("cfo", 1), ("cfi", 1), ("cff", 1)), (("fx_effect_on_cash", 1),)),
    "equity": ("Капитал", "equity_total", (("net_profit", 1),), (("dividends_paid", -1),)),
    "debt": ("Чистый долг", "net_debt", (("fcf_to_equity", -1),), (("dividends_paid", 1),)),
}


def bridge(engine: Engine, kind: str, period: Period) -> Bridge | None:
    """None — не хватает строк. Период — с начала года, остаток на начало — 31 декабря."""
    name, stock, needed, optional = SHAPES[kind]
    before = fiscal(period.end.year - 1)
    start, end = value(engine, stock, before), value(engine, stock, period)
    moves = [(n, sign, value(engine, n, period)) for n, sign in (*needed, *optional)]
    if None in (start, end) or any(v is None for (n, _, v) in moves[:len(needed)]):
        return None
    return Bridge(kind, name, period, (stock, start), tuple(m for m in moves if m[2] is not None), end)


def _debt_point(load: Bridge, deposits: Decimal) -> Point | None:
    """deposits — насколько за период изменились краткосрочные вложения. В чистый долг они не входят, поэтому вклад, вернувшийся
    на счета, снижает долг, а новый — увеличивает. Объяснение вложениями вычитается из необъяснённого остатка."""
    limit, rest, extra = load.start[1] * NOTABLE_DEBT, load.other, ""
    if abs(rest) < limit:
        return None
    if deposits * rest > 0 and abs(deposits) >= limit:
        extra = (f"Краткосрочные вложения уменьшились на {bln(-deposits)} ₽: эти деньги вернулись на счета и снизили чистый долг. " if deposits < 0 else
                 f"В краткосрочные вложения ушло {bln(deposits)} ₽: это тоже деньги компании, но в чистом долге они не вычитаются. ")
        rest -= deposits
        if abs(rest) < limit:
            return None   # вложения объяснили почти всё
    way = "вырос" if rest > 0 else "снизился"
    return Point("debt", ASK, f"Чистый долг за {period_name(load.period)}: было {bln(load.start[1])} ₽, стало {bln(load.end)} ₽. Денежный поток и дивиденды объясняют не всё. {extra}"
                 f"Ещё на {bln(abs(rest))} ₽ долг {way} по другим причинам. Обычно это покупка или продажа компаний, выкуп своих акций, обмен долга на акции, "
                 "начисленные, но не уплаченные проценты или курс валют.", False,
                 f"почему чистый долг {way} ещё на {bln(abs(rest))} ₽ сверх денежного потока за {period_name(load.period)}?")


def points(engine: Engine, period: Period, *, bank: bool) -> list[Point]:
    """Крупные изменения капитала и долга, которых не объясняют прибыль и денежный поток."""
    found = []
    for p in dict.fromkeys((period, fiscal(last_year(period)))):
        equity = bridge(engine, "equity", p)
        # у банка капитал — малая часть активов, поэтому «прочее» соразмеряется с самим капиталом
        scale = value(engine, "total_assets" if flow_base(engine) == "revenue" else "equity_total", fiscal(p.end.year - 1))
        if equity and scale and abs(equity.other) >= scale * NOTABLE_EQUITY:
            profit, way = value(engine, "net_profit", p), "вырос" if equity.other > 0 else "уменьшился"
            result = f"{'прибыль' if profit >= 0 else 'убыток'} {bln(abs(profit))} ₽"
            paid = any(n == "dividends_paid" for n, _, _ in equity.moves)   # сколько выплачено, видно не во всех отчётах
            known, usual = "прибыли и дивидендов" if paid else "прибыли", "дивиденды (их суммы в формах отчёта нет), " if not paid and equity.other < 0 else ""
            found.append(Point("debt", ASK, f"Капитал за {period_name(p)}: было {bln(equity.start[1])} ₽, стало {bln(equity.end)} ₽, при этом {result}. "
                               f"Ещё на {bln(abs(equity.other))} ₽ он {way} не из-за {known}. Обычно это {usual}выпуск или выкуп акций, обмен долга на акции или переоценка; "
                               "причина — в отчёте об изменениях капитала.", False,
                               f"за счёт чего капитал {way} на {bln(abs(equity.other))} ₽ сверх {known} за {period_name(p)}?"))
        load = None if bank else bridge(engine, "debt", p)   # у группы с банком поток состоит в основном из вкладов клиентов
        if load and load.start[1] > 0:
            placed = [value(engine, "short_term_investments", when) for when in (fiscal(p.end.year - 1), p)]
            if point := _debt_point(load, Decimal(0) if None in placed else placed[1] - placed[0]):
                found.append(point)
    return found

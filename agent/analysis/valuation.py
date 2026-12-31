"""Рыночная оценка: те же формулы реестра, но с капитализацией на дату цены.

Отчётность и цена всегда на разные даты: результаты — за 12 месяцев до отчётной даты, цена — на последний торговый день.
"""

from datetime import date

from agent.metrics.engine import Calculation, Engine, Period, Prepared
from agent.sources.moex import Quote

MULTIPLES = ("pe", "pb", "ps", "ev_to_ebitda", "ev_incl_leases_to_ebitda", "ev_to_ebit", "fcf_yield", "dividend_yield", "dividend_payout")


class MarketEngine(Engine):
    """Обычный расчёт по данным компании, к которому добавлена капитализация. Прошлых цен нет, поэтому дата только одна."""

    def __init__(self, base: Engine, quote: Quote, period_end: date) -> None:
        self.__dict__.update(base.__dict__)
        self._cache, self._active = {}, set()   # расчёты с ценой не должны попасть в общий кэш
        self.quote, self.period_end = quote, period_end

    def _stock(self, name: str, day: date) -> Prepared:
        if name != "market_cap":
            return super()._stock(name, day)
        if day != self.period_end:
            return Prepared(None, reason="цена известна только на последнюю дату", absent=True)
        return Prepared(self.quote.market_cap, notes=(f"капитализация на {self.quote.day:%d.%m.%Y}",))


def calculate(engine: Engine, quote: Quote | None, period: Period) -> dict[str, Calculation]:
    """Мультипликаторы, применимые к отрасли. Без цены считается только доля прибыли на дивиденды."""
    market = MarketEngine(engine, quote, period.end) if quote else engine
    return {m: market.calculate(m, period) for m in MULTIPLES if m in engine.allowed and (quote or m == "dividend_payout")}


def issue_note(issued: date | None, quote: Quote, period_end: date) -> str:
    """Допэмиссия между балансом и ценой: акций уже больше, а денег за них в капитале ещё нет. С новым балансом оговорка исчезает сама."""
    if issued is None or not period_end < issued <= quote.day:
        return ""
    return (f"{issued:%d.%m.%Y} компания завершила допэмиссию. Новые акции уже входят в число акций, а деньги за них в капитал "
            f"на {period_end:%d.%m.%Y} ещё не вошли, поэтому P/B здесь немного завышен.")

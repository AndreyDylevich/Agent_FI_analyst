"""Сравнение с аналогами: компании того же сектора из списка наблюдения, медиана по каждому показателю.

Сектор — запись config/industries.yaml. Если внутри сектора бизнес-модели разные, в config/watchlist.yaml у компаний
задаётся peer_group: сравниваются только совпавшие группы.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from statistics import median

LEAST = 2   # меньше двух аналогов — не сравниваем
METRICS = (("revenue", "Выручка за 12 месяцев"), ("revenue_yoy", "Рост выручки"), ("ebitda_margin", "Рентабельность EBITDA"),
           ("roic", "ROIC"), ("fcf_to_revenue", "FCF к выручке"), ("load", "Чистый долг / EBITDA"), ("ev", "EV/EBITDA"), ("pe", "P/E"))


@dataclass(frozen=True)
class Peers:
    names: tuple[str, ...] = ()   # какие компании подходят
    rows: list[tuple[str, dict[str, Decimal | None], Decimal | None]] = field(default_factory=list)   # показатель, компания → число, медиана аналогов


def group_of(company: dict) -> str:
    return company.get("peer_group") or company["industry"]["id"]


def similar(ticker: str, companies: dict[str, dict]) -> list[str]:
    """Тикеры аналогов: та же группа, сама компания не входит."""
    return [t for t, c in companies.items() if t != ticker and group_of(c) == group_of(companies[ticker])]


def compare(ticker: str, values: dict[str, dict[str, Decimal | None]], names: dict[str, str]) -> Peers:
    """values: тикер → показатель → число. Медиана считается без самой компании и только по известным числам."""
    others = [t for t in values if t != ticker]
    if len(others) < LEAST:
        return Peers(tuple(names[t] for t in others))
    rows = []
    for metric, title in METRICS:
        known = [values[t][metric] for t in others if values[t].get(metric) is not None]
        if values[ticker].get(metric) is not None and len(known) >= LEAST:
            rows.append((title, {t: values[t].get(metric) for t in (ticker, *others)}, median(known)))
    return Peers(tuple(names[t] for t in others), rows)

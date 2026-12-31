"""Сравнение с аналогами: компании того же сектора из списка наблюдения, медиана по каждому показателю.

Сектор — запись config/industries.yaml. Если внутри сектора бизнес-модели разные, в config/watchlist.yaml у компаний
задаётся peer_group: сравниваются только совпавшие группы.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from statistics import median

LEAST = 2   # меньше двух аналогов — не сравниваем
METRICS = (("revenue", "Выручка за 12 месяцев"), ("revenue_yoy", "Рост выручки"), ("ebitda_margin", "Рентабельность EBITDA"),
           ("roic", "ROIC"), ("fcf_to_revenue", "FCF к выручке"), ("load", "Чистый долг / EBITDA"), ("ev", "EV/EBITDA"),
           # банки и биржи
           ("total_assets", "Активы"), ("total_income_yoy", "Рост операционных доходов"), ("roe", "ROE"), ("cost_to_income", "Расходы / доходы"), ("fee_share", "Доля комиссий в доходах"),
           ("cost_of_risk", "Стоимость риска"), ("loans_to_deposits", "Кредиты / средства клиентов"), ("equity_to_assets", "Капитал / активы"), ("pb", "P/B"), ("pe", "P/E"))
FORMULAS = {   # показатель → формула словами
    "Выручка за 12 месяцев": "строка отчёта", "Рост выручки": "(Выручка / выручка годом ранее − 1) × 100%", "Рентабельность EBITDA": "EBITDA / выручка × 100%, за 12 мес.",
    "ROIC": "Операционная прибыль × (1 − налог) / средние (капитал + долг + аренда − деньги) × 100%", "FCF к выручке": "Свободный поток для акционеров / выручка × 100%, за 12 мес.",
    "Чистый долг / EBITDA": "Чистый долг с арендой / EBITDA за 12 мес.", "EV/EBITDA": "(Капитализация + чистый долг с арендой + доли других акционеров) / EBITDA за 12 мес.",
    "Активы": "строка отчёта", "Рост операционных доходов": "(Доходы до резервов / доходы годом ранее − 1) × 100%, с начала года",
    "ROE": "Прибыль акционеров за 12 мес. / средний капитал акционеров × 100%", "Расходы / доходы": "Операционные расходы / операционные доходы до резервов × 100%, с начала года",
    "Доля комиссий в доходах": "Чистый комиссионный доход / операционные доходы до резервов × 100%, с начала года",
    "Стоимость риска": "Резервы по кредитам, приведённые к году / средние кредиты × 100%", "Кредиты / средства клиентов": "Кредиты клиентам / средства клиентов × 100%",
    "Капитал / активы": "Капитал / активы × 100%", "P/B": "Капитализация / капитал акционеров",
    "P/E": "Капитализация / прибыль акционеров за 12 мес."}


@dataclass(frozen=True)
class Peers:
    names: tuple[str, ...] = ()   # какие компании подходят
    rows: list[tuple[str, dict[str, Decimal | None], Decimal | None]] = field(default_factory=list)   # показатель, компания → число, медиана аналогов
    ends: dict[str, date] = field(default_factory=dict)   # на какую дату последний отчёт каждой компании


def group_of(company: dict) -> str:
    return company.get("peer_group") or company["industry"]["id"]


def similar(ticker: str, companies: dict[str, dict]) -> list[str]:
    """Тикеры аналогов: та же группа, сама компания не входит."""
    return [t for t, c in companies.items() if t != ticker and group_of(c) == group_of(companies[ticker])]


def compare(ticker: str, values: dict[str, dict[str, Decimal | None]], names: dict[str, str], ends: dict[str, date] | None = None) -> Peers:
    """values: тикер → показатель → число. Медиана считается без самой компании и только по известным числам."""
    others = [t for t in values if t != ticker]
    if len(others) < LEAST:
        return Peers(tuple(names[t] for t in others))
    rows = []
    for metric, title in METRICS:
        known = [values[t][metric] for t in others if values[t].get(metric) is not None]
        if values[ticker].get(metric) is not None and len(known) >= LEAST:
            rows.append((title, {t: values[t].get(metric) for t in (ticker, *others)}, median(known)))
    return Peers(tuple(names[t] for t in others), rows, ends or {})

"""Всё, что нужно полному отчёту, в одном месте. PDF и Excel берут данные только отсюда, поэтому цифры в них одинаковые."""

import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests

import agent.metrics  # noqa: F401
from agent import config, db
from agent.analysis import bridges, disclosures, dynamics, financial, industry as sector, peers, restated, valuation
from agent.analysis.alerts import Alert, find_alerts, find_positive
from agent.analysis.background import base_date, flow_base, sharp_changes
from agent.analysis.dynamics import Point, fiscal, last_year, value
from agent.metrics.data import load_facts
from agent.metrics.engine import Calculation, Engine, Period, Prepared
from agent.metrics.registry import REGISTRY, PeriodRule, Status, get
from agent.report.names import report_title
from agent.report.short import BANK_DISTORTED
from agent.sources import moex
from agent.sources.ir_pages import HEADERS

YEARS = 5


@dataclass(frozen=True)
class Document:
    id: int
    title: str
    url: str
    published: str | None      # дата файла на сайте компании
    pages: tuple[str, ...]     # где лежат использованные цифры


@dataclass
class Dossier:
    ticker: str
    company: dict
    industry: dict
    engine: Engine
    period: Period
    quote: moex.Quote | None
    quote_note: str
    multiples: dict[str, Calculation]
    points: list[Point]
    alerts: list[Alert]
    positives: list[Alert]
    unchecked: list[str]       # пороги, которые не удалось проверить: молчание не значит «всё хорошо»
    peers: peers.Peers
    peer_names: dict[str, str]
    documents: list[Document]
    sector: sector.Industry    # сегменты, операционные показатели, описание бизнеса
    rows: list[sqlite3.Row] = field(default_factory=list)   # исходные значения
    mixed: frozenset[str] = frozenset()   # статьи, по которым «12 месяцев» сложились бы из старых и пересчитанных цифр
    shifted: dict[str, Decimal] = field(default_factory=dict)   # остатки, с которыми прошлогоднее сравнение примерное: статья → поправка, %

    @property
    def bank(self) -> bool:
        return bool(self.company.get("consolidated_bank"))

    @property
    def financial(self) -> bool:
        """Банк или биржа: свои показатели и разделы отчёта."""
        return flow_base(self.engine) != "revenue"

    @property
    def base(self) -> Period:
        """С какой датой сравниваются остатки."""
        return base_date(self.engine, self.period)

    @property
    def columns(self) -> list[tuple[str, Period]]:
        """Колонки таблиц: до пяти лет, затем прошлогодний и нынешний промежуточный период."""
        end = last_year(self.period)
        years = [fiscal(y) for y in range(end - YEARS + 1, end + 1)]
        while len(years) > 1 and value(self.engine, flow_base(self.engine), years[0]) is None:
            years = years[1:]   # истории меньше пяти лет — пустых колонок не показываем
        found = [(str(p.end.year), p) for p in years]
        if self.period.kind != "FY":
            short = {"Q1": "1 кв.", "H1": "1 пол.", "9M": "9 мес."}[self.period.kind]
            found += [(f"{short} {p.end.year}", p) for p in (self.period.shift_years(-1), self.period)]
        return found


def engine_for(conn: sqlite3.Connection, ticker: str, industries: dict) -> tuple[Engine, Period] | None:
    """Данные компании и её последний разобранный период."""
    row = conn.execute("SELECT c.id, d.period_end, d.period_type FROM documents d JOIN companies c ON c.id = d.company_id "
                       "WHERE c.ticker = ? AND d.doc_type = 'ifrs' AND d.status = 'extracted' ORDER BY d.period_end DESC, d.id DESC",
                       (ticker,)).fetchone()
    if row is None:
        return None
    facts = load_facts(conn, company_id=row["id"], standard="IFRS", scope="group", segment_name=None, line_items=config.line_items())
    end = date.fromisoformat(row["period_end"])
    engine = Engine(facts, company_id=row["id"], standard="IFRS", scope="group",
                    industry_id=config.companies()[ticker]["industry"]["id"], industries=industries)
    return engine, Period(date(end.year, 1, 1), end, row["period_type"])


def price(conn: sqlite3.Connection, company_id: int, ticker: str) -> tuple[moex.Quote | None, str]:
    """Свежая цена, а если биржа не ответила — последняя сохранённая с пояснением."""
    try:
        quote = moex.fetch(ticker)
        moex.save(conn, company_id, quote)
        return quote, ""
    except moex.MarketError as error:
        saved = moex.last_saved(conn, company_id)
        return saved, f"{error}. " + (f"Взята цена, сохранённая раньше: на {saved.day:%d.%m.%Y}." if saved else "Рыночная оценка пропущена.")


def file_date(url: str) -> str | None:
    """Дата файла на сайте компании — самое близкое к дате публикации, что сайт сообщает."""
    try:
        answer = requests.head(url, headers=HEADERS, timeout=(5, 15), allow_redirects=True)
        return parsedate_to_datetime(answer.headers["Last-Modified"]).date().isoformat() if answer.ok else None
    except (requests.RequestException, KeyError, ValueError):
        return None


def documents(conn: sqlite3.Connection, company_id: int, period: Period) -> list[Document]:
    """Отчёты, из которых взяты действующие цифры за показанные годы, со страницами."""
    since = f"{last_year(period) - YEARS + 1}-01-01"
    rows = conn.execute("SELECT DISTINCT d.*, v.location FROM source_values_current v JOIN documents d ON d.id = v.document_id "
                        "WHERE v.company_id = ? AND v.period_end >= ? ORDER BY d.period_end DESC, d.id", (company_id, since)).fetchall()
    found = {}
    for row in rows:
        found.setdefault(row["id"], (row, []))[1].append(row["location"] or "")
    unknown = [r for r, _ in found.values() if not r["published_at"] and r["url"].startswith("https://")]
    with ThreadPoolExecutor(8) as pool:
        dates = dict(zip([r["id"] for r in unknown], pool.map(lambda r: file_date(r["url"]), unknown)))
    with conn:
        for number, day in dates.items():
            if day:
                conn.execute("UPDATE documents SET published_at = ? WHERE id = ?", (day, number))

    def order(place: str) -> int:
        return int("".join(c for c in place if c.isdigit()) or 0)
    return [Document(r["id"], report_title(r), r["url"], r["published_at"] or dates.get(r["id"]), tuple(sorted({p for p in places if p}, key=order)))
            for r, places in found.values()]


def headline(engine: Engine, period: Period, quote: moex.Quote | None) -> dict[str, Decimal | None]:
    """Показатели одной компании для сравнения с аналогами — за 12 месяцев; у банков доли и стоимость риска — с начала года."""
    multiples, year = valuation.calculate(engine, quote, period), period.ltm()
    if flow_base(engine) != "revenue":
        found = {m: value(engine, m, period) for m in ("total_assets", "total_income_yoy", "roe", "cost_to_income", "fee_share", "cost_of_risk", "loans_to_deposits", "equity_to_assets")}
        return found | {m: multiples[m].result.value for m in ("pe", "pb") if m in multiples}
    revenue, free = (engine._resolve(n, PeriodRule.LTM, period).value for n in ("revenue", "fcf_to_equity"))
    ebitda = engine._resolve("ebitda", PeriodRule.LTM, period).value if "ebitda" in engine.allowed else None

    def known(name: str) -> Decimal | None:
        return multiples[name].result.value if name in multiples else None
    return {"revenue": revenue, "revenue_yoy": value(engine, "revenue_yoy", period),
            "ebitda_margin": ebitda / revenue * 100 if ebitda is not None and revenue else None, "roic": value(engine, "roic", year),
            "fcf_to_revenue": free / revenue * 100 if free is not None and revenue else None,
            "load": value(engine, "net_debt_incl_leases_to_ebitda", period), "ev": known("ev_incl_leases_to_ebitda"), "pe": known("pe")}


def compare(conn: sqlite3.Connection, ticker: str, engine: Engine, period: Period, quote, industries: dict) -> tuple[peers.Peers, dict]:
    companies, values, ends = config.companies(), {ticker: headline(engine, period, quote)}, {ticker: period.end}
    for other in peers.similar(ticker, companies):
        ready = engine_for(conn, other, industries)
        if ready:
            ends[other] = ready[1].end
            values[other] = headline(*ready, price(conn, ready[0].company_id, other)[0])
    names = {t: c["name"] for t, c in companies.items()}
    return peers.compare(ticker, values, names, ends), names


def collect(conn: sqlite3.Connection, ticker: str) -> Dossier:
    company, industries = config.companies()[ticker], config.industries()
    ready = engine_for(conn, ticker, industries)
    if ready is None:
        raise LookupError(f"По компании {company['name']} отчётов в базе ещё нет")
    engine, period = ready
    industry, bank = industries[company["industry"]["id"]], bool(company.get("consolidated_bank"))
    quote, note = price(conn, engine.company_id, ticker)
    changes = sharp_changes(engine, period)
    numeric, unchecked = find_alerts(engine, period)
    if bank:   # вклады клиентов банка искажают эти показатели, судить по ним о риске нельзя
        unchecked += [a.message for a in numeric if a.metric in BANK_DISTORTED]
        numeric = [a for a in numeric if a.metric not in BANK_DISTORTED]
    alerts = [*disclosures.current(conn, engine.company_id, str(period.end)), *numeric]
    compared, names = compare(conn, ticker, engine, period, quote, industries)
    rows = conn.execute("SELECT v.*, d.url, d.period_type AS doc_kind, d.period_end AS doc_end FROM source_values_current v JOIN documents d ON d.id = v.document_id "
                        "WHERE v.company_id = ? AND v.scope = 'group' AND v.standard = 'IFRS' ORDER BY v.id", (engine.company_id,)).fetchall()
    about = sector.collect(conn, engine.company_id, industry, period.end)
    return Dossier(
        ticker, company, industry, engine, period, quote, note, valuation.calculate(engine, quote, period),
        (financial.analyse(engine, period) if flow_base(engine) != "revenue" else
         dynamics.analyse(engine, period, bank=bank, leases_matter=bool(industry.get("leases_matter")))) + sector.points(about.segments)
        + bridges.points(engine, period, bank=bank),
        alerts, [a for a in find_positive(engine, period, changes) if not (bank and a.metric in BANK_DISTORTED)], unchecked,
        compared, names, documents(conn, engine.company_id, period), about, rows, restated.mixed_items(conn, engine.company_id, period),
        restated.shifted_items(conn, engine.company_id, period, base_date(engine, period)))


# ---------- Почему показателя нет ----------

def _missing(prepared: Prepared, name: str) -> list[str]:
    """Строки отчёта, которых не хватило, — до самого низа цепочки расчётов."""
    if prepared.value is not None:
        return []
    deeper = [leaf for c in prepared.calculations if c.result.value is None
              for inner, p in c.inputs.items() if inner in get(c.result.metric_id).inputs
              for leaf in _missing(p, get(c.result.metric_id).input_items.get(inner, inner))]
    named = [n for n in re.findall(r"[a-z][a-z0-9_]{2,}", prepared.reason or "") if n in config.line_items() or n in REGISTRY]
    return deeper or named or [name]


def why_not(calculation: Calculation) -> str:
    """Причина обычными словами."""
    result, d = calculation.result, get(calculation.result.metric_id)
    if result.status is Status.NOT_APPLICABLE:
        return dynamics.readable(result.reason or "").replace("Знаменатель ", "").replace(" — показатель неприменим", ": делить на такое число нет смысла")
    lost = [leaf for name in d.inputs for leaf in _missing(calculation.inputs[name], d.input_items.get(name, name))]
    names = {k: v["name"] for k, v in config.line_items().items()} | {k: m.name for k, m in REGISTRY.items()}
    if calculation.blocked and "расхождение" in (result.reason or ""):
        return "в отчётах цифры не сходятся между собой: " + ", ".join(f"«{names.get(n, n)}»" for n in dict.fromkeys(lost))
    return "в отчётах за нужные периоды нет строки " + ", ".join(f"«{names.get(n, n)}»" for n in dict.fromkeys(lost))


def not_calculated(dossier: Dossier, metrics: tuple[str, ...]) -> list[tuple[str, str]]:
    """Показатели, которых нет в отчёте, с причинами."""
    found = [(get(m).name, why_not(c)) for m, c in ((m, dossier.engine.calculate(m, dossier.period)) for m in metrics if m in dossier.engine.allowed)
             if c.result.value is None]
    return found + [(get(m).name, why_not(c)) for m, c in dossier.multiples.items() if c.result.value is None]


def database() -> sqlite3.Connection:
    return db.init_db()

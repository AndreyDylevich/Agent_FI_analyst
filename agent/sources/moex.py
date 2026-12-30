"""Цена и число акций с Московской биржи (открытый сервис ISS, без ключа).

Капитализация = Σ (цена закрытия × число выпущенных акций) по обыкновенным и привилегированным акциям.
Число акций — все выпущенные, вместе с выкупленными самой компанией: так же считает биржа.

Серверам GitHub биржа отвечает не всегда, поэтому каждая автоматическая проверка сохраняет цены впрок:
.venv/bin/python -m agent.sources.moex
"""

import sqlite3
import time
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import requests

from agent import config, db
from agent.config import ROOT
from agent.sources.ir_pages import HEADERS

URL = "https://iss.moex.com/iss/engines/stock/markets/shares/boards/TQBR/securities.json"
CA_PATH = ROOT / "certs" / "russian_trusted_root_ca.cer"   # у биржи сертификат Минцифры
CLASSES = {"1": "common", "2": "preferred"}
SOURCE = "moex"
TRIES, PAUSE = 3, 3   # секунды


class MarketError(Exception):
    pass


class Unreachable(MarketError):
    """Нет связи с биржей: спрашивать о других компаниях сейчас бесполезно."""


@dataclass(frozen=True)
class Share:
    kind: str          # common / preferred
    price: Decimal     # рублей за акцию, закрытие
    count: Decimal     # выпущено акций
    day: date          # день цены


@dataclass(frozen=True)
class Quote:
    shares: tuple[Share, ...]

    @property
    def day(self) -> date:
        """Самая старая из дат: капитализация не свежее её."""
        return min(s.day for s in self.shares)

    @property
    def market_cap(self) -> Decimal:
        # Капитализация = Σ (цена × число акций) по видам акций
        return sum((s.price * s.count for s in self.shares), Decimal("0"))


def parse(payload: dict, ticker: str) -> Quote:
    """Строки обыкновенных (ТИКЕР) и привилегированных (ТИКЕРP) акций этой компании."""
    table = payload["securities"]
    shares = []
    for row in (dict(zip(table["columns"], r)) for r in table["data"]):
        kind = CLASSES.get(str(row["SECTYPE"]))
        # привилегированные узнаём и по виду бумаги: тикер другой компании тоже может кончаться на P
        if (row["SECID"], kind) not in ((ticker, "common"), (ticker + "P", "preferred")):
            continue
        if row["PREVPRICE"] is None or not row["ISSUESIZE"] or row["CURRENCYID"] not in ("SUR", "RUB"):
            raise MarketError(f"{row['SECID']}: биржа не дала цену или число акций в рублях")
        shares.append(Share(kind, Decimal(str(row["PREVPRICE"])), Decimal(str(row["ISSUESIZE"])), date.fromisoformat(row["PREVDATE"])))
    if not any(s.kind == "common" for s in shares):
        raise MarketError(f"{ticker}: обыкновенные акции не торгуются на Мосбирже")
    return Quote(tuple(shares))


def _load(params: dict[str, str]) -> requests.Response:
    """Три попытки с паузой. Сертификат сверяется с корневым Минцифры, а если выдан не им — с обычным набором; без проверки не читаем."""
    for attempt in range(TRIES):
        for trusted in (str(CA_PATH), True):
            try:
                response = requests.get(URL, params=params, headers=HEADERS, timeout=(10, 30), verify=trusted)
                response.raise_for_status()
                return response
            except requests.exceptions.SSLError as error:
                problem = error
            except requests.RequestException as error:
                problem = error
                break   # дело не в сертификате
        if attempt < TRIES - 1:
            time.sleep(PAUSE)
    raise problem


def fetch(ticker: str) -> Quote:
    try:
        response = _load({"iss.meta": "off", "iss.only": "securities", "securities": f"{ticker},{ticker}P",
                          "securities.columns": "SECID,PREVPRICE,PREVDATE,ISSUESIZE,SECTYPE,CURRENCYID"})
        return parse(response.json(), ticker)
    except (requests.RequestException, ValueError, KeyError) as error:
        code = getattr(getattr(error, "response", None), "status_code", None)
        raise Unreachable(f"Мосбиржа не ответила: {type(error).__name__}{f' {code}' if code else ''}") from None


def save(conn: sqlite3.Connection, company_id: int, quote: Quote) -> None:
    """История цен не перезаписывается: за один день — одна строка на вид акций."""
    with conn:
        for s in quote.shares:
            conn.execute("INSERT OR IGNORE INTO market_data (company_id, date, share_class, price, shares_outstanding, market_cap, source) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (company_id, str(s.day), s.kind, str(s.price), str(s.count), str(s.price * s.count), SOURCE))


def last_saved(conn: sqlite3.Connection, company_id: int) -> Quote | None:
    """Последняя сохранённая цена — если биржа сейчас недоступна."""
    rows = conn.execute("SELECT * FROM market_data WHERE company_id = ? AND source = ? AND date = "
                        "(SELECT max(date) FROM market_data WHERE company_id = ? AND source = ?)",
                        (company_id, SOURCE, company_id, SOURCE)).fetchall()
    shares = tuple(Share(r["share_class"], Decimal(r["price"]), Decimal(r["shares_outstanding"]), date.fromisoformat(r["date"])) for r in rows)
    return Quote(shares) if shares else None


def refresh(conn: sqlite3.Connection, today: date) -> int:
    """Сохраняет цены закрытия по всем компаниям, у которых нет вчерашней. Возвращает, по скольким цена получена."""
    done = 0
    for ticker in config.companies():
        row = conn.execute("SELECT id FROM companies WHERE ticker = ?", (ticker,)).fetchone()
        saved = last_saved(conn, row["id"]) if row else None
        if row is None or (saved and saved.day >= today - timedelta(days=1)):
            continue
        try:
            save(conn, row["id"], fetch(ticker))
            done += 1
        except Unreachable as error:
            print(f"Цены: {error}", flush=True)
            break
        except MarketError as error:
            print(f"Цены: {error}", flush=True)
    return done


if __name__ == "__main__":
    print(f"Цены: получено по компаниям — {refresh(db.init_db(), date.today())}")

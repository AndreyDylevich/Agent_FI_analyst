"""Цена с биржи и мультипликаторы на числах, сверенных вручную. Без сети."""

from datetime import date
from decimal import Decimal

import pytest

from agent import config, db
from agent.analysis import valuation
from agent.metrics.engine import Engine, Fact, Period
from agent.metrics.registry import Status
from agent.sources import moex

M = Decimal("1000000")
COLUMNS = ["SECID", "PREVPRICE", "PREVDATE", "ISSUESIZE", "SECTYPE", "CURRENCYID"]


def payload(*rows):
    return {"securities": {"columns": COLUMNS, "data": [list(r) for r in rows]}}


def test_market_cap_sums_share_classes():
    # 100,5 × 1 000 + 50 × 200 = 110 500; чужая бумага с похожим тикером не входит
    quote = moex.parse(payload(("AAA", 100.5, "2026-12-29", 1000, "1", "SUR"), ("AAAP", 50, "2026-12-28", 200, "2", "SUR"),
                               ("AAAB", 9, "2026-12-29", 9, "1", "SUR")), "AAA")
    assert quote.market_cap == Decimal("110500") and quote.day == date(2026, 12, 28)


@pytest.mark.parametrize("rows", [(), (("AAA", None, "2026-12-29", 1000, "1", "SUR"),), (("AAAP", 5, "2026-12-29", 10, "1", "SUR"),)])
def test_no_price_is_an_error_not_zero(rows):
    with pytest.raises(moex.MarketError):
        moex.parse(payload(*rows), "AAA")


def test_price_history_is_kept(tmp_path):
    conn = db.init_db(tmp_path / "a.db")
    conn.execute("INSERT INTO companies (id, ticker, name) VALUES (1, 'AAA', 'А')")
    assert moex.last_saved(conn, 1) is None
    for price, day in ((10, "2026-12-28"), (12, "2026-12-29"), (12, "2026-12-29")):
        moex.save(conn, 1, moex.parse(payload(("AAA", price, day, 100, "1", "SUR")), "AAA"))
    assert conn.execute("SELECT count(*) FROM market_data").fetchone()[0] == 2
    assert moex.last_saved(conn, 1).market_cap == Decimal("1200")


YEAR = Period(date(2025, 1, 1), date(2025, 12, 31), "FY")


def engine(industry="fertilizers", **values):
    items, facts = config.line_items(), []
    for number, (name, value) in enumerate(values.items(), 1):
        flow = not config.is_stock(items[name])
        facts.append(Fact(number, 1, name, Decimal(value) * M, YEAR.end, YEAR.start if flow else None, "FY" if flow else None))
    return Engine(facts, company_id=1, standard="IFRS", scope="group", industry_id=industry, industries=config.industries())


QUOTE = moex.Quote((moex.Share("common", Decimal("100"), Decimal("10") * M, date(2026, 2, 2)),))   # 1 000 млн
FULL = dict(revenue="500", operating_profit="150", d_and_a="50", net_profit="110", net_profit_parent="100", equity_parent="400",
            debt_long_term="300", debt_short_term="100", cash_and_equivalents="50", lease_liabilities_long="40",
            lease_liabilities_short="10", non_controlling_interests="50", dividends_paid="60", lease_principal_paid="8", lease_interest_expense="2")


def test_multiples_by_hand():
    found = {m: c.result.value for m, c in valuation.calculate(engine(**FULL), QUOTE, YEAR).items()}
    assert found["pe"] == 10 and found["pb"] == Decimal("2.5") and found["ps"] == 2
    # EV = 1 000 + (400 − 50) + 50 = 1 400; EBITDA после аренды = 200 − 8 − 2 = 190
    assert found["ev_to_ebitda"] == Decimal(1400) / Decimal(190)
    # EV с арендой = 1 450; EBITDA = 200; EBIT = 150
    assert found["ev_incl_leases_to_ebitda"] == Decimal("7.25") and found["ev_to_ebit"] == Decimal(1450) / Decimal(150)
    assert found["dividend_yield"] == 6 and found["dividend_payout"] == 60


def test_loss_and_negative_equity_have_no_multiples():
    found = valuation.calculate(engine(**{**FULL, "net_profit_parent": "-5", "equity_parent": "-1", "operating_profit": "-60"}), QUOTE, YEAR)
    for m in ("pe", "pb", "ev_incl_leases_to_ebitda", "ev_to_ebit", "dividend_payout"):
        assert found[m].result.status is Status.NOT_APPLICABLE and found[m].result.value is None


def test_whole_profit_is_used_when_not_split():
    values = {k: v for k, v in FULL.items() if k not in ("net_profit_parent", "equity_parent")} | {"equity_total": "500"}
    found = valuation.calculate(engine(**values), QUOTE, YEAR)
    assert found["pe"].result.value == Decimal(1000) / Decimal(110)
    # весь капитал группы вместо доли акционеров не берём: у Роснефти в нём и чужие доли, P/B вышел бы заниженным
    assert found["pb"].result.value is None


def test_price_is_not_used_for_other_dates_and_does_not_leak():
    base = engine(**FULL)
    market = valuation.MarketEngine(base, QUOTE, YEAR.end)
    assert market.calculate("ps", YEAR).result.value == 2
    assert market.calculate("ps", YEAR.shift_years(-1)).result.value is None
    assert base.calculate("ps", YEAR).result.value is None


def test_banks_have_no_enterprise_value():
    assert set(valuation.calculate(engine("banks", **FULL), QUOTE, YEAR)) == {"pe", "pb", "dividend_yield", "dividend_payout"}


@pytest.mark.parametrize("answers,trusted", [
    (["ssl", "ok"], [False, True]),                       # сертификат не Минцифры — проверяем обычным набором
    (["timeout", "timeout", "ok"], [False, False, False]),   # сеть: повтор с паузой
    (["timeout"] * 3, [False] * 3), (["ssl"] * 6, [False, True] * 3)])
def test_exchange_retries_but_never_skips_certificate(monkeypatch, answers, trusted):
    seen, queue = [], list(answers)

    class Reply:
        def raise_for_status(self): pass
        def json(self): return payload(("AAA", 10, "2026-12-29", 100, "1", "SUR"))

    def get(url, *, verify, **rest):
        seen.append(verify is True)
        kind = queue.pop(0)
        if kind != "ok":
            raise {"ssl": moex.requests.exceptions.SSLError, "timeout": moex.requests.exceptions.ConnectTimeout}[kind]()
        return Reply()
    monkeypatch.setattr(moex.requests, "get", get)
    monkeypatch.setattr(moex.time, "sleep", lambda seconds: None)
    if answers[-1] == "ok":
        assert moex.fetch("AAA").market_cap == 1000
    else:
        with pytest.raises(moex.MarketError, match="Мосбиржа не ответила"):
            moex.fetch("AAA")
    assert seen == trusted


def test_prices_are_saved_in_advance_once_a_day(tmp_path, monkeypatch):
    conn = db.init_db(tmp_path / "a.db")
    conn.execute("INSERT INTO companies (id, ticker, name) VALUES (1, 'AAA', 'А'), (2, 'BBB', 'Б'), (3, 'CCC', 'В')")
    monkeypatch.setattr(moex.config, "companies", lambda: dict.fromkeys(["AAA", "BBB", "CCC", "NEW"]))   # NEW ещё нет в базе
    asked = []

    def fetch(ticker):
        asked.append(ticker)
        if ticker == "BBB":
            raise moex.MarketError("не торгуется")
        return moex.parse(payload((ticker, 10, "2026-12-29", 100, "1", "SUR")), ticker)
    monkeypatch.setattr(moex, "fetch", fetch)
    assert moex.refresh(conn, date(2026, 12, 30)) == 2 and asked == ["AAA", "BBB", "CCC"]   # одна неудача другим не мешает
    asked.clear()
    assert moex.refresh(conn, date(2026, 12, 30)) == 0 and asked == ["BBB"]   # вчерашняя цена есть — не спрашиваем
    asked.clear()

    def silent(ticker):
        asked.append(ticker)
        raise moex.Unreachable("нет связи")
    monkeypatch.setattr(moex, "fetch", silent)
    assert moex.refresh(conn, date(2027, 1, 5)) == 0 and asked == ["AAA"]   # связи нет — остальных не ждём


def test_share_issue_between_balance_and_price_is_explained():
    quote = moex.Quote((moex.Share("common", Decimal("52"), Decimal("100"), date(2026, 12, 29)),))
    note = valuation.issue_note(date(2026, 12, 25), quote, date(2026, 9, 30))
    assert "25.12.2026" in note and "капитал на 30.09.2026" in note and "P/B" in note
    assert valuation.issue_note(date(2026, 12, 25), quote, date(2026, 12, 31)) == ""   # вышел баланс после допэмиссии
    assert valuation.issue_note(date(2026, 12, 30), quote, date(2026, 9, 30)) == ""    # цена ещё до неё
    assert valuation.issue_note(None, quote, date(2026, 9, 30)) == ""

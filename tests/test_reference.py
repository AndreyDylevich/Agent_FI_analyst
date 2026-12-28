"""Настоящие отчёты: равенства сходятся, показатели совпадают с ручным расчётом."""

from decimal import Decimal as D

import pytest

from agent.checks import accounting
from agent.metrics.engine import Period
from agent.metrics.registry import Status
from agent.tools import reference


@pytest.mark.parametrize("ticker", ["MTSS", "SGZH", "MVID", "PHOR", "GMKN", "SGZH_9M26", "MTSS_9M26"])
def test_reports_balance(ticker):
    results = reference.run_checks(reference.load(ticker))
    assert not [(label, r) for label, r in results if r.status == accounting.MISMATCH]
    assert sum(r.status == accounting.OK for _, r in results) >= 9


def test_mismatch_and_missing_are_not_reported_as_ok():
    rule = accounting.BALANCE_RULES[0]
    values = {"non_current_assets": D("70"), "current_assets": D("30"), "total_assets": D("100")}
    assert accounting.check(rule, values).status == accounting.OK
    assert accounting.check(rule, values | {"total_assets": D("102")}).status == accounting.MISMATCH
    assert accounting.check(rule, values | {"current_assets": None}).status == accounting.INCOMPLETE


def calculate(ticker, metric):
    data = reference.load(ticker)
    return reference.build_engine(data).calculate(metric, Period(*data["flows"][0]["period"])).result


MLN = D("1000000")


def test_mts_leverage_by_hand():
    # Чистый долг = 321 871 + 394 470 − 64 487 = 651 854
    assert calculate("MTSS", "net_debt").value == D("651854") * MLN
    # EBITDA LTM = (154 609 + 125 086) + (89 215 + 70 131) − (71 263 + 64 814) = 302 964
    # Аренда LTM = (20 269 + 15 199) + (9 517 + 8 289) − (10 392 + 7 515) = 35 367
    assert calculate("MTSS", "net_debt_to_ebitda").value == D("651854") / D("267597")
    # С арендой: (651 854 + 136 810 + 35 425) / 302 964
    assert calculate("MTSS", "net_debt_incl_leases_to_ebitda").value == D("824089") / D("302964")
    # Проценты LTM = 151 338 + 64 829 − 75 178 = 140 989
    assert calculate("MTSS", "ebitda_interest_coverage").value == D("302964") / D("140989")


def test_capex_from_two_lines_and_from_one_line():
    assert calculate("MTSS", "capex").value == D("75905") * MLN    # 35 052 + 40 853
    assert calculate("SGZH", "capex").value == D("1840") * MLN     # одна строка на ОС и НМА


def test_segezha_leverage_not_applicable_when_ebitda_negative():
    # EBITDA LTM = (−50 628 + 14 503) + (−5 314 + 5 971) − (−10 288 + 7 332) = −32 512
    assert calculate("SGZH", "net_debt").value == D("77037") * MLN
    assert calculate("SGZH", "net_debt_to_ebitda").status is Status.NOT_APPLICABLE
    assert calculate("SGZH", "roe").status is Status.NOT_APPLICABLE


def test_mts_roe_not_applicable_when_equity_was_negative_inside_period():
    # Капитал акционеров: −11 717 на 31.12.2025 и 4 142 на 30.06.2026 — ROE в тысячи процентов не имеет смысла
    data = reference.load("MTSS")
    data["balances"].append({"date": __import__("datetime").date(2025, 12, 31), "values": {"equity_parent": ["-11717", 6]}})
    period = Period(*data["flows"][0]["period"])
    result = reference.build_engine(data).calculate("roe", period).result
    assert result.status is Status.NOT_APPLICABLE


def test_interest_is_summed_from_parts_when_there_is_no_total():
    # Норникель, проценты LTM = (45 928 + 4 907) + (12 085 + 2 595) − (31 890 + 2 474) = 31 151
    # EBITDA LTM = (330 729 + 117 364 + 26 973) + (235 169 + 58 384 + 7 557) − (141 895 + 56 933 + 31 791) = 545 557
    assert calculate("GMKN", "ebitda_interest_coverage").value == D("545557") / D("31151")
    # ФосАгро: чистый долг = 200 358 + 164 217 − 11 174 = 353 401
    assert calculate("PHOR", "net_debt").value == D("353401") * MLN

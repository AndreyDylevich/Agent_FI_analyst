"""Сигналы на эталонных данных Сегежи и МТС."""

from agent.analysis.alerts import find_alerts
from agent.metrics.engine import Period
from agent.report.short import build
from agent.tools import reference


def prepare(ticker):
    data = reference.load(ticker)
    return reference.build_engine(data), Period(*data["flows"][0]["period"])


def test_segezha_critical_first_and_not_duplicated():
    alerts, unchecked = find_alerts(*prepare("SGZH"))
    assert [a.severity for a in alerts[:3]] == ["critical"] * 3
    assert len({a.metric for a in alerts}) == len(alerts)
    assert any("EBITDA LTM выше 3,0x" in m for m in unchecked)   # не посчитано — сказано прямо


def test_mts_has_no_critical():
    assert {a.severity for a in find_alerts(*prepare("MTSS"))[0]} == {"warning"}


def test_message_has_numbers_and_no_percent_for_loss():
    text = build("Сегежа", *prepare("SGZH"), notes=[])
    assert "Выручка: 38,0 млрд (2025: 44,8 млрд, −15,3%)" in text
    assert "Чистая прибыль: −15,3 млрд (2025: −21,8 млрд, убыток меньше на 29,9%)" in text

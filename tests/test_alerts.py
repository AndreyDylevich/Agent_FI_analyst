"""Сигналы на эталонных данных Сегежи и МТС."""

from decimal import Decimal

from agent import config
from agent.analysis.alerts import find_alerts
from agent.metrics.engine import Period
from agent.report.short import _explain_ratio, build
from agent.tools import reference


def prepare(ticker):
    data = reference.load(ticker)
    return reference.build_engine(data), Period(*data["flows"][0]["period"])


def test_segezha_critical_first_and_not_duplicated():
    alerts, unchecked = find_alerts(*prepare("SGZH"))
    assert [a.severity for a in alerts[:3]] == ["critical"] * 3
    assert len({a.metric for a in alerts}) == len(alerts)
    assert any("EBITDA выше 3,0x" in m for m in unchecked)   # не посчитано — сказано прямо


def test_mts_has_no_critical():
    assert {a.severity for a in find_alerts(*prepare("MTSS"))[0]} == {"warning"}


def text_of(ticker, **more):
    return build("Альфа", *prepare(ticker), notes=[], industry=config.industries()["forestry"], **more)


def test_message_layout():
    text = text_of("SGZH")
    assert "Выручка:\n2026: 38,0 млрд ₽\n2025: 44,8 млрд ₽\n(−15,3%)" in text
    # убыток 21,8 → 15,3: назван убытком, минус в скобках значит «стал меньше»
    assert "Чистый убыток:\n2026: 15,3 млрд ₽\n2025: 21,8 млрд ₽\n(−29,9%)" in text
    assert "Лесная и целлюлозно-бумажная промышленность" in text.splitlines()[0]


def test_message_has_no_clutter():
    text = text_of("SGZH")
    for word in ("неприменим", "недостаточно данных", "н/д", "Не проверено", "Рентабельность капитала", "теперь", "не нашли", "сильнее всего"):
        assert word not in text


def test_debt_and_liquidity_are_explained_once():
    text = text_of("SGZH")
    debt = text[text.index("ДОЛГ И ЛИКВИДНОСТЬ"):text.index("ТРЕВОЖНЫЕ СИГНАЛЫ")]
    assert debt.count("Что это значит:") >= 4
    assert "Для инвестора:" in text
    ratio = text[text.index("Текущая ликвидность ниже"):]
    assert "Что это значит" not in ratio.split("Для инвестора:")[0]


def test_balance_date_is_stated_once_under_debt_heading():
    text = text_of("SGZH")
    assert "<b>ДОЛГ И ЛИКВИДНОСТЬ</b>\nПоследний опубликованный баланс — на 30.06.2026, более свежего компания ещё не раскрыла\n\n" in text
    assert text.count("Последний опубликованный баланс") == 1


def test_source_link_is_last():
    lines = text_of("SGZH", sources=[("Отчёт", "https://example.org/a.pdf?x=1&y=2")]).splitlines()
    assert lines[-1] == '📄 <a href="https://example.org/a.pdf?x=1&amp;y=2">Отчёт</a>'


def test_explanations_cover_any_value():
    for metric, texts in config.load("explain")["metrics"].items():
        if "bands" not in texts:
            assert {"up", "down"} <= texts.keys()
            continue
        assert "below" not in texts["bands"][-1]
        edges = [Decimal(b["below"]) for b in texts["bands"][:-1]]
        assert edges == sorted(edges), metric
        for value in ("-3", "0.1", "1.2", "3.5", "99"):
            assert _explain_ratio(metric, Decimal(value))[0].endswith(".")

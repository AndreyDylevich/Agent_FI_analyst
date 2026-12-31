"""Сигналы на эталонных данных Сегежи и МТС."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from agent import config
from agent.analysis import alerts as signals
from agent.analysis.alerts import find_alerts, find_positive
from agent.analysis.background import Change
from agent.metrics.engine import Period
from agent.metrics.registry import REGISTRY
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


class Numbers:
    """Показатель → (в этом году, в прошлом)."""
    def __init__(self, **values):
        self.values, self.allowed = values, set(REGISTRY) - {"total_income"}   # обычная компания, не банк

    def _pick(self, name, year):
        pair = self.values.get(name)
        value = None if pair is None else pair[0 if year == 2026 else 1]
        return SimpleNamespace(value=None if value is None else Decimal(value))

    def _flow(self, name, period):
        return self._pick(name, period.end.year)

    def _stock(self, name, day):
        return self._pick(name, day.year)

    def calculate(self, name, period):
        return SimpleNamespace(result=self._pick(name, period.end.year))


def positive(changes=(), **values):
    period = Period(date(2026, 1, 1), date(2026, 12, 31), "FY")
    return {a.metric: a.message for a in find_positive(Numbers(total_assets=("1", "1"), **values), period, list(changes))}


def test_positive_needs_exact_condition():
    assert positive() == {}   # нет данных — нет и сигнала
    assert "net_profit" in positive(net_profit=("5", "-3"))
    assert positive(net_profit=("5", "3")) == positive(net_profit=("-1", "-3")) == {}
    assert "equity_parent" in positive(equity_parent=("5", "-3"))
    assert "fcf_simple" in positive(fcf_simple=("5", "3")) and positive(fcf_simple=("5", "-3")) == positive(fcf_simple=("5", None)) == {}
    assert "cash_to_short_term_debt" in positive(cash_to_short_term_debt=("1", "0")) and not positive(cash_to_short_term_debt=("0.99", "0"))
    assert not positive(ebitda_interest_coverage=("3.9", "1"))


def test_positive_debt_is_said_once():
    assert positive(net_debt_to_ebitda=("0.9", "2.5")) == {"net_debt_to_ebitda": "Чистый долг / EBITDA ниже 1,0x"}
    assert "снизился за год" in positive(net_debt_to_ebitda=("1.9", "2.5"))["net_debt_to_ebitda"]
    assert positive(net_debt_to_ebitda=("2.1", "2.5")) == {}


def test_positive_sharp_change_has_direction():
    up, down = (lambda m: Change(m, Decimal(9), Decimal(5), False)), (lambda m: Change(m, Decimal(5), Decimal(9), False))
    assert list(positive([up("ebitda")])) == ["ebitda"] and positive([down("ebitda")]) == {}
    assert list(positive([down("net_debt")])) == ["net_debt"] and positive([up("net_debt")]) == {}
    assert positive([Change("ebitda", Decimal(-2), Decimal(-9), False)]) == {}   # убыток меньше — ещё не успех


def test_signals_have_no_icons_and_no_banned_words():
    text = text_of("SGZH")
    assert "🔴" not in text and "🟠" not in text
    assert text.index("ТРЕВОЖНЫЕ СИГНАЛЫ") < text.index("ПОЗИТИВНЫЕ СИГНАЛЫ")
    for signal in config.load("thresholds")["positive"]:
        assert signal["metric"] and signal["leads_to"] and "год назад" not in signal["means"]
        signals._means(signal, Decimal("2.5"))


def test_sharp_change_is_marked():
    change = Change("revenue", Decimal(38), Decimal(45), False)
    text = text_of("SGZH", changes=[change])
    assert "🔸 <b><i>Выручка:</i></b>\n<b><i>2026: 38,0 млрд ₽</i></b>" in text and text.count("🔸") == 2   # показатель и пояснение внизу


def test_disclosure_comes_first_with_quote_and_page():
    found = signals.Alert("critical", "Нарушены условия", None, "", "", "Риск", quote="не были соблюдены", source=("Отчёт, стр. 7", "https://a.example/1.pdf#page=7"))
    text = text_of("SGZH", disclosures=[found])
    assert "<b>ТРЕВОЖНЫЕ СИГНАЛЫ</b>\n<b>Нарушены условия</b>\nВ отчёте сказано: «не были соблюдены» — " in text
    assert '<a href="https://a.example/1.pdf#page=7">Отчёт, стр. 7</a>\nДля инвестора: Риск.' in text

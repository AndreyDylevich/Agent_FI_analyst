"""Новости и строки отчёта — без сети: статьи и модель подменены."""

from datetime import date
from decimal import Decimal as D

from agent.analysis import background as bg
from agent.analysis.alerts import find_alerts
from agent.extract.llm import Answer, LLMBlocked
from agent.metrics.engine import Period
from agent.report.short import _change
from agent.sources import news
from agent.sources.news import Article
from agent.tools import reference

H1 = Period(date(2026, 1, 1), date(2026, 6, 30), "H1")


def article(title, text="", day=date(2026, 8, 25), source="Интерфакс"):
    return Article(title, source, day, "https://example.org/a", text)


def quotes(metric, *articles):
    return [c.quote for c in bg.candidates(metric, list(articles), H1, ["Альфа"])]


def test_sentence_needs_metric_move_cause_and_period():
    text = ("Чистая прибыль снизилась на 30% из-за роста цен на сырьё в первом полугодии. Чистая прибыль снизилась на 30%, сообщила компания вчера. "
            "Акции компании упали из-за решения Банка России по ставке. В 2024 году прибыль упала из-за разовых списаний прошлых лет.")
    assert quotes("net_profit", article("Альфа отчиталась за полугодие", text)) == [
        "Чистая прибыль снизилась на 30% из-за роста цен на сырьё в первом полугодии."]


def test_event_after_period_is_not_a_cause():
    # атака в октябре не может объяснить затраты, которые были до 30 июня
    text = "Капитальные затраты вырастут из-за восстановления после атаки беспилотников в октябре."
    assert quotes("capex", article("Альфа восстанавливает дата-центр", text, date(2026, 10, 12))) == []


def test_title_of_company_action_is_not_a_cause():
    assert quotes("net_profit", article("Альфа увеличила чистую прибыль за полугодие")) == []
    assert quotes("cfo", article("Скачок стоимости серы сократил денежный поток Альфы за полугодие"))


def test_subsidiary_with_similar_name_is_excluded():
    assert not bg.mentions(article("МТС-банк увеличил прибыль"), ["МТС"], ["МТС Банк"])
    assert bg.mentions(article("МТС и МТС-банк отчитались"), ["МТС"], ["МТС Банк"])


def test_blocked_question_is_split_and_unknown_numbers_dropped():
    class Provider:
        def ask_json(self, system, text, schema):
            if "плохая" in text:
                raise LLMBlocked("фильтр")
            return Answer({"numbers": [1, 99]}, 1)
    assert bg._choose(Provider(), "s", "h", ["а", "б", "плохая", "г"]) == [1]


def test_only_allowed_sources_are_taken():
    feed = lambda s: f"<item><title>Т - {s}</title><link>l</link><pubDate>Mon, 24 Aug 2026 07:00:00 GMT</pubDate><source url='u'>{s}</source></item>"
    raw = f"<rss><channel>{feed('Интерфакс')}{feed('Чей-то блог')}</channel></rss>".encode()
    assert [(a.title, a.source) for a in news._parse_feed(raw, {"Интерфакс"})] == [("Т", "Интерфакс")]


def test_page_text_takes_article_not_neighbours():
    page = ("<meta name='x'><p>Соседняя новость о совершенно другой компании, которая сюда попасть не должна никак.</p>"
            "<article><p>Прибыль компании снизилась из-за подорожания сырья, говорится в отчётности за полугодие.</p></article>")
    assert news.page_text(page.encode()) == "Прибыль компании снизилась из-за подорожания сырья, говорится в отчётности за полугодие."


def test_change_wording():
    m = D(10) ** 9
    assert _change(110 * m, 100 * m, "2025") == " (2025: 100,0 млрд, +10,0%)"
    assert _change(-5 * m, -10 * m, "2025", "cfo") == " (2025: −10,0 млрд, отток меньше на 50,0%)"
    assert _change(-5 * m, 10 * m, "2025", "cfo") == " (2025: 10,0 млрд, теперь минус)"


def test_every_alert_is_explained_with_company_numbers():
    data = reference.load("SGZH")
    alerts, _ = find_alerts(reference.build_engine(data), Period(*data["flows"][0]["period"]))
    assert all(a.means and a.leads_to and "{" not in a.means for a in alerts)
    assert "0,34 ₽" in {a.metric: a.means for a in alerts}["current_ratio"]
    assert "15,0 млрд ₽" in {a.metric: a.means for a in alerts}["equity_total"]


def test_forecast_is_not_a_cause_and_same_event_is_shown_once():
    text = "Допускаем снижение чистой прибыли из-за роста расходов на сырьё в первом полугодии."
    assert quotes("net_profit", article("Альфа отчиталась за полугодие", text)) == []
    same = [article("Альфа начала размещение облигаций серии 28"), article("Альфа начинает размещение облигаций серии 28")]
    assert len(bg._distinct([*same, article("Агентство понизило рейтинг Альфы")])) == 2


def test_october_attack_is_not_an_event_of_nine_months():
    period = Period(date(2026, 1, 1), date(2026, 9, 30), "9M")
    assert not bg.in_period(article("Дата-центр Альфы пострадал из-за атаки БПЛА", day=date(2026, 10, 9)), period)
    assert bg.in_period(article("Дата-центр Альфы остановлен после пожара", day=date(2026, 5, 9)), period)
    assert bg.in_period(article("Альфа закрыла почти половину магазинов за год", day=date(2026, 11, 1)), period)
    assert not bg.in_period(article("Альфа опубликовала сильную отчётность", day=date(2026, 2, 12)), period)

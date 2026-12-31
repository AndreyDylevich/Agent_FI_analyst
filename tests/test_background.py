"""Новости и строки отчёта — без сети: статьи и модель подменены."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from agent.analysis import background as bg
from agent.analysis.alerts import find_alerts
from agent.extract.llm import Answer, LLMBlocked, LLMError
from agent.metrics.engine import Period
from agent.report.short import _signed, build, change_percent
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


def test_zero_change_has_no_sign():
    assert _signed(D("-0.04"), "%") == "0,0%" and _signed(D("-0.06"), "%") == "−0,1%"


def test_change_percent_sign():
    assert change_percent(D(110), D(100)) == 10
    assert change_percent(D(-12), D(-10)) == 20 and change_percent(D(-5), D(-10)) == -50   # убыток вырос — плюс, сократился — минус
    assert change_percent(D(5), D(-10)) == 150 and change_percent(D(-5), D(10)) == -150     # смена знака
    assert change_percent(D(-22100), D(200)) is None and change_percent(D(1), D(0)) is None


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
    sale = [article("Легендарный сайт ушёл с молотка: Альфа избавилась от него за 35 миллиардов"), article("Альфа закрыла сделку по продаже сервиса за 35 млрд рублей")]
    assert bg._distinct(sale) == sale[:1]   # одна и та же сумма — одно событие


def test_october_attack_is_not_an_event_of_nine_months():
    period = Period(date(2026, 1, 1), date(2026, 9, 30), "9M")
    assert not bg.in_period(article("Дата-центр Альфы пострадал из-за атаки БПЛА", day=date(2026, 10, 9)), period)
    assert bg.in_period(article("Дата-центр Альфы остановлен после пожара", day=date(2026, 5, 9)), period)
    assert not bg.in_period(article("Альфа закрыла почти половину магазинов за год", day=date(2026, 11, 1)), period)
    assert not bg.in_period(article("Альфа опубликовала сильную отчётность", day=date(2026, 2, 12)), period)


def test_every_large_item_is_checked_and_small_ones_skipped():
    data = reference.load("SGZH_9M26")
    period = Period(*data["flows"][0]["period"])
    found = {c.metric: c for c in bg.sharp_changes(reference.build_engine(data), period)}
    # краткосрочный долг: 24 972 → 54 692 (+119%) к 31 декабря; проценты уплаченные: 17 234 → 9 478 (−45%)
    assert found["debt_short_term"].stock and found["debt_short_term"].direction == "вырос"
    assert found["interest_paid"].direction == "снизился" and "net_profit" in found
    # деньги −37%, но это 0,8% активов; запасы изменились на 8%
    assert not {"cash_and_equivalents", "inventories"} & found.keys()


def test_factor_stands_under_strong_change():
    data = reference.load("SGZH_9M26")
    engine, period = reference.build_engine(data), Period(*data["flows"][0]["period"])
    background = bg.Background(causes=(bg.Cause("interest_paid", "Ставка снизилась на 5%", article("Альфа"), "снижение <ставки>"),))
    text = build("Альфа", engine, period, [], background=background, changes=bg.sharp_changes(engine, period), today=date(2026, 12, 29))
    assert ("<b><i>Краткосрочный долг:</i></b>\n<b><i>30.09.2026: 54,7 млрд ₽</i></b>\n<b><i>31.12.2025: 25,0 млрд ₽</i></b>\n<b><i>(+119,0%)</i></b>\n"
            "Фактор (из отчёта): одновременно долгосрочный долг снизился на 15,8 млрд") in text
    assert "Фактор: снижение &lt;ставки&gt; — <a href=" in text and "Ставка снизилась на 5%" not in text


def test_change_is_compared_with_own_history(monkeypatch):
    """Прибыль выросла на 5% выручки. Обычные колебания 1–2% — это много, 10–20% — обычное дело."""
    data = reference.load("SGZH_9M26")
    engine, period = reference.build_engine(data), Period(*data["flows"][0]["period"])
    sharp = lambda: {c.metric for c in bg.sharp_changes(engine, period)}
    monkeypatch.setattr(bg, "_history", lambda *_: [D("0.01"), D("0.01"), D("0.02"), D("9")])   # один бурный год не мешает
    assert "net_profit" in sharp()
    monkeypatch.setattr(bg, "_history", lambda *_: [D("0.01"), D("9"), D("9")])
    # обычным стало любое изменение: остались только скачки. Краткосрочный долг +119%; прибыль и проценты уплаченные (−45%) — не скачок
    assert "debt_short_term" in sharp() and not {"net_profit", "interest_paid"} & sharp()
    monkeypatch.setattr(bg, "_leap", lambda *_: False)
    assert not sharp()


@pytest.mark.parametrize("now,before,leap", [
    (200, 100, True), (199, 100, False), (49, 100, True), (50, 100, False),
    (-200, -100, True), (-60, -100, False),                              # убыток вырос вдвое; сократился на 40%
    (5, -100, True), (-5, 100, True), (0, 100, True), (100, 0, True)])   # смена знака, до нуля, из нуля
def test_leap(now, before, leap):
    assert bg._leap(D(now), D(before), bg.load("news")) is leap


def test_small_leap_is_not_strong(monkeypatch):
    """Втрое, но меньше 2% выручки — мелочь."""
    data = reference.load("SGZH_9M26")
    engine, period = reference.build_engine(data), Period(*data["flows"][0]["period"])
    monkeypatch.setattr(bg, "_history", lambda *_: [D("9")] * 3)
    monkeypatch.setattr(bg, "_leap", lambda *_: True)
    assert "cash_and_equivalents" not in {c.metric for c in bg.sharp_changes(engine, period)}   # 0,8% активов


def test_related_event_is_chosen_from_topic_only():
    class Provider:
        def ask_json(self, system, text, schema):
            assert "концерт" not in text
            return Answer({"numbers": [1]}, 1)
    change = bg.Change("debt_short_term", D(3), D(1), True)
    options = [article("Альфа провела концерт"), article("Альфа рефинансировала кредит")]
    assert bg._related(Provider(), change, options, "h").quote == "Альфа рефинансировала кредит"


def test_search_windows_cover_every_day_once():
    found = bg._windows(date(2026, 1, 1), date(2026, 7, 5))
    assert found[0] == (date(2026, 1, 1), date(2026, 4, 1)) and found[-1][1] == date(2026, 7, 5)
    assert all((b[0] - a[1]).days == 1 for a, b in zip(found, found[1:]))


def test_model_failure_is_not_reported_as_nothing_found(monkeypatch):
    class Provider:
        def ask_json(self, system, text, schema):
            raise LLMError("пустой ответ")
    found = [article("Альфа рефинансировала кредит", day=date(2026, 3, 1))]
    monkeypatch.setattr(news, "search", lambda *_: found)
    monkeypatch.setattr(news, "read_all", lambda items: list(items))
    result = bg.collect(["Альфа"], [bg.Change("debt_short_term", D(3), D(1), True)], H1, Provider(), date(2026, 9, 1))
    assert result.unchecked == ("debt_short_term",) and not result.unexplained


def test_small_deal_and_owner_news_do_not_explain_big_change():
    loss = bg.Change("net_profit", D(-36) * 10 ** 9, D(-25) * 10 ** 9)
    assert bg._too_small("Альфа продала платформу за 194 млн руб.", loss)
    assert not bg._too_small("Альфа продала завод за 5 млрд рублей", loss) and not bg._too_small("Альфа продала завод", loss)
    assert not bg.in_period(article("Владельцы Альфы заложили долю по кредиту", day=date(2026, 3, 1)), H1)


def test_sale_of_business_is_not_offered_for_operating_cash():
    class Provider:
        def ask_json(self, *_):
            raise AssertionError("спрашивать не о чем")
    assert bg._related(Provider(), bg.Change("cfo", D(1), D(9)), [article("Альфа продала половину бизнеса")], "h") is None


def test_article_about_legal_entity_or_other_quarter_is_not_a_cause():
    quote = "Замещение рублёвых кредитов валютными привело к снижению процентных расходов компании."
    names = lambda lead: [c.quote for c in bg.candidates("interest_total", [article("Альфа отчиталась", f"{lead}\n{quote}")], H1, ["Альфа"])]
    assert names("Альфа в первом полугодии снизила прибыль по РСБУ на 64%.") == []
    assert names("Альфа в первом квартале 2026 года снизила прибыль на 64%.") == []
    assert names("Альфа в первом полугодии увеличила прибыль по МСФО.") == [quote]
    assert bg.quarter_only(article("Выручка Альфы в III квартале выросла на 15%"))
    assert not bg.quarter_only(article("Прибыль Альфы за девять месяцев выросла", "В III квартале — на 5%."))


def test_metric_named_as_a_reason_is_not_explained_by_the_sentence():
    text = "На результат за первое полугодие повлияли рост OIBDA, снижение финансовых расходов и продажа доли в компании."
    assert quotes("ebitda", article("Альфа отчиталась", text)) == []
    text = "За первое полугодие OIBDA выросла на 14% благодаря росту продаж телеком-услуг и рекламы."
    assert quotes("ebitda", article("Альфа отчиталась", text)) == [text]


def test_key_events_are_shown_even_if_model_chose_nothing(monkeypatch):
    class Provider:
        def ask_json(self, *_):
            return Answer({"numbers": []}, 1)
    found = [article("Альфа разместила облигации", day=date(2026, 8, 1)), article("Альфа провела концерт", day=date(2026, 8, 2))]
    monkeypatch.setattr(news, "search", lambda *_: found)
    monkeypatch.setattr(news, "read_all", lambda items: list(items))
    result = bg.collect(["Альфа"], [], H1, Provider(), date(2026, 9, 1))
    assert [a.title for a in result.events] == ["Альфа разместила облигации"]


def test_reason_has_no_numbers_and_nothing_new():
    cause = bg.Cause("net_profit", "Прибыль выросла в 6 раз до 85 млрд руб. благодаря росту OIBDA и продаже доли в компании.", article("Альфа"))

    def reason(text):
        class Provider:
            def ask_json(self, *_):
                return Answer({"reason": text}, 1)
        return bg._reason(Provider(), cause)
    assert reason("рост OIBDA, продажа доли в компании") == "рост OIBDA, продажа доли в компании"
    assert reason("рост до 85 млрд руб.") == "" and reason("снижение налогов") == "" and reason("") == ""


def test_period_is_taken_from_nearest_sentence_above():
    text = "За девять месяцев выручка выросла.\nВ III квартале прибыль снизилась.\nРентабельность улучшилась благодаря экономии."
    assert bg.quarter_only(article("Альфа", text), "Рентабельность улучшилась благодаря экономии.")
    assert not bg.quarter_only(article("Альфа", text), "За девять месяцев выручка выросла.")


def test_numbers_without_period_are_not_used_when_article_covers_two_periods():
    text = "Рентабельность по OIBDA улучшилась до 33,8% благодаря контролю над издержками компании."
    assert quotes("ebitda", article("Альфа отчиталась за полугодие", text + "\nВо II квартале выручка выросла.")) == []
    assert quotes("ebitda", article("Альфа отчиталась за полугодие", text)) == [text]


def test_interest_cannot_explain_operating_result():
    class Provider:
        def ask_json(self, *_):
            return Answer({"reason": "рост продаж, снижение финансовых расходов"}, 1)
    reason = lambda metric: bg._reason(Provider(), bg.Cause(metric, "Рост продаж и снижение финансовых расходов помогли.", article("Альфа")))
    assert reason("ebitda") == reason("operating_profit") == "рост продаж"
    assert reason("net_profit") == "рост продаж, снижение финансовых расходов"


def test_balance_is_compared_with_same_date_last_year():
    """Есть прошлогодний баланс на ту же дату — сравниваем с ним, 31 декабря в отчёте не появляется."""
    data = reference.load("SGZH_9M26")
    engine, period = reference.build_engine(data), Period(*data["flows"][0]["period"])
    assert bg.base_date(engine, period) == period.year_end()   # прошлогоднего баланса нет — запасной вариант
    old = [replace(f, end=date(2025, 9, 30), value=f.value * 2, source_id=f.source_id + 10_000)
           for f in engine.facts if f.start is None and f.end == date(2025, 12, 31)]
    engine.facts = (*engine.facts, *old)
    engine._cache.clear()
    assert bg.base_date(engine, period) == period.shift_years(-1)
    text = build("Альфа", engine, period, [], changes=bg.sharp_changes(engine, period))
    assert "31.12.2025" not in text and "Долг, ликвидность и баланс — на 30 сентября каждого года" in text
    # капитал: 0,2 × 2 → −22,1 млрд; между датами год, поэтому в факторе убыток за 12 месяцев
    assert "Фактор (из отчёта): убыток за 12 месяцев" in text
    # чистый долг год назад: 67,0 × 2 = 134,1 млрд; 82,1 / 134,1 − 1 = −38,8%
    assert "Чистый долг:\n2026: 82,1 млрд ₽\n2025: 134,1 млрд ₽\n(−38,8%)" in text.replace("<b><i>", "").replace("</i></b>", "")


def test_site_section_is_cut_from_title():
    def title(text):
        raw = f"<rss><channel><item><title>{text} - Retail.ru</title><link>l</link><pubDate>Tue, 08 Sep 2026 07:00:00 GMT</pubDate><source>Retail.ru</source></item></channel></rss>"
        return news._parse_feed(raw.encode(), {"Retail.ru"})[0].title
    assert title("Сеть открыла фабрику в Самаре – Новости ритейла и розничной торговли") == "Сеть открыла фабрику в Самаре"
    assert title("Сеть – лидер рынка: новости о слиянии") == "Сеть – лидер рынка: новости о слиянии"

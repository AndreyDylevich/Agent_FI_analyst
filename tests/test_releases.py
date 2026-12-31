"""Пресс-релизы без сети."""

from datetime import date
from decimal import Decimal as D

import pytest

from agent.analysis import background as bg
from agent.metrics.engine import Period
from agent.sources.ir_pages import Link
from agent.sources.news import Article
from agent.sources.releases import html_text, matches, paragraphs

NINE = Period(date(2026, 1, 1), date(2026, 9, 30), "9M")


@pytest.mark.parametrize("title,name,fits", [
    ("Пресс-релиз", "МТС 3 кв. 2026 Пресс-релиз.pdf", True), ("Пресс-релиз 2026_Q3_SGZH.pdf", "x.pdf", True),
    ("Результаты за 9 месяцев 2026 г.", "", True), ("Результаты за 9 месяцев 2025 г.", "", False),
    ("Релиз", "3Q26_Press Release_RUS_2b94.pdf", True), ("Релиз", "2Q26_Press Release_RUS_8066.pdf", False),
    ("14 ноября 2026 Пресс-релиз (9 месяцев 2025)", "x.pdf", False), ("14 ноября 2026 Пресс-релиз (9 месяцев 2026)", "x.pdf", True),
    ("Результаты по МСФО за III кв. 2026 года", "", True), ("Результаты по МСФО за II кв. 2026 года", "", False),
    ("Приложение к презентации", "financial_data_supplement_0926_rus.xlsx", True), ("Приложение к презентации", "financial_data_supplement_0626_rus.xlsx", False),
    ("Пресс-релиз 2026_Q2_SGZH.pdf", "x.pdf", False), ("Результаты за 2025 год 30.04.2026", "", False)])
def test_release_of_the_same_period(title, name, fits):
    assert matches(Link(f"https://a.example/{name}", title), NINE) == fits


def test_wrapped_lines_are_joined_and_tables_dropped():
    text = ("Ключевые результаты\nВыручка снизилась на 15% на фоне слабой рыночной конъюнктуры и\n"
            "укрепления курса рубля.\nВыручка   37 984   44 835\n• Чистый долг составил 77,0 млрд рублей.")
    assert paragraphs(text).split("\n") == [
        "Ключевые результаты", "Выручка снизилась на 15% на фоне слабой рыночной конъюнктуры и укрепления курса рубля.",
        "Чистый долг составил 77,0 млрд рублей."]


def test_text_is_taken_from_page_data():
    body = "\\u003cp\\u003eВыручка выросла благодаря ценам на металлы и росту продаж.\\u003c/p\\u003e" * 20
    assert "Выручка выросла благодаря ценам" in html_text(f'<html>{{"text":"{body}"}}</html>'.encode())


def test_sentence_is_matched_by_value_when_name_is_lost():
    # на скане название показателя на цветной плашке не распозналось, но значение — ровно наше
    text = "За 9 мес. 2026 года увеличились на 31,8% г/г, до 124,2 млрд руб. на фоне более активных инвестиций в сеть."
    release = [Article("Пресс-релиз", "пресс-релиз компании", date(2026, 11, 20), "l", text)]
    assert bg.candidates("cost_of_sales", release, NINE, ["МТС"], D("124195000000"))
    assert not bg.candidates("cost_of_sales", release, NINE, ["МТС"], D("99000000000"))


def test_quarter_is_decided_by_quote_first():
    article = Article("Результаты за девять месяцев", "s", date(2026, 11, 20), "l")
    assert bg.quarter_only(article, "Прибыль за 3 кв. 2026 года выросла") and not bg.quarter_only(article, "Прибыль выросла")

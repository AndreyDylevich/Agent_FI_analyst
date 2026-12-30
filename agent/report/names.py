"""Как периоды и отчёты называются в сообщениях."""

from collections.abc import Mapping

NAMES = {"Q1": "1 квартал", "H1": "1 полугодие", "9M": "9 месяцев", "FY": "год"}


def report_title(document: Mapping) -> str:
    """«Отчёт МСФО за 9 месяцев 2026», «Отчёт МСФО за 2025 год». Нужны url, period_type и period_end."""
    what = "Таблицы МСФО (Excel)" if document["url"].lower().endswith(".xlsx") else "Отчёт МСФО"
    kind, year = document["period_type"], document["period_end"][:4]
    return f"{what} за {year} год" if kind == "FY" else f"{what} за {NAMES[kind]} {year}"

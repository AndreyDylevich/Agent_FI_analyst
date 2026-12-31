"""Таблицы компании в Excel — без сети: книга создаётся в тесте."""

from datetime import date, datetime

import openpyxl

from agent.extract.excel import column_of, read_excel, year_ago
from agent.pipeline import detect_end


def book(path, title, header, rows):
    wb = openpyxl.Workbook()
    wb.active.append([None, "Титульный лист"])
    sheet = wb.create_sheet("Форма")
    for row in ([None, title], [None, "Суммы в млн рублей", *header], *([None, *r] for r in rows)):
        sheet.append(row)
    wb.save(path)
    return read_excel(path)


def test_quarters_are_summed_from_start_of_year(tmp_path):
    header = ["1 кв. 25", "2 кв. 25", "3 кв. 25", "4 кв. 25", 2025, "1 кв. 26", "2 кв. 26", "3 кв. 26", "Изм. % г/г"]
    rows = [["Выручка", 175512, 195394, 213772, 222508, 807186, 201273, 213456, 232474, 0.087],
            ["Расходы", -1, -2, -3.4, -5, -11.4, -1000, -2000, -3000, 0.1],
            ["Маржа", 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0]]
    pages = book(tmp_path / "a.xlsx", "Отчет о прибылях и убытках", header, rows)
    assert [p.number for p in pages] == [2] and detect_end(pages) == date(2026, 9, 30)
    assert "Выручка    647 203    584 678" in pages[0].text      # 201 273 + 213 456 + 232 474; 175 512 + 195 394 + 213 772
    assert "Расходы    (6 000)    (6)" in pages[0].text and "Маржа    -" not in pages[0].text


def test_missing_quarter_gives_no_number(tmp_path):
    pages = book(tmp_path / "a.xlsx", "Отчет о прибылях и убытках", ["2 кв. 25", "1 кв. 26", "2 кв. 26"], [["Выручка", 5, 6, 7]])
    assert "Выручка    13    -" in pages[0].text


def test_balance_is_compared_with_december(tmp_path):
    header = [datetime(2025, 9, 30), datetime(2025, 12, 31), datetime(2026, 9, 30)]
    pages = book(tmp_path / "a.xlsx", "Отчет о финансовом положении", header, [["Запасы", 1, 10306, 10646]])
    assert "30 сентября 2026   31 декабря 2025" in pages[0].text and "Запасы    10 646    10 306" in pages[0].text


def test_same_date_last_year_is_kept_apart(tmp_path):
    header = [datetime(2025, 9, 30), datetime(2025, 12, 31), datetime(2026, 9, 30)]
    pages = book(tmp_path / "a.xlsx", "Отчет о финансовом положении", header, [["АКТИВЫ"], ["Запасы", 1000.4, 10306, 10646.6], ["Новая статья", None, None, 5]])
    [(place, pair)] = year_ago(tmp_path / "a.xlsx").items()
    assert pages[0].text.splitlines()[place[1]].startswith("Запасы") and (place[0], pair) == (2, (10647, 1000))
    # годовая таблица и таблица без такой колонки: та же дата — уже 31 декабря или её нет
    book(tmp_path / "b.xlsx", "Отчет о финансовом положении", [datetime(2024, 12, 31), datetime(2025, 12, 31)], [["Запасы", 1, 2]])
    assert year_ago(tmp_path / "b.xlsx") == {}


def test_period_headers():
    assert column_of("9M 2026") == column_of("9М 2026") == column_of("9 мес. 2026") == ("ytd", 2026, 9)
    assert column_of("9М'26") == column_of("9M’26") == ("ytd", 2026, 9)
    assert column_of("Q3 2026") == column_of("3 кв. 26") == ("quarter", 2026, 3)
    assert column_of("Изм. % г/г") is None and column_of(2025) == ("ytd", 2025, 12)

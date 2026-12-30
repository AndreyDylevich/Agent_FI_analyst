"""Конвейер: дата, единица, статусы проверок и запись в базу — без сети."""

from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from agent import db, pipeline
from agent.checks import accounting
from agent.extract.pdf_text import Page
from agent.extract.statements import Extracted
from agent.pipeline import Report, detect_end, detect_unit, run_checks, save


@pytest.mark.parametrize("text,expected", [
    ("за шесть месяцев, закончившихся 30 июня 2026 года", date(2026, 6, 30)),
    ("Консолидированная отчетность за 2025 год и заключение от 5 марта 2026; на 31 декабря 2025 года", date(2025, 12, 31)),
    ("за год, закончившийся 31 декабря 2025 года", date(2025, 12, 31)),
])
def test_detect_end(text, expected):
    assert detect_end([Page(1, text)]) == expected


def test_unit_must_be_unambiguous():
    assert detect_unit([Page(1, "(в миллионах российских рублей)")]) == "млн руб."
    with pytest.raises(ValueError):
        detect_unit([Page(1, "в миллионах и в тысячах")])


def make(tmp_path, *, ocr=False, total="100", rejected=()):
    path = Path(tmp_path) / "a.pdf"
    path.write_bytes(b"x")
    values = {"non_current_assets": ("70", 5), "current_assets": ("30", 6), "total_assets": (total, 7),
              "inventories": ("9", 8), "cfo": ("50", 20), "interest_paid": ("-7", 15), "d_and_a": ("4", 3)}
    rows = {k: Extracted(k, 1, k, D(v), D(v), line) for k, (v, line) in values.items()}
    report = Report(path, date(2026, 6, 30), "млн руб.", rows, list(rejected), ocr=ocr)
    report.checks = run_checks(report)
    return report


def stored(tmp_path, report):
    conn = db.init_db(Path(tmp_path) / "t.db")
    conn.execute("INSERT INTO companies (id, ticker, name) VALUES (1, 'T', 'Т')")
    for _ in range(2):   # повторная запись того же файла ничего не дублирует
        save(conn, 1, report, url="a.pdf", source="inbox")
    return {(r["item_id"], r["period_end"]): r for r in conn.execute("SELECT * FROM source_values")}, conn


def test_saved_periods_signs_and_sections(tmp_path):
    rows, conn = stored(tmp_path, make(tmp_path))
    assert conn.execute("SELECT count(*) FROM source_values").fetchone()[0] == len(rows) == 14
    assert rows["total_assets", "2025-12-31"]["period_start"] is None      # баланс: сравнение с концом прошлого года
    assert rows["cfo", "2025-06-30"]["period_type"] == "H1"                # поток: то же полугодие год назад
    paid = rows["interest_paid", "2026-06-30"]
    assert paid["value"] == "-7" and paid["value_norm"] == "7000000"       # как в отчёте и нормализовано
    assert paid["cash_flow_section"] == "operating"                         # строка выше итога CFO


def test_dash_means_there_was_nothing(tmp_path):
    """Строка в отчёте есть, вместо числа прочерк: это ноль, который показала компания, а не отсутствие данных."""
    report = make(tmp_path)
    report.rows["dividends_paid"] = Extracted("dividends_paid", 1, "Дивиденды выплаченные", None, D("-11267"), 30)
    rows, _ = stored(tmp_path, report)
    assert rows["dividends_paid", "2026-06-30"]["value_norm"] == "0" and rows["dividends_paid", "2025-06-30"]["value_norm"] == "11267000000"
    assert ("lease_principal_paid", "2026-06-30") not in rows   # строки нет — нет и значения
    report.path = report.path.rename(tmp_path / "a.xlsx")        # в таблицах Excel пустая ячейка бывает и у неполного квартала
    (tmp_path / "t.db").unlink()
    rows, _ = stored(tmp_path, report)
    assert ("dividends_paid", "2026-06-30") not in rows and ("dividends_paid", "2025-06-30") in rows


def test_mismatch_blocks_values(tmp_path):
    rows, _ = stored(tmp_path, make(tmp_path, total="150"))
    assert rows["total_assets", "2026-06-30"]["check_status"] == accounting.MISMATCH
    assert rows["cfo", "2026-06-30"]["check_status"] == "проверено_авто"


def test_scan_needs_confirmation_by_equation(tmp_path):
    rows, _ = stored(tmp_path, make(tmp_path, ocr=True))
    assert rows["total_assets", "2026-06-30"]["check_status"] == "проверено_авто"   # подтверждено суммой
    assert rows["inventories", "2026-06-30"]["check_status"] == "не_проверено"


def test_missing_core_items_are_reported(tmp_path):
    assert "revenue" in make(tmp_path).missing_core


@pytest.mark.parametrize("title,form", [
    ("Сокращенный консолидированный отчет о финансовом положении", "balance"),
    ("Консолидированный отчет специального назначения о финансовом положении", "balance"),
    ("Отчет о прибыли или убытке и прочем совокупном доходе", "income"),
    ("Консолидированный отчет специального назначения о движении денежных средств", "cash_flow"),
])
def test_forms_are_found_by_title(title, form):
    page = Page(7, title + "\n" + "Строка  1 000  2 000\n" * 5)
    assert [name for name, found in pipeline.find_pages([page]).items() if found] == [form]


def test_restated_value_replaces_old_and_history_is_kept(tmp_path):
    from agent.pipeline import settle
    conn = db.init_db(tmp_path / "r.db")
    conn.execute("INSERT INTO companies (id, ticker, name) VALUES (1, 'A', 'А')")
    for n, end in ((1, "2025-12-31"), (2, "2026-12-31")):
        conn.execute("INSERT INTO documents (id, company_id, url, period_end) VALUES (?, 1, ?, ?)", (n, str(n), end))

    def add(document, item, value, status="проверено_авто"):
        conn.execute("INSERT INTO source_values (company_id, item_id, value, unit, value_norm, currency, period_start, period_end, "
                     "period_type, standard, scope, document_id, source, extracted_by, check_status) VALUES (1, ?, ?, 'млн руб.', ?, "
                     "'RUB', '2025-01-01', '2025-12-31', 'FY', 'IFRS', 'group', ?, 'inbox', 'gigachat', ?)",
                     (item, value, value + "000000", document, status))
    for item, old, new, status in (("revenue", "100", "150", "проверено_авто"), ("cfo", "100", "101", "проверено_авто"),
                                   ("net_profit", "100", "100", "проверено_авто"), ("cfi", "100", "700", "расхождение")):
        add(1, item, old)
        add(2, item, new, status)
    conn.commit()
    assert settle(conn, 2, "млн руб.") == ["revenue"]   # 101 против 100 — округление, 700 — несошедшееся равенство
    now = {(r["item_id"], r["value"]) for r in conn.execute("SELECT item_id, value FROM source_values_current")}
    assert now == {("revenue", "150"), ("cfo", "101"), ("net_profit", "100"), ("cfi", "100")}
    assert conn.execute("SELECT count(*) FROM source_values").fetchone()[0] == 8

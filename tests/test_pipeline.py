"""Конвейер: дата, единица, статусы проверок и запись в базу — без сети."""

from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from agent import db, pipeline
from agent.checks import accounting
from agent.extract.pdf_text import Page
from agent.extract.statements import Extracted
from agent.pipeline import Report, detect_end, detect_unit, run_checks, save, named_depreciation, proven_rows, undivided


@pytest.mark.parametrize("text,expected", [
    ("за шесть месяцев, закончившихся 30 июня 2026 года", date(2026, 6, 30)),
    ("Консолидированная отчетность за 2025 год и заключение от 5 марта 2026; на 31 декабря 2025 года", date(2025, 12, 31)),
    ("за год, закончившийся 31 декабря 2025 года", date(2025, 12, 31)),
    ("for the years ended 31 December 2023, 31 December 2022", date(2023, 12, 31)),
])
def test_detect_end(text, expected):
    assert detect_end([Page(1, text)]) == expected


def test_unit_must_be_unambiguous():
    assert detect_unit([Page(1, "(в миллионах российских рублей)")]) == "млн руб."
    assert detect_unit([Page(1, "(8 миллионах российских рублей")]) == "млн руб."   # предлог искажён на скане
    assert detect_unit([Page(1, "(expressed in millions of Russian Roubles)")]) == "млн руб."
    with pytest.raises(ValueError):
        detect_unit([Page(1, "в миллионах и в тысячах")])


def test_unit_damaged_on_one_scan_is_read_from_the_next_form():
    assert detect_unit([Page(1, "(в миллиардах российских рублей)")]) == "млрд руб."
    assert detect_unit([Page(1, "(в миллиарлах российских рублей)")], [Page(2, "(в миллиардах российских рублей)")]) == "млрд руб."
    with pytest.raises(ValueError):
        detect_unit([Page(1, "(в миллиарлах российских рублей)")], [Page(2, "без единицы")])
    with pytest.raises(ValueError):
        detect_unit([Page(1, "(в миллиардах российских рублей)")], [Page(2, "(в миллиардах долларов США)")])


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


def test_depreciation_that_names_its_parts_beats_the_wide_one(tmp_path):
    """В ОДДС «амортизация внеоборотных активов» вместе с контентом; для EBITDA нужна строка с основными средствами, НМА и арендой."""
    note = "\n".join(["                                  Три месяца              Шесть месяцев", "                               2026       2025         2026       2025",
                      "Aмортизация основных средств,", "нематериальных активов и активов в форме", "прав пользования по аренде      (25)       (19)         (49)       (37)", "Расходы      7   7   9   9"])
    report = make(tmp_path)
    wide = Extracted("d_and_a", 7, "Амортизация внеоборотных активов", D(58), D(45), 3)
    report.rows["d_and_a"] = wide
    better = named_depreciation(report, [Page(12, note)])["d_and_a"]
    assert (better.current, better.previous, better.page) == (49, 37, 12) and better.label.endswith("прав пользования")
    other = note.replace("(49)", "(48)")
    assert named_depreciation(report, [Page(12, note), Page(18, other)]) == {}   # две разные суммы — не выбираем
    report.rows["d_and_a"] = Extracted("d_and_a", 7, wide.label, D(40), D(45), 3)
    assert named_depreciation(report, [Page(12, note)]) == {}                    # часть не может быть больше целого
    report.rows["d_and_a"] = Extracted("d_and_a", 7, "Амортизация", D(58), D(45), 3)
    assert named_depreciation(report, [Page(12, note)]) == {}                    # обычную строку не трогаем


def test_balance_of_same_date_last_year_is_checked_and_saved(tmp_path):
    """В таблицах Excel бывает баланс на ту же дату прошлого года: с ним и сравниваются остатки."""
    for total, status in ((60, "проверено_авто"), (65, "расхождение")):
        report = make(tmp_path)
        report.year_ago = {"non_current_assets": D(45), "current_assets": D(15), "total_assets": D(total), "inventories": D(8)}
        report.checks = run_checks(report)
        rows, _ = stored(tmp_path, report)
        assert (rows["total_assets", "2025-06-30"]["value"], rows["total_assets", "2025-06-30"]["check_status"]) == (str(total), status)
        assert rows["total_assets", "2025-12-31"]["value"] == "100" and rows["cfo", "2025-06-30"]["value"] == "50" and len(rows) == 14 + 4
        (tmp_path / "t.db").unlink()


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


@pytest.mark.parametrize("title,accepted", [
    ("Раскрываемая промежуточная сокращенная консолидированная финансовая отчетность", True),
    ("Промежуточная сокращенная консолидированная финансовая отчетность", False)])
def test_cash_flow_may_be_absent_only_in_abbreviated_report(tmp_path, monkeypatch, title, accepted):
    numbers = "\n".join(f"Строка {i}     {i} 000     {i} 111" for i in range(1, 8))
    pages = [Page(1, f"{title} за шесть месяцев, закончившихся 30 июня 2026 года"),
             Page(2, f"Отчет о финансовом положении (в миллионах рублей)\n{numbers}"), Page(3, f"Отчет о прибылях или убытках\n{numbers}")]
    monkeypatch.setattr(pipeline, "read_pdf", lambda path: pages)
    monkeypatch.setattr(pipeline, "extract", lambda *_, **__: ([], [], 0))
    if accepted:
        assert pipeline.process(tmp_path / "a.pdf", None).kind == "H1"
    else:
        with pytest.raises(ValueError, match="cash_flow"):
            pipeline.process(tmp_path / "a.pdf", None)


def test_equity_is_undivided_only_when_nothing_says_otherwise(tmp_path):
    """Других владельцев в форме нет — весь капитал и вся прибыль принадлежат акционерам."""
    report = make(tmp_path)
    report.rows |= {k: Extracted(k, 5, k, D(v), D(v), 9) for k, v in (("equity_total", "40"), ("net_profit", "12"))}
    forms = {"balance": [Page(5, "Итого капитал 40 40")], "income": [Page(6, "Чистая прибыль 12 12")]}
    found = undivided(report, forms)
    assert (found["equity_parent"].current, found["net_profit_parent"].current) == (40, 12) and found["equity_parent"].item_id == "equity_parent"
    assert undivided(report, forms | {"balance": [Page(5, "Неконтролирующие доли участия 1 1 Итого капитал 40 40")]}).keys() == {"net_profit_parent"}
    report.path = report.path.with_suffix(".xlsx")   # таблицы компании сокращены: о прибыли судить нельзя
    assert undivided(report, forms).keys() == {"equity_parent"}
    report.rows["equity_parent"] = report.rows["equity_total"]
    assert undivided(report, forms) == {}            # строка в отчёте есть — берём её


def test_equity_is_not_undivided_when_profit_is_shared():
    """Роснефть: в кратком балансе о других владельцах не сказано, но прибыль акционеров меньше всей прибыли группы."""
    row = lambda i, a, b: Extracted(i, 5, i, D(a), D(b), 1)
    rows = {r.item_id: r for r in (row("equity_total", 9285, 9078), row("net_profit", 282, 417), row("net_profit_parent", 200, 245))}
    report = Report(Path("a.pdf"), date(2026, 6, 30), "млрд руб.", rows, [])
    forms = {"balance": [Page(5, "Итого капитал 9 285 9 078")], "income": [Page(6, "Прибыль за период 282 417")]}
    assert undivided(report, forms) == {}


def test_summary_report_may_have_no_cash_flow():
    import re
    from agent.extract.pdf_text import flat
    from agent.pipeline import DISCLOSED
    assert re.search(DISCLOSED, flat("Обобщенная промежуточная консолидированная финансовая отчетность Компании"))
    assert not re.search(DISCLOSED, flat("Промежуточная сокращенная консолидированная финансовая отчетность"))


def test_missed_row_is_found_by_equation():
    """Модель не назвала поток от финансовой деятельности: его место в отчёте указывают остальные строки ОДДС."""
    row = lambda i, a, b, n: Extracted(i, 11, i, D(a), D(b), n)
    rows = [row("cash_opening", 2013, 1034, 5), row("cfo", 2192, 3015, 0), row("cfi", -2136, -1830, 1), row("fx_effect_on_cash", -118, -27, 4), row("cash_closing", 1158, 2014, 6)]
    report = Report(Path("a.pdf"), date(2022, 12, 31), "млн руб.", {r.item_id: r for r in rows}, [])
    text = ("Операционная деятельность   2 192   3 015\nИнвестиционная деятельность   (2 136)   (1 830)\nДивиденды   (1 124)   (313)\n"
            "Чистые деньги, использованные в финансовой деятельности   (793)   (178)\nКурсы   (118)   (27)")
    forms = {"balance": [], "income": [], "cash_flow": [Page(11, text)]}
    found = proven_rows(report, forms)
    assert (found["cff"].current, found["cff"].previous, found["cff"].line) == (-793, -178, 3)
    forms["cash_flow"] = [Page(11, text.replace("(178)", "(278)"))]
    assert proven_rows(report, forms) == {}   # прошлый год не подтвердился — строку не берём
    del report.rows["cfi"]
    assert proven_rows(report, forms) == {}   # неизвестных строк две


def test_missed_profit_is_found_and_tax_sign_follows():
    row = lambda i, a, b, n: Extracted(i, 6, i, D(a), D(b), n)
    rows = [row("profit_before_tax", 684, 1519, 0), row("income_tax", -205, -379, 1), row("net_profit_parent", 277, 926, 3)]
    report = Report(Path("a.pdf"), date(2025, 9, 30), "млрд руб.", {r.item_id: r for r in rows}, [])
    forms = {"balance": [Page(5, "Итого капитал   9 196   9 157")], "cash_flow": [],
             "income": [Page(6, "Прибыль до налогообложения   684   1 519\nРасход по налогу на прибыль   (205)   (379)\nПрибыль за период   479   1 140\n"
                                "Прибыль акционеров   277   926")]}
    report.rows |= proven_rows(report, forms)
    assert (report.rows["net_profit"].current, report.rows["net_profit"].previous, report.rows["income_tax"].current) == (479, 1140, 205)
    report.rows["equity_total"] = Extracted("equity_total", 5, "Итого капитал", D(9196), D(9157), 0)
    assert "equity_parent" not in undivided(report, forms)


def test_profit_drivers_when_signs_differ_below_operating_profit():
    """Роснефть: расходы до операционной прибыли напечатаны без скобок, после неё — в скобках."""
    row = lambda i, a, b, n: Extracted(i, 6, i, D(a), D(b), n)
    text = ("Итого выручка   4 289   4 263\nАмортизация и обесценение   663   457\nПрочие затраты и расходы   2 985   3 224\nИтого затраты и расходы   3 648   3 681\n"
            "Операционная прибыль   641   582\nПрочие расходы   (195)   (14)\nПрибыль до налогообложения   446   568\nРасход по налогу на прибыль   (164)   (151)\n"
            "Прибыль за период   282   417")
    rows = [row("revenue", 4289, 4263, 0), row("operating_profit", 641, 582, 4), row("profit_before_tax", 446, 568, 6), row("net_profit", 282, 417, 8)]
    report = Report(Path("a.pdf"), date(2026, 6, 30), "млрд руб.", {r.item_id: r for r in rows}, [])
    found = {d.label: (d.now, d.before) for d in pipeline.profit_drivers(report, [Page(6, text)])}
    assert found["Прочие расходы"] == (-195, -14) and found["Амортизация и обесценение"] == (-663, -457)


def test_note_when_impairment_hides_in_depreciation():
    row = lambda i, label, a, b: Extracted(i, 6, label, D(a), D(b), 1)
    rows = {"operating_profit": row("operating_profit", "Операционная прибыль", 641, 582), "d_and_a": row("d_and_a", "Износ, амортизация и обесценение", 663, 457)}
    report = Report(Path("a.pdf"), date(2026, 6, 30), "млрд руб.", rows, [])
    assert "663 млрд руб. за этот период и 457 млрд руб." in pipeline.impairment_inside(report)[0]
    rows["d_and_a"] = row("d_and_a", "Износ, амортизация и обесценение", 470, 457)
    assert pipeline.impairment_inside(report) == []   # строка почти не изменилась
    rows["d_and_a"] = row("d_and_a", "Амортизация", 663, 457)
    assert pipeline.impairment_inside(report) == []

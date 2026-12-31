"""Полный отчёт на выдуманной компании: выводы, причины пропусков, PDF и формулы Excel. Без сети."""

from datetime import date
from decimal import Decimal

import openpyxl
import pytest
from pypdf import PdfReader

from agent import config, db
from agent.analysis import dynamics, peers
from agent.analysis.dynamics import ASK, BAD, GOOD
from agent.metrics.engine import Period
from agent.metrics.registry import REGISTRY
from agent.report import charts, dossier, formulas, full_report, workbook
from agent.sources import moex
from agent.tools import full

# млн ₽: прибыль растёт, а денег меньше; долги покупателей растут быстрее выручки
YEARS = {
    2024: dict(revenue=1000, operating_profit=150, d_and_a=50, profit_before_tax=130, income_tax=30, net_profit=100, net_profit_parent=100, cfo=180,
               capex_ppe=-60, capex_intangibles=-10, interest_expense=-20, interest_paid=-20, lease_principal_paid=-5, lease_interest_expense=-2, dividends_paid=-40,
               total_assets=1000, equity_total=400, equity_parent=400, debt_long_term=200, debt_short_term=100, cash_and_equivalents=50,
               lease_liabilities_long=15, lease_liabilities_short=5, trade_receivables=100, current_assets=300, current_liabilities=250, inventories=80,
               non_current_assets=700),
    2025: dict(revenue=1100, operating_profit=180, d_and_a=55, profit_before_tax=160, income_tax=40, net_profit=120, net_profit_parent=120, cfo=90,
               capex_ppe=-80, capex_intangibles=-10, interest_expense=-30, interest_paid=-30, lease_principal_paid=-5, lease_interest_expense=-2, dividends_paid=-60,
               total_assets=1200, equity_total=460, equity_parent=460, debt_long_term=250, debt_short_term=150, cash_and_equivalents=40,
               lease_liabilities_long=15, lease_liabilities_short=5, trade_receivables=180, current_assets=400, current_liabilities=350, inventories=82,
               non_current_assets=800),
}
QUOTE = moex.Quote((moex.Share("common", Decimal("12"), Decimal(10 ** 8), date(2026, 3, 2)),))   # 1 200 млн


@pytest.fixture
def conn(tmp_path, monkeypatch):
    conn, items = db.init_db(tmp_path / "a.db"), config.line_items()
    conn.execute("INSERT INTO companies (id, ticker, name) VALUES (1, 'PHOR', 'ФосАгро')")
    for number, (year, values) in enumerate(YEARS.items(), 1):
        conn.execute("INSERT INTO documents (id, company_id, url, doc_type, standard, period_end, period_type, status) VALUES (?, 1, ?, 'ifrs', 'IFRS', ?, 'FY', 'extracted')",
                     (number, f"https://example.com/{year}.pdf", f"{year}-12-31"))
        for item, amount in values.items():
            stock = config.is_stock(items[item])
            norm = (abs(amount) if items[item]["sign"] == "outflow" else amount) * 10 ** 6
            conn.execute("INSERT INTO source_values (company_id, item_id, original_name, value, unit, value_norm, currency, period_start, period_end, period_type, standard, "
                         "scope, document_id, source, location, extracted_by, check_status, cash_flow_section) VALUES (1, ?, ?, ?, 'млн руб.', ?, 'RUB', ?, ?, ?, 'IFRS', 'group', ?, "
                         "'ir_page', 'стр. 7', 'gigachat', 'проверено_авто', ?)",
                         (item, f"Строка {item}", str(amount), str(norm), None if stock else f"{year}-01-01", f"{year}-12-31", None if stock else "FY", number,
                          "operating" if item == "interest_paid" else None))
    conn.commit()
    monkeypatch.setattr(dossier.moex, "fetch", lambda ticker: QUOTE)
    monkeypatch.setattr(dossier, "file_date", lambda url: "2026-03-01")
    monkeypatch.setattr(full.operating, "refresh", lambda *a, **k: None)
    return conn


def test_contradictions_are_always_shown(conn):
    d = dossier.collect(conn, "PHOR")
    found = {(p.topic, p.tone): p.text for p in d.points}
    # прибыль 100 → 120, поток 180 → 90
    assert "лучше прошлогодней, а операционный денежный поток хуже: 0,1 млрд ₽ против 0,2 млрд ₽" in found["cash", BAD]
    # долги покупателей +80%, выручка +10%
    assert "выросли на 80,0%" in found["working", ASK] and "выручка выросла на 10,0%" in found["working", ASK]
    assert "Запасы" not in str(found)   # +2,5% — медленнее выручки
    # после инвестиций и аренды осталось 90 − 90 − 5 = −5, выплачено 60
    assert "выплата шла из запаса денег или в долг" in found["dividends", BAD]
    main = [p.short for p in d.points if p.main]
    assert "прибыль лучше прошлогодней, а денег от бизнеса меньше" in main


def test_growth_and_margin_words(conn):
    texts = [p.text for p in dossier.collect(conn, "PHOR").points]
    assert "Выручка за 2025 год — 1,1 млрд ₽, на 10,0% больше, чем за 2024 год." in texts
    # EBITDA 200 → 235: 20,0% → 21,4%
    assert "Рентабельность EBITDA за 2025 год — 21,4% против 20,0% годом ранее (+1,4 п.п.)." in texts
    assert "EBITDA выросла на 17,5%, выручка выросла на 10,0%: прибыль росла быстрее продаж — расходы росли медленнее выручки или помогли разовые доходы." in texts


def test_reasons_name_report_lines(conn):
    d = dossier.collect(conn, "PHOR")
    reasons = dict(dossier.not_calculated(d, ("payables_days", "gross_margin", "net_debt_to_ebitda")))
    assert reasons["Валовая рентабельность"] == "в отчётах за нужные периоды нет строки «Валовая прибыль»"
    assert "Чистый долг / EBITDA (без аренды)" not in reasons
    assert "_" not in "".join(reasons.values())   # внутренних имён в отчёте нет


def test_readable_and_bank_caveats(conn, monkeypatch):
    assert dynamics.readable("ebitda ≤ 0") == "«EBITDA» ≤ 0"
    companies = config.companies()
    companies["PHOR"]["consolidated_bank"] = True
    monkeypatch.setattr(dossier.config, "companies", lambda: companies)
    d = dossier.collect(conn, "PHOR")
    assert not [p for p in d.points if p.topic == "cash" and p.tone in (GOOD, BAD)]   # судить о деньгах по потоку с банком нельзя
    assert "Денег меньше, чем краткосрочного долга" in d.unchecked and all(a.metric != "cash_to_short_term_debt" for a in d.alerts)


def test_pdf_has_every_section(conn, tmp_path):
    path = full_report.build(dossier.collect(conn, "PHOR"), tmp_path / "r.pdf", date(2026, 3, 3))
    text = " ".join(" ".join(p.extract_text() for p in PdfReader(path).pages).replace("\xa0", " ").split())
    for title in ("1. Профиль компании", "2. Ключевые финансовые результаты", "3. Отраслевая аналитика", "4. Прибыльность и эффективность", "5. Денежные потоки",
                  "6. Финансовая устойчивость", "7. Рыночная оценка", "8. Сравнение с аналогами", "9. Риски и положительные факторы", "10. Итоговое резюме", "11. Источники"):
        assert title in text, title
    assert "Капитализация на 02.03.2026 — 1,2 млрд ₽" in text and "10,00x" in text   # P/E = 1 200 / 120
    assert "Сравнивать пока не с кем" in text and "■" not in text
    for part in ("Операционная прибыль + амортизация + обесценение", "Долг без аренды − деньги", "Капитализация / Прибыль акционеров за 12 месяцев", "строка отчёта"):
        assert part in text, part   # рядом с каждым показателем — формула
    assert "Что ухудшилось" in text and "Что улучшилось" in text and "Что стоит проверить" in text


def test_every_calculated_metric_has_its_formula(conn):
    tables = {*full_report.MARGINS, *full_report.CASH, *full_report.DEBT, *workbook.CASH, *workbook.DEBT, *full_report.RESULT_CHARTS} & set(REGISTRY)
    assert tables <= set(formulas.FORMULAS)
    for metric, (version, _) in formulas.FORMULAS.items():
        assert REGISTRY[metric].version == version, f"формула {metric} изменилась: обновите её описание в formulas.py"
    assert formulas.formula_of("revenue") == formulas.FROM_REPORT
    assert set(peers.FORMULAS) == {title for _, title in peers.METRICS}
    [head, *rows] = full_report.ratios_table(dossier.collect(conn, "PHOR"), full_report.DEBT)[-1]._cellvalues
    assert head[1].text == "формула" and rows and all(row[1].text for row in rows)


def test_charts_label_every_number():
    texts = lambda drawing: [s.text for s in drawing.contents if hasattr(s, "text")]   # noqa: E731
    fonts = ("Helvetica", "Helvetica-Bold")
    assert [charts.label(Decimal(v) * 10 ** 6) for v in ("1316900", "61400", "-61400", "-30", "0")] == ["1 317", "61,4", "−61,4", "0", "0"]
    assert charts.label(Decimal("-40.46"), "%") == "−40,5%" and charts.label(Decimal("2.69"), "x") == "2,7x"
    one = texts(charts.columns("Долг", [("2024", Decimal(5 * 10 ** 9)), ("2025", None)], 200, 100, fonts))
    assert one == ["Долг", "2024", "5,0", "2025", "нет"]   # пустое место подписано, легенды нет
    two = texts(charts.columns("Долг и деньги", [("2025", Decimal(5 * 10 ** 9))], 200, 100, fonts, second=[("2025", Decimal(2 * 10 ** 9))], names=("долг", "деньги")))
    assert two == ["Долг и деньги", "долг", "деньги", "2025", "5,0", "2,0"]
    parts = texts(charts.split("Бизнес", [("капитализация", Decimal(990 * 10 ** 9)), ("аренда", Decimal(10 ** 9))], 400, fonts))
    assert parts == ["Бизнес", "990", "капитализация", "аренда: 1,0"]   # узкая часть подписана в легенде


def test_text_does_not_repeat_charts(conn):
    d = dossier.collect(conn, "PHOR")
    hidden = [p for p in d.points if p.charted]
    assert hidden and any("Выручка за 2025 год" in p.text for p in hidden)
    full_report._fonts()
    shown = " ".join(p.text for p in full_report._items(d.points, *{p.topic for p in d.points}))
    assert not [p.text for p in hidden if p.text in shown]
    listed = " ".join(p.text.replace("\xa0", " ") for tone in (GOOD, BAD) for p in full_report._listed(d.points, tone))
    assert "Выручка выросла на 10,0%" in listed   # из отчёта вывод не пропал: он в разделе 9 и в резюме


def test_excel_keeps_all_metrics_with_formulas(conn, tmp_path):
    workbook.build(dossier.collect(conn, "PHOR"), tmp_path / "r.xlsx")
    rows = {r[0]: r for r in openpyxl.load_workbook(tmp_path / "r.xlsx", data_only=True)["Показатели"].iter_rows(min_row=4, values_only=True) if r[0]}
    assert {"Выручка", "Капитальные затраты", "Чистый долг", "Капитал / активы"} <= set(rows)
    assert "Долг без аренды − деньги" in rows["Чистый долг"] and "строка отчёта" in rows["Выручка"]


def test_excel_formulas_give_the_same_numbers(conn, tmp_path):
    d = dossier.collect(conn, "PHOR")
    assert workbook.build(d, tmp_path / "r.xlsx") == []   # каждая формула подтверждена
    formulas, values = (openpyxl.load_workbook(tmp_path / "r.xlsx", data_only=flag) for flag in (False, True))
    rows = {(r[0].value, r[1].value): (formulas["Расчёты"][r[0].row], r) for r in values["Расчёты"].iter_rows(min_row=4)}
    text, shown = rows["Рентабельность EBITDA", "2025 год"]
    assert text[2].value.startswith("='Расчёты'!") and "'Исходные'!" in text[2].value and round(shown[2].value, 4) == round(235 / 1100 * 100, 4)
    # средний капитал = (400 + 460) / 2; ROE = 120 / 430
    text, shown = rows["Рентабельность капитала (ROE)", "12 месяцев до 31.12.2025"]
    assert ")/2)" in text[2].value and round(shown[2].value, 4) == round(120 / 430 * 100, 4)
    assert rows["P/E", "на 31.12.2025"][0][2].value.startswith("='Рынок'!") or "'Рынок'!" in rows["P/E", "на 31.12.2025"][0][2].value
    sources = list(values["Исходные"].iter_rows(min_row=5, values_only=True))
    assert len(sources) == sum(len(v) for v in YEARS.values()) and all(r[9] == "стр. 7" for r in sources)
    checks = [r for r in values["Проверки"].iter_rows(min_row=5, values_only=True)]
    border = next(i for i, r in enumerate(checks) if r[1] == "период")   # ниже — таблицы «что изменило капитал и долг»
    assert {r[6] for r in checks[:border] if r[0]} == {"сошлось"}
    equity = next(r for r in checks[border:] if r[0] == "Капитал")
    assert equity[1:7] == ("2025", 400, 120, 60, 460, 0)   # 400 + 120 − 60 = 460: прочего нет


def test_exchange_failure_does_not_stop_report(conn, tmp_path, monkeypatch):
    def fail(_):
        raise moex.MarketError("Мосбиржа не ответила: ReadTimeout")
    monkeypatch.setattr(dossier.moex, "fetch", fail)
    made = full.make(conn, "PHOR", tmp_path)
    assert made.pdf.exists() and made.xlsx.exists() and "Рыночная оценка пропущена" in made.note
    moex.save(conn, 1, QUOTE)
    assert "на 02.03.2026" in full.make(conn, "PHOR", tmp_path).note


def test_peers_median_excludes_company_itself():
    companies = {t: {"industry": {"id": i}} for t, i in (("A", "x"), ("B", "x"), ("C", "x"), ("D", "y"))}
    assert peers.similar("A", companies) == ["B", "C"]
    companies["C"]["peer_group"] = "другая модель"
    assert peers.similar("A", companies) == ["B"]
    values = {t: {"pe": None if v is None else Decimal(v)} for t, v in (("A", 100), ("B", 4), ("C", 8), ("D", None))}
    [(title, _, middle)] = peers.compare("A", values, {t: t for t in values}).rows
    assert title == "P/E" and middle == 6
    assert peers.compare("A", {"A": {}, "B": {}}, {"A": "A", "B": "Б"}).rows == []


def test_debt_is_shown_when_cash_is_not_disclosed(conn, tmp_path):
    """Остаток денег не раскрыт: чистый долг не посчитать, но о росте самого долга (300 → 400) молчать нельзя."""
    from agent.report import short
    conn.execute("DELETE FROM source_values WHERE item_id = 'cash_and_equivalents'")
    d = dossier.collect(conn, "PHOR")
    text = short.build("Альфа", d.engine, d.period, notes=[])
    assert "Долг (кредиты, займы, облигации):\n2025: 0,4 млрд ₽\n2024: 0,3 млрд ₽\n(+33,3%)\nЧто это значит: Кредитов и облигаций стало больше на 0,1 млрд ₽." in text
    assert "Чистый долг" not in text
    [point] = [p for p in d.points if p.topic == "debt" and "за год вырос на 0,1 млрд ₽ (+33,3%)" in p.text]
    assert point.tone == BAD and "чистый долг не посчитать" in point.text
    pages = "\n".join(p.extract_text() for p in PdfReader(full_report.build(d, tmp_path / "a.pdf")).pages)
    assert "остаток денег не раскрыт" in " ".join(pages.split())


def test_interest_burden_says_when_the_trend_turned(conn, monkeypatch):
    """6,9x → 4,1x за годы, но 6,1x за последние 12 месяцев: «забирают всё большую часть» было бы неправдой."""
    engine, half = dossier.collect(conn, "PHOR").engine, Period(date(2026, 1, 1), date(2026, 6, 30), "H1")
    years = {2023: Decimal("6.9"), 2024: Decimal("3.3"), 2025: Decimal("4.1")}
    monkeypatch.setattr(dynamics, "history", lambda e, metric, p: years if metric == "ebitda_interest_coverage" else {})
    def ask(fresh):
        monkeypatch.setattr(dynamics, "value", lambda e, metric, p: Decimal(fresh) if metric == "ebitda_interest_coverage" else None)
        return dynamics.debt(engine, half, False)[-1].text
    assert "За 12 месяцев до 30.06.2026 — 6,10x: платить проценты снова легче." in ask("6.1")
    assert ask("4.2").endswith("Проценты забирают всё большую часть заработанного.") and ask("3.0").endswith("всё большую часть заработанного.")

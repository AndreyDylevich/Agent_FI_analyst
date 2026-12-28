"""Полный путь по файлам: PDF или Excel → GigaChat → проверки → база → короткий отчёт на экран.

Запуск:  .venv/bin/python -m agent.tools.analyze ТИКЕР свежий.pdf|xlsx [годовой.pdf ...] [--send]
--no-news — не искать новости. --send — отправить отчёт в Telegram-канал; без него только показать на экране.
Годовой отчёт за прошлый год нужен для показателей за последние 12 месяцев (LTM).
"""

import sys
from datetime import date
from pathlib import Path

import agent.metrics  # noqa: F401
from agent import config, db
from agent.analysis.background import collect, sharp_changes
from agent.checks import accounting
from agent.extract.llm import GigaChatProvider
from agent.metrics.data import load_facts
from agent.metrics.engine import Engine, Period
from agent.pipeline import process, save
from agent.report.short import NAMES, build
from agent.report.telegram import send


def main(argv: list[str], db_path: Path = db.DB_PATH) -> int:
    flags = {a for a in argv if a.startswith("--")}
    ship, argv = "--send" in flags, [a for a in argv if a not in flags]
    ticker, paths = argv[0], [Path(p) for p in argv[1:]]
    company = config.companies()[ticker]
    conn = db.init_db(db_path)
    with conn:
        conn.execute("INSERT OR IGNORE INTO companies (ticker, name) VALUES (?, ?)", (ticker, company["name"]))
    company_id = conn.execute("SELECT id FROM companies WHERE ticker = ?", (ticker,)).fetchone()["id"]
    provider, notes, latest = GigaChatProvider(), [], None
    for path in paths:
        report = process(path, provider)
        save(conn, company_id, report, url=path.name, source="inbox")
        latest = report if latest is None or report.end > latest.end else latest
        title = f"{NAMES[report.kind]} {report.end.year}"
        done = [r.status for _, r in report.checks]
        print(f"[{path.name}] {report.kind} {report.end}, {report.unit}: статей {len(report.rows)}, проверок сошлось "
              f"{done.count(accounting.OK)}, расхождений {done.count(accounting.MISMATCH)}, токенов {report.tokens}", flush=True)
        for column, r in report.checks:
            if r.status == accounting.MISMATCH:
                which = "текущий период" if column == "current" else "колонка прошлого периода"
                notes.append(f"Отчёт за {title}, {which}: не сошлось «{r.rule.name}», разница {r.difference} {report.unit}")
        for r in report.rejected:
            print(f"  отклонено {r.item_id}: {r.reason}")
        if report.missing_core:
            names = ", ".join(config.line_items()[k]["name"] for k in report.missing_core)
            notes.append(f"Отчёт за {title}: не найдены статьи: {names}")
        # оговорки свежего отчёта; про обесценение и перечитанный скан — из любого
        notes += [f"{title}: {n}" for n in report.notes if report is latest or n.startswith(("Обесценение", "Скан"))]
        if report.ocr:
            notes.append("Отчёт — скан: цифры распознаны с картинки, сверьте ключевые с оригиналом")
    if company.get("consolidated_bank"):
        notes.append("Внутри группы есть банк; активы и обязательства по сегментам не выделены, поэтому точно исключить его нельзя")
    facts = load_facts(conn, company_id=company_id, standard="IFRS", scope="group", segment_name=None,
                       line_items=config.line_items())
    engine = Engine(facts, company_id=company_id, standard="IFRS", scope="group",
                    industry_id=company["industry"]["id"], industries=config.industries())
    period = Period(date(latest.end.year, 1, 1), latest.end, latest.kind)
    background, changes = None, sharp_changes(engine, period)
    if "--no-news" not in flags:
        background = collect(company["news_names"], changes, period, provider, date.today(),
                             company.get("news_exclude", []))
    text = build(company["name"], engine, period, list(dict.fromkeys(notes)), bank=bool(company.get("consolidated_bank")),
                 drivers=latest.drivers, unit=latest.unit, background=background, changes=changes)
    print("\n" + text)
    if ship:
        send(text)
        print("\nОтправлено в Telegram")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))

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
from agent.extract.llm import GigaChatProvider, Provider
from agent.metrics.data import load_facts
from agent.metrics.engine import Engine, Period
from agent.pipeline import Report, process, save
from agent.report.short import NAMES, build
from agent.report.telegram import send
from agent.sources import releases


def company_id_of(conn, ticker: str, name: str) -> int:
    with conn:
        conn.execute("INSERT INTO companies (ticker, name) SELECT ?, ? WHERE NOT EXISTS "
                     "(SELECT 1 FROM companies WHERE ticker = ?)", (ticker, name, ticker))
    return conn.execute("SELECT id FROM companies WHERE ticker = ?", (ticker,)).fetchone()["id"]


def ingest(conn, company_id: int, path: Path, provider: Provider, *, url: str, source: str) -> Report:
    """Один файл: извлечение, проверки, запись в базу."""
    report = process(path, provider)
    save(conn, company_id, report, url=url, source=source)
    done = [r.status for _, r in report.checks]
    print(f"[{path.name}] {report.kind} {report.end}, {report.unit}: статей {len(report.rows)}, проверок сошлось "
          f"{done.count(accounting.OK)}, расхождений {done.count(accounting.MISMATCH)}, токенов {report.tokens}", flush=True)
    for r in report.rejected:
        print(f"  отклонено {r.item_id}: {r.reason}")
    return report


def remarks(report: Report, *, latest: bool) -> list[str]:
    """Оговорки к отчёту словами."""
    title, notes = f"{NAMES[report.kind]} {report.end.year}", []
    for column, r in report.checks:
        if r.status == accounting.MISMATCH:
            which = "текущий период" if column == "current" else "колонка прошлого периода"
            notes.append(f"Отчёт за {title}, {which}: не сошлось «{r.rule.name}», разница {r.difference} {report.unit}")
    if report.missing_core:
        names = ", ".join(config.line_items()[k]["name"] for k in report.missing_core)
        notes.append(f"Отчёт за {title}: не найдены статьи: {names}")
    # оговорки свежего отчёта; про обесценение и перечитанный скан — из любого
    notes += [f"{title}: {n}" for n in report.notes if latest or n.startswith(("Обесценение", "Скан"))]
    if report.ocr:
        notes.append("Отчёт — скан: цифры распознаны с картинки, сверьте ключевые с оригиналом")
    return notes


def compose(conn, company_id: int, company: dict, latest: Report, notes: list[str], provider: Provider, *,
            with_news: bool = True, link: str | None = None) -> str:
    """Показатели из базы, причины изменений из пресс-релиза и новостей, готовый текст сообщения."""
    if company.get("consolidated_bank"):
        notes = [*notes, "Внутри группы есть банк; активы и обязательства по сегментам не выделены, поэтому точно исключить его нельзя"]
    facts = load_facts(conn, company_id=company_id, standard="IFRS", scope="group", segment_name=None,
                       line_items=config.line_items())
    engine = Engine(facts, company_id=company_id, standard="IFRS", scope="group",
                    industry_id=company["industry"]["id"], industries=config.industries())
    period = Period(date(latest.end.year, 1, 1), latest.end, latest.kind)
    background, changes = None, sharp_changes(engine, period)
    if with_news:
        background = collect(company["news_names"], changes, period, provider, date.today(),
                             company.get("news_exclude", []), releases.find(company, period, date.today()))
    return build(company["name"], engine, period, list(dict.fromkeys(notes)), bank=bool(company.get("consolidated_bank")),
                 drivers=latest.drivers, unit=latest.unit, background=background, changes=changes, link=link)


def main(argv: list[str], db_path: Path = db.DB_PATH) -> int:
    flags = {a for a in argv if a.startswith("--")}
    ticker, *paths = [a for a in argv if a not in flags]
    company, conn, provider = config.companies()[ticker], db.init_db(db_path), GigaChatProvider()
    company_id = company_id_of(conn, ticker, company["name"])
    reports = [ingest(conn, company_id, Path(p), provider, url=Path(p).name, source="inbox") for p in paths]
    latest = max(reports, key=lambda r: r.end)
    notes = [n for r in reports for n in remarks(r, latest=r is latest)]
    text = compose(conn, company_id, company, latest, notes, provider, with_news="--no-news" not in flags)
    print("\n" + text)
    if "--send" in flags:
        send(text)
        print("\nОтправлено в Telegram")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))

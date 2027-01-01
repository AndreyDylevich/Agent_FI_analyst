"""Полный путь по файлам: PDF или Excel → GigaChat → проверки → база → короткий отчёт на экран.

Запуск:  .venv/bin/python -m agent.tools.analyze ТИКЕР свежий.pdf|xlsx [годовой.pdf ...] [--send]
--no-news — не искать новости. --send — отправить отчёт в личный чат Telegram; без него только показать на экране.
Годовой отчёт за прошлый год нужен для показателей за последние 12 месяцев (LTM).
"""

import sys
from datetime import date
from pathlib import Path

import agent.metrics  # noqa: F401
from agent import config, db
from agent.analysis import disclosures, restated
from agent.analysis.background import base_date, collect, sharp_changes
from agent.checks import accounting
from agent.extract.llm import GigaChatProvider, Provider
from agent.metrics.data import load_facts
from agent.metrics.engine import Engine, Period
from agent.pipeline import Report, process, save
from agent.report.names import NAMES, report_title
from agent.report.short import build
from agent.report.telegram import send
from agent.sources import releases
from agent.tools import enrich


def company_id_of(conn, ticker: str, name: str) -> int:
    with conn:
        conn.execute("INSERT INTO companies (ticker, name) SELECT ?, ? WHERE NOT EXISTS "
                     "(SELECT 1 FROM companies WHERE ticker = ?)", (ticker, name, ticker))
    return conn.execute("SELECT id FROM companies WHERE ticker = ?", (ticker,)).fetchone()["id"]


def ingest(conn, company_id: int, path: Path, provider: Provider, *, url: str, source: str, accounts: str = "corporate") -> Report:
    """Один файл: извлечение, проверки, запись в базу. accounts — вид отчётности по отрасли (config.accounts_of)."""
    report = process(path, provider, accounts)
    document_id = save(conn, company_id, report, url=url, source=source)
    disclosures.save(conn, company_id, document_id, report.findings)
    enrich.add(conn, company_id, document_id, path, report.pages, provider)
    done = [r.status for _, r in report.checks]
    print(f"[{path.name}] {report.kind} {report.end}, {report.unit}: статей {len(report.rows)}, проверок сошлось "
          f"{done.count(accounting.OK)}, расхождений {done.count(accounting.MISMATCH)}, токенов {report.tokens}", flush=True)
    for r in report.rejected:
        print(f"  отклонено {r.item_id}: {r.reason}")
    return report


def remarks(report: Report, *, latest: bool) -> list[str]:
    """Только оговорки, которые меняют смысл показанных цифр. О том, чего нет, в отчёте не пишем."""
    title, notes = f"{NAMES[report.kind]} {report.end.year}", []
    for column, r in report.checks:
        if r.status == accounting.MISMATCH:
            text = f"не сошлось «{r.rule.name}», разница {r.difference} {report.unit}"
            print(f"  {title}, {column}: {text}", flush=True)
            if latest or column == "current":
                notes.append(f"Отчёт за {title}: {text}")
    if report.missing_core:
        print(f"  {title}: не найдены статьи: {', '.join(report.missing_core)}", flush=True)
    keep = ("Обесценение", "Курсовые", "Компания пересчитала", "Часть бизнеса выбыла")
    notes += [n if latest else f"{title}: {n}" for n in report.notes if n.startswith(keep) and (latest or not n.startswith("Курсовые"))]
    if report.ocr:
        notes.append(f"Отчёт за {title} — скан: цифры распознаны с картинки, ключевые сверьте с оригиналом")
    return notes


def source_links(conn, company_id: int, period: Period) -> list[tuple[str, str]]:
    """Официальные адреса отчётов, из которых взяты цифры: свежий, за тот же период прошлого года и годовой."""
    found = []
    for end in dict.fromkeys((period.end, period.shift_years(-1).end, period.year_end().end)):
        row = conn.execute("SELECT url, period_type, period_end FROM documents WHERE company_id = ? AND doc_type = 'ifrs' AND period_end = ? "
                           "AND url LIKE 'http%' AND status = 'extracted' ORDER BY id DESC", (company_id, str(end))).fetchone()
        if row:
            found.append((report_title(row), row["url"]))
    return found


def compose(conn, company_id: int, company: dict, latest: Report, notes: list[str], provider: Provider, *,
            with_news: bool = True) -> str:
    """Показатели из базы, факторы из пресс-релиза, новостей и отчёта, готовый текст сообщения."""
    facts = load_facts(conn, company_id=company_id, standard="IFRS", scope="group", segment_name=None,
                       line_items=config.line_items())
    industries = config.industries()
    engine = Engine(facts, company_id=company_id, standard="IFRS", scope="group",
                    industry_id=company["industry"]["id"], industries=industries)
    period = Period(date(latest.end.year, 1, 1), latest.end, latest.kind)
    background, changes = None, sharp_changes(engine, period)
    if with_news:
        background = collect(company["news_names"], changes, period, provider, date.today(),
                             company.get("news_exclude", []), releases.find(company, period, date.today()), company.get("news_skip", ""))
        for metric in background.unchecked:
            print(f"  фактор не проверен (модель не ответила): {metric}", flush=True)
    base = base_date(engine, period)
    notes = [*dict.fromkeys(notes), *restated.shifted_note(restated.shifted_items(conn, company_id, period, base), base)]
    return build(company["name"], engine, period, notes, bank=bool(company.get("consolidated_bank")),
                 industry=industries[company["industry"]["id"]], extra_metrics=tuple(company.get("extra_metrics", ())),
                 drivers=latest.drivers, unit=latest.unit, background=background, changes=changes,
                 sources=source_links(conn, company_id, period),
                 disclosures=disclosures.current(conn, company_id, str(latest.end)), newer_balance=config.newer_balance(company, latest.end))


def main(argv: list[str], db_path: Path = db.DB_PATH) -> int:
    flags = {a for a in argv if a.startswith("--")}
    ticker, *paths = [a for a in argv if a not in flags]
    company, conn, provider = config.companies()[ticker], db.init_db(db_path), GigaChatProvider()
    company_id = company_id_of(conn, ticker, company["name"])
    reports = [ingest(conn, company_id, Path(p), provider, url=Path(p).name, source="inbox", accounts=config.accounts_of(company)) for p in paths]
    latest = max(reports, key=lambda r: r.end)
    notes = [n for r in reports for n in remarks(r, latest=r is latest)]
    text = compose(conn, company_id, company, latest, notes, provider, with_news="--no-news" not in flags)
    print("\n" + text)
    if "--send" in flags:
        send(text)
        db.save_report(conn, company_id, str(latest.end), latest.kind, text)
        print("\nОтправлено в Telegram")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))

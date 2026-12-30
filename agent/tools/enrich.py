"""Дополняет разобранный отчёт для полного отчёта: сегменты, описание бизнеса, операционные показатели из таблиц Excel.

Для новых отчётов вызывается сразу после разбора. Для отчётов, разобранных раньше, — разово:
.venv/bin/python -m agent.tools.enrich ТИКЕР [ТИКЕР ...]   (файлы скачиваются с сайта компании)
"""

import sqlite3
import sys
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlsplit

from agent import config, db
from agent.extract import activity, operating, segments
from agent.extract.llm import GigaChatProvider, Provider
from agent.extract.pdf_text import Page, read_pdf
from agent.pipeline import settle
from agent.sources.ir_pages import download


def add(conn: sqlite3.Connection, company_id: int, document_id: int, path: Path, pages: list[Page], provider: Provider) -> None:
    """Повторный вызов для того же документа ничего не дублирует. Сбой дополнения не отменяет разбор отчёта."""
    ticker = conn.execute("SELECT ticker FROM companies WHERE id = ?", (company_id,)).fetchone()["ticker"]
    company, document = config.companies().get(ticker), conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if company is None:
        return
    industry, end = config.industries()[company["industry"]["id"]], date.fromisoformat(document["period_end"])
    try:
        if path.suffix.lower() == ".xlsx":
            facts, period = operating.from_excel(path, industry["metrics"], end)
            operating.save(conn, company_id, facts, period=period, end=end, url=document["url"], title=document["title"] or path.name)
            print(f"  операционные показатели из таблиц: {len(facts)}", flush=True)
            return
        if document["period_type"] == "FY" and (found := activity.find(pages)):
            activity.save(conn, company_id, document_id, industry["id"], found)
        known = {row["period_end"]: row for row in conn.execute(
            "SELECT period_end, value, unit FROM source_values WHERE document_id = ? AND item_id = 'revenue' AND scope = 'group'", (document_id,))}
        now, before = known.get(str(end)), known.get(str(end.replace(year=end.year - 1)))
        if now:
            tables, tokens = segments.find(pages, end, (Decimal(now["value"]), Decimal(before["value"]) if before else None), provider)
            segments.save(conn, company_id, document_id, tables, now["unit"])
            settle(conn, document_id, now["unit"])
            print(f"  сегменты: таблиц {len(tables)}, токенов {tokens}", flush=True)
    except Exception as error:   # главное уже сохранено: полный отчёт просто не покажет сегменты
        print(f"  дополнительные данные не собраны: {type(error).__name__}: {error}", flush=True)


def main(argv: list[str]) -> int:
    conn, provider = db.init_db(), GigaChatProvider()
    for ticker in argv:
        company = config.companies()[ticker]
        hosts = [h for page in company["ir_pages"] for h in page["allowed_hosts"]]
        rows = conn.execute("SELECT d.* FROM documents d JOIN companies c ON c.id = d.company_id WHERE c.ticker = ? AND d.doc_type = 'ifrs' "
                            "AND d.status = 'extracted' AND d.url LIKE 'https://%' ORDER BY d.period_end DESC, d.id DESC", (ticker,)).fetchall()
        yearly = next((r for r in rows if r["period_type"] == "FY"), None)
        sheet = next((r for r in rows if r["url"].lower().endswith(".xlsx")), None)
        # сегменты раскрывают не в каждом промежуточном отчёте: берём самый свежий, где они есть
        interim = [r for r in rows if r["period_type"] != "FY" and r is not sheet and not r["url"].lower().endswith(".xlsx")][:3]
        done = False
        for row in [r for r in (yearly, sheet) if r] + interim:
            if done and row in interim:
                break
            print(f"{company['name']}: {row['period_type']} {row['period_end']}", flush=True)
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / Path(unquote(urlsplit(row["url"]).path)).name
                path.write_bytes(download(row["url"], hosts))
                add(conn, row["company_id"], row["id"], path, [] if path.suffix.lower() == ".xlsx" else read_pdf(path), provider)
            done = row in interim and conn.execute("SELECT 1 FROM source_values WHERE document_id = ? AND scope = 'segment'", (row["id"],)).fetchone() is not None
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))

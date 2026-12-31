"""История: годовые отчёты прошлых лет с сайта компании → база. Нужна, чтобы знать обычные колебания показателей.

Запуск:  .venv/bin/python -m agent.tools.backfill ТИКЕР часть_адреса|https://… [ещё ...]
Часть адреса ищется среди ссылок, которые мониторинг уже нашёл на страницах компании. Полный адрес нужен для архивов, которых
на этих страницах нет; скачивается только с адресов компании из config/watchlist.yaml. Сообщения не отправляются.
"""

import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

from agent import config, db
from agent.checks import accounting
from agent.extract.llm import GigaChatProvider, Provider
from agent.sources.ir_pages import download
from agent.tools.analyze import company_id_of, ingest


def find_link(conn, company_id: int, part: str) -> tuple[str, str]:
    """Единственная ссылка компании с такой частью адреса: (адрес файла, адрес страницы)."""
    rows = conn.execute("SELECT l.url, p.url AS page FROM ir_links l JOIN ir_pages p ON p.id = l.page_id "
                        "WHERE p.company_id = ? AND instr(l.url, ?) > 0", (company_id, part)).fetchall()
    if len({r["url"] for r in rows}) != 1:
        raise ValueError(f"«{part}»: найдено ссылок {len(rows)}, нужна ровно одна")
    return rows[0]["url"], rows[0]["page"]


def main(argv: list[str], db_path: Path = db.DB_PATH, provider: Provider | None = None) -> int:
    ticker, *parts = argv
    company, conn = config.companies()[ticker], db.init_db(db_path)
    provider, failed = provider or GigaChatProvider(), 0
    company_id = company_id_of(conn, ticker, company["name"])
    hosts = {p["url"]: p["allowed_hosts"] for p in company["ir_pages"]}
    everywhere = sorted({host for allowed in hosts.values() for host in allowed})
    for part in parts:
        try:
            url, page = (part, None) if part.startswith("https://") else find_link(conn, company_id, part)
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / Path(unquote(urlsplit(url).path)).name
                path.write_bytes(download(url, hosts[page] if page else everywhere))
                report = ingest(conn, company_id, path, provider, url=url, source="ir_page")
            for column, r in report.checks:
                if r.status == accounting.MISMATCH:
                    print(f"  не сошлось ({column}): {r.rule.name}, разница {r.difference}", flush=True)
        except Exception as problem:   # один файл не должен остановить остальные
            failed += 1
            print(f"  {part}: {type(problem).__name__}: {problem}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))

"""Проверка новых отчётов. Запускается раз в 3 часа: .venv/bin/python -m agent.monitor [ТИКЕР ...] [--dry]

Страницы компаний → новые ссылки → скачивание → общий путь (извлечение, проверки, база) → сообщение в Telegram.
Первая проверка страницы — базовая линия: всё, что уже опубликовано, запоминается без скачивания.
Если ничего не изменилось, база не меняется — лишних коммитов в репозитории нет.
--dry — только показать, что нового на страницах: ничего не записывать, не скачивать и не отправлять.
"""

import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit

import agent.metrics  # noqa: F401
from agent import config, db
from agent.extract.excel import read_excel
from agent.extract.llm import GigaChatProvider, Provider
from agent.extract.pdf_text import read_pdf
from agent.pipeline import KINDS, detect_end
from agent.report.telegram import send
from agent.sources.ir_pages import Link, SourceError, download, kind_of, read_page
from agent.tools.analyze import company_id_of, compose, ingest, remarks

ATTEMPTS = 3            # столько проверок подряд пробуем обработать файл, потом сообщаем и прекращаем
PAGE_SILENCE = 2        # дней страница недоступна — предупреждаем в Telegram
RELEASES = frozenset({"release"})   # пресс-релизы скачивать отдельно не нужно: их находит анализ отчёта
HEARTBEAT = 7           # дней между отметками «проверено»: GitHub выключает расписание без активности 60 дней


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _older(stamp: str | None, days: int) -> bool:
    return stamp is None or datetime.fromisoformat(stamp) < datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)


def warn(text: str) -> None:
    """Предупреждение видно на странице запуска в GitHub Actions."""
    print(f"::warning::{text}", flush=True)


def outdated(link: Link, year: int) -> bool:
    """В подписи назван только давний год: такой файл — архив, выложенный заново."""
    years = [int(y) for y in re.findall(r"20\d\d", f"{link.title} {unquote(link.url)}")]
    return bool(years) and max(years) < year - 1


def unread_kinds(company: dict) -> frozenset[str]:
    """Что скачивать отдельно не нужно. Релизы находит анализ отчёта. Таблицы Excel банков и бирж сокращены: расходы из них не собрать, ждём полный отчёт."""
    return RELEASES | {"databook"} if config.accounts_of(company) == "financial" else RELEASES


def check_page(conn: sqlite3.Connection, company_id: int, page: dict, unread: frozenset[str] = RELEASES) -> list[str]:
    """Записывает новые ссылки страницы; unread — виды документов, которые не разбираются. Возвращает предупреждения для пользователя."""
    row = conn.execute("SELECT * FROM ir_pages WHERE company_id = ? AND url = ?", (company_id, page["url"])).fetchone()
    host = urlsplit(page["url"]).hostname
    try:
        found = [(kind, link) for link in read_page(page["url"], page["allowed_hosts"]) if (kind := kind_of(link))]
    except SourceError as error:
        warn(f"страница {host} не прочитана: {error}")
        return _page_failed(conn, company_id, page["url"], row, str(error))
    with conn:
        if row is None or row["initialized_at"] is None:
            conn.execute("INSERT INTO ir_pages (company_id, url, initialized_at, last_checked_at) VALUES (?, ?, ?, ?) "
                         "ON CONFLICT(company_id, url) DO UPDATE SET initialized_at = excluded.initialized_at, "
                         "last_checked_at = excluded.last_checked_at, last_error = NULL", (company_id, page["url"], now(), now()))
        elif row["last_error"] or _older(row["last_checked_at"], HEARTBEAT):
            conn.execute("UPDATE ir_pages SET last_checked_at = ?, last_error = NULL WHERE id = ?", (now(), row["id"]))
        page_id = conn.execute("SELECT id FROM ir_pages WHERE company_id = ? AND url = ?", (company_id, page["url"])).fetchone()["id"]
        known = {r["url"] for r in conn.execute("SELECT url FROM ir_links WHERE page_id = ?", (page_id,))}
        first = row is None or row["initialized_at"] is None
        fresh = [(kind, link) for kind, link in found if link.url not in known]
        for kind, link in fresh:
            waiting = not first and kind not in unread and not outdated(link, datetime.now().year)
            conn.execute("INSERT INTO ir_links (page_id, url, title, first_seen_at, last_seen_at, state) VALUES (?, ?, ?, ?, ?, ?)",
                         (page_id, link.url, link.title, now(), now(), "pending" if waiting else "baseline"))
            if not first:
                print(f"  новое ({kind}): {link.title[:120]}", flush=True)
    print(f"  {host}: документов {len(found)}, " + ("записана базовая линия" if first else f"новых {len(fresh)}"), flush=True)
    return []


def _page_failed(conn: sqlite3.Connection, company_id: int, url: str, row: sqlite3.Row | None, error: str) -> list[str]:
    """Запоминает начало сбоя; через PAGE_SILENCE дней предупреждает один раз."""
    if row is None or not row["last_error"]:
        with conn:
            conn.execute("INSERT INTO ir_pages (company_id, url, last_error) VALUES (?, ?, ?) "
                         "ON CONFLICT(company_id, url) DO UPDATE SET last_error = excluded.last_error",
                         (company_id, url, f"{now()}|{error}"))
        return []
    since, *_ = row["last_error"].split("|")
    if row["last_error"].endswith("|сообщено") or not _older(since, PAGE_SILENCE):
        return []
    with conn:
        conn.execute("UPDATE ir_pages SET last_error = last_error || '|сообщено' WHERE id = ?", (row["id"],))
    return [f"⚠️ Страница {url} не открывается с {since[:10]}: новые отчёты на ней агент сейчас не увидит"]


def _covered(conn: sqlite3.Connection, company_id: int, end, suffix: str) -> bool:
    """Отчёт за этот период уже разобран. Полный PDF важнее таблиц Excel, поэтому после Excel он обрабатывается."""
    names = [r["title"] or "" for r in conn.execute(
        "SELECT title FROM documents WHERE company_id = ? AND doc_type = 'ifrs' AND period_end = ? AND status = 'extracted'",
        (company_id, str(end)))]
    return any(not n.lower().endswith(".xlsx") for n in names) or (suffix == ".xlsx" and bool(names))


def handle(conn: sqlite3.Connection, company_id: int, company: dict, link: sqlite3.Row, hosts: list[str],
           provider: Provider, folder: Path) -> str:
    """Скачивает и разбирает один файл. Возвращает, что с ним стало."""
    name = Path(unquote(urlsplit(link["url"]).path)).name
    path = folder / name
    path.write_bytes(download(link["url"], hosts))
    end = detect_end(read_excel(path) if path.suffix.lower() == ".xlsx" else read_pdf(path, 6))
    newest = conn.execute("SELECT max(period_end) AS last FROM documents WHERE company_id = ? AND status = 'extracted'",
                          (company_id,)).fetchone()["last"]
    if _covered(conn, company_id, end, path.suffix.lower()):
        return f"отчёт за {KINDS[end.month]} {end.year} уже разобран"
    if newest and str(end) < newest:
        return f"отчёт за {end} старше последнего разобранного ({newest})"
    report = ingest(conn, company_id, path, provider, url=link["url"], source="ir_page", accounts=config.accounts_of(company))
    text = compose(conn, company_id, company, report, remarks(report, latest=True), provider)
    send("🆕 Вышел новый отчёт\n" + text)
    db.save_report(conn, company_id, str(end), KINDS[end.month], text)
    return "отчёт отправлен"


def process_new(conn: sqlite3.Connection, company_id: int, company: dict, provider: Provider) -> bool:
    """Все ожидающие файлы компании: сначала полные PDF, потом таблицы Excel. False — были сбои."""
    hosts = {p["url"]: p["allowed_hosts"] for p in company["ir_pages"]}
    waiting = conn.execute(
        "SELECT l.*, p.url AS page FROM ir_links l JOIN ir_pages p ON p.id = l.page_id "
        "WHERE p.company_id = ? AND l.state = 'pending' ORDER BY l.url LIKE '%.xlsx', l.id", (company_id,)).fetchall()
    fine = True
    for link in waiting:
        if link["page"] not in hosts:
            continue   # страницу убрали из списка наблюдения
        try:
            with tempfile.TemporaryDirectory() as folder:
                outcome = handle(conn, company_id, company, link, hosts[link["page"]], provider, Path(folder))
            state, error = "ready", None
            print(f"  {outcome}: {link['title'][:100]}", flush=True)
        except Exception as problem:   # один плохой файл не должен остановить остальные
            fine = False
            count = int((link["last_error"] or "0|").split("|")[0]) + 1
            reason = f"{type(problem).__name__}: {problem}"[:300]
            state, error = ("error" if count >= ATTEMPTS else "pending"), f"{count}|{reason}"
            warn(f"{company['name']}: файл не обработан, попытка {count} из {ATTEMPTS}: {type(problem).__name__}")
            print(f"  {reason}", flush=True)
            if state == "error":
                send(f"⚠️ <b>{escape(company['name'])}</b>: появился новый документ, но разобрать его не удалось\n"
                     f'<a href="{escape(link["url"], quote=True)}">{escape(link["title"] or "Открыть документ")}</a>')
        with conn:
            conn.execute("UPDATE ir_links SET state = ?, last_error = ?, last_fetched_at = ? WHERE id = ?",
                         (state, error, now(), link["id"]))
    return fine


def main(argv: list[str]) -> int:
    dry, tickers = "--dry" in argv, [a for a in argv if not a.startswith("--")]
    conn, provider, fine = db.init_db(), None, True
    if dry:   # работаем с копией в памяти
        copy = sqlite3.connect(":memory:")
        conn.backup(copy)
        copy.row_factory = sqlite3.Row
        conn = copy
    for ticker, company in config.companies().items():
        if tickers and ticker not in tickers:
            continue
        print(f"{company['name']}", flush=True)
        try:
            company_id = company_id_of(conn, ticker, company["name"])
            warnings = [w for page in company["ir_pages"] for w in check_page(conn, company_id, page, unread_kinds(company))]
            if dry:
                continue
            if warnings:
                send("\n".join(escape(w) for w in warnings))
            if conn.execute("SELECT 1 FROM ir_links l JOIN ir_pages p ON p.id = l.page_id WHERE p.company_id = ? "
                            "AND l.state = 'pending'", (company_id,)).fetchone():
                provider = provider or GigaChatProvider()
                fine &= process_new(conn, company_id, company, provider)
        except Exception as problem:   # сбой одной компании не мешает другим
            fine = False
            warn(f"{company['name']}: {type(problem).__name__}")
            print(f"  {type(problem).__name__}: {problem}", flush=True)
    return 0 if fine else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

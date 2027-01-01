"""Папка data/inbox: отчёты, скачанные человеком, → база. Нужна для компаний, чьи сайты программам не отвечают.

Положить файлы:  data/inbox/ТИКЕР/любое_имя.pdf (или .zip, как его отдаёт сайт раскрытия)
Запуск:  .venv/bin/python -m agent.tools.inbox [ТИКЕР ...]      без тикеров — все папки
Период агент определяет сам, загружает от старых отчётов к новым. Загруженный файл переезжает в папку «готово», ничего не удаляется.
Ссылка на источник для отчёта — report_links в config/watchlist.yaml (по отчётной дате). Сообщения не отправляются.
"""

import sys
import tempfile
import zipfile
from datetime import date
from pathlib import Path

from agent import config, db
from agent.checks import accounting
from agent.extract.llm import GigaChatProvider, Provider
from agent.extract.pdf_text import flat, read_pdf
from agent.pipeline import detect_end
from agent.tools.analyze import company_id_of, ingest

INBOX = config.ROOT / "data" / "inbox"
DONE = "готово"
HEAD = 8                     # на первых страницах есть и название компании, и отчётная дата
MAX_FILE = 60_000_000        # байт: архив с более крупным файлом внутри не распаковываем


def files_of(path: Path, folder: Path) -> list[Path]:
    """Сам PDF или PDF из архива. Имена из архива не используются: чужое имя могло бы увести запись в другую папку."""
    if path.suffix.lower() == ".pdf":
        return [path]
    found = []
    with zipfile.ZipFile(path) as archive:
        for number, item in enumerate(archive.infolist(), 1):
            if not item.filename.lower().endswith(".pdf"):
                continue
            if item.file_size > MAX_FILE:
                raise ValueError("файл внутри архива слишком большой")
            target = folder / f"{path.stem}_{number}.pdf"
            target.write_bytes(archive.read(item))
            found.append(target)
    return found


def look(path: Path, company: dict) -> date:
    """Отчётная дата файла. Чужой отчёт в папке — ошибка: цифры другой компании испортили бы историю."""
    pages = read_pdf(path, HEAD)
    text = flat(" ".join(p.text for p in pages))
    if not any(flat(name) in text for name in company["news_names"]):
        raise ValueError(f"на первых страницах нет названия «{company['news_names'][0]}»: проверьте, та ли это компания")
    return detect_end(pages)


def load(conn, ticker: str, folder: Path, provider: Provider) -> int:
    """Возвращает число файлов, которые загрузить не удалось."""
    company, failed = config.companies()[ticker], 0
    company_id = company_id_of(conn, ticker, company["name"])
    with tempfile.TemporaryDirectory() as temporary:
        queue = []   # (отчётная дата, PDF, исходный файл пользователя)
        for path in sorted(p for p in folder.iterdir() if p.suffix.lower() in (".pdf", ".zip")):
            try:
                queue += [(look(pdf, company), pdf, path) for pdf in files_of(path, Path(temporary))]
            except Exception as problem:   # один файл не должен остановить остальные
                failed += 1
                print(f"  {path.name}: {problem}", flush=True)
        loaded, refused = set(), {}
        for end, pdf, path in sorted(queue, key=lambda q: q[0]):
            try:
                url = company.get("report_links", {}).get(end) or f"inbox:{path.name}"
                report = ingest(conn, company_id, pdf, provider, url=url, source="inbox", accounts=config.accounts_of(company))
            except Exception as problem:
                refused[path] = f"{type(problem).__name__}: {problem}"
                continue
            loaded.add(path)
            for column, r in report.checks:
                if r.status == accounting.MISMATCH:
                    print(f"  не сошлось ({column}): {r.rule.name}, разница {r.difference}", flush=True)
        for path in loaded:
            (folder / DONE).mkdir(exist_ok=True)
            path.rename(folder / DONE / path.name)
        for path, problem in refused.items():   # в архиве рядом с отчётом бывает отдельное заключение аудитора — это не сбой
            if path not in loaded:
                failed += 1
                print(f"  {path.name}: {problem}", flush=True)
    return failed


def main(argv: list[str], db_path: Path = db.DB_PATH, provider: Provider | None = None, inbox: Path = INBOX) -> int:
    known = config.companies()
    tickers = [t.upper() for t in argv] or sorted(p.name for p in inbox.glob("*") if p.is_dir() and p.name in known)
    conn, provider, failed = db.init_db(db_path), provider or GigaChatProvider(), 0
    for ticker in tickers:
        print(f"{ticker}:", flush=True)
        failed += load(conn, ticker, inbox / ticker, provider)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

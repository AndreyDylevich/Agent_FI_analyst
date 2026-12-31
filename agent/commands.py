"""Команды боту в личных сообщениях: «проверь», «проверь МТС», «МТС», «полный МТС».

Сообщение принимает посредник cloudflare/worker.js и запускает workflow commands.yml; здесь команда выполняется.
Ответ, как и новые отчёты, уходит только владельцу (TG_OWNER_ID).
Локально, без Telegram: .venv/bin/python -m agent.commands --print "проверь МТС"
"""

import json
import os
import re
import sys
import tempfile
from difflib import SequenceMatcher
from html import escape
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from dotenv import load_dotenv

from agent import config, db, monitor
from agent.report.short import NAMES
from agent.report.telegram import TelegramError, send, send_file
from agent.tools import full

FULL = {"полный", "full"}
CHECK = {"проверь", "проверить", "проверка", "проверьте", "check"}
SIMILAR = 0.75   # «Сегежу» → «Сегежа»; короткие названия (до 4 букв) — только точное совпадение


def _plain(text: str) -> str:
    return re.sub(r"[^a-zа-я0-9]", "", text.lower().replace("ё", "е"))


def find_company(text: str) -> str | None:
    """Тикер по тикеру или названию из списка наблюдения; падежи и мелкие опечатки допускаются."""
    asked, best = _plain(text), (0.0, None)
    for ticker, company in config.companies().items():
        for name in map(_plain, (ticker, company["name"], *company["news_names"])):
            if asked == name:
                return ticker
            if min(len(asked), len(name)) > 4:
                best = max(best, (SequenceMatcher(None, asked, name).ratio(), ticker), key=lambda b: b[0])
    return best[1] if best[0] >= SIMILAR else None


def _period(report) -> str:
    return f"{NAMES[report['period_type']]} {report['period_end'][:4]}"


def help_text() -> str:
    names = ", ".join(c["name"] for c in config.companies().values())
    return ("Что можно написать:\n• <b>проверь</b> — проверить все компании\n• <b>проверь МТС</b> — проверить одну\n"
            f"• <b>МТС</b> — последний отчёт\n• <b>полный МТС</b> — полный отчёт в PDF и Excel\n\nКомпании: {escape(names)}")


def run_check(tickers: list[str]) -> str:
    """Обычная проверка страниц, затем итог словами: что нового, что не открылось."""
    conn = db.init_db()
    before = conn.execute("SELECT coalesce(max(id), 0) FROM reports").fetchone()[0]
    fine = monitor.main(tickers) == 0
    fresh, lines, silent, closed = [], [], [], []
    for ticker in tickers:
        company, report = config.companies()[ticker], db.last_report(conn, ticker)
        if report and report["id"] > before:
            fresh.append(f"🆕 <b>{escape(company['name'])}</b>: новый отчёт за {_period(report)}, он в сообщении выше")
        else:
            lines.append(f"• {escape(company['name'])}: последний отчёт — {_period(report) if report else 'ещё не разобран'}")
        closed += [] if company["ir_pages"] else [escape(company["name"])]
        silent += [urlsplit(page["url"]).hostname for page in company["ir_pages"] if conn.execute(
            "SELECT 1 FROM ir_pages p JOIN companies c ON c.id = p.company_id "
            "WHERE c.ticker = ? AND p.url = ? AND p.last_error IS NOT NULL", (ticker, page["url"])).fetchone()]
    parts = ["\n".join(fresh)] if fresh else []
    if lines:
        title = "Больше нового нет:" if fresh else "Проверил, новых отчётов нет." if len(closed) < len(tickers) else "Проверить не могу."
        parts.append(title + "\n" + "\n".join(lines))
    if closed:
        parts.append(f"⚠️ {', '.join(closed)}: страница отчётности закрыта от программ, новый отчёт там я сам не увижу. "
                     "Чтобы его разобрать, нужна прямая ссылка на файл.")
    if silent:
        parts.append("⚠️ Не открылись страницы: " + ", ".join(dict.fromkeys(silent)) + ". Новое на них сейчас не видно.")
    if not fine:
        parts.append("⚠️ Часть документов обработать не удалось, при следующей проверке попробую ещё раз.")
    return "\n\n".join(parts)


def full_report(ticker: str, deliver: Callable[[Path, str], None]) -> str:
    """Собирает PDF и Excel с сегодняшней ценой акций и отдаёт файлы. Возвращает оговорку, если она нужна."""
    name = escape(config.companies()[ticker]["name"])
    with tempfile.TemporaryDirectory() as folder:
        try:
            made = full.make(db.init_db(), ticker, Path(folder))
        except LookupError:
            return f"По компании {name} отчётов в базе ещё нет."
        deliver(made.pdf, f"📑 <b>{name}</b>: полный отчёт за {made.period}")
        deliver(made.xlsx, "Исходные цифры, страницы отчётов и формулы")
    return escape(made.note)


def answer(text: str, deliver: Callable[[Path, str], None] = send_file) -> str:
    """Текст ответа; пустой, если всё уже отправлено файлами."""
    first, _, rest = text.strip().lstrip("/").partition(" ")
    if _plain(first) in FULL:
        asked = re.sub(r"^отч[её]т\w*\s*(?:по\s+)?", "", rest.strip(), flags=re.I)
        ticker = find_company(asked)
        return full_report(ticker, deliver) if ticker else f"Не знаю компанию «{escape(asked)}».\n\n{help_text()}"
    if _plain(first) in CHECK:
        if not _plain(rest) or _plain(rest) in ("все", "всех", "всекомпании"):
            return run_check(list(config.companies()))
        ticker = find_company(rest)
        return run_check([ticker]) if ticker else f"Не знаю компанию «{escape(rest.strip())}».\n\n{help_text()}"
    ticker = find_company(text)
    if not ticker:
        return help_text()
    report = db.last_report(db.init_db(), ticker)
    return report["text"] if report else f"По компании {escape(config.companies()[ticker]['name'])} готового отчёта ещё нет."


def main(argv: list[str]) -> int:
    if argv[:1] == ["--print"]:
        def keep(path: Path, caption: str) -> None:
            """Вместо отправки файл остаётся в текущей папке."""
            Path(path.name).write_bytes(path.read_bytes())
            print(f"{path.name}: {caption}")
        print(answer(" ".join(argv[1:]), keep))
        return 0
    load_dotenv(config.ROOT / ".env")
    owner = os.environ.get("TG_OWNER_ID", "").strip()
    if not owner:
        print("::error::В настройках репозитория не задан секрет TG_OWNER_ID")
        return 1
    # Текст берём из файла события: переменная окружения попала бы в открытый журнал GitHub.
    try:
        text = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))["inputs"]["text"]
        reply, code = answer(text), 0
    except Exception as problem:
        print(f"::error::Команда не выполнена: {type(problem).__name__}")
        reply, code = "Не получилось выполнить команду: сбой в агенте. Попробуйте ещё раз чуть позже.", 1
    try:
        if reply:
            send(reply)
    except TelegramError as problem:
        print(f"::error::Ответ не отправлен: {str(problem).replace(owner, '***')}")
        return 1
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

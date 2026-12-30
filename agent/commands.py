"""Команды боту в личных сообщениях: «проверь», «проверь МТС», «МТС».

Сообщение принимает посредник cloudflare/worker.js и запускает workflow commands.yml; здесь команда выполняется.
Ответ уходит только владельцу (TG_OWNER_ID), новые отчёты — как обычно, в канал.
Локально, без Telegram: .venv/bin/python -m agent.commands --print "проверь МТС"
"""

import json
import os
import re
import sys
from difflib import SequenceMatcher
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from agent import config, db, monitor
from agent.report.short import NAMES
from agent.report.telegram import TelegramError, send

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
            f"• <b>МТС</b> — последний отчёт\n\nКомпании: {escape(names)}")


def run_check(tickers: list[str]) -> str:
    """Обычная проверка страниц, затем итог словами: что нового, что не открылось."""
    conn = db.init_db()
    before = conn.execute("SELECT coalesce(max(id), 0) FROM reports").fetchone()[0]
    fine = monitor.main(tickers) == 0
    fresh, lines, silent = [], [], []
    for ticker in tickers:
        company, report = config.companies()[ticker], db.last_report(conn, ticker)
        if report and report["id"] > before:
            fresh.append(f"🆕 <b>{escape(company['name'])}</b>: новый отчёт за {_period(report)} — в канале")
        else:
            lines.append(f"• {escape(company['name'])}: последний отчёт — {_period(report) if report else 'ещё не разобран'}")
        silent += [urlsplit(page["url"]).hostname for page in company["ir_pages"] if conn.execute(
            "SELECT 1 FROM ir_pages p JOIN companies c ON c.id = p.company_id "
            "WHERE c.ticker = ? AND p.url = ? AND p.last_error IS NOT NULL", (ticker, page["url"])).fetchone()]
    parts = ["\n".join(fresh)] if fresh else []
    if lines:
        parts.append(("Больше нового нет:\n" if fresh else "Проверил, новых отчётов нет.\n") + "\n".join(lines))
    if silent:
        parts.append("⚠️ Не открылись страницы: " + ", ".join(dict.fromkeys(silent)) + ". Новое на них сейчас не видно.")
    if not fine:
        parts.append("⚠️ Часть документов обработать не удалось, при следующей проверке попробую ещё раз.")
    return "\n\n".join(parts)


def answer(text: str) -> str:
    first, _, rest = text.strip().lstrip("/").partition(" ")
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
        print(answer(" ".join(argv[1:])))
        return 0
    load_dotenv(config.ROOT / ".env")
    owner = os.environ.get("TG_OWNER_ID", "").strip()
    if not owner:   # без адресата send() отправил бы ответ в канал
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
        send(reply, owner)
    except TelegramError as problem:
        print(f"::error::Ответ не отправлен: {str(problem).replace(owner, '***')}")
        return 1
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""Меню бота: список компаний по «/» и готовые отчёты для кнопок. Всё берётся из watchlist.yaml и базы.

Запуск:  .venv/bin/python -m agent.tools.bot_menu
Пишет data/bot.json (его читает cloudflare/worker.js) и обновляет список команд в Telegram — только в чате владельца.
"""

import json
import os
import re
from html import escape
from pathlib import Path

from dotenv import load_dotenv

from agent import config, db
from agent.report.short import NAMES
from agent.report.telegram import TelegramError, call, split

PATH = config.ROOT / "data" / "bot.json"
MAX_COMMANDS = 100   # ограничение Telegram
# Кнопки под выбранной компанией. command — что запустить на GitHub, reply — что ответить сразу; {ticker} и {name} подставит
# посредник. Новая кнопка добавляется здесь, вставлять worker.js на Cloudflare заново не нужно.
BUTTONS = [
    {"action": "report", "text": "📄 Посмотреть отчёт"},
    {"action": "full", "text": "📑 Полный отчёт", "command": "полный {ticker}",
     "reply": "Собираю полный отчёт: {name}. Пришлю PDF и Excel примерно через минуту."},
    {"action": "check", "text": "🔄 Запустить проверку", "command": "проверь {ticker}",
     "reply": "Проверяю: {name}. Отвечу примерно через минуту."},
]


def entries(conn) -> list[dict]:
    result = []
    for ticker, company in config.companies().items():
        report = db.last_report(conn, ticker)
        result.append({
            "ticker": ticker,
            "command": re.sub(r"[^a-z0-9_]", "_", ticker.lower())[:32],
            "name": escape(company["name"]),
            "period": f"{NAMES[report['period_type']]} {report['period_end'][:4]}" if report else None,
            "report": split(report["text"]) if report else [],
        })
    return result


def main(path: Path = PATH) -> int:
    load_dotenv(config.ROOT / ".env")
    companies = entries(db.init_db())
    path.write_text(json.dumps({"buttons": BUTTONS, "companies": companies}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"Компаний в меню: {len(companies)}")
    owner = os.environ.get("TG_OWNER_ID", "").strip()
    if not owner:
        print("::warning::Меню в Telegram не обновлено: не задан секрет TG_OWNER_ID")
        return 0
    names = config.companies()
    commands = [{"command": c["command"], "description": names[c["ticker"]]["name"]} for c in companies]
    commands = commands[:MAX_COMMANDS - 1] + [{"command": "check", "description": "Проверить все компании"}]
    try:
        call("setMyCommands", commands=json.dumps(commands, ensure_ascii=False),
             scope=json.dumps({"type": "chat", "chat_id": int(owner)}))
    except TelegramError as error:   # меню не должно мешать сохранить базу
        print(f"::warning::Меню в Telegram не обновлено: {str(error).replace(owner, '***')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

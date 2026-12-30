"""Подключение команд боту. Секретные значения не печатаются, они записываются в .env.

1. Напишите боту в личные сообщения любое слово, затем:
   .venv/bin/python -m agent.tools.connect_bot            — находит владельца, создаёт секрет посредника
2. Когда посредник на Cloudflare создан:
   .venv/bin/python -m agent.tools.connect_bot https://….workers.dev   — направляет сообщения бота посреднику
"""

import os
import re
import secrets
import sys
from pathlib import Path

from dotenv import load_dotenv

from agent.config import ROOT
from agent.report.telegram import call

ENV = ROOT / ".env"


def put(path: Path, name: str, value: str) -> None:
    """Записывает одно значение в .env, остальные строки не меняет."""
    text = path.read_text(encoding="utf-8")
    line = f"{name}={value}"
    if re.search(rf"^{name}=.*$", text, re.M):
        text = re.sub(rf"^{name}=.*$", line, text, flags=re.M)
    else:
        text = text.rstrip("\n") + f"\n{line}\n"
    path.write_text(text, encoding="utf-8")


def find_owner() -> int:
    people = {}
    for update in call("getUpdates"):
        message = update.get("message") or {}
        if message.get("chat", {}).get("type") == "private":
            people[message["from"]["id"]] = message["from"].get("first_name", "")
    if len(people) != 1:
        print("Боту никто не писал в личные сообщения: напишите ему любое слово и запустите ещё раз." if not people else
              f"Боту писали несколько человек ({', '.join(people.values())}): впишите свой номер в .env, строка TG_OWNER_ID.")
        return 1
    put(ENV, "TG_OWNER_ID", str(next(iter(people))))
    if not os.environ.get("TG_WEBHOOK_SECRET", "").strip():
        put(ENV, "TG_WEBHOOK_SECRET", secrets.token_urlsafe(32))
    print(f"Владелец — {next(iter(people.values()))}. В .env записаны TG_OWNER_ID и TG_WEBHOOK_SECRET.")
    return 0


def set_webhook(url: str) -> int:
    secret = os.environ.get("TG_WEBHOOK_SECRET", "").strip()
    if not secret or not url.startswith("https://"):
        print("Нужен адрес https://… и TG_WEBHOOK_SECRET в .env (сначала запустите без адреса).")
        return 1
    call("setWebhook", url=url, secret_token=secret, allowed_updates='["message", "callback_query"]', drop_pending_updates="true")
    print("Готово: сообщения боту идут посреднику.")
    return 0


if __name__ == "__main__":
    load_dotenv(ENV)
    raise SystemExit(set_webhook(sys.argv[1]) if len(sys.argv) > 1 else find_owner())

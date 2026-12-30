"""Отправка сообщений в Telegram. Токен не попадает ни в логи, ни в тексты ошибок."""

import os
import re
import time

import requests
from dotenv import load_dotenv

from agent.config import ROOT

LIMIT = 4096   # максимум символов в одном сообщении
PAUSES = (3, 10)   # секунд между попытками, если связь оборвалась


class TelegramError(Exception):
    pass


def call(method: str, **params: str) -> object:
    load_dotenv(ROOT / ".env")
    token = os.environ.get("TG_TOKEN", "").strip()
    if not token:
        raise TelegramError("Не задан TG_TOKEN")
    for pause in (*PAUSES, None):
        try:
            payload = requests.post(f"https://api.telegram.org/bot{token}/{method}", data=params, timeout=(10, 30)).json()
            break
        except (requests.RequestException, ValueError) as error:   # в тексте ошибки requests есть адрес с токеном
            # ReadTimeout не повторяем: сообщение могло уже дойти, и оно пришло бы дважды
            if pause is None or isinstance(error, requests.ReadTimeout):
                raise TelegramError(f"{method}: {type(error).__name__}") from None
        time.sleep(pause)
    if not payload.get("ok"):
        raise TelegramError(f"{method}: {payload.get('description', 'ошибка')}")
    return payload["result"]


def split(text: str) -> list[str]:
    """Делит длинный текст по пустым строкам (показатель не разрывается), а слишком длинный кусок — по строкам."""
    pieces = []
    for block in re.findall(r"(?:.*\S.*\n?)+\n*|\n+", text):
        pieces += [block] if len(block) <= LIMIT else block.splitlines(keepends=True)
    parts, current = [], ""
    for line in pieces:
        while len(line) > LIMIT:
            line, rest = line[:LIMIT], line[LIMIT:]
            parts, current, line = parts + [p for p in (current, line) if p], "", rest
        if len(current) + len(line) > LIMIT:
            parts, current = parts + [current], ""
        current += line
    return parts + [current] if current.strip() else parts


def send(text: str, chat_id: str | None = None) -> None:
    """В канал или, если указан chat_id, в личный чат. Текст с разметкой HTML: каждая строка закрывает свои теги, поэтому делить можно по строкам."""
    load_dotenv(ROOT / ".env")
    chat_id = chat_id or os.environ.get("TG_CHAT_ID", "").strip()
    if not chat_id:
        raise TelegramError("Не задан TG_CHAT_ID")
    for part in split(text):
        call("sendMessage", chat_id=chat_id, text=part, parse_mode="HTML",
             link_preview_options='{"is_disabled": true}')


def find_chats() -> dict[int, str]:
    """Каналы и чаты, где бот недавно видел сообщения: id → название."""
    chats = {}
    for update in call("getUpdates"):
        for value in update.values():
            if isinstance(value, dict) and "chat" in value:
                chat = value["chat"]
                chats[chat["id"]] = f"{chat.get('title') or 'личный чат'} ({chat['type']})"
    return chats

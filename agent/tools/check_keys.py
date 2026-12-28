"""Проверка ключей из .env: GigaChat и Telegram. Значения ключей не печатаются, сообщения не отправляются.

Запуск:  .venv/bin/python -m agent.tools.check_keys
"""

import os
import ssl

import requests
from dotenv import load_dotenv
from gigachat import GigaChat

from agent.config import ROOT

MODEL = "GigaChat-2-Max"
CA_PATH = ROOT / "certs" / "russian_trusted_root_ca.cer"


def check_gigachat(key: str) -> str:
    """Авторизация и список моделей — без генерации, токены не тратятся."""
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=str(CA_PATH))   # корневой сертификат Минцифры вместо verify=False
    with GigaChat(credentials=key, scope="GIGACHAT_API_PERS", ssl_context=context, timeout=30) as client:
        models = [m.id_ for m in client.get_models().data]
    if not any(m.split(":")[0] == MODEL for m in models):
        return f"ключ принят, но модели {MODEL} нет; доступны: {', '.join(sorted(models))}"
    return f"ОК, модель {MODEL} доступна"


def _telegram(token: str, method: str, **params: str) -> dict:
    response = requests.get(f"https://api.telegram.org/bot{token}/{method}", params=params, timeout=(10, 30))
    payload = response.json()
    if not payload.get("ok"):
        raise ValueError(f"{method}: {payload.get('description', 'ошибка')}")
    return payload["result"]


def check_telegram(token: str, chat_id: str) -> str:
    """Бот существует, видит канал и может в нём публиковать."""
    bot = _telegram(token, "getMe")
    chat = _telegram(token, "getChat", chat_id=chat_id)
    if chat["type"] == "private":
        return "ОК, личный чат"
    member = _telegram(token, "getChatMember", chat_id=chat_id, user_id=str(bot["id"]))
    allowed = member["status"] == "creator" or (member["status"] == "administrator"
                                                and (chat["type"] != "channel" or member.get("can_post_messages")))
    return "ОК, бот может публиковать" if allowed else "бот видит чат, но не администратор с правом публикации"


def main() -> int:
    load_dotenv(ROOT / ".env")
    keys = {name: (os.environ.get(name) or "").strip() for name in ("GIGACHAT_KEY", "TG_TOKEN", "TG_CHAT_ID")}
    checks = {
        "GigaChat": (("GIGACHAT_KEY",), lambda: check_gigachat(keys["GIGACHAT_KEY"])),
        "Telegram": (("TG_TOKEN", "TG_CHAT_ID"), lambda: check_telegram(keys["TG_TOKEN"], keys["TG_CHAT_ID"])),
    }
    failed = False
    for name, (required, run) in checks.items():
        empty = [k for k in required if not keys[k]]
        if empty:
            message = f"не заполнено в .env: {', '.join(empty)}"
        else:
            try:
                message = run()
            except Exception as error:   # текст чужой ошибки может содержать адрес с токеном — не печатаем
                message = f"ошибка: {error if isinstance(error, ValueError) else type(error).__name__}"
        for secret in keys.values():
            if secret:
                message = message.replace(secret, "***")
        failed |= not message.startswith("ОК")
        print(f"{name}: {message}", flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())

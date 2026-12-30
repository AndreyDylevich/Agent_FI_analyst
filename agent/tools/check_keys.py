"""Проверка ключей из .env: GigaChat и Telegram. Значения ключей не печатаются.

Запуск:  .venv/bin/python -m agent.tools.check_keys [--send]
С --send, если оба ключа рабочие, владельцу уходит одно короткое проверочное сообщение.
"""

import os
import ssl
import sys

import requests
from dotenv import load_dotenv
from gigachat import GigaChat

from agent.config import ROOT
from agent.report import telegram

MODEL = "GigaChat-2-Max"
CA_PATH = ROOT / "certs" / "russian_trusted_root_ca.cer"
TEST_MESSAGE = "✅ Проверка связи: агент на GitHub работает, доступ к GigaChat и к Telegram есть."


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


def check_telegram(token: str, owner: str) -> str:
    """Бот существует и может писать владельцу (тот хотя бы раз написал боту)."""
    _telegram(token, "getMe")
    chat = _telegram(token, "getChat", chat_id=owner)
    return "ОК, бот может писать владельцу" if chat["type"] == "private" else "TG_OWNER_ID — это не личный чат"


def main(send: bool = False) -> int:
    load_dotenv(ROOT / ".env")
    keys = {name: (os.environ.get(name) or "").strip() for name in ("GIGACHAT_KEY", "TG_TOKEN", "TG_OWNER_ID")}
    checks = {
        "GigaChat": (("GIGACHAT_KEY",), lambda: check_gigachat(keys["GIGACHAT_KEY"])),
        "Telegram": (("TG_TOKEN", "TG_OWNER_ID"), lambda: check_telegram(keys["TG_TOKEN"], keys["TG_OWNER_ID"])),
    }
    failed = False

    def report(name: str, message: str) -> None:
        nonlocal failed
        for secret in keys.values():
            if secret:
                message = message.replace(secret, "***")
        ok = message.startswith("ОК")
        failed |= not ok
        # на GitHub строка становится заметкой прогона: итог виден без чтения журнала
        prefix = f"::{'notice' if ok else 'error'}::" if os.environ.get("GITHUB_ACTIONS") == "true" else ""
        print(f"{prefix}{name}: {message}", flush=True)

    for name, (required, run) in checks.items():
        empty = [k for k in required if not keys[k]]
        if empty:
            message = f"не заполнено: {', '.join(empty)}"
        else:
            try:
                message = run()
            except Exception as error:   # текст чужой ошибки может содержать адрес с токеном — не печатаем
                message = f"ошибка: {error if isinstance(error, ValueError) else type(error).__name__}"
        report(name, message)
    if send and not failed:
        try:
            telegram.send(TEST_MESSAGE)
            report("Сообщение", "ОК, отправлено в личный чат")
        except telegram.TelegramError as error:
            report("Сообщение", f"ошибка: {error}")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main(send="--send" in sys.argv[1:]))

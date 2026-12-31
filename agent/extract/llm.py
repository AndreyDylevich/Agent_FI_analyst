"""Доступ к языковой модели. Остальной код знает только метод ask_json — провайдера можно заменить.

Бесплатный тариф GigaChat принимает один запрос одновременно: обращаться строго по очереди.
"""

import hashlib
import json
import os
import ssl
import time
from dataclasses import dataclass
from typing import Any, Protocol

from dotenv import load_dotenv
from gigachat import GigaChat
from gigachat.models import Chat, Messages, MessagesRole
from pydantic import ValidationError

from agent.config import ROOT

MODEL = "GigaChat-2-Max"
PAUSES = (3, 8, 20)   # секунды перед повторами при сбое или занятом канале
CACHE_DIR = ROOT / "data" / "cache"
CA_PATH = ROOT / "certs" / "russian_trusted_root_ca.cer"


class LLMError(Exception):
    """Ошибка модели без ключей и заголовков в тексте."""


class LLMBlocked(LLMError):
    """Сработал фильтр содержания модели: повторять тот же вопрос бесполезно."""


@dataclass(frozen=True)
class Answer:
    data: Any
    tokens: int


class Provider(Protocol):
    def ask_json(self, system: str, text: str, schema: dict[str, Any]) -> Answer: ...


class GigaChatProvider:
    def __init__(self) -> None:
        load_dotenv(ROOT / ".env")
        key = os.environ.get("GIGACHAT_KEY", "").strip()
        if not key:
            raise LLMError("Не задан GIGACHAT_KEY")
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=str(CA_PATH))   # сертификат Минцифры вместо verify=False
        self._client = GigaChat(credentials=key, scope="GIGACHAT_API_PERS", model=MODEL,
                                ssl_context=context, timeout=120, max_retries=2)

    def ask_json(self, system: str, text: str, schema: dict[str, Any]) -> Answer:
        """Одинаковый вопрос второй раз не оплачиваем: ответ берётся из data/cache."""
        key = hashlib.sha256(json.dumps([MODEL, system, text, schema], ensure_ascii=False).encode()).hexdigest()
        cached = CACHE_DIR / f"{key}.json"
        if cached.exists():
            return Answer(json.loads(cached.read_text(encoding="utf-8")), 0)
        for attempt, pause in enumerate((*PAUSES, None)):
            try:
                # иногда модель отдаёт пустой ответ и при температуре 0 повторяет его: в повторах чуть меняем её
                answer = self._ask(system, text, schema, 0.1 * attempt)
                break
            except LLMError as error:
                if pause is None or isinstance(error, LLMBlocked):
                    raise
                print(f"  {error}; повтор через {pause} с", flush=True)
                time.sleep(pause)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cached.write_text(json.dumps(answer.data, ensure_ascii=False), encoding="utf-8")
        return answer

    def _ask(self, system: str, text: str, schema: dict[str, Any], temperature: float = 0) -> Answer:
        try:
            result = self._client.chat(Chat(
                model=MODEL, temperature=temperature, max_tokens=6000,
                messages=[Messages(role=MessagesRole.SYSTEM, content=system),
                          Messages(role=MessagesRole.USER, content=text)],
                response_format={"type": "json_schema", "schema": schema, "strict": True}))
        except Exception as error:   # тело чужой ошибки может содержать заголовки запроса
            status = getattr(error, "status_code", "")
            if isinstance(error, ValidationError):   # только имена полей, без содержания ответа
                status = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['type']}" for e in error.errors()[:3])
            raise LLMError(f"GigaChat: {type(error).__name__} {status}".strip()) from None
        choice = result.choices[0]
        if choice.finish_reason == "blacklist":
            raise LLMBlocked("GigaChat отказался отвечать (фильтр содержания)")
        if choice.finish_reason != "stop":
            raise LLMError(f"GigaChat не закончил ответ: {choice.finish_reason}")
        try:
            return Answer(json.loads(choice.message.content), result.usage.total_tokens)
        except json.JSONDecodeError:
            raise LLMError("GigaChat вернул не JSON") from None

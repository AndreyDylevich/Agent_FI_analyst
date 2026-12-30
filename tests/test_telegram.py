"""Telegram без сети."""

import pytest
import requests

from agent.report import telegram


def test_split_keeps_all_text_within_limit():
    text = "\n".join(["строка " * 20] * 100) + "\n" + "я" * 9000
    parts = telegram.split(text)
    assert "".join(parts) == text and all(0 < len(p) <= telegram.LIMIT for p in parts)


def test_token_is_not_in_error(monkeypatch):
    monkeypatch.setattr(telegram, "load_dotenv", lambda *_: None)
    monkeypatch.setenv("TG_TOKEN", "SECRET")
    monkeypatch.setattr(telegram.time, "sleep", lambda _: None)

    def fail(url, **_):
        raise requests.ConnectionError(url)
    monkeypatch.setattr(requests, "post", fail)
    with pytest.raises(telegram.TelegramError) as error:
        telegram.call("getMe")
    assert "SECRET" not in str(error.value)


@pytest.mark.parametrize("error,attempts", [(requests.ConnectionError, 3), (requests.ReadTimeout, 1)])
def test_broken_connection_is_retried_but_message_is_not_doubled(monkeypatch, error, attempts):
    monkeypatch.setattr(telegram, "load_dotenv", lambda *_: None)
    monkeypatch.setattr(telegram.time, "sleep", lambda _: None)
    monkeypatch.setenv("TG_TOKEN", "SECRET")
    calls = []

    class Answer:
        def json(self): return {"ok": True, "result": "ушло"}

    def post(*_, **__):
        calls.append(1)
        if len(calls) < 3:
            raise error()
        return Answer()
    monkeypatch.setattr(requests, "post", post)
    if attempts == 3:
        assert telegram.call("sendMessage") == "ушло"
    else:
        with pytest.raises(telegram.TelegramError):
            telegram.call("sendMessage")
    assert len(calls) == attempts


def test_everything_goes_to_owner(monkeypatch):
    monkeypatch.setattr(telegram, "load_dotenv", lambda *_: None)
    calls = []
    monkeypatch.setattr(telegram, "call", lambda method, **params: calls.append(params["chat_id"]))
    monkeypatch.setenv("TG_CHAT_ID", "канал")
    monkeypatch.delenv("TG_OWNER_ID", raising=False)
    with pytest.raises(telegram.TelegramError):
        telegram.send("текст")
    monkeypatch.setenv("TG_OWNER_ID", "42")
    telegram.send("текст")
    assert calls == ["42"]

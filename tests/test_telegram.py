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

    def fail(url, **_):
        raise requests.ConnectionError(url)
    monkeypatch.setattr(requests, "post", fail)
    with pytest.raises(telegram.TelegramError) as error:
        telegram.call("getMe")
    assert "SECRET" not in str(error.value)

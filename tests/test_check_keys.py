"""Проверка ключей не выводит сами ключи."""

from agent.tools import check_keys


def test_secret_never_printed(monkeypatch, capsys):
    monkeypatch.setattr(check_keys, "load_dotenv", lambda *_: None)
    for name in ("GIGACHAT_KEY", "TG_TOKEN", "TG_OWNER_ID"):
        monkeypatch.setenv(name, f"secret-{name}")

    def fail(*args):
        raise ValueError(f"сбой с {args}")

    monkeypatch.setattr(check_keys, "check_gigachat", fail)
    monkeypatch.setattr(check_keys, "check_telegram", fail)
    assert check_keys.main() == 1
    assert "secret-" not in capsys.readouterr().out


def test_empty_keys_are_named(monkeypatch, capsys):
    monkeypatch.setattr(check_keys, "load_dotenv", lambda *_: None)
    for name in ("GIGACHAT_KEY", "TG_TOKEN", "TG_OWNER_ID"):
        monkeypatch.setenv(name, "")
    assert check_keys.main() == 1
    out = capsys.readouterr().out
    assert "GIGACHAT_KEY" in out and "TG_OWNER_ID" in out


def _ready(monkeypatch, telegram_status):
    sent = []
    monkeypatch.setattr(check_keys, "load_dotenv", lambda *_: None)
    for name in ("GIGACHAT_KEY", "TG_TOKEN", "TG_OWNER_ID"):
        monkeypatch.setenv(name, f"secret-{name}")
    monkeypatch.setattr(check_keys, "check_gigachat", lambda *_: "ОК")
    monkeypatch.setattr(check_keys, "check_telegram", lambda *_: telegram_status)
    monkeypatch.setattr(check_keys.telegram, "send", sent.append)
    return sent


def test_message_only_on_request_and_when_keys_work(monkeypatch):
    sent = _ready(monkeypatch, "ОК")
    assert check_keys.main() == 0 and sent == []
    assert check_keys.main(send=True) == 0 and sent == [check_keys.TEST_MESSAGE]
    sent = _ready(monkeypatch, "бот не администратор")
    assert check_keys.main(send=True) == 1 and sent == []


def test_failed_send_is_reported_on_github(monkeypatch, capsys):
    _ready(monkeypatch, "ОК")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    def fail(_):
        raise check_keys.telegram.TelegramError("sendMessage: secret-TG_OWNER_ID")

    monkeypatch.setattr(check_keys.telegram, "send", fail)
    assert check_keys.main(send=True) == 1
    out = capsys.readouterr().out
    assert "::notice::GigaChat: ОК" in out and "::error::Сообщение" in out and "secret-" not in out

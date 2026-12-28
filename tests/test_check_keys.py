"""Проверка ключей не выводит сами ключи."""

from agent.tools import check_keys


def test_secret_never_printed(monkeypatch, capsys):
    monkeypatch.setattr(check_keys, "load_dotenv", lambda *_: None)
    for name in ("GIGACHAT_KEY", "TG_TOKEN", "TG_CHAT_ID"):
        monkeypatch.setenv(name, f"secret-{name}")

    def fail(*args):
        raise ValueError(f"сбой с {args}")

    monkeypatch.setattr(check_keys, "check_gigachat", fail)
    monkeypatch.setattr(check_keys, "check_telegram", fail)
    assert check_keys.main() == 1
    assert "secret-" not in capsys.readouterr().out


def test_empty_keys_are_named(monkeypatch, capsys):
    monkeypatch.setattr(check_keys, "load_dotenv", lambda *_: None)
    for name in ("GIGACHAT_KEY", "TG_TOKEN", "TG_CHAT_ID"):
        monkeypatch.setenv(name, "")
    assert check_keys.main() == 1
    out = capsys.readouterr().out
    assert "GIGACHAT_KEY" in out and "TG_CHAT_ID" in out

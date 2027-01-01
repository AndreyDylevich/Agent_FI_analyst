"""Команды боту без сети."""

import json

import pytest

from agent import commands, db
from agent.tools import bot_menu, connect_bot


@pytest.fixture
def base(tmp_path, monkeypatch):
    path = tmp_path / "a.db"
    conn = db.init_db(path)
    conn.execute("INSERT INTO companies (id, ticker, name) VALUES (1, 'MTSS', 'МТС'), (2, 'SGZH', 'Сегежа')")
    conn.commit()
    db.save_report(conn, 1, "2026-06-30", "H1", "старый")
    db.save_report(conn, 1, "2026-09-30", "9M", "<b>МТС</b> свежий")
    init = db.init_db
    monkeypatch.setattr(commands.db, "init_db", lambda: init(path))
    return conn


@pytest.mark.parametrize("text,ticker", [
    ("МТС", "MTSS"), ("mtss", "MTSS"), ("мвидео", "MVID"), ("М.Видео", "MVID"), ("Сегежу", "SGZH"), ("segezha", "SGZH"),
    ("фосагро", "PHOR"), ("норильский никель", "GMKN"), ("мтц", None), ("привет", None), ("Магнит", None), ("", None)])
def test_company_by_name(text, ticker):
    assert commands.find_company(text) == ticker


def test_company_name_gives_latest_report(base):
    assert commands.answer("мтс") == "<b>МТС</b> свежий"
    assert "ещё нет" in commands.answer("Сегежа")
    assert "Что можно написать" in commands.answer("/start")


@pytest.mark.parametrize("text", ["полный МТС", "Полный отчёт МТС", "полный отчет по мтс", "полный MTSS"])
def test_full_report_sends_two_files(base, tmp_path, monkeypatch, text):
    def make(conn, ticker, folder):
        for name in ("a.pdf", "a.xlsx"):
            (folder / name).write_bytes(b"1")
        return commands.full.Made(folder / "a.pdf", folder / "a.xlsx", "9 месяцев 2026", "")
    monkeypatch.setattr(commands.full, "make", make)
    sent = []
    assert commands.answer(text, lambda path, caption: sent.append((path.name, caption))) == ""
    assert sent[0] == ("a.pdf", "📑 <b>МТС</b>: полный отчёт за 9 месяцев 2026") and sent[1][0] == "a.xlsx"


def test_full_report_without_company_or_data(base):
    assert "Не знаю компанию «Магнит»" in commands.answer("полный Магнит")
    assert "отчётов в базе ещё нет" in commands.answer("полный Сегежа")


def test_check_answers_even_without_news(base, monkeypatch):
    asked = []
    monkeypatch.setattr(commands.monitor, "main", lambda tickers: asked.append(tickers) or 0)
    assert commands.answer("Проверь МТС") == "Проверил, новых отчётов нет.\n• МТС: последний отчёт — 9 месяцев 2026"
    commands.answer("проверь")
    assert asked == [["MTSS"], list(commands.config.companies())]
    assert "Не знаю компанию «&lt;b&gt;»" in commands.answer("проверь <b>") and len(asked) == 2


def test_check_reports_news_and_failures(base, monkeypatch):
    def check(_):
        db.save_report(base, 1, "2026-12-31", "FY", "годовой")
        url = commands.config.companies()["MTSS"]["ir_pages"][0]["url"]
        with base:
            base.execute("INSERT INTO ir_pages (company_id, url, last_error) VALUES (1, ?, 'x')", (url,))
        return 1
    monkeypatch.setattr(commands.monitor, "main", check)
    text = commands.answer("проверь мтс")
    assert "новый отчёт за год 2026, он в сообщении выше" in text and "Не открылись страницы: moskva.mts.ru" in text
    assert "обработать не удалось" in text and "нового нет" not in text


def test_reply_goes_only_to_owner(tmp_path, monkeypatch, capsys):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"text": "личный текст"}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setattr(commands, "load_dotenv", lambda *_: None)
    sent = []
    monkeypatch.setattr(commands, "send", sent.append)
    monkeypatch.setenv("TG_OWNER_ID", "")
    assert commands.main([]) == 1 and sent == []
    monkeypatch.setenv("TG_OWNER_ID", "42")
    assert commands.main([]) == 0 and len(sent) == 1
    monkeypatch.setattr(commands, "answer", lambda _: 1 / 0)
    assert commands.main([]) == 1 and len(sent) == 2

    def refuse(*_):
        raise commands.TelegramError("sendMessage: chat 42 not found")
    monkeypatch.setattr(commands, "send", refuse)
    assert commands.main([]) == 1
    out = capsys.readouterr().out
    assert "личный текст" not in out and "::error::Ответ не отправлен: sendMessage: chat *** not found" in out


def test_owner_is_saved_and_not_printed(tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env"
    env.write_text("TG_TOKEN=abc\nTG_OWNER_ID=\n", encoding="utf-8")
    monkeypatch.setattr(connect_bot, "ENV", env)
    monkeypatch.delenv("TG_WEBHOOK_SECRET", raising=False)
    update = {"message": {"chat": {"type": "private"}, "from": {"id": 777, "first_name": "А"}}}
    monkeypatch.setattr(connect_bot, "call", lambda *_: [update, {"channel_post": {}}])
    assert connect_bot.find_owner() == 0
    text = env.read_text(encoding="utf-8")
    assert "TG_TOKEN=abc\nTG_OWNER_ID=777\nTG_WEBHOOK_SECRET=" in text
    out = capsys.readouterr().out
    assert "777" not in out and text.split("TG_WEBHOOK_SECRET=")[1].strip() not in out


def test_menu_lists_every_company(base, tmp_path, monkeypatch, capsys):
    calls, path = [], tmp_path / "bot.json"
    monkeypatch.setattr(bot_menu, "load_dotenv", lambda *_: None)
    monkeypatch.setattr(bot_menu, "call", lambda method, **params: calls.append((method, params)))
    monkeypatch.setenv("TG_OWNER_ID", "777")
    assert bot_menu.main(path) == 0
    companies = {c["ticker"]: c for c in json.loads(path.read_text(encoding="utf-8"))["companies"]}
    assert list(companies) == list(commands.config.companies())
    assert companies["MTSS"]["report"] == ["<b>МТС</b> свежий"] and companies["PHOR"]["report"] == []
    [(method, params)] = calls
    menu = json.loads(params["commands"])
    assert method == "setMyCommands" and menu[0] == {"command": "mtss", "description": "МТС"} and menu[-1]["command"] == "check"
    assert "777" not in path.read_text(encoding="utf-8") + capsys.readouterr().out


def test_company_whose_site_is_closed_is_named_honestly(base, monkeypatch):
    known = commands.config.companies() | {"OMGA": {"ticker": "OMGA", "name": "Омега", "news_names": ["Омега"], "ir_pages": []}}
    monkeypatch.setattr(commands.config, "companies", lambda: known)
    base.execute("INSERT INTO companies (id, ticker, name) VALUES (3, 'OMGA', 'Омега')")
    base.commit()
    db.save_report(base, 3, "2026-06-30", "H1", "отчёт")
    monkeypatch.setattr(commands.monitor, "main", lambda tickers: 0)
    text = commands.answer("проверь Омега")
    assert text.startswith("Проверить не могу.\n• Омега: последний отчёт — 1 полугодие 2026")
    assert "Омега: страница отчётности закрыта от программ" in text and "прямая ссылка" in text and "новых отчётов нет" not in text
    everything = commands.answer("проверь")
    assert everything.startswith("Проверил, новых отчётов нет.") and everything.count("закрыта от программ") == 1


def test_every_company_is_checked_automatically():
    """Решение пользователя 01.01.2027: в списке только компании, чьи отчёты агент находит сам."""
    assert all(company["ir_pages"] for company in commands.config.companies().values())

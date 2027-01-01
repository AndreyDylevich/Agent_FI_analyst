"""Мониторинг без сети: страницы, файлы, модель и Telegram подменены."""

import time
from datetime import date

import pytest

from agent import config, db, monitor
from agent.sources import ir_pages
from agent.sources.ir_pages import BLANK, Link, SourceError, kind_of, links

PAGE = {"url": "https://a.example/ir", "allowed_hosts": ["a.example"]}
COMPANY = {"name": "Альфа", "ir_pages": [PAGE], "industry": {"id": "telecom"}}
OLD = Link("https://a.example/h1.pdf", "Консолидированная финансовая отчетность за 6 месяцев 2026 года")
NEW = Link("https://a.example/9m.pdf", "Консолидированная финансовая отчетность за 9 месяцев 2026 года")


@pytest.fixture
def world(tmp_path, monkeypatch):
    conn = db.init_db(tmp_path / "a.db")
    conn.execute("INSERT INTO companies (id, ticker, name) VALUES (1, 'A', 'Альфа')")
    conn.commit()
    state = {"links": [OLD], "sent": []}

    def read(url, hosts):
        if isinstance(state["links"], Exception):
            raise state["links"]
        return state["links"]
    monkeypatch.setattr(monitor, "read_page", read)
    monkeypatch.setattr(monitor, "send", state["sent"].append)
    return conn, state


def states(conn):
    return {r["url"]: r["state"] for r in conn.execute("SELECT url, state FROM ir_links")}


def test_first_check_is_baseline_and_new_link_waits(world):
    conn, state = world
    monitor.check_page(conn, 1, PAGE)
    assert states(conn) == {OLD.url: "baseline"}
    state["links"] = [OLD, NEW, Link("https://a.example/ras.pdf", "Бухгалтерская отчетность РСБУ за 9 месяцев 2026"),
                      Link("https://a.example/old.pdf", "Консолидированная финансовая отчетность за 2019 год")]
    monitor.check_page(conn, 1, PAGE)
    assert states(conn) == {OLD.url: "baseline", NEW.url: "pending", "https://a.example/old.pdf": "baseline"}


def test_abridged_tables_of_a_bank_do_not_become_a_report(world):
    """В таблицах Excel биржи нет общей суммы расходов: ждём полный отчёт в PDF. У обычной компании такие таблицы разбираются."""
    conn, state = world
    companies = config.companies()
    monitor.check_page(conn, 1, PAGE)
    book = Link("https://a.example/ifrs-databook-3q-2026.xlsx", "Финансовый датабук")
    state["links"] = [OLD, NEW, book]
    monitor.check_page(conn, 1, PAGE, monitor.unread_kinds(companies["MOEX"]))
    assert states(conn) == {OLD.url: "baseline", NEW.url: "pending", book.url: "baseline"}
    assert monitor.unread_kinds(companies["MTSS"]) == {"release"}


def test_quiet_check_does_not_touch_database(world):
    conn, _ = world
    monitor.check_page(conn, 1, PAGE)
    before = conn.total_changes
    monitor.check_page(conn, 1, PAGE)
    assert conn.total_changes == before


def test_failed_page_is_not_a_baseline_and_is_reported_once(world):
    conn, state = world
    state["links"] = SourceError("HTTPError")
    assert monitor.check_page(conn, 1, PAGE) == [] and states(conn) == {}
    conn.execute("UPDATE ir_pages SET last_error = '2020-01-01 00:00:00|HTTPError'")
    assert "не открывается с 2020-01-01" in monitor.check_page(conn, 1, PAGE)[0]
    assert monitor.check_page(conn, 1, PAGE) == []
    state["links"] = [OLD]
    monitor.check_page(conn, 1, PAGE)
    assert states(conn) == {OLD.url: "baseline"}


def test_file_is_retried_then_reported(world, monkeypatch):
    conn, state = world
    monitor.check_page(conn, 1, PAGE)
    state["links"] = [OLD, NEW]
    monitor.check_page(conn, 1, PAGE)

    def broken(*_):
        raise ValueError("не найдены формы")
    monkeypatch.setattr(monitor, "handle", broken)
    for _ in range(3):
        assert not monitor.process_new(conn, 1, COMPANY, None)
    assert states(conn)[NEW.url] == "error" and len(state["sent"]) == 1 and NEW.url in state["sent"][0]
    monitor.process_new(conn, 1, COMPANY, None)
    assert len(state["sent"]) == 1


def test_link_is_done_only_after_message_is_sent(world, monkeypatch):
    conn, state = world
    monitor.check_page(conn, 1, PAGE)
    state["links"] = [OLD, NEW]
    monitor.check_page(conn, 1, PAGE)
    monkeypatch.setattr(monitor, "download", lambda *_: b"%PDF-")
    monkeypatch.setattr(monitor, "read_pdf", lambda *_: [])
    monkeypatch.setattr(monitor, "detect_end", lambda *_: date(2026, 9, 30))
    monkeypatch.setattr(monitor, "ingest", lambda *_, **__: None)
    monkeypatch.setattr(monitor, "remarks", lambda *_, **__: [])
    monkeypatch.setattr(monitor, "compose", lambda *_, **k: NEW.url)

    def fail(_):
        raise OSError("нет связи")
    monkeypatch.setattr(monitor, "send", fail)
    monitor.process_new(conn, 1, COMPANY, None)
    assert states(conn)[NEW.url] == "pending"
    monkeypatch.setattr(monitor, "send", state["sent"].append)
    assert monitor.process_new(conn, 1, COMPANY, None)
    assert states(conn)[NEW.url] == "ready" and NEW.url in state["sent"][0]


def test_full_report_replaces_tables_but_not_twice(world):
    conn, _ = world
    add = lambda title: conn.execute("INSERT INTO documents (company_id, url, title, doc_type, period_end, status) "
                                     "VALUES (1, ?, ?, 'ifrs', '2026-09-30', 'extracted')", (title, title))
    add("tables.xlsx")
    assert monitor._covered(conn, 1, date(2026, 9, 30), ".xlsx") and not monitor._covered(conn, 1, date(2026, 9, 30), ".pdf")
    add("report.pdf")
    assert monitor._covered(conn, 1, date(2026, 9, 30), ".pdf")


def test_links_are_read_from_any_markup():
    page = ('<a href="/f/1.pdf" title="IFRS_Cons_2026.pdf"><img></a><z-link href="https://b.example/2.pdf"> Отчёт </z-link>'
            '<z-filelist-item name="Отчётность за 6 месяцев" href="/3.pdf"></z-filelist-item>'
            '{"name":"\\u0420елиз о результатах","code":"x","detailPageUrl":"\\/news\\/1\\/"}<a href="javascript:void(0)">x</a>')
    found = {l.url: l.title for l in links(page, "https://a.example/ir/")}
    assert found == {"https://a.example/f/1.pdf": "IFRS_Cons_2026.pdf", "https://b.example/2.pdf": "Отчёт",
                     "https://a.example/3.pdf": "Отчётность за 6 месяцев", "https://a.example/news/1/": "Релиз о результатах"}


@pytest.mark.parametrize("title,name,kind", [
    ("Консолидированная финансовая отчетность за шесть месяцев (в рублях)", "a.pdf", "ifrs"),
    ("Консолидированная финансовая отчетность за шесть месяцев (в долларах США)", "a.pdf", None),
    ("Segezha_IFRS_Cons_FS_2026_09_rus.pdf", "a.pdf", "ifrs"),
    ("Бухгалтерская отчетность за 9 месяцев", "MTS_RAS_3Q26.pdf", None),
    ("Databook", "a.xlsx", "databook"), ("Презентация", "МТС 3 кв. 2026.pdf", None),
    ("Пресс-релиз", "МТС 3 кв. 2026 Пресс-релиз.pdf", "release"),
    ("Компания публикует операционные и финансовые результаты за 9 месяцев 2025 г.", "a.pdf", "release"),
    ("31 августа 2026 Финансовая отчетность в российских рублях", "a.pdf", "ifrs"), ("ESG-данные", "esg_databook_2025.xlsx", None),
    ("Консолидированная финансовая отчетность за 2025 год (англ.)", "a.pdf", None), ("IFRS 2025", "ifrs_2025_en.pdf", None),
    ("Расшифровка звонка о финансовых результатах за 9 месяцев", "a.pdf", None),
    ("Пресс‑релиз о финансовых результатах", "a.pdf", "release"),   # неразрывный дефис
    ("Итоги производственной деятельности за 9М 2026", "", None)])
def test_document_kind(title, name, kind):
    assert kind_of(Link(f"https://a.example/{name}", title)) == kind


def test_download_refuses_foreign_host(monkeypatch):
    class Answer:
        url = "https://evil.example/a.pdf"
        def __enter__(self): return self
        def __exit__(self, *_): return False
    monkeypatch.setattr(ir_pages.requests, "get", lambda *_, **__: Answer())
    with pytest.raises(SourceError):
        ir_pages.download("https://a.example/a.pdf", ["a.example"])


def test_site_with_ministry_certificate_is_opened_with_it(monkeypatch):
    """Обычная проверка сертификата не прошла — проверяем по сертификату Минцифры. Без проверки сайт не открывается."""
    tried = []
    def get(url, verify=True, **_):
        tried.append(verify)
        if verify is True:
            raise ir_pages.requests.exceptions.SSLError()
        return "ответ"
    monkeypatch.setattr(ir_pages.requests, "get", get)
    assert ir_pages._open("https://a.example/") == "ответ"
    assert tried[0] is True and tried[1].endswith("russian_trusted_root_ca.cer") and False not in tried


def test_empty_caption_is_taken_from_the_text_before():
    """«Скачать PDF»: название документа стоит в соседней ячейке. Шапка таблицы и соседняя ссылка в него не попадают."""
    page = ('<table><thead><tr><td>Название</td><td>Презентация</td></tr></thead><tr><td>Консолидированная финансовая отчетность за 2025 г.</td>'
            '<td><a href="/a.pdf">Скачать pdf, 1.4 МБ</a></td><td><a href="/b.pdf">Скачать pdf</a></td></tr></table>'
            '<div><span>31 августа 2026</span> Финансовая отчетность (USD) <a href="/c.pdf">Скачать</a></div>')
    found = {l.url[-5:]: (l.title, kind_of(l)) for l in links(page, "https://a.example/ir/")}
    assert found["a.pdf"] == ("Консолидированная финансовая отчетность за 2025 г. Скачать pdf, 1.4 МБ", "ifrs")
    assert found["b.pdf"][1] is None and found["c.pdf"][1] is None


def test_real_caption_wins_over_borrowed_one():
    page = ('<p>Операционные результаты за 3 кв. 2026 г.</p><a href="/x.pdf">Скачать</a>'
            '<p>Другой блок</p><a href="/x.pdf">Пресс-релиз pdf, 703 КБ</a>')
    assert [l.title for l in links(page, "https://a.example/")] == ["Пресс-релиз pdf, 703 КБ"]


def test_release_without_period_takes_it_from_heading():
    page = ('<div>2026 год<br>6 месяцев</div><a href="/r.php?id=1" title="Пресс-релиз"></a>'
            '<div>2025 год<br>12 месяцев и 4 квартал</div><a href="/r.php?id=2" title="Пресс-релиз"></a><a href="/q3_2026.pdf">Пресс-релиз</a>')
    assert [l.title for l in links(page, "https://a.example/")] == [
        "Пресс-релиз (2026 год 6 месяцев)", "Пресс-релиз (2025 год 12 месяцев и 4 квартал)", "Пресс-релиз"]


def test_caption_check_does_not_hang_on_long_numbers():
    """Страница чужая: подпись из сотни цифр не должна останавливать проверку."""
    started = time.monotonic()
    assert not BLANK.fullmatch("1" * 300 + " компания") and BLANK.fullmatch("Скачать PDF, 1,4 МБ")
    assert time.monotonic() - started < 1


def test_icons_in_table_take_name_from_first_cell():
    """Роснефть: в строке таблицы только значки, период и стандарт — в первой ячейке."""
    page = ("<table><tr><td>1 кв. 2026 г. по МСФО</td><td><a href='/press/releases/item/1/'><span></span></a></td><td><a href='/up/3m.pdf'></a></td></tr>"
            "<tr><td>2 кв. 2026 г. по МСФО</td><td><a href='/press/releases/item/2/'><span></span></a></td><td><a href='/up/6m.pdf'><span></span></a></td>"
            "<td><a href='/up/6m_MDA.pdf'></a></td></tr></table><a href='/up/x.pdf'></a>")
    found = {link.url.split("site.ru")[1]: (link.title.strip(), ir_pages.kind_of(link)) for link in ir_pages.links(page, "https://site.ru/")}
    assert found["/up/6m.pdf"] == ("2 кв. 2026 г. по МСФО", "ifrs") and found["/up/3m.pdf"][0] == "1 кв. 2026 г. по МСФО"
    assert found["/press/releases/item/2/"] == ("Пресс-релиз: 2 кв. 2026 г. по МСФО", "release")
    assert found["/up/6m_MDA.pdf"][1] is None and found["/up/x.pdf"] == ("", None)


def test_reach_says_what_is_on_the_page(monkeypatch):
    from agent.tools import reach
    page = ('<a href="/a.pdf">Консолидированная финансовая отчетность по МСФО за 2025 год</a><a href="/news">Новости</a>'
            '<a href="/b.pdf">Консолидированная финансовая отчетность по МСФО за 6 месяцев 2026 года</a>')
    asked = []

    def answer(url, hosts, limit):
        asked.append(url)
        return b"%PDF-1.7" if url.endswith(".pdf") else page.encode()
    monkeypatch.setattr(reach, "download", answer)
    assert reach.look("https://a.example/ir").startswith("a.example: открылась, ссылок 3, отчётов МСФО 2, файл скачался, 0 КБ: Консолидированная")
    assert asked == ["https://a.example/ir", "https://a.example/b.pdf"]   # пробно скачан самый свежий

    page = '<a href="/otchet">Финансовая отчетность</a><a href="/news">Новости</a>'
    assert reach.look("https://a.example/ir") == "a.example: открылась, ссылок 2, отчётов МСФО 0; похожие ссылки: Финансовая отчетность — /otchet"
    assert reach.look("https://a.example/b.pdf") == "a.example: файл скачался, 0 КБ: /b.pdf"   # можно дать адрес самого файла
    page = "<title>Проверка безопасности</title>"
    assert reach.look("https://a.example/ir") == "a.example: вместо страницы пришла заглушка без ссылок (36 знаков, «Проверка безопасности»)"

    def closed(url, hosts, limit):
        raise SourceError("ConnectTimeout: a.example")
    monkeypatch.setattr(reach, "download", closed)
    assert reach.look("https://a.example/ir") == "a.example: не открылась (ConnectTimeout: a.example)"


def test_reach_puts_many_sites_into_few_notes(monkeypatch, capsys):
    """GitHub показывает не больше десяти заметок за шаг: сайты собраны по восемь."""
    from agent.tools import reach
    monkeypatch.setattr(reach, "look", lambda url: f"{url}: 100%")
    reach.main([f"https://s{number}.example/" for number in range(20)])
    notes = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::notice::")]
    assert len(notes) == 3 and notes[0].count("%0A") == 7 and "https://s19.example/: 100%25" in notes[2]


def test_links_follow_the_base_address_of_the_page():
    """<base href>: адреса ссылок считаются от него, а не от адреса страницы."""
    page = '<base href="https://a.example/"><a href="files/fs.pdf">Отчетность по МСФО за 2025 год</a>'
    assert links(page, "https://a.example/ru/reports/")[0].url == "https://a.example/files/fs.pdf"
    assert links(page.split(">", 1)[1], "https://a.example/ru/reports/")[0].url == "https://a.example/ru/reports/files/fs.pdf"

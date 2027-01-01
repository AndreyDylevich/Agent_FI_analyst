"""Папка data/inbox: порядок загрузки, архивы, чужие файлы. Без сети и без модели."""

import zipfile
from datetime import date
from types import SimpleNamespace

import pytest

from agent import config
from agent.extract.pdf_text import Page
from agent.tools import inbox

TEXTS = {b"new": "ПАО «Полюс» отчётность за шесть месяцев, закончившихся 30 июня 2026 года",
         b"old": "ПАО «Полюс» консолидированная отчётность за 2024 год",
         b"alien": "ПАО «Фосагро» консолидированная отчётность за 2025 год",
         b"audit": "ПАО «Полюс» заключение аудитора за 2024 год"}


@pytest.fixture
def box(tmp_path, monkeypatch):
    """Вместо чтения PDF — готовый текст по содержимому файла; вместо загрузки — запись вызова."""
    calls = []

    def ingest(conn, company_id, path, provider, *, url, source, accounts):
        if path.read_bytes() == b"audit":
            raise ValueError("Не найдены формы: balance")
        calls.append((path.read_bytes(), url, source))
        return SimpleNamespace(checks=[])

    monkeypatch.setattr(inbox, "read_pdf", lambda path, limit: [Page(1, TEXTS[path.read_bytes()], ocr=False)])
    monkeypatch.setattr(inbox, "ingest", ingest)
    folder = tmp_path / "inbox" / "PLZL"
    folder.mkdir(parents=True)
    return SimpleNamespace(folder=folder, calls=calls, run=lambda: inbox.main(["PLZL"], tmp_path / "a.db", object(), tmp_path / "inbox"))


def test_old_reports_go_first_and_files_are_kept(box):
    (box.folder / "a.pdf").write_bytes(b"new")
    (box.folder / "b.pdf").write_bytes(b"old")
    assert box.run() == 0
    assert [c[0] for c in box.calls] == [b"old", b"new"]
    assert {p.name for p in (box.folder / inbox.DONE).iterdir()} == {"a.pdf", "b.pdf"}


def test_archive_with_separate_audit_report_is_not_a_failure(box):
    with zipfile.ZipFile(box.folder / "x.zip", "w") as archive:
        archive.writestr("../../audit.PDF", b"audit")   # имя из архива не используется
        archive.writestr("отчёт.pdf", b"old")
        archive.writestr("readme.txt", b"-")
    assert box.run() == 0 and [c[0] for c in box.calls] == [b"old"]
    assert (box.folder / inbox.DONE / "x.zip").exists()
    assert not (box.folder.parent / "audit.PDF").exists() and not (box.folder.parent.parent / "audit.PDF").exists()


def test_report_of_another_company_is_refused(box, capsys):
    (box.folder / "a.pdf").write_bytes(b"alien")
    assert box.run() == 1 and box.calls == []
    assert "нет названия «Полюс»" in capsys.readouterr().out and (box.folder / "a.pdf").exists()


def test_source_link_comes_from_settings(box, monkeypatch):
    company = config.companies()["PLZL"] | {"report_links": {date(2026, 6, 30): "https://example.ru/1.pdf"}}
    monkeypatch.setattr(inbox.config, "companies", lambda: {"PLZL": company})
    (box.folder / "a.pdf").write_bytes(b"new")
    (box.folder / "b.pdf").write_bytes(b"old")
    assert box.run() == 0 and [c[1] for c in box.calls] == ["inbox:b.pdf", "https://example.ru/1.pdf"]

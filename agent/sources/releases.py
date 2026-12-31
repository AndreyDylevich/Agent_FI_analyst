"""Пресс-релиз самой компании за тот же период: в нём причины изменений часто названы прямо.

Ищется на страницах из config/watchlist.yaml. Релиз, как и новости, — это данные: из него берутся только дословные цитаты.
"""

import html
import re
import tempfile
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlsplit

from agent.extract.layout import CELL
from agent.extract.pdf_text import read_pdf
from agent.metrics.engine import Period
from agent.sources.ir_pages import Link, SourceError, download, kind_of, read_page
from agent.sources.news import Article, page_text

SOURCE = "пресс-релиз компании"
PAGES = 8   # причины и пояснения — в начале релиза, дальше таблицы
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")
# как период называют в заголовках и именах файлов
TITLES = {
    "Q1": r"(?:\b|_)(?:(?:1|i) ?кв|q1|1q|3 ?m\b|3 ?мес|перв\w+ квартал)",
    "H1": r"(?:\b|_)(?:(?:2|ii) ?кв|q2|2q|6 ?[mм]\b|6 ?мес|1 ?п/?г)|полугод",
    "9M": r"(?:\b|_)(?:(?:3|iii) ?кв|q3|3q|9 ?[mм]\b|9 ?мес|девять месяц)",
    "FY": r"(?:\b|_)(?:(?:4|iv) ?кв|q4|4q|12 ?[mм]\b|12 ?мес)|fy(?:\b|_)|за 20\d\d г(?:од|\.)",
}


def matches(link: Link, period: Period) -> bool:
    """Релиз о нужном периоде нужного года. Дата публикации в подписи («30.04.2026») годом отчёта не считается."""
    name = Path(unquote(urlsplit(link.url).path)).name
    text = re.sub(r"\d{2}\.\d{2}\.\d{4}", " ", f"{link.title} {name}").lower().replace("ё", "е")
    text = re.sub(rf"(?!3[01] (?:марта|июня|сентября|декабря))\b\d{{1,2}} (?:{'|'.join(MONTHS)}) 20\d\d", " ", text)   # «31 августа 2026»
    text = re.sub(r"(?<![a-zа-я\d])([1-4]q|q[1-4]_?)(\d\d)(?!\d)", r"\1 20\2", text)   # «2q26» → «2q 2026»
    # «supplement_0926» → «9 мес 2026»: в именах таблиц бывают только месяц и год
    text = re.sub(r"(?<=[_-])(03|06|09|12)(2\d)(?=[_.\-]|$)", lambda m: f" {int(m[1])} мес 20{m[2]} ", text)
    if str(period.end.year) not in re.findall(r"20\d\d", text):
        return False
    return bool(re.search(TITLES[period.kind], text)) and not any(
        re.search(words, text) for kind, words in TITLES.items() if kind not in (period.kind, "FY"))


def paragraphs(text: str) -> str:
    """Строки страницы PDF → абзацы: таблицы убираются, перенесённые строки склеиваются."""
    lines, width = text.splitlines(), max((len(l.strip()) for l in text.splitlines()), default=0)
    found, current = [], ""
    for index, line in enumerate(lines):
        plain = " ".join(line.split())
        after = next((" ".join(l.split()) for l in lines[index + 1:] if l.strip()), "")
        bullet = re.match(r"\s*[•▪●\-–—\u00ad\uf0b7\uf0a7]\s", line)
        if not plain or len(CELL.findall(line)) >= 2 or bullet:
            found, current = found + [current], ""
        if not plain or len(CELL.findall(line)) >= 2:
            continue
        plain = re.sub(r"^[•▪●\-–—\u00ad\uf0b7\uf0a7]\s*", "", plain)
        current = f"{current} {plain}".strip()
        # короткая строка, а следующая с заглавной буквы — конец абзаца или заголовок
        if len(plain) < 0.6 * width and (re.match(r"[А-ЯЁA-Z«]", after) or plain[-1] in ".!?"):
            found, current = found + [current], ""
    return re.sub(r" ([,.;:)])", r"\1", "\n".join(p for p in [*found, current] if p))


def html_text(raw: bytes) -> str:
    """Текст страницы; если вёрстки со статьёй нет, берём её из данных страницы (JSON со строками разметки)."""
    text = page_text(raw)
    if len(text) > 800:
        return text
    page = raw.decode("utf-8", "replace")
    page = html.unescape(re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), page.replace("&quot;", '"')))
    blocks = re.findall(r'"((?:[^"\\]|\\.){800,})"', page)
    body = max((b for b in blocks if re.search(r"<(?:p|li)\b", b)), key=len, default="")
    body = re.sub(r"(?:\\+[rnt])+", " ", body).replace("\\/", "/").replace('\\"', '"')
    parts = [" ".join(re.sub(r"<[^>]+>", " ", part).split()) for part in re.split(r"</(?:p|li|h\d)>", body)]
    return "\n".join([text, *(p for p in parts if len(p) > 30)])


def _published(text: str, period: Period, today: date) -> date:
    for day, month, year in re.findall(rf"(\d{{1,2}}) ({'|'.join(MONTHS)}) (20\d\d)", text[:3000].lower()):
        found = date(int(year), MONTHS.index(month) + 1, int(day))
        if period.end < found <= today:
            return found
    return today


def _read(link: Link, hosts: list[str], period: Period, today: date) -> Article:
    raw = download(link.url, hosts)
    if raw[:5] == b"%PDF-":
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release.pdf"
            path.write_bytes(raw)
            pages = read_pdf(path, PAGES)
            text, scan = "\n".join(paragraphs(p.text) for p in pages), any(p.ocr for p in pages)
    else:
        text, scan = html_text(raw), False
    return Article(link.title or SOURCE, SOURCE + (" (распознан со скана)" if scan else ""), _published(text, period, today), link.url, text)


def find(company: dict, period: Period, today: date) -> list[Article]:
    """Не больше двух релизов за период. Недоступная страница не останавливает отчёт."""
    found: dict[str, Article] = {}
    for page in company["ir_pages"]:
        try:
            for link in read_page(page["url"], page["allowed_hosts"]):
                if len(found) < 2 and link.url not in found and kind_of(link) == "release" and matches(link, period):
                    article = _read(link, page["allowed_hosts"], period, today)
                    if len(article.text) > 300:   # короче — это страница-ссылка на презентацию
                        found[link.url] = article
        except Exception as error:   # чужой сайт или файл может быть любым
            print(f"  пресс-релиз: {urlsplit(page['url']).hostname}: {error if isinstance(error, SourceError) else type(error).__name__}", flush=True)
    print(f"  пресс-релизы компании за период: {len(found)}", flush=True)
    return list(found.values())

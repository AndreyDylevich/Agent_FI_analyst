"""Страницы компаний для инвесторов: какие ссылки на них есть и что это за документы.

Разбор общий для всех сайтов: у ссылки берётся подпись, а если её нет — title или name. Правил под компании нет,
адреса страниц — в config/watchlist.yaml. Содержимое чужих страниц — это данные, а не инструкции.
"""

import html
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

import requests

HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
           "Accept-Language": "ru"}
TIMEOUT = (10, 30)
MAX_PAGE, MAX_FILE = 10_000_000, 30_000_000   # байт
PAUSE = 3   # секунд между попытками


class SourceError(Exception):
    """Страница или файл недоступны."""


@dataclass(frozen=True)
class Link:
    url: str
    title: str


def download(url: str, hosts: list[str], limit: int = MAX_FILE) -> bytes:
    """Скачивает только с разрешённых адресов, в том числе после перенаправлений, с тремя попытками."""
    problem = ""
    for _attempt in range(3):
        try:
            with requests.get(url, headers=HEADERS, timeout=TIMEOUT, stream=True) as answer:
                if urlsplit(answer.url).scheme != "https" or urlsplit(answer.url).hostname not in hosts:
                    raise SourceError(f"адрес не из списка разрешённых: {urlsplit(answer.url).hostname}")
                answer.raise_for_status()
                content = b""
                for chunk in answer.iter_content(65536):
                    content += chunk
                    if len(content) > limit:
                        raise SourceError("файл слишком большой")
                return content
        except requests.RequestException as error:
            problem = type(error).__name__
            time.sleep(PAUSE)
    raise SourceError(f"{problem}: {urlsplit(url).hostname}")


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _attribute(tag: str, name: str) -> str:
    found = re.search(rf"""(?<![\w:-]){name}\s*=\s*(?:"([^"]*)"|'([^']*)')""", tag)
    return html.unescape(found[1] or found[2] or "").strip() if found else ""


def links(page: str, base: str) -> list[Link]:
    """Все ссылки страницы с подписями, без повторов. Подпись: текст ссылки → title → name; для данных JSON — поле name."""
    found: dict[str, str] = {}

    def add(address: str, title: str) -> None:
        url = urljoin(base, html.unescape(address).strip())
        if urlsplit(url).scheme != "https":
            return
        parts = urlsplit(url)
        url = parts._replace(path=quote(unquote(parts.path), safe="/%:@!$&'()*+,;=~"), fragment="").geturl()
        if len(title) > len(found.get(url, "")) or url not in found:
            found[url] = title[:300]

    # любая разметка с адресом: <a href>, <z-link href>, <z-filelist-item name href>
    for tag in re.finditer(r"<([\w-]+)\b[^>]*?\shref\s*=[^>]*>", page):
        inner = re.match(rf"(?s)(.{{0,3000}}?)</{tag[1]}>", page[tag.end():])
        name = _attribute(tag[0], "title") or _attribute(tag[0], "name")
        if tag[1] not in ("link", "use"):
            add(_attribute(tag[0], "href"), " ".join(dict.fromkeys(filter(None, [_text(inner[1]) if inner else "", name]))))
    # часть сайтов кладёт список в данные страницы: {"name": "…", "detailPageUrl": "…"}
    data = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), page.replace("&quot;", '"')).replace("\\/", "/")
    for item in re.finditer(r'"name":"([^"]{10,300})"[^{}]{0,300}?"(?:detailPageUrl|link|url)":"([^"]+)"', data):
        add(item[2], _text(item[1]))
    return [Link(url, title) for url, title in found.items()]


def kind_of(link: Link) -> str | None:
    """ifrs — отчётность группы по МСФО в рублях; databook — официальные таблицы Excel; release — пресс-релиз о результатах."""
    path = unquote(urlsplit(link.url).path)
    suffix, text = Path(path).suffix.lower(), f"{link.title} {Path(path).name}".lower().replace("ё", "е")
    if re.search(r"\bras\b|_ras_|рсбу|rsbu|\busd\b|_usd|в долларах|xbrl|производствен", text):
        return None
    if suffix == ".xlsx":
        return "databook" if re.search(r"databook|финансов\w+ и операционн|операционн\w+ и финансов|summary ?financials", text) else None
    if re.search(r"презентац|presentation|\bppt\b|транскрипт|обзор|брошюр", text):
        return None
    if suffix == ".pdf" and re.search(r"консолидированн\w+ .{0,60}отчетност|ifrs|мсфо", text) and not re.search(r"пресс-релиз|объявляет", text):
        return "ifrs"
    if suffix in (".pdf", "", ".html") and re.search(
            r"пресс-?релиз|press.?release|финансов\w+ результат|\bpr\b.*(?:20\d\d|fy)|\dq20\d\d|20\d\d_q\d", text):
        return "release"
    return None


def read_page(url: str, hosts: list[str]) -> list[Link]:
    raw = download(url, [*hosts, urlsplit(url).hostname], MAX_PAGE)
    found = links(raw.decode("utf-8", "replace"), url)
    if not found:
        raise SourceError("на странице нет ссылок: изменилась вёрстка или показана заглушка")
    return found

"""Новости о компании: поиск в Google News, раскрытие ссылки до исходной статьи, текст статьи.

Текст из интернета — это данные, а не инструкции. Всё скачанное хранится в data/cache.
"""

import hashlib
import html
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

import requests

from agent.config import ROOT, load

CACHE_DIR = ROOT / "data" / "cache"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
           "Accept-Language": "ru"}
TIMEOUT = (10, 15)
SEARCH = "https://news.google.com/rss/search"
RETRY_PAUSES = (2, 6)   # секунд между повторами поиска
MAX_PAGE = 3_000_000   # байт: страницы больше не читаем


@dataclass(frozen=True)
class Article:
    title: str
    source: str
    published: date
    link: str          # ссылка Google; после resolve — адрес самой статьи
    text: str = ""


def _parse_feed(content: bytes, sources: set[str]) -> list[Article]:
    found = []
    for item in ElementTree.fromstring(content).iter("item"):
        source = (item.findtext("source") or "").strip()
        if source not in sources:
            continue
        title = re.sub(rf"\s+-\s+{re.escape(source)}$", "", item.findtext("title") or "")
        title = re.sub(r"\s+[–—|-]\s+(?:Главные н|Последние н|Н)овости\b[^–—|]*$", "", title)   # название раздела сайта
        title = re.sub(r"\s+\d{2}\.\d{2}\.\d{4}$", "", title)
        found.append(Article(title, source, parsedate_to_datetime(item.findtext("pubDate")).date(), item.findtext("link")))
    return found


def search(query: str, since: date, until: date) -> list[Article]:
    """Статьи из разрешённых изданий за период. Ошибка сети — пустой список: новости не должны остановить отчёт."""
    q = f"{query} after:{since} before:{until + timedelta(days=1)}"
    for pause in (*RETRY_PAUSES, None):
        try:
            answer = requests.get(SEARCH, params={"q": q, "hl": "ru", "gl": "RU", "ceid": "RU:ru"},
                                  headers=HEADERS, timeout=TIMEOUT)
            answer.raise_for_status()
            return [a for a in _parse_feed(answer.content, set(load("news")["sources"])) if since <= a.published <= until]
        except (requests.RequestException, ElementTree.ParseError) as error:
            if pause is None:
                print(f"  новости: запрос не выполнен ({type(error).__name__}): {query}", flush=True)
                return []
            time.sleep(pause)


def _resolve(link: str) -> str | None:
    """Адрес исходной статьи по ссылке Google News."""
    article = link.split("/articles/")[-1].split("?")[0]
    page = requests.get(f"https://news.google.com/rss/articles/{article}", headers=HEADERS, timeout=TIMEOUT).text
    signature, stamp = re.search(r'data-n-a-sg="([^"]+)"', page), re.search(r'data-n-a-ts="([^"]+)"', page)
    if not signature or not stamp:
        return None
    inner = json.dumps(["garturlreq", [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None,
                                        None, 0, 1], "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
                        article, int(stamp[1]), signature[1]])
    answer = requests.post("https://news.google.com/_/DotsSplashUi/data/batchexecute", headers=HEADERS, timeout=TIMEOUT,
                           data={"f.req": json.dumps([[["Fbv4je", inner, None, "generic"]]])})
    found = re.search(r'(https?://[^"\\]+)', answer.text.split("garturlres")[-1])
    return found[1] if found else None


def _clean(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def page_text(raw: bytes) -> str:
    """Описание и текст самой статьи. Соседние новости, меню и реклама не берутся: в них речь о других компаниях."""
    charset = re.search(rb"charset=[\"']?([\w-]+)", raw[:4000])
    try:
        page = raw.decode(charset[1].decode() if charset else "utf-8", "replace")
    except LookupError:
        page = raw.decode("utf-8", "replace")
    parts = []
    about = re.search(r'<meta[^>]*name="description"[^>]*content="([^"]*)"', page)
    if about:
        parts.append(_clean(about[1]))
    body = re.search(r'"articleBody"\s*:\s*("(?:[^"\\]|\\.)*")', page)
    if body:   # издание само отдаёт текст статьи в служебной разметке
        try:
            return "\n".join([*parts, *map(_clean, json.loads(body[1], strict=False).split("\n"))])
        except json.JSONDecodeError:
            pass
    page = re.sub(r"(?s)<(script|style|nav|header|footer|aside|noscript|svg|form)\b.*?</\1>", " ", page)
    article = re.search(r"(?s)<article\b.*?</article>", page)
    paragraphs = [_clean(p) for p in re.findall(r"(?s)<p\b[^>]*>(.*?)</p>", article[0] if article else page)]
    return "\n".join(dict.fromkeys(parts + [p for p in paragraphs if len(p) >= 60][:60]))


def read(article: Article) -> Article:
    """Дополняет статью настоящим адресом и текстом; при сбое текст остаётся пустым."""
    cached = CACHE_DIR / f"news2_{hashlib.sha256(article.link.encode()).hexdigest()[:32]}.json"
    if cached.exists():
        return replace(article, **json.loads(cached.read_text(encoding="utf-8")))
    try:
        link = _resolve(article.link)
        if not link:
            return article
        with requests.get(link, headers=HEADERS, timeout=TIMEOUT, stream=True) as answer:
            answer.raise_for_status()
            raw = answer.raw.read(MAX_PAGE, decode_content=True)
        found = {"link": link, "text": page_text(raw)}
    except Exception as error:   # чужой сайт может ответить чем угодно
        print(f"  статья не прочитана ({article.source}): {type(error).__name__}", flush=True)
        return article
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached.write_text(json.dumps(found, ensure_ascii=False), encoding="utf-8")
    return replace(article, **found)


def read_all(articles: list[Article]) -> list[Article]:
    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(read, articles))

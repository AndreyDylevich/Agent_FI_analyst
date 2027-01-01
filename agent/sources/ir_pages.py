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

from agent.config import ROOT

HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
           "Accept-Language": "ru"}
TIMEOUT = (10, 30)
MAX_PAGE, MAX_FILE = 10_000_000, 30_000_000   # байт
PAUSE = 3   # секунд между попытками
CA_PATH = ROOT / "certs" / "russian_trusted_root_ca.cer"   # часть российских сайтов — с сертификатом Минцифры


class SourceError(Exception):
    """Страница или файл недоступны."""


@dataclass(frozen=True)
class Link:
    url: str
    title: str


def _open(url: str) -> requests.Response:
    """Обычная проверка сертификата; если сайт перешёл на сертификат Минцифры — проверка по нему. Без проверки не открываем."""
    try:
        return requests.get(url, headers=HEADERS, timeout=TIMEOUT, stream=True)
    except requests.exceptions.SSLError:
        return requests.get(url, headers=HEADERS, timeout=TIMEOUT, stream=True, verify=str(CA_PATH))


def download(url: str, hosts: list[str], limit: int = MAX_FILE) -> bytes:
    """Скачивает только с разрешённых адресов, в том числе после перенаправлений, с тремя попытками."""
    problem = ""
    for _attempt in range(3):
        try:
            with _open(url) as answer:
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


# подпись, по которой не понять, что за документ: «Скачать PDF, 1,4 МБ», «Отчёт», «13.08.2026»
BLANK = re.compile(r"(?:скачать|открыть|смотреть|download|документ|файл|отч[её]т(?:ность)?|pdf|xlsx?|[кмkm][бb]|[\W\d_])*", re.I)
# период, названный рядом со ссылкой: «2026 год, 6 месяцев», «за I полугодие 2026», «за 2025 год»
SPAN = r"(?:(?:\d{1,2}|i{1,3}|iv|перв\w+|втор\w+|трет\w+|четв[её]рт\w+|девять) ?(?:мес|кв|полугод)\w*|\d{1,2} ?м(?= 20\d\d))"
PERIOD = re.compile(rf"20\d\d(?: ?г(?:од\w*|\.))?[ ,]{{0,3}}{SPAN}(?: и {SPAN})?|{SPAN}[ ,]{{0,3}}20\d\d|за 20\d\d год", re.I)
NAMED = re.compile(r"\dq|q\d|(?<!\d)(?:3|6|9|12) ?[mм]\b|квартал|\d ?кв|мес(?:\b|яц)|полугод|п/?г\b|\bfy|за 20\d\d", re.I)   # период уже есть в подписи
BEFORE = 8000   # на сколько символов разметки выше ссылки ищем период
NEARBY = 1500, 200   # сколько разметки перед ссылкой просматриваем и сколько текста из неё берём


def _nearby(page: str, start: int) -> str:
    """Название документа, если оно стоит не в ссылке, а перед ней: текст от предыдущей ссылки или начала строки таблицы."""
    before = page[max(0, start - NEARBY[0]):start]
    before = before[max(before.rfind("</a>"), before.rfind("<tr"), before.find(">") + 1):]   # не с середины тега
    return _text(before)[-NEARBY[1]:]


def _row(page: str, start: int) -> str:
    """Таблица «период — релиз — отчёт» с одними значками вместо подписей: название стоит в начале строки таблицы («2 кв. 2026 г. по МСФО»)."""
    before = page[max(0, start - NEARBY[0]):start]
    begin = before.rfind("<tr")
    return _text(before[begin:])[:NEARBY[1]] if begin >= 0 and "</tr" not in before[begin:] else ""


def links(page: str, base: str) -> list[Link]:
    """Все ссылки страницы с подписями, без повторов. Подпись: текст ссылки → title → name; для данных JSON — поле name.

    Если подпись файла пустая по смыслу («Скачать PDF»), к ней добавляется текст, стоящий перед ссылкой. Тот же файл может стоять
    на странице ещё раз с настоящей подписью — тогда действует она.
    """
    if declared := re.search(r"<base\b[^>]*>", page):   # страница сама назвала адрес, от которого считать ссылки (Аэрофлот, ТГК-1)
        base = urljoin(base, _attribute(declared[0], "href"))
    found: dict[str, str] = {}
    borrowed: dict[str, str] = {}   # подписи, взятые из текста перед ссылкой

    spots: dict[str, int] = {}      # где на странице стоит ссылка

    def add(address: str, title: str, nearby: str = "", start: int | None = None) -> None:
        url = urljoin(base, html.unescape(address).strip())
        if urlsplit(url).scheme != "https":
            return
        parts = urlsplit(url)
        url = parts._replace(path=quote(unquote(parts.path), safe="/%:@!$&'()*+,;=~"), fragment="").geturl()
        if len(title) > len(found.get(url, "")) or url not in found:
            found[url] = title[:300]
        if nearby:
            borrowed.setdefault(url, f"{nearby} {title}"[:300])
        if start is not None:
            spots.setdefault(url, start)

    # любая разметка с адресом: <a href>, <z-link href>, <z-filelist-item name href>
    for tag in re.finditer(r"<([\w-]+)\b[^>]*?\shref\s*=[^>]*>", page):
        inner = re.match(rf"(?s)(.{{0,3000}}?)</{tag[1]}>", page[tag.end():])
        name = _attribute(tag[0], "title") or _attribute(tag[0], "name")
        if tag[1] not in ("link", "use", "base"):
            address, title = _attribute(tag[0], "href"), " ".join(dict.fromkeys(filter(None, [_text(inner[1]) if inner else "", name])))
            if re.search(r"\.(?:pdf|xlsx)(?:\?|$)", address.lower()) and BLANK.fullmatch(title):
                add(address, title, _nearby(page, tag.start()) or ("" if title else _row(page, tag.start())), tag.start())
            elif not title and re.search(r"press[-_/]?releases?/", address.lower()) and (row := _row(page, tag.start())):
                add(address, f"Пресс-релиз: {row}", start=tag.start())
            else:
                add(address, title, start=tag.start())
    # часть сайтов кладёт список в данные страницы: {"name": "…", "detailPageUrl": "…"}
    data = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), page.replace("&quot;", '"')).replace("\\/", "/")
    for item in re.finditer(r'"name":"([^"]{10,300})"[^{}]{0,300}?"(?:detailPageUrl|link|url)":"([^"]+)"', data):
        add(item[2], _text(item[1]))
    result = [Link(url, borrowed[url] if url in borrowed and BLANK.fullmatch(title) else title) for url, title in found.items()]
    return [_with_period(link, page, spots.get(link.url)) for link in result]


def _with_period(link: Link, page: str, start: int | None) -> Link:
    """Релиз без периода в подписи («Пресс-релиз»): период берётся из ближайшего заголовка выше на странице."""
    if start is None or kind_of(link) != "release" or NAMED.search(f"{link.title} {Path(unquote(urlsplit(link.url).path)).name}"):
        return link
    named = list(PERIOD.finditer(_text(re.sub(r"^[^<]*>", "", page[max(0, start - BEFORE):start]))))
    return Link(link.url, f"{link.title} ({named[-1][0]})") if named else link


def kind_of(link: Link) -> str | None:
    """ifrs — отчётность группы по МСФО в рублях; databook — официальные таблицы Excel; release — пресс-релиз о результатах."""
    path = unquote(urlsplit(link.url).path)
    suffix, text = Path(path).suffix.lower(), f"{link.title} {Path(path).name}".lower().replace("ё", "е")
    text = re.sub("[\u2010-\u2015]", "-", text)   # «пресс‑релиз» бывает с неразрывным дефисом
    if re.search(r"\bras\b|_ras_|рсбу|rsbu|\busd\b|_usd|в долларах|xbrl|производствен", text):
        return None
    if suffix == ".xlsx":
        return "databook" if re.search(r"(?<!esg_)databook|финансов\w+ и операционн|операционн\w+ и финансов|summary ?financials", text) else None
    if re.search(r"презентац|presentation|\bppt\b|md&a|(?<![a-z0-9])mda(?![a-z])|транскрипт|transcr|расшифровк|обзор|брошюр", text):
        return None
    if suffix == ".pdf" and re.search(r"консолидированн\w+ .{0,60}отчетност|отчетност\w+ в (?:российских )?рублях|ifrs|мсфо", text) and not re.search(r"пресс-релиз|объявляет", text):
        return None if re.search(r"\(англ|[-_]eng?(?:[-_.]|$)", text) else "ifrs"   # рядом лежит русская версия
    if suffix in (".pdf", "", ".html", ".php") and re.search(
            r"пресс-?релиз|press.?release|финансов\w+ результат|\bpr\b.*(?:20\d\d|fy)|\dq20\d\d|20\d\d_q\d", text):
        return "release"
    return None


def read_page(url: str, hosts: list[str]) -> list[Link]:
    raw = download(url, [*hosts, urlsplit(url).hostname], MAX_PAGE)
    found = links(raw.decode("utf-8", "replace"), url)
    if not found:
        raise SourceError("на странице нет ссылок: изменилась вёрстка или показана заглушка")
    return found

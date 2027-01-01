"""Открывается ли страница с отчётами — до того, как добавлять компанию. С серверов GitHub открывается не то же самое, что с домашнего компьютера.

Запуск:  .venv/bin/python -m agent.tools.reach https://… [ещё …]      на GitHub — workflow «Доступность сайтов»
Страницы одного сайта — по очереди, разные сайты — одновременно. Самый свежий отчёт пробно скачивается. Защита сайтов не обходится: закрыто — так и написано.
Ничего не сохраняется и не отправляется.
"""

import re
import sys
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlsplit

from agent.sources.ir_pages import MAX_FILE, MAX_PAGE, Link, SourceError, download, kind_of, links

SHOWN = 2      # сколько ссылок назвать: длинную заметку GitHub обрезает
AT_ONCE = 8    # сколько сайтов проверять одновременно
IN_NOTE = 8    # сколько сайтов в одной заметке
ABOUT = r"мсфо|ifrs|отч[её]тност|финансов\w+ результат|financial.?(?:statement|result|report)"   # на что посмотреть, если отчёты не узнаны


def _year(link: Link) -> int:
    """Самый поздний год в подписи и имени файла."""
    return max(map(int, re.findall(r"20[12]\d", unquote(f"{link.title} {urlsplit(link.url).path.rsplit('/', 1)[-1]}"))), default=0)


def _names(found: list[Link]) -> str:
    return "; ".join(f"{link.title.strip()[:70]} — {unquote(urlsplit(link.url).path)[-60:]}" for link in found[:SHOWN])


def _file(link: Link) -> str:
    """Скачивается ли отчёт: страница бывает открыта, а файлы — нет."""
    try:
        content = download(link.url, [urlsplit(link.url).hostname or ""], MAX_FILE)
    except (SourceError, ValueError) as error:
        return f"файл не скачался ({error})"
    return f"файл скачался, {len(content) // 1024} КБ" if content.startswith(b"%PDF") else "вместо файла пришла страница"


def look(url: str) -> str:
    """Одна строка о странице: сколько ссылок, какие отчёты на ней видны и скачивается ли самый свежий."""
    host = urlsplit(url).hostname or url
    try:
        content = download(url, [host], MAX_PAGE)
    except (SourceError, ValueError) as error:
        return f"{host}: не открылась ({error})"
    if content.startswith((b"%PDF", b"PK")):   # дали адрес самого файла
        return f"{host}: файл скачался, {len(content) // 1024} КБ: {unquote(urlsplit(url).path)[-60:]}"
    page = content.decode("utf-8", "replace")
    found = links(page, url)
    if not found:   # заглушка или проверка посетителя: по заголовку видно, что это
        title = re.search(r"(?s)<title[^>]*>(.*?)</title>", page)
        return f"{host}: вместо страницы пришла заглушка без ссылок ({len(page)} знаков{', «' + title[1].strip()[:60] + '»' if title else ''})"
    reports = sorted((link for link in found if kind_of(link) == "ifrs"), key=_year, reverse=True)   # при равных годах — порядок страницы
    line = f"{host}: открылась, ссылок {len(found)}, отчётов МСФО {len(reports)}"
    if reports:
        return f"{line}, {_file(reports[0])}: {_names(reports)}"
    similar = sorted((link for link in found if re.search(ABOUT, unquote(f"{link.title} {link.url}"), re.I)), key=_year, reverse=True)
    return line + (f"; похожие ссылки: {_names(similar)}" if similar else "")


def main(argv: list[str]) -> int:
    sites: dict[str, list[str]] = {}
    for url in argv:
        sites.setdefault(urlsplit(url).hostname or url, []).append(url)
    told = []
    with ThreadPoolExecutor(AT_ONCE) as pool:
        for lines in pool.map(lambda urls: [look(url) for url in urls], sites.values()):
            told += lines
            print(*lines, sep="\n", flush=True)
    for start in range(0, len(told), IN_NOTE):   # заметка видна в итогах прогона на GitHub; больше десяти за шаг он не показывает
        print("::notice::" + "%0A".join(line.replace("%", "%25") for line in told[start:start + IN_NOTE]), flush=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))

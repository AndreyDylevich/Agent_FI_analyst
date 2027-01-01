"""Открывается ли страница с отчётами — до того, как добавлять компанию. С серверов GitHub открывается не то же самое, что с домашнего компьютера.

Запуск:  .venv/bin/python -m agent.tools.reach https://… [ещё …]      на GitHub — workflow «Доступность сайтов»
Одна страница — один обычный запрос, по очереди. Защита сайтов не обходится: закрыто — так и написано. Ничего не сохраняется и не отправляется.
"""

import sys
from urllib.parse import urlsplit

from agent.sources.ir_pages import MAX_PAGE, SourceError, download, kind_of, links

SHOWN = 4   # сколько найденных отчётов назвать


def look(url: str) -> str:
    """Одна строка о странице: сколько ссылок и какие отчёты на ней видны."""
    host = urlsplit(url).hostname or url
    try:
        page = download(url, [host], MAX_PAGE).decode("utf-8", "replace")
    except (SourceError, ValueError) as error:
        return f"{host}: не открылась ({error})"
    found = links(page, url)
    reports = [link for link in found if kind_of(link) == "ifrs"]
    names = "; ".join(f"{link.title.strip()[:70]} — {urlsplit(link.url).path[-60:]}" for link in reports[:SHOWN])
    return f"{host}: открылась, ссылок {len(found)}, отчётов МСФО {len(reports)}" + (f": {names}" if names else "")


def main(argv: list[str]) -> int:
    for url in argv:
        print(f"::notice::{look(url)}", flush=True)   # так строка видна в итогах прогона на GitHub
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))

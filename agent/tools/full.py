"""Полный отчёт по компании: PDF для чтения и Excel с исходными цифрами и формулами.

Запуск:  .venv/bin/python -m agent.tools.full ТИКЕР [папка]
Данные — из базы, цена акций — с Мосбиржи на момент запуска, операционные показатели — из свежего релиза, если он вышел.
В Telegram ничего не отправляется: это делает команда боту.
"""

import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from agent import config, db
from agent.extract import operating
from agent.extract.llm import GigaChatProvider
from agent.report import dossier, full_report, workbook
from agent.report.names import NAMES


@dataclass(frozen=True)
class Made:
    pdf: Path
    xlsx: Path
    period: str   # «9 месяцев 2026»
    note: str     # что пошло не так, например биржа не ответила


def news_from_company(conn: sqlite3.Connection, ticker: str) -> None:
    """Абоненты, тонны, магазины из последнего релиза. Не получилось — отчёт выйдет с тем, что уже есть в базе."""
    industries = config.industries()
    ready, company = dossier.engine_for(conn, ticker, industries), config.companies()[ticker]
    if ready is None:
        return
    try:
        operating.refresh(conn, ready[0].company_id, company, industries[company["industry"]["id"]]["metrics"], ready[1], GigaChatProvider)
    except Exception as error:   # дополнение не должно мешать отчёту
        print(f"  операционные данные: {type(error).__name__}", flush=True)


def make(conn: sqlite3.Connection, ticker: str, folder: Path) -> Made:
    news_from_company(conn, ticker)
    d = dossier.collect(conn, ticker)
    name = f"{ticker}_{d.period.kind}{d.period.end.year}"   # латиницей: русские имена файлов Telegram иногда портит
    pdf = full_report.build(d, folder / f"{name}_report.pdf")
    xlsx = folder / f"{name}_data.xlsx"
    for formula in workbook.build(d, xlsx):
        print(f"  Excel: формула не подтверждена, вставлено число: {formula}", flush=True)
    return Made(pdf, xlsx, f"{NAMES[d.period.kind]} {d.period.end.year}", d.quote_note)


def main(argv: list[str]) -> int:
    folder = Path(argv[1] if len(argv) > 1 else ".")
    folder.mkdir(parents=True, exist_ok=True)
    made = make(db.init_db(), argv[0].upper(), folder)
    print(f"{made.pdf}\n{made.xlsx}" + (f"\n{made.note}" if made.note else ""))
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1:]))

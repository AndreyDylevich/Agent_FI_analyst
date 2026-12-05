"""Подготовить кандидаты раскрытий и пустое решение для опубликованной годовой пары выручки."""

import argparse
import json
import sqlite3
from pathlib import Path

from agent.extract.comparability_inventory import prepare
from agent.extract.pdf_text import read_pdf


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--pdf',type=Path,required=True)
    parser.add_argument('--ticker',required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args(argv)
    if not args.db.is_file() or not args.pdf.is_file():parser.error('Нужны существующие БД и оригинальный PDF')
    if args.output.exists():parser.error('Нужен новый каталог, история не перезаписывается')
    conn=sqlite3.connect(f'{args.db.resolve().as_uri()}?mode=ro',uri=True);conn.row_factory=sqlite3.Row
    try:report=prepare(conn,read_pdf(args.pdf),args.ticker)
    finally:conn.close()
    args.output.mkdir(parents=True)
    (args.output/'candidates.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    (args.output/'review-draft.json').write_text(json.dumps(report['draft'],ensure_ascii=False,indent=2)+'\n')
    print('Подготовлены кандидаты раскрытий; решение о сопоставимости не принято',flush=True)
    return 0


if __name__=='__main__':raise SystemExit(main())

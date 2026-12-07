"""Подготовить кандидаты раскрытий и пустое решение для опубликованной годовой пары выручки."""

import argparse
import json
import sqlite3
from pathlib import Path

from agent.extract.comparability_inventory import prepare
from agent.extract.pdf_text import read_pdf
from agent.extract.ocr_transcript import apply_reviewed_ocr_punctuation


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--pdf',type=Path,required=True)
    parser.add_argument('--ticker',required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--ocr',action='store_true')
    parser.add_argument('--ocr-dpi',type=int,choices=[320,400],default=320)
    parser.add_argument('--max-ocr-pages',type=int,default=200)
    parser.add_argument('--ocr-review',type=Path,help='Явный внешний журнал просмотра OCR, не допуск сопоставимости')
    args=parser.parse_args(argv)
    if not args.db.is_file() or not args.pdf.is_file():parser.error('Нужны существующие БД и оригинальный PDF')
    if args.output.exists():parser.error('Нужен новый каталог, история не перезаписывается')
    if args.ocr_review and not args.ocr:parser.error('Журнал OCR требует --ocr')
    conn=sqlite3.connect(f'{args.db.resolve().as_uri()}?mode=ro',uri=True);conn.row_factory=sqlite3.Row
    try:
        pdf=read_pdf(args.pdf,use_ocr=args.ocr,max_ocr_pages=args.max_ocr_pages,ocr_dpi=args.ocr_dpi)
        if args.ocr_review:
            journal=json.loads(args.ocr_review.read_text())
            if [d.get('pdf_sha256') for d in journal.get('documents',[])]!=[pdf.sha256]:
                raise ValueError('Нужен один явный журнал именно этого PDF')
            pdf=apply_reviewed_ocr_punctuation(pdf,journal)
        report=prepare(conn,pdf,args.ticker)
    finally:conn.close()
    args.output.mkdir(parents=True)
    (args.output/'candidates.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    (args.output/'review-draft.json').write_text(json.dumps(report['draft'],ensure_ascii=False,indent=2)+'\n')
    print('Подготовлены кандидаты раскрытий; решение о сопоставимости не принято',flush=True)
    return 0


if __name__=='__main__':raise SystemExit(main())

"""Record an explicit complete total-equity-bridge decision after separate source accuracy review."""
import argparse,json
from pathlib import Path
from agent import db
from agent.extract import equity_admission,rollforward_ocr
from agent.extract.pdf_text import read_pdf


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--pdf',type=Path,required=True)
    parser.add_argument('--ocr-snapshot',type=Path)
    parser.add_argument('--review',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args(argv)
    if args.db.resolve()==db.DB_PATH.resolve() or not args.db.is_file():parser.error('Use an existing isolated validation database')
    if args.output.exists():parser.error('Review output is immutable')
    import sqlite3
    conn=sqlite3.connect(args.db);conn.row_factory=sqlite3.Row;conn.execute('PRAGMA foreign_keys=ON')
    result={'ok':False,'source_values_modified':False,'source_statuses_modified':False,'comparability_approved':False}
    try:
        pdf=read_pdf(args.pdf,use_ocr=False)
        if args.ocr_snapshot:pdf=rollforward_ocr.from_file(pdf,args.ocr_snapshot)
        review=json.loads(args.review.read_text())
        with conn:decision=equity_admission.apply_review(conn,pdf,review)
        result.update(ok=True,decision=decision)
    except Exception as error:result['error']=f'{type(error).__name__}: {error}'
    finally:conn.close()
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open('x') as stream:json.dump(result,stream,ensure_ascii=False,indent=2);stream.write('\n')
    return 0 if result['ok'] else 1


if __name__=='__main__':raise SystemExit(main())

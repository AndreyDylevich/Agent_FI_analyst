"""Явный финансовый допуск выбранных определений движения и аудит годовых мостов без API."""
import argparse,json,sqlite3
from pathlib import Path
from agent import db
from agent.extract.pdf_text import read_pdf
from agent.extract.ocr_source_review import apply_native_source_review,apply_ocr_source_review
from agent.extract.rollforward_review import audit_rollforwards


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    for key in ('db','pdf','reference','review','output'):parser.add_argument('--'+key,type=Path,required=True)
    args=parser.parse_args(argv)
    if args.db.resolve()==db.DB_PATH.resolve() or args.db.exists() and db.DB_PATH.exists() and args.db.samefile(db.DB_PATH):parser.error('Нужна отдельная проверочная БД')
    if not args.db.is_file():parser.error('Исходная проверочная БД отсутствует')
    if args.output.exists():parser.error('Нужно новое имя протокола')
    result={'ok':False,'model_requests':0,'messages_sent':0,'source_numbers_modified':False,'comparability_approved':False,'financial_audit_complete':False,'stage4_complete':False}
    conn=None
    try:
        pdf=read_pdf(args.pdf,use_ocr=False);reference=json.loads(args.reference.read_text());review=json.loads(args.review.read_text())
        if review.get('version') not in (6,7,8,9,10):raise ValueError('Нужно явное решение о составе и определениях движения версии 6/7/8/9/10')
        conn=sqlite3.connect(args.db);conn.row_factory=sqlite3.Row;conn.execute('PRAGMA foreign_keys=ON')
        if review['version'] in (7,8):
            from agent.extract.rollforward_import import document_source_text
            docs=conn.execute('SELECT d.id FROM documents d JOIN companies c ON c.id=d.company_id WHERE d.sha256=? AND c.ticker=?',(pdf.sha256,review['ticker'])).fetchall()
            if len(docs)!=1:raise ValueError('Нет единственного выпуска OCR')
            pdf=document_source_text(conn,pdf,docs[0]['id'])
        with conn:
            accepted=(apply_ocr_source_review if review['version'] in (7,8) else apply_native_source_review)(conn,pdf,reference,review)
            audit=audit_rollforwards(conn,pdf,review['ticker'])
        result.update(ok=True,review=accepted,audit=audit)
    except Exception as error:result['error']=f'{type(error).__name__}: {error}'
    finally:
        if conn is not None:conn.close()
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open('x') as stream:stream.write(json.dumps(result,ensure_ascii=False,indent=2,default=str)+'\n')
    print('Определения движения '+('приняты отдельным решением' if result['ok'] else 'требуют проверки')+'; полные годовые сверки сохранены отдельно',flush=True)
    return 0 if result['ok'] else 1


if __name__=='__main__':raise SystemExit(main())

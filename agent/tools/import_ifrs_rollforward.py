"""Импорт кандидатов движения долга/аренды или аудит покрытия без SQLite, без API."""

import argparse
import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path

from agent import config, db
from agent.classify import classify_document
from agent.extract.rollforward_import import load_bundle, proposal_coverage, replay_bundle, store_rollforward_mapping,source_text
from agent.extract.pdf_text import read_pdf
from agent.metrics.engine import Period
from agent.sources.files import MAX_PDF_BYTES, checked_url
from agent.tools.backfill_ifrs import MANIFEST


def main(argv=None):
    companies = {c['ticker']: c for c in config.load('watchlist')['companies']}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ticker', choices=sorted(companies), required=True)
    parser.add_argument('--year', type=int, required=True)
    parser.add_argument('--topic', choices=['debt','leases','financing'], required=True)
    parser.add_argument('--source', type=Path, required=True, help='Каталог с mapping/, source_revalidation/ и pdf/')
    parser.add_argument('--pdf', type=Path, help='Проверенный оригинал, если он хранится отдельно')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--db', type=Path)
    mode.add_argument('--audit-only', action='store_true', help='Проверить PDF и покрытие без открытия SQLite')
    parser.add_argument('--output', type=Path, required=True, help='Новое имя JSON-протокола')
    args = parser.parse_args(argv)
    if args.output.exists(): parser.error('Протокол уже существует; нужно новое имя')
    if args.db is not None and (args.db.resolve() == db.DB_PATH.resolve()
            or args.db.exists() and db.DB_PATH.exists() and args.db.samefile(db.DB_PATH)):
        parser.error('Для импорта нужна отдельная проверочная БД')
    result = {'ok': False, 'ticker': args.ticker, 'model_requests': 0, 'messages_sent': 0,
              'financial_statuses_promoted': False, 'financial_audit_complete': False, 'comparability_approved': False,
              'audit_only': args.audit_only}
    conn = None
    try:
        entries = [e for e in json.loads(MANIFEST.read_text())['documents']
                   if e['ticker'] == args.ticker and e['expected_year'] == args.year]
        if len(entries) != 1: raise ValueError('Нужен единственный закреплённый источник года')
        entry = entries[0]; company = companies[args.ticker]; expected = entry['pdf_sha256']
        allowed = next(p['allowed_hosts'] for p in company['ir_pages'] if p['url'] == entry['source_page'])
        checked_url(entry['source_url'], set(allowed))
        path = args.pdf or args.source / 'pdf' / f'{expected}.pdf'
        if path.stat().st_size > MAX_PDF_BYTES or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError('PDF не соответствует закреплённому SHA256/размеру')
        pdf = read_pdf(path, use_ocr=False)
        period = Period(date(args.year, 1, 1), date(args.year, 12, 31), 'FY')
        bundle = load_bundle(args.source, ticker=args.ticker, period=period,
            entity_token=company.get('document_identity_token', company['legal_name']), source_url=entry['source_url'],topic=args.topic)
        pdf=source_text(pdf,bundle)
        title = classify_document(entry['discovery_hint'], pdf.pages[0].text, recognition='pdf_first_page')
        if (pdf.sha256 != expected or title.doc_type != 'ifrs' or title.standard != 'IFRS'
                or title.period_type != 'FY' or title.period_end != f'{args.year}-12-31'
                or title.needs_review or title.basis != 'pdf_first_page'):
            raise ValueError('Версия PDF, тип и год не подтверждены оригиналом')
        # Все входы проверяются до создания/открытия БД и без клиента модели.
        verified = replay_bundle(pdf, bundle)
        coverage = proposal_coverage(bundle)
        imported = None
        if args.db is not None and args.db.exists():
            conn = sqlite3.connect(args.db); conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys=ON')
            version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if not version or version['value'] != db.SCHEMA_VERSION:
                raise ValueError('Для импорта нужна текущая схема SQLite')
        elif args.db is not None: conn = db.init_db(args.db)
        if conn is not None:
            with conn:
                imported = store_rollforward_mapping(conn, pdf, bundle, name=company.get('name', company['legal_name']), local_path=str(path))
        result.update(ok=imported is None or not imported['conflicts'],
            **({'import_result': imported} if imported is not None else {}), pdf_sha256=pdf.sha256,
            source_url=entry['source_url'], candidate_facts=len(verified.facts),
            protocol_kind='rollforward_inventory_mapping', original_status='не_проверено',
            coverage=coverage, pdf_revalidated=True,
            limitation=('Аудит покрытия не открывает SQLite; доля канонических позиций не означает готовность этапа 4.'
                if args.audit_only else 'Импорт сохраняет кандидатов и происхождение; финансовый допуск и расчёты выполняются отдельно.'))
    except Exception as error:
        result['error'] = f'{type(error).__name__}: {error}'
    finally:
        if conn is not None: conn.close()
    if args.db is not None and args.db.is_file(): result['database_sha256'] = hashlib.sha256(args.db.read_bytes()).hexdigest()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x') as stream: stream.write(json.dumps(result, ensure_ascii=False, indent=2, default=str) + '\n')
    print(f"{args.ticker}: {'аудит' if args.audit_only else 'импорт'} {'проверен' if result['ok'] else 'требует проверки'}; "
          'финансовые статусы не повышены, API модели не использован', flush=True)
    return 0 if result['ok'] else 1


if __name__ == '__main__': raise SystemExit(main())

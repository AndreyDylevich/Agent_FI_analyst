"""Сопоставление проверенной описи движения долга/аренды с общими статьями, без импорта и повышения статусов."""

import argparse
import hashlib
import json
import shutil
from datetime import date
from pathlib import Path

from agent import config
from agent.classify import classify_document
from agent.extract.rollforward_inventory import run_rollforward_inventory
from agent.extract.rollforward_mapping import run_mapping
from agent.extract.llm import GigaChatProvider, ProviderError
from agent.extract.pdf_text import read_pdf
from agent.metrics.engine import Period
from agent.sources.files import MAX_PDF_BYTES, checked_url
from agent.tools.backfill_ifrs import MANIFEST


class NoProvider:
    def extract(self, *args): raise ProviderError('API модели отключён для cached-only')


def main(argv=None):
    companies = {c['ticker']: c for c in config.load('watchlist')['companies']}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ticker', choices=sorted(companies), required=True)
    parser.add_argument('--year', type=int, required=True)
    parser.add_argument('--topic', choices=['debt', 'leases', 'financing'], required=True)
    parser.add_argument('--inventory', type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--pdf', type=Path)
    source.add_argument('--archive', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--cached-only', action='store_true')
    parser.add_argument('--reuse-from', type=Path)
    parser.add_argument('--mapping-version',type=int,choices=[1,2,3,4,5,6,7,8])
    args = parser.parse_args(argv)
    if args.output.exists() and any(args.output.iterdir()): parser.error('Нужен новый каталог сопоставления')
    if args.cached_only and not args.reuse_from: parser.error('cached-only требует reuse-from классификации')
    args.output.mkdir(parents=True, exist_ok=True)
    result = {'ok': False, 'ticker': args.ticker, 'canonical_values_promoted': False,
              'financial_audit_complete': False, 'comparability_approved': False, 'messages_sent': 0}
    try:
        entries = [e for e in json.loads(MANIFEST.read_text())['documents']
                   if e['ticker'] == args.ticker and e['expected_year'] == args.year]
        if len(entries) != 1: raise ValueError('Нужен единственный закреплённый источник года')
        entry = entries[0]; company = companies[args.ticker]; expected = entry['pdf_sha256']
        allowed = next(p['allowed_hosts'] for p in company['ir_pages'] if p['url'] == entry['source_page'])
        checked_url(entry['source_url'], set(allowed))
        original = args.pdf or args.archive / 'pdf' / f'{expected}.pdf'
        if original.stat().st_size > MAX_PDF_BYTES or hashlib.sha256(original.read_bytes()).hexdigest() != expected:
            raise ValueError('PDF не соответствует закреплённому SHA256/размеру')
        path = args.output / 'pdf' / f'{expected}.pdf'; path.parent.mkdir()
        shutil.copyfile(original, path)
        pdf = read_pdf(path, use_ocr=False)
        if pdf.sha256 != expected: raise ValueError('SHA256 прочитанного PDF отличается от закреплённого')
        inventory_report=json.loads((args.inventory/'rollforward_inventory_check.json').read_text())
        if inventory_report.get('source_text'):
            from agent.extract.rollforward_ocr import from_file
            pdf=from_file(pdf,args.inventory/'pages.json')
        title = classify_document(entry['discovery_hint'], pdf.pages[0].text, recognition='pdf_first_page')
        if (title.doc_type != 'ifrs' or title.standard != 'IFRS' or title.period_type != 'FY'
                or title.period_end != f'{args.year}-12-31' or title.needs_review or title.basis != 'pdf_first_page'):
            raise ValueError('Тип и год не подтверждены оригинальным титулом')
        period = Period(date(args.year, 1, 1), date(args.year, 12, 31), 'FY')
        token = company.get('document_identity_token', company['legal_name'])
        source_output = args.output / 'source_revalidation'
        inventory = run_rollforward_inventory(pdf, NoProvider(), ticker=args.ticker, entity_token=token,
            period=period, topic=args.topic, output=source_output, reuse_from=args.inventory, cached_only=True)
        if not inventory['ok']: raise ValueError('Исходная опись не прошла повторную проверку по PDF')
        options = {'pdf': pdf, 'period': period, 'entity_token': token, 'output': args.output / 'mapping',
                   'ticker': args.ticker, 'topic': args.topic, 'reuse_from': args.reuse_from, 'cached_only': args.cached_only,'mapping_version':args.mapping_version}
        if args.cached_only: result = run_mapping(source_output, NoProvider(), **options)
        else:
            with GigaChatProvider.from_env() as provider: result = run_mapping(source_output, provider, **options)
        result['source_url'] = entry['source_url']
        result['source_revalidation_sha256'] = hashlib.sha256((source_output / 'rollforward_inventory_check.json').read_bytes()).hexdigest()
    except Exception as error:
        result['error'] = f'{type(error).__name__}: {error}'
    (args.output / 'rollforward_mapping_source_check.json').write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str) + '\n')
    print(f"{args.ticker}: сопоставление {'проверено' if result['ok'] else 'требует проверки'}; "
          'кандидаты сохраняют не_проверено и не импортированы в SQLite', flush=True)
    return 0 if result['ok'] else 1


if __name__ == '__main__': raise SystemExit(main())

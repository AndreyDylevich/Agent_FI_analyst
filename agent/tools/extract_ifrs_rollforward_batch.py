"""Последовательная общая опись/типизация выбранных native-таблиц без SQLite."""
import argparse
import hashlib
import json
from datetime import date
from pathlib import Path
import subprocess
import sys

from agent import config
from agent.extract.schemas import _unique_object
from agent.extract.pdf_text import read_pdf
from agent.extract import rollforward_inventory
from agent.metrics.engine import Period
from agent.sources.files import MAX_PDF_BYTES
from agent.tools.backfill_ifrs import MANIFEST


def selected_cases(content, ticker):
    if len(content) > 2048:
        raise ValueError('Слишком большой список выбранных окон')
    cases = json.loads(content, object_pairs_hook=_unique_object)
    if not isinstance(cases, list) or not 1 <= len(cases) <= 6:
        raise ValueError('Нужно от одного до шести явно выбранных окон')
    sources = json.loads(MANIFEST.read_text())['documents']
    seen = set()
    for case in cases:
        if (not isinstance(case, dict) or set(case) != {'year', 'topic'}
                or type(case['year']) is not int or case['topic'] not in ('debt', 'leases', 'financing')):
            raise ValueError('Окно требует целый год и тему debt/leases/financing')
        identity = case['year'], case['topic']
        if identity in seen:
            raise ValueError('Повтор выбранного окна')
        seen.add(identity)
        if len([s for s in sources if s['ticker'] == ticker and s['expected_year'] == case['year']]) != 1:
            raise ValueError('Для каждого года нужен единственный закреплённый источник')
    return cases


def verified_saved_sources(archive, ticker, cases):
    """Все источники проверяются до первого нового вызова классификатора."""
    companies = {c['ticker']: c for c in config.load('watchlist')['companies']}
    company = companies[ticker]
    sources = json.loads(MANIFEST.read_text())['documents']
    result = {}
    for case in cases:
        year, topic = case['year'], case['topic']
        source = next(s for s in sources if s['ticker'] == ticker and s['expected_year'] == year)
        root = archive / str(year) / topic / 'rollforward_inventory'
        pdf_path = root / 'pdf' / (source['pdf_sha256'] + '.pdf')
        if not root.resolve().is_relative_to(archive.resolve()) or not pdf_path.resolve().is_relative_to(archive.resolve()):
            raise ValueError('Источник выходит за пределы архива')
        if (pdf_path.stat().st_size > MAX_PDF_BYTES
                or hashlib.sha256(pdf_path.read_bytes()).hexdigest() != source['pdf_sha256']):
            raise ValueError('Оригинальный PDF не соответствует закреплённому SHA256')
        pdf = read_pdf(pdf_path, use_ocr=False)
        inventory = rollforward_inventory.verify_saved_report(root / 'inventory', pdf, ticker=ticker,
            entity_token=company.get('document_identity_token', company['legal_name']),
            period=Period(date(year, 1, 1), date(year, 12, 31), 'FY'), topic=topic)
        if inventory.get('source_text'):
            raise ValueError('Этот пакет принимает только неизменённые native-описи')
        result[year, topic] = root
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ticker', choices=[c['ticker'] for c in config.load('watchlist')['companies']], required=True)
    parser.add_argument('--cases', required=True, help='JSON-массив объектов year/topic; максимум шесть')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--archive', type=Path)
    source.add_argument('--inventory-archive', type=Path,
                        help='Каталог <year>/<topic>/rollforward_inventory с исходными описями/PDF')
    parser.add_argument('--mapping-passes', type=int, choices=[1, 2, 3], default=1)
    parser.add_argument('--mapping-version',type=int,choices=[6,7,8])
    parser.add_argument('--inventory-version',type=int,choices=[7,8])
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        cases = selected_cases(args.cases, args.ticker)
    except (ValueError, TypeError) as error:
        parser.error(str(error))
    if args.mapping_version==8 and (any(c['topic']!='financing' for c in cases) or not args.inventory_archive and args.inventory_version!=8):
        parser.error('Типизация v8 требует тему financing и опись v8')
    if args.mapping_passes > 1 and args.inventory_archive is None and not (args.inventory_version==8 and args.mapping_version==8):
        parser.error('Повторная классификация требует проверяемые сохранённые описи')
    if len(cases) * args.mapping_passes > 12:
        parser.error('Пакет ограничен двенадцатью заданиями классификации')
    if args.output.exists() and (not args.output.is_dir() or any(args.output.iterdir())):
        parser.error('Нужен новый пустой каталог пакета')
    try:
        saved = verified_saved_sources(args.inventory_archive, args.ticker, cases) if args.inventory_archive else {}
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.error(str(error))
    if args.mapping_version==8 and saved:
        for root in saved.values():
            inventory=json.loads((root/'inventory/rollforward_inventory_check.json').read_text())
            if inventory['version']!=8 or any(t.get('matrix_row_binding_version')!=3 for t in inventory['tables']):parser.error('Архив не содержит многострочные матрицы v8')
    args.output.mkdir(parents=True, exist_ok=True)
    report = {'ok': False, 'complete': False, 'ticker': args.ticker, 'cases': [],
              'mode': 'sequential_general_native_inventory_mapping', 'mapping_passes':args.mapping_passes, 'source_numbers_modified': False,
              'financial_statuses_promoted': False, 'comparability_approved': False, 'stage4_complete': False}
    if args.inventory_archive:
        report.update(mode='sequential_general_native_mapping_from_verified_inventory',
                      source_model_calls=0, mapping_passes=args.mapping_passes)
    if args.mapping_version is not None: report['requested_mapping_version']=args.mapping_version
    target = args.output / 'rollforward_batch_check.json'

    def save():
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')

    save()
    for case in cases:
        root = args.output / str(case['year']) / case['topic']
        inventory = saved.get((case['year'], case['topic']), root / 'rollforward_inventory')
        common = ['--ticker', args.ticker, '--year', str(case['year']), '--topic', case['topic']]
        command = [sys.executable, '-m', 'agent.tools.check_ifrs_rollforward', *common,
                   '--output', str(inventory), *(['--inventory-version',str(args.inventory_version)] if args.inventory_version is not None else [])]
        if args.archive is not None:
            command += ['--archive', str(args.archive)]
        source_code = 0 if args.inventory_archive else subprocess.run(command, check=False).returncode
        mapping_code = None
        passes = []
        if source_code == 0:
            for number in range(1, args.mapping_passes + 1):
                mapping = root / ('rollforward_mapping' if number == 1 else f'rollforward_mapping_pass{number}')
                code = subprocess.run([sys.executable, '-m', 'agent.tools.map_ifrs_rollforward',
                    *common, '--inventory', str(inventory / 'inventory'), '--archive', str(inventory),
                    '--output', str(mapping), *(['--mapping-version',str(args.mapping_version)] if args.mapping_version is not None else [])], check=False).returncode
                if number == 1:
                    mapping_code = code
                passes.append({'pass': number, 'returncode': code, 'folder': str(mapping.relative_to(args.output))})
        report['cases'].append({**case, 'source_returncode': source_code, 'mapping_returncode': mapping_code,
                                'ok': source_code == 0 and all(p['returncode'] == 0 for p in passes),
                                'folder': str(root.relative_to(args.output)), 'mapping_passes': passes,
                                'source_reused': bool(args.inventory_archive)})
        save()
    report.update(complete=True, ok=all(c['ok'] for c in report['cases']))
    save()
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

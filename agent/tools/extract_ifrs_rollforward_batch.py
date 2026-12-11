"""Последовательная общая опись/типизация выбранных native-таблиц без SQLite."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from agent import config
from agent.extract.schemas import _unique_object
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
                or type(case['year']) is not int or case['topic'] not in ('debt', 'leases')):
            raise ValueError('Окно требует целый год и тему debt/leases')
        identity = case['year'], case['topic']
        if identity in seen:
            raise ValueError('Повтор выбранного окна')
        seen.add(identity)
        if len([s for s in sources if s['ticker'] == ticker and s['expected_year'] == case['year']]) != 1:
            raise ValueError('Для каждого года нужен единственный закреплённый источник')
    return cases


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ticker', choices=[c['ticker'] for c in config.load('watchlist')['companies']], required=True)
    parser.add_argument('--cases', required=True, help='JSON-массив объектов year/topic; максимум шесть')
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        cases = selected_cases(args.cases, args.ticker)
    except (ValueError, TypeError) as error:
        parser.error(str(error))
    if args.output.exists() and (not args.output.is_dir() or any(args.output.iterdir())):
        parser.error('Нужен новый пустой каталог пакета')
    args.output.mkdir(parents=True, exist_ok=True)
    report = {'ok': False, 'complete': False, 'ticker': args.ticker, 'cases': [],
              'mode': 'sequential_general_native_inventory_mapping', 'source_numbers_modified': False,
              'financial_statuses_promoted': False, 'comparability_approved': False, 'stage4_complete': False}
    target = args.output / 'rollforward_batch_check.json'

    def save():
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')

    save()
    for case in cases:
        root = args.output / str(case['year']) / case['topic']
        inventory = root / 'rollforward_inventory'
        mapping = root / 'rollforward_mapping'
        common = ['--ticker', args.ticker, '--year', str(case['year']), '--topic', case['topic']]
        command = [sys.executable, '-m', 'agent.tools.check_ifrs_rollforward', *common,
                   '--output', str(inventory)]
        if args.archive is not None:
            command += ['--archive', str(args.archive)]
        source_code = subprocess.run(command, check=False).returncode
        mapping_code = None
        if source_code == 0:
            mapping_code = subprocess.run([sys.executable, '-m', 'agent.tools.map_ifrs_rollforward',
                *common, '--inventory', str(inventory / 'inventory'), '--archive', str(inventory),
                '--output', str(mapping)], check=False).returncode
        report['cases'].append({**case, 'source_returncode': source_code, 'mapping_returncode': mapping_code,
                                'ok': source_code == 0 and mapping_code == 0,
                                'folder': str(root.relative_to(args.output))})
        save()
    report.update(complete=True, ok=all(c['ok'] for c in report['cases']))
    save()
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

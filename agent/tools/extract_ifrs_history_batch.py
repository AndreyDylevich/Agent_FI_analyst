"""Последовательное извлечение годовых балансов без параллельных запросов GigaChat."""

import argparse
import json
import sqlite3
from pathlib import Path
from requests import RequestException

from agent import config, db
from agent.tools.backfill_ifrs import MANIFEST
from agent.tools.extract_ifrs_history import main as extract_one


def run_batch(entries, output: Path, database: Path, *, archive: Path | None = None, runner=extract_one,
              forms_profile: str = 'balance', prepare_text_only: bool = False, reference_mode: bool = False):
    if database.resolve()==db.DB_PATH.resolve():raise ValueError('Нужна отдельная проверочная БД истории')
    if forms_profile not in ('balance','income_cash','balance_financing','interest_notes','lease_notes','debt_notes','ebitda_notes'):raise ValueError('Неизвестный профиль исторических форм')
    if output.exists() and any(output.iterdir()):raise ValueError('Нужен новый/пустой каталог истории')
    output.mkdir(parents=True,exist_ok=True)
    jobs=[]
    for entry in entries:
        folder=output/f"{entry['ticker']}_{entry['expected_year']}"
        command=['--ticker',entry['ticker'],'--year',str(entry['expected_year']),
                 '--db',str(database),'--output',str(folder)]
        if archive:command.extend(['--archive',str(archive)])
        if forms_profile!='balance':command.extend(['--forms-profile',forms_profile])
        if prepare_text_only:command.append('--prepare-text-only')
        if reference_mode:command.append('--reference-mode')
        command.extend(['--ocr','--max-ocr-pages','20' if forms_profile=='income_cash' else '12'])
        try:
            code=runner(command)
            result=json.loads((folder/'history_extraction_check.json').read_text())
            jobs.append({'ticker':entry['ticker'],'year':entry['expected_year'],'exit_code':code,**result})
        except (ValueError,TypeError,KeyError,OSError,RuntimeError,RequestException) as error:
            jobs.append({'ticker':entry['ticker'],'year':entry['expected_year'],'exit_code':1,
                         'error':type(error).__name__ if isinstance(error,RequestException) else f'{type(error).__name__}: {error}'})
        # Сохраняем промежуточный прогресс, даже если следующий запрос завершится по таймауту.
        (output/'jobs.json').write_text(json.dumps(jobs,ensure_ascii=False,indent=2)+'\n')
    statuses={};count=0
    if database.is_file():
        conn=sqlite3.connect(f'{database.resolve().as_uri()}?mode=ro',uri=True)
        try:
            statuses=dict(conn.execute('SELECT check_status,count(*) FROM source_values GROUP BY check_status'))
            count=sum(statuses.values())
        finally:conn.close()
    report={'jobs':jobs,'source_values_count':count,'stored_statuses':statuses,
            'jobs_succeeded':sum(job['exit_code']==0 for job in jobs),
            'ok':bool(jobs) and count>0 and all(job['exit_code']==0 for job in jobs),
            'financial_history_validated':False,'comparability_approved':False,'messages_sent':0,
            'forms_profile':forms_profile,'text_preparation_only':prepare_text_only,
            'extraction_mode':'reference' if reference_mode else 'general',
            'text_preparation_ok':bool(jobs) and prepare_text_only and all(j.get('text_preparation_ok') and j['exit_code']==0 for j in jobs),
            'limitation':'Только явно выбранные исходные статьи/формы. Извлечение, подготовка текста и отдельные тождества не означают независимой приёмки всех форм, полноты истории или сопоставимости.'}
    (output/'history_batch_check.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    return report


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    tickers=[company['ticker'] for company in config.load('watchlist')['companies']]
    parser.add_argument('--ticker',choices=tickers,action='append')
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--from-year',type=int)
    parser.add_argument('--through-year',type=int)
    parser.add_argument('--archive',type=Path)
    parser.add_argument('--forms-profile',choices=['balance','income_cash','balance_financing','interest_notes','lease_notes','debt_notes','ebitda_notes'],default='balance')
    parser.add_argument('--prepare-text-only',action='store_true')
    parser.add_argument('--reference-mode',action='store_true')
    parser.add_argument('--years',help='Явно выбранные годы через запятую из закреплённого манифеста')
    args=parser.parse_args(argv)
    if args.db.resolve()==db.DB_PATH.resolve():parser.error('Нужна отдельная проверочная БД истории')
    years=None
    if args.years:
        try:years={int(s.strip()) for s in args.years.split(',')}
        except ValueError:parser.error('Нужны целые годы через запятую')
        if not years:parser.error('Нужен непустой список лет')
    available=[entry for entry in json.loads(MANIFEST.read_text())['documents']
               if not args.ticker or entry['ticker'] in args.ticker]
    last=args.through_year if args.through_year is not None else max((e['expected_year'] for e in available),default=0)
    first=args.from_year if args.from_year is not None else last-4
    if first>last:parser.error('Некорректный диапазон лет')
    if years and not years<={e['expected_year'] for e in available}:
        parser.error('Не все выбранные годы есть в манифесте компании')
    entries=[entry for entry in available if
             (entry['expected_year'] in years if years is not None else first<=entry['expected_year']<=last)]
    report=run_batch(entries,args.output,args.db,archive=args.archive,forms_profile=args.forms_profile,
                     prepare_text_only=args.prepare_text_only,reference_mode=args.reference_mode)
    return 0 if (report['text_preparation_ok'] if args.prepare_text_only else report['ok']) else 1


if __name__=='__main__':raise SystemExit(main())

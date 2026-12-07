"""Один запуск: PDF → первичные формы → Python → HTML/JSON с источниками и пропусками.

Новый каталог содержит копию PDF, отдельную SQLite и протоколы первичных форм/примечаний.
--from-db читает существующие результаты без записи; PDF всё равно обязателен для сверки.
"""

import argparse
import hashlib
import json
import shutil
import sqlite3
from dataclasses import asdict
from datetime import date
from html import escape
from pathlib import Path

from agent import config
from agent.extract.llm import CA_PATH
from agent.extract.pdf_text import read_pdf
from agent.extract.ocr_transcript import apply_reviewed_ocr_punctuation
from agent.metrics.engine import Period
from agent.metrics.registry import REGISTRY
from agent.report.full_report import DEFAULT_METRICS, build_report, write_report
from agent.sources.files import checked_url
from agent.tools.extract_ifrs import main as extract
from agent.tools.extract_ifrs_history import INCOME_CASH_ITEMS,EBITDA_NOTE_ITEMS


def _ebitda_available(database,pdf,ticker,period):
    if not database.is_file():return False
    conn=sqlite3.connect(f'{database.resolve().as_uri()}?mode=ro',uri=True)
    conn.row_factory=sqlite3.Row
    try:
        report=build_report(conn,pdf,ticker=ticker,period=period,metric_ids=['ebitda'])
        return report['metrics'][0]['calculation']['value'] is not None
    except (ValueError,sqlite3.Error):
        return False
    finally:conn.close()


def main(argv=None) -> int:
    companies = {c['ticker']: c for c in config.load('watchlist')['companies']}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pdf', type=Path)
    parser.add_argument('--ticker', choices=sorted(companies), required=True)
    parser.add_argument('--year', type=int, required=True)
    parser.add_argument('--period', choices=['FY', 'Q1', 'H1', '9M'], default='FY')
    parser.add_argument('--source-url', help='URL исходного PDF на разрешённом IR-сайте компании')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--from-db', type=Path, help='Только отчёт из существующей БД, без записи в неё')
    parser.add_argument('--reuse-from', type=Path, action='append')
    parser.add_argument('--cached-only', action='store_true')
    parser.add_argument('--ocr', action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument('--ocr-dpi',type=int,choices=[320,400],default=320)
    parser.add_argument('--max-ocr-pages',type=int,default=200,
                        help='Лимит OCR всего выпуска, включая примечания (по умолчанию до 200 страниц)')
    parser.add_argument('--ocr-review',type=Path,help='Явный внешний журнал визуальной правки OCR; не финансовая приёмка')
    parser.add_argument('--certificate', type=Path, default=CA_PATH)
    parser.add_argument('--metric', choices=sorted(REGISTRY), action='append')
    parser.add_argument('--forms', choices=['balance', 'income_cash','ebitda_notes'], nargs='+',
                        help='По умолчанию первичные формы и, если нужны входы EBITDA, примечания')
    args = parser.parse_args(argv)
    if not args.pdf.is_file():
        parser.error('Исходный PDF не найден')
    if not 2 <= args.year <= 9999:
        parser.error('Год должен быть от 2 до 9999')
    if args.from_db and (args.reuse_from or args.cached_only):
        parser.error('--from-db не смешивается с параметрами извлечения')
    if args.from_db and not args.from_db.is_file():
        parser.error('БД исходных извлечений не найдена')
    if not args.from_db and not args.source_url:
        parser.error('Для извлечения требуется --source-url')
    if args.cached_only and not args.reuse_from:
        parser.error('--cached-only требует --reuse-from')
    if args.output.exists() and (not args.output.is_dir() or any(args.output.iterdir())):
        parser.error('Каталог вывода должен быть новым/пустым')
    company = companies[args.ticker]
    if args.source_url:
        hosts = {host for page in company['ir_pages'] for host in page.get('allowed_hosts', [])}
        try:
            args.source_url = checked_url(args.source_url, hosts)
        except ValueError as error:
            parser.error(str(error))
    month, day = {'FY': (12, 31), 'Q1': (3, 31), 'H1': (6, 30), '9M': (9, 30)}[args.period]
    period = Period(date(args.year, 1, 1), date(args.year, month, day), args.period)
    args.output.mkdir(parents=True, exist_ok=True)
    database = args.from_db or args.output / 'analysis.db'
    summary = {'ok': False, 'ticker': args.ticker, 'stages': [], 'messages_sent': 0,
               'mode': 'from_db' if args.from_db else 'general', 'cached_only': args.cached_only}
    try:
        digest = hashlib.sha256(args.pdf.read_bytes()).hexdigest()
        pdf_copy = args.output / 'pdf' / f'{digest}.pdf'
        pdf_copy.parent.mkdir()
        shutil.copyfile(args.pdf, pdf_copy)
        # Один неизменяемый текст используется всеми этапами и итоговым отчётом.
        prepared_pdf=read_pdf(pdf_copy,use_ocr=args.ocr,max_ocr_pages=args.max_ocr_pages,ocr_dpi=args.ocr_dpi)
        if args.ocr:
            (args.output/'ocr_original_pages.json').write_text(json.dumps(asdict(prepared_pdf),ensure_ascii=False,indent=2)+'\n')
        if args.ocr_review:
            if not args.ocr:raise ValueError('Журнал OCR требует включённого распознавания')
            review=json.loads(args.ocr_review.read_text())
            if len(review.get('documents',[]))!=1 or review['documents'][0].get('pdf_sha256')!=digest:
                raise ValueError('Нужен один явный журнал именно этого PDF')
            prepared_pdf=apply_reviewed_ocr_punctuation(prepared_pdf,review)
            if prepared_pdf.processing['visual_ocr_punctuation']['unavailable_pages']:
                raise ValueError('Страницы визуальной правки OCR не прочитаны')
            (args.output/'ocr_review.json').write_text(json.dumps(review,ensure_ascii=False,indent=2)+'\n')
            (args.output/'ocr_reviewed_pages.json').write_text(json.dumps(asdict(prepared_pdf),ensure_ascii=False,indent=2)+'\n')
        if not args.from_db:
            balance = sorted(key for key, item in config.extraction_items().items()
                             if 'balance' in config.source_forms(item))
            plans = [('balance', ['balance'], balance),
                     ('income_cash', ['income', 'cash_flow'], INCOME_CASH_ITEMS),
                     ('ebitda_notes',['segments','operating_expenses'],EBITDA_NOTE_ITEMS)]
            for name, sections, items in plans:
                if name not in (args.forms or ['balance','income_cash','ebitda_notes']):
                    continue
                if name=='ebitda_notes' and args.forms is None:
                    if _ebitda_available(database,prepared_pdf,args.ticker,period):
                        summary['stages'].append({'name':name,'ok':True,'skipped':True,
                                                  'reason':'Входы EBITDA уже получены из исходных форм'})
                        continue
                print(f'{args.ticker}: {name}…', flush=True)
                stage = args.output / name
                (stage / 'pdf').mkdir(parents=True)
                shutil.copyfile(pdf_copy, stage / 'pdf' / pdf_copy.name)
                command = [str(pdf_copy), '--ticker', args.ticker, '--year', str(args.year),
                           '--period', args.period, '--source-url', args.source_url,
                           '--db', str(database), '--output', str(stage / 'extraction'),
                           '--certificate', str(args.certificate), '--sections', *sections,
                           '--ocr' if args.ocr else '--no-ocr']
                command.extend(['--ocr-dpi',str(args.ocr_dpi),'--max-ocr-pages',str(args.max_ocr_pages)])
                for item in items:
                    command.extend(['--item', item])
                for root in args.reuse_from or []:
                    command.extend(['--reuse-from', str(root)])
                if args.cached_only:
                    command.append('--cached-only')
                # Сбой одной формы не отменяет другую; оба протокола остаются доступны.
                try:
                    code = extract(command,prepared_pdf=prepared_pdf)
                    protocol = json.loads((stage / 'extraction' / 'extraction_check.json').read_text())
                    summary['stages'].append({'name': name, 'ok': code == 0,
                                              'facts_count': len(protocol.get('facts', [])),
                                              'error': protocol.get('error'),
                                              'protocol': f'{name}/extraction/extraction_check.json'})
                except Exception as error:
                    summary['stages'].append({'name': name, 'ok': False,
                                              'error': f'{type(error).__name__}: {error}'})
        if not database.is_file():
            raise ValueError('Нет сохранённых извлечений для расчёта; подробности в run.json')
        pdf = prepared_pdf
        conn = sqlite3.connect(f'{database.resolve().as_uri()}?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        try:
            report = build_report(conn, pdf, ticker=args.ticker, period=period,
                                  metric_ids=args.metric or DEFAULT_METRICS)
        finally:
            conn.close()
        report['extraction_stages'] = summary['stages']
        write_report(report, args.output, pdf_href=f'pdf/{pdf_copy.name}')
        summary.update(ok=all(stage['ok'] for stage in summary['stages']),
                       report='report.html', metrics=report['summary'], source_values=len(report['sources']))
    except Exception as error:
        summary['error'] = f'{type(error).__name__}: {error}'
        (args.output / 'report.html').write_text(
            '<!doctype html><html lang="ru"><meta charset="utf-8"><title>Отчёт не сформирован</title>'
            '<h1>Отчёт не сформирован</h1><p>' + escape(summary['error']) +
            '</p><p><a href="run.json">Причины и протоколы извлечения</a></p></html>', encoding='utf-8')
    (args.output / 'run.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f"{args.ticker}: {args.output / 'report.html'}; {summary.get('metrics', summary.get('error'))}", flush=True)
    return 0 if summary['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

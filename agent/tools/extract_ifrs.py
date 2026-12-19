"""Извлечение МСФО в явно указанную БД. Без Telegram, расписания и изменения watchlist."""

import argparse
import hashlib
import json
from contextlib import nullcontext
from dataclasses import asdict
from datetime import date
from pathlib import Path

from agent import config, db
from agent.extract.llm import CA_PATH, GigaChatProvider, ProviderError
from agent.extract.pdf_text import HEADINGS, PDFText, read_pdf
from agent.extract.ocr_transcript import apply_reviewed_ocr_punctuation
from agent.extract.pipeline import extract_pdf
from agent.checks.reviewed_tables import CATALOG, compile_reviewed_tables
from agent.extract.store import store_extraction
from agent.metrics.data import load_facts, queried_observations, extraction_gaps, gap_reasons
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import REGISTRY
from agent.sources.files import checked_url


class CachedOnlyProvider:
    def extract(self, *_args):
        raise ProviderError('cached-only: нет подходящего проверяемого ответа; сетевой запрос к модели запрещён')


def main(argv: list[str] | None = None, *, prepared_pdf: PDFText | None = None) -> int:
    """Первый путь PDF → LLM → проверки → SQLite → только проверенные входы расчётов."""
    companies = {c['ticker']: c for c in config.load('watchlist')['companies']}
    items = config.line_items()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pdf', type=Path)
    parser.add_argument('--ticker', choices=sorted(companies), required=True)
    parser.add_argument('--source-url', required=True)
    parser.add_argument('--year', type=int, required=True)
    parser.add_argument('--period', choices=['FY','Q1','H1','9M'], required=True)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='Новый каталог ответов и протокола')
    parser.add_argument('--certificate', type=Path, default=CA_PATH)
    parser.add_argument('--sections', choices=list(HEADINGS), nargs='+')
    parser.add_argument('--source-scope-version',type=int,choices=[1],help='Отдельный контроль основного комплекта; старые протоколы не меняются')
    parser.add_argument('--note-scope-version',type=int,choices=[6,8],help='Версия общих границ и тем нумерованных примечаний')
    parser.add_argument('--source-coverage-version',type=int,choices=[5,6],help='Версия контроля охвата и распределения прибыли')
    parser.add_argument('--equity-scope-version',type=int,choices=[2,3,5],help='Явные колонки владельцев и роли датированных блоков капитала')
    parser.add_argument('--equity-composition-version',type=int,choices=[1,2,3,4],help='Общий денежный состав капитала; требует equity scope v5')
    parser.add_argument('--equity-model-view-version',type=int,choices=[1,2])
    parser.add_argument('--item', choices=sorted(items), action='append')
    parser.add_argument('--metric', choices=sorted(REGISTRY), action='append')
    parser.add_argument('--ocr', action=argparse.BooleanOptionalAction,default=True,help='OCR только для страниц без читаемого текста')
    parser.add_argument('--max-ocr-pages', type=int, default=20)
    parser.add_argument('--ocr-dpi',type=int,choices=[320,400],default=320)
    parser.add_argument('--reuse-from',type=Path,action='append',help='Артефакт прежнего прогона с pdf/ и extraction/; ответы проверяются заново')
    parser.add_argument('--reviewed-tables',action='store_true',help='Только отдельно просмотренная структура точного PDF/периода')
    parser.add_argument('--reviewed-catalog',type=Path,help='Отдельный просмотренный каталог точных PDF/периодов; суммы не задаются этим файлом')
    parser.add_argument('--reference-mode',action='store_true',help='Диагностика эталонов: разрешить схемы и OCR-правки конкретных PDF')
    parser.add_argument('--compact-contract',action=argparse.BooleanOptionalAction,default=True,help='ИИ возвращает значения по фиксированным ключам статья/дата')
    parser.add_argument('--cached-only',action='store_true',help='Повторная проверка только сохранённых ответов, без ключа/API модели')
    args = parser.parse_args(argv)
    if args.equity_model_view_version is not None and (args.equity_model_view_version,args.equity_composition_version) not in ((1,3),(2,4)):parser.error('Source-cell view1 requires composition3; view2 requires composition4')
    reference_mode=args.reference_mode or args.reviewed_tables or args.reviewed_catalog is not None
    if args.equity_composition_version is not None and (args.equity_scope_version!=5 or reference_mode):
        parser.error('Денежный состав требует общего извлечения с --equity-scope-version 5')
    if args.equity_scope_version is not None and (reference_mode or args.source_scope_version!=1 or not args.compact_contract):
        parser.error('Капитал v2 требует общего компактного извлечения с --source-scope-version 1')
    if args.source_coverage_version==6 and (reference_mode or args.source_scope_version!=1):parser.error('Охват 6 требует общего извлечения с --source-scope-version 1')
    if reference_mode and (args.source_scope_version is not None or args.note_scope_version==8):
        parser.error('Новые области источника/примечаний применяются только к общему извлечению')
    if args.cached_only and not args.reuse_from:
        parser.error('--cached-only требует --reuse-from')
    if args.output.exists() and any(args.output.iterdir()):
        parser.error('Каталог вывода должен быть новым/пустым: история ответов не перезаписывается')
    args.output.mkdir(parents=True, exist_ok=True)
    company = companies[args.ticker]
    hosts = {h for page in company['ir_pages'] for h in page.get('allowed_hosts', [])}
    source_url = checked_url(args.source_url, hosts)
    month, day = {'FY': (12,31), 'Q1': (3,31), 'H1': (6,30), '9M': (9,30)}[args.period]
    period = Period(date(args.year,1,1), date(args.year,month,day), args.period)
    entity_token = company.get('document_identity_token', company['legal_name'])
    if args.item:
        items = {key: items[key] for key in args.item}
    elif not reference_mode:
        items = (config.extraction_items(equity_composition=args.equity_composition_version) if args.equity_composition_version is not None else config.extraction_items())
    report = {'ok': False, 'ticker': args.ticker, 'financial_audit_complete': False, 'messages_sent': 0,
              'cached_only':args.cached_only,'extraction_mode':'reference' if reference_mode else 'general'}
    original_ocr = None
    try:
        if prepared_pdf is not None:
            if (prepared_pdf.sha256!=hashlib.sha256(args.pdf.read_bytes()).hexdigest()
                    or prepared_pdf.processing.get('ocr_requested')!=args.ocr
                    or args.ocr and any(prepared_pdf.processing.get('ocr',{}).get(k)!=v
                                       for k,v in (('dpi',args.ocr_dpi),('max_pages',args.max_ocr_pages)))):
                raise ValueError('Подготовленный текст не соответствует PDF или параметрам OCR')
            text=prepared_pdf
        else:
            text = read_pdf(args.pdf, use_ocr=args.ocr, max_ocr_pages=args.max_ocr_pages,ocr_dpi=args.ocr_dpi)
        if args.ocr:
            original_ocr = asdict(text)
            if reference_mode:
                text = apply_reviewed_ocr_punctuation(text)
        report.update(pdf_sha256=text.sha256,text_processing=text.processing,pdf_warnings=text.warnings)
        if args.reviewed_tables and args.reviewed_catalog:
            raise ValueError('Выберите один просмотренный каталог')
        reviewed_catalog=json.loads((args.reviewed_catalog or CATALOG).read_text()) if (args.reviewed_tables or args.reviewed_catalog) else None
        if reviewed_catalog is not None and compile_reviewed_tables(text,period,reviewed_catalog) is None:
            raise ValueError('Нет просмотренной структуры точной версии PDF/периода')
        manager=nullcontext(CachedOnlyProvider()) if args.cached_only else GigaChatProvider.from_env(args.certificate)
        with manager as provider:
            options = {'sections': tuple(args.sections)} if args.sections else {}
            if args.reuse_from:options['reuse_from']=tuple(args.reuse_from)
            if args.cached_only:options['cached_only']=True
            if args.compact_contract:options['compact']=True
            if reviewed_catalog is not None:options['reviewed_catalog']=reviewed_catalog
            if reference_mode:options['reference_mode']=True
            if args.source_scope_version is not None:options['source_scope_version']=args.source_scope_version
            if args.note_scope_version is not None:options['note_scope_version']=args.note_scope_version
            if args.source_coverage_version is not None:options['source_coverage_version']=args.source_coverage_version
            if args.equity_scope_version is not None:options['equity_scope_version']=args.equity_scope_version
            if args.equity_composition_version is not None:options['equity_composition_version']=args.equity_composition_version
            if args.equity_model_view_version is not None:options['equity_model_view_version']=args.equity_model_view_version
            run = extract_pdf(text, provider, ticker=args.ticker, entity_token=entity_token, period=period,
                              line_items=items, output=args.output, **options)
        report.update(pdf_sha256=run.pdf_sha256, text_processing=run.text_processing, batches=run.batches, contexts=run.contexts,
                      facts=[asdict(f) for f in run.facts], checks=[asdict(c) for c in run.checks],
                      statuses=run.statuses, warnings=run.warnings,
                      requested_observations_count=run.requested_observations_count,
                      missing_observations=run.missing_observations,
                      all_requested_observations_present=not run.missing_observations)
        report['reviewed_disclosure_gaps'] = run.reviewed_disclosure_gaps
        report['rejected_observations'] = [row for batch in run.batches
                                           for row in batch.get('rejected_observations',[])]
        conn = db.init_db(args.db)
        try:
            with conn:
                imported = store_extraction(conn, run, ticker=args.ticker, name=company['name'],
                                            source_url=source_url, period=period, local_path=str(args.pdf))
                facts = load_facts(conn, company_id=imported['company_id'], standard='IFRS', scope='group',
                                   segment_name=None, line_items=config.line_items())
                # Строгий допуск сохраняет непроверенные строки как блокировки, не удаляет их.
                document_ids = {fact.document_id for fact in facts if fact.document_id is not None}
                engine = Engine(facts, company_id=imported['company_id'], standard='IFRS', scope='group',
                                industry_id=company['industry']['id'], industries=config.industries(),
                                require_comparability=True, require_verified=True,
                                queried_observations=queried_observations(conn, document_ids),
                                unavailable_observations=gap_reasons(extraction_gaps(conn, document_ids)))
                calculations = []
                for metric in args.metric or ['current_ratio', 'net_debt', 'revenue_yoy', 'fcf_simple']:
                    result = engine.calculate(metric, period)
                    saved_id = engine.save(conn, result)
                    calculations.append({**asdict(result.result), 'status': result.result.status.value, 'saved_id': saved_id})
                report.update(import_result=imported, metrics=calculations)
            report['ok'] = not imported['conflicts'] and 'расхождение' not in run.statuses
        finally:
            conn.close()
    except Exception as error:
        report['error'] = f'{type(error).__name__}: {error}'
        # Ошибка до возврата ExtractionRun не означает, что модель не вызывалась.
        # Сохраняем журнал попыток в сводке, не превращая частичные ответы в факты/успех.
        attempts_path=args.output/'attempts.json'
        if attempts_path.is_file():
            try:
                if attempts_path.stat().st_size>2000000:raise ValueError('Журнал попыток превышает лимит')
                attempts=json.loads(attempts_path.read_text())
                if not isinstance(attempts,list) or not all(isinstance(row,dict) for row in attempts):
                    raise ValueError('Некорректная структура журнала попыток')
                report.update(batches=attempts,attempt_journal_preserved_on_error=True,
                    provider_attempts_count=sum(not row.get('reused_from') for row in attempts) if not args.cached_only else 0,
                    reused_attempts_count=sum(bool(row.get('reused_from')) for row in attempts),
                    rejected_observations=[v for row in attempts for v in row.get('rejected_observations',[])])
            except (OSError,ValueError):report['attempt_journal_unreadable']=True
    if original_ocr is not None:
        name='ocr_reviewed_pages.json' if original_ocr.get('processing',{}).get('visual_ocr_punctuation') else 'ocr_original_pages.json'
        (args.output/name).write_text(json.dumps(original_ocr,ensure_ascii=False,indent=2)+'\n')
    (args.output/'extraction_check.json').write_text(json.dumps(report, ensure_ascii=False, default=str, indent=2)+'\n', encoding='utf-8')
    print(f"{args.ticker}: {'извлечение выполнено' if report['ok'] else 'требуется проверка'}; "
          f"строк: {len(report.get('facts', []))}; протокол сохранён", flush=True)
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

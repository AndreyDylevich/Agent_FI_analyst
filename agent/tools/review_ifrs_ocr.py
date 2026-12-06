"""Оформить визуальную приёмку OCR-баланса в отдельной БД и пересчитать выбранные показатели."""

import argparse
import json
import sqlite3
from datetime import date
from pathlib import Path

from agent import config, db
from agent.extract.ocr_review import apply_ocr_balance_review, reference_sha256
from agent.extract.ocr_source_review import apply_ocr_source_review
from agent.extract.pdf_text import read_pdf, PDFText, Page
from agent.extract.restatements import original_status
from agent.metrics.data import load_facts, queried_observations, extraction_gaps, gap_reasons
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import REGISTRY


def recalculate_reviewed(conn: sqlite3.Connection, review: dict, metric_ids: list[str], *, companies=None,
                         include_comparative: bool = False) -> list[dict]:
    """Создаёт новые результаты в строгом режиме; прежние, включая блокированные, сохраняются."""
    metrics = sorted(set(metric_ids))
    if not metrics or any(metric not in REGISTRY for metric in metrics):
        raise ValueError('Нужен непустой список известных показателей для пересчёта')
    saved_review = conn.execute('SELECT value FROM meta WHERE key=?',
                                (f"{'ifrs_source_review' if review['review']['version'] in (3,4) else 'ifrs_ocr_review'}:{review['review_sha256']}",)).fetchone()
    if not saved_review or json.loads(saved_review['value']) != review:
        raise ValueError('Нет неизменённого журнала ручной приёмки OCR')
    for change in review['changes']:
        row = conn.execute('SELECT * FROM source_values WHERE id=?', (change['source_id'],)).fetchone()
        if (not row or row['check_status'] != 'проверено_вручную' or row['superseded_by'] is not None
                or row['value'] != change['value'] or row['value_norm'] != change['value_norm']
                or row['unit'] != change['unit']):
            raise ValueError('Проверенный источник изменился или получил расхождение после приёмки')
        original_status(conn, row)
        location = json.loads(row['location'])
        if location['extraction_sha256'] != change['extraction_sha256'] or location['page'] != change['page']:
            raise ValueError('Привязка проверенной строки к исходному протоколу изменилась')
    # Новые источники/статусы требуют нового расчёта; прежние результаты не перезаписываются.
    snapshot = [dict(row) for row in conn.execute('SELECT * FROM source_values_current WHERE company_id=? ORDER BY id',
                                                 (review['company_id'],))]
    # Старый режим удалял непроверенные строки: необязательный вход мог стать «не раскрыт».
    # Его сохранённые результаты не переиспользуются после перехода к строгой политике.
    requested = queried_observations(conn, {row['document_id'] for row in snapshot if row['document_id'] is not None})
    unavailable = gap_reasons(extraction_gaps(conn, {row['document_id'] for row in snapshot if row['document_id'] is not None}))
    graph_versions={}
    def visit(metric):
        if metric not in REGISTRY or metric in graph_versions:return
        definition=REGISTRY[metric];graph_versions[metric]=definition.version
        for name in (*definition.inputs,*definition.optional_inputs):
            visit(definition.input_items.get(name,name))
        for fallback in definition.input_fallbacks.values():visit(fallback)
    for metric in metrics:visit(metric)
    calculation_basis = {'metrics': {metric: REGISTRY[metric].version for metric in metrics}, 'sources': snapshot,
                         'metric_graph_versions':graph_versions,
                         'verification_policy_version': 4,
                         'queried_observations': sorted((item,str(start),str(end)) for item,start,end in requested),
                         'unavailable_observations': sorted((item,str(start),str(end),reason)
                                                            for (item,start,end),reason in unavailable.items())}
    from agent.extract.comparability_review import comparability_for_sources
    calculation_basis['comparability']=comparability_for_sources(conn,{row['id'] for row in snapshot})
    period = Period(date.fromisoformat(review['period_start']), date.fromisoformat(review['period_end']), review['period_type'])
    periods = (period, period.shift_years(-1)) if include_comparative else (period,)
    if include_comparative:
        calculation_basis['periods'] = [{'start': str(p.start), 'end': str(p.end), 'kind': p.kind} for p in periods]
    key = f"{'ifrs_source_calculations' if review['review']['version'] in (3,4) else 'ifrs_ocr_calculations'}:{review['review_sha256']}:{reference_sha256(calculation_basis)}"
    previous = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    if previous:
        return json.loads(previous['value'])
    companies = companies or {company['ticker']: company for company in config.load('watchlist')['companies']}
    company = companies[review['review']['ticker']]
    facts = load_facts(conn, company_id=review['company_id'], standard='IFRS', scope='group',
                       segment_name=None, line_items=config.line_items())
    engine = Engine(facts,
                    company_id=review['company_id'], standard='IFRS', scope='group',
                    industry_id=company['industry']['id'], industries=config.industries(),
                    require_comparability=True, require_verified=True, queried_observations=requested,
                    unavailable_observations=unavailable)
    result = []
    for window in periods:
        for metric in metrics:
            calculated = engine.calculate(metric, window)
            saved_id = engine.save(conn, calculated)
            result.append({'metric_id': metric, 'period_end': str(window.end), 'saved_id': saved_id,
                           'status': calculated.result.status.value,
                           'value': str(calculated.result.value) if calculated.result.value is not None else None,
                           'explanation': calculated.result.explanation})
    conn.execute('INSERT INTO meta(key,value) VALUES (?,?)', (key, json.dumps(result, ensure_ascii=False, sort_keys=True)))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--pdf', type=Path, required=True)
    parser.add_argument('--reference', type=Path, required=True)
    parser.add_argument('--review', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--metric', choices=sorted(REGISTRY), action='append', required=True)
    parser.add_argument('--prepared-pages',type=Path,help='Для решения v2: сохранённые OCR-страницы точного выпуска; проверяются по просмотренной структуре')
    args = parser.parse_args(argv)
    if args.db.resolve() == db.DB_PATH.resolve():
        parser.error('Для приёмки OCR нужна отдельная проверочная БД')
    if not args.db.is_file():
        parser.error('БД источников не существует')
    if args.output.exists():
        parser.error('Протокол уже существует; история не перезаписывается')
    report = {'ok': False, 'messages_sent': 0, 'comparability_approved': False, 'financial_audit_complete': False}
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    try:
        pdf = read_pdf(args.pdf)
        reference = json.loads(args.reference.read_text())
        decision = json.loads(args.review.read_text())
        if decision.get('version') in (2,5):
            if not args.prepared_pages:
                raise ValueError('Для многоформенной приёмки нужны исходные OCR-страницы')
            saved=json.loads(args.prepared_pages.read_text())
            if saved['sha256'] != pdf.sha256:
                raise ValueError('Сохранённые страницы относятся к другому PDF')
            pdf=PDFText(saved['sha256'],tuple(Page(**p) for p in saved['pages']),
                        tuple(saved.get('warnings',[])),saved.get('processing',{}))
        with conn:
            procedure=apply_ocr_source_review if decision.get('version') in (2,5) else apply_ocr_balance_review
            review = procedure(conn, pdf, reference, decision)
            metrics = recalculate_reviewed(conn, review, args.metric)
        report.update(ok=True, review=review, recalculated=metrics)
    except Exception as error:
        report['error'] = f'{type(error).__name__}: {error}'
    finally:
        conn.close()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print('OCR-баланс: ' + ('визуальная приёмка оформлена' if report['ok'] else 'требуется проверка'), flush=True)
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

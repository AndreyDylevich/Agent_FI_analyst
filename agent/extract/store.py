"""Сохранение МСФО группы с историей ответов, цитатами и блокировкой противоречащих источников."""

import hashlib
import json
import sqlite3
from dataclasses import asdict
from decimal import Decimal

from agent.extract.pipeline import ExtractionRun, PROMPT_VERSION
from agent.extract.schemas import VERSION
from agent.metrics.engine import Period


def store_extraction(conn: sqlite3.Connection, run: ExtractionRun, *, ticker: str, name: str,
                     source_url: str, period: Period, local_path: str,
                     scope: str = 'group', segment_name: str | None = None,
                     cash_mapping_provenance: dict | None = None,
                     rollforward_mapping_provenance: dict | None = None) -> dict:
    """Транзакция у вызывающего. Разные ответы не перезаписывают историю и не создают рестейтмент."""
    if len(run.facts) != len(run.statuses):
        raise ValueError('Количество исходных значений и статусов проверки различается')
    if scope not in ('group','segment') or (scope == 'group' and segment_name is not None
            or scope == 'segment' and (not isinstance(segment_name,str) or not segment_name.strip())):
        raise ValueError('Групповой итог и именованный сегмент требуют отдельного охвата')
    origin = {}
    if cash_mapping_provenance is not None and rollforward_mapping_provenance is not None:
        raise ValueError("Нельзя смешивать два типа происхождения")
    if cash_mapping_provenance is not None:
        from agent.extract.cash_import import KIND, VERSION as IMPORT_VERSION, import_fingerprint, verify_envelope
        report, _, _, _ = verify_envelope(cash_mapping_provenance)
        if (scope != 'group' or segment_name is not None or any(s != 'не_проверено' for s in run.statuses)
                or run.checks or run.pdf_sha256 != cash_mapping_provenance['pdf_sha256']
                or cash_mapping_provenance['ticker'] != ticker
                or cash_mapping_provenance['source_url'] != source_url
                or cash_mapping_provenance['period'] != {'start': str(period.start), 'end': str(period.end), 'kind': period.kind}
                or json.dumps([asdict(f) for f in run.facts], sort_keys=True, default=str) !=
                   json.dumps([c['fact'] for c in report['candidate_facts']], sort_keys=True, default=str)):
            raise ValueError('Импорт типизации не соответствует исходным фактам или пытается повысить статусы')
        origin = {'protocol_kind': KIND, 'cash_mapping_import_version': IMPORT_VERSION,
                  'cash_mapping_import_fingerprint': import_fingerprint(cash_mapping_provenance),
                  'cash_mapping_provenance': cash_mapping_provenance}
    if rollforward_mapping_provenance is not None:
        from agent.extract.rollforward_import import KIND, VERSION as IMPORT_VERSION, import_fingerprint, verify_envelope
        report, _, _, _ = verify_envelope(rollforward_mapping_provenance)
        if (scope != 'group' or segment_name is not None or any(s != 'не_проверено' for s in run.statuses)
                or run.checks or run.pdf_sha256 != rollforward_mapping_provenance['pdf_sha256']
                or rollforward_mapping_provenance['ticker'] != ticker
                or rollforward_mapping_provenance['source_url'] != source_url
                or rollforward_mapping_provenance['period'] != {'start': str(period.start), 'end': str(period.end), 'kind': period.kind}
                or json.dumps([asdict(f) for f in run.facts], sort_keys=True, default=str) !=
                   json.dumps([c['fact'] for c in report['candidate_facts']], sort_keys=True, default=str)):
            raise ValueError('Импорт движения не соответствует фактам или пытается повысить статусы')
        origin = {'protocol_kind': KIND, 'rollforward_mapping_import_version': rollforward_mapping_provenance['version'],
                  'rollforward_mapping_import_fingerprint': import_fingerprint(rollforward_mapping_provenance),
                  'rollforward_mapping_provenance': rollforward_mapping_provenance}
    conn.execute('INSERT OR IGNORE INTO companies (ticker,name) VALUES (?,?)', (ticker, name))
    company_id = conn.execute('SELECT id FROM companies WHERE ticker=?', (ticker,)).fetchone()['id']
    row = conn.execute('SELECT * FROM documents WHERE url=? AND sha256=?', (source_url, run.pdf_sha256)).fetchone()
    if row and row['company_id'] != company_id:
        raise ValueError('Документ уже связан с другой компанией')
    if row:
        document_id = row['id']
    else:
        cursor = conn.execute('INSERT INTO documents (company_id,url,sha256,title,doc_type,standard,period_start,'
                              'period_end,period_type,status,source,local_path) '
                              "VALUES (?,?,?,?,'ifrs','IFRS',?,?,?,'downloaded','ir_page',?)",
                              (company_id, source_url, run.pdf_sha256, name+' МСФО '+period.kind,
                               str(period.start), str(period.end), period.kind, local_path))
        document_id = cursor.lastrowid
    from agent.extract import source_scope
    prompt_version=source_scope.PROMPT_VERSION if 'source_presentation_scope' in run.text_processing else PROMPT_VERSION
    payload = {'schema_version': VERSION, 'prompt_version': None if origin else prompt_version, **asdict(run),
               'data_scope':scope, 'segment_name':segment_name, **origin}
    source_scope.verify_saved_run(payload)
    from agent.extract import income_attribution
    income_attribution.verify_saved_run(payload)
    from agent.extract import equity_coverage
    equity_coverage.verify_saved_run(payload)
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(serialized.encode()).hexdigest()
    key = f'ifrs_extraction:{document_id}:{digest}'
    existing = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    if existing:
        return {'company_id': company_id, 'document_id': document_id, 'inserted': 0, 'conflicts': [], 'run_sha256': digest}
    conflicts = []
    for index, (fact, check_status) in enumerate(zip(run.facts, run.statuses)):
        from agent.extract.import_protocols import stock_period_binding
        binding=stock_period_binding(asdict(fact),payload)
        stored_kind=binding['stored_period_type'] if binding else fact.period_type
        previous = conn.execute("SELECT * FROM source_values_current WHERE company_id=? AND item_id=? "
                                "AND standard='IFRS' AND scope=? AND segment_name IS ? AND currency='RUB' "
                                'AND period_start IS ? AND period_end=? AND cash_flow_section IS ?',
                                (company_id, fact.item_id, scope, segment_name, str(fact.start) if fact.start else None,
                                 str(fact.end), fact.cash_flow_section)).fetchall()
        disagreement = [r for r in previous if r['value_norm'] is None or Decimal(r['value_norm']) != fact.normalized]
        if disagreement:
            check_status = 'расхождение'
            ids = [r['id'] for r in previous]
            conn.executemany("UPDATE source_values SET check_status='расхождение' WHERE id=?", [(i,) for i in ids])
            conflicts.append({'item_id': fact.item_id, 'period_end': str(fact.end), 'previous_source_ids': ids})
        location = json.dumps({'page': fact.evidence.page, 'quote': fact.evidence.quote,
                               'start_line':fact.evidence.start_line,'end_line':fact.evidence.end_line,
                               'column_header': fact.column_header, 'unit_evidence': asdict(fact.unit_evidence),
                               'raw_value': fact.raw_value, 'number_format': fact.number_format,
                               'model_raw_value':fact.model_raw_value,
                               'model_observation_key':fact.model_observation_key,
                               'text_method': 'ocr' if fact.from_ocr else 'native',
                               'extraction_sha256': digest, 'fact_index': index,
                               **({'stock_period_binding':binding} if binding else {})}, ensure_ascii=False)
        conn.execute('INSERT INTO source_values (company_id,item_id,original_name,value,unit,value_norm,currency,'
                     'period_start,period_end,period_type,standard,scope,document_id,source,location,extracted_by,'
                     'check_status,cash_flow_section,segment_name) VALUES (?,?,?,?,?,?,\'RUB\',?,?,?,?,?,?,?,?,?,?,?,?)',
                     (company_id, fact.item_id, fact.original_name, str(fact.value), fact.unit, str(fact.normalized),
                      str(fact.start) if fact.start else None, str(fact.end), stored_kind, 'IFRS', scope, document_id,
                      'ir_page', location, 'gigachat', check_status, fact.cash_flow_section, segment_name))
    conn.execute('INSERT INTO meta (key,value) VALUES (?,?)', (key, serialized))
    conn.execute("UPDATE documents SET status='extracted' WHERE id=?", (document_id,))
    return {'company_id': company_id, 'document_id': document_id, 'inserted': len(run.facts),
            'conflicts': conflicts, 'run_sha256': digest}

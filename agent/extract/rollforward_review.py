"""Явный допуск определений движения и отдельная сверка всех годовых входов."""
import hashlib,json
from collections import Counter
from dataclasses import asdict
from decimal import Decimal
from agent import config
from agent.extract import rollforward_import as imported, rollforward_mapping as mapping
from agent.extract.cash_mapping import digest
from agent.extract.ocr_review import reference_sha256
from agent.extract.schemas import _keys,citation,normalized_text


def _signature(row):return tuple(row[k] for k in ('item_id','statement','start','end'))


def validate_scope_review(conn,pdf,reference,review,document_id):
    """Решение привязано к точным импортам/строкам, не является профилем извлечения PDF."""
    scopes=review['rollforward_scopes'];selected={_signature(r) for r in review['selected_observations']}
    if not isinstance(scopes,list) or not scopes:raise ValueError('Нужно отдельное решение о составе агрегата движения')
    rows=conn.execute('SELECT * FROM source_values_current WHERE document_id=?',(document_id,)).fetchall()
    runs={};candidates={};source_rows={}
    for row in rows:
        location=json.loads(row['location']);run_hash=location['extraction_sha256']
        saved=conn.execute('SELECT value FROM meta WHERE key=?',(f'ifrs_extraction:{document_id}:{run_hash}',)).fetchone()
        if not saved or hashlib.sha256(saved['value'].encode()).hexdigest()!=run_hash:raise ValueError('Исходный протокол изменился')
        run=json.loads(saved['value']);fact=run['facts'][location['fact_index']]
        if _signature(fact) not in selected:continue
        if run.get('protocol_kind')!=imported.KIND:raise ValueError('Приёмка движения требует совместного журнала описи/типизации')
        identity=run['rollforward_mapping_import_fingerprint']
        if identity not in runs:
            imported.verify_saved_run(run,pdf);runs[identity]=run
        candidate=json.loads(run[imported.PROVENANCE]['mapping_report_json'])['candidate_facts'][location['fact_index']]
        candidates[_signature(fact)]=(identity,candidate);source_rows[_signature(fact)]=row
    if set(candidates)!=selected:raise ValueError('Не все выбранные определения происходят из импорта движений')
    required={}
    for signature,(identity,candidate) in candidates.items():required.setdefault((identity,candidate['table']),{})[candidate['source_row_id']]=candidate['item_id']
    basis=[];seen=set()
    for scope in scopes:
        _keys(scope,{'import_fingerprint','table','aggregate_scope','composition_reason','definitions','evidence','usage','limitations'}|({'matrix_aggregates'} if review['version'] in (8,9,10) else set()))
        key=(scope['import_fingerprint'],scope['table'])
        if key in seen or key not in required:raise ValueError('Лишняя, чужая или повторная область финансового допуска')
        seen.add(key);run=runs[key[0]];bundle=run[imported.PROVENANCE];report,inventory,_,_=imported.verify_envelope(bundle)
        table=next(t for t in inventory['tables'] if mapping.table_key(t)==key[1]);region=table['region']
        expected_scope={'debt':'disclosed_borrowings','leases':'lease_liabilities','financing':'disclosed_financing_reconciliation'}[bundle['topic']]
        matrix_basis=None
        if (table.get('matrix_row_binding_version')==3)!=(review['version']==10):raise ValueError('Многострочная матрица требует отдельный допуск v10')
        if table.get('layout')=='financing_matrix':
            if review['version'] not in (8,9,10):raise ValueError('Матрица требует отдельного решения v8/v9')
            matrix_basis=validate_matrix_composition(scope,table,report,version=review['version'])
        elif review['version'] in (8,9,10):raise ValueError('v8/v9 предназначены для матрицы финансирования')
        if (scope['aggregate_scope']!=expected_scope or scope['usage']!='source_rollforward_only'
            or not isinstance(scope['composition_reason'],str) or not scope['composition_reason'].strip()
            or not isinstance(scope['limitations'],list) or not scope['limitations']
            or not all(isinstance(s,str) and s.strip() for s in scope['limitations'])):raise ValueError('Нужны ограниченный состав агрегата и явные ограничения использования')
        definitions=scope['definitions']
        if not isinstance(definitions,list) or not definitions:raise ValueError('Нужна приёмка определений выбранных исходных рядов')
        choices={}
        for definition in definitions:
            _keys(definition,{'source_row_id','item_id','reason'})
            if definition['source_row_id'] in choices or not isinstance(definition['reason'],str) or not definition['reason'].strip():raise ValueError('Повтор определения или нет обоснования')
            choices[definition['source_row_id']]=definition['item_id']
        if choices!=required[key]:raise ValueError('Определения решения не покрывают ровно выбранные исходные ряды')
        evidence=scope['evidence']
        if not isinstance(evidence,list) or not evidence:raise ValueError('Нужны цитаты состава, заголовка и полной таблицы движения')
        if pdf is not None:
            from agent.extract.note_scope import note_spans
            spans=[s for s in note_spans(pdf,version=inventory['note_scope_version']) if s.note_number==region['note_number'] and (bundle['topic'] in s.topics or bundle['topic']=='financing' and {'debt','leases','financing'}&set(s.topics))]
        for proof in evidence:
            _keys(proof,{'page','start_line','end_line','quote'})
            if (not all(type(proof[k]) is int for k in ('page','start_line','end_line')) or not 1<=proof['start_line']<=proof['end_line']
                    or not isinstance(proof['quote'],str) or not proof['quote'].strip()):raise ValueError('Неверная цитата финансового допуска')
            if proof['page'] not in review['reviewed_pages']:raise ValueError('Страница финансового состава не просмотрена')
            if pdf is not None:
                pages={p.number:p for p in pdf.pages};address={k:proof[k] for k in ('page','start_line','end_line')}
                actual=citation(address,pages,max_lines=100,max_chars=24000)
                allowed={'native','ocr'} if review['version'] in (7,8) else {'native'}
                if pages[proof['page']].method not in allowed or actual.quote!=proof['quote']:raise ValueError('Цитата состава не соответствует оригиналу')
                if not any(s.page==proof['page'] and s.start_line<=proof['start_line']<=proof['end_line']<=s.end_line for s in spans):raise ValueError('Цитата относится к другому примечанию/теме')
        header_first=region['start_line'] if table.get('layout') in ('movements_in_columns','financing_matrix') else region['year_line']
        if not any(p['page']==region['page'] and p['start_line']<=header_first and p['end_line']>=region['end_line'] for p in evidence):raise ValueError('Не подтверждён просмотр полной таблицы с заголовками и годами')
        title=normalized_text(region['note_title']).casefold()
        if not any(title in normalized_text(p['quote']).casefold() for p in evidence):raise ValueError('Нет полного исходного заголовка агрегата')
        if not any(p['page']!=region['page'] or p['end_line']<region['start_line'] or p['start_line']>region['end_line'] for p in evidence):raise ValueError('Состав агрегата требует контекста вне денежных строк движения')
        selected_facts=[c['fact'] for c in report['candidate_facts'] if _signature(c['fact']) in selected and c['table']==key[1]]
        basis.append({'import_fingerprint':key[0],'table':key[1],'aggregate_scope':expected_scope,
            'usage':'source_rollforward_only','selected_facts_sha256':digest(selected_facts),'definitions':definitions,
            'evidence_sha256':digest(evidence),'limitations':scope['limitations'],**({'matrix_composition':matrix_basis} if matrix_basis else {})})
    if seen!=set(required):raise ValueError('Отсутствует решение по одной из выбранных таблиц')
    return basis


def validate_matrix_composition(scope,table,report,*,version=9):
    entries=scope['matrix_aggregates']
    if not isinstance(entries,list) or len(entries)!=len(table['source_data_rows']):raise ValueError('Нужно явное решение по всем компонентам и итогу')
    choices={}
    from agent.extract.financing_axes import FAMILIES
    allowed=(*FAMILIES,'unmapped') if version==10 else ('borrowings','bonds','leases','total','unmapped')
    for entry,source in zip(entries,table['source_data_rows'],strict=True):
        _keys(entry,{'data_line','source_caption','role','family','component_rows'})
        if (entry['data_line']!=source['evidence']['end_line' if version==10 else 'start_line'] or entry['source_caption']!=source['original_name'] or entry['role']!=source['role']
            or entry['component_rows']!=source['children'] or entry['family'] not in allowed
            or (entry['family']=='total')!=(source['role']=='total')):raise ValueError('Состав решения изменяет исходные строки или печатный итог')
        choices[entry['data_line']]=entry['family']
    items=config.line_items();source_rows=mapping.money_rows(table)
    for definition in scope['definitions']:
        row=source_rows[definition['source_row_id']];family=items[definition['item_id']]['rollforward_match'].get('aggregate')
        if choices[row['aggregate_line']]!=family:raise ValueError('Определение не соответствует отдельно принятому составу строки')
    return entries


def source_review_issue(conn,row,*,cache=None):
    """SQL-статус без привязанного решения о составе не допускает статью к расчётам."""
    cache={} if cache is None else cache
    if 'definitions' not in cache:cache['definitions']=config.line_items()
    if not cache['definitions'].get(row['item_id'],{}).get('rollforward_only'):return None
    location=json.loads(row['location']);saved=conn.execute('SELECT value FROM meta WHERE key=?',
        (f"ifrs_extraction:{row['document_id']}:{location['extraction_sha256']}",)).fetchone()
    if not saved or hashlib.sha256(saved['value'].encode()).hexdigest()!=location['extraction_sha256']:raise ValueError('Протокол источника движения отсутствует или изменён')
    run=json.loads(saved['value'])
    if run.get('protocol_kind')!=imported.KIND:return 'Статья движения не имеет проверяемой цепочки опись → типизация → импорт'
    if location['extraction_sha256'] not in cache.setdefault('runs',set()):
        imported.verify_saved_run(run);cache['runs'].add(location['extraction_sha256'])
    if row['check_status']=='проверено_авто':raise ValueError('Арифметика не предоставляет финансовый допуск определению движения')
    if row['check_status']!='проверено_вручную':return 'Нет отдельного финансового допуска состава агрегата и определения строки движения'
    from agent.extract.restatements import original_status
    original_status(conn,row,verification_cache=cache.setdefault('original',{}))
    for saved in conn.execute("SELECT key,value FROM meta WHERE key LIKE 'ifrs_source_review:%' OR key LIKE 'ifrs_ocr_review:%'"):
        record=json.loads(saved['value'])
        if not any(c['source_id']==row['id'] for c in record['changes']):continue
        decision=record['review']
        if decision.get('version') not in (6,7,8,9,10):continue
        prefix='ifrs_ocr_review:' if decision['version'] in (7,8) else 'ifrs_source_review:'
        fact=run['facts'][location['fact_index']]
        if fact['from_ocr']!=(decision['version'] in (7,8)):raise ValueError('Способ распознавания не соответствует финансовому решению')
        if (saved['key']!=prefix+reference_sha256(decision)
            or record['review_sha256']!=reference_sha256(decision)
            or decision['reference_sha256']!=reference_sha256(record['reference'])
            or record['document_id']!=row['document_id'] or decision['pdf_sha256']!=run['pdf_sha256']):raise ValueError('Решение о финансовом допуске движения изменилось')
        record_hash=hashlib.sha256(saved['value'].encode()).hexdigest()
        if record_hash not in cache.setdefault('reviews',{}):
            cache['reviews'][record_hash]=validate_scope_review(conn,None,record['reference'],decision,row['document_id'])
        basis=cache['reviews'][record_hash]
        if basis!=record.get('rollforward_scope_basis'):raise ValueError('Связь состава агрегата и выбранных определений изменилась')
        change=next(c for c in record['changes'] if c['source_id']==row['id']);fact=run['facts'][location['fact_index']]
        expected=next(r for r in record['reference']['rows'] if _signature(r)==_signature(fact))
        if (change['extraction_sha256']!=location['extraction_sha256'] or change['status_after']!='проверено_вручную'
            or change['item_id']!=row['item_id'] or change['value']!=row['value'] or change['value_norm']!=row['value_norm']
            or change['period_start']!=row['period_start'] or change['period_end']!=row['period_end']
            or expected['raw_value']!=fact['raw_value'] or Decimal(expected['normalized_value'])!=Decimal(row['value_norm'])
            or expected['original_name']!=fact['original_name']):raise ValueError('Ручной статус не соответствует принятому источнику движения')
        return None
    return 'Ручной статус движения не подтверждён отдельным решением о составе агрегата и определении'


def audit_rollforwards(conn,pdf,ticker):
    """Полная годовая сверка требует всех входов и их отдельного финансового допуска."""
    from agent.checks.document import load_document
    document,_=load_document(conn,pdf,ticker)
    rows=conn.execute('SELECT * FROM source_values_current WHERE document_id=?',(document['id'],)).fetchall()
    runs={}
    for row in rows:
        loc=json.loads(row['location']);key=loc['extraction_sha256']
        if key not in runs:runs[key]=json.loads(conn.execute('SELECT value FROM meta WHERE key=?',(f"ifrs_extraction:{document['id']}:{key}",)).fetchone()['value'])
    result=[];review_cache={}
    for run_hash,run in runs.items():
        if run.get('protocol_kind')!=imported.KIND:continue
        report,inventory,_,_=imported.verify_envelope(run[imported.PROVENANCE])
        ids={json.loads(r['location'])['fact_index']:r for r in rows if json.loads(r['location'])['extraction_sha256']==run_hash}
        index={(c['table'],c['source_row_id'],c['year']):n for n,c in enumerate(report['candidate_facts'])}
        for table in inventory['tables']:
            key=mapping.table_key(table)
            if table.get('layout')=='financing_matrix':
                source_rows=mapping.money_rows(table)
                for check in table['checks']:
                    year=check['year'];missing=[];unapproved=[];inputs=[]
                    for row_key in [*check['children'],check['row']]:
                        observation=source_rows[row_key]['observations'][0]
                        if observation['normalized'] is None:missing.append(row_key);continue
                        source=ids.get(index.get((key,row_key,year)))
                        if source is None:unapproved.append(row_key);continue
                        issue=source_review_issue(conn,source,cache=review_cache)
                        if issue or source['check_status']!='проверено_вручную':unapproved.append(row_key)
                        inputs.append({'source_id':source['id'],'item_id':source['item_id'],'value_norm':source['value_norm'],'start':source['period_start'],'end':source['period_end'],'source_row_id':row_key,'financial_review_issue':issue})
                    status='расхождение' if check['status']=='расхождение' else 'недостаточно_данных' if check['status']!='пройдено' or missing or unapproved else 'пройдено'
                    result.append({'table':key,'topic':inventory['topic'],'year':year,'kind':check['kind'],'status':status,'source_arithmetic_status':check['status'],'source_checks':[check],
                        'source_missing_rows':missing,'financially_unapproved_rows':unapproved,'inputs':inputs,'aggregate_usage':'source_rollforward_only','aliases_to_cash_flow_or_total_debt':False})
                continue
            for year_summary in table['year_summary']:
                year=year_summary['year'];source_checks=[c for c in table['checks'] if c['year']==year]
                missing=[];unapproved=[];inputs=[]
                for row_key,row in mapping.money_rows(table).items():
                    observation=next(o for o in row['observations'] if o['column_year']==year)
                    if observation['normalized'] is None:missing.append(row_key);continue
                    candidate=index.get((key,row_key,year));source=ids.get(candidate)
                    if source is None:unapproved.append(row_key);continue
                    issue=source_review_issue(conn,source,cache=review_cache)
                    if issue or source['check_status']!='проверено_вручную':unapproved.append(row_key)
                    inputs.append({'source_id':source['id'],'item_id':source['item_id'],'value_norm':source['value_norm'],
                        'start':source['period_start'],'end':source['period_end'],'source_row_id':row_key,'financial_review_issue':issue})
                source_status=year_summary['status']
                status='расхождение' if source_status=='расхождение' else 'недостаточно_данных' if source_status!='пройдено' or missing or unapproved else 'пройдено'
                result.append({'table':key,'topic':inventory['topic'],'year':year,'status':status,'source_arithmetic_status':source_status,
                    'source_checks':source_checks,'source_missing_rows':missing,'financially_unapproved_rows':unapproved,'inputs':inputs,
                    'aggregate_usage':'source_rollforward_only','aliases_to_cash_flow_or_total_debt':False})
    return {'version':1,'ticker':ticker,'pdf_sha256':pdf.sha256,'checks':result,'summary':dict(Counter(c['status'] for c in result)),
        'source_numbers_modified':False,'statuses_promoted_automatically':False,'comparability_approved':False,'financial_audit_complete':False,'stage4_complete':False}

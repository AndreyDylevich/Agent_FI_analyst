"""Переносимая цепочка опись → типизация → непроверенные источники долга/аренды."""
from collections import Counter
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from pathlib import Path

from agent.extract import rollforward_inventory as inventory_module, rollforward_mapping as mapping
from agent.extract.cash_import import _json, _load, _hash, _read, _records, _equal
from agent.extract.cash_mapping import digest
from agent.extract.pipeline import ExtractionRun
from agent.extract.schemas import parse_amount
from agent.metrics.engine import Period

VERSION=2
SUPPORTED_VERSIONS=(1,2)
KIND='rollforward_inventory_mapping'
PROVENANCE='rollforward_mapping_provenance'


def _accepted(records,metadata,keys):
    if not _equal([r['metadata'] for r in records],metadata):raise ValueError('Список ответов отличается от исходного журнала')
    chosen={}
    for entry in records:
        record=entry['metadata'];content=entry['content']
        if content is not None:
            if not isinstance(content,str) or len(content.encode())>2_000_000 or _hash(content)!=record['response_sha256']:raise ValueError('Контрольная сумма ответа изменилась')
        elif record.get('file') or record.get('accepted') or not record.get('error'):raise ValueError('Нет ответа или ошибки исходной попытки')
        if record['table'] not in keys:raise ValueError('Ответ относится к другой таблице')
        if record.get('accepted'):
            if record['table'] in chosen:raise ValueError('Неоднозначный принятый ответ таблицы')
            chosen[record['table']]=entry
    if set(chosen)!=set(keys):raise ValueError('Нужен единственный принятый ответ каждой таблицы')
    return chosen


def load_bundle(folder:Path,*,ticker,period,entity_token,source_url,topic):
    """Не открывает SQLite/модель; сохраняет все попытки обоих этапов внутри конверта."""
    mapping_text=_read(folder/'mapping/rollforward_mapping_check.json')
    inventory_text=_read(folder/'source_revalidation/rollforward_inventory_check.json')
    report,inventory=_load(mapping_text),_load(inventory_text)
    bundle={'version':2 if inventory.get('source_text') else 1,'kind':KIND,'ticker':ticker,'topic':topic,
        'period':{'start':str(period.start),'end':str(period.end),'kind':period.kind},
        'pdf_sha256':report['pdf_sha256'],'entity_token':entity_token,'source_url':source_url,
        'dictionary':mapping.mapping_items(topic,report['version']),'mapping_system':mapping.system_prompt(report['version']),
        'mapping_report_json':mapping_text,'mapping_report_sha256':_hash(mapping_text),
        'inventory_report_json':inventory_text,'inventory_report_sha256':_hash(inventory_text),
        'source_records':_records(folder/'source_revalidation',inventory['batches']),
        'mapping_records':_records(folder/'mapping',report['batches'])}
    if bundle['version']==2:
        text=_read(folder/'source_revalidation/pages.json')
        bundle.update(source_pages_json=text,source_pages_sha256=_hash(text))
    verify_envelope(bundle);return bundle


def verify_envelope(bundle):
    """Проверяет связи и исходные факты в памяти; повтор по оригиналу выполняет replay_bundle."""
    if type(bundle['version']) is not int or bundle['version'] not in SUPPORTED_VERSIONS or bundle['kind']!=KIND:raise ValueError('Неизвестный тип импорта движений')
    for stage in ('mapping','inventory'):
        if _hash(bundle[f'{stage}_report_json'])!=bundle[f'{stage}_report_sha256']:raise ValueError('Контрольная сумма исходного журнала изменилась')
    report,inventory=_load(bundle['mapping_report_json']),_load(bundle['inventory_report_json'])
    source_pdf=None
    if bundle['version']==2:
        from agent.extract.rollforward_ocr import decode,descriptor
        if _hash(bundle['source_pages_json'])!=bundle['source_pages_sha256']:raise ValueError('Снимок OCR изменился')
        source_pdf=decode(bundle['source_pages_json'])
        if source_pdf.sha256!=bundle['pdf_sha256'] or inventory['version']<5 or descriptor(source_pdf)!=inventory.get('source_text'):
            raise ValueError('OCR и опись относятся к разным источникам')
    elif inventory.get('source_text') or any(k in bundle for k in ('source_pages_json','source_pages_sha256')):
        raise ValueError('OCR нельзя перенести как нативный импорт v1')
    if (type(report['version']) is not int or report['version'] not in mapping.SUPPORTED_VERSIONS
            or type(inventory['version']) is not int or inventory['version'] not in inventory_module.SUPPORTED_VERSIONS
            or type(inventory['note_scope_version']) is not int
            or inventory['note_scope_version'] not in inventory_module.note_scope.SUPPORTED_VERSIONS):raise ValueError('Неподдерживаемая версия описи/типизации/границ')
    for data in (report,inventory):
        if not data['ok'] or data['issues'] or data['extraction_mode']!='general':raise ValueError('Нужны успешные общие опись и типизация')
        if any(data[k]!=bundle[k] for k in ('ticker','topic','pdf_sha256','period')):raise ValueError('Смешаны компании/темы/PDF/окна')
        if any(data.get(k) is not False for k in ('canonical_values_promoted','financial_audit_complete')):raise ValueError('Импорт не наследует финансовые статусы')
    if report['financial_scope_reviewed'] is not False or inventory['comparability_approved'] is not False:raise ValueError('Типизация не предоставляет финансовый допуск')
    if (not _equal(report['source_inventory'],mapping.source_snapshot(inventory))
        or report['source_fingerprint']!=digest(mapping.source_snapshot(inventory))
        or not _equal(report['source_inventory_batches'],inventory['batches'])):raise ValueError('Опись и типизация не принадлежат одной цепочке')
    items=mapping.mapping_items(bundle['topic'],report['version'])
    if not _equal(bundle['dictionary'],items) or report['dictionary_fingerprint']!=digest(items) or bundle['mapping_system']!=mapping.system_prompt(report['version']):raise ValueError('Определение словаря/контракта изменилось')
    tables={mapping.table_key(t):t for t in inventory['tables']}
    if not tables or len(tables)!=len(inventory['tables']):raise ValueError('Нужны различные непустые таблицы движений')
    sources=_accepted(bundle['source_records'],inventory['batches'],tables)
    mappings=_accepted(bundle['mapping_records'],report['batches'],tables)
    selections={}
    for key,table in tables.items():
        _,_,contract=mapping._contract(inventory,table,items,version=report['version'])
        if mappings[key]['metadata']['contract_sha256']!=contract:raise ValueError('Контракт типизации изменился')
        selections[key]=mapping.validate_mapping(mappings[key]['content'],table,items,version=report['version'])
    if not _equal(selections,report['selections']):raise ValueError('Выбор определения отличается от ответа модели')
    candidates=report['candidate_facts']
    if not candidates or len(candidates)>1000:raise ValueError('Нет точных числовых кандидатов или превышен лимит')
    seen=set()
    for candidate in candidates:
        table=tables[candidate['table']];row=mapping.money_rows(table)[candidate['source_row_id']]
        choice=selections[candidate['table']][candidate['source_row_id']];fact=candidate['fact'];year=candidate['year']
        observation=next(o for o in row['observations'] if o['column_year']==year)
        key=(fact['item_id'],fact['start'],fact['end'])
        if key in seen:raise ValueError('Повтор канонического кандидата')
        seen.add(key)
        status=next(s['status'] for s in table['year_summary'] if s['year']==year)
        proofs=[fact['evidence'],fact['unit_evidence'],*(v for v in inventory['context'].values() if isinstance(v,dict) and 'page' in v)]
        expected_ocr=bool(source_pdf and any(source_pdf.pages[p['page']-1].method=='ocr' for p in proofs))
        if (choice['relation']!='exact' or choice['item_id']!=candidate['item_id'] or fact['item_id']!=candidate['item_id']
            or candidate['check_status']!='не_проверено' or candidate['financial_scope_reviewed'] is not False
            or candidate['financial_review_required'] is not True or candidate['source_year_status']!=status or status=='расхождение'
            or observation['normalized'] is None or Decimal(fact['normalized'])!=Decimal(observation['normalized'])
            or fact['raw_value']!=observation['raw_value'] or Decimal(fact['value'])!=parse_amount(fact['raw_value'],table['number_format'])
            or fact['number_format']!=table['number_format'] or fact['unit']!=table['unit']
            or Decimal(fact['normalized'])!=Decimal(fact['value'])*{'руб.':1,'тыс. руб.':1000,'млн руб.':1000000}[table['unit']]
            or (fact['start'],fact['end'])!=(observation['start'],observation['end']) or fact['column_header']!=year
            or fact['period_type']!=('AT_DATE' if items[candidate['item_id']].get('date_role')=='literal_period_start' else bundle['period']['kind'])
            or fact['statement']!='notes' or fact['cash_flow_section'] is not None or fact['from_ocr']!=expected_ocr
            or fact['original_name']!=row['source_caption']
            or not _equal(fact['evidence'],{**row['evidence'],'quote':row['source_quote']})
            or not _equal({k:fact['unit_evidence'][k] for k in ('page','start_line','end_line')},table['unit_evidence'])):raise ValueError('Кандидат изменяет исходное число/знак/масштаб/дату/определение/статус')
    return report,inventory,sources,mappings


def _fingerprint(bundle,verified):
    report,_,sources,mappings=verified
    return digest({'version':bundle['version'],'kind':KIND,**{k:bundle[k] for k in ('ticker','topic','period','pdf_sha256','source_url')},
        **({'source_pages_sha256':bundle['source_pages_sha256']} if bundle['version']==2 else {}),
        'source_fingerprint':report['source_fingerprint'],'dictionary_fingerprint':report['dictionary_fingerprint'],
        'source_responses':{k:v['metadata']['response_sha256'] for k,v in sources.items()},
        'mapping_responses':{k:v['metadata']['response_sha256'] for k,v in mappings.items()},'candidates':report['candidate_facts']})


def import_fingerprint(bundle):
    return _fingerprint(bundle,verify_envelope(bundle))


def replay_bundle(pdf,bundle):
    """Воспроизводит оба этапа по PDF в памяти: без API, файлов кэша и исправления чисел."""
    report,inventory,_,_=verify_envelope(bundle)
    pdf=source_text(pdf,bundle)
    if pdf.sha256!=bundle['pdf_sha256']:raise ValueError('PDF относится к другой версии')
    kwargs={k:bundle[k] for k in ('ticker','topic','entity_token')}
    period=Period(date.fromisoformat(bundle['period']['start']),date.fromisoformat(bundle['period']['end']),bundle['period']['kind'])
    responses=lambda records:{r['metadata']['file']:r['content'] for r in records if r['metadata'].get('file')}
    inventory_module.verify_inventory_payload(inventory,responses(bundle['source_records']),pdf,period=period,**kwargs)
    mapping.verify_mapping_payload(report,responses(bundle['mapping_records']),inventory,pdf=pdf,period=period,**kwargs)
    from agent.checks.document import _fact
    facts=tuple(_fact(c['fact']) for c in report['candidate_facts'])
    context=inventory['context']
    from agent.extract.schemas import parse_extraction
    parsed=parse_extraction(_json({**context,'facts':[],'warnings':[]}),pdf.pages,ticker=bundle['ticker'],entity_token=bundle['entity_token'],period=period,line_items={})
    return ExtractionRun(pdf.sha256,tuple(report['batches']),(parsed.context,),facts,(),('не_проверено',)*len(facts),
        ('Импорт не предоставляет финансовый допуск; требуется отдельное решение о составе агрегата и определениях.',),
        text_processing={'method':KIND,'source_recognition':'ocr' if bundle['version']==2 else 'native','import_version':bundle['version']})


def verify_saved_run(run,pdf=None):
    bundle=run[PROVENANCE];verified=verify_envelope(bundle);report,_,_,_=verified
    if bundle['version']==2 and run.get('text_processing')!={'method':KIND,'source_recognition':'ocr','import_version':2}:
        raise ValueError('OCR-распознавание импортированного журнала изменилось')
    if (run.get('protocol_kind')!=KIND or run.get('rollforward_mapping_import_version')!=bundle['version']
        or run.get('prompt_version') is not None or run['pdf_sha256']!=bundle['pdf_sha256']
        or run.get('data_scope')!='group' or run.get('segment_name') is not None
        or run['statuses']!=['не_проверено']*len(run['facts']) or run['checks']
        or not _equal(run['facts'],[c['fact'] for c in report['candidate_facts']])
        or run['rollforward_mapping_import_fingerprint']!=_fingerprint(bundle,verified)):raise ValueError('Импорт не соответствует исходному совместному журналу')
    if pdf is not None:
        restored=replay_bundle(pdf,bundle)
        if not _equal(run['facts'],[asdict(f) for f in restored.facts]) or not _equal(run['contexts'],restored.contexts):raise ValueError('Импорт не воспроизводится по оригиналу')


def source_text(pdf,bundle):
    if bundle['version']==1:return pdf
    from agent.extract.rollforward_ocr import restore
    inventory=_load(bundle['inventory_report_json'])
    return restore(pdf,bundle['source_pages_json'],inventory['source_text'])


def document_source_text(conn,pdf,document_id):
    """Один неизменённый OCR-снимок на выпуск; неоднозначные снимки не объединяются."""
    texts={}
    for row in conn.execute('SELECT value FROM meta WHERE key LIKE ?',(f'ifrs_extraction:{document_id}:%',)):
        run=_load(row['value']);bundle=run.get(PROVENANCE,{})
        if run.get('protocol_kind')==KIND and bundle.get('version')==2:
            verify_envelope(bundle);texts[bundle['source_pages_sha256']]=bundle
    if len(texts)>1:raise ValueError('Несколько разных OCR-снимков одного выпуска требуют отдельного решения')
    return source_text(pdf,next(iter(texts.values()))) if texts else pdf


def verify_horizontal_fact(run,pdf,fact):
    """Горизонтальная подпись подтверждается геометрией, а не поиском в широкой цитате."""
    if run.get('protocol_kind')!=KIND:return False
    bundle=run[PROVENANCE];report=_load(bundle['mapping_report_json']);inventory=_load(bundle['inventory_report_json'])
    tables={mapping.table_key(t):t for t in inventory['tables']}
    candidates=[c for c in report['candidate_facts'] if _equal(c['fact'],fact) and tables[c['table']].get('layout')=='movements_in_columns']
    if not candidates:return False
    if len(candidates)!=1:raise ValueError('Неоднозначная горизонтальная привязка факта')
    verify_saved_run(run,pdf)
    return True


def verify_matrix_fact(run,pdf,fact):
    if run.get('protocol_kind')!=KIND:return False
    bundle=run[PROVENANCE];report=_load(bundle['mapping_report_json']);inventory=_load(bundle['inventory_report_json'])
    tables={mapping.table_key(t):t for t in inventory['tables']}
    candidates=[c for c in report['candidate_facts'] if _equal(c['fact'],fact) and tables[c['table']].get('layout')=='financing_matrix']
    if not candidates:return False
    if len(candidates)!=1:raise ValueError('Неоднозначная ячейка матрицы')
    verify_saved_run(run,pdf);return True


def store_rollforward_mapping(conn,pdf,bundle,*,name,local_path):
    """Атомарный идемпотентный импорт. Все факты первоначально непроверенные."""
    from agent.extract.store import store_extraction
    run=replay_bundle(pdf,bundle);identity=import_fingerprint(bundle);meta_key='rollforward_mapping_import:'+identity
    old=conn.execute('SELECT value FROM meta WHERE key=?',(meta_key,)).fetchone()
    if old:
        receipt=_load(old['value']);signed={k:v for k,v in receipt.items() if k!='receipt_sha256'}
        if digest(signed)!=receipt['receipt_sha256'] or receipt['import_fingerprint']!=identity:raise ValueError('Журнал импорта изменился')
        saved=conn.execute('SELECT value FROM meta WHERE key=?',(f"ifrs_extraction:{receipt['document_id']}:{receipt['run_sha256']}",)).fetchone()
        if not saved or _hash(saved['value'])!=receipt['run_sha256']:raise ValueError('Исходный протокол импортированных строк отсутствует')
        verify_saved_run(_load(saved['value']),pdf)
        document=conn.execute('SELECT d.*,c.ticker FROM documents d JOIN companies c ON c.id=d.company_id WHERE d.id=?',(receipt['document_id'],)).fetchone()
        if not document or document['ticker']!=bundle['ticker'] or document['url']!=bundle['source_url'] or document['sha256']!=bundle['pdf_sha256'] or document['company_id']!=receipt['company_id']:raise ValueError('Документ импорта связан с другим источником')
        rows=conn.execute('SELECT * FROM source_values WHERE document_id=?',(receipt['document_id'],)).fetchall()
        ids={r['id'] for r in rows if _load(r['location']).get('extraction_sha256')==receipt['run_sha256']}
        if ids!=set(receipt['source_ids']) or len(ids)!=len(run.facts):raise ValueError('Список импортированных строк изменился')
        from agent.extract.restatements import original_status
        for row in rows:
            if row['id'] in ids:original_status(conn,row)
        return {**receipt,'inserted':0,'repeated':True}
    if not conn.in_transaction:conn.execute('BEGIN')
    conn.execute('SAVEPOINT rollforward_mapping_import')
    try:
        period=Period(date.fromisoformat(bundle['period']['start']),date.fromisoformat(bundle['period']['end']),bundle['period']['kind'])
        saved=store_extraction(conn,run,ticker=bundle['ticker'],name=name,source_url=bundle['source_url'],period=period,
            local_path=local_path,rollforward_mapping_provenance=bundle)
        rows=conn.execute('SELECT id,location FROM source_values WHERE document_id=? ORDER BY id',(saved['document_id'],)).fetchall()
        ids=[r['id'] for r in rows if _load(r['location']).get('extraction_sha256')==saved['run_sha256']]
        if len(ids)!=len(run.facts):raise ValueError('Не все строки связаны с исходным журналом')
        receipt={'version':bundle['version'],'import_fingerprint':identity,**saved,'source_ids':ids,'original_inserted':saved['inserted'],
            'repeated':False,'financial_statuses_promoted':False,'comparability_approved':False,'financial_audit_complete':False}
        receipt['receipt_sha256']=digest(receipt);conn.execute('INSERT INTO meta(key,value) VALUES (?,?)',(meta_key,_json(receipt)))
        conn.execute('RELEASE rollforward_mapping_import');return receipt
    except Exception:
        conn.execute('ROLLBACK TO rollforward_mapping_import');conn.execute('RELEASE rollforward_mapping_import');raise


def proposal_coverage(bundle):
    report,inventory,_,_=verify_envelope(bundle)
    cells=[o for table in inventory['tables'] for row in mapping.money_rows(table).values() for o in row['observations']]
    return {'source_rows':sum(len(mapping.money_rows(t)) for t in inventory['tables']),'source_positions':len(cells),
        'numeric_positions':sum(o['normalized'] is not None for o in cells),'missing_positions':sum(o['normalized'] is None for o in cells),
        'canonical_candidates':len(report['candidate_facts']),'blocked_candidates':len(report['blocked_candidates']),
        'relation_counts':report['relation_counts'],'financial_audit_complete':False,'stage4_complete':False}

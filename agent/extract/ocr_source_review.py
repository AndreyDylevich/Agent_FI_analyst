"""Явная приёмка точности native/OCR-источников, с сохранением исходных расхождений."""

import json
from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal

from agent import config
from agent.checks.reviewed_tables import compile_reviewed_tables
from agent.extract.ocr_review import reference_sha256
from agent.extract.pdf_text import PDFText
from agent.extract.restatements import original_status
from agent.extract.schemas import _keys, citation, parse_amount, parse_extraction
from agent.metrics.data import normalize_money
from agent.metrics.engine import Period


def _address(proof: dict) -> dict:
    """Адрес исходного текста без повторного копирования цитаты в контракт модели."""
    if proof.get('start_line') is not None:
        return {key:proof[key] for key in ('page','start_line','end_line')}
    return {'page':proof['page'],'quote':proof['quote']}


def _general_reference(reference: dict) -> None:
    """Эталон выбранных сумм — отдельный вход приёмки, не схема извлечения PDF."""
    _keys(reference,{'pdf_sha256','source_url','unit','rows'})
    if not isinstance(reference['rows'],list) or not reference['rows']:
        raise ValueError('Нужен непустой независимый эталон выбранных исходных значений')
    fields={'item_id','statement','start','end','value','normalized_value','status',
            'cash_flow_section','original_name','raw_value','column_header','evidence','unit_evidence'}
    for row in reference['rows']:
        _keys(row,fields)
        for field in ('evidence','unit_evidence'):
            _keys(row[field],{'page','start_line','end_line'})


def _revalidate_general_fact(pdf: PDFText, run: dict, fact: dict, context: dict,
                            period: Period, ticker: str, expected: dict, recognition: str, line_items=None,
                            verification_cache=None, source_run_key=None) -> None:
    """Повторяет общий валидатор колонки/знака/единицы/периода по оригинальному PDF."""
    if run['pdf_sha256']!=pdf.sha256:
        raise ValueError('Исходный протокол относится к другой версии PDF')
    from agent.extract.source_scope import verify_saved_run as verify_presentation
    verify_presentation(run,pdf)
    if any(fact[key]!=expected[key] for key in ('original_name','raw_value','column_header')):
        raise ValueError('Подпись, исходное число или колонка не совпадают с независимым эталоном')
    for field in ('evidence','unit_evidence'):
        if _address(fact[field])!=expected[field]:
            raise ValueError('Адрес числа или единицы не совпадает с независимым эталоном')
    pages={page.number:page for page in pdf.pages}
    proofs=[fact['evidence'],fact['unit_evidence'],
            *(context[key] for key in ('identity_evidence','standard_evidence','scope_evidence',
                                      'currency_evidence','period_evidence'))]
    allowed={'native'} if recognition=='native' else {'native','ocr'}
    if (any(proof['page'] not in pages or pages[proof['page']].method not in allowed for proof in proofs)
            or pages[fact['evidence']['page']].method!=recognition):
        raise ValueError('Способ распознавания числа, единицы или контекста не соответствует приёмке')
    if recognition=='native':
        from agent.extract.rollforward_import import verify_horizontal_fact
        if verify_horizontal_fact(run,pdf,fact):return
    from agent.extract.rollforward_import import verify_matrix_fact
    if verify_matrix_fact(run,pdf,fact):return
    payload={key:value for key,value in context.items()}
    for key in ('identity_evidence','standard_evidence','scope_evidence','currency_evidence','period_evidence'):
        payload[key]=_address(context[key])
    row={key:fact[key] for key in ('item_id','original_name','raw_value','number_format','unit',
                                  'column_header','statement','cash_flow_section','period_type')}
    row.update(period_start=fact['start'],period_end=fact['end'],
               evidence=_address(fact['evidence']),unit_evidence=_address(fact['unit_evidence']))
    from agent.extract.primary_definitions import verify_saved_primary_run
    scoped_ocr=run.get('text_processing',{}).get('equity_scope_version')==5
    cache_key=('general_ocr_equity_v5',source_run_key)
    if scoped_ocr and verification_cache is not None and source_run_key and cache_key in verification_cache:
        options=verification_cache[cache_key]
    else:
        verify_saved_primary_run(run,pdf)
        options={}
        if scoped_ocr:
            from agent.extract.equity_coverage import schema_validator
            additional=()
            if run['text_processing'].get('equity_composition_version') in (1,2,3,4):
                from agent.extract.equity_money import all_extras
                additional=all_extras(run['text_processing']['equity_composition_scope'],period)
            options['source_observation_validator']=schema_validator(run['text_processing']['equity_source_scope'],period,additional_bindings=additional)
            if verification_cache is not None and source_run_key:verification_cache[cache_key]=options
    parse_extraction(json.dumps({**payload,'facts':[row],'warnings':[]},ensure_ascii=False),pdf.pages,
        ticker=ticker,period=period,entity_token=context['entity_name'],line_items=config.line_items() if line_items is None else line_items,**options)


def _apply_source_review(conn, pdf, reference, review, *, recognition, version, meta_prefix):
    """Только явное решение после просмотра PDF; арифметика не запускает эту процедуру."""
    confirmation='visual_review_confirmed' if recognition=='ocr' else 'source_context_reviewed'
    _keys(review, {'version','ticker','reviewer','reason','pdf_sha256','reference_sha256',
                   'reviewed_pages',confirmation,'standard','scope','selected_observations'} | ({'rollforward_scopes'} if version in (6,7,8,9,10) else set()))
    if (type(review['version']) is not int or review['version'] != version
            or review[confirmation] is not True or review['standard'] != 'IFRS'
            or review['scope'] != 'group'
            or not all(isinstance(review[k],str) and review[k].strip() for k in ('ticker','reviewer','reason'))):
        raise ValueError('Нужно явное решение о визуальной приёмке IFRS группы')
    pages = {p.number:p for p in pdf.pages}
    selected_pages = review['reviewed_pages']
    if (not isinstance(selected_pages,list) or not selected_pages
            or any(type(n) is not int or n not in pages for n in selected_pages)
            or len(set(selected_pages)) != len(selected_pages)):
        raise ValueError('Нужны просмотренные страницы оригинального PDF')
    if (review['pdf_sha256'] != pdf.sha256 or reference['pdf_sha256'] != pdf.sha256
            or reference_sha256(reference) != review['reference_sha256']):
        raise ValueError('PDF/независимый эталон не соответствуют решению')
    documents = conn.execute('SELECT d.* FROM documents d JOIN companies c ON c.id=d.company_id '
                             'WHERE d.sha256=? AND c.ticker=?',(pdf.sha256,review['ticker'])).fetchall()
    if (len(documents) != 1 or documents[0]['url'] != reference['source_url']
            or documents[0]['standard'] != 'IFRS'):
        raise ValueError('Нет единственного выпуска IFRS этой компании')
    document = documents[0]
    period = Period(date.fromisoformat(document['period_start']),date.fromisoformat(document['period_end']),document['period_type'])
    general=version in (4,5,6,7,8,9,10)
    structure=None
    if general:
        _general_reference(reference)
    else:
        structure = compile_reviewed_tables(pdf,period)
        if not structure or not all(pages[o['evidence']['page']].method==recognition for o in structure.observations.values()):
            raise ValueError(f'Нужна отдельно просмотренная точная структура {recognition}-источника')
    fields = ('item_id','statement','start','end')
    signature = lambda r: tuple(r[k] for k in fields)
    reference_rows = {signature(r):r for r in reference['rows']}
    if len(reference_rows) != len(reference['rows']):
        raise ValueError('Неоднозначный эталон статьи/формы/окна')
    selected = review['selected_observations']
    if not isinstance(selected,list) or not selected:
        raise ValueError('Нужны явно выбранные исходные наблюдения')
    for row in selected:_keys(row,set(fields))
    keys = [signature(r) for r in selected]
    if len(set(keys)) != len(keys):
        raise ValueError('Повтор выбранного наблюдения')
    if any(k not in reference_rows or reference_rows[k]['status'] != 'не_проверено' for k in keys):
        raise ValueError('Приёмка точности допускается только для выбранных непроверенных исходных значений')
    rollforward_basis=None; items=config.line_items()
    if any(items.get(key[0],{}).get('rollforward_only') for key in keys):
        if version not in (6,7,8,9,10):raise ValueError('Движение требует отдельного финансового допуска состава агрегата и определения версии 6/7/8/9')
    if any(items.get(key[0],{}).get('rollforward_match',{}).get('topic')=='financing' for key in keys) and version not in (8,9,10):
        raise ValueError('Матрица финансирования требует решения v8/v9 о компонентах и итоге')
    if version in (6,7,8,9,10):
        from agent.extract.rollforward_review import validate_scope_review
        rollforward_basis=validate_scope_review(conn,pdf,reference,review,document['id'])
    digest = reference_sha256(review); meta_key = f'{meta_prefix}:{digest}'
    saved = conn.execute('SELECT value FROM meta WHERE key=?',(meta_key,)).fetchone()
    prior = json.loads(saved['value']) if saved else None
    known_ids = {c['source_id'] for c in prior['changes']} if prior else set()
    changes, required_pages = [], set()
    verified_imports = set(); verification_cache={}
    for key in keys:
        expected = reference_rows[key];item,form,start,end = key
        expected_pages=[expected['evidence']['page']] if general else expected['pages']
        matches = []
        candidates = conn.execute('SELECT * FROM source_values_current WHERE document_id=? AND item_id=? '
                                  'AND period_start IS ? AND period_end=?',(document['id'],item,start,end)).fetchall()
        for row in candidates:
            location = json.loads(row['location'])
            original_status(conn,row,verification_cache=verification_cache)
            saved_run = conn.execute('SELECT value FROM meta WHERE key=?',
                (f"ifrs_extraction:{document['id']}:{location['extraction_sha256']}",)).fetchone()
            run = json.loads(saved_run['value']);index = location['fact_index']
            if run.get('text_processing',{}).get('note_scope_version') is not None and location['extraction_sha256'] not in verified_imports:
                from agent.extract.note_scope import verify_saved_note_run
                verify_saved_note_run(run,pdf,items);verified_imports.add(location['extraction_sha256'])
            if run.get('protocol_kind') and location['extraction_sha256'] not in verified_imports:
                from agent.extract.import_protocols import verify_saved_import
                verify_saved_import(run,pdf);verified_imports.add(location['extraction_sha256'])
            if type(index) is not int or index<0:
                raise ValueError('Некорректный адрес исходного наблюдения')
            fact = run['facts'][index]
            from agent.extract.import_protocols import stored_period_type
            if fact['statement'] != form:
                continue
            if (row['company_id'] != document['company_id'] or row['standard'] != 'IFRS'
                    or row['scope'] != 'group' or row['segment_name'] is not None or row['currency'] != 'RUB'
                    or row['superseded_by'] is not None or fact['from_ocr'] != (recognition=='ocr') or not run['contexts']
                    or run['statuses'][index] != 'не_проверено'
                    or row['check_status'] != ('проверено_вручную' if row['id'] in known_ids else 'не_проверено')):
                raise ValueError('Чужое решение, расхождение или неподтверждённый OCR нельзя повысить')
            if (row['unit'] != reference['unit'] or Decimal(row['value']) != Decimal(expected['value'])
                    or Decimal(row['value_norm']) != normalize_money(expected['value'],reference['unit'],items[item]['sign'])
                    or Decimal(expected['normalized_value']) != Decimal(row['value_norm'])
                    or fact['original_name'] != row['original_name'] or fact['raw_value'] != location['raw_value']
                    or fact['number_format'] != location['number_format']
                    or fact['column_header'] != location['column_header']
                    or fact['unit_evidence'] != location['unit_evidence']
                    or stored_period_type(fact,run,location) != row['period_type']
                    or parse_amount(fact['raw_value'],fact['number_format']) != Decimal(expected['value'])
                    or fact['cash_flow_section'] != expected['cash_flow_section']
                    or fact['cash_flow_section'] != row['cash_flow_section']
                    or location['page'] not in expected_pages):
                raise ValueError('Число/знак/масштаб/форма/состав платежа не совпадают с независимым эталоном')
            if expected.get('evidence') and {k:fact['evidence'][k] for k in ('page','start_line','end_line')}!=expected['evidence']:
                raise ValueError('Строка исходного наблюдения не соответствует независимому адресу')
            for field in ('evidence','unit_evidence'):
                proof = fact[field]
                address = ({k:proof[k] for k in ('page','start_line','end_line')} if proof.get('start_line') is not None
                           else {'page':proof['page'],'quote':proof['quote']})
                if citation(address,pages).quote != proof['quote']:
                    raise ValueError('Цитата не соответствует просмотренному OCR-тексту')
                required_pages.add(proof['page'])
            if fact['evidence'] != {k:location[k] for k in ('page','quote','start_line','end_line')}:
                raise ValueError('Адрес строки изменился после исходного извлечения')
            for context in run['contexts']:
                expected_context={'ticker':review['ticker'],'standard':'IFRS','scope':'group','currency':'RUB',
                    'period_start':document['period_start'],'period_end':document['period_end'],'period_type':document['period_type']}
                if any(context.get(k)!=v for k,v in expected_context.items()):
                    raise ValueError('Метаданные исходного протокола не соответствуют выпуску')
                if general:
                    _revalidate_general_fact(pdf,run,fact,context,period,review['ticker'],expected,recognition,line_items=items,
                        verification_cache=verification_cache,source_run_key=location['extraction_sha256'])
                for field in ('identity_evidence','standard_evidence','scope_evidence','currency_evidence','period_evidence'):
                    proof=context[field]
                    address=({k:proof[k] for k in ('page','start_line','end_line')} if proof.get('start_line') is not None
                             else {'page':proof['page'],'quote':proof['quote']})
                    if citation(address,pages).quote != proof['quote']:
                        raise ValueError('Исходный контекст OCR изменился')
                    required_pages.add(proof['page'])
            matches.append(row['id'])
            changes.append({'source_id':row['id'],'item_id':item,'statement':form,'period_start':start,'period_end':end,
                            'value':row['value'],'value_norm':row['value_norm'],'unit':row['unit'],'page':location['page'],
                            'extraction_sha256':location['extraction_sha256'],
                            'status_before':'не_проверено','status_after':'проверено_вручную'})
        if not matches:
            raise ValueError('Выбранное наблюдение отсутствует в исходном извлечении')
    if not required_pages <= set(selected_pages):
        raise ValueError('Не подтверждён просмотр всех страниц чисел, единиц и контекста')
    if prior:
        if (prior['review'] != review or prior['reference'] != reference
                or known_ids != {c['source_id'] for c in changes} or prior['changes'] != changes
                or (version in (6,7,8,9,10) and prior.get('rollforward_scope_basis')!=rollforward_basis)):
            raise ValueError('Состав или исходные значения изменились после приёмки')
        return prior
    result={'review_sha256':digest,'review':review,'reference':reference,'changes':changes,
            'document_id':document['id'],'company_id':document['company_id'],
            'period_start':document['period_start'],'period_end':document['period_end'],'period_type':document['period_type'],
            'reviewed_at_utc':datetime.now(timezone.utc).isoformat(),'source_numbers_modified':False,
            'comparability_approved':False,'financial_audit_complete':False,
            **({'source_recognition':recognition} if recognition=='native' or general else {}),
            'structure_basis':structure.basis if structure else None,
            **({'rollforward_scope_basis':rollforward_basis} if version in (6,7,8,9,10) else {}),
            **({'source_review_mode':'general'} if general else {}),
            'limitation':('Подтверждены только выбранные определения и точность исходных строк в ограниченном составе агрегата движения. Полнота всех примечаний, денежные/долговые алиасы и сопоставимость не одобрены.' if version in (6,7,8,9,10) else
                f'Подтверждена точность выбранных исходных {"OCR" if recognition=="ocr" else "native"}-значений. Полнота сверок, экономический смысл и сопоставимость этим решением не одобрены.')}
    for change in changes:
        conn.execute("UPDATE source_values SET check_status='проверено_вручную' WHERE id=?",(change['source_id'],))
    conn.execute('INSERT INTO meta(key,value) VALUES (?,?)',(meta_key,json.dumps(result,ensure_ascii=False,sort_keys=True)))
    return result


def apply_ocr_source_review(conn,pdf,reference,review):
    """v2 — просмотренные таблицы; v5 — адресная визуальная приёмка OCR без каталога PDF."""
    version=review.get('version')
    if type(version) is not int or version not in (2,5,7,8):
        raise ValueError('Неизвестная версия приёмки OCR-источников')
    return _apply_source_review(conn,pdf,reference,review,recognition='ocr',version=version,meta_prefix='ifrs_ocr_review')


def apply_native_source_review(conn,pdf,reference,review):
    """v3 — таблицы; v4 — общий валидатор; v6 — определения движения; v9 — состав native-матрицы."""
    version=review.get('version')
    if type(version) is not int or version not in (3,4,6,9,10):
        raise ValueError('Неизвестная версия приёмки native-источников')
    return _apply_source_review(conn,pdf,reference,review,recognition='native',version=version,meta_prefix='ifrs_source_review')

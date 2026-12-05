"""Неизменяемые адресные решения о сопоставимости; финансовые числа/статусы не меняются."""

import hashlib
import json
from datetime import datetime, timezone

from agent.extract.ocr_review import reference_sha256
from agent.extract.restatements import original_status
from agent.extract.schemas import _keys, citation

PREFIX='ifrs_comparability_review:'
TOPICS={'accounting_policy','perimeter','definition','presentation','restatement','ifrs16','ifrs18','cash_flow'}
FIELDS=('id','company_id','item_id','value','value_norm','unit','currency','period_start','period_end',
        'period_type','standard','scope','segment_name','document_id','check_status','cash_flow_section',
        'location','sha256','url')
REPORTED_BASIS='reported_annual_revenue'
REPORTED_METHOD='reported-annual-revenue-v1'
REPORTED_NOTE='Рост по годовым колонкам выбранного отчёта включает отражённые в них изменения состава группы; органический рост требует отдельной проверки.'


def _reported_pair(conn,pdfs,review,snapshots,evidence):
    """Допуск только одной пары годовых колонок выручки одного опубликованного выпуска."""
    if (review['comparison_basis']!=REPORTED_BASIS or review['methodology_version']!=REPORTED_METHOD
            or review['item_id']!='revenue' or review['scope']!='group' or len(snapshots)!=2
            or len({s['document_id'] for s in snapshots})!=1 or len({s['sha256'] for s in snapshots})!=1
            or not isinstance(review['limitations'],list) or not review['limitations']
            or any(not isinstance(text,str) or not text.strip() for text in review['limitations'])):
        raise ValueError('Допуск опубликованного роста требует одной годовой пары выручки группы и явных ограничений')
    from agent.checks.document import load_document
    pdf=pdfs[snapshots[0]['sha256']]
    document,checked=load_document(conn,pdf,review['ticker'])
    facts={proof['source_id']:fact for fact,proof in checked}
    selected=[facts[s['id']] for s in snapshots]
    ordered=sorted(selected,key=lambda fact:fact.end)
    if (document['period_type']!='FY' or document['period_end']!=str(ordered[-1].end)
            or ordered[-1].end.year!=ordered[0].end.year+1
            or any(f.statement!='income' or f.start is None or
                   str(f.start)!=f'{f.end.year}-01-01' or str(f.end)!=f'{f.end.year}-12-31' for f in selected)):
        raise ValueError('Допуск ограничен текущим и предыдущим полными годами одного годового отчёта')
    addresses={(f.evidence.page,f.evidence.start_line,f.evidence.end_line,f.original_name,f.unit) for f in selected}
    if len(addresses)!=1 or selected[0].evidence.start_line is None:
        raise ValueError('Опубликованная пара должна находиться в одной исходной строке ОПУ и одной единице')
    first=selected[0].evidence
    if not any(proof['topic']=='definition' and proof['page']==first.page and
               proof['start_line'] is not None and proof['start_line']<=first.start_line<=first.end_line<=proof['end_line']
               and all(str(f.end.year) in proof['quote'] for f in selected) for proof in evidence):
        raise ValueError('Определение опубликованной пары требует цитаты строки ОПУ вместе с обоими годами')


def _source(conn,source_id):
    row=conn.execute('SELECT s.*,d.sha256,d.url FROM source_values_current s '
                     'JOIN documents d ON d.id=s.document_id WHERE s.id=?',(source_id,)).fetchone()
    if not row:
        raise ValueError('Источник отсутствует или заменён пересчитанной версией')
    original_status(conn,row)
    location=json.loads(row['location'])
    extraction=json.loads(conn.execute('SELECT value FROM meta WHERE key=?',
        (f"ifrs_extraction:{row['document_id']}:{location['extraction_sha256']}",)).fetchone()['value'])
    if row['check_status']=='проверено_авто' and extraction['statuses'][location['fact_index']]!='проверено_авто':
        raise ValueError('Автоматический статус не подтверждён исходными финансовыми проверками')
    from agent.extract.document_policy import load_document_policies
    policies=load_document_policies(conn,row['document_id'])
    result={**{k:row[k] for k in FIELDS},'document_policy_review_ids':sorted(p['meta_key'] for p in policies)}
    if row['check_status']=='проверено_вручную':
        journals=[]
        for saved in conn.execute("SELECT key,value FROM meta WHERE key LIKE 'ifrs_ocr_review:%' OR key LIKE 'ifrs_source_review:%'"):
            record=json.loads(saved['value'])
            if any(change['source_id']==source_id for change in record['changes']):
                journals.append({'meta_key':saved['key'],'record_sha256':hashlib.sha256(saved['value'].encode()).hexdigest()})
        result['financial_source_review_ids']=sorted(journals,key=lambda r:r['meta_key'])
    return result


def apply_comparability_review(conn,pdfs,review):
    """Вызывается явно после анализа раскрытий, никогда не вызывается загрузкой/арифметикой."""
    fields={'version','ticker','reviewer','reason','decision','scope','segment_name','item_id',
                  'accounting_basis','perimeter_basis','methodology_version','source_context_reviewed',
                  'observations','evidence'}
    if review.get('version')==2:fields.update(('comparison_basis','limitations'))
    _keys(review,fields)
    if (type(review['version']) is not int or review['version'] not in (1,2)
            or review['source_context_reviewed'] is not True
            or review['decision'] not in ('approved','not_comparable','insufficient_data')
            or not all(isinstance(review[k],str) and review[k].strip() for k in ('ticker','reviewer','reason','item_id'))
            or review['scope'] not in ('group','segment')
            or (review['scope']=='segment') != bool(review['segment_name'])):
        raise ValueError('Нужно адресное решение об учётной базе, периметре и определении статьи')
    if review['decision']=='approved' and not all(isinstance(review[k],str) and review[k].strip()
            for k in ('accounting_basis','perimeter_basis','methodology_version')):
        raise ValueError('Одобрение требует подтверждённых трёх оснований сравнения')
    selected=review['observations']
    if not isinstance(selected,list) or not 2<=len(selected)<=100:
        raise ValueError('Нужно от двух до ста явно выбранных исходных наблюдений')
    company=conn.execute('SELECT id FROM companies WHERE ticker=?',(review['ticker'],)).fetchone()
    if not company:raise ValueError('Компания отсутствует в БД')
    snapshots=[];seen=set()
    for chosen in selected:
        _keys(chosen,{'source_id','pdf_sha256','normalized_value'})
        if type(chosen['source_id']) is not int or chosen['source_id'] in seen:
            raise ValueError('Неверный или повторный идентификатор источника')
        seen.add(chosen['source_id']);source=_source(conn,chosen['source_id'])
        if (source['company_id']!=company['id'] or source['item_id']!=review['item_id']
                or source['standard']!='IFRS' or source['currency']!='RUB'
                or source['scope']!=review['scope'] or source['segment_name']!=review['segment_name']
                or source['sha256']!=chosen['pdf_sha256'] or source['value_norm']!=chosen['normalized_value']):
            raise ValueError('Решение относится к другой статье/версии/компании/охвату или числу')
        if review['decision']=='approved' and source['check_status'] not in ('проверено_авто','проверено_вручную'):
            raise ValueError('Сопоставимость не одобряет финансовое расхождение или непроверенную сумму')
        snapshots.append(source)
    if len({(s['period_start'],s['period_end']) for s in snapshots})<2:
        raise ValueError('Подтверждение одной даты не является сопоставимостью периодов')
    if len({s['cash_flow_section'] for s in snapshots})!=1:
        raise ValueError('Сравнение смешивает разные классификации денежных потоков')
    evidence=[];topics=set();covered=set();topics_by_pdf={}
    if not isinstance(review['evidence'],list) or not review['evidence']:
        raise ValueError('Нужны исходные раскрытия для решения')
    for entry in review['evidence']:
        _keys(entry,{'pdf_sha256','topic','evidence'})
        digest=entry['pdf_sha256'];topic=entry['topic']
        if digest not in pdfs or pdfs[digest].sha256!=digest or topic not in TOPICS:
            raise ValueError('Неизвестные PDF или тема подтверждения')
        proof=citation(entry['evidence'],{p.number:p for p in pdfs[digest].pages},max_lines=80,max_chars=12000)
        if review['version']==2 and next(p for p in pdfs[digest].pages if p.number==proof.page).method!='native':
            raise ValueError('Опубликованная годовая пара требует native-раскрытий')
        evidence.append({'pdf_sha256':digest,'topic':topic,'page':proof.page,'quote':proof.quote,
                         'start_line':proof.start_line,'end_line':proof.end_line})
        topics.add(topic);covered.add(digest);topics_by_pdf.setdefault(digest,set()).add(topic)
    if not {s['sha256'] for s in snapshots} <= covered:
        raise ValueError('Не просмотрены раскрытия каждой выбранной версии PDF')
    if review['decision']=='approved' and any(not {'accounting_policy','perimeter','definition'} <= topics_by_pdf.get(s['sha256'],set()) for s in snapshots):
        raise ValueError('Нужны отдельные подтверждения политики, периметра и определения статьи')
    if review['version']==2:
        _reported_pair(conn,pdfs,review,snapshots,evidence)
    if review['decision']=='approved':
        from agent.checks.document import _verify_ocr_review
        for source in snapshots:
            if source['check_status']=='проверено_вручную':
                _verify_ocr_review(conn,pdfs[source['sha256']],source['id'])
        from agent.extract.document_policy import load_document_policies
        policies=[p['policy'] for s in snapshots for p in load_document_policies(conn,s['document_id'])]
        adoptions={p['ifrs18']['adoption'] for p in policies}
        if 'adopted' in adoptions and adoptions!={'adopted'}:
            if any(not {'ifrs18','restatement','presentation','cash_flow'}<=topics_by_pdf.get(s['sha256'],set()) for s in snapshots):
                raise ValueError('Переход IFRS 18 требует отдельной сверки представления, сравнительных данных и ОДДС каждой версии PDF')
    payload={'review':review,'snapshots':snapshots,'evidence':evidence}
    digest=reference_sha256(payload);key=PREFIX+digest
    old=conn.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
    if old:
        result=json.loads(old['value'])
        if result['payload']!=payload:raise ValueError('Журнал решения изменился')
        return result
    result={'review_sha256':digest,'payload':payload,'decision':review['decision'],
            'reviewed_at_utc':datetime.now(timezone.utc).isoformat(),'source_numbers_modified':False,
            'source_financial_statuses_modified':False}
    conn.execute('INSERT INTO meta(key,value) VALUES (?,?)',(key,json.dumps(result,ensure_ascii=False,sort_keys=True)))
    return result


def comparability_for_sources(conn,source_ids):
    """Только читает журнал. Устаревшее/противоречивое решение блокирует весь выбранный набор."""
    wanted=set(source_ids);choices={}
    for saved in conn.execute('SELECT key,value FROM meta WHERE key LIKE ?',(PREFIX+'%',)):
        record=json.loads(saved['value']);payload=record['payload'];digest=reference_sha256(payload)
        if (saved['key']!=PREFIX+digest or record['review_sha256']!=digest
                or record['decision']!=payload['review']['decision']):
            raise ValueError('Контрольная сумма решения о сопоставимости изменилась')
        snapshots=payload['snapshots'];affected=wanted & {s['id'] for s in snapshots}
        if not affected:continue
        valid=True
        try:
            current=[_source(conn,s['id']) for s in snapshots]
            if record['decision']!='approved':
                # Older unresolved decisions remain unresolved; a new financial
                # journal field cannot turn them into approval or erase their reason.
                for now,previous in zip(current,snapshots):
                    if 'financial_source_review_ids' not in previous:
                        now.pop('financial_source_review_ids',None)
            valid=all(now==previous for now,previous in zip(current,snapshots))
        except ValueError:
            valid=False
        review=payload['review']
        if valid and record['decision']=='approved':
            basis={k:review[k] for k in ('accounting_basis','perimeter_basis','methodology_version')}
            basis.update(comparison_evidence=PREFIX+digest,comparison_issue=None,comparability_review_ids=(PREFIX+digest,))
            if review['version']==2:
                basis.update(comparison_basis=review['comparison_basis'],comparison_metric_ids=('revenue_yoy',),
                             comparison_notes=(REPORTED_NOTE,*review['limitations']))
        else:
            issue=review['reason'] if valid else 'Решение о сопоставимости устарело: исходный набор/статус изменился'
            basis={'accounting_basis':None,'perimeter_basis':None,'methodology_version':None,
                   'comparison_evidence':PREFIX+digest,'comparison_issue':issue,'comparability_review_ids':()}
        for source_id in affected:choices.setdefault(source_id,[]).append(basis)
    result={}
    for source_id,decisions in choices.items():
        meanings={(d['accounting_basis'],d['perimeter_basis'],d['methodology_version'],d['comparison_issue'],
                   d.get('comparison_basis'),d.get('comparison_metric_ids')) for d in decisions}
        if len(meanings)>1:
            result[source_id]={'accounting_basis':None,'perimeter_basis':None,'methodology_version':None,
                               'comparison_evidence':None,'comparison_issue':'Противоречивые решения о сопоставимости: требуется отдельный разбор','comparability_review_ids':()}
        else:
            result[source_id]={**decisions[0],'comparability_review_ids':tuple(sorted({review_id for d in decisions for review_id in d['comparability_review_ids']}))}
    return result

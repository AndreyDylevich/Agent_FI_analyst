"""Explicit full-total-equity-bridge admission after separate source accuracy review."""
import hashlib,json
from datetime import datetime,timezone

from agent.extract import equity_coverage,equity_money
from agent.extract.schemas import _keys

PREFIX='ifrs_equity_composition_review:'


def apply_review(conn,pdf,review):
    """Caller supplies a transaction. No source amount/status is changed by this decision."""
    fields={'version','ticker','reviewer','reason','pdf_sha256','source_run_sha256','composition_sha256',
        'window','source_composition_reviewed','components_and_subtotals_reviewed'}
    if review.get('version')==2:fields=fields|{'reported_other_aggregate_confirmed'}
    _keys(review,fields);_keys(review['window'],{'page','start','end'})
    if type(review['window']['page']) is not int or review['window']['page']<1:raise ValueError('Literal physical page required')
    if (type(review['version']) is not int or review['version'] not in (1,2)
            or review['source_composition_reviewed'] is not True or review['components_and_subtotals_reviewed'] is not True
            or any(not isinstance(review[k],str) or not review[k].strip() for k in ('ticker','reviewer','reason'))
            or review['pdf_sha256']!=pdf.sha256):raise ValueError('Explicit original-source equity composition decision required')
    documents=conn.execute('SELECT d.* FROM documents d JOIN companies c ON c.id=d.company_id WHERE d.sha256=? AND c.ticker=?',
        (pdf.sha256,review['ticker'])).fetchall()
    if len(documents)!=1:raise ValueError('Unique original equity document required')
    document=documents[0];run_key=f"ifrs_extraction:{document['id']}:{review['source_run_sha256']}"
    raw=conn.execute('SELECT value FROM meta WHERE key=?',(run_key,)).fetchone()
    if raw is None or hashlib.sha256(raw['value'].encode()).hexdigest()!=review['source_run_sha256']:
        raise ValueError('Original equity extraction journal checksum differs')
    run=json.loads(raw['value']);equity_coverage.verify_saved_run(run,pdf)
    scope=run.get('text_processing',{}).get('equity_composition_scope')
    if not scope or scope['sha256']!=review['composition_sha256']:
        raise ValueError('Decision belongs to another complete source composition')
    windows=[w for w in scope['composition']['windows'] if {k:w[k] for k in ('page','start','end')}==review['window']]
    if len(windows)!=1 or not windows[0]['composition_candidate_complete']:
        raise ValueError('Complete unique source composition window required')
    window=windows[0]
    others=[n for n in window['nodes'] if n['kind']=='other_reported']
    if others and (scope['version'] not in (3,4) or review['version']!=2 or review.get('reported_other_aggregate_confirmed') is not True):
        raise ValueError('Reported other aggregate requires its separate explicit as-reported definition decision')
    if review['version']==2 and (not others or review['reported_other_aggregate_confirmed'] is not True):
        raise ValueError('Other-aggregate decision must cover an actual reported other source row')
    from agent.checks.document import _fact
    facts=tuple(_fact(f) for f in run['facts']);checks=[c for c in equity_money.candidate_checks(facts,scope)
        if c.basis['source_window']==review['window']]
    if (len(checks)!=len(window['graph']['edges']) or any(c.result.status!='пройдено' for c in checks)
            or sum(c.rule=='equity_composition_closure' for c in checks)!=1):
        raise ValueError('Every disclosed subtotal and complete closing identity must pass without missing terms')
    required=[]
    for node in window['nodes']:
        if node['kind'] in ('owner_heading','comprehensive_heading'):continue
        indices=equity_money._node_indices(node,window,facts,composition_version=scope['version'])
        if len(indices)!=1:raise ValueError('Every source movement requires exactly one bound monetary fact')
        required.append(indices[0])
    from agent.extract.restatements import original_status
    from agent.extract.rollforward_review import source_review_issue
    rows=conn.execute('SELECT * FROM source_values_current WHERE document_id=? ORDER BY id',(document['id'],)).fetchall()
    cache={};source_ids=[];verified_accuracy_ids=set()
    for index in required:
        matches=[r for r in rows if json.loads(r['location']).get('extraction_sha256')==review['source_run_sha256']
            and json.loads(r['location']).get('fact_index')==index]
        if len(matches)!=1:raise ValueError('Missing or repeated current source fact for a complete equity row')
        row=matches[0]
        status=original_status(conn,row,verification_cache=cache)
        if (row['check_status'] not in ('проверено_авто','проверено_вручную')
                or status not in ('проверено_авто','проверено_вручную')
                or source_review_issue(conn,row,cache=cache) is not None):
            raise ValueError('Separate source accuracy admission is required before complete equity composition admission')
        if row['standard']!='IFRS' or row['scope']!='group' or row['segment_name'] is not None or row['currency']!='RUB':
            raise ValueError('Equity composition cannot mix currencies, segments or source scopes')
        if row['check_status']=='проверено_вручную':
            from agent.checks.document import _verify_ocr_review
            _verify_ocr_review(conn,pdf,row['id'],verified_accuracy_ids)
        source_ids.append(row['id'])
    digest=equity_coverage._digest(review);key=PREFIX+digest
    body={'version':1,'review_sha256':digest,'review':review,'document_id':document['id'],
        'company_id':document['company_id'],'source_ids':source_ids,'fact_indices':required,
        'passed_identities':[{'rule':c.rule,'start':c.start,'end':c.end,'result':str(c.result.status)} for c in checks],
        'complete_total_equity_bridge_admitted':True,'source_values_modified':False,
        'source_statuses_modified':False,'comparability_approved':False,'full_financial_report_accepted':False}
    if review['version']==2:
        body.update(reported_other_aggregates=[{'source_node':n['id'],'kind':'other_reported','economic_components_inferred':False} for n in others],
                    other_content_or_comparability_approved=False)
    existing=conn.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
    if existing:
        saved=json.loads(existing['value'])
        if {k:v for k,v in saved.items() if k!='reviewed_at'}!=body:raise ValueError('Saved full equity admission journal differs')
        return saved
    body['reviewed_at']=datetime.now(timezone.utc).isoformat()
    conn.execute('INSERT INTO meta(key,value) VALUES (?,?)',(key,json.dumps(body,ensure_ascii=False,sort_keys=True)))
    return body


def load_admitted(conn,pdf,ticker):
    """Revalidate existing journals only; safe on a read-only connection."""
    result=[]
    for row in conn.execute('SELECT key,value FROM meta WHERE key LIKE ?',(PREFIX+'%',)):
        saved=json.loads(row['value'])
        if saved.get('review',{}).get('ticker')!=ticker or saved['review']['pdf_sha256']!=pdf.sha256:continue
        if row['key']!=PREFIX+equity_coverage._digest(saved['review']):raise ValueError('Equity admission key differs')
        decision=apply_review(conn,pdf,saved['review'])
        if decision!=saved:raise ValueError('Equity admission changed on read')
        result.append(decision)
    return result

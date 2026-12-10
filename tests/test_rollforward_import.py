"""Импорт и финансовый допуск движения на общем синтетическом PDF без компаний/PDF-профилей."""
import hashlib,json,shutil
from copy import deepcopy
from dataclasses import replace

import pytest
from agent import config,db
from agent.checks.document import load_document
from agent.extract import rollforward_import as imported,rollforward_mapping as mapping
from agent.extract.llm import Completion
from agent.extract.ocr_review import reference_sha256
from agent.extract.ocr_source_review import apply_native_source_review
from agent.extract.restatements import original_status
from agent.extract.rollforward_review import audit_rollforwards,source_review_issue
from agent.extract.store import store_extraction
from agent.metrics.data import load_facts
from tests.test_rollforward_mapping import build


@pytest.fixture
def source(tmp_path):
    pdf,inventory,selections,folder,kwargs=build(tmp_path)
    class Provider:
        def extract(self,*args):return Completion(json.dumps({'selections':next(iter(selections.values()))}),'test',1)
    root=tmp_path/'portable';mapping.run_mapping(folder,Provider(),pdf=pdf,output=root/'mapping',**kwargs)
    shutil.copytree(folder,root/'source_revalidation')
    bundle=imported.load_bundle(root,source_url='https://example.test/annual.pdf',**kwargs)
    return pdf,bundle,root,kwargs


def save(conn,pdf,bundle):return imported.store_rollforward_mapping(conn,pdf,bundle,name='Тест',local_path='synthetic.pdf')
def dump(conn):return '\n'.join(conn.iterdump())


def test_legacy_bundle_keeps_original_dictionary_system_and_review_after_v2(tmp_path):
    pdf,_,selections,folder,kwargs=build(tmp_path)
    class Provider:
        def extract(self,*args):return Completion(json.dumps({'selections':next(iter(selections.values()))}),'legacy-test',1)
    root=tmp_path/'legacy';mapping.run_mapping(folder,Provider(),pdf=pdf,output=root/'mapping',mapping_version=1,**kwargs)
    shutil.copytree(folder,root/'source_revalidation')
    bundle=imported.load_bundle(root,source_url='https://example.test/annual.pdf',**kwargs)
    assert json.loads(bundle['mapping_report_json'])['version']==1
    assert bundle['mapping_system']==mapping.LEGACY_SYSTEM and len(bundle['dictionary'])==9
    conn=db.init_db(tmp_path/'legacy.db')
    with conn:receipt=save(conn,pdf,bundle)
    reference,review=decision(pdf,bundle)
    with conn:apply_native_source_review(conn,pdf,reference,review)
    facts=load_facts(conn,company_id=receipt['company_id'],standard='IFRS',scope='group',segment_name=None,line_items=config.line_items())
    assert len(facts)==7 and all(f.source_issue is None for f in facts)
    before=dump(conn)
    with conn:assert save(conn,pdf,bundle)['repeated']
    assert dump(conn)==before
    changed=deepcopy(bundle);changed['dictionary']=mapping.mapping_items('debt',2)
    with pytest.raises(ValueError):imported.verify_envelope(changed)
    conn.close()


def decision(pdf,bundle):
    report=json.loads(bundle['mapping_report_json']);table=report['source_inventory']['tables'][0]
    amounts={('rf_debt_opening','2022'):('100','100000000'),('rf_debt_opening','2021'):('90','90000000'),
        ('rf_debt_proceeds','2022'):('20','20000000'),('rf_debt_proceeds','2021'):('19','19000000'),
        ('rf_debt_fx','2022'):('-1','-1000000'),('rf_debt_fx','2021'):('-2','-2000000'),('rf_debt_closing','2022'):('119','119000000'),('rf_debt_closing','2021'):('107','107000000')}
    rows=[]
    for c in report['candidate_facts']:
        fact=c['fact'];row={k:fact[k] for k in ('item_id','statement','cash_flow_section','original_name','raw_value','column_header','start','end')}
        value,normalized=amounts[c['item_id'].replace('_opening_at_period_start','_opening'),c['year']]
        row.update(value=value,normalized_value=normalized,status='не_проверено',evidence={k:fact['evidence'][k] for k in ('page','start_line','end_line')},
            unit_evidence={k:fact['unit_evidence'][k] for k in ('page','start_line','end_line')});rows.append(row)
    reference={'pdf_sha256':pdf.sha256,'source_url':bundle['source_url'],'unit':'млн руб.','rows':rows}
    def evidence(start,end):return {'page':2,'start_line':start,'end_line':end,'quote':'\n'.join(pdf.pages[1].text.splitlines()[start-1:end])}
    scope={'import_fingerprint':imported.import_fingerprint(bundle),'table':mapping.table_key(table),'aggregate_scope':'disclosed_borrowings',
        'composition_reason':'Только раскрытый агрегат примечания, без подмены общим долгом и ОДДС','usage':'source_rollforward_only',
        'limitations':['Нет допуска сопоставимости/полноты всех примечаний; пропуски не нули'],
        'evidence':[evidence(3,3),evidence(table['region']['year_line'],table['region']['end_line'])],
        'definitions':[{'source_row_id':link['source_row_id'],'item_id':link['item_id'],'reason':'Полная исходная подпись и отдельное определение'} for link in report['row_links']]}
    review={'version':6,'ticker':'TEST','reviewer':'Независимый синтетический тест','reason':'Только выбранные определения и точность исходных значений',
        'pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(reference),'reviewed_pages':[1,2],
        'source_context_reviewed':True,'standard':'IFRS','scope':'group','selected_observations':[{k:r[k] for k in ('item_id','statement','start','end')} for r in rows],
        'rollforward_scopes':[scope]}
    return reference,review


@pytest.mark.parametrize('tamper',[None,'sql_kind','binding','date'])
def test_literal_stock_keeps_journal_at_date_and_sql_reporting_context_without_date_shift(tmp_path,tamper):
    from tests.test_ifrs_debt_movement import literal_rollforward
    from agent.extract import rollforward_inventory as inventory
    pdf,_,data,options=literal_rollforward();kwargs={k:v for k,v in options.items() if k!='context'};kwargs['topic']='debt'
    class Source:
        def extract(self,*args):return Completion(json.dumps(data),'synthetic-source',1)
    root=tmp_path/'literal';inventory.run_rollforward_inventory(pdf,Source(),output=root/'source_revalidation',**kwargs)
    table=inventory.verify_saved_report(root/'source_revalidation',pdf,**kwargs)['tables'][0]
    ids=iter(('rf_debt_opening_at_period_start','rf_debt_proceeds','rf_debt_fx','rf_debt_closing'))
    choices={k:{'item_id':next(ids),'relation':'exact','reason':'Точная подпись'} for k in mapping.money_rows(table)}
    class Classifier:
        def extract(self,*args):return Completion(json.dumps({'selections':choices}),'synthetic-mapping',1)
    mapping.run_mapping(root/'source_revalidation',Classifier(),pdf=pdf,output=root/'mapping',**kwargs)
    bundle=imported.load_bundle(root,source_url='https://example.test/annual.pdf',**kwargs);conn=db.init_db(tmp_path/'literal.db')
    with conn:receipt=save(conn,pdf,bundle)
    rows=conn.execute("SELECT * FROM source_values WHERE item_id='rf_debt_opening_at_period_start' ORDER BY id").fetchall()
    assert len(rows)==2 and all(r['period_type']=='FY' and r['period_end'].endswith('-01-01') for r in rows)
    for r in rows:
        loc=json.loads(r['location']);assert loc['stock_period_binding']=={'version':1,'source_period_type':'AT_DATE','stored_period_type':'FY','literal_stock_date':r['period_end']}
        assert original_status(conn,r)=='не_проверено'
    loaded=load_document(conn,pdf,'TEST')[1]
    assert all(entry[0].period_type=='AT_DATE' for entry in loaded if entry[0].item_id=='rf_debt_opening_at_period_start')
    reference,review=decision(pdf,bundle)
    with conn:apply_native_source_review(conn,pdf,reference,review)
    assert audit_rollforwards(conn,pdf,'TEST')['summary']=={'пройдено':2}
    snapshot=dump(conn)
    with conn:assert save(conn,pdf,bundle)['repeated']
    assert dump(conn)==snapshot
    if tamper:
        row=rows[0];loc=json.loads(row['location'])
        if tamper=='sql_kind':conn.execute("UPDATE source_values SET period_type='Q1' WHERE id=?",(row['id'],))
        elif tamper=='binding':loc.pop('stock_period_binding');conn.execute('UPDATE source_values SET location=? WHERE id=?',(json.dumps(loc),row['id']))
        else:conn.execute("UPDATE source_values SET period_end='2021-12-31' WHERE id=?",(row['id'],))
        with pytest.raises(ValueError):load_document(conn,pdf,'TEST')
    conn.close()


def test_portable_import_and_idempotency_keep_raw_signed_stock_flow_and_unchecked_status(source,tmp_path):
    pdf,bundle,root,_=source;path=tmp_path/'import.db';conn=db.init_db(path)
    with conn:first=save(conn,pdf,bundle)
    assert first['inserted']==7 and not first['financial_statuses_promoted']
    rows=conn.execute('SELECT * FROM source_values ORDER BY id').fetchall()
    assert all(original_status(conn,r)==r['check_status']=='не_проверено' for r in rows)
    assert any(r['period_start'] is None and r['period_end']=='2020-12-31' for r in rows)
    assert any(r['value_norm']=='-2000000' and json.loads(r['location'])['raw_value']=='(2)' for r in rows)
    shutil.rmtree(root)
    assert len(load_document(conn,pdf,'TEST')[1])==7
    snapshot=path.read_bytes();before=dump(conn)
    with conn:assert save(conn,pdf,bundle)['repeated']
    assert dump(conn)==before and path.read_bytes()==snapshot
    assert conn.execute('SELECT count(*) FROM metric_values').fetchone()[0]==0
    facts=load_facts(conn,company_id=first['company_id'],standard='IFRS',scope='group',segment_name=None,line_items=config.line_items())
    assert len(facts)==7 and all(f.source_issue for f in facts)
    conn.close()


@pytest.mark.parametrize('bad',['hash','raw','amount','date','unit','item','status','scope','dictionary','missing_row','source'])
def test_tampered_bundle_is_rejected_without_writing(source,tmp_path,bad):
    pdf,bundle,_,_=source;bundle=deepcopy(bundle)
    if bad=='hash':bundle['mapping_report_sha256']='f'*64
    elif bad=='raw':bundle['mapping_records'][0]['content']+=' '
    elif bad=='dictionary':bundle['dictionary']['rf_debt_opening']['sign']='outflow'
    else:
        report=json.loads(bundle['mapping_report_json']);c=report['candidate_facts'][0]
        if bad=='amount':c['fact']['normalized']='1'
        if bad=='date':c['fact']['end']='2022-12-31'
        if bad=='unit':c['fact']['unit']='руб.'
        if bad=='item':c['fact']['item_id']='rf_lease_opening'
        if bad=='status':c['check_status']='проверено_авто'
        if bad=='scope':report['financial_scope_reviewed']=True
        if bad=='missing_row':report['candidate_facts'].pop()
        if bad=='source':report['source_inventory']['tables'][0]['rows'][0]['values']['2022']='1'
        bundle['mapping_report_json']=json.dumps(report);bundle['mapping_report_sha256']=hashlib.sha256(bundle['mapping_report_json'].encode()).hexdigest()
    conn=db.init_db(tmp_path/'bad.db');before=dump(conn)
    with pytest.raises((ValueError,KeyError)):
        with conn:save(conn,pdf,bundle)
    assert dump(conn)==before;conn.close()


def test_savepoint_rolls_back_rows_and_conflicting_prior_status(source,tmp_path):
    pdf,bundle,_,kwargs=source;conn=db.init_db(tmp_path/'rollback.db');run=imported.replay_bundle(pdf,bundle)
    other=replace(run,facts=(replace(run.facts[0],value=run.facts[0].value+1,normalized=run.facts[0].normalized+1000000),),statuses=('не_проверено',))
    with conn:store_extraction(conn,other,ticker='TEST',name='Тест',source_url=bundle['source_url'],period=kwargs['period'],local_path='fake.pdf')
    conn.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON meta WHEN NEW.key LIKE 'rollforward_mapping_import:%' BEGIN SELECT RAISE(ABORT,'receipt failure'); END")
    before=dump(conn)
    with pytest.raises(Exception):save(conn,pdf,bundle)
    assert dump(conn)==before;conn.close()


def test_financial_definition_review_is_separate_and_missing_bridge_stays_insufficient(source,tmp_path):
    pdf,bundle,_,_=source;conn=db.init_db(tmp_path/'review.db')
    with conn:receipt=save(conn,pdf,bundle)
    reference,review=decision(pdf,bundle)
    before=audit_rollforwards(conn,pdf,'TEST');assert before['summary']=={'недостаточно_данных':2}
    with conn:accepted=apply_native_source_review(conn,pdf,reference,review)
    assert len(accepted['changes'])==7 and accepted['rollforward_scope_basis'][0]['usage']=='source_rollforward_only'
    after=audit_rollforwards(conn,pdf,'TEST');assert after['summary']=={'недостаточно_данных':1,'пройдено':1}
    assert after['checks'][0]['source_missing_rows']==['p2_l8']
    facts=load_facts(conn,company_id=receipt['company_id'],standard='IFRS',scope='group',segment_name=None,line_items=config.line_items())
    assert all(f.check_status=='проверено_вручную' and f.source_issue is None for f in facts)
    before=dump(conn)
    with conn:
        assert apply_native_source_review(conn,pdf,reference,review)==accepted
        assert save(conn,pdf,bundle)['repeated']
    assert dump(conn)==before
    conn.close()


@pytest.mark.parametrize('bad',['legacy','no_scope','wrong_scope','alias','no_reason','omit_definition','wrong_item','bad_quote','other_note','no_table','unseen_page','reference_amount'])
def test_financial_review_rejects_missing_scope_wrong_meaning_and_source_shortcuts(source,tmp_path,bad):
    pdf,bundle,_,_=source;conn=db.init_db(tmp_path/'reject.db')
    with conn:save(conn,pdf,bundle)
    reference,review=decision(pdf,bundle);scope=review['rollforward_scopes'][0]
    if bad=='legacy':review['version']=4;review.pop('rollforward_scopes')
    if bad=='no_scope':review['rollforward_scopes']=[]
    if bad=='wrong_scope':scope['aggregate_scope']='lease_liabilities'
    if bad=='alias':scope['usage']='total_debt'
    if bad=='no_reason':scope['composition_reason']=''
    if bad=='omit_definition':scope['definitions'].pop()
    if bad=='wrong_item':scope['definitions'][0]['item_id']='rf_lease_opening'
    if bad=='bad_quote':scope['evidence'][0]['quote']+=' changed'
    if bad=='other_note':scope['evidence'][0].update(page=1,start_line=1,end_line=1,quote=pdf.pages[0].text)
    if bad=='no_table':scope['evidence'].pop()
    if bad=='unseen_page':review['reviewed_pages']=[1]
    if bad=='reference_amount':reference['rows'][0]['value']='1';review['reference_sha256']=reference_sha256(reference)
    before=dump(conn)
    with pytest.raises(ValueError):
        with conn:apply_native_source_review(conn,pdf,reference,review)
    assert dump(conn)==before;conn.close()


@pytest.mark.parametrize('bad',['auto','manual','changed_decision','changed_basis'])
def test_sql_status_and_tampered_definition_decision_cannot_grant_financial_admission(source,tmp_path,bad):
    pdf,bundle,_,_=source;conn=db.init_db(tmp_path/'status.db')
    with conn:save(conn,pdf,bundle)
    if bad in ('auto','manual'):
        conn.execute('UPDATE source_values SET check_status=?',('проверено_авто' if bad=='auto' else 'проверено_вручную',))
    else:
        reference,review=decision(pdf,bundle)
        with conn:apply_native_source_review(conn,pdf,reference,review)
        saved=conn.execute("SELECT key,value FROM meta WHERE key LIKE 'ifrs_source_review:%'").fetchone();record=json.loads(saved['value'])
        if bad=='changed_decision':record['review']['rollforward_scopes'][0]['usage']='total_debt'
        else:record['rollforward_scope_basis'][0]['aggregate_scope']='lease_liabilities'
        conn.execute('UPDATE meta SET value=? WHERE key=?',(json.dumps(record),saved['key']))
    row=conn.execute('SELECT * FROM source_values ORDER BY id LIMIT 1').fetchone()
    if bad=='manual':assert source_review_issue(conn,row)
    else:
        with pytest.raises(ValueError):source_review_issue(conn,row)
    with pytest.raises(ValueError):load_document(conn,pdf,'TEST')
    conn.close()


def test_import_cli_bad_pdf_is_rejected_before_database_creation(source,tmp_path,monkeypatch):
    from agent.tools import import_ifrs_rollforward as cli
    pdf,_,root,_=source
    company={'ticker':'TEST','legal_name':'Тест','document_identity_token':'Тест','ir_pages':[{'url':'https://example.test/ir','allowed_hosts':['example.test']}]}
    entry={'ticker':'TEST','expected_year':2022,'pdf_sha256':pdf.sha256,'source_url':'https://example.test/annual.pdf','source_page':'https://example.test/ir'}
    manifest=tmp_path/'manifest.json';manifest.write_text(json.dumps({'documents':[entry]}));monkeypatch.setattr(cli,'MANIFEST',manifest)
    real=config.load;monkeypatch.setattr(cli.config,'load',lambda name:{'companies':[company]} if name=='watchlist' else real(name))
    bad=tmp_path/'bad.pdf';bad.write_bytes(b'%PDF-wrong-version')
    monkeypatch.setattr(cli.db,'init_db',lambda *a:(_ for _ in ()).throw(AssertionError('БД не должна создаваться')))
    output=tmp_path/'cli.json';database=tmp_path/'never.db'
    assert cli.main(['--ticker','TEST','--year','2022','--topic','debt','--source',str(root),'--pdf',str(bad),
        '--db',str(database),'--output',str(output)])==1
    assert not database.exists() and not json.loads(output.read_text())['ok']


def test_review_cli_uses_explicit_scope_decision_and_replay_stays_idempotent(source,tmp_path,monkeypatch):
    from agent.tools import review_ifrs_rollforward as cli
    pdf,bundle,_,_=source;database=tmp_path/'cli-review.db';conn=db.init_db(database)
    with conn:save(conn,pdf,bundle)
    conn.close();reference,review=decision(pdf,bundle)
    ref=tmp_path/'reference.json';ref.write_text(json.dumps(reference));rev=tmp_path/'review.json';rev.write_text(json.dumps(review))
    monkeypatch.setattr(cli,'read_pdf',lambda *a,**k:pdf)
    output=tmp_path/'review-result.json'
    assert cli.main(['--db',str(database),'--pdf',str(tmp_path/'synthetic.pdf'),'--reference',str(ref),'--review',str(rev),'--output',str(output)])==0
    result=json.loads(output.read_text());assert result['audit']['summary']=={'недостаточно_данных':1,'пройдено':1}
    before=database.read_bytes()
    assert cli.main(['--db',str(database),'--pdf',str(tmp_path/'synthetic.pdf'),'--reference',str(ref),'--review',str(rev),'--output',str(tmp_path/'repeat.json')])==0
    assert database.read_bytes()==before


def test_incomplete_selected_financial_inputs_never_make_a_complete_bridge(source,tmp_path):
    pdf,bundle,_,_=source;conn=db.init_db(tmp_path/'partial-review.db')
    with conn:save(conn,pdf,bundle)
    reference,review=decision(pdf,bundle)
    # Оба остатка не заменяют отдельный допуск всех денежных изменений.
    review['selected_observations']=[r for r in review['selected_observations'] if r['item_id'] in ('rf_debt_opening','rf_debt_closing')]
    review['rollforward_scopes'][0]['definitions']=[d for d in review['rollforward_scopes'][0]['definitions'] if d['item_id'] in ('rf_debt_opening','rf_debt_closing')]
    with conn:accepted=apply_native_source_review(conn,pdf,reference,review)
    assert len(accepted['changes'])==4
    audit=audit_rollforwards(conn,pdf,'TEST');assert audit['summary']=={'недостаточно_данных':2}
    assert audit['checks'][1]['financially_unapproved_rows']==['p2_l6','p2_l8']
    conn.close()

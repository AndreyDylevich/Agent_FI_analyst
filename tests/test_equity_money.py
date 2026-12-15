"""General monetary equity components and full-source identities, without implicit admission."""
import copy,hashlib,json,re
from dataclasses import asdict,replace

import pytest

from agent import config
from agent.extract import equity_money as money,equity_coverage as equity
from agent.extract.pdf_text import Page
from agent.extract.pipeline import extract_pdf
from tests.test_equity_scope import pdf,Provider,PERIOD,payload

SOURCE_BYTES=b'%PDF-synthetic-full-equity-composition'
IDS=('eq_opening_total','eq_closing_total','eq_profit_total','eq_comprehensive_total',
     'eq_movement_oci_total','eq_movement_owner_contribution_total')


def source(ocr=False):
    original=pdf()
    def row(label,cells):return label.ljust(65)+''.join(str(v).rjust(58) for v in cells)
    lines=['CONSOLIDATED STATEMENT OF CHANGES IN EQUITY','(in millions of Russian rubles)','',
        row('',('Share capital','Equity attributable to owners','Non-controlling interests','Total equity')),'',
        row('Balance at 31 December 2022',('10','80','20','100')),
        row('Profit for the period',('-','80','20','100')),
        row('Total comprehensive income',('-','80','20','100')),
        row('Balance at 31 December 2023',('10','160','40','200')),
        row('Profit for the period',('-','(80)','(20)','(100)')),
        row('Other comprehensive income',('-','16','4','20')),
        row('Total comprehensive income',('-','(64)','(16)','(80)')),
        row('Paid-in capital',('-','24','6','30')),
        row('Balance at 31 December 2024',('10','120','30','150'))]
    text='\n'.join(lines);page=Page(2,text);processing={}
    if ocr:
        raw='\n'.join(re.sub(r' {2,}','      ',s).strip() for s in lines)
        layout='\n'.join(' '*13+s if s else '' for s in lines)
        page=Page(2,raw,'ocr',layout)
        processing={'ocr_requested':True,'ocr':{'version':5,'dpi':400,'languages':'rus+eng','psm':6,'max_pages':200}}
    return replace(original,sha256=hashlib.sha256(SOURCE_BYTES).hexdigest(),pages=(original.pages[0],page),processing=processing)


def extract(pdf,output,provider=None,**options):
    return extract_pdf(pdf,provider or Provider(),ticker='TEST',entity_token='ТЕСТ',period=PERIOD,
        line_items={k:v for k,v in config.line_items().items() if k in IDS},output=output,
        sections=('equity',),compact=True,source_scope_version=1,equity_scope_version=5,
        equity_composition_version=1,**options)


@pytest.fixture(scope='module',params=[False,True],ids=['native','ocr'])
def accepted(request,tmp_path_factory):
    root=tmp_path_factory.mktemp('equity_money');pdf=source(request.param);provider=Provider()
    (root/'pdf').mkdir();(root/'pdf'/f'{pdf.sha256}.pdf').write_bytes(SOURCE_BYTES)
    run=extract(pdf,root/'extraction',provider)
    return pdf,run,provider,root


def test_default_dictionary_is_unchanged_and_new_components_are_explicit():
    assert not set(money.KINDS)&set(config.extraction_items())
    assert set(money.KINDS)<=set(config.extraction_items(equity_composition=True))
    assert all(config.line_items()[k]['sign']=='natural' for k in money.KINDS)


def test_general_money_source_and_all_disclosed_identities_pass_without_auto_admission(accepted):
    pdf,run,provider,_=accepted
    assert len(run.facts)==10 and len(run.missing_observations)==2
    checks=[c for c in run.checks if c.rule.startswith('equity_composition_')]
    assert len(checks)==4 and all(c.result.status=='пройдено' for c in checks)
    assert set(run.statuses)=={'не_проверено'}
    assert all(c.basis['financial_structure_admitted'] is False for c in checks)
    assert {f.item_id for f in run.facts}&set(money.KINDS)==set(IDS[-2:])
    equity.verify_saved_run(asdict(run));equity.verify_saved_run(payload(run),pdf)
    assert all('equity_composition_version' in b for b in run.batches)


def test_cached_replay_keeps_scope_facts_and_identities_without_provider(accepted,tmp_path):
    from agent.tools.extract_ifrs import CachedOnlyProvider
    pdf,run,_,root=accepted
    again=extract(pdf,tmp_path/'replay',CachedOnlyProvider(),reuse_from=(root,),cached_only=True)
    assert run.facts==again.facts and run.checks==again.checks and run.statuses==again.statuses
    assert all(b.get('reused_from') and not b.get('tokens') for b in again.batches)


@pytest.mark.parametrize('change',['missing_version','missing_scope','snapshot','graph','missing_batch',
    'wrong_scope_hash','check_result','missing_check','normalized','automatic_status'])
def test_saved_composition_cannot_be_stripped_or_forged_even_with_new_hashes(accepted,change):
    pdf,run,_,_=accepted;data=payload(run);p=data['text_processing'];scope=p['equity_composition_scope']
    if change=='missing_version':del p['equity_composition_version']
    if change=='missing_scope':del p['equity_composition_scope']
    if change=='snapshot':scope['source_snapshot']['pages'][1]['text']+=' '
    if change=='graph':scope['composition']['windows'][-1]['graph']['closing_frontier']=[]
    if change=='missing_batch':del data['batches'][0]['equity_composition_version']
    if change=='wrong_scope_hash':data['batches'][0]['equity_composition_sha256']='f'*64
    if change=='check_result':next(c for c in data['checks'] if c['rule'].startswith('equity_composition_'))['result']['status']='расхождение'
    if change=='missing_check':data['checks']=[c for c in data['checks'] if not c['rule'].startswith('equity_composition_')]
    if change=='normalized':data['facts'][0]['normalized']='999999999'
    if change=='automatic_status':
        index=next(i for i,f in enumerate(data['facts']) if f['item_id']=='eq_movement_oci_total')
        if not data['facts'][index]['from_ocr']:
            data['facts'][index]['from_ocr']=True
        data['statuses'][index]='проверено_авто'
    if change in ('snapshot','graph'):
        scope['sha256']=equity._digest({k:v for k,v in scope.items() if k!='sha256'})
        for b in data['batches']:b['equity_composition_sha256']=scope['sha256']
    with pytest.raises(ValueError):equity.verify_saved_run(data)


def test_missing_component_does_not_become_zero_even_when_closing_identity_passes(accepted):
    _,run,_,_=accepted;scope=run.text_processing['equity_composition_scope']
    facts=tuple(f for f in run.facts if f.item_id!='eq_movement_oci_total')
    checks=money.candidate_checks(facts,scope)
    current=[c for c in checks if c.end=='2024-12-31']
    assert next(c for c in current if c.rule=='equity_composition_closure').result.status=='пройдено'
    assert next(c for c in current if 'subtotal' in c.rule).result.status=='недостаточно_данных'


def test_changed_source_layout_invalidates_portable_composition(accepted):
    pdf,run,_,_=accepted;page=pdf.pages[1]
    changed=replace(page,layout_text=(page.layout_text or page.text)+' ')
    with pytest.raises(ValueError):equity.verify_saved_run(payload(run),replace(pdf,pages=(pdf.pages[0],changed)))


def test_new_monetary_definitions_require_explicit_opt_in_before_provider(tmp_path):
    provider=Provider()
    with pytest.raises(ValueError):extract_pdf(source(),provider,ticker='TEST',entity_token='ТЕСТ',period=PERIOD,
        line_items={k:config.line_items()[k] for k in IDS},output=tmp_path/'out',sections=('equity',),
        compact=True,source_scope_version=1,equity_scope_version=5)
    assert not provider.requests and not (tmp_path/'out').exists()


def test_unmarked_new_definition_cannot_bypass_saved_source_contract():
    with pytest.raises(ValueError):equity.verify_saved_run({'facts':[{'item_id':'eq_movement_oci_total'}],
        'text_processing':{},'batches':[],'checks':[]})


def test_combined_source_definition_binds_once_without_pure_profit_aliases(tmp_path):
    from agent.extract.pipeline import observation_plan
    pdf=source();page=pdf.pages[1];lines=page.text.splitlines()
    lines[6:8]=[lines[6].replace('Profit for the period','Profit and comprehensive income for the year')]
    pdf=replace(pdf,pages=(pdf.pages[0],replace(page,text='\n'.join(lines))))
    items={k:v for k,v in config.line_items().items() if k in ('eq_profit_total','eq_comprehensive_total','eq_movement_combined_profit_comprehensive_total')}
    scope=money.build_scope(pdf,PERIOD);rows=money.coverage(scope,observation_plan(items,PERIOD),PERIOD)
    prior=[r for r in rows if r['column_header']=='2023']
    assert [(r['item_id'],r['source_state']) for r in prior]==[
        ('eq_profit_total','unresolved'),('eq_comprehensive_total','unresolved'),
        ('eq_movement_combined_profit_comprehensive_total','numeric_candidate')]


def test_unknown_movement_blocks_money_composition_despite_a_printed_zero():
    from agent.extract.pipeline import observation_plan
    pdf=source();page=pdf.pages[1];lines=page.text.splitlines()
    lines.insert(13,'Unknown movement'.ljust(65)+''.join(v.rjust(58) for v in ('-','0','0','0')))
    pdf=replace(pdf,pages=(pdf.pages[0],replace(page,text='\n'.join(lines))))
    scope=money.build_scope(pdf,PERIOD)
    items={k:config.line_items()[k] for k in IDS[-2:]}
    rows=money.extra_coverage(scope,observation_plan(items,PERIOD),PERIOD)
    assert all(r['source_state']=='unresolved' for r in rows)


def test_failed_closing_identity_keeps_dispute_and_never_fills_a_residual(accepted):
    from decimal import Decimal
    _,run,_,_=accepted;facts=list(run.facts)
    index=next(i for i,f in enumerate(facts) if f.item_id=='eq_movement_owner_contribution_total')
    facts[index]=replace(facts[index],value=Decimal('130'),normalized=Decimal('130000000'))
    checks,statuses=money.append_checks(tuple(facts),run.text_processing['equity_composition_scope'],(),run.statuses)
    failed=next(c for c in checks if c.rule=='equity_composition_closure' and c.end=='2024-12-31')
    assert failed.result.status=='расхождение' and all(statuses[i]=='расхождение' for i in failed.fact_indices)


def database(accepted,tmp_path,accuracy=True):
    from agent import db
    from agent.extract.store import store_extraction
    from agent.extract.ocr_review import reference_sha256
    from agent.extract.ocr_source_review import apply_ocr_source_review,apply_native_source_review
    pdf,run,_,_=accepted;conn=db.init_db(tmp_path/'equity.db');url='https://example.test/equity.pdf'
    with conn:stored=store_extraction(conn,run,ticker='TEST',name='Synthetic equity',source_url=url,period=PERIOD,local_path='synthetic.pdf')
    if accuracy:
        rows=[]
        for f in payload(run)['facts']:
            rows.append({k:f[k] for k in ('item_id','statement','start','end','original_name','raw_value','column_header','cash_flow_section')}|
                {'value':f['value'],'normalized_value':f['normalized'],'status':'не_проверено',
                 'evidence':{k:f['evidence'][k] for k in ('page','start_line','end_line')},
                 'unit_evidence':{k:f['unit_evidence'][k] for k in ('page','start_line','end_line')}})
        ref={'pdf_sha256':pdf.sha256,'source_url':url,'unit':'млн руб.','rows':rows};ocr=pdf.pages[1].method=='ocr'
        review={'version':5 if ocr else 4,'ticker':'TEST','reviewer':'Synthetic source check','reason':'Synthetic complete source cells',
            'pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(ref),'reviewed_pages':[1,2],
            'standard':'IFRS','scope':'group','selected_observations':[{k:r[k] for k in ('item_id','statement','start','end')} for r in rows],
            'visual_review_confirmed' if ocr else 'source_context_reviewed':True}
        with conn:(apply_ocr_source_review if ocr else apply_native_source_review)(conn,pdf,ref,review)
    scope=run.text_processing['equity_composition_scope'];w=next(w for w in scope['composition']['windows'] if w['end']=='2024-12-31')
    decision={'version':1,'ticker':'TEST','reviewer':'Synthetic composition review','reason':'Every original row and subtotal included once',
        'pdf_sha256':pdf.sha256,'source_run_sha256':stored['run_sha256'],'composition_sha256':scope['sha256'],
        'window':{k:w[k] for k in ('page','start','end')},'source_composition_reviewed':True,'components_and_subtotals_reviewed':True}
    return conn,pdf,decision


def test_separate_complete_bridge_admission_preserves_values_and_statuses_and_replays(accepted,tmp_path):
    from agent.extract import equity_admission
    conn,pdf,review=database(accepted,tmp_path)
    query='SELECT value,value_norm,unit,check_status,location FROM source_values ORDER BY id'
    before=[tuple(r) for r in conn.execute(query)]
    with conn:decision=equity_admission.apply_review(conn,pdf,review)
    assert decision['complete_total_equity_bridge_admitted'] and len(decision['source_ids'])==6
    assert len(decision['passed_identities'])==2 and not decision['comparability_approved']
    assert before==[tuple(r) for r in conn.execute(query)]
    snapshot='\n'.join(conn.iterdump())
    with conn:assert equity_admission.apply_review(conn,pdf,review)==decision
    assert equity_admission.load_admitted(conn,pdf,'TEST')==[decision]
    assert '\n'.join(conn.iterdump())==snapshot;conn.close()


def test_general_document_reconciliation_reads_admission_without_legacy_catalogs(accepted,tmp_path,monkeypatch):
    from agent.extract import equity_admission
    from agent.checks import document
    conn,pdf,review=database(accepted,tmp_path)
    for name in ('compile_plans','compile_cash_sections','compile_debt_bridges','compile_source_links','compile_reviewed_tables'):
        monkeypatch.setattr(document,name,lambda *a,**k:pytest.fail('Legacy PDF catalog read in general composition mode'))
    before=document.reconcile_document([('source',conn)],pdf,'TEST')
    assert not before['equity_composition_admissions']
    assert not any(c['rule']=='complete_equity_rollforward' for c in before['checks'])
    with conn:equity_admission.apply_review(conn,pdf,review)
    after=document.reconcile_document([('source',conn)],pdf,'TEST')
    complete=[c for c in after['checks'] if c['rule']=='complete_equity_rollforward']
    assert len(complete)==1 and complete[0]['status']=='пройдено'
    assert complete[0]['basis']['financial_structure_admitted']
    assert not after['financial_audit_complete'] and not after['comparability_approved']
    conn.close()


def test_arithmetic_without_separate_source_accuracy_cannot_admit_bridge(accepted,tmp_path):
    from agent.extract import equity_admission
    conn,pdf,review=database(accepted,tmp_path,accuracy=False);before='\n'.join(conn.iterdump())
    with pytest.raises(ValueError,match='source accuracy'):
        with conn:equity_admission.apply_review(conn,pdf,review)
    assert '\n'.join(conn.iterdump())==before;conn.close()


def test_sql_manual_flag_without_accuracy_journal_cannot_admit_bridge(accepted,tmp_path):
    from agent.extract import equity_admission
    conn,pdf,review=database(accepted,tmp_path,accuracy=False)
    with conn:conn.execute("UPDATE source_values SET check_status='проверено_вручную'")
    before='\n'.join(conn.iterdump())
    with pytest.raises(ValueError):
        with conn:equity_admission.apply_review(conn,pdf,review)
    assert '\n'.join(conn.iterdump())==before;conn.close()


def test_complete_bridge_journal_revalidates_on_readonly_database(accepted,tmp_path):
    import sqlite3
    from agent.extract import equity_admission
    conn,pdf,review=database(accepted,tmp_path)
    with conn:decision=equity_admission.apply_review(conn,pdf,review)
    conn.close();path=tmp_path/'equity.db';before=hashlib.sha256(path.read_bytes()).hexdigest()
    conn=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True);conn.row_factory=sqlite3.Row
    assert equity_admission.load_admitted(conn,pdf,'TEST')==[decision]
    conn.close();assert hashlib.sha256(path.read_bytes()).hexdigest()==before


@pytest.mark.parametrize('change',['confirmation','scope','window','source_value'])
def test_bad_complete_bridge_decision_rolls_back(accepted,tmp_path,change):
    from agent.extract import equity_admission
    conn,pdf,review=database(accepted,tmp_path)
    if change=='confirmation':review['components_and_subtotals_reviewed']=False
    if change=='scope':review['composition_sha256']='f'*64
    if change=='window':review['window']['end']='2099-12-31'
    if change=='source_value':conn.execute("UPDATE source_values SET value='999' WHERE item_id='eq_movement_oci_total'");conn.commit()
    before='\n'.join(conn.iterdump())
    with pytest.raises(ValueError):
        with conn:equity_admission.apply_review(conn,pdf,review)
    assert '\n'.join(conn.iterdump())==before;conn.close()

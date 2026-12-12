"""OCR не маскируется native, пропуск не ноль, отдельное визуальное решение обязательно."""
import json,shutil
from copy import deepcopy
from dataclasses import replace
import pytest
from agent import config,db
from agent.extract import rollforward_inventory as inv,rollforward_mapping as mapping,rollforward_import as imported,rollforward_ocr as ocr
from agent.extract.pdf_text import PDFText,Page
from agent.extract.llm import Completion
from agent.extract.ocr_source_review import apply_ocr_source_review,apply_native_source_review
from agent.extract.rollforward_review import audit_rollforwards
from agent.checks.document import load_document
from agent.metrics.data import load_facts
from agent.extract.schemas import source_context
from tests.test_ifrs_debt_movement import generic_rollforward,literal_rollforward
from tests.test_rollforward_import import decision

def inputs(literal=False):
    pdf,_,payload,options=literal_rollforward() if literal else generic_rollforward(missing=True)
    original=replace(pdf,pages=tuple(Page(p.number,'',method='unreadable') for p in pdf.pages))
    pdf=replace(pdf,pages=tuple(replace(p,method='ocr',layout_text=p.text) for p in pdf.pages),processing={'ocr_requested':True,'ocr':{'version':5,'dpi':400,'languages':'rus+eng','psm':6}})
    kwargs={k:v for k,v in options.items() if k!='context'};kwargs['topic']='debt'
    return original,pdf,payload,kwargs

def bundle(tmp_path,literal=False):
    original,pdf,payload,kwargs=inputs(literal);root=tmp_path/'source'
    class Source:
        def extract(self,*a):return Completion(json.dumps(payload),'synthetic-only-source',1)
    inventory=inv.run_rollforward_inventory(pdf,Source(),output=root/'source_revalidation',inventory_version=6,**kwargs)
    assert inventory['ok'] and inventory['version']==6
    ids=iter(('rf_debt_opening_at_period_start' if literal else 'rf_debt_opening','rf_debt_proceeds','rf_debt_fx','rf_debt_closing'))
    choices={k:{'item_id':next(ids),'relation':'exact','reason':'Точная роль/подпись'} for k in mapping.money_rows(inventory['tables'][0])}
    class Classifier:
        def extract(self,*a):return Completion(json.dumps({'selections':choices}),'synthetic-only-classifier',1)
    mapped=mapping.run_mapping(root/'source_revalidation',Classifier(),pdf=pdf,output=root/'mapping',**kwargs)
    assert mapped['ok'] and not mapped['blocked_candidates']
    saved=imported.load_bundle(root,source_url='https://example.test/annual.pdf',**kwargs)
    return original,pdf,saved,root,kwargs

@pytest.mark.parametrize('bad',['pdf','page_count','native_disguise','geometry','digits','reviewed_text','processing'])
def test_snapshot_rejects_rebinding_and_silent_ocr_repairs(bad):
    original,pdf,_,_=inputs();content=ocr.serialize(pdf);proof=ocr.descriptor(pdf)
    if bad=='pdf':original=replace(original,sha256='f'*64)
    elif bad=='page_count':original=replace(original,pages=original.pages[:1])
    elif bad=='native_disguise':original=replace(original,pages=(replace(original.pages[0],method='native'),*original.pages[1:]))
    elif bad=='geometry':pdf=replace(pdf,pages=(replace(pdf.pages[0],layout_text='999'),*pdf.pages[1:]));content=ocr.serialize(pdf)
    elif bad=='digits':content=content.replace('119','120')
    elif bad=='reviewed_text':pdf=replace(pdf,processing={**pdf.processing,'visual_ocr_punctuation':{}});content=ocr.serialize(pdf)
    else:pdf=replace(pdf,processing={});content=ocr.serialize(pdf)
    with pytest.raises(ValueError):ocr.restore(original,content,proof)

def test_unbound_ocr_columns_cannot_trigger_a_monetary_request(tmp_path):
    _,pdf,_,kwargs=inputs();pdf=replace(pdf,pages=tuple(replace(p,layout_text=None) for p in pdf.pages))
    class NoAPI:
        def extract(self,*a):pytest.fail('Неоднозначная OCR-геометрия попала в модель')
    report=inv.run_rollforward_inventory(pdf,NoAPI(),output=tmp_path/'blocked',**kwargs)
    assert not report['ok'] and report['issues'] and not report['batches']

@pytest.mark.parametrize('bad',[None,'amount','year_swap','sign','missing_zero'])
def test_raw_ocr_header_shift_uses_bound_geometry_and_preserves_every_year_cell(bad):
    _,pdf,payload,kwargs=inputs();region=inv.find_regions(pdf,'debt',kwargs['period'])[0][0]
    page=pdf.pages[1];lines=page.text.splitlines();lines[region.year_line-1]=lines[region.year_line-1].lstrip()
    pdf=replace(pdf,pages=(pdf.pages[0],replace(page,text='\n'.join(lines))))
    if bad=='amount':payload['rows'][1]['values']['2022']='21'
    if bad=='year_swap':payload['rows'][1]['values']={'2022':'19','2021':'20'}
    if bad=='sign':payload['rows'][3]['values']['2021']='2'
    if bad=='missing_zero':payload['rows'][3]['values']['2022']='0'
    options={k:v for k,v in kwargs.items() if k!='topic'};options['context']=source_context(pdf.pages,ticker='TEST',period=kwargs['period'],entity_token=kwargs['entity_token'],line_items={})
    if bad:
        with pytest.raises(ValueError):inv.validate_inventory(json.dumps(payload),pdf,region,**options)
    else:
        result=inv.validate_inventory(json.dumps(payload),pdf,region,**options)
        assert result['rows'][1]['observations'][0]['normalized']==20000000

@pytest.mark.parametrize('literal',[False,True])
def test_ocr_portable_import_and_visual_scope_decision_survive_without_external_files(tmp_path,literal):
    original,pdf,saved,root,kwargs=bundle(tmp_path,literal)
    assert saved['version']==2 and all(f.from_ocr for f in imported.replay_bundle(original,saved).facts)
    with pytest.raises(ValueError):inv.run_rollforward_inventory(pdf,None,output=tmp_path/'v4',inventory_version=4,**kwargs)
    conn=db.init_db(tmp_path/'new.db')
    with conn:receipt=imported.store_rollforward_mapping(conn,original,saved,name='Тест',local_path='scan.pdf')
    assert receipt['inserted']==(8 if literal else 7)
    facts=lambda:load_facts(conn,company_id=receipt['company_id'],standard='IFRS',scope='group',segment_name=None,line_items=config.line_items())
    assert all(f.source_issue for f in facts())
    reference,review=decision(pdf,saved)
    with pytest.raises(ValueError):
        with conn:apply_native_source_review(conn,pdf,reference,review)
    review['version']=7;review['visual_review_confirmed']=review.pop('source_context_reviewed')
    broken=deepcopy(review);broken['visual_review_confirmed']=False
    with pytest.raises(ValueError):
        with conn:apply_ocr_source_review(conn,pdf,reference,broken)
    weaker={k:v for k,v in review.items() if k!='rollforward_scopes'};weaker['version']=5
    with pytest.raises(ValueError):
        with conn:apply_ocr_source_review(conn,pdf,reference,weaker)
    with conn:accepted=apply_ocr_source_review(conn,pdf,reference,review)
    assert accepted['source_recognition']=='ocr' and all(f.source_issue is None for f in facts())
    shutil.rmtree(root)
    assert len(load_document(conn,original,'TEST')[1])==receipt['inserted']
    summary=audit_rollforwards(conn,original,'TEST')['summary']
    assert summary==({'пройдено':2} if literal else {'пройдено':1,'недостаточно_данных':1})
    before='\n'.join(conn.iterdump())
    with conn:assert imported.store_rollforward_mapping(conn,original,saved,name='Тест',local_path='scan.pdf')['repeated']
    with conn:assert apply_ocr_source_review(conn,pdf,reference,review)==accepted
    assert '\n'.join(conn.iterdump())==before
    if literal:
        rows=conn.execute("SELECT * FROM source_values WHERE item_id='rf_debt_opening_at_period_start'").fetchall()
        assert {r['period_end'] for r in rows}=={'2022-01-01','2021-01-01'}
        assert all(r['period_type']=='FY' and json.loads(r['location'])['stock_period_binding']['literal_stock_date']==r['period_end'] for r in rows)
    changed=deepcopy(saved);changed['source_pages_json']+=' '
    with pytest.raises(ValueError):imported.verify_envelope(changed)
    changed=deepcopy(saved);changed['version']=1
    with pytest.raises(ValueError):imported.verify_envelope(changed)
    conn.close()

"""OCR-допуск: отдельная финансовая приёмка, визуальные страницы и точные слоты двух лет."""
import hashlib,json
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest
from agent.extract.comparability_review import apply_comparability_review,comparability_for_sources
from agent.extract.comparability_inventory import prepare
from agent.extract.ocr_source_review import apply_ocr_source_review
from agent.extract.ocr_review import reference_sha256
from agent.checks.document import load_document
from agent.metrics.registry import REGISTRY
from tests.test_reported_revenue_comparability import setup,calculate


def ocr_setup(tmp_path):
    conn,pdf,review,period=setup(tmp_path,statuses=('не_проверено',)*2,recognition='ocr')
    pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],layout_text=pdf.pages[1].text)))
    _,checked=load_document(conn,pdf,'TEST');rows=[]
    for fact,proof in checked:
        rows.append({'item_id':fact.item_id,'statement':fact.statement,'original_name':fact.original_name,
            'raw_value':fact.raw_value,'column_header':fact.column_header,'value':str(fact.value),
            'normalized_value':str(fact.normalized),'start':str(fact.start),'end':str(fact.end),
            'cash_flow_section':None,'status':'не_проверено',
            'evidence':{'page':1,'start_line':5,'end_line':5},'unit_evidence':{'page':1,'start_line':2,'end_line':2}})
    reference={'pdf_sha256':pdf.sha256,'source_url':'https://example.test/annual.pdf','unit':'млн руб.','rows':rows}
    decision={'version':5,'ticker':'TEST','reviewer':'Тест точности OCR','reason':'Проверены только исходные суммы',
        'pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(reference),'reviewed_pages':[1,2],
        'visual_review_confirmed':True,'standard':'IFRS','scope':'group',
        'selected_observations':[{k:r[k] for k in ('item_id','statement','start','end')} for r in rows]}
    with conn:accepted=apply_ocr_source_review(conn,pdf,reference,decision)
    review.update(version=3,visual_review_confirmed=True,
        page_text_sha256={pdf.sha256:{str(p.number):hashlib.sha256(p.text.encode()).hexdigest() for p in pdf.pages}},
        annual_columns={'pdf_sha256':pdf.sha256,'header_evidence':{'page':1,'start_line':4,'end_line':4},'years':[2026,2025]})
    return conn,pdf,review,period,accepted


def test_ocr_review_unblocks_only_reported_growth_without_changing_sources(tmp_path,monkeypatch):
    conn,pdf,review,period,_=ocr_setup(tmp_path);before=list(conn.execute('select * from source_values'))
    assert calculate(conn,period).result.value is None
    with conn:apply_comparability_review(conn,{pdf.sha256:pdf},review)
    assert calculate(conn,period).result.value==20
    monkeypatch.setitem(REGISTRY,'other_growth',replace(REGISTRY['revenue_yoy'],id='other_growth'))
    assert calculate(conn,period,'other_growth').blocked
    snapshot='\n'.join(conn.iterdump())
    with conn:apply_comparability_review(conn,{pdf.sha256:pdf},review)
    assert '\n'.join(conn.iterdump())==snapshot and list(conn.execute('select * from source_values'))==before
    conn.close()


@pytest.mark.parametrize('problem',['confirmation','page_hash','missing_page','unreadable','header_after_row',
    'header_page','header_years','years_order','wrong_pdf','extra_header_number','collapsed_columns','swapped_cells','mixed_row',
    'unverified','missing_financial_review','unbounded_metric','missing_policy','missing_limits'])
def test_ocr_approval_rejects_bad_visual_or_column_or_financial_evidence(tmp_path,problem):
    conn,pdf,review,period,_=ocr_setup(tmp_path)
    if problem=='confirmation':review['visual_review_confirmed']=False
    if problem=='page_hash':review['page_text_sha256'][pdf.sha256]['2']='0'*64
    if problem=='missing_page':del review['page_text_sha256'][pdf.sha256]['2']
    if problem=='unreadable':pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],method='unreadable')))
    if problem=='header_after_row':review['annual_columns']['header_evidence'].update(start_line=5,end_line=5)
    if problem=='header_page':review['annual_columns']['header_evidence']['page']=2
    if problem=='header_years':review['annual_columns']['years']=[2027,2025]
    if problem=='years_order':review['annual_columns']['years']=[2025,2026]
    if problem=='wrong_pdf':review['annual_columns']['pdf_sha256']='a'*64
    if problem=='extra_header_number':
        lines=pdf.pages[0].text.splitlines();lines[3]+=' 99'
        pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)+'\n'),pdf.pages[1]))
        review['page_text_sha256'][pdf.sha256]['1']=hashlib.sha256(pdf.pages[0].text.encode()).hexdigest()
    if problem in ('collapsed_columns','swapped_cells','mixed_row'):
        lines=pdf.pages[0].text.splitlines()
        if problem=='collapsed_columns':lines[4]='Выручка 120 100'
        if problem=='swapped_cells':lines[4]=f'{"Выручка":<60}{"100":>24}{"120":>24}'
        if problem=='mixed_row':lines[4]=f'{"Прочие доходы":<60}{"120":>24}{"100":>24}'
        pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)+'\n'),pdf.pages[1]))
        # Даже новый хеш не заменяет сверку ранее принятого источника/порядка колонок.
        review['page_text_sha256'][pdf.sha256]['1']=hashlib.sha256(pdf.pages[0].text.encode()).hexdigest()
    if problem=='unverified':conn.execute("update source_values set check_status='не_проверено' where id=1");conn.commit()
    if problem=='missing_financial_review':conn.execute("delete from meta where key like 'ifrs_ocr_review:%'");conn.commit()
    if problem=='unbounded_metric':review['comparison_basis']='constant_perimeter'
    if problem=='missing_policy':review['evidence']=[e for e in review['evidence'] if e['topic']!='accounting_policy']
    if problem=='missing_limits':review['limitations']=[]
    before='\n'.join(conn.iterdump())
    with pytest.raises(ValueError):
        with conn:apply_comparability_review(conn,{pdf.sha256:pdf},review)
    assert before=='\n'.join(conn.iterdump());conn.close()


def test_ocr_preparation_is_readonly_and_keeps_visual_decision_unapproved(tmp_path):
    conn,pdf,review,period,_=ocr_setup(tmp_path);before='\n'.join(conn.iterdump())
    draft=prepare(conn,pdf,'TEST')
    assert draft['ready_for_review'] and draft['visual_review_required'] and draft['draft']['version']==3
    assert not draft['draft']['visual_review_confirmed'] and draft['draft']['annual_columns']['years']==[]
    assert any(e['text_method']=='ocr' and e['topic']=='accounting_policy' for e in draft['evidence_candidates'])
    assert not draft['comparison_approved'] and '\n'.join(conn.iterdump())==before;conn.close()


def test_conflicting_ocr_decision_blocks_growth_and_invalidates_saved_result(tmp_path):
    from agent.tools.review_ifrs_ocr import recalculate_reviewed
    conn,pdf,review,period,accepted=ocr_setup(tmp_path);companies={'TEST':{'industry':{'id':'forestry'}}}
    with conn:
        blocked=recalculate_reviewed(conn,accepted,['revenue_yoy'],companies=companies)
        apply_comparability_review(conn,{pdf.sha256:pdf},review)
        allowed=recalculate_reviewed(conn,accepted,['revenue_yoy'],companies=companies)
        apply_comparability_review(conn,{pdf.sha256:pdf},{**review,'decision':'not_comparable','reason':'Новая независимая проверка выявила противоречие'})
        disputed=recalculate_reviewed(conn,accepted,['revenue_yoy'],companies=companies)
    assert blocked[0]['value'] is None and Decimal(allowed[0]['value'])==20 and disputed[0]['value'] is None
    assert len({blocked[0]['saved_id'],allowed[0]['saved_id'],disputed[0]['saved_id']})==3
    assert comparability_for_sources(conn,{1,2})[1]['comparison_issue']
    conn.close()


@pytest.mark.parametrize('problem',['swapped','collapsed','extra_column'])
def test_ordinal_cell_guard_is_independent_of_prior_financial_review(tmp_path,problem):
    from agent.extract.comparability_review import _reviewed_ocr_pair,_source
    conn,pdf,review,period,_=ocr_setup(tmp_path);_,checked=load_document(conn,pdf,'TEST')
    selected=[fact for fact,_ in checked];snapshots=[_source(conn,s['source_id']) for _,s in checked]
    lines=pdf.pages[0].text.splitlines()
    if problem=='swapped':lines[4]=f'{"Выручка":<60}{"100":>24}{"120":>24}'
    if problem=='collapsed':lines[4]='Выручка 120 100'
    if problem=='extra_column':lines[4]=f'{"Выручка":<60}{"999":>24}{"120":>24}{"100":>24}'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)+'\n'),pdf.pages[1]))
    review['page_text_sha256'][pdf.sha256]['1']=hashlib.sha256(pdf.pages[0].text.encode()).hexdigest()
    evidence=[{'page':e['evidence']['page']} for e in review['evidence']]
    with pytest.raises(ValueError):_reviewed_ocr_pair(pdf,review,selected,evidence,snapshots)
    conn.close()


def test_native_pair_with_ocr_disclosures_uses_visual_contract_without_weakening_v2(tmp_path):
    conn,pdf,review,period=setup(tmp_path)
    pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],method='ocr',layout_text=pdf.pages[1].text)))
    with pytest.raises(ValueError):
        with conn:apply_comparability_review(conn,{pdf.sha256:pdf},review)
    review.update(version=3,visual_review_confirmed=True,
        page_text_sha256={pdf.sha256:{str(p.number):hashlib.sha256(p.text.encode()).hexdigest() for p in pdf.pages}},
        annual_columns={'pdf_sha256':pdf.sha256,'header_evidence':{'page':1,'start_line':4,'end_line':4},'years':[2026,2025]})
    with conn:apply_comparability_review(conn,{pdf.sha256:pdf},review)
    assert calculate(conn,period).result.value==20;conn.close()


def test_v3_cli_never_loads_implicit_pdf_specific_ocr_catalog(tmp_path,monkeypatch):
    from agent.tools import review_ifrs_comparability as cli
    from agent.extract.pdf_text import PDFText,Page
    database=tmp_path/'review.db';database.touch();path=tmp_path/'review.json';path.write_text(json.dumps({'version':3}))
    pdf=PDFText('a'*64,(Page(1,'source','ocr'),));reads=[]
    monkeypatch.setattr(cli,'read_pdf',lambda *a,**kw:reads.append(kw) or pdf)
    monkeypatch.setattr(cli,'apply_reviewed_ocr_punctuation',lambda *a:pytest.fail('Загружен неявный каталог PDF'))
    monkeypatch.setattr(cli,'apply_comparability_review',lambda *a:{'decision':'insufficient_data'})
    assert cli.main(['--db',str(database),'--pdf','source.pdf','--review',str(path),'--output',str(tmp_path/'result.json'),'--ocr','--ocr-dpi','400'])==0
    assert reads==[{'use_ocr':True,'max_ocr_pages':200,'ocr_dpi':400}]

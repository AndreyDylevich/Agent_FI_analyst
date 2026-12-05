"""Проверки пропусков в незнакомой синтетической ОПУ; суммы выбирает провайдер."""

import json
from copy import deepcopy
from dataclasses import replace

import pytest

from agent import config, db
from agent.extract.llm import Completion, ProviderError
from agent.extract.pdf_text import PDFText, Page
from agent.extract.observation_coverage import source_coverage
from agent.extract.pipeline import extract_pdf, observation_plan
from agent.extract.store import store_extraction
from agent.metrics.data import extraction_gaps, gap_reasons
from tests.test_extraction_schema import PERIOD, TEXT


def inputs(current='5', previous='—', extra=()):
    text='\n'.join(TEXT.splitlines()[:2])+'\nКонсолидированный отчет о прибылях и убытках\n'
    text+=f"{'':64}{'2026':>8}{'2025':>12}\n"
    rows=[('Выручка','100','90'),('Резерв под обесценение внеоборотных активов',current,previous),*extra]
    text+='\n'.join(f'{name:<62}{now:>10}{prior:>12}' for name,now,prior in rows)+'\n'
    pdf=PDFText('b'*64,(Page(1,text),))
    items={key:config.line_items()[key] for key in ('revenue','impairment_noncurrent')}
    response={'number_format':'space_grouped_decimal','unit':'млн руб.',
              'unit_evidence':{'page':1,'start_line':2,'end_line':2},'observations':{}}
    for item,line,name,now,prior in [('revenue',5,'Выручка','100','90'),
        ('impairment_noncurrent',6,'Резерв под обесценение внеоборотных активов',current,previous)]:
        for year,value in [('2026',now),('2025',prior)]:
            response['observations'][f'{item}__{year}_06_30']=(None if value in ('—','') else
                {'original_name':name,'raw_value':value,'cash_flow_section':None,
                 'evidence':{'page':1,'start_line':line,'end_line':line}})
    return pdf,items,response


@pytest.mark.parametrize('cell,state',[('0','numeric_candidate'),('—','dash'),('','blank')])
def test_source_cells_do_not_confuse_zero_dash_and_blank(cell,state):
    pdf,items,_=inputs(current=cell,previous='7')
    coverage=source_coverage(pdf.pages,observation_plan(items,PERIOD),items,form='income')
    selected=next(r for r in coverage if r['item_id']=='impairment_noncurrent' and r['period_end']=='2026-06-30')
    assert selected['source_state']==state
    assert selected['evidence']==[{'page':1,'start_line':6,'end_line':6}]


def test_repeated_caption_component_and_ocr_do_not_force_a_total():
    pdf,items,_=inputs(extra=[('Выручка','30','20')])
    result=source_coverage(pdf.pages,observation_plan(items,PERIOD),items,form='income')
    assert next(r for r in result if r['item_id']=='revenue')['source_state']=='ambiguous'
    page=replace(pdf.pages[0],text=pdf.pages[0].text.replace('Выручка','Выручка от услуг'))
    result=source_coverage((page,),observation_plan(items,PERIOD),items,form='income')
    assert next(r for r in result if r['item_id']=='revenue')['source_state']=='unresolved'
    page=replace(pdf.pages[0],method='ocr')
    assert all(r['source_state']=='unresolved' for r in source_coverage((page,),observation_plan(items,PERIOD),items,form='income'))


@pytest.mark.parametrize('retry',['recover','still_null','invalid','provider_error','lose_old_row','conflict'])
def test_numeric_omission_retries_without_losing_valid_sources(tmp_path,retry):
    extra=[('Выручка','101','91')] if retry=='conflict' else []
    pdf,items,complete=inputs(extra=extra)
    first=deepcopy(complete);first['observations']['impairment_noncurrent__2026_06_30']=None
    class Provider:
        calls=0
        def extract(self,system,text,schema):
            self.calls+=1
            if self.calls==1:
                request=json.JSONDecoder().raw_decode(text)[0]
                item=next(r for r in request['requested_observations'] if r['item_id']=='impairment_noncurrent' and r['column_header']=='2026')
                assert item['numeric_source_candidates']==[{'page':1,'start_line':6,'end_line':6}]
                return Completion(json.dumps(first,ensure_ascii=False),'synthetic',1)
            assert 'numeric_source_candidates' in text and 'не извлечено' in text
            if retry=='provider_error':raise ProviderError('synthetic timeout')
            if retry=='invalid':return Completion('{invalid','synthetic',1)
            answer=deepcopy(complete if retry!='still_null' else first)
            if retry=='lose_old_row':answer['observations']['revenue__2026_06_30']=None
            if retry=='conflict':
                answer['observations']['revenue__2026_06_30'].update(original_name='Выручка',raw_value='101',
                    evidence={'page':1,'start_line':7,'end_line':7})
            return Completion(json.dumps(answer,ensure_ascii=False),'synthetic',1)
    provider=Provider()
    run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
                    output=tmp_path/'extraction',sections=('income',),compact=True)
    assert provider.calls==2
    assert any(f.item_id=='revenue' and str(f.end)=='2026-06-30' and f.value==100 for f in run.facts)
    expected=retry in ('recover','lose_old_row','conflict')
    assert any(f.item_id=='impairment_noncurrent' and str(f.end)=='2026-06-30' for f in run.facts)==expected
    if retry=='conflict':
        assert any(s=='расхождение' for s in run.statuses)
    conn=db.init_db(tmp_path/'result.db')
    with conn:stored=store_extraction(conn,run,ticker='TEST',name='Тест',source_url='https://example.test/a.pdf',period=PERIOD,local_path='synthetic.pdf')
    gaps=extraction_gaps(conn,{stored['document_id']})
    current=[r for r in gaps if r['item_id']=='impairment_noncurrent' and r['period_end']=='2026-06-30']
    assert bool(current)==(not expected)
    if current:assert current[0]['source_state']=='numeric_candidate'
    assert next(r for r in gaps if r['item_id']=='impairment_noncurrent' and r['period_end']=='2025-06-30')['source_state']=='dash'
    assert gap_reasons(gaps)
    conn.close()


def test_multiline_exact_caption_and_conflicting_definitions_are_conservative():
    pdf,items,_=inputs()
    lines=pdf.pages[0].text.splitlines()[:5]
    lines+=['Резерв под обесценение',f"{'внеоборотных активов':<62}{'5':>10}{'—':>12}"]
    page=replace(pdf.pages[0],text='\n'.join(lines)+'\n')
    rows=source_coverage((page,),observation_plan(items,PERIOD),items,form='income')
    row=next(r for r in rows if r['item_id']=='impairment_noncurrent' and r['period_end']=='2026-06-30')
    assert row['source_state']=='numeric_candidate' and row['evidence']==[{'page':1,'start_line':6,'end_line':7}]
    items={**items,'other_revenue':items['revenue']}
    rows=source_coverage((page,),observation_plan(items,PERIOD),items,form='income')
    assert all(r['source_state']=='ambiguous' for r in rows if r['item_id'] in ('revenue','other_revenue'))
    assert source_coverage((page,),[],items,form='notes')==[]


def test_cached_only_omission_is_reported_without_requesting_a_retry(tmp_path):
    import hashlib
    pdf,items,response=inputs()
    response['observations']['impairment_noncurrent__2026_06_30']=None
    original=b'synthetic PDF source';pdf=replace(pdf,sha256=hashlib.sha256(original).hexdigest())
    cache=tmp_path/'cache';(cache/'pdf').mkdir(parents=True);(cache/'extraction').mkdir()
    (cache/'pdf'/f'{pdf.sha256}.pdf').write_bytes(original)
    content=json.dumps(response,ensure_ascii=False)
    (cache/'extraction/response.json').write_text(content)
    record={'accepted':True,'file':'response.json','model':'synthetic','tokens':1,'item_ids':list(items),
            'target_pages':[1],'extraction_mode':'general','response_sha256':hashlib.sha256(content.encode()).hexdigest()}
    (cache/'extraction/attempts.json').write_text(json.dumps([record]))
    class NoNetwork:
        def extract(self,*args):raise AssertionError('cached-only не вызывает модель')
    run=extract_pdf(pdf,NoNetwork(),ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
                    output=tmp_path/'out',sections=('income',),compact=True,reuse_from=(cache,),cached_only=True)
    assert len(run.batches)==1 and run.batches[0]['source_omissions']
    assert len(run.facts)==2 and len(run.missing_observations)==2


def test_legacy_missing_list_does_not_turn_null_into_nondisclosure_and_new_fact_closes_gap(tmp_path):
    pdf,items,complete=inputs()
    missing=deepcopy(complete);missing['observations']['impairment_noncurrent__2026_06_30']=None
    class Provider:
        response=missing
        def extract(self,*args):return Completion(json.dumps(self.response,ensure_ascii=False),'synthetic',1)
    provider=Provider()
    run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
        output=tmp_path/'old',sections=('income',),compact=True,cached_only=True)
    conn=db.init_db(tmp_path/'legacy.db')
    options=dict(ticker='TEST',name='Тест',source_url='https://example.test/a.pdf',period=PERIOD,local_path='synthetic.pdf')
    with conn:stored=store_extraction(conn,replace(run,missing_observations=()),**options)
    gaps=extraction_gaps(conn,{stored['document_id']})
    assert len(gaps)==2 and any(row['source_state']=='numeric_candidate' for row in gaps)
    provider.response=complete
    fixed=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
        output=tmp_path/'new',sections=('income',),compact=True)
    with conn:store_extraction(conn,fixed,**options)
    gaps=extraction_gaps(conn,{stored['document_id']})
    assert len(gaps)==1 and gaps[0]['source_state']=='dash'
    conn.close()

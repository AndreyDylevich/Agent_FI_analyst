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


def cash_inputs():
    from tests.test_cash_inventory import inputs as original, PERIOD as period
    pdf,answers,_=original()
    items={key:config.line_items()[key] for key in ('cfo','cfi','cff')}
    response={'number_format':'space_grouped_decimal','unit':'млн руб.',
              'unit_evidence':{'page':1,'start_line':3,'end_line':3},'observations':{}}
    for item,section in [('cfo','operating'),('cfi','investing'),('cff','financing')]:
        total=next(row for row in answers[section]['rows'] if row['role']=='total')
        for year,value in total['values'].items():
            response['observations'][f'{item}__{year}_12_31']=(None if value is None else
                {'original_name':total['original_name'],'raw_value':value,'cash_flow_section':section,'evidence':total['evidence']})
    return pdf,items,response,period


@pytest.mark.parametrize('retry',['recover','still_null','provider_error'])
def test_cash_section_total_omission_uses_the_same_bounded_retry(tmp_path,retry):
    pdf,items,complete,period=cash_inputs()
    first=deepcopy(complete);first['observations']['cfo__2022_12_31']=None
    class Provider:
        calls=0
        def extract(self,system,text,schema):
            self.calls+=1
            if self.calls==2:
                assert 'cfo / 2022-12-31' in text
                if retry=='provider_error':raise ProviderError('synthetic timeout')
            return Completion(json.dumps(complete if self.calls==2 and retry=='recover' else first,ensure_ascii=False),'synthetic',1)
    provider=Provider()
    run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=period,line_items=items,
                    output=tmp_path/'extraction',sections=('cash_flow',),compact=True)
    assert provider.calls==2
    current=[f for f in run.facts if f.item_id=='cfo' and f.end.year==2022]
    assert bool(current)==(retry=='recover')
    assert any(f.item_id=='cfi' and f.end.year==2022 for f in run.facts)
    coverage=next(row for row in run.batches[0]['source_coverage'] if row['item_id']=='cfo' and row['period_end']=='2022-12-31')
    assert coverage['source_state']=='numeric_candidate' and coverage['cash_flow_section']=='operating'


@pytest.mark.parametrize('case',['duplicate','split','wrong_packet','definition','ocr','mixed_ocr','missing_year'])
def test_cash_totals_are_not_forced_without_an_unambiguous_section(case):
    pdf,items,_,period=cash_inputs();page=pdf.pages[0]
    if case=='duplicate':pdf=replace(pdf,pages=(page,replace(page,number=2)))
    if case=='split':
        lines=page.text.splitlines();total=next(i for i,t in enumerate(lines) if t.startswith('Чистые денежные средства от операционной'))
        pdf=replace(pdf,pages=(replace(page,text='\n'.join(lines[:total])),Page(2,'\n'.join(lines[:4]+lines[total:]))))
    if case=='definition':items={**items,'other_cfo':items['cfo']}
    if case=='ocr':pdf=replace(pdf,pages=(replace(page,method='ocr'),))
    if case=='mixed_ocr':pdf=replace(pdf,pages=(page,replace(page,number=2,method='ocr')))
    plan=observation_plan(items,period)
    if case=='missing_year':
        for row in plan:row['column_header']='2024'
    target=(Page(99,page.text),) if case=='wrong_packet' else pdf.pages
    rows=source_coverage(target,plan,items,form='cash_flow',pdf=pdf)
    assert all(row['source_state']!='numeric_candidate' for row in rows if row['item_id']=='cfo')


@pytest.mark.parametrize('hfs',[False,True])
def test_cash_balances_keep_column_year_separate_from_balance_date_and_hfs(hfs):
    pdf,items,_,period=cash_inputs()
    line=lambda label,a,b:f'{label:<60}{a:>12}{b:>16}'
    text=pdf.pages[0].text+'\n'+line('Чистое увеличение денежных средств и их эквивалентов','30','20')+'\n'
    text+=line('Денежные средства и их эквиваленты на начало года','10','9')+'\n'
    text+=line('Денежные средства и их эквиваленты на конец года','40','29')+'\n'
    if hfs:
        text+=line('За вычетом денежных средств в активах для продажи','(5)','(4)')+'\n'
        text+=line('Денежные средства и их эквиваленты на конец года','35','25')+'\n'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text=text),))
    keys=('cf_cash_opening','cf_cash_closing_gross','cf_cash_closing_after_hfs')
    items={key:config.line_items()[key] for key in keys}
    rows=source_coverage(pdf.pages,observation_plan(items,period),items,form='cash_flow',pdf=pdf)
    opening=next(r for r in rows if r['item_id']=='cf_cash_opening' and r['column_header']=='2022')
    assert opening['period_end']=='2021-12-31' and opening['source_state']=='numeric_candidate'
    closing=next(r for r in rows if r['item_id']=='cf_cash_closing_gross' and r['column_header']=='2022')
    adjusted=next(r for r in rows if r['item_id']=='cf_cash_closing_after_hfs' and r['column_header']=='2022')
    assert closing['source_state']=='numeric_candidate'
    assert (adjusted['source_state']=='numeric_candidate')==hfs
    if hfs:assert closing['evidence'][0]['end_line']<adjusted['evidence'][0]['start_line']


@pytest.mark.parametrize('fx_first',[False,True])
def test_cash_change_coverage_requires_the_disclosed_fx_side(fx_first):
    pdf,_,_,period=cash_inputs()
    line=lambda label,a,b:f'{label:<60}{a:>12}{b:>16}'
    change=line('Чистое увеличение денежных средств и их эквивалентов','30','20')
    fx=line('Влияние изменений валютных курсов','2','1')
    text=pdf.pages[0].text+'\n'+'\n'.join((fx,change) if fx_first else (change,fx))+'\n'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text=text),))
    items={key:config.line_items()[key] for key in ('cf_cash_change','cf_cash_change_before_fx')}
    rows=source_coverage(pdf.pages,observation_plan(items,period),items,form='cash_flow',pdf=pdf)
    for row in rows:
        expected='cf_cash_change' if fx_first else 'cf_cash_change_before_fx'
        assert (row['source_state']=='numeric_candidate')==(row['item_id']==expected)


@pytest.mark.parametrize('cell,state',[('0','numeric_candidate'),('—','dash'),('','blank')])
def test_cash_total_keeps_literal_zero_dash_and_blank_distinct(cell,state):
    pdf,items,_,period=cash_inputs();lines=pdf.pages[0].text.splitlines()
    number=next(i for i,t in enumerate(lines) if t.startswith('Чистые денежные средства от операционной'))
    label='Чистые денежные средства от операционной деятельности'
    lines[number]=f'{label:<60}{cell:>12}{"95":>16}'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)),))
    rows=source_coverage(pdf.pages,observation_plan(items,period),items,form='cash_flow',pdf=pdf)
    assert next(r for r in rows if r['item_id']=='cfo' and r['column_header']=='2022')['source_state']==state


def test_cash_balance_uses_whole_primary_statement_not_a_misleading_packet_hint():
    pdf,_,_,period=cash_inputs()
    line=f'{"Денежные средства и их эквиваленты на конец года":<60}{"40":>12}{"29":>16}'
    page=replace(pdf.pages[0],text=pdf.pages[0].text+'\n'+line)
    second=Page(2,'\n'.join(pdf.pages[0].text.splitlines()[:4])+'\n'+line)
    pdf=replace(pdf,pages=(page,second))
    items={key:config.line_items()[key] for key in ('cf_cash_closing_gross',)}
    plan=observation_plan(items,period)
    for row in plan:row['source_row_hints']=[{'page':1,'start_line':1,'end_line':1}]
    rows=source_coverage((page,),plan,items,form='cash_flow',pdf=pdf)
    assert all(r['source_state']=='unresolved' for r in rows)

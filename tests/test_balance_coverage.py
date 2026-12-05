"""Полные даты и пропуски в синтетическом незнакомом балансе."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import date

import pytest

from agent import config
from agent.extract.llm import Completion, ProviderError
from agent.extract.pdf_text import PDFText, Page
from agent.extract.pipeline import extract_pdf, observation_plan
from agent.extract.observation_coverage import source_coverage
from agent.extract.schemas import parse_extraction
from agent.extract.table_dates import balance_header
from tests.test_extraction_schema import PERIOD, TEXT, payload


def inputs(style='numeric', second='31.12.2025'):
    headers={
        'numeric':('30.06.2026',second), 'iso':('2026-06-30','2025-12-31'),
        'ru':('30 июня 2026','31 декабря 2025'), 'en':('30 June 2026','31 December 2025'),
        'month_first':('June 30, 2026','December 31, 2025')}
    lines=TEXT.splitlines()[:2]+['Консолидированный отчет о финансовом положении']
    if style=='split':
        lines += [f'{"":60}{"30 июня":>24}{"31 декабря":>24}',f'{"Прим.":>60}{"2026 года":>24}{"2025 года":>24}']
    else:
        a,b=headers[style];lines.append(f'{"":60}{a:>24}{b:>24}')
    rows=[('current_assets','Итого оборотные активы','100','80'),
          ('current_liabilities','Итого краткосрочные обязательства','50','40')]
    response={'number_format':'space_grouped_decimal','unit':'млн руб.',
              'unit_evidence':{'page':1,'start_line':2,'end_line':2},'observations':{}}
    for item,label,a,b in rows:
        lines.append(f'{label:<60}{a:>24}{b:>24}');number=len(lines)
        for day,value in [('2026_06_30',a),('2025_12_31',b)]:
            response['observations'][f'{item}__{day}']={'original_name':label,'raw_value':value,
                'evidence':{'page':1,'start_line':number,'end_line':number},'cash_flow_section':None}
    return PDFText('c'*64,(Page(1,'\n'.join(lines)+'\n'),)),{item:config.line_items()[item] for item,_,_,_ in rows},response


@pytest.mark.parametrize('style',['numeric','iso','ru','en','month_first','split'])
def test_full_dates_keep_header_coordinates_and_bind_exact_stock_date(style):
    pdf,items,_=inputs(style)
    header=balance_header(pdf.pages[0].text.splitlines(),len(pdf.pages[0].text.splitlines()))
    assert header and not header.issue
    assert [day for day,_ in header.columns]==[date(2026,6,30),date(2025,12,31)]
    rows=source_coverage(pdf.pages,observation_plan(items,PERIOD),items,form='balance',pdf=pdf)
    assert len(rows)==4 and all(r['source_state']=='numeric_candidate' for r in rows)
    assert {r['column_date'] for r in rows}=={'2026-06-30','2025-12-31'}
    assert all('<SELECTED_COLUMN>' in r['column_context']['text'] for r in rows)


@pytest.mark.parametrize('retry',['recover','still_null','provider_error','lose_other_row'])
def test_balance_omission_reuses_bounded_retry_and_keeps_good_rows(tmp_path,retry):
    pdf,items,complete=inputs('split')
    first=deepcopy(complete);first['observations']['current_assets__2026_06_30']=None
    class Provider:
        calls=0
        def extract(self,system,text,schema):
            self.calls+=1
            request=json.JSONDecoder().raw_decode(text)[0]
            row=next(r for r in request['requested_observations'] if r['item_id']=='current_assets' and r['period_end']=='2026-06-30')
            assert row['expected_column_date']=='2026-06-30'
            assert row['year_column_context']['column_date']=='2026-06-30'
            if self.calls==2 and retry=='provider_error':raise ProviderError('synthetic timeout')
            response=deepcopy(complete if self.calls==2 and retry in ('recover','lose_other_row') else first)
            if self.calls==2 and retry=='lose_other_row':response['observations']['current_liabilities__2026_06_30']=None
            return Completion(json.dumps(response,ensure_ascii=False),'synthetic',1)
    provider=Provider()
    run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
                    output=tmp_path/'out',sections=('balance',),compact=True)
    assert provider.calls==2
    assert any(f.item_id=='current_liabilities' and f.end==PERIOD.end for f in run.facts)
    assert any(f.item_id=='current_assets' and f.end==PERIOD.end for f in run.facts)==(retry in ('recover','lose_other_row'))


def test_same_year_does_not_allow_a_different_month_column():
    pdf,items,complete=inputs(second='31.12.2026')
    source=complete['observations']['current_assets__2026_06_30']
    data=payload();data['facts']=[{**data['facts'][0],**source,'item_id':'current_assets','column_header':'2026',
        'period_start':None,'period_end':'2026-06-30','statement':'balance','raw_value':'80'}]
    with pytest.raises(ValueError,match='Полная дата'):
        parse_extraction(json.dumps(data,ensure_ascii=False),pdf.pages,ticker='TEST',period=PERIOD,entity_token='Тест',line_items=items)
    data['facts'][0]['raw_value']='100'
    assert parse_extraction(json.dumps(data,ensure_ascii=False),pdf.pages,ticker='TEST',period=PERIOD,entity_token='Тест',line_items=items).facts[0].value==100


@pytest.mark.parametrize('raw',['414','56 399'])
def test_shifted_header_cannot_split_a_numeric_token_or_grouping_space(raw):
    from agent.extract.table_cells import numeric_cells
    from types import SimpleNamespace
    # Boundary 12 splits the token (414) or its single grouping space (56 399).
    line=' '*10+raw+' '*12+'414'
    page=Page(1,line+'\n')
    with pytest.raises(ValueError,match='денежный ряд'):
        numeric_cells(page,SimpleNamespace(start_line=1,end_line=1),[('a',16),('b',32)],'space_grouped_decimal')


@pytest.mark.parametrize('case',['duplicate_date','qualified','year_only','shared_month','invalid_date','later_year_header','duplicate_row','mixed_ocr'])
def test_ambiguous_dates_and_rows_do_not_force_a_balance_number(case):
    pdf,items,_=inputs();lines=pdf.pages[0].text.splitlines()
    if case=='duplicate_date':lines[3]=f'{"":60}{"30.06.2026":>24}{"30.06.2026":>24}'
    if case=='qualified':lines[3]=f'{"":60}{"30.06.2026 (пересчитано)":>24}{"31.12.2025":>24}'
    if case=='year_only':lines[3]=f'{"":60}{"2026":>24}{"2025":>24}'
    if case=='shared_month':lines[3:4]=[f'{"":60}{"30 июня":>24}',f'{"":60}{"2026":>24}{"2025":>24}']
    if case=='invalid_date':lines[3]=f'{"":60}{"31.02.2026":>24}{"31.12.2025":>24}'
    if case=='later_year_header':lines+=['Другая таблица',f'{"":60}{"2026":>24}{"2025":>24}',f'{"Итого оборотные активы":<60}{"200":>24}{"160":>24}']
    if case=='duplicate_row':lines.append(lines[4])
    page=replace(pdf.pages[0],text='\n'.join(lines)+'\n');pdf=replace(pdf,pages=(page,))
    if case=='mixed_ocr':pdf=replace(pdf,pages=(page,replace(page,number=2,method='ocr')))
    rows=source_coverage(pdf.pages,observation_plan(items,PERIOD),items,form='balance',pdf=pdf)
    assert all(r['source_state']!='numeric_candidate' for r in rows if r['item_id']=='current_assets')

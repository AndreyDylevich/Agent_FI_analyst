"""Одинаковые подписи долга в синтетическом незнакомом балансе."""
import json
from copy import deepcopy
from dataclasses import replace

import pytest

from agent import config
from agent.extract.llm import Completion,ProviderError
from agent.extract.pipeline import extract_pdf,observation_plan
from agent.extract.schemas import parse_extraction
from agent.extract.observation_coverage import source_coverage
from tests.test_balance_coverage import staggered_inputs
from tests.test_extraction_schema import PERIOD,payload


def inputs(english=False):
    pdf,_,_=staggered_inputs('(restated)' if english else '(пересмотрено)*',english)
    lines=pdf.pages[0].text.splitlines()[:6]
    result={'number_format':'space_grouped_decimal','unit':'млн руб.',
            'unit_evidence':{'page':1,'start_line':2,'end_line':2},'observations':{}}
    groups=[('NON-CURRENT LIABILITIES' if english else 'ДОЛГОСРОЧНЫЕ ОБЯЗАТЕЛЬСТВА',
             [('debt_long_term','100','80'),('lease_liabilities_long','12','11')]),
            ('CURRENT LIABILITIES' if english else 'КРАТКОСРОЧНЫЕ ОБЯЗАТЕЛЬСТВА',
             [('debt_short_term','9','7'),('lease_liabilities_short','2','1')])]
    for heading,rows in groups:
        lines.append(heading+':')
        for item,a,b in rows:
            name=('Loans and borrowings' if english else 'Кредиты и займы') if item.startswith('debt') else ('Lease liabilities' if english else 'Обязательства по аренде')
            lines.append(f'{name:<60}{a:>24}{b:>24}')
            for day,value in [('2026_06_30',a),('2025_12_31',b)]:
                result['observations'][f'{item}__{day}']={'original_name':name,'raw_value':value,
                    'evidence':{'page':1,'start_line':len(lines),'end_line':len(lines)},'cash_flow_section':None}
        total=('Total '+heading.lower()) if english else 'Итого '+heading.lower()
        lines.append(f'{total:<60}{"200":>24}{"150":>24}')
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)+'\n'),))
    keys={key.rsplit('__',1)[0] for key in result['observations']}
    return pdf,{key:config.line_items()[key] for key in sorted(keys)},result


@pytest.mark.parametrize('english',[False,True])
def test_shared_captions_bind_only_inside_their_own_maturity_section(english):
    pdf,items,_=inputs(english)
    rows=source_coverage(pdf.pages,observation_plan(items,PERIOD),items,form='balance',pdf=pdf)
    assert len(rows)==8 and all(row['source_state']=='numeric_candidate' for row in rows)
    for row in rows:
        expected='non_current_liabilities' if row['item_id'] in ('debt_long_term','lease_liabilities_long') else 'current_liabilities'
        assert row['balance_section']==row['column_context']['balance_section']==expected
        assert row['section_evidence']['start_line']<row['evidence'][0]['start_line']
        assert row['section_bounds']['start_line']<=row['evidence'][0]['start_line']<=row['section_bounds']['end_line']
        assert bool(row['column_qualifiers'])==(row['period_end']=='2025-12-31')


def fact_response(complete,item,source_item=None):
    data=payload();row=deepcopy(data['facts'][0]);row.update(complete['observations'][f'{source_item or item}__2026_06_30'])
    row.update(item_id=item,column_header='2026',period_start=None,period_end='2026-06-30',statement='balance')
    data['facts']=[row]
    return json.dumps(data,ensure_ascii=False)


@pytest.mark.parametrize('item,wrong',[
    ('debt_long_term','debt_short_term'),('debt_short_term','debt_long_term'),
    ('lease_liabilities_long','lease_liabilities_short'),('lease_liabilities_short','lease_liabilities_long')])
def test_correct_date_does_not_allow_a_number_from_the_other_maturity_section(item,wrong):
    pdf,items,response=inputs()
    with pytest.raises(ValueError,match='Раздел баланса'):
        parse_extraction(fact_response(response,item,wrong),pdf.pages,ticker='TEST',period=PERIOD,entity_token='Тест',line_items=items)
    assert len(parse_extraction(fact_response(response,item),pdf.pages,ticker='TEST',period=PERIOD,entity_token='Тест',line_items=items).facts)==1


def test_citation_may_include_its_own_section_header():
    pdf,items,response=inputs()
    response['observations']['debt_long_term__2026_06_30']['evidence']['start_line']-=1
    assert len(parse_extraction(fact_response(response,'debt_long_term'),pdf.pages,ticker='TEST',period=PERIOD,entity_token='Тест',line_items=items).facts)==1


@pytest.mark.parametrize('problem',['missing_long','missing_short','duplicate_heading','mixed_ocr','unknown_heading',
                                  'open_short_section','duplicate_loans','separate_bonds','page_continuation'])
def test_unsupported_sections_do_not_force_shared_loan_captions(problem):
    pdf,items,_=inputs();lines=pdf.pages[0].text.splitlines();target='debt_long_term'
    if problem=='missing_long':lines[6]='Обязательства'
    if problem=='missing_short':lines[10]='Обязательства'
    if problem=='duplicate_heading':lines.insert(7,lines[6])
    if problem=='unknown_heading':lines.insert(7,'ПРОЧИЙ РАЗДЕЛ:')
    if problem=='open_short_section':lines.pop();target='debt_short_term'
    if problem=='duplicate_loans':lines.insert(9,lines[7])
    if problem=='separate_bonds':lines.insert(9,f'{"Облигации":<60}{"40":>24}{"30":>24}')
    pages=(replace(pdf.pages[0],text='\n'.join(lines)+'\n'),)
    if problem=='mixed_ocr':pages=(replace(pages[0],method='ocr'),)
    if problem=='page_continuation':
        pages=(replace(pages[0],text='\n'.join(lines[:7])+'\n'),
               replace(pages[0],number=2,text='Консолидированный отчет о финансовом положении\n'+'\n'.join(lines[7:])+'\n'))
    pdf=replace(pdf,pages=pages)
    rows=source_coverage(pdf.pages,observation_plan(items,PERIOD),items,form='balance',pdf=pdf)
    assert all(row['source_state']!='numeric_candidate' for row in rows if row['item_id']==target)


@pytest.mark.parametrize('mode',['recovered','repeated_null','provider_error'])
def test_section_hints_recover_omissions_without_losing_valid_lease_rows(tmp_path,mode):
    pdf,items,response=inputs()
    class Provider:
        calls=0
        def extract(self,system,text,schema):
            self.calls+=1
            request=json.JSONDecoder().raw_decode(text)[0]
            for row in request['requested_observations']:
                expected=items[row['item_id']]['balance_binding']['section']
                assert row['expected_balance_section']==expected
                assert row['source_row_hints']==row['numeric_source_candidates']
                assert row['balance_section_evidence']['page']==1
            if mode=='provider_error' and self.calls==2:raise ProviderError('synthetic timeout')
            data=deepcopy(response)
            if self.calls==1 or mode=='repeated_null':
                for key in data['observations']:
                    if key.startswith('debt_'):data['observations'][key]=None
            return Completion(json.dumps(data,ensure_ascii=False),'synthetic',0)
    provider=Provider();run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
                                      output=tmp_path/'out',sections=('balance',),compact=True)
    assert provider.calls==2 and len(run.facts)==(8 if mode=='recovered' else 4)
    assert len([fact for fact in run.facts if fact.item_id.startswith('lease_')])==4


@pytest.mark.parametrize('token,state',[('0','numeric_candidate'),('-','dash'),('','blank')])
def test_literal_zero_dash_and_empty_cell_keep_distinct_source_states(token,state):
    pdf,items,_=inputs();lines=pdf.pages[0].text.splitlines()
    lines[7]=f'{"Кредиты и займы":<60}{token:>24}{"80":>24}'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)+'\n'),))
    rows=source_coverage(pdf.pages,observation_plan(items,PERIOD),items,form='balance',pdf=pdf)
    row=next(row for row in rows if row['item_id']=='debt_long_term' and row['period_end']=='2026-06-30')
    assert row['source_state']==state

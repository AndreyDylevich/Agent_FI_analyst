"""Общая опись: пропуски строк, слияние рядов и двойной учёт не закрываются равенством сумм."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import date

import pytest

from agent.extract.cash_inventory import find_cash_regions,run_cash_inventory,validate_inventory
from agent.extract.llm import Completion
from agent.extract.pdf_text import Page,PDFText
from agent.extract.schemas import source_context
from agent.metrics.engine import Period

PERIOD=Period(date(2022,1,1),date(2022,12,31),'FY')


def inputs():
    lines=['ПАО Тест. Консолидированная финансовая отчетность по МСФО за 2022 год.',
           'Консолидированный отчет о движении денежных средств',
           '(в миллионах российских рублей)',f'{"":60}{"2022":>12}{"2021":>16}']
    answers={}
    descriptions={
        'operating':('операционной',[
            ('component','Чистая прибыль','100','90',[]),
            ('component','Амортизация','20','10',[]),
            ('subtotal','','120','100',[0,1]),
            ('component','Увеличение дебиторской задолженности','(10)','(5)',[]),
            ('total','Чистые денежные средства от операционной деятельности','110','95',[2,3])]),
        'investing':('инвестиционной',[
            ('component','Приобретение основных средств','(40)','(35)',[]),
            ('component','Приобретение нематериальных активов','(10)',None,[]),
            ('total','Чистые денежные средства от инвестиционной деятельности','(50)','(35)',[0,1])]),
        'financing':('финансовой',[
            ('component','Получение кредитов','50','30',[]),
            ('component','Погашение кредитов','(20)','(10)',[]),
            ('total','Чистые денежные средства от финансовой деятельности','30','20',[0,1])])}
    for section,(label,rows) in descriptions.items():
        heading='Движение денежных средств от '+label+' деятельности:'
        lines.append(heading);start=len(lines);ids=[]
        structured=[{'role':'heading','original_name':heading,'evidence':{'page':1,'start_line':start,'end_line':start},
                     'values':{'2022':None,'2021':None},'children':[]}]
        for role,name,a,b,children in rows:
            lines.append(f'{name:<60}{a:>12}{b if b is not None else "—":>16}')
            key=len(lines);ids.append(key)
            structured.append({'role':role,'original_name':name,'evidence':{'page':1,'start_line':key,'end_line':key},
                'values':{'2022':a,'2021':b},'children':[ids[i] for i in children]})
        answers[section]={'number_format':'space_grouped_decimal','unit':'млн руб.',
            'unit_evidence':{'page':1,'start_line':3,'end_line':3},'rows':structured}
    pdf=PDFText('b'*64,(Page(1,'\n'.join(lines)),))
    context=source_context(pdf.pages,ticker='TEST',period=PERIOD,entity_token='Тест',line_items={})
    return pdf,answers,context


def validate(pdf,answer,context,section='operating'):
    regions,issues=find_cash_regions(pdf)
    assert not issues
    return validate_inventory(json.dumps(answer,ensure_ascii=False),pdf,regions[section],
        ticker='TEST',entity_token='Тест',period=PERIOD,context=context)


def test_nested_totals_cover_each_source_row_without_counting_children_twice():
    pdf,answers,ctx=inputs()
    regions,issues=find_cash_regions(pdf)
    assert set(regions)=={'operating','investing','financing'} and not issues
    result=validate(pdf,answers['operating'],ctx)
    assert result['source_line_coverage_verified'] and all(c['status']=='пройдено' for c in result['checks'])
    assert result['annual_results'][0]['value']==110000000
    assert result['annual_results'][1]['value']==95000000
    partial=validate(pdf,answers['investing'],ctx,'investing')
    assert [r['status'] for r in partial['annual_results']]==['пройдено','недостаточно_данных']
    assert partial['rows'][2]['values_normalized']['2021'] is None
    assert not partial['canonical_values_promoted']


@pytest.mark.parametrize('problem',['omitted','merged','heading','duplicate','descendants','null','column','label','unit'])
def test_incomplete_or_fabricated_inventory_cannot_be_accepted(problem):
    pdf,answers,ctx=inputs();answer=deepcopy(answers['operating']);rows=answer['rows']
    if problem=='omitted':rows.pop(4)
    if problem=='merged':rows[1]['evidence']['end_line']=rows[2]['evidence']['end_line'];rows.pop(2)
    if problem=='heading':rows[1].update(role='heading',values={'2022':None,'2021':None})
    if problem=='duplicate':rows[3]['children']=[rows[1]['evidence']['start_line']]*2
    if problem=='descendants':rows[-1]['children']=[r['evidence']['start_line'] for r in rows[1:-1]]
    if problem=='null':rows[1]['values']['2022']=None
    if problem=='column':rows[1]['values']['2022']='90'
    if problem=='label':rows[1]['original_name']='Вычисленная другая строка'
    if problem=='unit':answer['unit']='тыс. руб.'
    with pytest.raises(ValueError):validate(pdf,answer,ctx)


def test_source_dash_is_not_a_zero_even_when_that_would_close_the_section():
    pdf,answers,ctx=inputs();answer=deepcopy(answers['investing'])
    answer['rows'][2]['values']['2021']='0'
    with pytest.raises(ValueError,match='Прочерк|прочерк'):validate(pdf,answer,ctx,'investing')


def test_ambiguous_or_multipage_boundaries_are_not_declared_complete():
    pdf,answers,ctx=inputs()
    duplicated=replace(pdf,pages=(*pdf.pages,Page(2,pdf.pages[0].text)))
    regions,issues=find_cash_regions(duplicated)
    assert not regions and len(issues)==3


def test_fresh_inventory_replays_without_provider_and_modified_cache_fails(tmp_path):
    pdf,answers,ctx=inputs()
    class Provider:
        def extract(self,system,text,schema):
            request=json.JSONDecoder().raw_decode(text)[0]
            return Completion(json.dumps(answers[request['section']],ensure_ascii=False),'test',17)
    class NoProvider:
        def extract(self,*args):raise AssertionError('API запрещён')
    old=tmp_path/'old'
    first=run_cash_inventory(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,output=old)
    assert first['ok'] and not first['all_sections_reconciled'] and len(first['batches'])==3
    replay=run_cash_inventory(pdf,NoProvider(),ticker='TEST',entity_token='Тест',period=PERIOD,
        output=tmp_path/'new',reuse_from=old,cached_only=True)
    assert replay['ok'] and sum(b['tokens'] for b in replay['batches'])==0
    assert replay['sections']==first['sections']
    (old/'operating_attempt_1.json').write_text('{}')
    bad=run_cash_inventory(pdf,NoProvider(),ticker='TEST',entity_token='Тест',period=PERIOD,
        output=tmp_path/'bad',reuse_from=old,cached_only=True)
    assert not bad['ok'] and 'operating' in bad['issues']


def test_real_source_discrepancy_is_retained_after_retry(tmp_path):
    pdf,answers,ctx=inputs();answers['financing']['rows'][-1]['values']['2022']='31'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text=pdf.pages[0].text.replace('          30              20','          31              20')),))
    # Меняем ровно исходную конечную строку, оставляя компоненты 50 и (20).
    line=answers['financing']['rows'][-1]['evidence']['start_line'];lines=pdf.pages[0].text.splitlines()
    lines[line-1]=f'{answers["financing"]["rows"][-1]["original_name"]:<60}{"31":>12}{"20":>16}'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)),))
    class Provider:
        def extract(self,system,text,schema):
            request=json.JSONDecoder().raw_decode(text)[0]
            return Completion(json.dumps(answers[request['section']],ensure_ascii=False),'test',17)
    report=run_cash_inventory(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,output=tmp_path/'out')
    assert not report['ok'] and len(report['batches'])==4
    section=next(s for s in report['sections'] if s['section']=='financing')
    assert section['annual_results'][0]['status']=='расхождение'
    assert section['rows'][-1]['values_normalized']['2022']==31000000

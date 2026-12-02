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


def inputs(wrap=False,second_subtotal=False):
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
    if second_subtotal:
        operating=descriptions['operating'][1]
        operating.insert(-1,('subtotal','Денежные средства после\n изменений капитала','110','95',[2,3]))
        role,name,a,b,_=operating[-1];operating[-1]=(role,name,a,b,[4])
    for section,(label,rows) in descriptions.items():
        heading='Движение денежных средств от '+label+' деятельности:'
        if wrap and section=='operating':heading='Движение денежных средств\n от операционной деятельности:'
        start=len(lines)+1;lines.extend(heading.splitlines());ids=[]
        structured=[{'role':'heading','original_name':heading,'evidence':{'page':1,'start_line':start,'end_line':len(lines)},
                     'values':{'2022':None,'2021':None},'children':[]}]
        for role,name,a,b,children in rows:
            if wrap and name=='Амортизация':name='Амортизация основных средств\n и нематериальных активов'
            key=len(lines)+1;parts=name.split('\n');lines.extend(parts[:-1])
            lines.append(f'{parts[-1]:<60}{a:>12}{b if b is not None else "—":>16}')
            ids.append(key)
            structured.append({'role':role,'original_name':name,'evidence':{'page':1,'start_line':key,'end_line':len(lines)},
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


def test_source_caption_binding_restores_only_metadata_not_financial_values():
    pdf,answers,ctx=inputs(wrap=True);answer=deepcopy(answers['operating'])
    answer['rows']=[r for r in answer['rows'] if r['role']!='heading']
    row=next(r for r in answer['rows'] if 'Амортизация' in r['original_name'])
    first,last=row['evidence']['start_line'],row['evidence']['end_line']
    row['evidence']['start_line']=last
    for r in answer['rows']:r['children']=[last if c==first else c for c in r['children']]
    snapshot=deepcopy(answer)
    result=validate(pdf,answer,ctx)
    assert answer==snapshot and all(c['status']=='пройдено' for c in result['checks'])
    assert next(r for r in result['rows'] if 'Амортизация' in r['original_name'])['evidence']['start_line']==first
    assert {n['kind'] for n in result['source_binding_notes']}>={'caption_address_bound','child_addresses_bound','source_heading_bound'}
    missing=deepcopy(answers['investing']);missing['rows'][2]['values']['2021']='—'
    assert validate(pdf,missing,ctx,'investing')['rows'][2]['values_normalized']['2021'] is None


def test_hyphenated_caption_wrap_preserves_model_text_and_requires_the_source_hyphen():
    pdf,answers,ctx=inputs(wrap=True);answer=deepcopy(answers['operating'])
    row=next(r for r in answer['rows'] if 'Амортизация' in r['original_name'])
    first,last=row['evidence']['start_line'],row['evidence']['end_line']
    lines=pdf.pages[0].text.splitlines()
    lines[first-1]='Амортизация финансово-'
    lines[last-1]=f'{" промышленных активов":<60}{"20":>12}{"10":>16}'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)),))
    row['original_name']='Амортизация финансово-промышленных активов'
    before=deepcopy(answer);result=validate(pdf,answer,ctx)
    assert answer==before and all(c['status']=='пройдено' for c in result['checks'])
    bound=next(r for r in result['rows'] if r['evidence']['start_line']==first)
    assert bound['original_name']==row['original_name']
    assert bound['source_caption']=='Амортизация финансово-\n промышленных активов'
    assert any(n['kind']=='caption_typography_bound' for n in result['source_binding_notes'])
    row['original_name']='Амортизация финансовопромышленных активов'
    with pytest.raises(ValueError):validate(pdf,answer,ctx)


def test_empty_subtotal_caption_is_copied_from_selected_source_without_changing_model_values():
    pdf,answers,ctx=inputs();answer=deepcopy(answers['operating'])
    row=next(r for r in answer['rows'] if r['role']=='subtotal')
    line=row['evidence']['start_line'];lines=pdf.pages[0].text.splitlines()
    lines[line-1]=f'{"Средства до изменения оборотного капитала":<60}{"120":>12}{"100":>16}'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)),))
    snapshot=deepcopy(answer);result=validate(pdf,answer,ctx)
    bound=next(r for r in result['rows'] if r['role']=='subtotal')
    assert answer==snapshot and bound['original_name']==''
    assert bound['source_caption']=='Средства до изменения оборотного капитала'
    assert bound['values']==row['values'] and all(c['status']=='пройдено' for c in result['checks'])
    assert any(n['kind']=='subtotal_caption_bound' for n in result['source_binding_notes'])
    # Отсутствие слагаемого и неправильное число этим уточнением не исправляются.
    row['children']=row['children'][1:]
    with pytest.raises(ValueError):validate(pdf,answer,ctx)
    row['values']['2022']='121'
    with pytest.raises(ValueError):validate(pdf,answer,ctx)
    row['role']='component';row['children']=[]
    with pytest.raises(ValueError):validate(pdf,answer,ctx)


def test_retry_keeps_source_amounts_visible_when_a_wrapped_subtotal_omits_its_base(tmp_path):
    pdf,answers,ctx=inputs(second_subtotal=True)
    correct=deepcopy(answers['operating']);correct['rows'][-1]['children']=[]
    second=next(r for r in correct['rows'] if r['role']=='subtotal' and r['original_name'])
    first,last=second['evidence']['start_line'],second['evidence']['end_line']
    second['original_name']='';second['evidence']['start_line']=last
    correct['rows'][-1]['children']=[]
    bad=deepcopy(correct)
    subtotal=next(r for r in bad['rows'] if r['evidence']['end_line']==last)
    subtotal['children']=subtotal['children'][1:]
    checked=validate(pdf,bad,ctx)
    assert any(c['status']=='расхождение' for c in checked['checks'])
    bound=next(r for r in checked['rows'] if r['evidence']['start_line']==first)
    assert bound['source_caption']=='Денежные средства после изменений капитала'
    assert bound['values']=={'2022':'110','2021':'95'}
    class Provider:
        calls=0
        def extract(self,system,text,schema):
            request,end=json.JSONDecoder().raw_decode(text)
            if request['section']=='operating':
                self.calls+=1
                if self.calls==2:
                    assert 'Проверенные исходные суммы' in text[end:]
                    assert '"2022": "110"' in text[end:] and '"2022": "120"' in text[end:]
                answer=bad if self.calls==1 else correct
            else:answer=answers[request['section']]
            return Completion(json.dumps(answer,ensure_ascii=False),'test',17)
    report=run_cash_inventory(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,output=tmp_path/'out')
    assert report['ok'] and len(report['batches'])==4
    assert report['batches'][0]['accepted'] is False
    assert all(c['status']=='пройдено' for c in report['sections'][0]['checks'])


def test_running_subtotal_binds_the_whole_frontier_and_does_not_accept_explicit_children():
    pdf,answers,ctx=inputs(second_subtotal=True);answer=deepcopy(answers['operating'])
    for row in answer['rows']:
        if row['role']=='subtotal':row.update(role='running_subtotal',children=[])
    answer['rows'][-1]['children']=[]
    result=validate(pdf,answer,ctx)
    assert all(c['status']=='пройдено' for c in result['checks'])
    subtotals=[r for r in result['rows'] if r['role']=='subtotal']
    assert len(subtotals)==2 and all(r['model_role']=='running_subtotal' for r in subtotals)
    assert len(subtotals[0]['children'])==2 and len(subtotals[1]['children'])==2
    assert sum(n['kind']=='running_subtotal_frontier' for n in result['source_binding_notes'])==2
    target=next(r for r in answer['rows'] if r['role']=='running_subtotal')
    target['children']=[answer['rows'][1]['evidence']['start_line']]
    with pytest.raises(ValueError,match='children='):validate(pdf,answer,ctx)


def test_partial_subtotal_keeps_earlier_base_for_the_terminal_total():
    pdf,answers,ctx=inputs();answer=deepcopy(answers['operating'])
    row=next(r for r in answer['rows'] if r['role']=='subtotal');key=row['evidence']['start_line']
    row.update(role='partial_subtotal',children=[row['children'][-1]],values={'2022':'20','2021':'10'})
    lines=pdf.pages[0].text.splitlines();lines[key-1]=f'{"":<60}{"20":>12}{"10":>16}'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)),))
    answer['rows'][-1]['children']=[]
    result=validate(pdf,answer,ctx)
    subtotal=next(r for r in result['rows'] if r['role']=='subtotal')
    assert subtotal['model_role']=='partial_subtotal' and len(subtotal['children'])==1
    assert len(result['rows'][-1]['children'])==3
    assert all(c['status']=='пройдено' for c in result['checks'])


@pytest.mark.parametrize('base',[0,1])
def test_unambiguous_metadata_indices_and_unit_address_are_bound_without_changing_scale(base):
    pdf,answers,ctx=inputs();answer=deepcopy(answers['financing'])
    answer['unit_evidence']={'page':1,'start_line':4,'end_line':4}
    answer['rows'][-1].update(role='subtotal',children=[base,base+1,base+2])
    before=deepcopy(answer)
    result=validate(pdf,answer,ctx,'financing')
    assert answer==before and result['rows'][-1]['role']=='total'
    assert result['unit']=='млн руб.' and all(r['status']=='пройдено' for r in result['annual_results'])
    assert {n['kind'] for n in result['source_binding_notes']}>={'unit_address_bound','source_total_role_bound','child_addresses_bound'}


def test_terminal_total_consumes_frontier_and_heading_cannot_hide_a_missing_value_row():
    pdf,answers,ctx=inputs();answer=deepcopy(answers['operating'])
    answer['rows'][-1]['children']=[]
    result=validate(pdf,answer,ctx)
    assert all(c['status']=='пройдено' for c in result['checks'])
    assert any(n['kind']=='terminal_total_frontier' for n in result['source_binding_notes'])
    answer['rows'][0]['evidence']['end_line']=answer['rows'][1]['evidence']['end_line']
    answer['rows'].pop(1)
    with pytest.raises(ValueError):validate(pdf,answer,ctx)


def test_ambiguous_or_multipage_boundaries_are_not_declared_complete():
    pdf,answers,ctx=inputs()
    duplicated=replace(pdf,pages=(*pdf.pages,Page(2,pdf.pages[0].text)))
    regions,issues=find_cash_regions(duplicated)
    assert not regions and len(issues)==3


def test_unit_is_validated_even_if_all_source_cells_are_dashes():
    pdf,answers,ctx=inputs();answer=deepcopy(answers['investing'])
    lines=pdf.pages[0].text.splitlines()
    for row in answer['rows'][1:]:
        row['values']={'2022':None,'2021':None}
        lines[row['evidence']['start_line']-1]=f'{row["original_name"]:<60}{"—":>12}{"—":>16}'
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)),))
    answer['unit']='тыс. руб.'
    with pytest.raises(ValueError,match='Масштаб'):validate(pdf,answer,ctx,'investing')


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
    history=json.loads((old/'cash_inventory_check.json').read_text())
    for batch in history['batches']:batch.update(accepted=False,error='Прежняя версия валидатора')
    (old/'cash_inventory_check.json').write_text(json.dumps(history,default=str))
    recovered=run_cash_inventory(pdf,NoProvider(),ticker='TEST',entity_token='Тест',period=PERIOD,
        output=tmp_path/'recovered',reuse_from=old,cached_only=True)
    assert recovered['ok'] and all(not b['original_accepted'] for b in recovered['batches'])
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


def test_changed_pinned_archive_stops_before_creating_model_client(tmp_path,monkeypatch):
    from agent.tools import check_ifrs_cash_inventory as tool
    entry=json.loads(tool.MANIFEST.read_text())['documents'][0]
    archive=tmp_path/'archive';(archive/'pdf').mkdir(parents=True)
    (archive/'pdf'/f'{entry["pdf_sha256"]}.pdf').write_bytes(b'%PDF-corrupted')
    def no_client(*args):raise AssertionError('Изменённый PDF нельзя отправлять провайдеру')
    monkeypatch.setattr(tool.GigaChatProvider,'from_env',no_client)
    output=tmp_path/'out'
    assert tool.main(['--ticker',entry['ticker'],'--year',str(entry['expected_year']),
        '--archive',str(archive),'--output',str(output)])==1
    report=json.loads((output/'cash_inventory_source_check.json').read_text())
    assert 'SHA256' in report['error'] and not report['canonical_values_promoted']

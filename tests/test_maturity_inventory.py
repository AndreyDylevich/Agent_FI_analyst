"""Незнакомые матрицы сроков: обе оси, раздельные денежные базы, прочерки и точные колонки."""
import json
from copy import deepcopy
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from agent.extract.pdf_text import PDFText,Page
from agent.extract.llm import Completion
from agent.extract.maturity_inventory import find_regions,validate_inventory,run_maturity_inventory,verify_saved_report
from agent.metrics.engine import Period

PERIOD=Period(date(2026,1,1),date(2026,12,31),'FY')
TITLE='ПАО Тест. Консолидированная финансовая отчетность по МСФО.\nЗа год, закончившийся 31 декабря 2026 года. В миллионах российских рублей.'
def address(first,last=None):return {'page':2,'start_line':first,'end_line':last or first}
def line(name,*values):return f'{name:<55}'+''.join(f'{v:>30}' for v in values)
def fixture(orientation='columns',missing=False):
    start=['ПАО Тест','','ПРИМЕЧАНИЯ К КОНСОЛИДИРОВАННОЙ ФИНАНСОВОЙ ОТЧЕТНОСТИ','(в миллионах российских рублей)','','2. ДОЛГОВЫЕ ОБЯЗАТЕЛЬСТВА']
    if orientation=='columns':
        start+=['В таблице приведен график погашения основной суммы и процентов.','На 31 декабря 2026 года',line('','Облигации','Кредиты'),'']
        names=['2027','2028','Итого договорный недисконтированный поток','За вычетом процентов','Итого долговые обязательства'];values=[['100','200'],['100','-' if missing else '200'],['200','400'],['(20)','(40)'],['180','360']]
        roles=['payment_bucket','payment_bucket','contractual_total','interest_adjustment','carrying_amount']
        columns=[{'role':'instrument','original_name':name,'evidence':address(9)} for name in ['Облигации','Кредиты']]
        first=11
    else:
        start+=['В таблице приведены сроки погашения финансовой задолженности.',line('','До 1 года','Более 1 года','Итого, включая проценты','Балансовая стоимость'),'На 31 декабря 2026 года']
        names=['Кредиты','Обязательства по аренде',''];values=[['60','-' if missing else '40','100','90'],['20','30','50','35'],['80','70','150','125']]
        roles=['instrument','instrument','all_instruments_total'];first=10
        columns=[{'role':role,'original_name':name,'evidence':address(8)} for name,role in zip(['До 1 года','Более 1 года','Итого, включая проценты','Балансовая стоимость'],['duration_bucket','duration_bucket','contractual_total','carrying_amount'])]
    start +=[line(name,*v) for name,v in zip(names,values)]
    pdf=PDFText('e'*64,(Page(1,TITLE),Page(2,'\n'.join(start)+'\n')))
    data={'number_format':'space_grouped_decimal','unit':'млн руб.','unit_evidence':address(4),'columns':columns,
        'rows':[{'role':role,'original_name':name,'evidence':address(first+i),'values':[None if v=='-' else v for v in vs]} for i,(name,role,vs) in enumerate(zip(names,roles,values))]}
    return pdf,data

def checked(pdf,data):
    regions,issues=find_regions(pdf,PERIOD);assert len(regions)==1 and not issues
    return validate_inventory(json.dumps(data,ensure_ascii=False),pdf,regions[0])

@pytest.mark.parametrize('orientation',['columns','rows'])
def test_two_axes_preserve_raw_cells_and_keep_carrying_distinct(orientation):
    pdf,data=fixture(orientation);result=checked(pdf,data)
    assert result['source_coverage_verified'] and all(c['status']=='пройдено' for c in result['checks'])
    assert result['rows'][-1]['values_normalized'][-1] != result['rows'][-2]['values_normalized'][-1]
    assert result['region']['as_of']=='2026-12-31'
    assert result['rows'][0]['values_raw']==data['rows'][0]['values']

@pytest.mark.parametrize('orientation',['columns','rows'])
def test_missing_cells_do_not_become_zero_or_false_reconciliation(orientation):
    pdf,data=fixture(orientation,True);result=checked(pdf,data)
    assert any(c['status']=='недостаточно_данных' for c in result['checks'])
    assert not any(c['status']=='расхождение' for c in result['checks'])
    assert any(v is None for r in result['rows'] for v in r['values_normalized'])

@pytest.mark.parametrize('problem',['swap','wrong_amount','zero_missing','wrong_sign','omit','broad','fake_label','partial_header','wrong_unit','foreign_unit','date_header','carry_as_contract','inconsistent_roles','invent_total','overlap','duplicate_total'])
def test_invalid_source_or_semantics_is_rejected(problem):
    orientation='rows' if problem in ('carry_as_contract','invent_total','duplicate_total') else 'columns'
    pdf,data=fixture(orientation,problem=='zero_missing')
    if problem=='swap':data['rows'][0]['values'].reverse()
    if problem=='wrong_amount':data['rows'][0]['values'][0]='101'
    if problem=='zero_missing':data['rows'][1]['values'][1]='0'
    if problem=='wrong_sign':data['rows'][-2]['values'][0]='20'
    if problem=='omit':data['rows'].pop(1)
    if problem=='broad':data['rows'][0]['evidence']['end_line']+=1
    if problem=='fake_label':data['rows'][0]['original_name']='2029'
    if problem=='partial_header':data['columns'][0]['original_name']='Обли'
    if problem=='wrong_unit':data['unit']='руб.'
    if problem=='foreign_unit':pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],text=pdf.pages[1].text.replace('российских рублей','долларов США'))))
    if problem=='date_header':data['columns'][0]['evidence']=address(8)
    if problem=='carry_as_contract':data['columns'][-1]['role']='contractual_total'
    if problem=='inconsistent_roles':data['rows'][0]['role']='instrument'
    if problem=='invent_total':data['rows'][-1]['original_name']='Итого'
    if problem=='overlap':data['rows'][1]['evidence']=dict(data['rows'][0]['evidence'])
    if problem=='duplicate_total':data['rows'][0]['role']='all_instruments_total'
    with pytest.raises(ValueError):checked(pdf,data)


def test_actual_arithmetic_discrepancy_is_retained_and_not_repaired():
    pdf,data=fixture();pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],text=pdf.pages[1].text.replace(line('Итого долговые обязательства','180','360'),line('Итого долговые обязательства','181','360')))))
    data['rows'][-1]['values'][0]='181';result=checked(pdf,data)
    assert any(c['status']=='расхождение' for c in result['checks'])
    assert result['rows'][-1]['values_raw'][0]=='181'


def test_repeated_snapshot_dates_are_not_merged():
    pdf,data=fixture('rows');p=pdf.pages[1];lines=p.text.splitlines();second=lines[9:];text='\n'.join(lines+['На 31 декабря 2025 года']+second)+'\n';pdf=replace(pdf,pages=(pdf.pages[0],replace(p,text=text)))
    regions,issues=find_regions(pdf,PERIOD)
    assert not issues and [r.as_of for r in regions]==['2026-12-31','2025-12-31']
    assert regions[0].end_line<regions[1].start_line

@pytest.mark.parametrize('problem',['ocr','mixed_columns','unknown_date','no_schedule'])
def test_unsupported_layout_does_not_create_maturity_facts(problem):
    pdf,data=fixture();p=pdf.pages[1]
    if problem=='ocr':p=replace(p,method='ocr')
    if problem=='mixed_columns':p=replace(p,text=p.text.replace(line('2027','100','200'),line('2027','100','200','300')))
    if problem=='unknown_date':p=replace(p,text=p.text.replace('На 31 декабря 2026 года','На 31 декабря 2024 года'))
    if problem=='no_schedule':p=replace(p,text=p.text.replace('В таблице приведен график погашения основной суммы и процентов.','Движение долга: на начало и на конец года.'))
    regions,issues=find_regions(replace(pdf,pages=(pdf.pages[0],p)),PERIOD)
    assert not regions and bool(issues)==(problem!='no_schedule')

class Replay:
    def __init__(self,data):self.data=data;self.calls=0
    def extract(self,*args):self.calls+=1;return Completion(json.dumps(self.data,ensure_ascii=False),'test-replay',17)


def test_runner_replay_and_saved_validation_require_unmodified_raw_response(tmp_path):
    pdf,data=fixture('rows');provider=Replay(data);options={'ticker':'TEST','entity_token':'Тест','period':PERIOD}
    report=run_maturity_inventory(pdf,provider,output=tmp_path/'first',**options)
    assert report['ok'] and provider.calls==1 and not report['canonical_values_promoted']
    verify_saved_report(tmp_path/'first',pdf,**options)
    reused=run_maturity_inventory(pdf,provider,output=tmp_path/'again',reuse_from=tmp_path/'first',cached_only=True,**options)
    assert reused['ok'] and provider.calls==1 and reused['tables']==report['tables']
    path=tmp_path/'first'/report['batches'][0]['file'];path.write_text('{}')
    with pytest.raises(ValueError,match='сумма'):verify_saved_report(tmp_path/'first',pdf,**options)
    broken=run_maturity_inventory(pdf,provider,output=tmp_path/'broken',reuse_from=tmp_path/'first',cached_only=True,**options)
    assert not broken['ok'] and provider.calls==1


def test_saved_matrix_tampering_is_rejected(tmp_path):
    pdf,data=fixture();options={'ticker':'TEST','entity_token':'Тест','period':PERIOD}
    report=run_maturity_inventory(pdf,Replay(data),output=tmp_path,**options)
    report['tables'][0]['rows'][0]['values_normalized'][0]='0';(tmp_path/'maturity_inventory_check.json').write_text(json.dumps(report,default=str))
    with pytest.raises(ValueError,match='изменились'):verify_saved_report(tmp_path,pdf,**options)


def test_not_found_is_not_proof_of_absence_and_never_calls_provider(tmp_path):
    pdf,data=fixture();pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],text=pdf.pages[1].text.replace('график погашения','движение остатка'))))
    provider=Replay(data);report=run_maturity_inventory(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,output=tmp_path)
    assert report['ok'] and report['detection_status']=='not_found_in_selected_notes' and not report['absence_of_disclosure_proven'] and provider.calls==0


def test_negative_source_audit_is_reloadable_without_turning_discrepancy_into_success(tmp_path):
    pdf,data=fixture();pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],text=pdf.pages[1].text.replace(line('Итого долговые обязательства','180','360'),line('Итого долговые обязательства','181','360')))))
    data['rows'][-1]['values'][0]='181';provider=Replay(data);options={'ticker':'TEST','entity_token':'Тест','period':PERIOD}
    report=run_maturity_inventory(pdf,provider,output=tmp_path,**options)
    assert provider.calls==2 and not report['ok'] and report['arithmetic_summary']['расхождение']==1
    assert not verify_saved_report(tmp_path,pdf,**options)['ok']
    report['ok']=True;(tmp_path/'maturity_inventory_check.json').write_text(json.dumps(report,default=str))
    with pytest.raises(ValueError,match='статус'):verify_saved_report(tmp_path,pdf,**options)


@pytest.mark.parametrize('orientation',['columns','rows'])
def test_source_hints_scope_labels_and_addresses_without_financial_values(orientation):
    from agent.extract.maturity_inventory import _contract
    pdf,data=fixture(orientation);region=find_regions(pdf,PERIOD)[0][0];request,schema,_=_contract(pdf,region)
    assert request['row_label_is_not_a_money_column'] is True
    assert len(request['source_columns'])==len(data['columns'])
    assert [r['original_name'] for r in request['source_rows']]==[r['original_name'] for r in data['rows']]
    assert all(set(r)=={'original_name','evidence'} for r in request['source_rows'])
    hints=json.dumps({'columns':request['source_columns'],'rows':request['source_rows']})
    assert '"100"' not in hints and '"200"' not in hints and 'values' not in hints
    if orientation=='columns':assert schema['properties']['columns']['items']['properties']['role']['enum']==['instrument']


@pytest.mark.parametrize('orientation',['columns','rows'])
def test_contract_address_objects_are_independent_and_keep_their_own_bounds(orientation):
    from agent.extract.maturity_inventory import _contract
    pdf,data=fixture(orientation);region=find_regions(pdf,PERIOD)[0][0];request,schema,_=_contract(pdf,region)
    props=schema['properties'];unit=props['unit_evidence'];columns=props['columns']['items']['properties']['evidence'];rows=props['rows']['items']['properties']['evidence']
    assert len({id(unit),id(columns),id(rows)})==3
    assert 'enum' not in unit and unit['properties']['end_line']['maximum']==5
    assert columns['enum']==[request['source_columns'][0]['evidence']]
    assert rows['enum']==[r['evidence'] for r in request['source_rows']]
    assert columns['enum']!=rows['enum']
    if orientation=='columns':assert 'all_instruments_total' not in props['rows']['items']['properties']['role']['enum']
    else:assert props['rows']['items']['properties']['role']['enum']==['instrument','all_instruments_total']


def grouped_fixture():
    pdf,data=fixture();page=pdf.pages[1];text=page.text
    for row in data['rows']:
        original=list(row['values'])
        grouped=[]
        for value in original:
            negative=value.startswith('(');digits=value.strip('()')
            grouped.append(('(' if negative else '')+digits+' 000'+(')' if negative else ''))
        text=text.replace(line(row['original_name'],*original),line(row['original_name'],*grouped));row['values']=grouped
    pdf=replace(pdf,pages=(pdf.pages[0],replace(page,text=text)));data['number_format']='comma_grouped_dot_decimal'
    return pdf,data


def test_source_format_binding_only_changes_metadata_and_retains_all_raw_tokens():
    pdf,data=grouped_fixture();before=deepcopy(data);result=checked(pdf,data)
    assert result['number_format']=='space_grouped_decimal' and result['model_number_format']=='comma_grouped_dot_decimal'
    assert result['source_bindings'][0]['kind']=='source_number_format' and not result['source_bindings'][0]['monetary_tokens_changed']
    assert data==before and all(c['status']=='пройдено' for c in result['checks'])
    assert [r['values_raw'] for r in result['rows']]==[r['values'] for r in data['rows']]


def test_source_format_binding_cannot_repair_rewritten_grouping_or_numbers():
    pdf,data=grouped_fixture();data['rows'][0]['values'][0]='100,000'
    with pytest.raises(ValueError,match='точный токен'):checked(pdf,data)


def test_ambiguous_plain_integers_do_not_infer_a_different_format():
    pdf,data=fixture();data['number_format']='comma_grouped_dot_decimal';result=checked(pdf,data)
    assert result['number_format']=='comma_grouped_dot_decimal' and 'model_number_format' not in result
    assert not result['source_bindings']


def test_unknown_saved_number_format_binding_version_is_rejected(tmp_path):
    pdf,data=grouped_fixture();options={'ticker':'TEST','entity_token':'Тест','period':PERIOD}
    report=run_maturity_inventory(pdf,Replay(data),output=tmp_path,**options)
    assert report['ok'] and verify_saved_report(tmp_path,pdf,**options)['source_number_format_binding_version']==1
    report['source_number_format_binding_version']=2;(tmp_path/'maturity_inventory_check.json').write_text(json.dumps(report,default=str))
    with pytest.raises(ValueError,match='версия'):verify_saved_report(tmp_path,pdf,**options)

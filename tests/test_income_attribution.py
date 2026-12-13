"""Разные определения с одинаковыми владельцами и числами не взаимозаменяемы."""
import copy,json
from dataclasses import asdict,replace
from types import SimpleNamespace

import pytest
from agent import config
from agent.extract import income_attribution as attribution,observation_coverage
from agent.extract.pdf_text import PDFText,Page
from agent.extract.pipeline import extract_pdf,observation_plan
from agent.extract.schemas import Citation
from agent.extract.llm import Completion
from tests.test_extraction_schema import TEXT,PERIOD


def document(profit='Чистая прибыль, относящаяся к:',comprehensive='Итого совокупный доход, относящийся к:',*,method='native',reverse=False):
    owner='Неконтролирующим долям участия'
    lines=TEXT.splitlines()[:2]+['КОНСОЛИДИРОВАННЫЙ ОТЧЕТ О ПРИБЫЛЯХ И УБЫТКАХ',
        '(в миллионах российских рублей)',f'{"":65}{"2026":>22}{"2025":>22}']
    for heading in ((comprehensive,profit) if reverse else (profit,comprehensive)):
        lines.extend([heading,f'{owner:65}{"(10)":>22}{"(9)":>22}',''])
    return PDFText('a'*64,(Page(1,'\n'.join(lines)+'\n',method),))


@pytest.mark.parametrize('profit,oci',[
 ('Чистая прибыль/(убыток), относящийся к:','Итого совокупный доход/(расход), относящийся к:'),
 ('Чистый убыток, приходящийся на:','Совокупный расход, приходящийся на:'),
 ('Profit/(loss) attributable to:','Total comprehensive income attributable to:'),
 ('Net profit attributable to:','Total comprehensive loss attributable to:')])
@pytest.mark.parametrize('method',['native','ocr'])
@pytest.mark.parametrize('reverse',[False,True])
def test_explicit_header_defines_the_block_independently_of_order_amounts_or_issuer(profit,oci,method,reverse):
    pdf=document(profit,oci,method=method,reverse=reverse);before=asdict(pdf);scope=attribution.inventory(pdf)
    assert [r['kind'] for r in scope['regions']]==(['comprehensive','profit'] if reverse else ['profit','comprehensive'])
    for r in scope['regions']:
        proof=Citation(1,'Неконтролирующим долям участия (10)',r['start_line']+1,r['start_line']+1)
        fact=SimpleNamespace(item_id='net_profit_nci',original_name='Неконтролирующим долям участия',evidence=proof)
        if r['kind']=='profit':attribution.verify_facts([fact],scope)
        else:
            with pytest.raises(ValueError,match='совокупный'):attribution.verify_facts([fact],scope)
    assert asdict(pdf)==before


def test_bare_owner_without_attribution_heading_fails_closed():
    pdf=document('Неизвестный итог','Другой итог');scope=attribution.inventory(pdf);assert scope['regions']==[]
    fact=SimpleNamespace(item_id='net_profit_nci',original_name='Неконтролирующим долям участия',evidence=Citation(1,'x',7,7))
    with pytest.raises(ValueError):attribution.verify_facts([fact],scope)


@pytest.mark.parametrize('name,role',[
 ('Акционерам ПАО «Неизвестный эмитент»','parent'),('Owners of the parent','parent'),
 ('Non-controlling interests','nci'),('NCI','nci'),('Неконтролирующим долям участия','nci'),
 ('Акционерам привилегированных акций',None),('Ordinary shareholders',None),
 ('Выручка',None)])
def test_owner_role_does_not_depend_on_the_legal_name(name,role):
    assert attribution.owner_role(name)==role


def test_two_line_heading_keeps_physical_addresses():
    pdf=document('Чистая прибыль,\nотносящаяся к:');r=attribution.inventory(pdf)['regions'][0]
    assert r['header_evidence']['start_line']==6 and r['header_evidence']['end_line']==7
    assert r['start_line']==6 and r['end_line']==8


def test_wide_spaces_inside_heading_cannot_hide_comprehensive_income_scope():
    pdf=document(comprehensive='Итого совокупный     доход, относящийся к:')
    assert attribution.inventory(pdf)['regions'][-1]['kind']=='comprehensive'


def test_duplicate_owner_rows_in_unresolved_block_are_not_assigned_by_matching_amount():
    pdf=document(comprehensive='Неизвестный итог')
    text=pdf.pages[0].text.replace('\n\nНеизвестный','\nНеизвестный')
    scope=attribution.inventory(replace(pdf,pages=(replace(pdf.pages[0],text=text),)))
    assert scope['regions'][0]['kind']=='ambiguous'


@pytest.mark.parametrize('label',['Profit attributable to owners of the parent','Прибыль, принадлежащая акционерам Компании'])
def test_complete_owner_row_has_its_own_scope_without_lending_it_to_another_row(label):
    pdf=document('Неизвестный итог','Другой итог');lines=pdf.pages[0].text.splitlines();lines[6]=label+'                 100         90'
    scope=attribution.inventory(replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)),)))
    assert scope['regions'][0]['start_line']==scope['regions'][0]['end_line']==7
    assert attribution.region_at(scope,1,8,8) is None


@pytest.mark.parametrize('label',['Profit from continuing operations attributable to:','Прибыль до налогообложения, относящаяся к:'])
def test_partial_profit_scope_is_not_total_net_profit(label):
    assert attribution.inventory(document(profit=label))['regions'][0]['kind']=='partial_profit'


def test_new_coverage_resolves_equal_values_using_definition_instead_of_magnitude():
    pdf=document();items={'net_profit_nci':config.line_items()['net_profit_nci']};plan=observation_plan(items,PERIOD)
    old=observation_coverage.source_coverage(pdf.pages,plan,items,form='income',pdf=pdf)
    new=observation_coverage.source_coverage(pdf.pages,plan,items,form='income',pdf=pdf,version=6)
    assert all(r['source_state']=='ambiguous' for r in old)
    assert all(r['source_state']=='numeric_candidate' and r['evidence']==[{'page':1,'start_line':7,'end_line':7}] for r in new)
    assert all(r['income_attribution_region']['kind']=='profit' for r in new)


@pytest.mark.parametrize('version',[0,7,True,'6'])
def test_unknown_coverage_versions_fail(version):
    with pytest.raises(ValueError):observation_coverage.source_coverage((),(),{},form='income',version=version)


def extract(tmp_path,*,wrong=False):
    pdf=document();calls=[]
    class Provider:
        def extract(self,system,text,schema):
            request=json.JSONDecoder().raw_decode(text)[0];calls.append(request)
            obs={key:{'original_name':'Неконтролирующим долям участия','raw_value':'(10)' if '2026' in key else '(9)',
                'cash_flow_section':None,'evidence':{'page':1,'start_line':10 if wrong else 7,'end_line':10 if wrong else 7}}
                for key in schema['properties']['observations']['properties']}
            return Completion(json.dumps({'number_format':'space_grouped_decimal','unit':'млн руб.',
                'unit_evidence':{'page':1,'start_line':4,'end_line':4},'observations':obs},ensure_ascii=False),'synthetic',0)
    result=extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,
        line_items={'net_profit_nci':config.line_items()['net_profit_nci']},output=tmp_path,
        sections=('income',),source_scope_version=1,source_coverage_version=6,compact=True)
    return result,pdf,calls


def test_pipeline_binds_definitions_and_revalidates_saved_envelope_and_pdf(tmp_path):
    run,pdf,calls=extract(tmp_path);assert len(run.facts)==2 and calls[0]['income_attribution_regions']
    saved=json.loads(json.dumps(asdict(run),default=str));attribution.verify_saved_run(saved,pdf)
    for kind in ('missing_version','missing_scope','changed_region','oci_quote','wrong_owner'):
        data=copy.deepcopy(saved)
        if kind=='missing_version':del data['text_processing']['source_coverage_version']
        if kind=='missing_scope':del data['text_processing']['income_attribution_scope']
        if kind=='changed_region':data['text_processing']['income_attribution_scope']['regions'][0]['end_line']=12
        if kind=='oci_quote':data['facts'][0]['evidence'].update(start_line=10,end_line=10)
        if kind=='wrong_owner':data['facts'][0]['item_id']='net_profit_parent'
        with pytest.raises(ValueError):attribution.verify_saved_run(data)
    altered=replace(pdf,pages=(replace(pdf.pages[0],text=pdf.pages[0].text.replace('Чистая прибыль','Другой доход')),))
    with pytest.raises(ValueError):attribution.verify_saved_run(saved,altered)


def test_wrong_definition_is_rejected_even_with_identical_source_numbers(tmp_path):
    with pytest.raises(ValueError,match='не извлечено|после двух попыток'):extract(tmp_path,wrong=True)
    attempts=json.loads((tmp_path/'attempts.json').read_text());assert len(attempts)==2
    assert not attempts[0]['accepted'] and 'совокупный' in attempts[0]['error']
    assert len(attempts[1]['rejected_observations'])==2


def test_new_mode_cannot_skip_primary_presentation_scope(tmp_path):
    with pytest.raises(ValueError,match='основного комплекта'):
        extract_pdf(document(),None,ticker='TEST',entity_token='Тест',period=PERIOD,line_items={},output=tmp_path,source_coverage_version=6)


def test_per_share_currency_is_not_a_form_unit_header():
    pdf=document();page=pdf.pages[0];pdf=replace(pdf,pages=(replace(page,text=page.text+'Прибыль на акцию, в российских рублях\n'),))
    scope=attribution.inventory(pdf)
    assert scope['unit_headers']==[{'page':1,'start_line':4,'end_line':4,'quote':'(в миллионах российских рублей)'}]
    assert scope['unit_candidates']==['млн руб.']


def test_scope_rejects_a_per_share_unit_even_for_correct_owner_number(tmp_path):
    run,pdf,_=extract(tmp_path);saved=json.loads(json.dumps(asdict(run),default=str));saved['facts'][0]['unit_evidence'].update(start_line=10,end_line=10)
    with pytest.raises(ValueError,match='Единица ОПУ'):attribution.verify_saved_run(saved)


@pytest.mark.parametrize('label,expected',[
 ('Чистая прибыль/(убыток)за год',True),('Чистый убыток за год от прекращенной деятельности',False),
 ('Profit for the year',True),('Total comprehensive income',False)])
def test_total_net_profit_caption_preserves_definition(label,expected):
    assert attribution.total_profit_caption(label)==expected


def test_unsupported_header_scale_stops_before_provider_call(tmp_path):
    pdf=document();page=pdf.pages[0];pdf=replace(pdf,pages=(replace(page,text=page.text.replace('(в миллионах российских рублей)','(в миллиардах российских рублей)')),))
    with pytest.raises(ValueError,match='Масштаб заголовка'):
        extract_pdf(pdf,None,ticker='TEST',entity_token='Тест',period=PERIOD,
            line_items={'net_profit_nci':config.line_items()['net_profit_nci']},output=tmp_path,
            sections=('income',),source_scope_version=1,source_coverage_version=6,compact=True)


def test_another_ruble_header_cannot_lend_its_scale_to_a_billion_header():
    pdf=document();page=pdf.pages[0];pdf=replace(pdf,pages=(replace(page,text=page.text.replace('(в миллионах российских рублей)','(в миллиардах российских рублей)')+'(в российских рублях)\n'),));scope=attribution.inventory(pdf)
    assert set(scope['unit_candidates'])=={'руб.','млрд руб.'}
    fact=SimpleNamespace(item_id='net_profit_nci',statement='income',unit='руб.',original_name='Неконтролирующим долям участия',evidence=Citation(1,'x',7,7),unit_evidence=Citation(1,'(в миллиардах российских рублей)',4,4))
    with pytest.raises(ValueError,match='Масштаб выбранного заголовка'):attribution.verify_facts([fact],scope)

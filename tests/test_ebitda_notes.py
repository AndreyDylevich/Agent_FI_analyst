"""Полная амортизация и знаковое обесценение: синтетический незнакомый PDF."""
import json
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from agent import config
from agent.extract.llm import Completion
from agent.extract.pdf_text import PDFText,Page
from agent.extract.pipeline import extract_pdf
from agent.extract.note_scope import note_spans,verify_saved_note_run
from tests.test_extraction_schema import TEXT,PERIOD
from tests.test_engine import engine,fact


def inputs(problem=None):
    lines=TEXT.splitlines()[:2]+['ПРИМЕЧАНИЯ К КОНСОЛИДИРОВАННОЙ ФИНАНСОВОЙ ОТЧЕТНОСТИ',
        '(в миллионах российских рублей)','','6. СЕГМЕНТНАЯ ИНФОРМАЦИЯ',
        'Сверка сегментной OIBDA и консолидированной операционной прибыли Группы',
        f'{"":60}{"2026":>24}{"2025":>24}']
    response={'number_format':'space_grouped_decimal','unit':'млн руб.',
        'unit_evidence':{'page':1,'start_line':4,'end_line':4},'observations':{}}
    name='Амортизация основных средств, нематериальных активов и активов в форме прав пользования'
    if problem=='component':name='Амортизация основных средств'
    if problem=='segment':lines[6]='Сверка прибыли отдельного сегмента Бумага'
    lines.append(name)
    lines.append(f'{"":60}{"(20)":>24}{"(10)":>24}')
    for key,value in [('2026_06_30','(20)'),('2025_06_30','(10)')]:
        response['observations']['d_and_a__'+key]={'original_name':name,'raw_value':value,
            'evidence':{'page':1,'start_line':9,'end_line':10},'cash_flow_section':None}
    lines.append(f'{"Операционная прибыль":<60}{"100":>24}{"90":>24}')
    lines.extend(['','9. ПРОЧИЕ ОПЕРАЦИОННЫЕ ДОХОДЫ/(РАСХОДЫ), НЕТТО',f'{"":60}{"2026":>24}{"2025":>24}'])
    if problem=='unsigned':lines[12]='9. ПРОЧИЕ ОПЕРАЦИОННЫЕ ДОХОДЫ И РАСХОДЫ'
    if problem=='different_note':lines[12]='9. ДВИЖЕНИЕ РЕЗЕРВОВ'
    impairment='Обесценение внеоборотных активов'
    if problem=='inventory':impairment='Обесценение товарно-материальных запасов'
    lines.append(f'{impairment:<60}{"(5)":>24}{"(2)":>24}')
    for key,value in [('2026_06_30','(5)'),('2025_06_30','(2)')]:
        response['observations']['note_operating_impairment_net__'+key]={'original_name':impairment,'raw_value':value,
            'evidence':{'page':1,'start_line':15,'end_line':15},'cash_flow_section':None}
    return PDFText('d'*64,(Page(1,'\n'.join(lines)+'\n'),)),response


def extract(tmp_path,problem=None):
    pdf,response=inputs(problem)
    items={key:config.line_items()[key] for key in ('d_and_a','note_operating_impairment_net')}
    class Provider:
        def extract(self,system,text,schema):
            keys=schema['properties']['observations']['properties']
            data=deepcopy(response);data['observations']={key:data['observations'][key] for key in keys}
            return Completion(json.dumps(data,ensure_ascii=False),'synthetic',0)
    run=extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
                    output=tmp_path/'out',sections=('segments','operating_expenses'),compact=True)
    return pdf,run


def test_general_notes_keep_full_depreciation_and_original_signed_expense(tmp_path):
    pdf,run=extract(tmp_path)
    actual={(row.item_id,str(row.end)):(row.raw_value,row.normalized) for row in run.facts}
    assert actual['d_and_a','2026-06-30']==('(20)',Decimal('20000000'))
    assert actual['note_operating_impairment_net','2026-06-30']==('(5)',Decimal('-5000000'))
    assert run.text_processing['note_scope_version']==6
    from dataclasses import asdict
    verify_saved_note_run(json.loads(json.dumps(asdict(run),default=str)),pdf,config.line_items())


@pytest.mark.parametrize('problem,item',[('component','d_and_a'),('segment','d_and_a'),
    ('unsigned','note_operating_impairment_net'),('inventory','note_operating_impairment_net'),
    ('different_note','note_operating_impairment_net')])
def test_component_segment_unsigned_table_and_wrong_asset_do_not_become_ebitda_inputs(tmp_path,problem,item):
    _,run=extract(tmp_path,problem)
    assert not any(row.item_id==item for row in run.facts)


def test_old_note_scope_versions_do_not_acquire_new_operating_topics():
    pdf,_=inputs()
    assert any('operating_expenses' in span.topics for span in note_spans(pdf,version=4))
    assert all('operating_expenses' not in span.topics for span in note_spans(pdf,version=3))


def test_segment_table_cannot_borrow_the_consolidated_label_of_an_earlier_paragraph(tmp_path):
    pdf,response=inputs();lines=pdf.pages[0].text.splitlines()
    lines[7:7]=['','Отдельный сегмент Бумага']
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)+'\n'),))
    for row in response['observations'].values():
        row['evidence']['start_line']+=2;row['evidence']['end_line']+=2
    class Provider:
        def extract(self,system,text,schema):
            data=deepcopy(response);data['observations']={key:data['observations'][key] for key in schema['properties']['observations']['properties']}
            return Completion(json.dumps(data,ensure_ascii=False),'synthetic',0)
    items={key:config.line_items()[key] for key in ('d_and_a','note_operating_impairment_net')}
    run=extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
        output=tmp_path/'out',sections=('segments','operating_expenses'),compact=True)
    assert not any(row.item_id=='d_and_a' for row in run.facts)


def test_continued_note_keeps_consolidated_reconciliation_preamble_in_header(tmp_path):
    pdf,response=inputs();lines=pdf.pages[0].text.splitlines()
    continued=lines[:5]+[lines[6]+' за отчетный год','Приводится следующая таблица:']+lines[7:]
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines[:6])+'\n'),Page(2,'\n'.join(continued)+'\n')))
    for row in response['observations'].values():row['evidence']['page']=2
    class Provider:
        def extract(self,system,text,schema):
            request=json.JSONDecoder().raw_decode(text)[0];data=deepcopy(response)
            data['observations']={key:(data['observations'][key] if 2 in request['target_pages'] else None)
                                  for key in schema['properties']['observations']['properties']}
            data['unit_evidence']['page']=request['target_pages'][0]
            return Completion(json.dumps(data,ensure_ascii=False),'synthetic',0)
    items={key:config.line_items()[key] for key in ('d_and_a','note_operating_impairment_net')}
    run=extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
        output=tmp_path/'out',sections=('segments','operating_expenses'),compact=True)
    assert any(row.item_id=='d_and_a' and row.normalized==Decimal('20000000') for row in run.facts)


@pytest.mark.parametrize('signed,expected',[('-5','125'),('5','115'),('0','120')])
def test_explicit_signed_expense_or_reversal_is_converted_without_absolute_value(signed,expected):
    rows=[fact('operating_profit','100'),fact('d_and_a','20'),fact('note_operating_impairment_net',signed)]
    result=engine(rows,queried_observations=frozenset({('note_operating_impairment_net',PERIOD.start,PERIOD.end)})).calculate('ebitda',PERIOD)
    assert result.result.value==Decimal(expected)
    assert result.inputs['impairment_noncurrent'].calculations[0].result.metric_id=='operating_impairment_expense'
    assert set(result.inputs['impairment_noncurrent'].source_ids)=={rows[-1].source_id}


def test_signed_note_cannot_bypass_a_disputed_primary_impairment():
    rows=[fact('operating_profit','100'),fact('d_and_a','20'),fact('note_operating_impairment_net','-5'),
          fact('impairment_noncurrent','10',source_issue='Направление первичной строки не подтверждено')]
    result=engine(rows).calculate('ebitda',PERIOD)
    assert result.result.value is None and result.blocked


def test_unchecked_signed_note_does_not_promote_a_verified_ebitda():
    rows=[fact('operating_profit','100'),fact('d_and_a','20'),
          fact('note_operating_impairment_net','-5',check_status='не_проверено')]
    assert engine(rows).calculate('ebitda',PERIOD).result.value==Decimal('125')
    result=engine(rows,require_verified=True).calculate('ebitda',PERIOD)
    assert result.result.value is None and result.blocked


def test_stored_note_inputs_reach_readonly_report_with_signed_dependency(tmp_path,monkeypatch):
    from agent import db
    from agent.extract.store import store_extraction
    from agent.report.full_report import build_report,render_html
    from agent.tools.analyze_ifrs import _ebitda_available
    pdf,response=inputs()
    income=TEXT.splitlines()[:2]+['Консолидированный отчет о прибылях и убытках','(в миллионах российских рублей)',
        f'{"":60}{"2026":>24}{"2025":>24}',f'{"Операционная прибыль":<60}{"100":>24}{"90":>24}']
    pdf=replace(pdf,pages=(*pdf.pages,Page(2,'\n'.join(income)+'\n')))
    for day,value in [('2026_06_30','100'),('2025_06_30','90')]:
        response['observations']['operating_profit__'+day]={'original_name':'Операционная прибыль','raw_value':value,
            'evidence':{'page':2,'start_line':6,'end_line':6},'cash_flow_section':None}
    class Provider:
        def extract(self,system,text,schema):
            keys=schema['properties']['observations']['properties'];request=json.JSONDecoder().raw_decode(text)[0]
            data=deepcopy(response);data['observations']={key:(data['observations'][key] if data['observations'][key]['evidence']['page'] in request['target_pages'] else None) for key in keys}
            data['unit_evidence']['page']=request['target_pages'][0]
            return Completion(json.dumps(data,ensure_ascii=False),'synthetic',0)
    items={key:config.line_items()[key] for key in ('operating_profit','d_and_a','note_operating_impairment_net')}
    run=extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
        output=tmp_path/'extraction',sections=('income','segments','operating_expenses'),compact=True)
    path=tmp_path/'analysis.db';conn=db.init_db(path)
    with conn:store_extraction(conn,run,ticker='TEST',name='Тест',source_url='https://example.test/notes.pdf',period=PERIOD,local_path='synthetic')
    original=config.load
    monkeypatch.setattr(config,'load',lambda name:{'companies':[
        {'ticker':'TEST','name':'Тест','industry':{'id':'retail','confirmed':True}}]}
        if name=='watchlist' else original(name))
    before='\n'.join(conn.iterdump())
    report=build_report(conn,pdf,ticker='TEST',period=PERIOD,metric_ids=['ebitda'])
    metric=report['metrics'][0]
    assert metric['state']=='preliminary' and metric['calculation']['value']==Decimal('125000000')
    assert metric['verified_calculation']['value'] is None
    dependency=metric['calculation']['inputs']['impairment_noncurrent']['dependencies'][0]
    assert dependency['metric_id']=='operating_impairment_expense' and dependency['value']==Decimal('5000000')
    assert '125,00' in render_html(report,pdf_href='pdf/source.pdf')
    assert _ebitda_available(path,pdf,'TEST',PERIOD)
    assert before=='\n'.join(conn.iterdump())
    conn.close()


def expense_inputs(*, method='ocr', problem=None):
    """Незнакомый скан: полный итог в общих операционных расходах, с годами-суффиксами."""
    lines=TEXT.splitlines()[:2]+['Примечания к консолидированной финансовой отчетности',
        '(в миллионах российских рублей)','','17. КОММЕРЧЕСКИЕ, ОБЩЕХОЗЯЙСТВЕННЫЕ И АДМИНИСТРАТИВНЫЕ РАСХОДЫ',
        'Расходы Группы за отчетный и сравнительный годы:',
        f'{"":72}{"2026 год":>24}{"2025 год":>24}']
    name='Амортизация основных средств, нематериальных активов и активов в форме прав пользования'
    if problem=='generic':name='Амортизация'
    if problem=='component':name='Амортизация основных средств и нематериальных активов'
    if problem=='segment':lines[5]+=' СЕГМЕНТА А'
    if problem=='cost':lines[5]='17. СЕБЕСТОИМОСТЬ РЕАЛИЗАЦИИ'
    if problem=='discontinued':lines[6]+=' Прекращенная деятельность'
    if problem=='subsection':lines.append('В том числе сегмент А:')
    if problem=='malformed_year':lines[7]=lines[7].replace('2025','2028')
    if problem=='unequal_spacing':lines[7]='2026 год 2025 год'
    first=len(lines)+1
    lines.extend([name,f'{"":72}{"23 456":>24}{"21 345":>24}'])
    response={'number_format':'space_grouped_decimal','unit':'млн руб.',
        'unit_evidence':{'page':1,'start_line':4,'end_line':4},'observations':{}}
    for key,value in [('2026_06_30','23 456'),('2025_06_30','21 345')]:
        response['observations']['d_and_a__'+key]={'original_name':name,'raw_value':value,
            'evidence':{'page':1,'start_line':first,'end_line':first+1},'cash_flow_section':None}
    if problem=='swapped_year':
        response['observations']['d_and_a__2026_06_30']['raw_value']='21 345'
        response['observations']['d_and_a__2025_06_30']['raw_value']='23 456'
    return PDFText('d'*64,(Page(1,'\n'.join(lines)+'\n',method),)),response


def expense_extract(tmp_path,*,method='ocr',problem=None):
    pdf,response=expense_inputs(method=method,problem=problem)
    class Provider:
        def extract(self,system,text,schema):
            data=deepcopy(response)
            data['observations']={key:data['observations'][key] for key in schema['properties']['observations']['properties']}
            return Completion(json.dumps(data,ensure_ascii=False),'synthetic',0)
    run=extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,
        line_items={'d_and_a':config.line_items()['d_and_a']},output=tmp_path/'out',
        sections=('operating_expenses',),compact=True)
    return pdf,run


@pytest.mark.parametrize('method',['native','ocr'])
def test_full_asset_list_in_general_operating_expenses_reaches_canonical_input(tmp_path,method):
    from dataclasses import asdict
    pdf,run=expense_extract(tmp_path,method=method)
    assert {(str(f.end),f.normalized) for f in run.facts}=={
        ('2026-06-30',Decimal('23456000000')),('2025-06-30',Decimal('21345000000'))}
    assert all(f.statement=='notes' and f.from_ocr==(method=='ocr') for f in run.facts)
    assert run.text_processing['note_scope_version']==6
    verify_saved_note_run(json.loads(json.dumps(asdict(run),default=str)),pdf,config.line_items())


@pytest.mark.parametrize('problem',['generic','component','segment','cost','discontinued','subsection',
                                    'swapped_year','unequal_spacing'])
def test_ocr_operating_expense_guard_rejects_partial_scope_and_ambiguous_columns(tmp_path,problem):
    with pytest.raises(ValueError):expense_extract(tmp_path,problem=problem)


def test_unreadable_comparative_header_never_assigns_its_value_to_expected_year(tmp_path):
    _,run=expense_extract(tmp_path,problem='malformed_year')
    assert {str(f.end) for f in run.facts}=={'2026-06-30'}


def test_operating_scope_v4_replay_keeps_earlier_topics_and_native_only_rule():
    from types import SimpleNamespace
    from agent.extract.operating_notes import verify
    from agent.extract.schemas import Citation
    pdf,response=inputs()
    pdf=replace(pdf,pages=(replace(pdf.pages[0],method='ocr'),))
    row=response['observations']['d_and_a__2026_06_30']
    f=SimpleNamespace(original_name=row['original_name'],raw_value=row['raw_value'],end=PERIOD.end,
        evidence=Citation(**row['evidence'],quote=''),number_format='space_grouped_decimal')
    spans=note_spans(pdf,version=4)
    with pytest.raises(ValueError):verify(f,pdf.pages[0],spans,config.line_items()['d_and_a'],version=4)
    expense_pdf,_=expense_inputs()
    assert not any('operating_expenses' in s.topics for s in note_spans(expense_pdf,version=4))
    assert any('operating_expenses' in s.topics for s in note_spans(expense_pdf,version=5))


def test_ocr_geometric_sidecar_cannot_change_source_tokens(tmp_path):
    from agent.extract.operating_notes import verify
    from agent.extract.schemas import Citation
    from types import SimpleNamespace
    pdf,response=expense_inputs()
    page=replace(pdf.pages[0],layout_text=pdf.pages[0].text.replace('23 456','99 999'))
    row=response['observations']['d_and_a__2026_06_30']
    f=SimpleNamespace(end=PERIOD.end,original_name=row['original_name'],raw_value=row['raw_value'],
        evidence=Citation(**row['evidence'],quote=''),number_format='space_grouped_decimal')
    with pytest.raises(ValueError,match='Геометрия OCR не соответствует'):
        verify(f,page,note_spans(pdf),config.line_items()['d_and_a'],version=5)


@pytest.mark.parametrize('method',['native','ocr'])
def test_model_short_name_is_completed_from_same_selected_full_row(tmp_path,method):
    pdf,response=expense_inputs(method=method)
    if method=='ocr':pdf=replace(pdf,pages=(replace(pdf.pages[0],layout_text=pdf.pages[0].text),))
    for row in response['observations'].values():row['original_name']='Амортизация'
    class Provider:
        def extract(self,*a):return Completion(json.dumps(response,ensure_ascii=False),'synthetic',0)
    run=extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,
        line_items={'d_and_a':config.line_items()['d_and_a']},output=tmp_path/'out',
        sections=('operating_expenses',),compact=True)
    assert len(run.facts)==2 and all('прав пользования' in f.original_name for f in run.facts)
    assert {(f.raw_value,f.normalized) for f in run.facts}=={('23 456',Decimal('23456000000')),('21 345',Decimal('21345000000'))}
    bindings=[b for attempt in run.batches for b in attempt.get('note_caption_bindings',[])]
    assert len(bindings)==2 and all(b['model_original_name']=='Амортизация' and b['source_evidence']==b['model_evidence'] for b in bindings)
    assert all(a['note_caption_binding_version']==2 for a in run.batches)


@pytest.mark.parametrize('problem',['component','year','header','subrow','neighbor'])
def test_short_caption_completion_cannot_borrow_a_full_asset_header_or_another_row(problem):
    from agent.extract.operating_notes import complete_depreciation_caption
    pdf,response=expense_inputs(method='native');page=pdf.pages[0]
    row=deepcopy(response['observations']['d_and_a__2026_06_30'])
    row.update(item_id='d_and_a',column_header='2026',original_name='Амортизация')
    lines=page.text.splitlines()
    if problem=='component':lines[8]='Амортизация основных средств'
    if problem=='year':row['raw_value']='21 345'
    if problem=='header':lines[8]+=':'
    if problem=='subrow':lines[9]=f'{"В том числе компонент":<72}{"23 456":>24}{"21 345":>24}'
    if problem=='neighbor':row['evidence']['start_line']=10
    page=replace(page,text='\n'.join(lines)+'\n')
    assert complete_depreciation_caption(row,page,note_spans(replace(pdf,pages=(page,))),'space_grouped_decimal') is None

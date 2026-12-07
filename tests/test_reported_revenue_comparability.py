"""Ограниченный допуск опубликованной годовой пары; синтетический незнакомый документ."""
import json
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from agent import config,db
from agent.extract.comparability_review import apply_comparability_review,REPORTED_BASIS,REPORTED_METHOD
from agent.extract.comparability_inventory import prepare
from agent.extract.pdf_text import PDFText,Page
from agent.extract.schemas import parse_extraction
from agent.extract.store import store_extraction
from agent.metrics.engine import Engine,Period
from agent.metrics.data import load_facts
from agent.metrics.registry import REGISTRY
from tests.test_extraction_schema import payload
from tests.test_ifrs_pipeline import make_run


def setup(tmp_path,*,annual=True,separate_rows=False,statuses=('проверено_авто',)*2,recognition='native'):
    period=Period(date(2026,1,1),date(2026,12,31) if annual else date(2026,6,30),'FY' if annual else 'H1')
    window='За год, закончившийся 31 декабря 2026 года.' if annual else 'За шесть месяцев, закончившихся 30 июня 2026 года.'
    lines=['ПАО Тест. Консолидированная финансовая отчетность по МСФО.',window+' В миллионах российских рублей.',
        'Консолидированный отчет о прибылях и убытках',f'{"":60}{"2026":>24}{"2025":>24}',f'{"Выручка":<60}{"120":>24}{"100":>24}']
    if separate_rows:lines.append(lines[-1])
    note='Примечания к консолидированной финансовой отчетности\n(в миллионах российских рублей)\n\n2. Принципы подготовки отчетности\nУчетная политика последовательна для представленных периодов.\n\n3. Приобретение бизнеса\nПериметр менялся: приобретенные компании включены с даты приобретения.\n\n4. Выручка\nВыручка от внешних покупателей признается по договорам.\n'
    pdf=PDFText('e'*64,(Page(1,'\n'.join(lines)+'\n',recognition),Page(2,note,recognition)))
    data=payload();data.update(period_start=str(period.start),period_end=str(period.end),period_type=period.kind,
        period_evidence={'page':1,'quote':window})
    rows=[]
    for number,(year,raw) in enumerate(((2026,'120'),(2025,'100'))):
        row=deepcopy(data['facts'][0]);row.update(item_id='revenue',original_name='Выручка',raw_value=raw,
            unit_evidence={'page':1,'start_line':2,'end_line':2},evidence={'page':1,'start_line':5+int(separate_rows and number==1),'end_line':5+int(separate_rows and number==1)},
            column_header=str(year),period_start=f'{year}-01-01',period_end=f'{year}-{period.end:%m-%d}',period_type=period.kind,
            statement='income',cash_flow_section=None)
        rows.append(row)
    data['facts']=rows
    parsed=parse_extraction(json.dumps(data,ensure_ascii=False),pdf.pages,ticker='TEST',period=period,entity_token='Тест',line_items=config.line_items())
    run=replace(make_run(),pdf_sha256=pdf.sha256,facts=parsed.facts,contexts=(parsed.context,),statuses=statuses,checks=())
    path=tmp_path/'review.db';conn=db.init_db(path)
    with conn:store_extraction(conn,run,ticker='TEST',name='Тест',source_url='https://example.test/annual.pdf',period=period,local_path='synthetic')
    review={'version':2,'ticker':'TEST','reviewer':'Адресная проверка','reason':'Годовая строка из одного выпуска; изменения периметра просмотрены',
        'decision':'approved','scope':'group','segment_name':None,'item_id':'revenue','accounting_basis':'IFRS, как представлено в выпуске',
        'perimeter_basis':'Группа по опубликованным данным, включая изменения состава','methodology_version':REPORTED_METHOD,
        'source_context_reviewed':True,'comparison_basis':REPORTED_BASIS,'limitations':['Включает изменения состава группы; органический рост требует отдельной проверки.'],
        'observations':[{'source_id':r['id'],'pdf_sha256':pdf.sha256,'normalized_value':r['value_norm']} for r in conn.execute('select * from source_values_current')],
        'evidence':[{'pdf_sha256':pdf.sha256,'topic':'definition','evidence':{'page':1,'start_line':3,'end_line':5}},
                    {'pdf_sha256':pdf.sha256,'topic':'accounting_policy','evidence':{'page':2,'start_line':4,'end_line':5}},
                    {'pdf_sha256':pdf.sha256,'topic':'perimeter','evidence':{'page':2,'start_line':7,'end_line':8}}]}
    return conn,pdf,review,period


def calculate(conn,period,metric='revenue_yoy'):
    facts=load_facts(conn,company_id=1,standard='IFRS',scope='group',segment_name=None,line_items=config.line_items())
    return Engine(facts,company_id=1,standard='IFRS',scope='group',industry_id='forestry',industries=config.industries(),require_comparability=True).calculate(metric,period)


def test_prepare_is_readonly_and_does_not_make_an_approval(tmp_path):
    conn,pdf,review,period=setup(tmp_path);before='\n'.join(conn.iterdump())
    draft=prepare(conn,pdf,'TEST')
    assert draft['ready_for_review'] and not draft['comparison_approved']
    assert draft['draft']['decision']=='insufficient_data' and not draft['draft']['source_context_reviewed']
    assert {'definition','accounting_policy','perimeter'}<={row['topic'] for row in draft['evidence_candidates']}
    assert calculate(conn,period).result.value is None
    assert before=='\n'.join(conn.iterdump());conn.close()


def test_reported_pair_unblocks_only_its_metric_and_preserves_numbers(tmp_path,monkeypatch):
    conn,pdf,review,period=setup(tmp_path);before=list(conn.execute('select * from source_values'))
    with conn:apply_comparability_review(conn,{pdf.sha256:pdf},review)
    result=calculate(conn,period)
    assert result.result.value==20 and any('органический' in note for note in result.result.notes)
    monkeypatch.setitem(REGISTRY,'other_growth',replace(REGISTRY['revenue_yoy'],id='other_growth'))
    other=calculate(conn,period,'other_growth');assert other.blocked and other.result.value is None and 'не допускает' in other.result.reason
    assert before==list(conn.execute('select * from source_values'));conn.close()


@pytest.mark.parametrize('problem',['basis','method','limitations','row_proof','year_proof','unverified','ocr','missing_topic'])
def test_incomplete_or_mislabelled_reported_approval_is_rejected(tmp_path,problem):
    conn,pdf,review,period=setup(tmp_path)
    if problem=='basis':review['comparison_basis']='constant_perimeter'
    if problem=='method':review['methodology_version']='organic-growth'
    if problem=='limitations':review['limitations']=[]
    if problem=='row_proof':review['evidence'][0]['evidence']={'page':1,'start_line':3,'end_line':4}
    if problem=='year_proof':review['evidence'][0]['evidence']={'page':1,'start_line':5,'end_line':5}
    if problem=='unverified':conn.execute("update source_values set check_status='не_проверено' where id=1");conn.commit()
    if problem=='ocr':pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],method='ocr')))
    if problem=='missing_topic':review['evidence'].pop()
    with pytest.raises(ValueError):
        with conn:apply_comparability_review(conn,{pdf.sha256:pdf},review)
    assert not conn.execute("select 1 from meta where key like 'ifrs_comparability_review:%'").fetchone();conn.close()


@pytest.mark.parametrize('annual,separate_rows',[(False,False),(True,True)])
def test_interim_or_different_statement_rows_cannot_get_this_narrow_approval(tmp_path,annual,separate_rows):
    conn,pdf,review,period=setup(tmp_path,annual=annual,separate_rows=separate_rows)
    with pytest.raises(ValueError):
        with conn:apply_comparability_review(conn,{pdf.sha256:pdf},review)
    conn.close()


def test_report_exposes_the_bounded_review_and_pdf_evidence(tmp_path,monkeypatch):
    from agent.report.full_report import build_report,render_html
    conn,pdf,review,period=setup(tmp_path)
    with conn:apply_comparability_review(conn,{pdf.sha256:pdf},review)
    original=config.load
    monkeypatch.setattr(config,'load',lambda name:{'companies':[{'ticker':'TEST','name':'Тест','industry':{'id':'forestry','confirmed':True}}]}
        if name=='watchlist' else original(name))
    before='\n'.join(conn.iterdump());report=build_report(conn,pdf,ticker='TEST',period=period,metric_ids=['revenue_yoy'])
    assert report['metrics'][0]['state']=='verified' and report['metrics'][0]['calculation']['value']==20
    assert report['comparability_reviews'][0]['effective'] and not report['comparability_approved']
    html=render_html(report,pdf_href='pdf/source.pdf')
    assert 'Рост по представленным годовым данным' in html and 'Основание сравнения выручки' in html
    assert 'органический' in html and 'pdf/source.pdf#page=2' in html
    assert before=='\n'.join(conn.iterdump());conn.close()


def test_approval_and_conflict_invalidate_cached_growth_without_changing_sources(tmp_path):
    from agent.extract.ocr_source_review import apply_native_source_review
    from agent.extract.ocr_review import reference_sha256
    from agent.tools.review_ifrs_ocr import recalculate_reviewed
    from agent.checks.document import load_document
    conn,pdf,review,period=setup(tmp_path,statuses=('не_проверено',)*2)
    _,checked=load_document(conn,pdf,'TEST')
    rows=[]
    for fact,proof in checked:
        rows.append({'item_id':fact.item_id,'statement':fact.statement,'original_name':fact.original_name,
            'raw_value':fact.raw_value,'column_header':fact.column_header,'value':str(fact.value),
            'normalized_value':str(fact.normalized),'start':str(fact.start),'end':str(fact.end),
            'cash_flow_section':None,'status':'не_проверено',
            'evidence':{'page':1,'start_line':5,'end_line':5},'unit_evidence':{'page':1,'start_line':2,'end_line':2}})
    reference={'pdf_sha256':pdf.sha256,'source_url':'https://example.test/annual.pdf','unit':'млн руб.','rows':rows}
    decision={'version':4,'ticker':'TEST','reviewer':'Тест точности источников','reason':'Только исходные числа',
        'pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(reference),'reviewed_pages':[1],
        'source_context_reviewed':True,'standard':'IFRS','scope':'group',
        'selected_observations':[{key:row[key] for key in ('item_id','statement','start','end')} for row in rows]}
    companies={'TEST':{'industry':{'id':'forestry'}}}
    with conn:
        accepted=apply_native_source_review(conn,pdf,reference,decision)
        before=recalculate_reviewed(conn,accepted,['revenue_yoy'],companies=companies)
    source_before=list(conn.execute('select * from source_values'))
    assert before[0]['value'] is None
    with conn:
        apply_comparability_review(conn,{pdf.sha256:pdf},review)
        after=recalculate_reviewed(conn,accepted,['revenue_yoy'],companies=companies)
    assert after[0]['value']=='20.0' or Decimal(after[0]['value'])==20
    assert before[0]['saved_id']!=after[0]['saved_id']
    negative={**review,'decision':'not_comparable','reason':'Новые сведения требуют дополнительного разбора'}
    with conn:
        apply_comparability_review(conn,{pdf.sha256:pdf},negative)
        blocked=recalculate_reviewed(conn,accepted,['revenue_yoy'],companies=companies)
    assert blocked[0]['value'] is None and blocked[0]['saved_id']!=after[0]['saved_id']
    assert Decimal(conn.execute('select value from metric_values where id=?',(after[0]['saved_id'],)).fetchone()[0])==20
    assert list(conn.execute('select * from source_values'))==source_before
    conn.close()

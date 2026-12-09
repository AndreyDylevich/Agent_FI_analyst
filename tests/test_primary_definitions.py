"""Незнакомые первичные формы: владелец, состав CapEx и год начального денежного остатка."""
import json
from dataclasses import asdict,replace
from datetime import date
from decimal import Decimal

import pytest
from agent import config
from agent.extract.pdf_text import PDFText,Page
from agent.extract.schemas import Citation,ExtractedFact,parse_compact_facts
from agent.extract.primary_definitions import verify_primary_facts,verify_saved_primary_run
from tests.test_extraction_schema import payload,PERIOD,TEXT
from tests.test_ifrs_pipeline import Provider,pipeline_answer,pipeline_pdf
from agent.extract.pipeline import extract_pdf


def source(item,name,raw='100',*,method='native',header='2026 год             2025 год',cells='100              90',end='2025-12-31'):
    row=f'{name}                 {cells}'
    pdf=PDFText('b'*64,(Page(1,header+'\n'+row+'\n',method),))
    fact=ExtractedFact(item,name,raw,'space_grouped_decimal',Decimal(raw),Decimal(raw)*1000000,'млн руб.',
        None,date.fromisoformat(end),'FY','cash_flow' if item!='equity_parent' else 'balance',
        Citation(1,row,2,2),Citation(1,'млн руб.',1,1),'2026',None,method=='ocr')
    return fact,pdf


@pytest.mark.parametrize('item,name',[
    ('equity_parent','Итого капитал'),('equity_parent','Капитал'),
    ('equity_parent','Капитал неконтролирующих акционеров Компании'),
    ('equity_parent','Уставный капитал акционеров Компании'),
    ('equity_parent','Share capital attributable to owners of the parent'),
    ('capex_total_ppe_intangibles','Амортизация основных средств и нематериальных активов'),
    ('capex_total_ppe_intangibles','Неденежное приобретение основных средств и нематериальных активов'),
    ('capex_total_ppe_intangibles','Приобретение и выбытие основных средств и нематериальных активов'),
    ('cf_cash_opening','Денежные средства на конец года'),
    ('cf_cash_opening','Денежные средства на начало и на конец года'),
    ('capex_total_ppe_intangibles','Приобретение основных средств'),
    ('capex_total_ppe_intangibles','Приобретение нематериальных активов'),
    ('capex_total_ppe_intangibles','В том числе приобретение основных средств и нематериальных активов'),
])
def test_component_or_total_equity_cannot_impersonate_another_definition(item,name):
    fact,pdf=source(item,name)
    with pytest.raises(ValueError,match=item):verify_primary_facts([fact],pdf)


@pytest.mark.parametrize('item,name',[
    ('equity_parent','Капитал акционеров материнской компании'),
    ('equity_parent','Капитал, приходящийся на владельцев Компании'),
    ('equity_parent','Equity attributable to owners of the parent'),
    ('capex_total_ppe_intangibles','Приобретение основных средств и нематериальных активов'),
    ('capex_total_ppe_intangibles','Purchase of property, plant and equipment and intangible assets'),
    ('capex_ppe','Приобретение основных средств'),('capex_intangibles','Приобретение нематериальных активов'),
])
def test_explicit_parent_or_combined_line_and_separate_components_are_valid(item,name):
    fact,pdf=source(item,name);before=asdict(fact)
    verify_primary_facts([fact],pdf);assert asdict(fact)==before


def test_other_row_cannot_lend_asset_scope_to_partial_amount():
    fact,pdf=source('capex_total_ppe_intangibles','Приобретение основных средств и нематериальных активов')
    quote=fact.original_name+'\nПриобретение основных средств                 100              90'
    with pytest.raises(ValueError):verify_primary_facts([replace(fact,evidence=Citation(1,quote,2,3))],pdf)


@pytest.mark.parametrize('problem',['wrong_cell','wrong_year','collapsed','extra_cell','no_header','narrative_header','duplicate_year','no_address'])
def test_ocr_opening_stock_requires_its_two_ordered_flow_columns(problem):
    options={'method':'ocr'}
    if problem=='wrong_cell':options['raw']='90'
    if problem=='wrong_year':options['end']='2026-12-31'
    if problem=='collapsed':options['cells']='100 90'
    if problem=='extra_cell':options['cells']='999           100              90'
    if problem=='no_header':options['header']='Отчет о движении денежных средств'
    if problem=='narrative_header':options['header']='В 2026 году по сравнению с 2025 годом'
    if problem=='duplicate_year':options['header']='2026 год          2026 год'
    fact,pdf=source('cf_cash_opening','Деньги на начало года',**options)
    if problem=='no_address':fact=replace(fact,evidence=Citation(1,fact.evidence.quote))
    with pytest.raises(ValueError,match='cf_cash_opening'):verify_primary_facts([fact],pdf)


@pytest.mark.parametrize('header,cells,raw,end',[
    ('2026 год             2025 год','100              90','100','2025-12-31'),
    ('2026 год             2025 год','100              90','90','2024-12-31'),
    ('2025 year            2026 year','90              100','100','2025-12-31'),
    ('2026 год             2025 год','100              100','100','2024-12-31'),
])
def test_opening_date_is_distinct_from_flow_year_and_header_order_matters(header,cells,raw,end):
    fact,pdf=source('cf_cash_opening','Cash at the beginning of the year',method='ocr',header=header,cells=cells,raw=raw,end=end)
    verify_primary_facts([fact],pdf)


def test_saved_version_is_revalidated_and_old_runs_keep_their_contract():
    fact,pdf=source('equity_parent','Итого капитал')
    saved=json.loads(json.dumps(asdict(fact),default=str))
    verify_saved_primary_run({'facts':[saved]},pdf)
    with pytest.raises(ValueError,match='equity_parent'):
        verify_saved_primary_run({'facts':[saved],'text_processing':{'primary_definition_version':1}},pdf)
    with pytest.raises(ValueError,match='версия'):
        verify_saved_primary_run({'facts':[saved],'text_processing':{'primary_definition_version':True}},pdf)


def test_compact_isolation_keeps_valid_total_and_rejects_misclassified_parent():
    data=payload();row=data['facts'][0];row.update(item_id='equity_total',original_name='Итого активы')
    data['facts']=[row,{**row,'item_id':'equity_parent'}];pdf=PDFText('c'*64,(Page(1,TEXT),))
    accepted,rejected=parse_compact_facts(json.dumps(data,ensure_ascii=False),pdf.pages,ticker='TEST',period=PERIOD,
        entity_token='Тест',line_items=config.line_items(),allow_partial=True,
        validate_facts=lambda facts:verify_primary_facts(facts,pdf))
    assert [f.item_id for f in accepted.facts]==['equity_total']
    assert len(rejected)==1 and rejected[0]['item_id']=='equity_parent'


def test_general_pipeline_retries_bad_owner_and_records_definition_version(tmp_path):
    answer=pipeline_answer();answer['facts'][0]['item_id']='equity_parent'
    provider=Provider([answer,answer]);pdf=pipeline_pdf()
    with pytest.raises(ValueError,match='после двух попыток'):
        extract_pdf(pdf,provider,ticker='TEST',period=PERIOD,entity_token='Тест',
            line_items={'equity_parent':config.line_items()['equity_parent']},output=tmp_path,sections=('balance',),compact=False)
    attempts=json.loads((tmp_path/'attempts.json').read_text());assert len(attempts)==2
    assert all(a['primary_definition_version']==1 and not a['accepted'] for a in attempts)
    assert 'общий капитал' in attempts[0]['error']


def test_general_compact_retry_isolates_bad_owner_and_saved_run_is_revalidated(tmp_path):
    from agent.db import init_db
    from agent.checks.document import load_document
    from agent.extract.llm import Completion
    from agent.extract.store import store_extraction
    from tests.test_ifrs_compact import compact_answer
    class Replay:
        calls=0
        def extract(self,system,text,schema):
            self.calls+=1
            data=compact_answer();data['observations'].update({
                'equity_parent__2026_06_30':dict(data['observations']['total_assets__2026_06_30']),
                'equity_parent__2025_12_31':None})
            return Completion(json.dumps(data,ensure_ascii=False),'test-replay',0)
    provider=Replay();pdf=pipeline_pdf()
    run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,
        line_items={k:config.line_items()[k] for k in ('total_assets','equity_parent')},output=tmp_path/'extract',sections=('balance',))
    assert provider.calls==2 and [f.item_id for f in run.facts]==['total_assets']
    assert run.text_processing['primary_definition_version']==1
    assert run.batches[-1]['rejected_observations'][0]['item_id']=='equity_parent'
    assert any(r['item_id']=='equity_parent' for r in run.missing_observations)
    assert (tmp_path/'extract'/run.batches[0]['file']).read_bytes()==(tmp_path/'extract'/run.batches[1]['file']).read_bytes()
    conn=init_db(tmp_path/'review.db')
    with conn:store_extraction(conn,run,ticker='TEST',name='Тест',source_url='https://example.test/annual.pdf',period=PERIOD,local_path='test')
    before='\n'.join(conn.iterdump());_,checked=load_document(conn,pdf,'TEST')
    assert len(checked)==1 and '\n'.join(conn.iterdump())==before
    conn.close()

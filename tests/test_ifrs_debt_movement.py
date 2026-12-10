"""Полный состав долга не подменяется движением денег или выборочными операциями аренды."""
import json
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from agent import config
from agent.checks.debt_bridges import CATALOG, compile_debt_bridges
from agent.checks.ifrs import validate_financials
from agent.extract.llm import Completion
from agent.extract.pdf_text import PDFText, Page
from agent.extract.pipeline import extract_pdf
from agent.extract.schemas import parse_extraction, source_context
from tests.test_extraction_schema import PERIOD

FIXTURES = Path(__file__).parent/'fixtures/ifrs'


def inputs():
    ref=json.loads((FIXTURES/'mts_h1_2026_debt_movement_reference.json').read_text())
    saved=json.loads((FIXTURES/'mts_h1_2026_debt_movement_pages.json').read_text())
    pdf=PDFText(saved['pdf_sha256'],tuple(Page(**p) for p in saved['pages']))
    context=source_context(pdf.pages,ticker='MTSS',period=PERIOD,entity_token='МОБИЛЬНЫЕ ТЕЛЕСИСТЕМЫ',line_items=config.line_items())
    facts=[{'item_id':r['item_id'],'original_name':r['original_name'],'raw_value':r['raw_value'],
            'number_format':'comma_grouped_dot_decimal','unit':'млн руб.',
            'unit_evidence':{'page':r['pages'][0],'start_line':5,'end_line':5},'evidence':r['evidence'],
            'column_header':r['end'][:4],'period_start':r['start'],'period_end':r['end'],
            'period_type':'H1' if r['start'] else 'AT_DATE','statement':'notes','cash_flow_section':None} for r in ref['rows']]
    extraction=parse_extraction(json.dumps({**context,'facts':facts,'warnings':[]},ensure_ascii=False),pdf.pages,
            ticker='MTSS',period=PERIOD,entity_token='МОБИЛЬНЫЕ ТЕЛЕСИСТЕМЫ',line_items=config.line_items())
    return pdf,ref,extraction


def test_both_component_bridges_and_total_match_independent_reference():
    pdf,ref,extraction=inputs()
    checks,statuses=validate_financials(extraction.facts,debt_plans=compile_debt_bridges(pdf,PERIOD))
    for expected in ref['checks_expected']:
        c=next(c for c in checks if c.rule==expected['rule'] and c.end==expected['end'])
        assert c.result.status==expected['status'] and c.result.delta==Decimal(expected['delta'])
    assert Counter(statuses)=={'проверено_авто':21}
    assert not any(c.rule=='complete_lease_rollforward' for c in checks)
    assert all(c.start!='2025-01-01' for c in checks if c.rule.startswith('complete_'))


@pytest.mark.parametrize('change',['omitted','overlap','hide_as_heading','wrong_date','no_loans','duplicate','unknown_item','no_movement'])
def test_incomplete_composition_cannot_be_approved(change):
    pdf,*_=inputs();catalog=json.loads(CATALOG.read_text());profile=catalog['documents'][0];b=profile['components'][0]
    if change=='omitted':b['rows'].pop(3)
    if change=='overlap':b['rows'][3]['evidence']['start_line']-=1
    if change=='hide_as_heading':b['rows'][3]={'kind':'heading','evidence':b['rows'][3]['evidence']}
    if change=='wrong_date':b['rows'][0]['evidence']={'page':19,'start_line':18,'end_line':18}
    if change=='no_loans':profile['components'].pop()
    if change=='duplicate':b['rows'][3]['item_id']=b['rows'][2]['item_id']
    if change=='unknown_item':b['rows'][3]['item_id']='lease_principal_paid'
    if change=='no_movement':profile['components'][1]['rows']=profile['components'][1]['rows'][::len(profile['components'][1]['rows'])-1]
    with pytest.raises(ValueError):compile_debt_bridges(pdf,PERIOD,catalog)


@pytest.mark.parametrize('change',['missing','wrong_row','wrong_statement','wrong_period','wrong_sign'])
def test_source_provenance_and_absence_cannot_be_bypassed(change):
    pdf,_,extraction=inputs();facts=list(extraction.facts);plans=compile_debt_bridges(pdf,PERIOD)
    n=next(i for i,f in enumerate(facts) if f.item_id=='note_loans_deconsolidation')
    if change=='missing':facts.pop(n)
    if change=='wrong_row':facts[n]=replace(facts[n],evidence=replace(facts[n].evidence,start_line=52,end_line=52))
    if change=='wrong_statement':facts[n]=replace(facts[n],statement='cash_flow')
    if change=='wrong_period':facts[n]=replace(facts[n],start=PERIOD.shift_years(-1).start,end=PERIOD.shift_years(-1).end)
    if change=='wrong_sign':facts[n]=replace(facts[n],value=-facts[n].value,normalized=-facts[n].normalized)
    if change in ('wrong_row','wrong_statement','wrong_period'):
        with pytest.raises(ValueError):validate_financials(tuple(facts),debt_plans=plans)
    else:
        checks,_=validate_financials(tuple(facts),debt_plans=plans)
        c=next(c for c in checks if c.rule=='complete_debt_rollforward')
        assert c.result.status==('недостаточно_данных' if change=='missing' else 'расхождение')


def test_compensating_component_errors_cannot_pass_total_bridge():
    pdf,_,extraction=inputs();facts=[]
    for f in extraction.facts:
        delta=Decimal('2000000') if f.item_id=='note_bonds_other_change' else Decimal('-2000000') if f.item_id=='note_loans_other_change' else Decimal('0')
        facts.append(replace(f,normalized=f.normalized+delta))
    checks,_=validate_financials(tuple(facts),debt_plans=compile_debt_bridges(pdf,PERIOD))
    assert all(c.result.status=='расхождение' for c in checks if c.rule.startswith('complete_'))


def test_debt_cash_movements_match_cash_flow_without_replacing_noncash_changes():
    from tests.test_ifrs_cash_sections import inputs as cash_inputs
    pdf,_,extraction=inputs();_,_,cash=cash_inputs()
    selected=tuple(f for f in cash.facts if f.item_id in
                   ('cf_bonds_issued','cf_bonds_repaid','cf_loans_raised','cf_loans_repaid'))
    checks,_=validate_financials((*extraction.facts,*selected),debt_plans=compile_debt_bridges(pdf,PERIOD))
    links=[c for c in checks if c.rule.startswith('debt_') and c.rule.endswith('_vs_cash_flow')]
    assert len(links)==4 and all(c.result.status=='пройдено' and c.result.delta==0 for c in links)
    # Сравнительные потоки из ОДДС не заполняют отсутствующий сравнительный мост примечания.
    assert all(c.start=='2026-01-01' for c in links)
    missing=tuple(f for f in extraction.facts if f.item_id!='note_loans_deconsolidation')
    checks,_=validate_financials((*missing,*selected),debt_plans=compile_debt_bridges(pdf,PERIOD))
    assert next(c for c in checks if c.rule=='complete_debt_rollforward').result.status=='недостаточно_данных'


class ReferenceProvider:
    """Только тест кода на эталоне; не свежий ответ модели."""
    def __init__(self,ref):self.ref=ref;self.calls=[]
    def extract(self,system,text,schema):
        request=json.loads(text.split('\nПовторная проверка')[0]);self.calls.append(request)
        rows={f"{r['item_id']}__{r['end'].replace('-','_')}":r for r in self.ref['rows']}
        obs={key:None if key not in rows else {k:rows[key][k] for k in ('original_name','raw_value','evidence','cash_flow_section')}
             for key in schema['properties']['observations']['properties']}
        page=request['target_pages'][0]
        return Completion(json.dumps({'number_format':'comma_grouped_dot_decimal','unit':'млн руб.',
          'unit_evidence':{'page':page,'start_line':5,'end_line':5},'observations':obs},ensure_ascii=False),'independent-reference-fixture',0)


def test_pipeline_extracts_21_source_values_and_keeps_15_undisclosed_comparatives(tmp_path):
    pdf,ref,_=inputs();items=config.line_items();provider=ReferenceProvider(ref)
    selected={key:items[key] for key in sorted({r['item_id'] for r in ref['rows']})}
    run=extract_pdf(pdf,provider,ticker='MTSS',entity_token='МОБИЛЬНЫЕ ТЕЛЕСИСТЕМЫ',period=PERIOD,
        line_items=selected,sections=('debt',),output=tmp_path/'out',compact=True,reference_mode=True)
    assert len(run.facts)==21 and len(run.missing_observations)==15
    assert Counter(run.statuses)=={'проверено_авто':21}
    assert len(provider.calls)==4 and all(len(c['target_pages'])==1 for c in provider.calls)
    assert {(f.item_id,str(f.end)):str(f.value) for f in run.facts}=={(r['item_id'],r['end']):r['value'] for r in ref['rows']}
    assert sum(bool(r.get('source_absent')) for c in provider.calls for r in c['requested_observations'])==15


def test_unknown_sha_and_wrong_window_cannot_inherit_structure():
    pdf,*_=inputs()
    assert compile_debt_bridges(replace(pdf,sha256='f'*64),PERIOD)==()
    with pytest.raises(ValueError):compile_debt_bridges(pdf,PERIOD.shift_years(-1))


def generic_rollforward(missing=False,nested=False):
 from datetime import date
 from agent.metrics.engine import Period
 from agent.extract.rollforward_inventory import find_regions
 from agent.extract.schemas import source_context
 period=Period(date(2022,1,1),date(2022,12,31),'FY')
 labels=['Обязательство на начало года','Получение займов','Неденежные изменения, в том числе:','Курсовые разницы','Обязательство на конец года']
 pairs=[('100','90'),('20','19'),None,('-' if missing else '(1)','(2)'),('119','107')]
 roles=['opening','movement','heading','movement','closing'];children=[[],[],[],[],[]]
 if nested:
  labels=['Обязательство на начало года','Первое изменение','Второе изменение','Итого изменения','Обязательство на конец года']
  pairs=[('100','90'),('10','-'),('20','20'),('30','30'),('130','120')]
  roles=['opening','movement','movement','partial_subtotal','closing'];children=[[],[],[],[6,7],[]]
 lines=['Примечания к консолидированной отчетности','В миллионах российских рублей','9. КРЕДИТЫ И ЗАЙМЫ',f'{"":60}{"2022":>12}{"2021":>16}']
 rows=[]
 for n,(label,pair,role,kids) in enumerate(zip(labels,pairs,roles,children),5):
  lines.append(label if pair is None else f'{label:<60}{pair[0]:>12}{pair[1]:>16}')
  rows.append({'role':role,'original_name':label,'evidence':{'page':2,'start_line':n,'end_line':n},
   'values':{y:(None if pair is None or value=='-' else value) for y,value in zip(('2022','2021'),pair or (None,None))},'children':kids})
 pdf=PDFText('a'*64,(Page(1,'ПАО Тест. Консолидированная финансовая отчетность по МСФО за 2022 год. В миллионах российских рублей.'),Page(2,'\n'.join(lines))))
 region=find_regions(pdf,'debt',period)[0][0]
 data={'number_format':'space_grouped_decimal','unit':'млн руб.','unit_evidence':{'page':2,'start_line':2,'end_line':2},'rows':rows}
 options={'ticker':'TEST','entity_token':'Тест','period':period,'context':source_context(pdf.pages,ticker='TEST',period=period,entity_token='Тест',line_items={})}
 return pdf,region,data,options


def test_general_rollforward_dates_and_signed_values():
 from agent.extract.rollforward_inventory import validate_inventory
 pdf,region,data,options=generic_rollforward()
 result=validate_inventory(json.dumps(data),pdf,region,**options)
 assert all(c['status']=='пройдено' for c in result['checks'])
 assert [o['end'] for o in result['rows'][0]['observations']]==['2021-12-31','2020-12-31']
 assert [o['end'] for o in result['rows'][-1]['observations']]==['2022-12-31','2021-12-31']
 assert result['rows'][3]['observations'][0]['normalized']==Decimal('-1000000')


@pytest.mark.parametrize('bad',['omit','merge','year','number','heading','unit','zero','children','scope'])
def test_general_rollforward_rejects_source_or_coverage_shortcuts(bad):
 from agent.extract.rollforward_inventory import validate_inventory
 pdf,region,data,options=generic_rollforward(missing=bad=='zero')
 if bad=='omit':data['rows'].pop(1)
 if bad=='merge':data['rows'][0]['evidence']['end_line']=6
 if bad=='year':data['rows'][1]['values']['2022']='19'
 if bad=='number':data['rows'][1]['values']['2022']='21'
 if bad=='heading':data['rows'][1].update(role='heading',values={'2022':None,'2021':None})
 if bad=='unit':data['unit']='руб.'
 if bad=='zero':data['rows'][3]['values']['2022']='0'
 if bad=='children':data['rows'][1]['children']=[5]
 if bad=='scope':data['rows'][0]['evidence']['start_line']=3
 with pytest.raises(ValueError):validate_inventory(json.dumps(data),pdf,region,**options)


def test_general_rollforward_missing_is_not_zero_and_blocks_nested_totals():
 from agent.extract.rollforward_inventory import validate_inventory
 for nested in (False,True):
  pdf,region,data,options=generic_rollforward(missing=True,nested=nested)
  result=validate_inventory(json.dumps(data),pdf,region,**options)
  if nested:
   assert all(c['status']=='недостаточно_данных' for c in result['checks'] if c['year']=='2021')
   assert result['rows'][3]['values_normalized']['2021']==Decimal('30000000')
  else:
   assert result['year_summary']==[{'year':'2022','status':'недостаточно_данных'},{'year':'2021','status':'пройдено'}]


def test_general_rollforward_subtotal_cannot_skip_or_double_count_children():
 from agent.extract.rollforward_inventory import validate_inventory
 pdf,region,data,options=generic_rollforward(nested=True)
 for children in ([6],[6,6],[5,7]):
  data['rows'][3]['children']=children
  with pytest.raises(ValueError):validate_inventory(json.dumps(data),pdf,region,**options)


def test_general_rollforward_maturity_table_does_not_invent_movement():
 from dataclasses import replace
 from agent.extract.rollforward_inventory import run_rollforward_inventory
 pdf,region,data,options=generic_rollforward()
 page=replace(pdf.pages[1],text=pdf.pages[1].text.replace('на начало года','со сроком погашения').replace('на конец года','срок погашения'))
 from tempfile import TemporaryDirectory
 class NoCall:
  def extract(self,*a):raise AssertionError('Нет движения — нет запроса модели')
 with TemporaryDirectory() as folder:
  result=run_rollforward_inventory(replace(pdf,pages=(pdf.pages[0],page)),NoCall(),ticker='TEST',entity_token='Тест',period=options['period'],topic='debt',output=Path(folder)/'out')
 assert result['ok'] and result['detection_status']=='not_found_in_selected_notes' and not result['batches']
 assert result['all_years_reconciled'] is False


def test_general_rollforward_cache_and_saved_report_are_verified(tmp_path):
 from agent.extract.rollforward_inventory import run_rollforward_inventory,verify_saved_report
 pdf,region,data,options=generic_rollforward()
 class Provider:
  def extract(self,*a):return Completion(json.dumps(data),'test',10)
 kwargs={k:v for k,v in options.items() if k!='context'};kwargs['topic']='debt'
 first=run_rollforward_inventory(pdf,Provider(),output=tmp_path/'old',**kwargs)
 assert verify_saved_report(tmp_path/'old',pdf,**kwargs)['tables']==json.loads(json.dumps(first['tables'],default=str))
 class NoCall:
  def extract(self,*a):raise AssertionError('Повтор без API')
 replay=run_rollforward_inventory(pdf,NoCall(),output=tmp_path/'new',reuse_from=tmp_path/'old',cached_only=True,**kwargs)
 assert first['tables']==replay['tables'] and replay['batches'][0]['tokens']==0
 saved=tmp_path/'old/rollforward_inventory_check.json';altered=json.loads(saved.read_text());altered['tables'][0]['rows'][0]['observations'][0]['end']='2022-12-31';saved.write_text(json.dumps(altered))
 with pytest.raises(ValueError,match='изменились'):verify_saved_report(tmp_path/'old',pdf,**kwargs)
 raw=next((tmp_path/'new').glob('*attempt-1.json'));raw.write_text('{}')
 with pytest.raises(ValueError,match='сумма'):verify_saved_report(tmp_path/'new',pdf,**kwargs)


@pytest.mark.parametrize('failure',['network','partial'])
def test_general_rollforward_provider_retry_preserves_raw_history(tmp_path,failure):
 from agent.extract.rollforward_inventory import run_rollforward_inventory,verify_saved_report
 from agent.extract.llm import ProviderError,IncompleteResponse
 pdf,region,data,options=generic_rollforward()
 class Provider:
  calls=0
  def extract(self,*a):
   self.calls+=1
   if self.calls==1:
    if failure=='partial':raise IncompleteResponse(Completion('{\"rows\":[','test',7),'max_tokens')
    raise ProviderError('Временная ошибка провайдера')
   return Completion(json.dumps(data),'test',10)
 kwargs={k:v for k,v in options.items() if k!='context'};kwargs['topic']='debt'
 result=run_rollforward_inventory(pdf,Provider(),output=tmp_path,**kwargs)
 assert result['ok'] and len(result['batches'])==2
 if failure=='network':assert not result['batches'][0].get('file')
 else:assert (tmp_path/result['batches'][0]['file']).read_text()=='{\"rows\":['
 assert verify_saved_report(tmp_path,pdf,**kwargs)['ok']
 saved=tmp_path/'rollforward_inventory_check.json';altered=json.loads(saved.read_text());altered['canonical_values_promoted']=True;saved.write_text(json.dumps(altered))
 with pytest.raises(ValueError,match='допуска'):verify_saved_report(tmp_path,pdf,**kwargs)


@pytest.mark.parametrize('topic',['debt','leases'])
def test_rollforward_cli_not_found_uses_no_provider_or_sqlite(tmp_path,monkeypatch,topic):
 from types import SimpleNamespace
 from agent.tools import check_ifrs_rollforward as tool
 pdf,region,data,options=generic_rollforward()
 entry={'ticker':'TEST','expected_year':2022,'pdf_sha256':pdf.sha256,'source_url':'https://example.test/a.pdf','source_page':'https://example.test/ir','discovery_hint':'МСФО 2022'}
 manifest=tmp_path/'manifest.json';manifest.write_text(json.dumps({'documents':[entry]}));monkeypatch.setattr(tool,'MANIFEST',manifest)
 company={'ticker':'TEST','legal_name':'Тест','document_identity_token':'Тест','ir_pages':[{'url':entry['source_page'],'allowed_hosts':['example.test']}]}
 monkeypatch.setattr(tool.config,'load',lambda name:{'companies':[company]})
 monkeypatch.setattr(tool,'download_pdf',lambda *a:SimpleNamespace(path=tmp_path/'a.pdf'))
 no_tables=PDFText(pdf.sha256,(pdf.pages[0],Page(2,'Примечания к отчетности\n9. КРЕДИТЫ И ЗАЙМЫ\nГрафик будущих платежей')))
 monkeypatch.setattr(tool,'read_pdf',lambda *a,**kw:no_tables)
 monkeypatch.setattr(tool,'classify_document',lambda *a,**kw:SimpleNamespace(doc_type='ifrs',standard='IFRS',period_type='FY',period_end='2022-12-31',needs_review=False,basis='pdf_first_page'))
 monkeypatch.setattr(tool.GigaChatProvider,'from_env',lambda *a:(_ for _ in ()).throw(AssertionError('Не нужен провайдер')))
 output=tmp_path/'out'
 assert tool.main(['--ticker','TEST','--year','2022','--topic',topic,'--output',str(output)])==0
 report=json.loads((output/'rollforward_source_check.json').read_text())
 assert report['ok'] and not report['batches'] and not report['tables'] and not list(output.rglob('*.db'))


def test_general_rollforward_only_source_dash_and_nonmonetary_edges_can_be_normalized():
 from agent.extract.rollforward_inventory import validate_inventory
 pdf,region,data,options=generic_rollforward(missing=True)
 data['rows'][2]['children']=[6,8];data['rows'][3]['values']['2022']='-'
 checked=validate_inventory(json.dumps(data),pdf,region,**options)
 assert checked['rows'][2]['children']==[] and checked['rows'][3]['observations'][0]['missing']
 assert {b['kind'] for b in checked['source_bindings']}=={'nonmonetary_heading_children','source_missing_marker'}
 assert checked['year_summary'][0]['status']=='недостаточно_данных'
 data['rows'][3]['values']['2022']='0'
 with pytest.raises(ValueError,match='не нуля'):validate_inventory(json.dumps(data),pdf,region,**options)
 data['rows'][3].update(role='heading',values={'2022':None,'2021':None})
 with pytest.raises(ValueError,match='скрыть'):validate_inventory(json.dumps(data),pdf,region,**options)


@pytest.mark.parametrize('header',['2022','2022              2022'])
def test_general_rollforward_never_borrows_years_from_an_earlier_table(header):
 from dataclasses import replace
 from agent.extract.rollforward_inventory import find_regions
 pdf,region,data,options=generic_rollforward()
 lines=pdf.pages[1].text.splitlines();lines.insert(4,' '+header)
 changed=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],text='\n'.join(lines))))
 regions,issues=find_regions(changed,'debt',options['period'])
 assert not regions and issues


@pytest.mark.parametrize('marker',['','-','—','–'])
def test_general_rollforward_blank_source_marker_is_only_missing_not_a_financial_repair(marker):
 from agent.extract.rollforward_inventory import validate_inventory
 pdf,region,data,options=generic_rollforward(missing=True)
 lines=pdf.pages[1].text.splitlines();lines[7]=lines[7].replace('-', ' ')
 pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],text='\n'.join(lines))))
 data['rows'][3]['values']['2022']=marker
 original=json.loads(json.dumps(data))
 checked=validate_inventory(json.dumps(data),pdf,region,**options)
 assert data==original
 assert checked['rows'][3]['values']['2022']==marker
 observation=checked['rows'][3]['observations'][0]
 assert observation['missing'] and observation['normalized'] is None and observation['raw_value'] is None
 assert checked['year_summary'][0]['status']=='недостаточно_данных'
 assert checked['source_bindings']==[{'kind':'source_blank_marker','row':8,'year':'2022','model_marker':marker,'source_marker':'','normalized_missing':True}]


@pytest.mark.parametrize('value',['0','(0)','1','(1)'])
def test_general_rollforward_blank_source_never_accepts_a_numeric_value(value):
 from agent.extract.rollforward_inventory import validate_inventory
 pdf,region,data,options=generic_rollforward(missing=True)
 lines=pdf.pages[1].text.splitlines();lines[7]=lines[7].replace('-', ' ')
 pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],text='\n'.join(lines))))
 data['rows'][3]['values']['2022']=value
 with pytest.raises(ValueError,match='не нуля'):validate_inventory(json.dumps(data),pdf,region,**options)


def literal_rollforward():
 from agent.extract.rollforward_inventory import find_regions
 pdf,_,data,options=generic_rollforward()
 lines=pdf.pages[1].text.splitlines()
 lines[3:3]=['Ниже представлена балансовая стоимость обязательств по займам','и их изменение за период:']
 for row in data['rows']:
  row['evidence']['start_line']+=2;row['evidence']['end_line']+=2
 for index,caption in ((0,'На 1 января'),(-1,'На 31 декабря')):
  row=data['rows'][index];old=row['original_name'];row['original_name']=caption
  n=row['evidence']['start_line']-1;lines[n]=lines[n].replace(old,caption+' '*(len(old)-len(caption)))
 pdf=replace(pdf,pages=(pdf.pages[0],replace(pdf.pages[1],text='\n'.join(lines))))
 regions,issues=find_regions(pdf,'debt',options['period']);assert len(regions)==1 and not issues
 return pdf,regions[0],data,options


def test_literal_january_1_is_preserved_in_inventory_and_canonical_proposal():
 from agent.extract.rollforward_inventory import validate_inventory
 from agent.extract import rollforward_mapping as mapping
 pdf,region,data,options=literal_rollforward();table=validate_inventory(json.dumps(data),pdf,region,**options)
 assert [o['end'] for o in table['rows'][0]['observations']]==['2022-01-01','2021-01-01']
 assert all(c['status']=='пройдено' for c in table['checks'])
 items=mapping.mapping_items('debt');ids=iter(('rf_debt_opening_at_period_start','rf_debt_proceeds','rf_debt_fx','rf_debt_closing'))
 choices={k:{'item_id':next(ids),'relation':'exact','reason':'Точная подпись'} for k in mapping.money_rows(table)}
 mapping.validate_mapping(json.dumps({'selections':choices}),table,items)
 proposal=mapping.build_proposals({'tables':[table],'context':options['context'],'ticker':'TEST'},{mapping.table_key(table):choices},pdf=pdf,period=options['period'],entity_token='Тест',items=items)
 assert len(proposal['candidate_facts'])==8 and not proposal['blocked_candidates']
 opening=[c['fact'] for c in proposal['candidate_facts'] if c['item_id']=='rf_debt_opening_at_period_start']
 assert [str(f['end']) for f in opening]==['2022-01-01','2021-01-01'] and all(f['period_type']=='AT_DATE' for f in opening)
 choices[next(iter(choices))]['item_id']='rf_debt_opening'
 with pytest.raises(ValueError):mapping.validate_mapping(json.dumps({'selections':choices}),table,items)


@pytest.mark.parametrize('bad',['assets','no_change_context','no_opening','wrong_month','wrong_year','ocr'])
def test_literal_boundaries_require_liability_table_context_and_exact_date(bad):
 from agent.extract.rollforward_inventory import find_regions,validate_inventory
 pdf,region,data,options=literal_rollforward();page=pdf.pages[1];text=page.text
 if bad=='assets':text=text.replace('стоимость обязательств по займам','стоимость активов в форме права пользования')
 if bad=='no_change_context':text=text.replace('и их изменение за период:','Описание состава:')
 if bad=='no_opening':text=text.replace('На 1 января','На 2 января')
 if bad=='wrong_month':text=text.replace('На 31 декабря','На 31 января')
 if bad=='wrong_year':
  text=text.replace('На 1 января','На 1 января 2020');data['rows'][0]['original_name']='На 1 января 2020'
 page=replace(page,text=text,method='ocr' if bad=='ocr' else page.method);pdf=replace(pdf,pages=(pdf.pages[0],page))
 regions,issues=find_regions(pdf,'debt',options['period'])
 if bad=='wrong_year':
  with pytest.raises(ValueError):validate_inventory(json.dumps(data),pdf,region,**options)
 else:assert not regions


def test_literal_layout_does_not_change_legacy_region_detection():
 from agent.extract.rollforward_inventory import find_regions
 pdf,_,_,options=literal_rollforward()
 assert find_regions(pdf,'debt',options['period'],version=2)==((),[])

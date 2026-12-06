"""Native financial accuracy can be reviewed explicitly without filling missing values or approving comparisons."""
import json
from copy import deepcopy
from collections import Counter

import pytest

from agent import config,db
from agent.extract.ocr_review import reference_sha256
from agent.extract.ocr_source_review import apply_native_source_review
from agent.extract.pipeline import ExtractionRun
from agent.extract.schemas import source_context,parse_extraction
from agent.extract.store import store_extraction
from agent.checks.ifrs import validate_financials
from agent.checks.document import reconcile_document
from agent.tools.review_ifrs_ocr import recalculate_reviewed
from tests.test_mts_primary_forms import inputs
from tests.test_extraction_schema import PERIOD


def setup(tmp_path):
 pdf,ref,structure,facts=inputs();ctx=source_context(pdf.pages,ticker='MTSS',period=PERIOD,entity_token='МОБИЛЬНЫЕ ТЕЛЕСИСТЕМЫ',line_items=config.line_items());ctx=parse_extraction(json.dumps({**ctx,'facts':[],'warnings':[]}),pdf.pages,ticker='MTSS',period=PERIOD,entity_token='МОБИЛЬНЫЕ ТЕЛЕСИСТЕМЫ',line_items=config.line_items()).context;checks,statuses=validate_financials(facts,reviewed_document=structure);run=ExtractionRun(pdf.sha256,(),(ctx,),facts,tuple(checks),tuple(statuses),());conn=db.init_db(tmp_path/'source.db')
 with conn:store_extraction(conn,run,ticker='MTSS',name='Тест',source_url=ref['source_url'],period=PERIOD,local_path='synthetic-test.pdf')
 review={'version':3,'ticker':'MTSS','reviewer':'Независимый тест','reason':'Точность выбранных исходных native-строк по визуальному эталону; не полнота раскрытия/моста',
  'pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(ref),'reviewed_pages':[p.number for p in pdf.pages],'source_context_reviewed':True,'standard':'IFRS','scope':'group',
  'selected_observations':[{k:r[k] for k in ('item_id','statement','start','end')} for r in ref['rows'] if r['status']=='не_проверено']}
 return conn,pdf,ref,review


def money(conn):return [tuple(r) for r in conn.execute('SELECT id,item_id,value,value_norm,unit,location,superseded_by,is_restated FROM source_values ORDER BY id')]


def test_selected_native_accuracy_review_preserves_money_dashes_and_incomplete_checks(tmp_path):
 conn,pdf,ref,review=setup(tmp_path);before=money(conn)
 with conn:first=apply_native_source_review(conn,pdf,ref,review)
 assert len(first['changes'])==16 and Counter(r[0] for r in conn.execute('SELECT check_status FROM source_values'))=={'проверено_авто':150,'проверено_вручную':16}
 assert money(conn)==before and not first['comparability_approved']
 with conn:assert apply_native_source_review(conn,pdf,ref,review)==first
 with conn:metrics=recalculate_reviewed(conn,first,['current_ratio'])
 assert metrics[0]['status']=='рассчитан'
 result=reconcile_document([('source',conn)],pdf,'MTSS')
 assert result['source_integrity_verified'] and not result['cross_form_complete']
 assert next(c for c in result['checks'] if c['rule']=='complete_noncurrent_assets' and c['end']=='2025-12-31')['status']=='недостаточно_данных'
 assert money(conn)==before;conn.close()


@pytest.mark.parametrize('change',['source','value','status','address','reference','confirmation','auto_row','recognition'])
def test_native_review_cannot_promote_wrong_source_discrepancy_or_unreviewed_ocr(tmp_path,change):
 from dataclasses import replace
 conn,pdf,ref,review=setup(tmp_path);before='\n'.join(conn.iterdump())
 if change=='source':review['pdf_sha256']='f'*64
 if change=='value':conn.execute("UPDATE source_values SET value='999' WHERE check_status='не_проверено'");conn.commit();before='\n'.join(conn.iterdump())
 if change=='status':conn.execute("UPDATE source_values SET check_status='расхождение' WHERE check_status='не_проверено'");conn.commit();before='\n'.join(conn.iterdump())
 if change=='address':
  ref=deepcopy(ref);row=next(r for r in ref['rows'] if r['status']=='не_проверено');row['evidence']['start_line']-=1;review['reference_sha256']=reference_sha256(ref)
 if change=='reference':review['reference_sha256']='f'*64
 if change=='confirmation':review['source_context_reviewed']=False
 if change=='auto_row':review['selected_observations'].append({k:ref['rows'][0][k] for k in ('item_id','statement','start','end')})
 if change=='recognition':pdf=replace(pdf,pages=tuple(replace(p,method='ocr') for p in pdf.pages))
 with pytest.raises(ValueError):
  with conn:apply_native_source_review(conn,pdf,ref,review)
 assert '\n'.join(conn.iterdump())==before;conn.close()


def general_setup(tmp_path,*,recognition='native'):
 """Незнакомый PDF с тремя исходными потоками, без таблиц из каталога компаний."""
 from dataclasses import asdict
 from agent.extract.pdf_text import PDFText,Page
 from tests.test_extraction_schema import TEXT
 labels={'cfo':'Чистые денежные средства от операционной деятельности',
         'capex_ppe':'Приобретение основных средств','capex_intangibles':'Приобретение нематериальных активов'}
 raw={'cfo':'100','capex_ppe':'(40)','capex_intangibles':'(10)'}
 rows=[' '*64+'2026      2025']
 for item,label in labels.items():rows.append(f'{label:<60}{raw[item]:>8}        9')
 page=TEXT+'\n'+'\n'.join(rows)+'\n'
 pdf=PDFText('b'*64,(Page(1,page,recognition),))
 ctx=source_context(pdf.pages,ticker='TEST',period=PERIOD,entity_token='Тест',line_items=config.line_items())
 model_rows=[];reference_rows=[]
 for item,label in labels.items():
  line=next(n for n,text in enumerate(page.splitlines(),1) if text.startswith(label+' '))
  evidence={'page':1,'start_line':line,'end_line':line}
  row={'item_id':item,'original_name':label,'raw_value':raw[item],
       'number_format':'space_grouped_decimal','unit':'млн руб.',
       'unit_evidence':{'page':1,'start_line':2,'end_line':2},'evidence':evidence,
       'column_header':'2026','period_start':'2026-01-01','period_end':'2026-06-30',
       'period_type':'H1','statement':'cash_flow',
       'cash_flow_section':'operating' if item=='cfo' else 'investing'}
  model_rows.append(row)
  value={'cfo':'100','capex_ppe':'-40','capex_intangibles':'-10'}[item]
  normalized={'cfo':'100000000','capex_ppe':'40000000','capex_intangibles':'10000000'}[item]
  reference_rows.append({k:row[k] for k in ('item_id','statement','cash_flow_section','original_name',
                        'raw_value','column_header','evidence','unit_evidence')} |
       {'start':row['period_start'],'end':row['period_end'],'value':value,
        'normalized_value':normalized,'status':'не_проверено'})
 parsed=parse_extraction(json.dumps({**ctx,'facts':model_rows,'warnings':[]},ensure_ascii=False),
   pdf.pages,ticker='TEST',period=PERIOD,entity_token='Тест',line_items=config.line_items())
 run=ExtractionRun(pdf.sha256,(),(parsed.context,),parsed.facts,(),('не_проверено',)*3,())
 conn=db.init_db(tmp_path/'general.db')
 with conn:store_extraction(conn,run,ticker='TEST',name='Тест',source_url='https://example.test/general.pdf',period=PERIOD,local_path='general.pdf')
 reference={'pdf_sha256':pdf.sha256,'source_url':'https://example.test/general.pdf','unit':'млн руб.','rows':reference_rows}
 review={'version':4,'ticker':'TEST','reviewer':'Независимый тест','reason':'Только выбранные исходные суммы; не полнота форм и не сопоставимость',
   'pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(reference),'reviewed_pages':[1],
   'source_context_reviewed':True,'standard':'IFRS','scope':'group',
   'selected_observations':[{k:r[k] for k in ('item_id','statement','start','end')} for r in reference_rows]}
 return conn,pdf,reference,review


def test_general_native_review_without_catalog_unblocks_only_verified_inputs(tmp_path,monkeypatch):
 from agent.extract import ocr_source_review
 from agent.checks.document import load_document
 def no_profile(*args,**kwargs):raise AssertionError('Общая native-приёмка не читает схемы PDF')
 monkeypatch.setattr(ocr_source_review,'compile_reviewed_tables',no_profile)
 conn,pdf,ref,review=general_setup(tmp_path);before=money(conn)
 with conn:
  accepted=apply_native_source_review(conn,pdf,ref,review)
  results=recalculate_reviewed(conn,accepted,['capex','fcf_simple','fcf_to_equity'],
    companies={'TEST':{'industry':{'id':'forestry'}}})
 values={r['metric_id']:r for r in results}
 assert values['capex']['value']=='50000000' and values['fcf_simple']['value']=='50000000'
 assert values['fcf_to_equity']['status']=='недостаточно_данных'
 assert accepted['source_review_mode']=='general' and accepted['structure_basis'] is None
 assert money(conn)==before and not accepted['comparability_approved']
 snapshot='\n'.join(conn.iterdump())
 with conn:
  assert apply_native_source_review(conn,pdf,ref,review)==accepted
  assert recalculate_reviewed(conn,accepted,['capex','fcf_simple','fcf_to_equity'])==results
 assert '\n'.join(conn.iterdump())==snapshot
 path=tmp_path/'general.db';conn.close()
 import sqlite3
 conn=sqlite3.connect(path);conn.row_factory=sqlite3.Row
 assert len(load_document(conn,pdf,'TEST')[1])==3
 assert '\n'.join(conn.iterdump())==snapshot
 conn.close()


@pytest.mark.parametrize('status',['не_проверено','расхождение'])
def test_review_recalculation_does_not_ignore_pending_optional_amount(tmp_path,status):
 """Непроверенное обесценение нельзя удалить и затем принять равным нулю в EBITDA."""
 from dataclasses import replace
 from agent.extract.pdf_text import Page
 conn,pdf,reference,decision=general_setup(tmp_path)
 lines=[' '*64+'2026      2025']
 labels={'operating_profit':'Операционная прибыль','d_and_a':'Амортизация основных средств и нематериальных активов',
         'impairment_noncurrent':'Обесценение внеоборотных активов'}
 values={'operating_profit':'100','d_and_a':'20','impairment_noncurrent':'5'}
 lines.extend(f'{label:<60}{values[item]:>8}        9' for item,label in labels.items())
 text=pdf.pages[0].text+'\n'+'\n'.join(lines)+'\n'
 pdf=replace(pdf,pages=(Page(1,text),))
 context=source_context(pdf.pages,ticker='TEST',period=PERIOD,entity_token='Тест',line_items=config.line_items())
 rows=[]
 for item,label in labels.items():
  line=next(n for n,t in enumerate(text.splitlines(),1) if t.startswith(label+' '))
  rows.append({'item_id':item,'original_name':label,'raw_value':values[item],
   'number_format':'space_grouped_decimal','unit':'млн руб.','unit_evidence':{'page':1,'start_line':2,'end_line':2},
   'evidence':{'page':1,'start_line':line,'end_line':line},'column_header':'2026',
   'period_start':'2026-01-01','period_end':'2026-06-30','period_type':'H1','statement':'income','cash_flow_section':None})
 parsed=parse_extraction(json.dumps({**context,'facts':rows,'warnings':[]},ensure_ascii=False),pdf.pages,
  ticker='TEST',period=PERIOD,entity_token='Тест',line_items=config.line_items())
 # Два входа уже приняты предыдущими проверками; третий ждёт отдельного решения.
 run=ExtractionRun(pdf.sha256,(),(parsed.context,),parsed.facts,(),('проверено_авто','проверено_авто',status),())
 with conn:
  store_extraction(conn,run,ticker='TEST',name='Тест',source_url=reference['source_url'],period=PERIOD,local_path='general.pdf')
  accepted=apply_native_source_review(conn,pdf,reference,decision)
  results=recalculate_reviewed(conn,accepted,['ebitda'],companies={'TEST':{'industry':{'id':'forestry'}}})
 assert results[0]['value'] is None and results[0]['status']=='недостаточно_данных'
 assert conn.execute("SELECT value FROM metric_values WHERE metric_id='ebitda'").fetchone()[0] is None
 conn.close()


def test_strict_recalculation_keeps_but_does_not_reuse_legacy_cache(tmp_path):
 conn,pdf,reference,decision=general_setup(tmp_path)
 with conn:
  accepted=apply_native_source_review(conn,pdf,reference,decision)
  snapshot=[dict(row) for row in conn.execute('SELECT * FROM source_values_current WHERE company_id=? ORDER BY id',
                                             (accepted['company_id'],))]
  # Ключ прежней политики не содержал режима допуска источников.
  legacy_basis={'metrics':{'fcf_simple':1},'sources':snapshot}
  key=f"ifrs_source_calculations:{accepted['review_sha256']}:{reference_sha256(legacy_basis)}"
  old=[{'metric_id':'fcf_simple','value':'999','saved_id':-1}]
  conn.execute('INSERT INTO meta(key,value) VALUES (?,?)',(key,json.dumps(old)))
  result=recalculate_reviewed(conn,accepted,['fcf_simple'],companies={'TEST':{'industry':{'id':'forestry'}}})
 assert result[0]['value']=='50000000'
 assert json.loads(conn.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()[0])==old
 assert conn.execute("SELECT count(*) FROM meta WHERE key LIKE 'ifrs_source_calculations:%'").fetchone()[0]==2
 conn.close()


@pytest.mark.parametrize('change',[
 'value','raw_sign','column','address','unit_address','missing_column','section',
 'status','recognition','text','location','confirmation','version'])
def test_general_native_review_rejects_bad_evidence_without_partial_approval(tmp_path,change):
 from dataclasses import replace
 conn,pdf,ref,review=general_setup(tmp_path)
 if change=='value':ref['rows'][1]['value']='-41'
 if change=='raw_sign':ref['rows'][1]['raw_value']='40'
 if change=='column':ref['rows'][1]['column_header']='2025'
 if change=='address':ref['rows'][1]['evidence']['start_line']-=1
 if change=='unit_address':ref['rows'][1]['unit_evidence']['end_line']=3
 if change=='missing_column':ref['rows'][1].pop('column_header')
 if change=='section':ref['rows'][1]['cash_flow_section']='financing'
 if change=='status':conn.execute("UPDATE source_values SET check_status='расхождение' WHERE item_id='capex_ppe'");conn.commit()
 if change=='recognition':pdf=replace(pdf,pages=tuple(replace(p,method='ocr') for p in pdf.pages))
 if change=='text':pdf=replace(pdf,pages=tuple(replace(p,text=p.text.replace('(40)','(41)')) for p in pdf.pages))
 if change=='location':
  row=conn.execute("SELECT id,location FROM source_values WHERE item_id='capex_ppe'").fetchone()
  loc=json.loads(row['location']);loc['column_header']='2025'
  conn.execute('UPDATE source_values SET location=? WHERE id=?',(json.dumps(loc),row['id']));conn.commit()
 if change=='confirmation':review['source_context_reviewed']=False
 if change=='version':review['version']=5
 review['reference_sha256']=reference_sha256(ref)
 before='\n'.join(conn.iterdump())
 with pytest.raises(ValueError):
  with conn:apply_native_source_review(conn,pdf,ref,review)
 assert '\n'.join(conn.iterdump())==before
 conn.close()


def test_failed_recalculation_rolls_back_general_native_approval(tmp_path):
 conn,pdf,ref,review=general_setup(tmp_path);before='\n'.join(conn.iterdump())
 with pytest.raises(ValueError):
  with conn:
   accepted=apply_native_source_review(conn,pdf,ref,review)
   recalculate_reviewed(conn,accepted,['unknown_metric'])
 assert '\n'.join(conn.iterdump())==before
 conn.close()


@pytest.mark.parametrize('alias',['direct','symlink','hardlink'])
def test_native_review_cli_protects_main_database_and_its_aliases(tmp_path,monkeypatch,alias):
 from agent.tools.review_ifrs_source_values import main
 protected=tmp_path/'main.db';protected.write_bytes(b'protected');monkeypatch.setattr(db,'DB_PATH',protected)
 target=protected
 if alias!='direct':
  target=tmp_path/'alias.db'
  if alias=='symlink':target.symlink_to(protected)
  else:target.hardlink_to(protected)
 with pytest.raises(SystemExit):
  main(['--db',str(target),'--pdf','unused.pdf','--reference','unused.json','--review','unused.json',
        '--output',str(tmp_path/'out.json'),'--metric','fcf_simple','--include-comparative'])
 assert protected.read_bytes()==b'protected' and not (tmp_path/'out.json').exists()

"""As-reported equity aggregates preserve unknown contents and require separate definition review."""
import copy,json,re
from dataclasses import replace
import pytest
from agent import config
from agent.extract import equity_money as money,equity_coverage as equity,equity_composition as composition,equity_admission
from agent.extract.pipeline import extract_pdf
from tests.test_equity_literal_opening import source as january_source,IDS2
from tests.test_equity_money import SOURCE_BYTES,database
from tests.test_equity_scope import Provider,PERIOD,payload
IDS3=(*IDS2,money.OTHER_ITEM)

def source(ocr=False):
 pdf=january_source(ocr);p=pdf.pages[1]
 def row(label,cells):return label.ljust(65)+''.join(v.rjust(58) for v in cells)
 other=row('Other movements',('-','(5)','-','(5)'))
 lines=p.text.splitlines();lines[-1]=lines[-1].replace('120','115').replace('150','145');lines.insert(len(lines)-1,re.sub(r' {2,}','      ',other).strip() if ocr else other)
 layout=None
 if p.layout_text:
  parts=p.layout_text.splitlines();parts[-1]=parts[-1].replace('120','115').replace('150','145');parts.insert(len(parts)-1,' '*13+other);layout='\n'.join(parts)
 return replace(pdf,pages=(pdf.pages[0],replace(p,text='\n'.join(lines),layout_text=layout)))

def extract(pdf,out,provider=None,version=3,**options):
 return extract_pdf(pdf,provider or Provider(),ticker='TEST',entity_token='ТЕСТ',period=PERIOD,line_items={k:config.line_items()[k] for k in IDS3},
  output=out,sections=('equity',),compact=True,source_scope_version=1,equity_scope_version=5,equity_composition_version=version,**options)

@pytest.fixture(scope='module',params=[False,True],ids=['native','ocr'])
def accepted(request,tmp_path_factory):
 root=tmp_path_factory.mktemp('reported_other');pdf=source(request.param);provider=Provider();(root/'pdf').mkdir();(root/'pdf'/f'{pdf.sha256}.pdf').write_bytes(SOURCE_BYTES)
 run=extract(pdf,root/'extraction',provider);return pdf,run,provider,root

@pytest.mark.parametrize('label',['Прочее','Прочие движения','Прочие изменения','Other changes','Other movements'])
def test_old_caption_version_stays_unresolved_and_new_version_is_explicit(label):
 assert composition.caption_kind(label)=='other_movement_unresolved'
 assert composition.caption_kind(label,version=2)=='other_reported'


def test_qualified_or_different_definitions_are_not_swallowed_as_other():
 assert composition.caption_kind('Other comprehensive income',version=2)=='other_comprehensive'
 assert composition.caption_kind('Other operating income',version=2)=='unresolved'
 assert composition.caption_kind('Прочие движения и субсидии',version=2)=='unresolved'
 assert money.OTHER_ITEM not in config.extraction_items(equity_composition=2)
 assert money.OTHER_ITEM in config.extraction_items(equity_composition=3)


def test_v3_binds_one_reported_aggregate_and_checks_all_source_edges(accepted):
 pdf,run,_,_=accepted;s=run.text_processing['equity_composition_scope'];assert s['version']==3 and s['composition']['version']==2
 assert len(run.facts)==11 and len(run.missing_observations)==5 and set(run.statuses)=={'не_проверено'}
 other=next(f for f in run.facts if f.item_id==money.OTHER_ITEM);assert str(other.value)=='-5' and other.original_name=='Other movements'
 checks=[c for c in run.checks if c.rule.startswith('equity_composition_')];assert len(checks)==4 and all(c.result.status=='пройдено' for c in checks)
 assert all(not c.basis['financial_structure_admitted'] for c in checks)
 equity.verify_saved_run(payload(run),pdf)
 old=composition.inventory(pdf,PERIOD);assert old['version']==1 and not next(w for w in old['windows'] if w['end']=='2024-12-31')['composition_candidate_complete']


def test_accuracy_alone_or_old_composition_decision_cannot_admit_other(accepted,tmp_path):
 conn,pdf,decision=database(accepted,tmp_path)
 with pytest.raises(ValueError,match='as-reported'):
  with conn:equity_admission.apply_review(conn,pdf,decision)
 decision.update(version=2,reported_other_aggregate_confirmed=False)
 with pytest.raises(ValueError):
  with conn:equity_admission.apply_review(conn,pdf,decision)
 decision['reported_other_aggregate_confirmed']=True
 before=[tuple(r) for r in conn.execute('SELECT * FROM source_values ORDER BY id')]
 with conn:admitted=equity_admission.apply_review(conn,pdf,decision)
 assert admitted['reported_other_aggregates'][0]['economic_components_inferred'] is False
 assert not admitted['other_content_or_comparability_approved'] and len(admitted['source_ids'])==7
 assert before==[tuple(r) for r in conn.execute('SELECT * FROM source_values ORDER BY id')]
 snapshot='\n'.join(conn.iterdump())
 with conn:assert equity_admission.apply_review(conn,pdf,decision)==admitted
 assert equity_admission.load_admitted(conn,pdf,'TEST')==[admitted] and snapshot=='\n'.join(conn.iterdump());conn.close()


def test_v3_literal_January_and_plain_window_keep_old_review_shape(accepted,tmp_path):
 conn,pdf,decision=database(accepted,tmp_path)
 decision['window']=dict(page=2,start='2023-01-01',end='2023-12-31')
 with conn:admitted=equity_admission.apply_review(conn,pdf,decision)
 assert admitted['version']==1 and 'reported_other_aggregates' not in admitted
 jan=conn.execute('SELECT * FROM source_values WHERE item_id=?',(money.JANUARY_ITEM,)).fetchone();binding=json.loads(jan['location'])['stock_period_binding']
 assert binding['version']==2 and binding['literal_stock_date']=='2023-01-01' and jan['period_type']=='FY';conn.close()


def test_v3_cached_replay_needs_no_provider(accepted,tmp_path):
 from agent.tools.extract_ifrs import CachedOnlyProvider
 pdf,run,_,root=accepted;cached=extract(pdf,tmp_path/'cache',CachedOnlyProvider(),reuse_from=(root,),cached_only=True)
 assert cached.facts==run.facts and cached.checks==run.checks and cached.statuses==run.statuses
 assert all(b.get('reused_from') and not b.get('tokens') for b in cached.batches)

@pytest.mark.parametrize('change',['version','missing_scope','raw_sign','other_to_oci','date','graph','missing_check'])
def test_saved_other_definition_cannot_be_forged(accepted,change):
 pdf,run,_,_=accepted;d=payload(run);f=next(f for f in d['facts'] if f['item_id']==money.OTHER_ITEM)
 if change=='version':d['text_processing']['equity_composition_version']=2
 elif change=='missing_scope':del d['text_processing']['equity_composition_scope']
 elif change=='raw_sign':f['raw_value']='5'
 elif change=='other_to_oci':f['item_id']='eq_movement_oci_total'
 elif change=='date':f['end']='2023-12-31'
 elif change=='graph':
  s=d['text_processing']['equity_composition_scope'];s['composition']['windows'][-1]['nodes'][-2]['kind']='other_comprehensive';s['sha256']=equity._digest({k:v for k,v in s.items() if k!='sha256'})
  for b in d['batches']:b['equity_composition_sha256']=s['sha256']
 else:d['checks']=[c for c in d['checks'] if not c['rule'].startswith('equity_composition_')]
 with pytest.raises(ValueError):equity.verify_saved_run(d,pdf)


def test_v2_cannot_request_other_before_provider(tmp_path):
 provider=Provider()
 with pytest.raises(ValueError):extract(source(),tmp_path/'out',provider,version=2)
 assert not provider.requests and not (tmp_path/'out').exists()


def test_duplicate_other_rows_block_complete_source_even_if_equal():
 pdf=source();p=pdf.pages[1];lines=p.text.splitlines();lines.insert(-1,lines[-2]);pdf=replace(pdf,pages=(pdf.pages[0],replace(p,text='\n'.join(lines))))
 s=money.build_scope(pdf,PERIOD,version=3);w=next(w for w in s['composition']['windows'] if w['end']=='2024-12-31')
 assert not w['composition_candidate_complete'] and any('Repeated reported other' in i for i in w['graph']['issues'])


def test_other_inside_owner_section_does_not_cross_subtotal_scope():
 pdf=source();p=pdf.pages[1];lines=p.text.splitlines();lines.insert(-2,'Transactions with owners');pdf=replace(pdf,pages=(pdf.pages[0],replace(p,text='\n'.join(lines))))
 s=money.build_scope(pdf,PERIOD,version=3);w=next(w for w in s['composition']['windows'] if w['end']=='2024-12-31')
 assert not w['composition_candidate_complete']

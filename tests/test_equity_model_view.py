"""General cell-only requests preserve source binding, omitted requests and financial gates."""
import copy,json
from dataclasses import asdict,replace
import pytest
from agent import config
from agent.extract import equity_model_view as view,equity_money as money,equity_coverage as equity,equity_admission
from tests.test_equity_other_reported import source,extract
from tests.test_equity_money import SOURCE_BYTES,database
from tests.test_equity_scope import Provider,PERIOD,payload


def split_source():
 pdf=source();s=money.build_scope(pdf,PERIOD,version=3);w=next(w for w in s['composition']['windows'] if w['end']=='2023-12-31');end=w['nodes'][-1]['evidence']['end_line'];first=w['nodes'][0]['evidence']['start_line'];p=pdf.pages[1];lines=p.text.splitlines()
 return replace(pdf,pages=(pdf.pages[0],replace(p,text='\n'.join(lines[:end])),replace(p,number=3,text='\n'.join(lines[:first-1]+lines[end-1:]))))

@pytest.fixture(scope='module',params=['native','ocr','split_native'])
def accepted(request,tmp_path_factory):
 pdf=split_source() if request.param=='split_native' else source(request.param=='ocr');root=tmp_path_factory.mktemp('cell_view');(root/'pdf').mkdir();(root/'pdf'/f'{pdf.sha256}.pdf').write_bytes(SOURCE_BYTES);p=Provider();before=asdict(pdf);run=extract(pdf,root/'extraction',p,equity_model_view_version=1);assert asdict(pdf)==before;return pdf,run,p,root


def test_cell_only_requests_and_same_page_units_preserve_all_omissions(accepted):
 pdf,run,provider,_=accepted;manifest=run.text_processing['equity_model_view_plan'];assert len(run.facts)==11 and run.requested_observations_count==16 and len(run.missing_observations)==5
 assert len(manifest['skipped_observations'])==5 and len(provider.requests)==len(manifest['tasks'])
 assert manifest['sha256']==equity._digest({k:v for k,v in manifest.items() if k!='sha256'})
 for request,schema in provider.requests:
  cell_view=request['source_equity_cell_view'];page=cell_view['physical_page'];assert request['target_pages']==[page]
  assert all(u['page']==page for u in cell_view['unit_headers']) and all(c['evidence']['page']==page for c in cell_view['cells'])
  assert not {'previous_facts','source_presentation_scope'} & request.keys()
  assert all(r['equity_binding_state']=='numeric_candidate' and 'equity_source_binding' not in r for r in request['requested_observations'])
  for cell in cell_view['cells']:
   line=next(p for p in pdf.pages if p.number==page).text.splitlines()[cell['evidence']['start_line']-1];span=cell['source_interval'];assert cell['source_fragment']==line[span['start_char']:span['end_char']]
   # The original whole row and alternative columns are retained only in original-source provenance.
   assert line not in request['pages'][0]['text']
  assert {x['page'] for x in schema['properties']['unit_evidence']['enum']}=={page}
 equity.verify_saved_run(payload(run),pdf);equity.verify_saved_run(payload(run));assert set(run.statuses)=={'не_проверено'}


def test_cached_view_replay_is_exact_and_needs_no_provider(accepted,tmp_path):
 from agent.tools.extract_ifrs import CachedOnlyProvider
 pdf,run,_,root=accepted;r=extract(pdf,tmp_path/'cache',CachedOnlyProvider(),equity_model_view_version=1,reuse_from=(root,),cached_only=True)
 assert r.facts==run.facts and r.checks==run.checks and r.missing_observations==run.missing_observations
 assert r.text_processing['equity_model_view_plan']==run.text_processing['equity_model_view_plan']
 assert all(b.get('reused_from') and not b.get('tokens') for b in r.batches)


def test_source_accuracy_and_complete_composition_stay_separate(accepted,tmp_path,monkeypatch):
 if len(accepted[0].pages)>2:
  from agent.extract import ocr_source_review
  apply=ocr_source_review.apply_native_source_review
  def review_all_pages(conn,pdf,reference,review):
   return apply(conn,pdf,reference,{**review,'reviewed_pages':[p.number for p in pdf.pages]})
  monkeypatch.setattr(ocr_source_review,'apply_native_source_review',review_all_pages)
 conn,pdf,decision=database(accepted,tmp_path);decision.update(version=2,reported_other_aggregate_confirmed=True)
 with conn:admitted=equity_admission.apply_review(conn,pdf,decision)
 assert len(admitted['source_ids'])==7 and not admitted['full_financial_report_accepted']
 assert equity_admission.load_admitted(conn,pdf,'TEST')==[admitted];conn.close()

@pytest.mark.parametrize('change',['processing_marker','batch_marker','view_hash','skip_dropped','missing_dropped','request_count'])
def test_view_or_omission_metadata_cannot_be_forged(accepted,change):
 pdf,run,_,_=accepted;r=payload(run)
 if change=='processing_marker':del r['text_processing']['equity_model_view_version']
 elif change=='batch_marker':r['batches'][0]['equity_model_view_version']=2
 elif change=='view_hash':r['batches'][0]['equity_model_view_sha256']='0'*64
 elif change=='missing_dropped':r['missing_observations'].pop()
 elif change=='request_count':r['requested_observations_count']-=1
 else:
  p=r['text_processing']['equity_model_view_plan'];p['skipped_observations'].pop();p['sha256']=equity._digest({k:v for k,v in p.items() if k!='sha256'})
  for b in r['batches']:b['equity_model_view_plan_sha256']=p['sha256']
 with pytest.raises(ValueError):equity.verify_saved_run(r,pdf)

@pytest.mark.parametrize('version',[True,0,2,'1'])
def test_unknown_view_version_stops_before_provider(version,tmp_path):
 p=Provider()
 with pytest.raises(ValueError):extract(source(),tmp_path/'out',p,equity_model_view_version=version)
 assert not p.requests and not (tmp_path/'out').exists()


def test_unbound_requests_are_journaled_without_fabricated_responses(tmp_path):
 from agent.extract.pipeline import extract_pdf
 p=Provider();out=tmp_path/'out'
 with pytest.raises(ValueError,match='no model request'):
  extract_pdf(source(),p,ticker='TEST',entity_token='ТЕСТ',period=PERIOD,line_items={'eq_movement_share_issuance_total':config.line_items()['eq_movement_share_issuance_total']},output=out,
    sections=('equity',),compact=True,source_scope_version=1,equity_scope_version=5,equity_composition_version=3,equity_model_view_version=1)
 assert not p.requests and not list(out.glob('batch_*.json'))
 assert len(json.loads((out/'source_view_plan.json').read_text())['skipped_observations'])==2


def test_reference_only_definition_cannot_be_smuggled_into_a_general_view(tmp_path):
 from agent.extract.pipeline import extract_pdf
 p=Provider();out=tmp_path/'out';items={k:config.line_items()[k] for k in ['eq_profit_total','eq_other_movement_total']}
 with pytest.raises(ValueError,match='canonical general'):
  extract_pdf(source(),p,ticker='TEST',entity_token='ТЕСТ',period=PERIOD,line_items=items,output=out,
    sections=('equity',),compact=True,source_scope_version=1,equity_scope_version=5,equity_composition_version=3,equity_model_view_version=1)
 assert not p.requests and not out.exists()

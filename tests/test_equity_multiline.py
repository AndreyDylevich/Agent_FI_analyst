"""Versioned native caption spans retain every source line and one amount row."""
import copy,json,re
from dataclasses import replace
import pytest
from agent import config
from agent.extract import equity_money as money,equity_coverage as equity,equity_admission,equity_multiline
from agent.extract.pipeline import extract_pdf,observation_plan
from tests.test_equity_other_reported import source as single_source,IDS3
from tests.test_equity_money import SOURCE_BYTES,database
from tests.test_equity_scope import Provider,PERIOD,payload


def source(parts=2,ocr=False):
 pdf=single_source();p=pdf.pages[1];lines=p.text.splitlines();i=next(i for i,s in enumerate(lines) if s.startswith('Paid-in capital'));raw=lines[i]
 captions=['Capital contributions'] if parts==1 else ['Capital','contributions'] if parts==2 else ['Capital','contributions','to equity']
 lines[i:i+1]=captions[:-1]+[captions[-1].ljust(65)+raw[65:]];text='\n'.join(lines)
 if ocr:
  raw='\n'.join(re.sub(r' {2,}','      ',s).strip() for s in lines);layout='\n'.join(' '*13+s if s else '' for s in lines)
  return replace(pdf,pages=(pdf.pages[0],replace(p,text=raw,method='ocr',layout_text=layout)),processing=single_source(True).processing)
 return replace(pdf,pages=(pdf.pages[0],replace(p,text=text)))


def extract(pdf,out,provider=None,**options):
 return extract_pdf(pdf,provider or Provider(),ticker='TEST',entity_token='ТЕСТ',period=PERIOD,line_items={k:config.line_items()[k] for k in IDS3},output=out,
  sections=('equity',),compact=True,source_scope_version=1,equity_scope_version=5,equity_composition_version=4,equity_model_view_version=2,**options)

@pytest.fixture(scope='module',params=[1,2,3],ids=['one_line','two_lines','three_lines'])
def accepted(request,tmp_path_factory):
 pdf=source(request.param);root=tmp_path_factory.mktemp('multiline');(root/'pdf').mkdir();(root/'pdf'/f'{pdf.sha256}.pdf').write_bytes(SOURCE_BYTES);p=Provider();r=extract(pdf,root/'extraction',p);return pdf,r,p,root


def test_exact_caption_span_and_amount_row_are_preserved(accepted):
 pdf,r,p,_=accepted;f=next(f for f in r.facts if f.item_id=='eq_movement_owner_contribution_total');assert f.raw_value=='30' and len(r.facts)==11 and len(r.missing_observations)==5 and set(r.statuses)=={'не_проверено'}
 assert r.text_processing['equity_composition_version']==4 and r.text_processing['equity_model_view_version']==2
 for request,_ in p.requests:
  for cell in request['source_equity_cell_view']['cells']:
   if cell['item_id']==f.item_id and f.evidence.end_line>f.evidence.start_line:
    assert cell['amount_evidence']['start_line']==f.evidence.end_line and len(cell['caption_parts'])==f.evidence.end_line-f.evidence.start_line+1
    assert '\n'.join(part['raw_caption'] for part in cell['caption_parts']) not in f.original_name
    assert f.original_name==' '.join(part['raw_caption'] for part in cell['caption_parts'])
 assert all(c.result.status=='пройдено' for c in r.checks if c.rule.startswith('equity_composition_'))
 equity.verify_saved_run(payload(r),pdf);equity.verify_saved_run(payload(r))


def test_cached_replay_preserves_multiline_facts_and_checks(accepted,tmp_path):
 from agent.tools.extract_ifrs import CachedOnlyProvider
 pdf,r,_,root=accepted;c=extract(pdf,tmp_path/'cache',CachedOnlyProvider(),reuse_from=(root,),cached_only=True)
 assert c.facts==r.facts and c.checks==r.checks and c.missing_observations==r.missing_observations
 assert all(b.get('reused_from') and not b.get('tokens') for b in c.batches)



def test_source_accuracy_and_complete_composition_are_separate(accepted,tmp_path):
 conn,pdf,decision=database(accepted,tmp_path);decision.update(version=2,reported_other_aggregate_confirmed=True)
 values=[tuple(r) for r in conn.execute('SELECT * FROM source_values ORDER BY id')]
 with conn:admitted=equity_admission.apply_review(conn,pdf,decision)
 assert len(admitted['source_ids'])==7 and values==[tuple(r) for r in conn.execute('SELECT * FROM source_values ORDER BY id')]
 assert equity_admission.load_admitted(conn,pdf,'TEST')==[admitted];conn.close()


@pytest.mark.parametrize('change',['caption','amount_row','line_hash','old_view','old_composition'])
def test_multiline_provenance_cannot_be_forged(accepted,change):
 pdf,r,_,_=accepted
 multiline=any(f.evidence.end_line>f.evidence.start_line for f in r.facts)
 d=payload(r);scope=d['text_processing']['equity_composition_scope'];row=next(n for w in scope['composition']['windows'] for n in w['nodes'] if n['kind']=='owner_contribution')
 if change=='caption':row['caption_parts'][0]['raw_caption']='Unrelated caption'
 elif change=='line_hash':row['source_line_sha256'][0]='0'*64
 elif change=='amount_row':
  f=next(f for f in d['facts'] if f['item_id']=='eq_movement_owner_contribution_total');f['evidence']['start_line']=f['evidence']['end_line'] if multiline else f['evidence']['start_line']+1
  if not multiline:f['evidence']['end_line']+=1
 elif change=='old_view':d['text_processing']['equity_model_view_version']=1
 else:
  old_version=3 if multiline else 2;d['text_processing']['equity_composition_version']=old_version;scope['version']=old_version
  del d['text_processing']['equity_model_view_version'];del d['text_processing']['equity_model_view_plan']
  for b in d['batches']:
   for k in list(b):
    if k.startswith('equity_model_view'):del b[k]
  scope['sha256']=equity._digest({k:v for k,v in scope.items() if k!='sha256'})
  for b in d['batches']:b.update(equity_composition_version=old_version,equity_composition_sha256=scope['sha256'])
 with pytest.raises(ValueError):equity.verify_saved_run(d,pdf)


@pytest.mark.parametrize('parts',[2,3])
def test_v3_stays_unresolved_and_ocr_multiline_is_not_guessed(parts):
 items={'eq_movement_owner_contribution_total':config.line_items()['eq_movement_owner_contribution_total']};plan=observation_plan(items,PERIOD)
 for ocr,version in [(False,3),(True,4)]:
  pdf=source(parts,ocr);scope=money.build_scope(pdf,PERIOD,version=version);rows=money.coverage(scope,plan,PERIOD)
  assert all(r['source_state']=='unresolved' for r in rows)


@pytest.mark.parametrize('change',['missing_caption','replaced_caption','money_in_prefix','extended_span'])
def test_native_span_requires_every_caption_part_and_one_monetary_row(change):
 scope=money.build_scope(source(3),PERIOD,version=4);table=scope['composition']['equity_source_scope']['tables'][0];node=next(n for w in scope['composition']['windows'] for n in w['nodes'] if n['kind']=='owner_contribution');column=next(c for c in table['columns'] if c['owner']=='total');snapshot=copy.deepcopy(scope['source_snapshot']);node=copy.deepcopy(node)
 assert equity_multiline.binding(snapshot,table,node,column) is not None
 if change=='missing_caption':node['caption_parts'].pop(0)
 elif change=='replaced_caption':node['caption_parts'][0]['raw_caption']='Unrelated caption'
 elif change=='money_in_prefix':
  page=next(p for p in snapshot['pages'] if p['number']==node['evidence']['page']);lines=page['text'].splitlines();i=node['evidence']['start_line']-1;lines[i]=lines[i].ljust(table['columns'][0]['left'])+'123';page['text']='\n'.join(lines)
 else:node['evidence']['end_line']+=1
 assert equity_multiline.binding(snapshot,table,node,column) is None


def test_ocr_single_line_control_stays_literal_and_unverified(tmp_path):
 pdf=source(1,True);r=extract(pdf,tmp_path/'e');assert len(r.facts)==11 and all(f.from_ocr for f in r.facts) and set(r.statuses)=={'не_проверено'}
 equity.verify_saved_run(payload(r),pdf)

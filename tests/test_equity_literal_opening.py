"""Literal January stocks remain distinct from December; complete-source admission is versioned."""
import copy,json
from dataclasses import replace
from pathlib import Path
import pytest
from agent import config
from agent.extract import equity_money as money,equity_coverage as equity,equity_admission
from agent.extract.pipeline import extract_pdf,observation_plan
from tests.test_equity_money import source as original_source,IDS,SOURCE_BYTES,database
from tests.test_equity_scope import Provider,PERIOD,payload

IDS2=(*IDS,money.JANUARY_ITEM)

def source(ocr=False):
    pdf=original_source(ocr);p=pdf.pages[1];old='Balance at 31 December 2022';new='Balance at 1 January 2023'.ljust(len(old))
    return replace(pdf,pages=(pdf.pages[0],replace(p,text=p.text.replace(old,new),layout_text=p.layout_text.replace(old,new) if p.layout_text else None)))

def extract(pdf,out,provider=None,version=2,**options):
    return extract_pdf(pdf,provider or Provider(),ticker='TEST',entity_token='ТЕСТ',period=PERIOD,
        line_items={k:config.line_items()[k] for k in IDS2},output=out,sections=('equity',),compact=True,
        source_scope_version=1,equity_scope_version=5,equity_composition_version=version,**options)

@pytest.fixture(scope='module',params=[False,True],ids=['native','ocr'])
def accepted(request,tmp_path_factory):
    root=tmp_path_factory.mktemp('literal_equity');pdf=source(request.param);provider=Provider()
    (root/'pdf').mkdir();(root/'pdf'/f'{pdf.sha256}.pdf').write_bytes(SOURCE_BYTES)
    run=extract(pdf,root/'extraction',provider);return pdf,run,provider,root


def test_old_default_and_v1_dictionary_and_dates_are_unchanged():
    assert money.JANUARY_ITEM not in config.extraction_items()
    assert money.JANUARY_ITEM not in config.extraction_items(equity_composition=True)
    assert money.JANUARY_ITEM in config.extraction_items(equity_composition=2)
    rows=observation_plan({k:config.line_items()[k] for k in ('eq_opening_total',money.JANUARY_ITEM)},PERIOD)
    assert [(r['item_id'],r['period_end'],r['column_header']) for r in rows]==[
        ('eq_opening_total','2023-12-31','2024'),('eq_opening_total','2022-12-31','2023'),
        (money.JANUARY_ITEM,'2024-01-01','2024'),(money.JANUARY_ITEM,'2023-01-01','2023')]


def test_literal_date_stock_role_and_all_graph_edges_replay_without_promotion(accepted):
    pdf,run,_,_=accepted
    jan=[f for f in run.facts if f.item_id==money.JANUARY_ITEM];assert len(jan)==1
    assert (jan[0].start,str(jan[0].end),jan[0].period_type,jan[0].column_header)==(None,'2023-01-01','AT_DATE','2023')
    assert len(run.facts)==10 and len(run.missing_observations)==4 and set(run.statuses)=={'не_проверено'}
    assert any(r['item_id']=='eq_opening_total' and r['period_end']=='2022-12-31' for r in run.missing_observations)
    assert any(f.item_id=='eq_opening_total' and str(f.end)=='2023-12-31' for f in run.facts)
    checks=[c for c in run.checks if c.rule.startswith('equity_composition_')]
    assert len(checks)==4 and all(c.result.status=='пройдено' for c in checks)
    assert all(c.basis['equity_composition_version']==2 and not c.basis['financial_structure_admitted'] for c in checks)
    equity.verify_saved_run(payload(run),pdf);equity.verify_saved_run(payload(run))


def test_separate_january_accuracy_and_prior_bridge_admission_preserve_source(accepted,tmp_path):
    conn,pdf,decision=database(accepted,tmp_path)
    scope=accepted[1].text_processing['equity_composition_scope'];prior=next(w for w in scope['composition']['windows'] if w['end']=='2023-12-31')
    decision['window']={k:prior[k] for k in ('page','start','end')}
    row=conn.execute('SELECT * FROM source_values WHERE item_id=?',(money.JANUARY_ITEM,)).fetchone()
    assert row['period_end']=='2023-01-01' and row['period_type']=='FY' and row['check_status']=='проверено_вручную'
    binding=json.loads(row['location'])['stock_period_binding']
    assert binding['version']==2 and binding['source_period_type']=='AT_DATE' and binding['literal_stock_date']=='2023-01-01'
    values=[tuple(r) for r in conn.execute('SELECT * FROM source_values ORDER BY id')]
    with conn:admitted=equity_admission.apply_review(conn,pdf,decision)
    assert len(admitted['source_ids'])==4 and len(admitted['passed_identities'])==2
    assert values==[tuple(r) for r in conn.execute('SELECT * FROM source_values ORDER BY id')]
    assert not admitted['comparability_approved'];assert equity_admission.load_admitted(conn,pdf,'TEST')==[admitted];conn.close()


def test_v2_cached_replay_preserves_literal_observation_without_provider(accepted,tmp_path):
    from agent.tools.extract_ifrs import CachedOnlyProvider
    pdf,run,_,root=accepted
    cached=extract(pdf,tmp_path/'cache',CachedOnlyProvider(),reuse_from=(root,),cached_only=True)
    assert cached.facts==run.facts and cached.checks==run.checks and cached.statuses==run.statuses
    assert all(b.get('reused_from') and not b.get('tokens') for b in cached.batches)

@pytest.mark.parametrize('change',['drop_version','downgrade','batch_version','December_alias','wrong_header','raw_sign','type','missing_scope'])
def test_saved_literal_fact_cannot_be_aliased_or_stripped(accepted,change):
    pdf,run,_,_=accepted;d=payload(run);f=next(f for f in d['facts'] if f['item_id']==money.JANUARY_ITEM)
    if change=='drop_version':del d['text_processing']['equity_composition_version']
    elif change=='downgrade':
        d['text_processing']['equity_composition_version']=1;s=d['text_processing']['equity_composition_scope'];s['version']=1;s['sha256']=equity._digest({k:v for k,v in s.items() if k!='sha256'})
        for b in d['batches']:b.update(equity_composition_version=1,equity_composition_sha256=s['sha256'])
    elif change=='batch_version':d['batches'][0]['equity_composition_version']=1
    elif change=='December_alias':f['end']='2022-12-31'
    elif change=='wrong_header':f['column_header']='2024'
    elif change=='raw_sign':f['raw_value']='(100)'
    elif change=='type':f['period_type']='FY'
    else:del d['text_processing']['equity_composition_scope']
    with pytest.raises(ValueError):equity.verify_saved_run(d,pdf)


def test_new_observation_refused_under_v1_before_provider(tmp_path):
    provider=Provider()
    with pytest.raises(ValueError):extract(source(),tmp_path/'out',provider,version=1)
    assert not provider.requests and not (tmp_path/'out').exists()


def test_stripped_new_january_fact_requires_parent_scope():
    with pytest.raises(ValueError):equity.verify_saved_run({'facts':[{'item_id':money.JANUARY_ITEM}],'text_processing':{},'batches':[],'checks':[]})


def test_repeated_january_tables_do_not_select_a_favorite():
    pdf=source();pdf=replace(pdf,pages=(*pdf.pages,replace(pdf.pages[1],number=3)))
    scope=money.build_scope(pdf,PERIOD,version=2)
    rows=money.all_extras(scope,PERIOD)
    assert all(r['source_state']!='numeric_candidate' for r in rows if r['item_id']==money.JANUARY_ITEM)


@pytest.mark.parametrize('change',['remove','version','literal_date'])
def test_sql_stock_binding_is_verified_during_source_read(accepted,tmp_path,change):
    from agent.checks.document import load_document
    conn,pdf,_=database(accepted,tmp_path)
    row=conn.execute('SELECT * FROM source_values WHERE item_id=?',(money.JANUARY_ITEM,)).fetchone();loc=json.loads(row['location'])
    if change=='remove':del loc['stock_period_binding']
    elif change=='version':loc['stock_period_binding']['version']=1
    else:loc['stock_period_binding']['literal_stock_date']='2022-12-31'
    with conn:conn.execute('UPDATE source_values SET location=? WHERE id=?',(json.dumps(loc),row['id']))
    with pytest.raises(ValueError):load_document(conn,pdf,'TEST')
    conn.close()


def test_literal_january_requires_annual_context_before_provider(tmp_path):
    from datetime import date
    from agent.metrics.engine import Period
    provider=Provider()
    with pytest.raises(ValueError,match='annual report context'):
        extract_pdf(source(),provider,ticker='TEST',entity_token='ТЕСТ',period=Period(date(2024,1,1),date(2024,6,30),'H1'),
            line_items={k:config.line_items()[k] for k in IDS2},output=tmp_path/'out',sections=('equity',),compact=True,
            source_scope_version=1,equity_scope_version=5,equity_composition_version=2)
    assert not provider.requests and not (tmp_path/'out').exists()

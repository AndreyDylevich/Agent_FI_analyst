"""Source-preserving calendar digit fragments; native monetary contract and OCR diagnostics."""
import copy
import hashlib
import json
from dataclasses import asdict,replace

import pytest

from agent.extract import calendar_parts,equity_coverage as scope
from agent.extract.pdf_text import Page,PDFText
from agent.extract.pipeline import extract_pdf
from tests.test_equity_scope import pdf,Provider,PERIOD,ITEMS,payload


@pytest.mark.parametrize('caption,day',[
    ('3 1 декабря 2 0 2 4 года','2024-12-31'),('Сальдо на 31 декабря 202       3 года','2023-12-31'),
    ('Balance at 3 1 December 20 24','2024-12-31'),('1 January 2 0 2 4','2024-01-01'),
    ('На 3 0 июня 2024 года','2024-06-30'),('Остаток на 2 9 февраля 2024 года','2024-02-29'),
    ('As at 31 December 2024','2024-12-31'),('31\u00a0December 2\u202f0\u202f2\u202f4','2024-12-31')])
def test_calendar_components_preserve_every_source_character(caption,day):
    proof=calendar_parts.proof(caption);assert proof['literal_date']==day and not proof['source_text_changed']
    assert proof['source_caption_sha256']==hashlib.sha256(caption.encode()).hexdigest()
    for part in proof['components'].values():assert caption[part['start_char']-1:part['end_char']]==part['raw']


@pytest.mark.parametrize('caption',[
    '3 2 декабря 2024 года','31 февраля 2024 года','29 февраля 2023 года',
    '31 декабря 202 года','31 декабря 20245 года','31 декабря 2O24 года',
    '31 декабря 2024 года 100 200','31 декабря 2024 / 2023',
    '31 декабря 2024 года (пересчитано)','3\n1 декабря 2024 года',
    'Balance at 31 December 20\n24','31 December 2 0 2','31 December 2 0 2 4 5',
    'Итого 31 декабря 2024 года','31 December 2024, restated'])
def test_no_digit_repair_cross_line_fusion_amount_or_qualifier_inference(caption):
    assert calendar_parts.proof(caption) is None


def fragmented():
    source=pdf();page=source.pages[1];lines=page.text.splitlines()
    for n,line in enumerate(lines):
        label=line[:65].strip()
        if label.startswith('Balance at 31 December'):
            year=label[-4:];label='Balance at 3 1 December '+' '.join(year)
            lines[n]=label.ljust(65)+line[65:]
    return replace(source,pages=(source.pages[0],replace(page,text='\n'.join(lines))))


def test_v3_restores_calendar_addresses_while_v1_and_v2_stay_unchanged():
    source=fragmented();original=asdict(source)
    assert scope.audit(source,PERIOD,ITEMS,version=2)['state_counts']=={'unresolved':20}
    report=scope.audit(source,PERIOD,ITEMS,version=3)
    assert report['state_counts']=={'numeric_candidate':20} and asdict(source)==original
    assert all(r['calendar_proof']['digit_fragments_present'] for t in report['inventory']['tables'] for r in t['rows'] if r['kind']=='balance')
    scope.verify_inventory(report['inventory'],source)


@pytest.fixture(scope='module')
def accepted(tmp_path_factory):
    provider=Provider();run=extract_pdf(fragmented(),provider,ticker='TEST',entity_token='ТЕСТ',period=PERIOD,
        line_items=ITEMS,output=tmp_path_factory.mktemp('calendar')/'extraction',sections=('equity',),compact=True,
        source_scope_version=1,equity_scope_version=3)
    return run,provider


def test_fragmented_day_and_all_years_work_through_schema_and_saved_guard(accepted):
    run,provider=accepted;assert len(run.facts)==20 and not run.missing_observations
    assert all('3 1 December 2 0 2' in f.original_name for f in run.facts if f.start is None)
    assert {str(f.value) for f in run.facts if f.item_id=='eq_profit_total'}=={'100','-100'}
    scope.verify_saved_run(asdict(run));scope.verify_saved_run(payload(run),fragmented())
    assert all(b['equity_scope_version']==3 for b in run.batches)


@pytest.mark.parametrize('change',['day','year','caption','missing_proof'])
def test_calendar_metadata_cannot_change_literal_date_even_if_digest_is_recomputed(accepted,change):
    run,_=accepted;data=payload(run);ledger=data['text_processing']['equity_source_scope'];row=ledger['tables'][0]['rows'][0]
    if change=='day':row['calendar_proof']['components']['day']['raw']='30'
    if change=='year':row['calendar_proof']['literal_date']='2023-12-31'
    if change=='caption':row['original_name']=row['original_name'].replace('2 0 2 2','2 0 2 1')
    if change=='missing_proof':del row['calendar_proof']
    ledger['sha256']=scope._digest({k:v for k,v in ledger.items() if k!='sha256'})
    for batch in data['batches']:batch['equity_scope_sha256']=ledger['sha256']
    with pytest.raises(ValueError):scope.verify_saved_run(data)


def test_schema_calendar_exception_requires_exact_bound_evidence_and_expected_window(accepted):
    run,_=accepted;ledger=run.text_processing['equity_source_scope'];validate=scope.schema_validator(ledger,PERIOD)
    fact=next(f for f in run.facts if f.item_id=='eq_closing_total' and f.end.year==2024)
    row={'item_id':fact.item_id,'period_start':None,'period_end':str(fact.end),'column_header':fact.column_header,
         'original_name':fact.original_name,'statement':'equity'}
    assert validate(row,fact.evidence)
    for field,value in [('column_header','2023'),('period_end','2023-12-31'),('original_name','Balance'),('statement','balance')]:
        assert not validate({**row,field:value},fact.evidence)
    assert not validate(row,replace(fact.evidence,quote=fact.evidence.quote+' '))


def test_saved_source_cannot_silently_remove_digit_gaps_even_with_recomputed_hashes(accepted):
    data=payload(accepted[0]);ledger=data['text_processing']['equity_source_scope'];target=ledger['tables'][0]['rows'][0]
    before=target['original_name'];target['original_name']=before.replace('3 1','31')
    target['calendar_proof']=calendar_parts.proof(target['original_name'])
    for fact in data['facts']:
        if fact['original_name']==before:fact['original_name']=target['original_name']
    ledger['sha256']=scope._digest({k:v for k,v in ledger.items() if k!='sha256'})
    for batch in data['batches']:batch['equity_scope_sha256']=ledger['sha256']
    with pytest.raises(ValueError):scope.verify_saved_run(data)


def test_calendar_fragments_do_not_split_combined_profit_and_comprehensive_rows():
    source=fragmented();page=source.pages[1];text=page.text.replace('Profit for the period','Profit and comprehensive income for the period')
    report=scope.audit(replace(source,pages=(source.pages[0],replace(page,text=text))),PERIOD,ITEMS,version=3)
    assert all(r['source_state']=='unresolved' for r in report['observations'] if r['item_id'].startswith('eq_profit_'))


@pytest.mark.parametrize('kind',['missing','changed_words','changed_lines','exact'])
def test_ocr_geometry_diagnostics_never_certify_monetary_cells(kind):
    text='Остаток на 31 декабря 2024 года       (100)\nИтого       (100)'
    layout='Остаток  на  31  декабря  2024  года             (100)\nИтого             (100)'
    if kind=='missing':layout=None
    if kind=='changed_words':layout=layout.replace('(100)','(101)',1)
    if kind=='changed_lines':layout=layout.replace('\n',' ')
    page=Page(1,text,'ocr',layout);before=asdict(page);report=calendar_parts.ocr_diagnostics(page)
    assert report['exact_line_geometry']==(kind=='exact') and report['monetary_binding_approved'] is False
    assert report['source_text_changed'] is False and asdict(page)==before


def test_v3_preserves_ocr_as_unresolved_despite_exact_tsv_line_binding():
    source=fragmented();page=source.pages[1];source=replace(source,pages=(source.pages[0],replace(page,method='ocr',layout_text=page.text)))
    report=scope.audit(source,PERIOD,ITEMS,version=3);assert report['state_counts']=={'unresolved':20}
    diagnostic=report['inventory']['tables'][0]['ocr_diagnostics'];assert diagnostic['exact_line_geometry'] and not diagnostic['monetary_binding_approved']

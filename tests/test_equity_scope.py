"""General equity window-role selection, monetary column checks and saved-run gates."""
import copy
import hashlib
import json
from dataclasses import asdict, replace

import pytest

from agent.extract import equity_coverage as scope
from agent.extract.llm import Completion
from agent.extract.pdf_text import PDFText, Page
from agent.extract.pipeline import extract_pdf
from tests.test_equity_coverage import document, PERIOD, ITEMS, find


def pdf():
    page = document().pages[0]
    text = page.text.replace('\n', '\n(in millions of Russian rubles)\n', 1)
    return PDFText('a'*64, (Page(1, 'ПАО «ТЕСТ»\nКонсолидированная финансовая отчетность Группы по МСФО за 2024 год\n(в миллионах российских рублей)'), Page(2, text)))


class Provider:
    def __init__(self):self.requests = []
    def extract(self, system, text, schema):
        request = json.loads(text);self.requests.append((request, schema))
        values = {}
        for row in request['requested_observations']:
            key = row['item_id']+'__'+row['period_end'].replace('-', '_')
            if row['equity_binding_state'] != 'numeric_candidate':values[key] = None;continue
            # Synthetic fixture provider only; production always uses the model's untouched reply.
            selected = row['equity_column_context']['text'].split('<SELECTED_COLUMN> ')[1].split(' </SELECTED_COLUMN>')[0].strip()
            values[key] = {'original_name': row['original_name_hints'][0], 'raw_value': selected,
                           'evidence': row['source_row_hints'][0], 'cash_flow_section': None}
        header = request['source_equity_unit_headers'][0]
        return Completion(json.dumps({'number_format':'space_grouped_decimal', 'unit':'млн руб.',
            'unit_evidence':{k:header[k] for k in ('page','start_line','end_line')}, 'observations':values}), 'fixture', 0)


def extract(tmp_path, *, provider=None, source=None, items=None, **options):
    return extract_pdf(source or pdf(), provider or Provider(), ticker='TEST', entity_token='ТЕСТ',
        period=PERIOD, line_items=items or ITEMS, output=tmp_path/'extraction', sections=('equity',),
        compact=True, source_scope_version=1, equity_scope_version=2, **options)


def payload(run):
    return json.loads(json.dumps(asdict(run), default=str))


@pytest.fixture(scope='module')
def accepted(tmp_path_factory):
    provider = Provider()
    return extract(tmp_path_factory.mktemp('equity_scope'), provider=provider), provider


def split_pages(source=None):
    source = source or pdf();lines = source.pages[1].text.splitlines()
    # First page closes the comparative year; the next opens the current year.
    return replace(source, pages=(source.pages[0], Page(2, '\n'.join(lines[:9])),
        Page(3, '\n'.join(lines[:5]+lines[8:]))))


def test_v2_resolves_repeated_boundaries_by_role_while_v1_stays_ambiguous():
    source = split_pages();v1 = scope.audit(source, PERIOD, ITEMS);v2 = scope.audit(source, PERIOD, ITEMS, version=2)
    assert v1['state_counts'].get('ambiguous', 0) > 0
    assert v2['state_counts'] == {'numeric_candidate':20}
    assert find(v2, 'eq_closing_total', 2023)['evidence'][0]['page'] == 2
    assert find(v2, 'eq_opening_total', 2024)['evidence'][0]['page'] == 3
    scope.verify_inventory(v2['inventory'], source)


def test_same_role_duplicate_tables_stay_ambiguous_even_with_identical_values():
    source = pdf();source = replace(source, pages=(*source.pages, replace(source.pages[1], number=3)))
    assert scope.audit(source, PERIOD, ITEMS, version=2)['state_counts'] == {'ambiguous':20}


def test_missing_role_window_is_not_inferred_from_literal_date_alone():
    source = pdf();page = source.pages[1];lines = page.text.splitlines();source = replace(source, pages=(source.pages[0], replace(page, text='\n'.join(lines[:6]))))
    report = scope.audit(source, PERIOD, ITEMS, version=2)
    assert report['state_counts'] == {'unresolved':20}


def test_pipeline_contract_binds_exact_rows_owner_columns_units_and_preserves_numbers(accepted):
    run, provider = accepted
    assert len(run.facts) == 20 and not run.missing_observations
    assert run.text_processing['equity_scope_version'] == 2
    for request, schema in provider.requests:
        assert schema['properties']['unit']['enum'] == ['млн руб.']
        assert schema['properties']['unit_evidence']['enum'] == [{'page':2,'start_line':2,'end_line':2}]
        for row in request['requested_observations']:
            assert row['equity_source_binding']['owner_column']['owner'] == row['item_id'].rsplit('_', 1)[-1]
    scope.verify_saved_run(payload(run), pdf())
    assert {str(f.value) for f in run.facts if f.item_id == 'eq_profit_total'} == {'100','-100'}


@pytest.mark.parametrize('change', ['owner', 'sign', 'row', 'caption', 'unit', 'unit_evidence'])
def test_monetary_gate_rejects_source_definition_and_column_substitutions(accepted, change):
    run, _ = accepted;fact = next(f for f in run.facts if f.item_id == 'eq_closing_parent' and f.end.year == 2024)
    if change == 'owner':fact = replace(fact, raw_value='20')
    if change == 'sign':fact = replace(fact, raw_value='(80)')
    if change == 'row':fact = replace(fact, evidence=replace(fact.evidence, start_line=fact.evidence.start_line-3, end_line=fact.evidence.end_line-3))
    if change == 'caption':fact = replace(fact, original_name='Total equity')
    if change == 'unit':fact = replace(fact, unit='руб.')
    if change == 'unit_evidence':fact = replace(fact, unit_evidence=replace(fact.unit_evidence, page=1, start_line=3, end_line=3))
    with pytest.raises(ValueError):scope.verify_facts([fact], run.text_processing['equity_source_scope'], PERIOD)


@pytest.mark.parametrize('change', ['missing_scope', 'missing_version', 'missing_period', 'changed_period', 'missing_batch_marker', 'changed_batch_hash', 'missing_primary', 'changed_row_hash'])
def test_saved_envelope_cannot_drop_or_rebind_new_source_contract(accepted, change):
    data = payload(accepted[0]);processing = data['text_processing']
    if change == 'missing_scope':del processing['equity_source_scope']
    if change == 'missing_version':del processing['equity_scope_version']
    if change == 'missing_period':del processing['equity_scope_period']
    if change == 'changed_period':processing['equity_scope_period']['end']='2024-06-30'
    if change == 'missing_batch_marker':del data['batches'][0]['equity_scope_version']
    if change == 'changed_batch_hash':data['batches'][0]['equity_scope_sha256']='b'*64
    if change == 'missing_primary':del processing['source_presentation_scope']
    if change == 'changed_row_hash':processing['equity_source_scope']['tables'][0]['rows'][0]['source_line_sha256']='b'*64
    with pytest.raises(ValueError):scope.verify_saved_run(data)


def test_legacy_run_without_new_markers_retains_old_contract():
    scope.verify_saved_run({'facts':[],'text_processing':{},'batches':[]})


def test_store_payload_dates_and_saved_json_share_the_same_contract(accepted):
    run, _ = accepted
    scope.verify_saved_run(asdict(run))
    scope.verify_saved_run(payload(run))


@pytest.mark.parametrize('options', [{'equity_scope_version':1}, {'equity_scope_version':True},
                                   {'source_scope_version':None}, {'reference_mode':True}, {'compact':False}])
def test_invalid_opt_in_fails_before_provider_or_output(tmp_path, options):
    args={'equity_scope_version':2,'source_scope_version':1,'compact':True};args.update(options);provider=Provider()
    with pytest.raises(ValueError):extract_pdf(pdf(), provider, ticker='TEST', entity_token='ТЕСТ',period=PERIOD,
        line_items=ITEMS,output=tmp_path/'out',sections=('equity',),**args)
    assert provider.requests == [] and not (tmp_path/'out').exists()


def test_unsupported_unit_stops_before_provider(tmp_path):
    source=pdf();source=replace(source,pages=(source.pages[0],replace(source.pages[1],text=source.pages[1].text.replace('millions','billions'))));provider=Provider()
    with pytest.raises(ValueError,match='scale'):extract(tmp_path,provider=provider,source=source)
    assert not provider.requests


def test_another_primary_form_cannot_supply_the_equity_monetary_scale():
    source=pdf();page=source.pages[1]
    text='CONSOLIDATED STATEMENT OF PROFIT OR LOSS\n(in thousands of Russian rubles)\n\n'+page.text
    source=replace(source,pages=(source.pages[0],replace(page,text=text)))
    report=scope.audit(source,PERIOD,ITEMS,version=2)
    assert report['state_counts']=={'unresolved':20}
    assert 'Multiple primary forms' in report['inventory']['tables'][0]['issues'][0]


def test_cache_date_tasks_cannot_share_a_hash_even_with_same_items_and_pages(tmp_path):
    provider=Provider();run=extract(tmp_path,provider=provider,items={k:v for k,v in ITEMS.items() if k.startswith('eq_closing_')})
    assert len(run.batches)==2 and len({b['page_text_sha256'] for b in run.batches})==2
    assert len({b['request_sha256'] for b in run.batches})==2


def test_repeated_window_source_row_rejected_even_when_same_values_are_cited(tmp_path):
    source=split_pages();run=extract(tmp_path,source=source)
    fact=next(f for f in run.facts if f.item_id=='eq_closing_total' and f.end.year==2023)
    other=next(f for f in run.facts if f.item_id=='eq_opening_total' and f.end.year==2023)
    assert fact.raw_value==other.raw_value and fact.evidence.page!=other.evidence.page
    with pytest.raises(ValueError):scope.verify_facts([replace(fact,evidence=other.evidence)],run.text_processing['equity_source_scope'],PERIOD)

"""Общие проверки типизации описи: суммы неизменны, компоненты и дубли не становятся итогами."""

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent.extract.cash_inventory import run_cash_inventory
from agent.extract.cash_mapping import (canonical_candidates, mapping_items, mapping_request,
    money_rows, row_key, run_cash_mapping, validate_mapping)
from agent.extract.llm import Completion
from tests.test_cash_inventory import inputs, PERIOD


def build(tmp_path, *, sha=None, explicit_zero=False, split_interest=False):
    pdf, answers, context = inputs()
    if sha: pdf = replace(pdf, sha256=sha)
    lines = pdf.pages[0].text.splitlines()
    if explicit_zero:
        row = answers['investing']['rows'][2]; row['values']['2021'] = '0'
        lines[row['evidence']['start_line']-1] = lines[row['evidence']['start_line']-1].replace('—', '0')
    if split_interest:
        for row in (answers['operating']['rows'][4], answers['financing']['rows'][2]):
            row['original_name'] = 'Проценты уплаченные'
            a, b = row['values']['2022'], row['values']['2021']
            lines[row['evidence']['start_line']-1] = f'{row["original_name"]:<60}{a:>12}{b:>16}'
    pdf = replace(pdf, pages=(replace(pdf.pages[0], text='\n'.join(lines)),))
    class SourceProvider:
        def extract(self, system, text, schema):
            section = json.JSONDecoder().raw_decode(text)[0]['section']
            return Completion(json.dumps(answers[section], ensure_ascii=False), 'source-test', 7)
    folder = tmp_path / 'inventory'
    inventory = run_cash_inventory(pdf, SourceProvider(), ticker='TEST', entity_token='Тест',
                                   period=PERIOD, output=folder)
    selections = {}
    ids = {'Чистая прибыль': 'cf_starting_net_profit', 'Амортизация': 'cf_depreciation_all_operations',
           'Приобретение основных средств': 'capex_ppe', 'Приобретение нематериальных активов': 'capex_intangibles',
           'Получение кредитов': 'debt_proceeds', 'Погашение кредитов': 'debt_repayments',
           'Проценты уплаченные': 'interest_paid'}
    totals = {'operating': 'cfo', 'investing': 'cfi', 'financing': 'cff'}
    for section in inventory['sections']:
        selected = {}
        for key, row in money_rows(section).items():
            item = totals[section['section']] if row['role'] == 'total' else ids.get(row['original_name'])
            relation = 'component' if item in ('debt_proceeds', 'debt_repayments') else 'exact' if item else 'unmapped'
            selected[key] = {'item_id': item, 'relation': relation, 'reason': 'Определение и исходная подпись'}
        selections[section['section']] = selected
    return pdf, inventory, selections, folder


def candidates(pdf, inventory, selections):
    return canonical_candidates(inventory, selections, pdf=pdf, period=PERIOD, entity_token='Тест', items=mapping_items())


def test_exact_candidates_preserve_signed_source_and_leave_components_missing_and_unmapped_rows(tmp_path):
    pdf, inventory, selections, _ = build(tmp_path)
    original = deepcopy(inventory)
    report = candidates(pdf, inventory, selections)
    assert inventory == original
    assert len(report['row_links']) == 11 and report['relation_counts'] == {'exact': 7, 'unmapped': 2, 'component': 2}
    assert len(report['candidate_facts']) == 13 and len(report['missing_values']) == 1
    assert not report['blocked_candidates']
    capex = next(f for f in report['candidate_facts'] if f['item_id'] == 'capex_ppe' and f['year'] == '2022')
    assert capex['source_signed_value_rub'] == '-40000000'
    assert capex['fact']['normalized'] == 40000000 and capex['fact']['raw_value'] == '(40)'
    assert all(f['check_status'] == 'не_проверено' for f in report['candidate_facts'])
    assert not any(f['item_id'] in ('debt_proceeds', 'debt_repayments') for f in report['candidate_facts'])


@pytest.mark.parametrize('problem', ['amount', 'missing', 'extra', 'unknown', 'stock', 'reference', 'null_relation', 'total_component', 'section', 'position'])
def test_classifier_cannot_return_amounts_or_change_the_row_and_dictionary_contract(tmp_path, problem):
    pdf, inventory, selections, _ = build(tmp_path)
    section = inventory['sections'][0]; rows = money_rows(section); keys = list(rows)
    selected = deepcopy(selections['operating'])
    if problem == 'amount': selected[keys[0]]['value'] = '100'
    if problem == 'missing': selected.pop(keys[0])
    if problem == 'extra': selected['invented'] = selected[keys[0]]
    if problem in ('unknown', 'stock', 'reference'):
        selected[keys[0]]['item_id'] = {'unknown': 'invented', 'stock': 'cash', 'reference': 'cf_other_adjustments_sgzh'}[problem]
    if problem == 'null_relation': selected[keys[0]]['item_id'] = None
    if problem == 'total_component': selected[keys[0]]['item_id'] = 'cfo'
    if problem == 'section': selected[keys[-1]]['item_id'] = 'cfi'
    if problem == 'position': selected[keys[1]]['item_id'] = 'cf_starting_net_profit'
    with pytest.raises(ValueError):
        validate_mapping(json.dumps({'selections': selected}), section, mapping_items())


def test_duplicate_exact_targets_are_all_blocked_even_if_source_values_are_equal(tmp_path):
    pdf, inventory, selections, _ = build(tmp_path)
    rows = list(money_rows(inventory['sections'][1]).values())
    # Проверка неоднозначности не опирается на совпадение сумм и не выбирает один источник.
    rows[1]['values_normalized'] = dict(rows[0]['values_normalized'])
    for row in rows[:2]: selections['investing'][row_key(row)].update(item_id='capex_ppe', relation='exact')
    result = candidates(pdf, inventory, selections)
    assert len([b for b in result['blocked_candidates'] if b['item_id'] == 'capex_ppe']) == 4
    assert not any(f['item_id'] == 'capex_ppe' for f in result['candidate_facts'])
    assert len(result['row_links']) == 11


def test_positive_source_is_not_silently_converted_into_an_outflow(tmp_path):
    pdf, inventory, selections, _ = build(tmp_path)
    row = next(r for r in money_rows(inventory['sections'][1]).values() if r['original_name'] == 'Приобретение основных средств')
    row['values_normalized']['2022'] = 40000000
    result = candidates(pdf, inventory, selections)
    assert any('Положительный поток' in b['reason'] for b in result['blocked_candidates'])
    assert not any(f['item_id'] == 'capex_ppe' and f['year'] == '2022' for f in result['candidate_facts'])


def test_common_source_validator_blocks_wrong_cfo_profit_definition(tmp_path):
    pdf, inventory, selections, _ = build(tmp_path)
    first = next(iter(selections['operating']))
    selections['operating'][first]['item_id'] = 'cf_starting_profit_before_tax'
    result = candidates(pdf, inventory, selections)
    assert len([b for b in result['blocked_candidates'] if b['item_id'] == 'cf_starting_profit_before_tax']) == 2
    assert not any(f['item_id'] == 'cf_starting_profit_before_tax' for f in result['candidate_facts'])


def test_explicit_zero_is_preserved_and_interest_in_different_sections_is_not_a_duplicate(tmp_path):
    pdf, inventory, selections, _ = build(tmp_path, explicit_zero=True, split_interest=True)
    result = candidates(pdf, inventory, selections)
    zero = next(f for f in result['candidate_facts'] if f['item_id'] == 'capex_intangibles' and f['year'] == '2021')
    assert zero['fact']['normalized'] == 0 and zero['fact']['raw_value'] == '0'
    interest = [f for f in result['candidate_facts'] if f['item_id'] == 'interest_paid']
    assert len(interest) == 4 and {f['section'] for f in interest} == {'operating', 'financing'}
    assert not result['blocked_candidates'] and not result['missing_values']


def test_no_amounts_in_model_request_and_fresh_mapping_replays_without_api(tmp_path):
    pdf, inventory, selections, _ = build(tmp_path)
    class Provider:
        calls = 0
        def extract(self, system, text, schema):
            self.calls += 1; request = json.JSONDecoder().raw_decode(text)[0]
            assert all(not {'values', 'values_normalized', 'source_raw_values', 'source_quote'} & set(r)
                       for r in request['source_rows'])
            assert 'reference_only' not in text and 'cf_other_adjustments_sgzh' not in text
            assert len(schema['properties']['selections']['properties']) == len(request['source_rows'])
            chosen = deepcopy(selections[request['section']])
            if self.calls == 1: chosen[next(iter(chosen))]['item_id'] = 'invented'
            return Completion(json.dumps({'selections': chosen}, ensure_ascii=False), 'mapping-test', 11)
    class NoAPI:
        def extract(self, *args): raise AssertionError('API запрещён')
    provider = Provider(); old = tmp_path / 'mapped'
    result = run_cash_mapping(inventory, provider, pdf=pdf, period=PERIOD, entity_token='Тест', output=old)
    assert provider.calls == 4 and result['ok'] and len(result['candidate_facts']) == 13
    assert not result['batches'][0]['accepted'] and result['batches'][1]['accepted']
    assert result['source_inventory']['sections'] == inventory['sections']
    assert not result['canonical_values_promoted'] and not result['financial_audit_complete']
    replay = run_cash_mapping(inventory, NoAPI(), pdf=pdf, period=PERIOD, entity_token='Тест',
                              output=tmp_path / 'replay', reuse_from=old, cached_only=True)
    assert replay['candidate_facts'] == result['candidate_facts'] and replay['row_links'] == result['row_links']
    assert sum(b['tokens'] for b in replay['batches']) == 0
    (old / 'operating_attempt_2.json').write_text('{}')
    bad = run_cash_mapping(inventory, NoAPI(), pdf=pdf, period=PERIOD, entity_token='Тест',
                           output=tmp_path / 'bad', reuse_from=old, cached_only=True)
    assert not bad['ok'] and len([b for b in bad['batches'] if b['section'] == 'operating']) == 1


def test_mapping_cache_is_bound_to_source_and_dictionary(tmp_path, monkeypatch):
    from agent.extract import cash_mapping as module
    pdf, inventory, selections, _ = build(tmp_path)
    class Provider:
        def extract(self, system, text, schema):
            return Completion(json.dumps({'selections': selections[json.JSONDecoder().raw_decode(text)[0]['section']]}), 'test', 1)
    old = tmp_path / 'old'
    run_cash_mapping(inventory, Provider(), pdf=pdf, period=PERIOD, entity_token='Тест', output=old)
    changed = deepcopy(inventory); changed['sections'][0]['rows'][1]['source_caption'] += ' изменено'
    with pytest.raises(ValueError, match='Изменилась'):
        run_cash_mapping(changed, Provider(), pdf=pdf, period=PERIOD, entity_token='Тест', output=tmp_path / 'changed', reuse_from=old, cached_only=True)
    items = mapping_items(); items['cfo']['name'] += ' другая версия'
    monkeypatch.setattr(module, 'mapping_items', lambda: items)
    with pytest.raises(ValueError, match='Изменилась'):
        run_cash_mapping(inventory, Provider(), pdf=pdf, period=PERIOD, entity_token='Тест', output=tmp_path / 'dictionary', reuse_from=old, cached_only=True)


def test_general_dictionary_preserves_compound_synonyms_and_excludes_global_reconciliation():
    items = mapping_items()
    assert len(items) == 19 and len(mapping_items(version=3)) == 16
    assert 'Purchase of property, plant and equipment' in items['capex_ppe']['ifrs_synonyms']['en']
    assert not {'cf_fx_effect', 'cf_cash_change', 'cf_other_adjustments_sgzh'} & set(items)


def test_caption_notes_are_redacted_for_model_only_and_unspecified_lease_is_not_principal(tmp_path):
    pdf, inventory, selections, _ = build(tmp_path)
    section = inventory['sections'][1]
    source = next(iter(money_rows(section).values()))
    source['source_caption'] += ' (включая проценты 841 млн руб. и 533 млн руб.)'
    request = mapping_request(inventory, section, mapping_items())
    assert '841' not in request['source_rows'][0]['caption'] and '<NUMBER>' in request['source_rows'][0]['caption']
    assert '841' in source['source_caption']
    section = inventory['sections'][2]; choice = deepcopy(selections['financing'])
    key = next(iter(choice)); choice[key].update(item_id='lease_principal_paid', relation='exact')
    with pytest.raises(ValueError):
        validate_mapping(json.dumps({'selections': choice}), section, mapping_items())


def test_all_partial_scope_errors_are_reported_together_for_one_retry(tmp_path):
    pdf, inventory, selections, _ = build(tmp_path)
    section = inventory['sections'][2]; choice = deepcopy(selections['financing']); keys = list(choice)
    for key in keys[:2]: choice[key]['relation'] = 'exact'
    with pytest.raises(ValueError) as error:
        validate_mapping(json.dumps({'selections': choice}), section, mapping_items())
    assert all(key in str(error.value) for key in keys[:2])
    assert str(error.value).count('component, не общий итог') == 2


def test_complete_borrowing_captions_are_allowed_but_bond_loans_are_still_one_category(tmp_path):
    pdf, inventory, selections, _ = build(tmp_path)
    section = inventory['sections'][2]; choice = deepcopy(selections['financing']); key = next(iter(choice))
    row = money_rows(section)[key]; choice[key]['relation'] = 'exact'
    for caption in ('Поступления от заимствований', 'Привлечение кредитов, займов и облигаций',
                    'Proceeds from loans and bonds'):
        row['source_caption'] = caption
        assert validate_mapping(json.dumps({'selections': choice}), section, mapping_items())[key]['relation'] == 'exact'
    row['source_caption'] = 'Proceeds from bond loans'
    with pytest.raises(ValueError, match='component'):
        validate_mapping(json.dumps({'selections': choice}), section, mapping_items())


def test_positive_adjustment_or_receipt_is_not_an_outflow_component_and_request_has_sign_only(tmp_path):
    pdf, inventory, selections, _ = build(tmp_path)
    section = inventory['sections'][0]; choice = deepcopy(selections['operating'])
    keys = list(choice); choice[keys[1]].update(item_id='interest_paid', relation='component')
    with pytest.raises(ValueError, match='ни как exact, ни как component'):
        validate_mapping(json.dumps({'selections': choice}), section, mapping_items())
    request = mapping_request(inventory, section, mapping_items())
    assert request['source_rows'][1]['source_sign'] == 'positive'
    assert all('values' not in row and 'source_signed_value_rub' not in row for row in request['source_rows'])
    request = mapping_request(inventory, inventory['sections'][1], mapping_items())
    assert request['source_rows'][0]['source_sign'] == 'negative'


def test_changed_pdf_is_rejected_before_provider_creation(tmp_path, monkeypatch):
    from agent.tools import map_ifrs_cash_inventory as tool
    entry = json.loads(tool.MANIFEST.read_text())['documents'][0]
    path = tmp_path / 'wrong.pdf'; path.write_bytes(b'%PDF-corrupted')
    def no_client(): raise AssertionError('Клиент нельзя создавать для неверного источника')
    monkeypatch.setattr(tool.GigaChatProvider, 'from_env', no_client)
    output = tmp_path / 'out'
    assert tool.main(['--ticker', entry['ticker'], '--year', str(entry['expected_year']), '--pdf', str(path),
                      '--inventory', str(tmp_path / 'absent'), '--output', str(output)]) == 1
    assert 'SHA256' in json.loads((output / 'cash_mapping_source_check.json').read_text())['error']


def test_cli_revalidates_source_and_mapping_with_no_api_or_status_promotion(tmp_path, monkeypatch):
    from agent.tools import map_ifrs_cash_inventory as tool
    body = b'%PDF-native-test'; sha = hashlib.sha256(body).hexdigest()
    pdf, inventory, selections, folder = build(tmp_path, sha=sha)
    class Provider:
        def extract(self, system, text, schema):
            return Completion(json.dumps({'selections': selections[json.JSONDecoder().raw_decode(text)[0]['section']]}), 'test', 3)
    old = tmp_path / 'old-mapping'
    run_cash_mapping(inventory, Provider(), pdf=pdf, period=PERIOD, entity_token='Тест', output=old)
    path = tmp_path / 'source.pdf'; path.write_bytes(body)
    manifest = tmp_path / 'sources.json'
    manifest.write_text(json.dumps({'documents': [{'ticker': 'TEST', 'expected_year': 2022,
        'pdf_sha256': sha, 'source_page': 'https://official.example/reports',
        'source_url': 'https://official.example/2022.pdf', 'discovery_hint': 'МСФО 2022'}]}))
    company = {'ticker': 'TEST', 'legal_name': 'Тест', 'ir_pages': [
        {'url': 'https://official.example/reports', 'allowed_hosts': ['official.example']}]}
    real_load = tool.config.load
    monkeypatch.setattr(tool.config, 'load', lambda name: {'companies': [company]} if name == 'watchlist' else real_load(name))
    monkeypatch.setattr(tool, 'MANIFEST', manifest)
    monkeypatch.setattr(tool, 'read_pdf', lambda *args, **kwargs: pdf)
    monkeypatch.setattr(tool, 'classify_document', lambda *args, **kwargs: SimpleNamespace(
        doc_type='ifrs', standard='IFRS', period_type='FY', period_end='2022-12-31', needs_review=False, basis='pdf_first_page'))
    def no_client(): raise AssertionError('cached-only не создаёт клиент модели')
    monkeypatch.setattr(tool.GigaChatProvider, 'from_env', no_client)
    output = tmp_path / 'cli'
    assert tool.main(['--ticker', 'TEST', '--year', '2022', '--inventory', str(folder), '--pdf', str(path),
                      '--output', str(output), '--cached-only', '--reuse-from', str(old)]) == 0
    result = json.loads((output / 'cash_mapping_source_check.json').read_text())
    assert result['ok'] and len(result['candidate_facts']) == 13
    assert all(f['check_status'] == 'не_проверено' for f in result['candidate_facts'])
    assert sum(b['tokens'] for b in result['batches']) == 0
    source = json.loads((output / 'source_revalidation/cash_inventory_check.json').read_text())
    assert source['ok'] and source['cached_only'] and sum(b['tokens'] for b in source['batches']) == 0


@pytest.mark.parametrize('item,caption',[
 ('interest_received','Проценты полученные'),('dividends_received','Дивиденды полученные')])
def test_received_cash_cannot_use_negative_or_mixed_source_even_as_component(tmp_path,item,caption):
 pdf,inventory,selections,_=build(tmp_path);section=inventory['sections'][0]
 key=next(iter(selections['operating']));row=money_rows(section)[key];row['source_caption']=caption
 for relation in ('exact','component'):
  choice=deepcopy(selections['operating']);choice[key].update(item_id=item,relation=relation)
  for values in ({'2022':-10,'2021':-9},{'2022':10,'2021':-9}):
   row['values_normalized']=values
   with pytest.raises(ValueError,match='знак'):validate_mapping(json.dumps({'selections':choice}),section,mapping_items())


def test_legacy_dictionary_and_prompt_remain_addressable_after_extension():
 from agent.extract import cash_mapping as m
 legacy=m.mapping_items(version=3);current=m.mapping_items()
 assert set(current)-set(legacy)=={'interest_received','income_tax_paid','dividends_received'}
 assert all(current[k]==v for k,v in legacy.items())
 assert m.system_for_version(3)==m.LEGACY_SYSTEM and m.system_for_version(4)!=m.LEGACY_SYSTEM
 for invalid in (2,5,True):
  with pytest.raises(ValueError):m.mapping_items(version=invalid)

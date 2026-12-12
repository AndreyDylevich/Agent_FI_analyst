"""Типизация движения не вычисляет суммы и не подменяет отдельный финансовый допуск."""
import json
from copy import deepcopy
from decimal import Decimal

import pytest
from agent import config
from agent.extract import rollforward_inventory as source
from agent.extract import rollforward_mapping as mapping
from agent.extract.llm import Completion, IncompleteResponse, ProviderError
from tests.test_ifrs_debt_movement import generic_rollforward


class NoAPI:
    def extract(self, *args): raise AssertionError('API запрещён')


def build(tmp_path, missing=True):
    pdf, region, data, options = generic_rollforward(missing=missing)
    class Provider:
        def extract(self, *args): return Completion(json.dumps(data), 'source-test', 4)
    kwargs = {k: v for k, v in options.items() if k != 'context'}
    kwargs['topic'] = 'debt'
    folder = tmp_path / 'source'
    source.run_rollforward_inventory(pdf, Provider(), output=folder, **kwargs)
    inventory = source.verify_saved_report(folder, pdf, **kwargs)
    selections = {}
    for table in inventory['tables']:
        ids = iter(('rf_debt_opening', 'rf_debt_proceeds', 'rf_debt_fx', 'rf_debt_closing'))
        selections[mapping.table_key(table)] = {k: {'item_id': next(ids), 'relation': 'exact', 'reason': 'Полная исходная подпись'}
            for k in mapping.money_rows(table)}
    return pdf, inventory, selections, folder, kwargs


def proposals(pdf, inventory, selections, kwargs):
    return mapping.build_proposals(inventory, selections, pdf=pdf, period=kwargs['period'],
        entity_token=kwargs['entity_token'], items=mapping.mapping_items('debt'))


def test_signed_values_stock_dates_and_missing_survive_without_promotion(tmp_path):
    pdf, inventory, selections, _, kwargs = build(tmp_path)
    before = deepcopy(inventory)
    result = proposals(pdf, inventory, selections, kwargs)
    assert inventory == before
    assert len(result['candidate_facts']) == 7 and len(result['missing_values']) == 1
    assert not result['blocked_candidates']
    assert all(f['check_status'] == 'не_проверено' and f['financial_review_required'] and not f['financial_scope_reviewed']
               for f in result['candidate_facts'])
    opening = next(f['fact'] for f in result['candidate_facts'] if f['item_id'] == 'rf_debt_opening' and f['year'] == '2022')
    assert str(opening['end']) == '2021-12-31' and opening['start'] is None
    fx = next(f['fact'] for f in result['candidate_facts'] if f['item_id'] == 'rf_debt_fx')
    assert fx['normalized'] == Decimal('-2000000') and fx['raw_value'] == '(2)'
    assert str(fx['start']) == '2021-01-01' and str(fx['end']) == '2021-12-31'


def test_components_unmapped_duplicates_and_source_discrepancy_do_not_become_facts(tmp_path):
    pdf, inventory, selections, _, kwargs = build(tmp_path)
    choices = next(iter(selections.values())); keys = list(choices)
    choices[keys[1]]['relation'] = 'component'
    choices[keys[2]].update(item_id=None, relation='unmapped')
    result = proposals(pdf, inventory, selections, kwargs)
    assert len(result['candidate_facts']) == 4 and len(result['row_links']) == 4
    choices[keys[1]].update(item_id='rf_debt_closing', relation='exact')
    # Проверка неоднозначности блокирует оба ряда, не выбирая сумму по величине.
    row = list(mapping.money_rows(inventory['tables'][0]).values())[1]
    for o, close in zip(row['observations'], inventory['tables'][0]['rows'][-1]['observations']):
        o.update(start=close['start'], end=close['end'])
    result = proposals(pdf, inventory, selections, kwargs)
    assert len(result['blocked_candidates']) == 4
    assert not any(f['item_id'] == 'rf_debt_closing' for f in result['candidate_facts'])
    inventory['tables'][0]['year_summary'][0]['status'] = 'расхождение'
    result = proposals(pdf, inventory, selections, kwargs)
    assert not any(f['year'] == '2022' for f in result['candidate_facts'])


@pytest.mark.parametrize('bad', ['amount', 'date', 'omit', 'extra', 'unknown', 'topic', 'role', 'sign', 'caption', 'null', 'duplicate_key'])
def test_response_is_only_a_choice_bound_to_every_source_row(tmp_path, bad):
    _, inventory, selections, _, _ = build(tmp_path)
    table = inventory['tables'][0]; choices = next(iter(selections.values())); keys = list(choices)
    if bad == 'amount': choices[keys[0]]['value'] = '100'
    if bad == 'date': choices[keys[0]]['period_end'] = '2022-12-31'
    if bad == 'omit': choices.pop(keys[0])
    if bad == 'extra': choices['invented'] = choices[keys[0]]
    if bad == 'unknown': choices[keys[0]]['item_id'] = 'invented'
    if bad == 'topic': choices[keys[0]]['item_id'] = 'rf_lease_opening'
    if bad == 'role': choices[keys[0]]['item_id'] = 'rf_debt_proceeds'
    if bad == 'sign': choices[keys[1]]['item_id'] = 'rf_debt_repayments'
    if bad == 'caption': choices[keys[1]]['item_id'] = 'rf_debt_fair_value'
    if bad == 'null': choices[keys[0]]['item_id'] = None
    content = json.dumps({'selections': choices})
    if bad == 'duplicate_key': content = content.replace('"selections":', '"selections":{},"selections":', 1)
    with pytest.raises(ValueError): mapping.validate_mapping(content, table, mapping.mapping_items('debt'))


def test_combined_contracts_interest_and_consolidation_remain_separate():
    row = {'role': 'movement', 'source_caption': 'Заключение/(выбытие) и модификация договоров аренды',
           'evidence': {'page': 2, 'start_line': 5}, 'values_normalized': {'2022': 10, '2021': -5}}
    table = {'rows': [row]}; items = mapping.mapping_items('leases')
    def check(item): return mapping.validate_mapping(json.dumps({'selections': {'p2_l5': {'item_id': item, 'relation': 'exact', 'reason': 'Подпись'}}}), table, items)
    assert check('rf_lease_contracts_combined')
    for item in ('rf_lease_modifications', 'rf_lease_additions', 'rf_lease_disposals', 'rf_lease_interest', 'rf_lease_business_combination'):
        with pytest.raises(ValueError): check(item)
    row['source_caption'] = 'Процентные расходы';row['values_normalized'] = {'2022': 10}
    assert check('rf_lease_interest')
    with pytest.raises(ValueError): check('rf_lease_payments')
    row['source_caption'] = 'Консолидация обязательств группы'
    assert check('rf_lease_consolidation')
    with pytest.raises(ValueError): check('rf_lease_business_combination')
    row['source_caption'] = 'Деконсолидация группы'
    with pytest.raises(ValueError): check('rf_lease_consolidation')


def test_classifier_receives_no_financial_values_and_replays_with_zero_api(tmp_path):
    pdf, inventory, selections, folder, kwargs = build(tmp_path)
    inventory['tables'][0]['rows'][0]['source_caption'] += ' (в том числе 841 млн руб.)'
    request = mapping.mapping_request(inventory['tables'][0], mapping.mapping_items('debt'))
    assert '841' not in json.dumps(request) and '<NUMBER>' in request['source_rows'][0]['caption']
    class Provider:
        calls = 0
        def extract(self, system, text, schema):
            self.calls += 1
            request = json.JSONDecoder().raw_decode(text)[0]
            for r in request['source_rows']:
                expected={'source_row_id','caption','role','source_sign','context_headings','eligible_item_ids'}
                if r['role'] in ('opening','closing'):expected.add('stock_date_role')
                assert set(r)==expected
            chosen = deepcopy(next(iter(selections.values())))
            if self.calls == 1: chosen[next(iter(chosen))]['value'] = 999
            return Completion(json.dumps({'selections': chosen}), 'mapping-test', 8)
    provider = Provider(); old = tmp_path / 'mapped'
    result = mapping.run_mapping(folder, provider, pdf=pdf, output=old, **kwargs)
    assert result['ok'] and provider.calls == 2 and not result['batches'][0]['accepted']
    verified = mapping.verify_saved_mapping(old, folder, pdf=pdf, **kwargs)
    assert len(verified['candidate_facts']) == 7
    replay = mapping.run_mapping(folder, NoAPI(), pdf=pdf, output=tmp_path / 'replay', reuse_from=old, cached_only=True, **kwargs)
    assert replay['ok'] and sum(b['tokens'] for b in replay['batches']) == 0
    assert mapping.digest(replay['candidate_facts']) == mapping.digest(result['candidate_facts'])
    assert mapping.verify_saved_mapping(tmp_path/'replay', folder, pdf=pdf, **kwargs)['ok']
    (old / result['batches'][-1]['file']).write_text('{}')
    failed = mapping.run_mapping(folder, NoAPI(), pdf=pdf, output=tmp_path / 'corrupt', reuse_from=old, cached_only=True, **kwargs)
    assert not failed['ok'] and len(failed['batches']) == 1 and not failed['candidate_facts']
    with pytest.raises(ValueError): mapping.verify_saved_mapping(old, folder, pdf=pdf, **kwargs)


@pytest.mark.parametrize('bad', ['scope', 'audit', 'promoted', 'fact', 'source', 'dictionary', 'mode'])
def test_reload_rebuilds_proposals_and_rejects_status_and_source_changes(tmp_path, bad):
    pdf, _, selections, folder, kwargs = build(tmp_path)
    class Provider:
        def extract(self, *args): return Completion(json.dumps({'selections': next(iter(selections.values()))}), 'test', 1)
    output = tmp_path/'mapped'; mapping.run_mapping(folder, Provider(), pdf=pdf, output=output, **kwargs)
    path = output/'rollforward_mapping_check.json'; report = json.loads(path.read_text())
    if bad == 'scope': report['financial_scope_reviewed'] = True
    if bad == 'audit': report['financial_audit_complete'] = True
    if bad == 'promoted': report['canonical_values_promoted'] = True
    if bad == 'fact': report['candidate_facts'][0]['fact']['normalized'] = '1'
    if bad == 'source': report['source_inventory']['tables'][0]['rows'][0]['observations'][0]['end'] = '2022-12-31'
    if bad == 'dictionary': report['dictionary_fingerprint'] = 'f'*64
    if bad == 'mode': report['extraction_mode'] = 'reference'
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError): mapping.verify_saved_mapping(output, folder, pdf=pdf, **kwargs)


@pytest.mark.parametrize('failure', ['network', 'partial'])
def test_retry_preserves_provider_failure_and_partial_response(tmp_path, failure):
    pdf, _, selections, folder, kwargs = build(tmp_path)
    class Provider:
        calls = 0
        def extract(self, *args):
            self.calls += 1
            if self.calls == 1:
                if failure == 'network': raise ProviderError('Временная ошибка')
                raise IncompleteResponse(Completion('{"selections":', 'test', 3), 'max_tokens')
            return Completion(json.dumps({'selections': next(iter(selections.values()))}), 'test', 1)
    output = tmp_path/'out'; report = mapping.run_mapping(folder, Provider(), pdf=pdf, output=output, **kwargs)
    assert report['ok'] and len(report['batches']) == 2
    if failure == 'partial': assert (output/report['batches'][0]['file']).read_text() == '{"selections":'
    assert mapping.verify_saved_mapping(output, folder, pdf=pdf, **kwargs)['ok']


def test_legacy_inventory_keeps_pinned_note_scope_contract_and_current_validation(tmp_path):
    pdf, _, _, folder, kwargs = build(tmp_path)
    report_path = folder/'rollforward_inventory_check.json'; report = json.loads(report_path.read_text())
    regions, issues = source.find_regions(pdf, 'debt', kwargs['period'], note_scope_version=3,version=1)
    assert not issues and len(regions) == 1
    _, _, contract = source._contract(pdf, regions[0], kwargs['period'], note_scope_version=3,version=1)
    report.update(version=1, note_scope_version=3); report['batches'][0]['contract_sha256'] = contract
    report_path.write_text(json.dumps(report))
    assert source.verify_saved_report(folder, pdf, **kwargs)['note_scope_version'] == 3
    replay = source.run_rollforward_inventory(pdf, NoAPI(), output=tmp_path/'replay', reuse_from=folder, cached_only=True, **kwargs)
    assert replay['ok'] and replay['version'] == 1 and replay['note_scope_version'] == 3
    assert replay['batches'][0]['tokens'] == 0
    assert source.verify_saved_report(tmp_path/'replay', pdf, **kwargs)['ok']
    # Старый договор нельзя незаметно перенести на новую версию границ.
    with pytest.raises(ValueError): source.run_rollforward_inventory(pdf, NoAPI(), output=tmp_path/'fresh', reuse_from=folder, **kwargs)
    report['note_scope_version'] = 6; report_path.write_text(json.dumps(report))
    with pytest.raises(ValueError): source.verify_saved_report(folder, pdf, **kwargs)


def test_new_dictionary_does_not_change_direct_extraction_or_cash_mapping():
    from agent.extract.cash_mapping import mapping_items as cash_items
    items = mapping.mapping_items('debt') | mapping.mapping_items('leases')
    assert len(items) == 32
    assert len(mapping.mapping_items('debt',3) | mapping.mapping_items('leases',3)) == 29
    assert len(mapping.mapping_items('debt',2) | mapping.mapping_items('leases',2)) == 25
    assert len(mapping.mapping_items('debt',1) | mapping.mapping_items('leases',1)) == 21
    assert not set(items) & set(config.extraction_items())
    assert not set(items) & set(cash_items())
    assert all(i['sign'] == 'natural' and not i.get('ifrs_synonyms', {}).get('ru') for i in items.values())


@pytest.mark.parametrize('bad_pdf', [False, True])
def test_cli_revalidates_manifest_pdf_and_source_before_cached_mapping(tmp_path, monkeypatch, bad_pdf):
    import hashlib
    from dataclasses import replace
    from types import SimpleNamespace
    from agent.tools import map_ifrs_rollforward as tool
    pdf, _, data, options = generic_rollforward(missing=True)
    blob = b'%PDF-unit-test'; pdf = replace(pdf, sha256=hashlib.sha256(blob).hexdigest())
    pdf_path = tmp_path/'source.pdf'; pdf_path.write_bytes(blob)
    kwargs = {k:v for k,v in options.items() if k != 'context'};kwargs['topic'] = 'debt'
    class Provider:
        def extract(self, *args): return Completion(json.dumps(data), 'source', 1)
    folder = tmp_path/'inventory'; source.run_rollforward_inventory(pdf, Provider(), output=folder, **kwargs)
    table = source.verify_saved_report(folder, pdf, **kwargs)['tables'][0]
    ids = iter(('rf_debt_opening','rf_debt_proceeds','rf_debt_fx','rf_debt_closing'))
    choices = {k:{'item_id':next(ids),'relation':'exact','reason':'Подпись'} for k in mapping.money_rows(table)}
    class Classifier:
        def extract(self, *args): return Completion(json.dumps({'selections':choices}), 'mapping', 1)
    old = tmp_path/'mapped';mapping.run_mapping(folder, Classifier(), pdf=pdf, output=old, **kwargs)
    entry = {'ticker':'TEST','expected_year':2022,'pdf_sha256':pdf.sha256,'source_url':'https://example.test/a.pdf','source_page':'https://example.test/ir','discovery_hint':'МСФО 2022'}
    manifest = tmp_path/'manifest.json';manifest.write_text(json.dumps({'documents':[entry]}));monkeypatch.setattr(tool,'MANIFEST',manifest)
    company = {'ticker':'TEST','legal_name':'Тест','document_identity_token':'Тест','ir_pages':[{'url':entry['source_page'],'allowed_hosts':['example.test']}]}
    monkeypatch.setattr(tool.config,'load',lambda name:{'companies':[company]} if name == 'watchlist' else real_load(name))
    monkeypatch.setattr(tool,'read_pdf',lambda *a,**kw:pdf)
    monkeypatch.setattr(tool,'classify_document',lambda *a,**kw:SimpleNamespace(doc_type='ifrs',standard='IFRS',period_type='FY',period_end='2022-12-31',needs_review=False,basis='pdf_first_page'))
    monkeypatch.setattr(tool.GigaChatProvider,'from_env',lambda *a:(_ for _ in ()).throw(AssertionError('API запрещён')))
    if bad_pdf: pdf_path.write_bytes(blob+b'changed')
    output = tmp_path/'out'
    assert tool.main(['--ticker','TEST','--year','2022','--topic','debt','--inventory',str(folder),
        '--pdf',str(pdf_path),'--output',str(output),'--cached-only','--reuse-from',str(old)]) == int(bad_pdf)
    report = json.loads((output/'rollforward_mapping_source_check.json').read_text())
    assert report['ok'] is not bad_pdf and not list(output.rglob('*.db'))
    if not bad_pdf:
        assert len(report['candidate_facts']) == 7 and all(b['tokens'] == 0 for b in report['batches'])
        assert mapping.verify_saved_mapping(output/'mapping', output/'source_revalidation', pdf=pdf, **kwargs)['ok']


@pytest.mark.parametrize('topic,caption,item', [
    ('debt','Эффект дополнительной эмиссии акций и реструктуризации кредитного портфеля','rf_debt_equity_restructuring_combined'),
    ('debt','Effect of equity issuance and debt restructuring','rf_debt_equity_restructuring_combined'),
    ('debt','Реклассификация начисленных процентов в сумму основного долга','rf_debt_interest_reclassification'),
    ('debt','Reclassification of accrued interest to principal','rf_debt_interest_reclassification'),
    ('debt','Выбытие дочерних предприятий','rf_debt_subsidiary_disposals'),
    ('leases','Выбытие дочерних обществ','rf_lease_subsidiary_disposals'),
    ('leases','Disposal of subsidiaries','rf_lease_subsidiary_disposals'),
])
def test_v2_definitions_keep_combined_reclassification_and_perimeter_distinct(topic,caption,item):
    row={'role':'movement','source_caption':caption,'evidence':{'page':2,'start_line':5},'values_normalized':{'2022':-10,'2021':20}}
    before=deepcopy(row);content=json.dumps({'selections':{'p2_l5':{'item_id':item,'relation':'exact','reason':'Действие и предмет исходной подписи'}}})
    assert mapping.validate_mapping(content,{'rows':[row]},mapping.mapping_items(topic))['p2_l5']['item_id']==item
    assert row==before and item not in mapping.mapping_items(topic,1)
    with pytest.raises(ValueError):mapping.validate_mapping(content,{'rows':[row]},mapping.mapping_items(topic,1),version=1)


@pytest.mark.parametrize('topic,caption,item', [
    ('debt','Эмиссия акций','rf_debt_equity_restructuring_combined'),
    ('debt','Реструктуризация долга','rf_debt_equity_restructuring_combined'),
    ('debt','Реклассификация основного долга','rf_debt_interest_reclassification'),
    ('debt','Реклассификация начисленных процентов в долгосрочные обязательства','rf_debt_interest_reclassification'),
    ('debt','Капитализация процентов в стоимость актива','rf_debt_interest_reclassification'),
    ('debt','Реклассификация процентов в основной долг','rf_debt_interest_reclassification'),
    ('debt','Выбытие оборудования','rf_debt_subsidiary_disposals'),
    ('leases','Приобретение дочерней компании','rf_lease_subsidiary_disposals'),
    ('leases','Выбытие договоров аренды','rf_lease_subsidiary_disposals'),
    ('leases','Выбытие дочерних предприятий','rf_lease_disposals'),
    ('leases','Выбытие и модификация договоров дочерних предприятий','rf_lease_contracts_combined'),
    ('leases','Реклассификация начисленных процентов в основной долг','rf_lease_interest'),
])
def test_v2_rejects_nearest_subject_or_partial_effect_as_exact(topic,caption,item):
    row={'role':'movement','source_caption':caption,'evidence':{'page':2,'start_line':5},'values_normalized':{'2022':-10 if item=='rf_lease_disposals' else 10}}
    content=json.dumps({'selections':{'p2_l5':{'item_id':item,'relation':'exact','reason':'Недостаточное определение'}}})
    with pytest.raises(ValueError):mapping.validate_mapping(content,{'rows':[row]},mapping.mapping_items(topic))


def test_legacy_mapping_replay_preserves_pinned_contract_and_cannot_upgrade_labels(tmp_path):
    pdf,_,selections,folder,kwargs=build(tmp_path)
    class Provider:
        def extract(self,system,*args):
            assert system==mapping.LEGACY_SYSTEM
            return Completion(json.dumps({'selections':next(iter(selections.values()))}),'legacy-test',1)
    old=tmp_path/'legacy';original=mapping.run_mapping(folder,Provider(),pdf=pdf,output=old,mapping_version=1,**kwargs)
    assert original['version']==1
    replay=mapping.run_mapping(folder,NoAPI(),pdf=pdf,output=tmp_path/'replayed',reuse_from=old,cached_only=True,**kwargs)
    assert replay['version']==1 and replay['selections']==original['selections']
    assert replay['batches'][0]['contract_sha256']==original['batches'][0]['contract_sha256']
    assert replay['batches'][0]['tokens']==0
    assert mapping.verify_saved_mapping(tmp_path/'replayed',folder,pdf=pdf,**kwargs)['ok']
    with pytest.raises(ValueError):mapping.run_mapping(folder,NoAPI(),pdf=pdf,output=tmp_path/'upgrade',reuse_from=old,cached_only=True,mapping_version=2,**kwargs)
    path=old/'rollforward_mapping_check.json';data=json.loads(path.read_text());data['version']=2;path.write_text(json.dumps(data))
    with pytest.raises(ValueError):mapping.verify_saved_mapping(old,folder,pdf=pdf,**kwargs)


@pytest.mark.parametrize('version',[0,9,True,'2',None])
def test_unknown_or_noninteger_mapping_version_is_rejected(version):
    with pytest.raises(ValueError):mapping.mapping_items('debt',version)
    with pytest.raises(ValueError):mapping.system_prompt(version)


@pytest.mark.parametrize('caption,item,accepted',[
    ('Пересмотр опционов на досрочное расторжение договоров аренды','rf_lease_termination_option_reassessment',True),
    ('Модификация договоров аренды','rf_lease_termination_option_reassessment',False),
    ('Выбытие договоров аренды','rf_lease_termination_option_reassessment',False),
    ('Признание договоров обратной аренды','rf_lease_sale_leaseback_recognition',True),
    ('Заключение новых договоров аренды','rf_lease_sale_leaseback_recognition',False),
])
def test_v3_option_reassessment_and_leaseback_are_separate_definitions(caption,item,accepted):
    row={'role':'movement','source_caption':caption,'evidence':{'page':2,'start_line':5},'values_normalized':{'2022':10}}
    content=json.dumps({'selections':{'p2_l5':{'item_id':item,'relation':'exact','reason':'Определение исходного изменения'}}})
    if accepted:assert mapping.validate_mapping(content,{'rows':[row]},mapping.mapping_items('leases'))
    else:
        with pytest.raises(ValueError):mapping.validate_mapping(content,{'rows':[row]},mapping.mapping_items('leases'))


real_load = config.load


def test_version6_definition_scope_preserves_v5_and_unpromoted_choices(tmp_path):
    import hashlib
    pdf, inventory, selections, _, kwargs = build(tmp_path)
    table = inventory['tables'][0]
    items = mapping.mapping_items('debt')
    old = mapping.mapping_request(table, items, version=5)
    new = mapping.mapping_request(table, items, version=6)
    assert hashlib.sha256(mapping.system_prompt(5).encode()).hexdigest() == '1023eec6e31be522a04b30dc6697982f86a7347f25f4bcb9e8ea176f324bfddd'
    assert new['source_rows'] == old['source_rows'] and new['canonical_items'] == old['canonical_items']
    assert 'matching_scope' not in old and new['matching_scope'] == 'complete_own_source_definition'
    assert new['component_relative_to'] == 'chosen_canonical_definition_not_parent_rollforward'
    assert all(not ({'values', 'normalized', 'raw_value'} & set(r)) for r in new['source_rows'])
    choices = next(iter(selections.values()))
    key = list(choices)[1]
    choices[key]['relation'] = 'component'
    accepted = mapping.validate_mapping(json.dumps({'selections': choices}), table, items, version=6)
    assert accepted[key]['relation'] == 'component'
    result = proposals(pdf, inventory, selections, kwargs)
    assert not any(c['source_row_id'] == key for c in result['candidate_facts'])


def test_atomic_choice_preserves_v6_contract_and_cannot_pair_unmapped_with_an_item(tmp_path):
    pdf,inventory,selections,_,kwargs=build(tmp_path)
    table=inventory['tables'][0];items=mapping.mapping_items('debt',6);original=next(iter(selections.values()))
    import hashlib
    from agent.extract.schemas import _keys
    assert hashlib.sha256(mapping.system_prompt(6).encode()).hexdigest()=='631a76fb46432d5728cac95961c68529278a3089d10b4c17e4b4eb58572c89e3'
    assert mapping.system_prompt(7).startswith(mapping.SYSTEM)
    assert mapping.mapping_items('debt',7)==items
    old=mapping.mapping_request(table,items,version=6);new=mapping.mapping_request(table,items,version=7)
    assert old=={k:v for k,v in new.items() if k!='selection_format'}
    atomic={key:{'choice':v['relation']+':'+v['item_id'] if v['item_id'] else 'unmapped','reason':v['reason']} for key,v in original.items()}
    assert mapping.validate_mapping(json.dumps({'selections':atomic}),table,items,version=7)==original
    key=next(iter(atomic));atomic[key]={'choice':'unmapped','reason':'Нет полного определения'}
    result=mapping.validate_mapping(json.dumps({'selections':atomic}),table,items,version=7)
    assert result[key]['relation']=='unmapped' and result[key]['item_id'] is None
    for bad in ({'choice':'unmapped:'+original[key]['item_id'],'reason':'Недопустимая пара'},original[key],{'choice':'unmapped','item_id':original[key]['item_id'],'reason':'Лишняя идентичность'}):
        atomic[key]=bad
        with pytest.raises(ValueError):mapping.validate_mapping(json.dumps({'selections':atomic}),table,items,version=7)


def test_atomic_classifier_reply_roundtrips_without_repair_or_legacy_reinterpretation(tmp_path):
    pdf,_,selections,folder,kwargs=build(tmp_path);choices=next(iter(selections.values()))
    class Atomic:
        def extract(self,system,text,schema):
            assert 'selection_format' in json.loads(text)
            assert all(set(v['properties'])=={'choice','reason'} for v in schema['properties']['selections']['properties'].values())
            return Completion(json.dumps({'selections':{k:{'choice':v['relation']+':'+v['item_id'],'reason':v['reason']} for k,v in choices.items()}}),'atomic-test',1)
    first=mapping.run_mapping(folder,Atomic(),pdf=pdf,output=tmp_path/'atomic',mapping_version=7,**kwargs)
    assert first['ok'] and first['version']==7 and first['selections']==selections
    class NoAPI:
        def extract(self,*a):pytest.fail('Cached atomic replay used API')
    replay=mapping.run_mapping(folder,NoAPI(),pdf=pdf,output=tmp_path/'replayed',reuse_from=tmp_path/'atomic',cached_only=True,**kwargs)
    assert replay['candidate_facts']==first['candidate_facts']
    with pytest.raises(ValueError):mapping.run_mapping(folder,NoAPI(),pdf=pdf,output=tmp_path/'wrong',reuse_from=tmp_path/'atomic',cached_only=True,mapping_version=6,**kwargs)

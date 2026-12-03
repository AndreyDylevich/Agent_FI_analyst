"""Совместный импорт описи/типизации на одном общем синтетическом PDF."""
import hashlib
import json
import shutil
import sqlite3
from copy import deepcopy
from dataclasses import replace

import pytest

from agent import db
from agent.checks.document import load_document
from agent.extract import cash_import, cash_mapping
from agent.extract.cash_import import load_bundle, replay_bundle, store_cash_mapping, import_fingerprint
from agent.extract.llm import Completion
from agent.extract.restatements import original_status
from agent.extract.store import store_extraction
from tests.test_cash_mapping import build
from tests.test_cash_inventory import PERIOD


@pytest.fixture
def source(tmp_path, request, monkeypatch):
    options=dict(getattr(request, 'param', {}));all_unmapped=options.pop('all_unmapped',False)
    legacy_version=options.pop('legacy_version',False)
    pdf, inventory, selections, folder = build(tmp_path, **options)
    if all_unmapped:
        for choices in selections.values():
            for choice in choices.values():choice.update(item_id=None,relation='unmapped')
    class Provider:
        calls = 0
        def extract(self, system, text, schema):
            self.calls += 1
            name = json.JSONDecoder().raw_decode(text)[0]['section']
            chosen = deepcopy(selections[name])
            if self.calls == 1: chosen[next(iter(chosen))]['item_id'] = 'invented'
            return Completion(json.dumps({'selections': chosen}, ensure_ascii=False), 'test', 1)
    root = tmp_path / 'portable'
    if legacy_version:
        legacy_items=cash_mapping.mapping_items(version=3)
        with monkeypatch.context() as old:
            old.setattr(cash_mapping,'VERSION',3);old.setattr(cash_mapping,'SYSTEM',cash_mapping.LEGACY_SYSTEM)
            old.setattr(cash_mapping,'mapping_items',lambda:legacy_items)
            cash_mapping.run_cash_mapping(inventory,Provider(),pdf=pdf,period=PERIOD,entity_token='Тест',output=root/'mapping')
    else:
        cash_mapping.run_cash_mapping(inventory, Provider(), pdf=pdf, period=PERIOD,
            entity_token='Тест', output=root / 'mapping')
    shutil.copytree(folder, root / 'source_revalidation')
    bundle = load_bundle(root, ticker='TEST', period=PERIOD, entity_token='Тест',
                         source_url='https://example.test/annual.pdf',allow_empty_candidates=all_unmapped)
    return pdf, bundle, root


def save(conn, pdf, bundle):
    return store_cash_mapping(conn, pdf, bundle, name='Тест', local_path='synthetic.pdf')


def dump(conn): return '\n'.join(conn.iterdump())


def revise(bundle, stage, mutate):
    report = json.loads(bundle[stage + '_report_json']); mutate(report)
    content = json.dumps(report, ensure_ascii=False)
    bundle[stage + '_report_json'] = content
    bundle[stage + '_report_sha256'] = hashlib.sha256(content.encode()).hexdigest()


@pytest.mark.parametrize('source',[{}, {'legacy_version':True}],indirect=True)
def test_portable_import_and_repeat_preserve_source_fields_and_database_bytes(source, tmp_path):
    pdf, bundle, root = source; path = tmp_path / 'import.db'; conn = db.init_db(path)
    with conn: first = save(conn, pdf, bundle)
    assert first['inserted'] == 13 and not first['financial_statuses_promoted']
    assert len(bundle['source_records']) == 3 and len(bundle['mapping_records']) == 4
    assert bundle['mapping_records'][0]['metadata']['accepted'] is False
    rows = conn.execute('SELECT * FROM source_values ORDER BY id').fetchall()
    assert all(original_status(conn, r) == r['check_status'] == 'не_проверено' for r in rows)
    assert all(r['superseded_by'] is None for r in rows)
    capex = next(r for r in rows if r['item_id'] == 'capex_ppe' and r['period_end'] == '2022-12-31')
    assert (capex['value'], capex['value_norm']) == ('-40', '40000000')
    assert json.loads(capex['location'])['raw_value'] == '(40)'
    assert not any(r['item_id'] in ('debt_proceeds','debt_repayments') for r in rows)
    saved = json.loads(conn.execute("SELECT value FROM meta WHERE key LIKE 'ifrs_extraction:%'").fetchone()[0])
    assert saved['prompt_version'] is None and saved['protocol_kind'] == cash_import.KIND
    assert len(saved['cash_mapping_provenance']['source_records']) == 3
    shutil.rmtree(root)
    assert len(load_document(conn, pdf, 'TEST')[1]) == 13  # Все ответы уже внутри SQLite.
    snapshot = path.read_bytes(); before = dump(conn)
    with conn: repeated = save(conn, pdf, bundle)
    assert repeated['inserted'] == 0 and repeated['repeated']
    assert dump(conn) == before and path.read_bytes() == snapshot
    assert conn.execute('SELECT count(*) FROM metric_values').fetchone()[0] == 0
    conn.close()


def test_cache_metadata_does_not_change_import_identity_or_duplicate_rows(source, tmp_path):
    pdf, bundle, _ = source; other = deepcopy(bundle)
    for stage, records_key in [('inventory','source_records'),('mapping','mapping_records')]:
        records = other[records_key]
        for entry in records:
            entry['metadata']['cached'] = True
            entry['metadata']['tokens'] = 0
        revise(other, stage, lambda r: r.update(batches=[e['metadata'] for e in records]))
    revise(other, 'mapping', lambda r: r.update(source_inventory_batches=[e['metadata'] for e in other['source_records']]))
    assert import_fingerprint(other) == import_fingerprint(bundle)
    conn = db.init_db(tmp_path / 'repeat.db')
    with conn: save(conn, pdf, bundle)
    before = dump(conn)
    with conn: assert save(conn, pdf, other)['inserted'] == 0
    assert dump(conn) == before; conn.close()


@pytest.mark.parametrize('change', ['raw_hash','report_hash','amount','type','section','column','date','unit','source','dictionary','status','pdf'])
def test_modified_journal_or_candidate_is_rejected_before_any_write(source, tmp_path, change):
    pdf, bundle, _ = source; bundle = deepcopy(bundle)
    if change == 'raw_hash': bundle['mapping_records'][0]['content'] += ' '
    elif change == 'report_hash': bundle['mapping_report_json'] += ' '
    elif change == 'pdf': pdf = replace(pdf, sha256='f'*64)
    elif change == 'dictionary': bundle['dictionary']['capex_ppe']['sign'] = 'as_is'
    else:
        def mutate(report):
            c = report['candidate_facts'][0]; f = c['fact']
            if change == 'amount': f['normalized'] = '999'
            if change == 'type': f['item_id'] = 'cfi'
            if change == 'section': c['section'] = 'investing'
            if change == 'column': f['column_header'] = '2020'
            if change == 'date': f['end'] = '2020-12-31'
            if change == 'unit': f['unit'] = 'тыс. руб.'
            if change == 'source': report['source_inventory']['sections'][0]['rows'][1]['source_caption'] = 'Подмена'
            if change == 'status': c['check_status'] = 'проверено_авто'
        revise(bundle, 'mapping', mutate)
    conn = db.init_db(tmp_path / 'bad.db'); before = dump(conn)
    with pytest.raises((ValueError, KeyError, StopIteration)):
        with conn: save(conn, pdf, bundle)
    assert dump(conn) == before; conn.close()


def test_self_consistent_rehashed_source_response_still_must_match_pdf(source, tmp_path):
    pdf, bundle, _ = source; bundle = deepcopy(bundle)
    entry = bundle['source_records'][0]; raw = json.loads(entry['content'])
    raw['rows'][1]['values']['2022'] = '101'
    entry['content'] = json.dumps(raw, ensure_ascii=False)
    entry['metadata']['response_sha256'] = hashlib.sha256(entry['content'].encode()).hexdigest()
    revise(bundle,'inventory',lambda r:r.update(batches=[e['metadata'] for e in bundle['source_records']]))
    revise(bundle,'mapping',lambda r:r.update(source_inventory_batches=[e['metadata'] for e in bundle['source_records']]))
    conn = db.init_db(tmp_path / 'bad-source.db'); before = dump(conn)
    with pytest.raises(ValueError):
        with conn: save(conn,pdf,bundle)
    assert dump(conn)==before;conn.close()


def test_source_response_path_cannot_escape_bundle(source):
    _, _, root = source; path = root/'source_revalidation/cash_inventory_check.json'
    report = json.loads(path.read_text()); report['batches'][0]['file'] = '../../outside.json'
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError,match='вне каталога'):
        load_bundle(root,ticker='TEST',period=PERIOD,entity_token='Тест',source_url='https://example.test/annual.pdf')


def test_receipt_failure_rolls_back_insertions_and_prior_conflict_status(source,tmp_path):
    pdf,bundle,_=source;conn=db.init_db(tmp_path/'atomic.db')
    run=replay_bundle(pdf,bundle)
    different=replace(run,facts=(replace(run.facts[0],value=run.facts[0].value+1,normalized=run.facts[0].normalized+1000000),),statuses=('не_проверено',))
    with conn:store_extraction(conn,different,ticker='TEST',name='Тест',source_url='https://example.test/old.pdf',period=PERIOD,local_path='old.pdf')
    conn.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON meta WHEN NEW.key LIKE 'cash_mapping_import:%' BEGIN SELECT RAISE(ABORT,'receipt failure'); END")
    conn.commit();before=dump(conn)
    with pytest.raises(sqlite3.IntegrityError,match='receipt failure'):
        save(conn,pdf,bundle)
    assert dump(conn)==before;conn.rollback();conn.close()


def test_conflicting_existing_value_is_preserved_and_flagged(source,tmp_path):
    pdf,bundle,_=source;conn=db.init_db(tmp_path/'conflict.db');run=replay_bundle(pdf,bundle)
    different=replace(run,facts=(replace(run.facts[0],normalized=run.facts[0].normalized+1000000),),statuses=('не_проверено',))
    with conn:store_extraction(conn,different,ticker='TEST',name='Тест',source_url='https://example.test/old.pdf',period=PERIOD,local_path='old.pdf')
    with conn:result=save(conn,pdf,bundle)
    assert len(result['conflicts'])==1
    assert conn.execute("SELECT count(*) FROM source_values WHERE check_status='расхождение'").fetchone()[0]==2
    assert conn.execute('SELECT count(*) FROM source_values WHERE superseded_by IS NOT NULL').fetchone()[0]==0
    before=dump(conn)
    with conn:assert save(conn,pdf,bundle)['repeated']
    assert dump(conn)==before;conn.close()


@pytest.mark.parametrize('status',['проверено_авто','проверено_вручную'])
def test_status_cannot_be_promoted_without_appropriate_proof(source,tmp_path,status):
    pdf,bundle,_=source;conn=db.init_db(tmp_path/'status.db')
    with conn:save(conn,pdf,bundle)
    conn.execute('UPDATE source_values SET check_status=?',(status,));conn.commit()
    with pytest.raises(ValueError):load_document(conn,pdf,'TEST')
    conn.close()


def test_used_dictionary_definition_cannot_change_but_unrelated_additions_are_allowed(source,monkeypatch):
    pdf,bundle,_=source;current=cash_mapping.mapping_items(); current['new_general_item']={'name':'Дополнение'}
    monkeypatch.setattr(cash_mapping,'mapping_items',lambda:current)
    assert len(replay_bundle(pdf,bundle).facts)==13
    current['cfo']['sign']='outflow'
    with pytest.raises(ValueError,match='Определение'):replay_bundle(pdf,bundle)


def test_explicit_native_review_is_compatible_and_reimport_preserves_manual_status(source,tmp_path):
    from agent.extract.ocr_source_review import apply_native_source_review
    from agent.extract.ocr_review import reference_sha256
    pdf,bundle,_=source;conn=db.init_db(tmp_path/'review.db')
    with conn:save(conn,pdf,bundle)
    # Независимый синтетический эталон: CFO 2022 = 110 млн руб., адрес строки 10.
    fact=next(c['fact'] for c in json.loads(bundle['mapping_report_json'])['candidate_facts'] if c['item_id']=='cfo' and c['year']=='2022')
    row={k:fact[k] for k in ('item_id','statement','cash_flow_section','original_name','raw_value','column_header','start','end')}
    row.update(value='110',normalized_value='110000000',status='не_проверено',
        evidence={'page':1,'start_line':10,'end_line':10},unit_evidence={'page':1,'start_line':3,'end_line':3})
    reference={'pdf_sha256':pdf.sha256,'source_url':bundle['source_url'],'unit':'млн руб.','rows':[row]}
    review={'version':4,'ticker':'TEST','reviewer':'Независимый тест','reason':'Только CFO 2022',
        'pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(reference),'reviewed_pages':[1],
        'source_context_reviewed':True,'standard':'IFRS','scope':'group',
        'selected_observations':[{k:row[k] for k in ('item_id','statement','start','end')}]}
    with conn:accepted=apply_native_source_review(conn,pdf,reference,review)
    assert len(accepted['changes'])==1
    assert len(load_document(conn,pdf,'TEST')[1])==13
    before=dump(conn)
    with conn:
        assert apply_native_source_review(conn,pdf,reference,review)==accepted
        assert save(conn,pdf,bundle)['repeated']
    assert dump(conn)==before;conn.close()


def test_cli_rejects_main_database_alias_and_existing_output(tmp_path,monkeypatch):
    from agent.tools.import_ifrs_cash_mapping import main
    original=tmp_path/'main.db';original.write_bytes(b'protected');alias=tmp_path/'alias.db';alias.hardlink_to(original)
    monkeypatch.setattr(db,'DB_PATH',original)
    args=['--ticker','MTSS','--year','2022','--source',str(tmp_path),'--db',str(alias),'--output',str(tmp_path/'output.json')]
    with pytest.raises(SystemExit):main(args)
    assert original.read_bytes()==b'protected'
    out=tmp_path/'output.json';out.write_text('existing')
    with pytest.raises(SystemExit):main(args)
    assert out.read_text()=='existing'


def test_cli_invalid_input_does_not_create_database(tmp_path):
    from agent.tools.import_ifrs_cash_mapping import main
    path=tmp_path/'new.db';out=tmp_path/'failed.json'
    assert main(['--ticker','MTSS','--year','2022','--source',str(tmp_path),'--db',str(path),'--output',str(out)])==1
    assert not path.exists() and json.loads(out.read_text())['model_requests']==0


@pytest.mark.parametrize('change',['pdf','status','scope'])
def test_common_store_cannot_bypass_import_origin_constraints(source,tmp_path,change):
    pdf,bundle,_=source;run=replay_bundle(pdf,bundle);conn=db.init_db(tmp_path/'origin.db')
    if change=='pdf':run=replace(run,pdf_sha256='f'*64)
    if change=='status':run=replace(run,statuses=('проверено_авто',)*len(run.facts))
    kwargs={'scope':'segment','segment_name':'Отдельный бизнес'} if change=='scope' else {}
    before=dump(conn)
    with pytest.raises(ValueError):
        with conn:store_extraction(conn,run,ticker='TEST',name='Тест',source_url=bundle['source_url'],
            period=PERIOD,local_path='synthetic.pdf',cash_mapping_provenance=bundle,**kwargs)
    assert dump(conn)==before;conn.close()


def test_repeated_import_rejects_changed_document_identity(source,tmp_path):
    pdf,bundle,_=source;conn=db.init_db(tmp_path/'identity.db')
    with conn:save(conn,pdf,bundle)
    conn.execute("UPDATE documents SET url='https://example.test/other.pdf'");conn.commit();before=dump(conn)
    with pytest.raises(ValueError,match='другим источником'):
        with conn:save(conn,pdf,bundle)
    assert dump(conn)==before;conn.close()


def selected_cash_review(pdf,bundle,years):
    from agent.extract.ocr_review import reference_sha256
    expected={'cfo':{'2022':'110','2021':'95'},'capex_ppe':{'2022':'-40','2021':'-35'},
              'capex_intangibles':{'2022':'-10','2021':'0'}}
    rows=[]
    for c in json.loads(bundle['mapping_report_json'])['candidate_facts']:
        f=c['fact'];item=f['item_id'];year=c['year']
        if item not in expected or year not in years:continue
        row={k:f[k] for k in ('item_id','statement','cash_flow_section','original_name','raw_value','column_header','start','end')}
        signed=expected[item][year]
        row.update(value=signed,normalized_value=str(abs(int(signed))*1000000),status='не_проверено',
            **{key:{k:f[key][k] for k in ('page','start_line','end_line')} for key in ('evidence','unit_evidence')})
        rows.append(row)
    reference={'pdf_sha256':pdf.sha256,'source_url':bundle['source_url'],'unit':'млн руб.','rows':rows}
    review={'version':4,'ticker':'TEST','reviewer':'Независимый тест','reason':'Только выбранные исходные суммы за '+','.join(years),
        'pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(reference),'reviewed_pages':[1],
        'source_context_reviewed':True,'standard':'IFRS','scope':'group',
        'selected_observations':[{k:r[k] for k in ('item_id','statement','start','end')} for r in rows]}
    return reference,review


@pytest.mark.parametrize('source',[{}, {'explicit_zero':True}],indirect=True)
def test_two_annual_windows_preserve_missing_or_explicit_zero_and_default_cache(source,tmp_path):
    from agent.extract.ocr_source_review import apply_native_source_review
    from agent.tools.review_ifrs_ocr import recalculate_reviewed
    pdf,bundle,_=source;path=tmp_path/'periods.db';conn=db.init_db(path)
    with conn:save(conn,pdf,bundle)
    reference,decision=selected_cash_review(pdf,bundle,['2022','2021'])
    companies={'TEST':{'industry':{'id':'forestry'}}}
    with conn:
        review=apply_native_source_review(conn,pdf,reference,decision)
        default=recalculate_reviewed(conn,review,['capex','fcf_simple'],companies=companies)
        both=recalculate_reviewed(conn,review,['capex','fcf_simple'],companies=companies,include_comparative=True)
    assert len(default)==2 and len(both)==4
    values={(r['metric_id'],r['period_end']):r for r in both}
    assert values['capex','2022-12-31']['value']=='50000000'
    assert values['fcf_simple','2022-12-31']['value']=='60000000'
    prior=values['fcf_simple','2021-12-31']
    has_explicit_zero=any(r['item_id']=='capex_intangibles' and r['end']=='2021-12-31' for r in reference['rows'])
    assert prior['value']==('60000000' if has_explicit_zero else None)
    assert prior['status']==('рассчитан' if has_explicit_zero else 'недостаточно_данных')
    assert not review['comparability_approved']
    assert not conn.execute("SELECT 1 FROM meta WHERE key LIKE 'ifrs_comparability_review:%'").fetchone()
    snapshot=path.read_bytes()
    with conn:
        assert recalculate_reviewed(conn,review,['capex','fcf_simple'],companies=companies)==default
        assert recalculate_reviewed(conn,review,['capex','fcf_simple'],companies=companies,include_comparative=True)==both
    assert path.read_bytes()==snapshot;conn.close()


@pytest.mark.parametrize('source',[{'explicit_zero':True}],indirect=True)
def test_comparative_calculation_cannot_use_unreviewed_previous_year(source,tmp_path):
    from agent.extract.ocr_source_review import apply_native_source_review
    from agent.tools.review_ifrs_ocr import recalculate_reviewed
    pdf,bundle,_=source;conn=db.init_db(tmp_path/'unreviewed.db')
    with conn:save(conn,pdf,bundle)
    reference,decision=selected_cash_review(pdf,bundle,['2022'])
    with conn:
        review=apply_native_source_review(conn,pdf,reference,decision)
        result=recalculate_reviewed(conn,review,['fcf_simple'],companies={'TEST':{'industry':{'id':'forestry'}}},include_comparative=True)
    assert [(r['period_end'],r['value']) for r in result]==[('2022-12-31','60000000'),('2021-12-31',None)]
    assert result[1]['status']=='недостаточно_данных'
    assert conn.execute("SELECT count(*) FROM source_values WHERE period_end='2021-12-31' AND check_status='проверено_вручную'").fetchone()[0]==0
    conn.close()


def test_failure_in_second_window_rolls_back_both_calculations_and_review(source,tmp_path,monkeypatch):
    from agent.extract.ocr_source_review import apply_native_source_review
    from agent.tools.review_ifrs_ocr import recalculate_reviewed,Engine
    pdf,bundle,_=source;conn=db.init_db(tmp_path/'two-atomic.db')
    with conn:save(conn,pdf,bundle)
    reference,decision=selected_cash_review(pdf,bundle,['2022','2021'])
    original=Engine.calculate;calls=[]
    def fail_second(self,metric,period):
        if metric=='fcf_simple':calls.append(str(period.end))
        if period.end.year==2021:raise ValueError('comparative failure')
        return original(self,metric,period)
    monkeypatch.setattr(Engine,'calculate',fail_second);before=dump(conn)
    with pytest.raises(ValueError,match='comparative failure'):
        with conn:
            review=apply_native_source_review(conn,pdf,reference,decision)
            recalculate_reviewed(conn,review,['fcf_simple'],companies={'TEST':{'industry':{'id':'forestry'}}},include_comparative=True)
    assert calls[:2]==['2022-12-31','2021-12-31'] and dump(conn)==before;conn.close()


@pytest.mark.parametrize('source',[{}, {'explicit_zero':True}],indirect=True)
def test_coverage_accounts_for_every_source_position_without_promoting_components(source):
    pdf,bundle,_=source;before=deepcopy(bundle)
    report=cash_import.mapping_coverage(bundle)
    assert bundle==before and report['source_rows']==11 and report['source_positions']==22
    assert sum(report['cell_states'].values())==22
    explicit_zero=report['missing_positions']==0
    assert report['canonical_candidates']==(14 if explicit_zero else 13)
    assert report['numeric_positions']==(22 if explicit_zero else 21)
    assert report['cell_states']['component']==4
    assert report['cell_states']['structural_unmapped']==2 and report['cell_states']['unmapped']==2
    assert report['numeric_positions_with_canonical_candidate_percent']==('63.64' if explicit_zero else '61.90')
    assert not report['financial_audit_complete'] and not report['stage4_complete']
    assert sum(sum(s['cell_states'].values()) for s in report['sections'])==22
    assert all(len(r['cell_states'])==2 for r in report['rows'])


def test_coverage_rejects_an_exact_numeric_position_lost_from_proposals(source):
    _,bundle,_=source;bundle=deepcopy(bundle)
    revise(bundle,'mapping',lambda r:r['candidate_facts'].pop())
    with pytest.raises(ValueError,match='потерян'):cash_import.mapping_coverage(bundle)


@pytest.mark.parametrize('source',[{}, {'all_unmapped':True}],indirect=True)
def test_audit_cli_validates_pdf_and_reports_coverage_without_opening_sqlite(source,tmp_path,monkeypatch):
    from types import SimpleNamespace
    from agent.tools import import_ifrs_cash_mapping as cli
    pdf,bundle,root=source;binary=b'synthetic PDF bytes';pdf_path=tmp_path/'source.pdf';pdf_path.write_bytes(binary)
    digest=hashlib.sha256(binary).hexdigest();pdf=replace(pdf,sha256=digest)
    manifest=tmp_path/'manifest.json';manifest.write_text(json.dumps({'documents':[{
        'ticker':'TEST','expected_year':2022,'pdf_sha256':digest,'source_page':'https://example.test/ir',
        'source_url':bundle['source_url'],'discovery_hint':'Отчётность 2022'}]}))
    # CLI проверяет SHA256 и титул; реальное воспроизведение bundle отдельно покрыто выше.
    company={'ticker':'TEST','legal_name':'Тест','ir_pages':[{'url':'https://example.test/ir','allowed_hosts':['example.test']} ]}
    original_load=cli.config.load
    monkeypatch.setattr(cli.config,'load',lambda name:{'companies':[company]} if name=='watchlist' else original_load(name))
    monkeypatch.setattr(cli,'MANIFEST',manifest);monkeypatch.setattr(cli,'read_pdf',lambda *a,**k:pdf)
    monkeypatch.setattr(cli,'classify_document',lambda *a,**k:SimpleNamespace(doc_type='ifrs',standard='IFRS',period_type='FY',period_end='2022-12-31',needs_review=False,basis='pdf_first_page'))
    monkeypatch.setattr(cli,'load_bundle',lambda *a,**k:bundle)
    verified=replay_bundle(source[0],bundle,allow_empty_candidates=True)
    monkeypatch.setattr(cli,'replay_bundle',lambda *a,**k:verified)
    def no_database(*a,**k):raise AssertionError('Audit must not open SQLite')
    monkeypatch.setattr(cli.sqlite3,'connect',no_database);monkeypatch.setattr(cli.db,'init_db',no_database)
    out=tmp_path/'audit.json'
    args=['--ticker','TEST','--year','2022','--source',str(root),'--pdf',str(pdf_path),'--audit-only','--output',str(out)]
    assert cli.main(args)==0
    report=json.loads(out.read_text());assert report['ok'] and report['audit_only'] and report['pdf_revalidated']
    assert report['coverage']['canonical_candidates']==len(verified.facts) and report['model_requests']==0
    assert 'import_result' not in report and 'database_sha256' not in report
    with pytest.raises(SystemExit):cli.main(args+['--db',str(tmp_path/'forbidden.db')])
    assert not (tmp_path/'forbidden.db').exists()


@pytest.mark.parametrize('source',[{'all_unmapped':True}],indirect=True)
def test_zero_candidate_inventory_can_be_audited_but_not_imported(source,tmp_path):
    pdf,bundle,root=source
    assert replay_bundle(pdf,bundle,allow_empty_candidates=True).facts==()
    report=cash_import.mapping_coverage(bundle)
    assert report['canonical_candidates']==0 and report['numeric_positions_with_canonical_candidate_percent']=='0.00'
    assert report['source_positions']==22 and report['missing_positions']==1
    assert report['cell_states']=={'unmapped':19,'structural_unmapped':2,'source_missing':1}
    with pytest.raises(ValueError,match='Нет точных'):
        load_bundle(root,ticker='TEST',period=PERIOD,entity_token='Тест',source_url=bundle['source_url'])
    conn=db.init_db(tmp_path/'empty.db');before=dump(conn)
    with pytest.raises(ValueError,match='Нет точных'):
        with conn:save(conn,pdf,bundle)
    assert dump(conn)==before;conn.close()

"""General monetary OCR equity binding, immutable source replay and separate visual admission."""
import json
import hashlib
import re
from dataclasses import asdict, replace

import pytest

from agent import db
from agent.extract import equity_coverage as scope
from agent.tools.extract_ifrs import CachedOnlyProvider
from agent.extract.ocr_review import reference_sha256
from agent.extract.ocr_source_review import apply_ocr_source_review
from agent.extract.pipeline import extract_pdf
from agent.extract.store import store_extraction
from tests.test_equity_scope import pdf, Provider, PERIOD, ITEMS, payload

SOURCE_BYTES = b'%PDF-synthetic-equity-ocr'

def scanned():
    source = pdf();page = source.pages[1]
    raw = '\n'.join(re.sub(r' {2,}', '      ', s).strip() for s in page.text.splitlines())
    layout = '\n'.join(' '*13+s if s else '' for s in page.text.splitlines())
    processing = {'ocr_requested':True,'ocr':{'version':5,'dpi':400,'languages':'rus+eng','psm':6,'max_pages':200}}
    return replace(source, sha256=hashlib.sha256(SOURCE_BYTES).hexdigest(),
                   pages=(source.pages[0], replace(page, text=raw, layout_text=layout, method='ocr')),
                   processing=processing)


def extract(source, output, provider=None, **options):
    return extract_pdf(source, provider or Provider(), ticker='TEST', entity_token='ТЕСТ', period=PERIOD,
        line_items=ITEMS, output=output, sections=('equity',), compact=True,
        source_scope_version=1, equity_scope_version=5, **options)


@pytest.fixture(scope='module')
def accepted(tmp_path_factory):
    root = tmp_path_factory.mktemp('equity_ocr_contract');provider = Provider();source = scanned()
    (root/'pdf').mkdir();(root/'pdf'/f'{source.sha256}.pdf').write_bytes(SOURCE_BYTES)
    run = extract(source, root/'extraction', provider)
    return source, run, provider, root


def test_raw_coordinates_drive_model_context_and_ocr_never_gets_auto_status(accepted):
    source,run,provider,_ = accepted
    assert len(run.facts) == 20 and not run.missing_observations
    assert all(f.from_ocr for f in run.facts) and set(run.statuses) == {'не_проверено'}
    assert all(f.unit == 'млн руб.' and f.unit_evidence.page == 2 for f in run.facts)
    for request,_ in provider.requests:
        for observation in request['requested_observations']:
            bound = observation['equity_source_binding'];cell = bound['ocr_cell']
            line = source.pages[1].text.splitlines()[cell['line']-1]
            selected = observation['equity_column_context']['text'].split('<SELECTED_COLUMN> ')[1].split(' </SELECTED_COLUMN>')[0]
            assert selected == line[cell['raw_start']:cell['raw_end']]
            assert cell['raw_start'] != cell['layout_left']
    scope.verify_saved_run(asdict(run));scope.verify_saved_run(payload(run),source)


def test_immutable_ocr_contract_replays_cache_without_provider_calls(accepted, tmp_path):
    source,run,_,root = accepted
    replay = extract(source, tmp_path/'cached', CachedOnlyProvider(), reuse_from=(root,), cached_only=True)
    assert replay.facts == run.facts and replay.statuses == run.statuses
    assert all(b.get('reused_from') for b in replay.batches)
    assert [(b['request_sha256'],b['contract_sha256'],b['response_sha256']) for b in replay.batches] == [
        (b['request_sha256'],b['contract_sha256'],b['response_sha256']) for b in run.batches]


@pytest.mark.parametrize('change', ['span','token_indices','layout','raw','owner','recognition',
    'unit_quote','unit_scale','missing_pages','missing_descriptor','missing_contract','page_hash'])
def test_saved_geometry_cannot_be_changed_even_with_recomputed_envelope_hashes(accepted, change):
    _,run,_,_ = accepted;data = payload(run);ledger = data['text_processing']['equity_source_scope']
    row = ledger['tables'][0]['rows'][0];cell = next(iter(row['ocr_cells'].values()))
    if change == 'span':cell['raw_start'] += 1
    if change == 'token_indices':cell['token_indices'] = [0]
    if change == 'layout':ledger['ocr_source_pages'][0]['layout_text'] += ' '
    if change == 'raw':ledger['ocr_source_pages'][0]['text'] += ' '
    if change == 'owner':ledger['tables'][0]['columns'][-1]['owner'] = 'parent'
    if change == 'recognition':data['facts'][0]['from_ocr'] = False
    if change == 'unit_quote':ledger['unit_headers'][0]['quote'] = '(in thousands of Russian rubles)'
    if change == 'unit_scale':ledger['unit_headers'][0]['units'] = ['тыс. руб.']
    if change == 'missing_pages':del ledger['ocr_source_pages']
    if change == 'missing_descriptor':del ledger['raw_ocr_snapshot']
    if change == 'missing_contract':del ledger['ocr_cell_address_contract']
    if change == 'page_hash':ledger['source_pages'][0]['layout_text_sha256'] = 'f'*64
    ledger['sha256'] = scope._digest({k:v for k,v in ledger.items() if k != 'sha256'})
    for batch in data['batches']:batch['equity_scope_sha256'] = ledger['sha256']
    with pytest.raises(ValueError):scope.verify_saved_run(data)


@pytest.mark.parametrize('change',['owner','sign','caption','year','unit','unit_page'])
def test_model_fact_cannot_substitute_neighbor_sign_definition_year_or_scale(accepted, change):
    _,run,_,_ = accepted;fact = next(f for f in run.facts if f.item_id == 'eq_closing_parent' and f.end.year == 2024)
    if change == 'owner':fact = replace(fact, raw_value='20')
    if change == 'sign':fact = replace(fact, raw_value='(80)')
    if change == 'caption':fact = replace(fact, original_name='Total equity')
    if change == 'year':fact = replace(fact, column_header='2023')
    if change == 'unit':fact = replace(fact, unit='тыс. руб.')
    if change == 'unit_page':fact = replace(fact, unit_evidence=replace(fact.unit_evidence, page=1))
    with pytest.raises(ValueError):scope.verify_facts([fact],run.text_processing['equity_source_scope'],PERIOD)


@pytest.mark.parametrize('problem',['missing','unsupported','conflicting','reviewed_punctuation'])
def test_unsupported_ambiguous_or_repaired_source_stops_before_model(tmp_path,problem):
    source = scanned();page = source.pages[1];raw,layout = page.text,page.layout_text
    if problem == 'missing':
        raw = raw.replace('(in millions of Russian rubles)','');layout = layout.replace('(in millions of Russian rubles)','')
    if problem == 'unsupported':
        raw = raw.replace('millions','billions');layout = layout.replace('millions','billions')
    if problem == 'conflicting':
        raw = raw.replace('(in millions of Russian rubles)','(in millions of Russian rubles)\n(in thousands of Russian rubles)')
        layout = layout.replace('(in millions of Russian rubles)','(in millions of Russian rubles)\n(in thousands of Russian rubles)')
    if problem == 'reviewed_punctuation':source = replace(source, processing={**source.processing,'visual_ocr_punctuation':{}})
    source = replace(source, pages=(source.pages[0], replace(page, text=raw, layout_text=layout)))
    provider = Provider()
    with pytest.raises(ValueError):extract(source,tmp_path/'out',provider)
    assert not provider.requests


def test_original_layout_change_invalidates_financial_run(accepted):
    source,run,_,_ = accepted;page = source.pages[1]
    source = replace(source, pages=(source.pages[0],replace(page,layout_text=page.layout_text+' ')))
    with pytest.raises(ValueError):scope.verify_saved_run(payload(run),source)


def test_raw_grouped_amount_cannot_silently_collapse_source_spaces(tmp_path):
    source = scanned();page = source.pages[1]
    source = replace(source,pages=(source.pages[0],replace(page,
        text=page.text.replace('(100)','(1 00)'),layout_text=page.layout_text.replace('(100)','(1 00)'))))
    # Invalid grouping stays unresolved rather than being repaired to an expected total.
    report = scope.audit(source,PERIOD,ITEMS,version=5)
    assert all(r['source_state']=='unresolved' for r in report['observations']
               if r['item_id'] in ('eq_profit_total','eq_comprehensive_total') and r['column_header']=='2024')


def test_selected_ocr_raw_spelling_cannot_remove_thousands_spaces(accepted):
    source,run,_,_=accepted;page=source.pages[1]
    source=replace(source,pages=(source.pages[0],replace(page,
        text=page.text.replace('(100)','(1 000)'),layout_text=page.layout_text.replace('(100)','(1 000)'))))
    fact=next(f for f in run.facts if f.item_id=='eq_profit_total' and f.end.year==2024)
    line=source.pages[1].text.splitlines()[fact.evidence.start_line-1]
    fact=replace(fact,raw_value='(1 000)',evidence=replace(fact.evidence,quote=line))
    ledger=scope.inventory(source,version=5);scope.verify_facts([fact],ledger,PERIOD)
    with pytest.raises(ValueError):scope.verify_facts([replace(fact,raw_value='(1000)')],ledger,PERIOD)


@pytest.mark.parametrize('mode',['reference','prepare','no_ocr'])
def test_history_snapshot_mode_rejects_incompatible_source_modes(tmp_path,mode):
    from agent.tools import extract_ifrs_history as tool
    extra={'reference':['--reference-mode'],'prepare':['--prepare-text-only'],'no_ocr':['--no-ocr']}[mode]
    with pytest.raises(SystemExit):tool.main(['--ticker','SGZH','--year','2025','--db',str(tmp_path/'db'),
        '--output',str(tmp_path/'out'),'--ocr-archive',str(tmp_path/'ocr'),*extra])


@pytest.mark.parametrize('layout',['flat','nested','duplicate'])
def test_history_reuses_pinned_ocr_without_new_recognition(monkeypatch,tmp_path,layout):
    from agent.tools import extract_ifrs_history as tool
    from agent.extract import rollforward_ocr
    from agent.extract.pdf_text import PDFText,Page
    entry=next(r for r in json.loads(tool.MANIFEST.read_text())['documents'] if r['ticker']=='SGZH' and r['expected_year']==2025)
    sha=hashlib.sha256(SOURCE_BYTES).hexdigest();entry={**entry,'pdf_sha256':sha}
    manifest=tmp_path/'manifest.json';manifest.write_text(json.dumps({'documents':[entry]}));monkeypatch.setattr(tool,'MANIFEST',manifest)
    archive=tmp_path/'archive';pdf_folder=archive/('pdf' if layout=='flat' else 'reports/anonymous/pdf');pdf_folder.mkdir(parents=True);(pdf_folder/f'{sha}.pdf').write_bytes(SOURCE_BYTES)
    if layout=='duplicate':
        (archive/'other').mkdir();(archive/'other'/f'{sha}.pdf').write_bytes(SOURCE_BYTES)
    source=PDFText(sha,(Page(1,'ПАО СЕГЕЖА. Консолидированная финансовая отчетность по МСФО за 2025 год. В миллионах российских рублей',
        'ocr'),),(),scanned().processing)
    calls=[]
    def read(*args,**kwargs):
        assert kwargs['use_ocr'] is False
        calls.append('native_read');return source
    monkeypatch.setattr(tool,'read_pdf',read)
    monkeypatch.setattr(tool,'download_pdf',lambda *a:pytest.fail('No network for archived source'))
    monkeypatch.setattr(rollforward_ocr,'from_archive',lambda original,path:source)
    def extracted(args,*,prepared_pdf):
        assert prepared_pdf is source and args[args.index('--max-ocr-pages')+1]=='200'
        assert args[args.index('--equity-scope-version')+1]=='5'
        folder=tmp_path/'out/extraction';folder.mkdir();(folder/'extraction_check.json').write_text(json.dumps({'facts':[],'statuses':[]}));return 0
    monkeypatch.setattr(tool,'extract_main',extracted)
    result=tool.main(['--ticker','SGZH','--year','2025','--db',str(tmp_path/'db'),'--output',str(tmp_path/'out'),
        '--archive',str(archive),'--ocr-archive',str(archive),'--sections','equity','--item','eq_closing_total',
        '--source-scope-version','1','--equity-scope-version','5'])
    if layout=='duplicate':
        assert result==1 and calls==[] and not (tmp_path/'db').exists()
        return
    assert result==0
    assert calls==['native_read']
    assert json.loads((tmp_path/'out/history_extraction_check.json').read_text())['original_ocr_reused']['raw_ocr_only']


def reviewed_database(accepted, tmp_path):
    source,run,_,_ = accepted;conn = db.init_db(tmp_path/'source.db');url = 'https://example.test/equity.pdf'
    with conn:store_extraction(conn,run,ticker='TEST',name='Тест',source_url=url,period=PERIOD,local_path='equity.pdf')
    rows = []
    for fact in payload(run)['facts']:
        row = {k:fact[k] for k in ('item_id','statement','start','end','original_name','raw_value','column_header','cash_flow_section')}
        row.update(value=fact['value'],normalized_value=fact['normalized'],status='не_проверено',
            evidence={k:fact['evidence'][k] for k in ('page','start_line','end_line')},
            unit_evidence={k:fact['unit_evidence'][k] for k in ('page','start_line','end_line')})
        rows.append(row)
    reference = {'pdf_sha256':source.sha256,'source_url':url,'unit':'млн руб.','rows':rows}
    review = {'version':5,'ticker':'TEST','reviewer':'Synthetic source review','reason':'Synthetic expected owner cells',
        'pdf_sha256':source.sha256,'reference_sha256':reference_sha256(reference),'reviewed_pages':[1,2],
        'visual_review_confirmed':True,'standard':'IFRS','scope':'group',
        'selected_observations':[{k:r[k] for k in ('item_id','statement','start','end')} for r in rows]}
    return conn,source,reference,review


def test_separate_visual_admission_preserves_source_values_and_is_idempotent(accepted,tmp_path):
    conn,source,reference,review = reviewed_database(accepted,tmp_path)
    query = 'SELECT value,value_norm,unit,location FROM source_values ORDER BY id'
    before = [tuple(r) for r in conn.execute(query)]
    with conn:decision = apply_ocr_source_review(conn,source,reference,review)
    assert len(decision['changes']) == 20 and not decision['comparability_approved']
    assert {r[0] for r in conn.execute('SELECT check_status FROM source_values')} == {'проверено_вручную'}
    assert before == [tuple(r) for r in conn.execute(query)]
    snapshot = '\n'.join(conn.iterdump())
    with conn:assert apply_ocr_source_review(conn,source,reference,review) == decision
    assert snapshot == '\n'.join(conn.iterdump());conn.close()


def test_sql_auto_status_cannot_replace_separate_ocr_source_admission(accepted,tmp_path):
    from agent.extract.restatements import original_status
    conn,_,_,_=reviewed_database(accepted,tmp_path)
    with conn:conn.execute("UPDATE source_values SET check_status='проверено_авто'")
    cache={}
    assert {original_status(conn,row,verification_cache=cache) for row in conn.execute('SELECT * FROM source_values')}=={'не_проверено'}
    conn.close()


@pytest.mark.parametrize('problem',['confirmation','reference_value','source_layout'])
def test_bad_visual_review_rolls_back_without_any_status_promotion(accepted,tmp_path,problem):
    conn,source,reference,review = reviewed_database(accepted,tmp_path)
    if problem == 'confirmation':review['visual_review_confirmed'] = False
    if problem == 'reference_value':
        reference['rows'][0]['value'] = '999';review['reference_sha256'] = reference_sha256(reference)
    if problem == 'source_layout':
        page = source.pages[1];source = replace(source,pages=(source.pages[0],replace(page,layout_text=page.layout_text+' ')))
    before = '\n'.join(conn.iterdump())
    with pytest.raises(ValueError):
        with conn:apply_ocr_source_review(conn,source,reference,review)
    assert before == '\n'.join(conn.iterdump());conn.close()

"""Отчёт по синтетическому незнакомому PDF; никаких схем компаний."""

import json
from decimal import Decimal

import pytest

from agent import config
from agent.report.full_report import build_report, render_html
from tests.test_extraction_schema import PERIOD
from tests.test_native_source_review import general_setup


@pytest.fixture
def source(tmp_path, monkeypatch):
    conn, pdf, _, _ = general_setup(tmp_path)
    original = config.load
    monkeypatch.setattr(config, 'load', lambda name: {'companies': [
        {'ticker': 'TEST', 'name': 'Тест', 'industry': {'id': 'retail', 'confirmed': True}}]}
        if name == 'watchlist' else original(name))
    yield conn, pdf
    conn.close()


def test_report_distinguishes_preliminary_and_missing_without_writes(source):
    conn, pdf = source
    before = '\n'.join(conn.iterdump())
    report = build_report(conn, pdf, ticker='TEST', period=PERIOD,
                          metric_ids=['fcf_simple', 'current_ratio'])
    fcf, ratio = report['metrics']
    assert fcf['state'] == 'preliminary'
    assert fcf['calculation']['value'] == Decimal('50000000')
    assert fcf['verified_calculation']['value'] is None
    assert len(fcf['unchecked_source_ids']) == 3
    assert ratio['state'] == 'insufficient' and ratio['calculation']['value'] is None
    assert all(row['stored_status'] == 'не_проверено' for row in report['sources'])
    assert before == '\n'.join(conn.iterdump())
    html = render_html(report, pdf_href='pdf/source.pdf')
    assert '50,00 млн руб.' in html and 'PDF, стр. 1' in html and 'Предварительно' in html
    report['company'] = '<script>alert(1)</script>'
    assert '<script>' not in render_html(report, pdf_href='pdf/source.pdf')


def test_report_rechecks_and_displays_only_the_selected_balance_column_qualifier(tmp_path,monkeypatch):
    from agent import db
    from agent.extract.llm import Completion
    from agent.extract.pipeline import extract_pdf
    from agent.extract.store import store_extraction
    from tests.test_balance_coverage import staggered_inputs
    pdf,items,response=staggered_inputs()
    class Provider:
        def extract(self,*args):return Completion(json.dumps(response,ensure_ascii=False),'synthetic',0)
    run=extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
                    output=tmp_path/'extraction',sections=('balance',),compact=True)
    conn=db.init_db(tmp_path/'source.db')
    with conn:store_extraction(conn,run,ticker='TEST',name='Тест',source_url='https://example.test/general.pdf',
                               period=PERIOD,local_path='synthetic')
    original=config.load
    monkeypatch.setattr(config,'load',lambda name:{'companies':[
        {'ticker':'TEST','name':'Тест','industry':{'id':'retail','confirmed':True}}]}
        if name=='watchlist' else original(name))
    before='\n'.join(conn.iterdump())
    report=build_report(conn,pdf,ticker='TEST',period=PERIOD,metric_ids=['current_ratio'])
    assert not report['comparability_approved'] and not report['financial_audit_complete']
    for source in report['sources']:
        assert source['column_date']==str(source['end'])
        assert bool(source['column_qualifiers'])==(str(source['end'])=='2025-12-31')
    html=render_html(report,pdf_href='pdf/source.pdf')
    assert 'Пометка колонки: (пересмотрено)*' in html and 'Сопоставимость требует отдельной проверки' in html
    assert before=='\n'.join(conn.iterdump())
    conn.close()


def test_report_displays_maturity_section_with_source_address(tmp_path,monkeypatch):
    from agent import db
    from agent.extract.llm import Completion
    from agent.extract.pipeline import extract_pdf
    from agent.extract.store import store_extraction
    from tests.test_balance_sections import inputs
    pdf,items,response=inputs()
    class Provider:
        def extract(self,*args):return Completion(json.dumps(response,ensure_ascii=False),'synthetic',0)
    run=extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
                    output=tmp_path/'extraction',sections=('balance',),compact=True)
    conn=db.init_db(tmp_path/'source.db')
    with conn:store_extraction(conn,run,ticker='TEST',name='Тест',source_url='https://example.test/general.pdf',
                               period=PERIOD,local_path='synthetic')
    original=config.load
    monkeypatch.setattr(config,'load',lambda name:{'companies':[
        {'ticker':'TEST','name':'Тест','industry':{'id':'retail','confirmed':True}}]}
        if name=='watchlist' else original(name))
    before='\n'.join(conn.iterdump())
    report=build_report(conn,pdf,ticker='TEST',period=PERIOD,metric_ids=['net_debt_incl_leases'])
    for source in report['sources']:
        assert source['balance_section']==items[source['item_id']]['balance_binding']['section']
        assert source['section_evidence']['page']==source['page']
    html=render_html(report,pdf_href='pdf/source.pdf')
    assert 'Раздел баланса: Долгосрочные обязательства' in html and 'Раздел баланса: Краткосрочные обязательства' in html
    assert report['metrics'][0]['state']=='insufficient' and not report['financial_audit_complete']
    assert before=='\n'.join(conn.iterdump())
    conn.close()


def test_report_rejects_modified_source_amount_and_keeps_dispute_blocked(source):
    conn, pdf = source
    conn.execute("UPDATE source_values SET check_status='расхождение' WHERE item_id='capex_ppe'")
    report = build_report(conn, pdf, ticker='TEST', period=PERIOD, metric_ids=['fcf_simple'])
    assert report['metrics'][0]['state'] == 'insufficient'
    assert report['metrics'][0]['calculation']['value'] is None
    conn.execute("UPDATE source_values SET value='-41',value_norm='41000000' WHERE item_id='capex_ppe'")
    with pytest.raises(ValueError, match='не совпадает с .*протоколом'):
        build_report(conn, pdf, ticker='TEST', period=PERIOD, metric_ids=['fcf_simple'])


def test_unreviewed_ocr_is_not_used_for_preview(source, monkeypatch):
    conn, pdf = source
    import agent.report.full_report as module
    original = module.load_document
    def ocr(*args):
        document, evidence = original(*args)
        return document, [(fact, {**proof, 'citation_rechecked_from_pdf': False})
                          for fact, proof in evidence]
    monkeypatch.setattr(module, 'load_document', ocr)
    report = build_report(conn, pdf, ticker='TEST', period=PERIOD, metric_ids=['fcf_simple'])
    assert report['metrics'][0]['state'] == 'insufficient'


def test_report_displays_explicit_manual_source_review(source):
    from agent.extract.ocr_source_review import apply_native_source_review
    # Тот же синтетический источник, но с оформленным решением о точности трёх сумм.
    from agent.extract.ocr_review import reference_sha256
    conn,pdf=source
    run=json.loads(conn.execute("SELECT value FROM meta WHERE key LIKE 'ifrs_extraction:%'").fetchone()[0])
    rows=[]
    for fact in run['facts']:
        rows.append({**{k:fact[k] for k in ('item_id','statement','start','end','cash_flow_section','original_name',
                                          'raw_value','column_header','value')},
                     'normalized_value':fact['normalized'],'status':'не_проверено',
                     **{field:{k:fact[field][k] for k in ('page','start_line','end_line')}
                        for field in ('evidence','unit_evidence')}})
    reference={'pdf_sha256':pdf.sha256,'source_url':'https://example.test/general.pdf','unit':'млн руб.','rows':rows}
    decision={'version':4,'ticker':'TEST','reviewer':'Независимый тест','reason':'Только точность исходных сумм',
              'pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(reference),'reviewed_pages':[1],
              'source_context_reviewed':True,'standard':'IFRS','scope':'group',
              'selected_observations':[{k:r[k] for k in ('item_id','statement','start','end')} for r in rows]}
    with conn:apply_native_source_review(conn,pdf,reference,decision)
    report=build_report(conn,pdf,ticker='TEST',period=PERIOD,metric_ids=['fcf_simple'])
    assert report['metrics'][0]['state']=='verified'
    assert report['source_reviews'][0]['reviewer']=='Независимый тест'
    assert 'сверена вручную' in render_html(report,pdf_href='pdf/source.pdf')


def test_cli_continues_other_form_after_failure(source, tmp_path, monkeypatch):
    from agent.tools import analyze_ifrs as tool
    conn, pdf = source
    input_pdf = tmp_path / 'input.pdf'
    input_pdf.write_bytes(b'synthetic PDF')
    output = tmp_path / 'report'
    original = config.load
    company = {'ticker': 'TEST', 'name': 'Тест', 'ir_pages': [{'allowed_hosts': ['example.test']}],
               'industry': {'id': 'retail', 'confirmed': True}}
    monkeypatch.setattr(config, 'load', lambda name: {'companies': [company]}
                        if name == 'watchlist' else original(name))
    called = []
    def extract(argv,*,prepared_pdf=None):
        assert prepared_pdf is pdf
        sections = argv[argv.index('--sections') + 1]
        called.append(sections)
        if sections == 'balance':
            raise RuntimeError('нет ответа по балансу')
        folder = tool.Path(argv[argv.index('--output') + 1])
        folder.mkdir()
        (folder / 'extraction_check.json').write_text(json.dumps({'facts': [1, 2, 3]}))
        target = tool.sqlite3.connect(argv[argv.index('--db') + 1])
        conn.backup(target)
        target.close()
        return 0
    monkeypatch.setattr(tool, 'extract', extract)
    reads=[]
    def read(*args,**kwargs):
        reads.append(kwargs)
        return pdf
    monkeypatch.setattr(tool,'read_pdf',read)
    result = tool.main([str(input_pdf), '--ticker', 'TEST', '--year', '2026', '--period', 'H1',
                        '--source-url', 'https://example.test/source.pdf', '--output', str(output),
                        '--metric', 'fcf_simple', '--no-ocr'])
    assert result == 1 and called == ['balance', 'income', 'segments']
    assert len(reads)==1
    assert json.loads((output / 'report.json').read_text())['metrics'][0]['state'] == 'preliminary'
    assert 'нет ответа по балансу' in (output / 'report.html').read_text()
    assert not json.loads((output / 'run.json').read_text())['ok']

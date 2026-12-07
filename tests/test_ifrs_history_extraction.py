"""Годовая диагностика не отправляет изменённый источник в API и не объявляет историю принятой."""

import json
from types import SimpleNamespace

import pytest

from agent import config, db
from agent.extract.pdf_text import PDFText, Page
from agent.tools import extract_ifrs_history as tool


def command(tmp_path):
    return ['--ticker','SGZH','--year','2025','--db',str(tmp_path/'check.db'),'--output',str(tmp_path/'out')]


def balance_facts():
    return [{'item_id':item,'end':f'{year}-12-31'} for item in tool.BALANCE_ITEMS for year in (2025,2024)]


def test_history_extraction_refuses_main_database(tmp_path):
    args=command(tmp_path);args[args.index('--db')+1]=str(db.DB_PATH)
    with pytest.raises(SystemExit):tool.main(args)


def test_changed_history_pdf_stops_before_parsing_or_model(monkeypatch,tmp_path):
    monkeypatch.setattr(tool,'download_pdf',lambda *args:SimpleNamespace(sha256='f'*64,path='different.pdf'))
    def no_call(*args,**kwargs):raise AssertionError('Не обрабатывать изменённый источник')
    monkeypatch.setattr(tool,'read_pdf',no_call);monkeypatch.setattr(tool,'extract_main',no_call)
    assert tool.main(command(tmp_path))==1
    report=json.loads((tmp_path/'out/history_extraction_check.json').read_text())
    assert 'Версия' in report['error'] and not (tmp_path/'check.db').exists()


@pytest.mark.parametrize('request_error',[False,True])
def test_network_errors_leave_protocol_without_http_details(monkeypatch,tmp_path,request_error):
    from requests import RequestException
    def unavailable(*args):
        if request_error:raise RequestException('private signed query must not appear')
        raise RuntimeError('Не удалось получить официальный PDF за 3 попытки')
    monkeypatch.setattr(tool,'download_pdf',unavailable)
    assert tool.main(command(tmp_path))==1
    report=json.loads((tmp_path/'out/history_extraction_check.json').read_text())
    assert not report['ok'] and 'private' not in report['error']
    assert not (tmp_path/'check.db').exists()


@pytest.mark.parametrize('intact',[True,False])
def test_archive_uses_exact_pinned_pdf_without_network(monkeypatch,tmp_path,intact):
    import hashlib
    entry=next(row for row in json.loads(tool.MANIFEST.read_text())['documents'] if row['ticker']=='SGZH' and row['expected_year']==2025)
    raw=b'%PDF-archived';sha=hashlib.sha256(raw).hexdigest();entry={**entry,'pdf_sha256':sha}
    manifest=tmp_path/'sources.json';manifest.write_text(json.dumps({'documents':[entry]}));monkeypatch.setattr(tool,'MANIFEST',manifest)
    archive=tmp_path/'archive';(archive/'pdf').mkdir(parents=True);(archive/'pdf'/f'{sha}.pdf').write_bytes(raw if intact else b'%PDF-modified')
    def no_network(*args):raise AssertionError('Архивная проверка не скачивает PDF')
    monkeypatch.setattr(tool,'download_pdf',no_network)
    monkeypatch.setattr(tool,'read_pdf',lambda *args,**kwargs:PDFText(sha,(Page(1,
        'ПАО СЕГЕЖА. Консолидированная финансовая отчетность по МСФО за 2025 год. В миллионах российских рублей'),)))
    def extracted(args,*,prepared_pdf):
        folder=tmp_path/'out/extraction';folder.mkdir();(folder/'extraction_check.json').write_text(json.dumps({'facts':balance_facts(),'statuses':[]}));return 0
    monkeypatch.setattr(tool,'extract_main',extracted)
    assert tool.main(command(tmp_path)+['--archive',str(archive)])==(0 if intact else 1)
    report=json.loads((tmp_path/'out/history_extraction_check.json').read_text())
    if intact:assert report['pdf_origin']=='verified_archive' and (tmp_path/'out/pdf'/f'{sha}.pdf').read_bytes()==raw
    else:assert 'SHA256' in report['error']


@pytest.mark.parametrize('year,complete',[(2024,True),(2025,True),(2025,False)])
def test_year_confirmed_before_model_and_success_is_not_history_acceptance(monkeypatch,tmp_path,year,complete):
    entry=next(row for row in json.loads(tool.MANIFEST.read_text())['documents'] if row['ticker']=='SGZH' and row['expected_year']==2025)
    company=next(c for c in config.load('watchlist')['companies'] if c['ticker']=='SGZH')
    text=(f"ПАО {company['document_identity_token']}. Консолидированная финансовая отчетность по МСФО за {year} год.\n"
          'В миллионах российских рублей')
    monkeypatch.setattr(tool,'download_pdf',lambda *args:SimpleNamespace(sha256=entry['pdf_sha256'],path='source.pdf'))
    monkeypatch.setattr(tool,'read_pdf',lambda *args,**kwargs:PDFText(entry['pdf_sha256'],(Page(1,text),)))
    calls=[]
    def extract(args,*,prepared_pdf):
        calls.append(args);folder=tmp_path/'out/extraction';folder.mkdir()
        (folder/'extraction_check.json').write_text(json.dumps({'facts':balance_facts() if complete else balance_facts()[:1],'statuses':['проверено_авто']}))
        return 0
    monkeypatch.setattr(tool,'extract_main',extract)
    assert tool.main(command(tmp_path))==(0 if year==2025 and complete else 1)
    assert bool(calls)==(year==2025)
    report=json.loads((tmp_path/'out/history_extraction_check.json').read_text())
    assert not report['financial_history_validated'] and not report['independent_reference_verified']
    assert not report['comparability_approved'] and report['messages_sent']==0
    if year==2025 and not complete:assert len(report['missing_balance_observations'])==13


def test_preparing_all_text_does_not_call_provider_or_accept_financial_values(monkeypatch,tmp_path):
 entry=next(row for row in json.loads(tool.MANIFEST.read_text())['documents'] if row['ticker']=='SGZH' and row['expected_year']==2025)
 text='ПАО СЕГЕЖА ГРУПП. Консолидированная финансовая отчетность по МСФО за 2025 год. В миллионах российских рублей'
 monkeypatch.setattr(tool,'download_pdf',lambda *a:SimpleNamespace(sha256=entry['pdf_sha256'],path='source.pdf'))
 monkeypatch.setattr(tool,'read_pdf',lambda *a,**kw:PDFText(entry['pdf_sha256'],(Page(1,text),)))
 def no_model(*a):raise AssertionError('Подготовка не вызывает модель')
 monkeypatch.setattr(tool,'extract_main',no_model)
 assert tool.main(command(tmp_path)+['--prepare-text-only'])==0
 report=json.loads((tmp_path/'out/history_extraction_check.json').read_text())
 assert report['text_preparation_ok'] and not report['ok'] and not report['financial_values_verified']
 assert report['provider_requests']==0 and not (tmp_path/'check.db').exists() and (tmp_path/'out/pages.json').exists()


@pytest.mark.parametrize('complete',[True,False])
def test_income_cash_profile_requires_core_figures_for_both_full_years(monkeypatch,tmp_path,complete):
 def no_reference(*a):raise AssertionError('Годовая история не требует размеченного PDF')
 monkeypatch.setattr(tool,'compile_reviewed_tables',no_reference)
 entry=next(row for row in json.loads(tool.MANIFEST.read_text())['documents'] if row['ticker']=='SGZH' and row['expected_year']==2025)
 text='ПАО СЕГЕЖА ГРУПП. Консолидированная финансовая отчетность по МСФО за 2025 год. В миллионах российских рублей'
 monkeypatch.setattr(tool,'download_pdf',lambda *a:SimpleNamespace(sha256=entry['pdf_sha256'],path='source.pdf'))
 monkeypatch.setattr(tool,'read_pdf',lambda *a,**kw:PDFText(entry['pdf_sha256'],(Page(1,text),)))
 calls=[]
 def extract(args,*,prepared_pdf):
  calls.append(args);folder=tmp_path/'out/extraction';folder.mkdir()
  facts=[{'item_id':item,'start':f'{y}-01-01','end':f'{y}-12-31'} for item in tool.CORE_FLOW_ITEMS for y in (2026 if not complete else 2025,2024)]
  (folder/'extraction_check.json').write_text(json.dumps({'facts':facts,'statuses':[]}));return 0
 monkeypatch.setattr(tool,'extract_main',extract)
 assert tool.main(command(tmp_path)+['--forms-profile','income_cash'])==(0 if complete else 1)
 call=calls[0];assert '--reference-mode' not in call and '--reviewed-tables' not in call
 assert call[call.index('--sections')+1:call.index('--metric')]==['income','cash_flow']
 assert all(item in call for item in tool.INCOME_CASH_ITEMS)
 report=json.loads((tmp_path/'out/history_extraction_check.json').read_text())
 assert report['forms_profile']=='income_cash' and not report['financial_history_validated']
 assert bool(report['missing_core_flow_observations']) is (not complete)


@pytest.mark.parametrize('profile,topic,items', [('interest_notes','interest','INTEREST_NOTE_ITEMS'),('lease_notes','leases','LEASE_NOTE_ITEMS'),('debt_notes','debt','DEBT_NOTE_ITEMS'),('ebitda_notes','segments','EBITDA_NOTE_ITEMS')])
def test_notes_profile_uses_common_items_and_reports_absence(monkeypatch,tmp_path,profile,topic,items):
 entry=next(r for r in json.loads(tool.MANIFEST.read_text())['documents'] if r['ticker']=='SGZH' and r['expected_year']==2025)
 text='ПАО СЕГЕЖА ГРУПП. Консолидированная финансовая отчетность по МСФО за 2025 год. В миллионах российских рублей'
 monkeypatch.setattr(tool,'download_pdf',lambda *a:SimpleNamespace(sha256=entry['pdf_sha256'],path='source.pdf'))
 monkeypatch.setattr(tool,'read_pdf',lambda *a,**kw:PDFText(entry['pdf_sha256'],(Page(1,text),)))
 calls=[]
 def extract(args,*,prepared_pdf):
  calls.append(args);folder=tmp_path/'out/extraction';folder.mkdir()
  (folder/'extraction_check.json').write_text(json.dumps({'facts':[{'item_id':'note_interest_borrowings'}],
    'statuses':['не_проверено'],'missing_observations':[{'item_id':'note_capitalized_interest_expense'}],
    'requested_observations_count':6,'batches':[{'source_note_regions':[{'page':2}]}]}))
  return 0
 monkeypatch.setattr(tool,'extract_main',extract)
 assert tool.main(command(tmp_path)+['--forms-profile',profile])==0
 args=calls[0];assert args[args.index('--sections')+1]==topic
 assert {args[n+1] for n,a in enumerate(args) if a=='--item'}==set(getattr(tool,items))
 assert '--reference-mode' not in args and '--reviewed-catalog' not in args
 report=json.loads((tmp_path/'out/history_extraction_check.json').read_text())
 assert report['missing_'+('ebitda' if profile=='ebitda_notes' else topic.removesuffix('s'))+'_observations']==[{'item_id':'note_capitalized_interest_expense'}]
 assert report['source_note_regions']==[{'page':2}] and not report['financial_audit_complete']


@pytest.mark.parametrize('extra',[['--reference-mode'],['--sections','debt'],['--item','revenue']])
@pytest.mark.parametrize('profile',['interest_notes','lease_notes','debt_notes','ebitda_notes'])
def test_note_profile_rejects_mixed_reference_or_custom_selection(tmp_path,extra,profile):
 with pytest.raises(SystemExit):tool.main(command(tmp_path)+['--forms-profile',profile]+extra)
 assert not (tmp_path/'out').exists()


@pytest.mark.parametrize('ocr',[True,False])
def test_general_history_shares_the_prepared_late_note_without_second_ocr(monkeypatch,tmp_path,ocr):
    entry=next(r for r in json.loads(tool.MANIFEST.read_text())['documents'] if r['ticker']=='SGZH' and r['expected_year']==2025)
    text='ПАО СЕГЕЖА ГРУПП. Консолидированная финансовая отчетность по МСФО за 2025 год. В миллионах российских рублей'
    pdf=PDFText(entry['pdf_sha256'],(Page(1,text),Page(54,'Позднее примечание об операционных расходах','ocr' if ocr else 'native')))
    reads=[];seen=[]
    monkeypatch.setattr(tool,'download_pdf',lambda *a:SimpleNamespace(sha256=entry['pdf_sha256'],path='source.pdf'))
    def read(*a,**kw):reads.append(kw);return pdf
    monkeypatch.setattr(tool,'read_pdf',read)
    def extract(args,*,prepared_pdf):
        seen.append(prepared_pdf)
        folder=tmp_path/'out/extraction';folder.mkdir()
        (folder/'extraction_check.json').write_text(json.dumps({'facts':[],'statuses':[]}))
        return 0
    monkeypatch.setattr(tool,'extract_main',extract)
    assert tool.main(command(tmp_path)+['--forms-profile','ebitda_notes','--ocr' if ocr else '--no-ocr'])==0
    assert len(reads)==1 and seen==[pdf] and seen[0] is pdf
    assert reads[0]['use_ocr'] is ocr
    if ocr:assert reads[0]['max_ocr_pages']==200

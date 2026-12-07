import json
import hashlib
from contextlib import nullcontext
import pytest
from agent.extract.pdf_text import PDFText,Page
from agent.tools import extract_ifrs as tool


def test_raw_ocr_archive_does_not_make_pipeline_output_nonempty(monkeypatch,tmp_path):
 pdf=PDFText('a'*64,(Page(1,'Original OCR transcript','ocr'),))
 monkeypatch.setattr(tool,'read_pdf',lambda *a,**kw:pdf)
 def no_reference(*a,**kw):raise AssertionError('Не применять индивидуальные OCR-правки в обычном режиме')
 monkeypatch.setattr(tool,'apply_reviewed_ocr_punctuation',no_reference)
 monkeypatch.setattr(tool.GigaChatProvider,'from_env',lambda *a,**kw:nullcontext(object()))
 called=[]
 def pipeline(*a,**kw):
  called.append(True)
  assert set(kw['line_items'])==set(tool.config.extraction_items())
  assert len(kw['line_items'])<len(tool.config.line_items())
  assert 'reference_mode' not in kw and 'reviewed_catalog' not in kw
  assert list(kw['output'].iterdir())==[]
  raise ValueError('intentional pipeline stop')
 monkeypatch.setattr(tool,'extract_pdf',pipeline)
 out=tmp_path/'out'
 assert tool.main(['scan.pdf','--ticker','MVID','--source-url',
  'https://www.mvideoeldorado.ru/fileadmin/user_upload/IFRS/IRFS_2026/pao-mvideo-msfo-6-mes-2026.pdf',
  '--year','2026','--period','H1','--db',str(tmp_path/'case.db'),'--output',str(out),'--ocr'])==1
 assert called and json.loads((out/'ocr_original_pages.json').read_text())['pages'][0]['text']=='Original OCR transcript'
 assert 'intentional pipeline stop' in json.loads((out/'extraction_check.json').read_text())['error']
 assert not (tmp_path/'case.db').exists()


@pytest.mark.parametrize('problem',[None,'sha','dpi','max_pages','recognition'])
def test_shared_prepared_text_is_bound_to_pdf_and_ocr_settings(tmp_path,monkeypatch,problem):
 raw=b'%PDF-synthetic';path=tmp_path/'source.pdf';path.write_bytes(raw)
 processing={'ocr_requested':True,'ocr':{'dpi':400,'max_pages':20}}
 if problem=='dpi':processing['ocr']['dpi']=320
 if problem=='max_pages':processing['ocr']['max_pages']=19
 if problem=='recognition':processing['ocr_requested']=False
 pdf=PDFText('e'*64 if problem=='sha' else hashlib.sha256(raw).hexdigest(),
             (Page(1,'Original OCR transcript','ocr'),),processing=processing)
 original=tool.config.load
 company={'ticker':'TEST','name':'Тест','legal_name':'Тест','ir_pages':[{'allowed_hosts':['example.test']}],
          'industry':{'id':'forestry'}}
 monkeypatch.setattr(tool.config,'load',lambda name:{'companies':[company]} if name=='watchlist' else original(name))
 monkeypatch.setattr(tool,'read_pdf',lambda *a,**kw:pytest.fail('Повторное OCR общего текста'))
 monkeypatch.setattr(tool.GigaChatProvider,'from_env',lambda *a,**kw:nullcontext(object()))
 called=[]
 def pipeline(text,*a,**kw):
  called.append(text)
  raise ValueError('intentional pipeline stop')
 monkeypatch.setattr(tool,'extract_pdf',pipeline)
 out=tmp_path/'out'
 assert tool.main([str(path),'--ticker','TEST','--source-url','https://example.test/annual.pdf',
  '--year','2026','--period','H1','--db',str(tmp_path/'case.db'),'--output',str(out),
  '--ocr','--ocr-dpi','400'],prepared_pdf=pdf)==1
 assert called==([pdf] if problem is None else [])
 protocol=json.loads((out/'extraction_check.json').read_text())
 assert ('intentional pipeline stop' if problem is None else 'Подготовленный текст не соответствует') in protocol['error']


def test_failed_pipeline_summary_keeps_attempts_without_claiming_no_model_calls(monkeypatch,tmp_path):
    pdf=PDFText('a'*64,(Page(1,'Original OCR transcript','ocr'),))
    monkeypatch.setattr(tool,'read_pdf',lambda *a,**kw:pdf)
    monkeypatch.setattr(tool.GigaChatProvider,'from_env',lambda *a,**kw:nullcontext(object()))
    records=[{'batch':1,'attempt':1,'accepted':False,'model':'synthetic','tokens':100,
              'error':'Подпись сокращена','rejected_observations':[{'item_id':'d_and_a'}]},
             {'batch':2,'attempt':1,'accepted':True,'reused_from':'existing-response.json'}]
    def fail(*a,**kw):
        (kw['output']/'attempts.json').write_text(json.dumps(records))
        raise ValueError('No accepted source facts')
    monkeypatch.setattr(tool,'extract_pdf',fail)
    out=tmp_path/'out';database=tmp_path/'case.db'
    assert tool.main(['scan.pdf','--ticker','MVID','--source-url',
        'https://www.mvideoeldorado.ru/fileadmin/user_upload/IFRS/IRFS_2026/pao-mvideo-msfo-6-mes-2026.pdf',
        '--year','2026','--period','H1','--db',str(database),'--output',str(out),'--ocr'])==1
    report=json.loads((out/'extraction_check.json').read_text())
    assert not report['ok'] and report['batches']==records
    assert report['provider_attempts_count']==1 and report['reused_attempts_count']==1
    assert report['attempt_journal_preserved_on_error'] and report['rejected_observations']==[{'item_id':'d_and_a'}]
    assert not database.exists() and not report['financial_audit_complete'] and not report.get('facts')

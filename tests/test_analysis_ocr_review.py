"""Внешняя визуальная правка применяется до модели и сохраняет исходный OCR отдельно."""

import hashlib,json
from dataclasses import asdict
import pytest
from agent import config
from agent.extract.pdf_text import PDFText,Page
from agent.tools import analyze_ifrs as cli


@pytest.mark.parametrize('problem',[None,'pdf','confirmation','text','native','unreadable','disabled'])
def test_explicit_visual_journal_preserves_source_and_never_approves_values(tmp_path,monkeypatch,problem):
    raw=b'%PDF-test';path=tmp_path/'source.pdf';path.write_bytes(raw);text='Доход 8\n'
    method='native' if problem=='native' else 'unreadable' if problem=='unreadable' else 'ocr'
    pdf=PDFText(hashlib.sha256(raw).hexdigest(),(Page(1,text,method),))
    journal={'version':1,'documents':[{'pdf_sha256':pdf.sha256,'reviewer':'Тест','reason':'Визуальная сверка',
        'visual_review_confirmed':True,'pages':{'1':{'original_text_sha256':hashlib.sha256(text.encode()).hexdigest(),
        'bracket_lines':[],'visual_transcriptions':[{'line':1,'original':'8','reviewed':'9',
            'reviewed_image_sha256':'b'*64,'reason':'Цифра сверена с изображением'}]}}}]}
    if problem=='pdf':journal['documents'][0]['pdf_sha256']='a'*64
    if problem=='confirmation':journal['documents'][0]['visual_review_confirmed']=False
    if problem=='text':journal['documents'][0]['pages']['1']['original_text_sha256']='a'*64
    review=tmp_path/'review.json';review.write_text(json.dumps(journal))
    original=config.load
    monkeypatch.setattr(config,'load',lambda name:{'companies':[{'ticker':'TEST','name':'Тест','ir_pages':[{'allowed_hosts':['example.test']}]}]}
                        if name=='watchlist' else original(name))
    monkeypatch.setattr(cli,'read_pdf',lambda *a,**kw:pdf)
    seen=[]
    def extract(argv,*,prepared_pdf):
        seen.append(prepared_pdf)
        target=cli.Path(argv[argv.index('--output')+1]);target.mkdir()
        (target/'extraction_check.json').write_text(json.dumps({'facts':[]}))
        return 0
    monkeypatch.setattr(cli,'extract',extract)
    output=tmp_path/'result'
    args=[str(path),'--ticker','TEST','--year','2026','--source-url','https://example.test/annual.pdf',
          '--output',str(output),'--ocr-review',str(review)]
    if problem=='disabled':args.append('--no-ocr')
    assert cli.main(args)==1
    if problem is None:
        assert len(seen)==3 and all(p.pages[0].text=='Доход 9\n' for p in seen)
        assert json.loads((output/'ocr_original_pages.json').read_text())['pages'][0]['text']==text
        saved=json.loads((output/'ocr_reviewed_pages.json').read_text())
        assert not saved['processing']['visual_ocr_punctuation']['financial_values_approved']
    else:assert not seen
    assert pdf.pages[0].text==text and path.read_bytes()==raw

"""Архив — только источник точного PDF; общий конвейер и его ошибки сохраняются."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from agent.tools import analyze_ifrs_archive as cli


def setup(tmp_path,monkeypatch):
    raw=b'%PDF-synthetic';digest=hashlib.sha256(raw).hexdigest()
    archive=tmp_path/'archive';(archive/'pdf').mkdir(parents=True)
    pdf=archive/'pdf'/f'{digest}.pdf';pdf.write_bytes(raw)
    entry={'ticker':'TEST','expected_year':2026,'pdf_sha256':digest,
           'source_url':'https://example.test/annual.pdf'}
    manifest=tmp_path/'manifest.json';manifest.write_text(json.dumps({'documents':[entry]}))
    monkeypatch.setattr(cli,'MANIFEST',manifest)
    args=['--ticker','TEST','--year','2026','--archive',str(archive),'--output',str(tmp_path/'result')]
    return pdf,manifest,entry,args


@pytest.mark.parametrize('return_code',[0,1])
def test_archive_delegates_to_unmodified_general_analysis(tmp_path,monkeypatch,return_code):
    pdf,_,entry,args=setup(tmp_path,monkeypatch);calls=[];before=pdf.read_bytes()
    monkeypatch.setattr(cli,'analyze',lambda values:calls.append(values) or return_code)
    assert cli.main(args)==return_code
    assert calls==[[str(pdf),'--ticker','TEST','--year','2026','--source-url',entry['source_url'],
                    '--output',str(tmp_path/'result')]]
    assert pdf.read_bytes()==before


@pytest.mark.parametrize('problem',['missing','changed','digest','duplicate','year','oversize'])
def test_wrong_or_ambiguous_archive_never_reaches_model(tmp_path,monkeypatch,problem):
    pdf,manifest,entry,args=setup(tmp_path,monkeypatch)
    if problem=='missing':pdf.unlink()
    if problem=='changed':pdf.write_bytes(b'%PDF-other')
    if problem=='digest':entry['pdf_sha256']='../other'
    if problem=='year':entry['expected_year']=2025
    if problem=='oversize':monkeypatch.setattr(cli,'MAX_PDF_BYTES',1)
    manifest.write_text(json.dumps({'documents':[entry,entry] if problem=='duplicate' else [entry]}))
    monkeypatch.setattr(cli,'analyze',lambda values:pytest.fail('Неверный архив передан конвейеру'))
    with pytest.raises(SystemExit):cli.main(args)
    assert not (tmp_path/'result').exists()


@pytest.mark.parametrize('changed',[False,True])
def test_official_download_still_requires_pinned_sha_before_analysis(tmp_path,monkeypatch,changed):
    pdf,_,entry,args=setup(tmp_path,monkeypatch)
    offset=args.index('--archive');del args[offset:offset+2]
    monkeypatch.setattr(cli.config,'load',lambda name:{'companies':[{'ticker':'TEST','ir_pages':[{'allowed_hosts':['example.test']}]}]})
    downloads=[];calls=[]
    def download(url,directory,hosts):
        downloads.append((url,hosts))
        if changed:pdf.write_bytes(b'%PDF-new-publication')
        return SimpleNamespace(path=pdf)
    monkeypatch.setattr(cli,'download_pdf',download)
    monkeypatch.setattr(cli,'analyze',lambda values:calls.append(values) or 0)
    if changed:
        with pytest.raises(SystemExit):cli.main(args)
        assert not calls
    else:assert cli.main(args)==0 and len(calls)==1
    assert downloads==[(entry['source_url'],{'example.test'})]


def test_archive_forwards_explicit_ocr_quality(tmp_path,monkeypatch):
    _,_,_,args=setup(tmp_path,monkeypatch);calls=[]
    monkeypatch.setattr(cli,'analyze',lambda values:calls.append(values) or 0)
    assert cli.main([*args,'--ocr-dpi','400'])==0
    assert calls[0][-2:]==['--ocr-dpi','400']

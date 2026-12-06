"""Архив — только источник точного PDF; общий конвейер и его ошибки сохраняются."""

import hashlib
import json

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

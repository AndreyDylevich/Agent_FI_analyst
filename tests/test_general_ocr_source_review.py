"""Визуальная приёмка OCR незнакомого документа; без схем компаний и изменения чисел."""

from dataclasses import replace

import pytest

from agent.extract.ocr_review import reference_sha256
from agent.extract.ocr_source_review import apply_ocr_source_review
from agent.tools.review_ifrs_ocr import recalculate_reviewed
from agent.checks.document import load_document
from tests.test_native_source_review import general_setup,money


def setup(tmp_path):
    conn,pdf,reference,review=general_setup(tmp_path,recognition='ocr')
    review['version']=5;review['visual_review_confirmed']=review.pop('source_context_reviewed')
    return conn,pdf,reference,review


def test_general_ocr_review_requires_visual_decision_and_revalidates_readonly(tmp_path,monkeypatch):
    from agent.extract import ocr_source_review
    monkeypatch.setattr(ocr_source_review,'compile_reviewed_tables',lambda *a:pytest.fail('Прочитан каталог PDF'))
    conn,pdf,ref,review=setup(tmp_path);before=money(conn)
    with conn:
        accepted=apply_ocr_source_review(conn,pdf,ref,review)
        metrics=recalculate_reviewed(conn,accepted,['fcf_simple'],companies={'TEST':{'industry':{'id':'forestry'}}})
    assert accepted['source_review_mode']=='general' and accepted['source_recognition']=='ocr'
    assert accepted['structure_basis'] is None and not accepted['financial_audit_complete']
    assert metrics[0]['value']=='50000000' and money(conn)==before
    snapshot='\n'.join(conn.iterdump())
    with conn:assert apply_ocr_source_review(conn,pdf,ref,review)==accepted
    assert all(proof['ocr_review_verified'] for _,proof in load_document(conn,pdf,'TEST')[1])
    assert '\n'.join(conn.iterdump())==snapshot
    conn.close()


@pytest.mark.parametrize('problem',['confirmation','pdf','reference','value','raw','column','address','unit','page','recognition','disputed','context'])
def test_general_ocr_review_rejects_bad_evidence_without_partial_approval(tmp_path,problem):
    conn,pdf,ref,review=setup(tmp_path)
    if problem=='confirmation':review['visual_review_confirmed']=False
    if problem=='pdf':review['pdf_sha256']='e'*64
    if problem=='reference':review['reference_sha256']='e'*64
    if problem=='value':ref['rows'][1]['value']='-999'
    if problem=='raw':ref['rows'][1]['raw_value']='(999)'
    if problem=='column':ref['rows'][1]['column_header']='2025'
    if problem=='address':ref['rows'][1]['evidence']['start_line']-=1
    if problem=='unit':ref['rows'][1]['unit_evidence']['end_line']+=1
    if problem=='page':review['reviewed_pages']=[2]
    if problem=='recognition':pdf=replace(pdf,pages=tuple(replace(p,method='native') for p in pdf.pages))
    if problem=='context':pdf=replace(pdf,pages=tuple(replace(p,text=p.text.replace('МСФО','РСБУ')) for p in pdf.pages))
    if problem=='disputed':
        conn.execute("UPDATE source_values SET check_status='расхождение' WHERE item_id='capex_ppe'");conn.commit()
    if problem in ('value','raw','column','address','unit'):review['reference_sha256']=reference_sha256(ref)
    before='\n'.join(conn.iterdump())
    with pytest.raises(ValueError):
        with conn:apply_ocr_source_review(conn,pdf,ref,review)
    assert '\n'.join(conn.iterdump())==before
    conn.close()


def test_prior_ocr_version_still_requires_its_reviewed_tables(tmp_path):
    conn,pdf,ref,review=setup(tmp_path);review['version']=2
    with pytest.raises(ValueError):
        with conn:apply_ocr_source_review(conn,pdf,ref,review)
    conn.close()

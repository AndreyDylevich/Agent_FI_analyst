"""Presentation mixing, cache isolation, physical citations and saved-read gates."""
import copy
import json
from dataclasses import asdict, replace

import pytest

from agent import config
from agent.extract import source_scope as scope
from agent.extract.pdf_text import PDFText, Page, find_sections
from agent.extract.pipeline import extract_pdf
from tests.test_ifrs_pipeline import Provider, pipeline_answer, pipeline_pdf
from tests.test_extraction_schema import PERIOD


def document(title='ДОПОЛНИТЕЛЬНАЯ ИНФОРМАЦИЯ О ВЛИЯНИИ СТАНДАРТА МСФО 16'):
    pdf=pipeline_pdf()
    return replace(pdf,pages=(*pdf.pages,Page(3,title+'\nПриведенная ниже отчетность не является отчетностью по МСФО.'),
                             Page(4,pdf.pages[1].text),Page(5,'Продолжение\nИсходный токен (16,51 5)')))


@pytest.mark.parametrize('title',[
    'ДОПОЛНИТЕЛЬНАЯ ИНФОРМАЦИЯ О ВЛИЯНИИ СТАНДАРТА МСФО 16',
    'Дополнительная финансовая отчетность', 'SUPPLEMENTARY FINANCIAL INFORMATION',
    'Supplemental information (unaudited)', 'Additional financial statements'])
def test_standalone_supplement_boundary_inherits_across_repeated_form_and_continuation(title):
    pdf=document(title);before=asdict(pdf);ledger=scope.inventory(pdf);view=scope.primary_view(pdf,ledger)
    assert ledger['scopes'][1]['kind']=='supplementary_non_ifrs'
    assert all(not p.text.strip() for p in view.pages[2:])
    assert find_sections(pdf).groups['balance']==(2,4)
    assert find_sections(view).groups['balance']==(2,)
    assert asdict(pdf)==before
    assert all(len(p.text.splitlines())==len(q.text.splitlines()) for p,q in zip(pdf.pages,view.pages))


def test_same_page_boundary_keeps_physical_lines_but_hides_alternate_rows():
    pdf=PDFText('b'*64,(Page(1,'Основной комплект\nЧисло 12\nAdditional information\nЧисло 13',layout_text='Основной комплект\nЧисло 12\nAdditional information\nЧисло 13'),))
    ledger=scope.inventory(pdf);page=scope.primary_view(pdf,ledger).pages[0]
    assert page.text.splitlines()==['Основной комплект','Число 12','','']
    assert page.layout_text==page.text
    scope.verify_proof({'page':1,'start_line':1,'end_line':2},ledger)
    for first,last in [(2,3),(3,3),(1,4)]:
        with pytest.raises(ValueError):scope.verify_proof({'page':1,'start_line':first,'end_line':last},ledger)


@pytest.mark.parametrize('text',[
    'Unaudited condensed consolidated IFRS statements',
    'Эта отчетность не является отчетностью по МСФО',
    '12. Дополнительная информация',
    'Группа раскрывает дополнительную финансовую информацию в примечании',
    'СОДЕРЖАНИЕ\nДОПОЛНИТЕЛЬНАЯ ИНФОРМАЦИЯ О ВЛИЯНИИ СТАНДАРТА МСФО 16     68-71',
    'ПРИМЕЧАНИЯ К КОНСОЛИДИРОВАННОЙ ФИНАНСОВОЙ ОТЧЕТНОСТИ\nДополнительная информация в отношении оценки раскрыта\nв Прим. 19.',
    'NOTES TO THE CONSOLIDATED FINANCIAL STATEMENTS\nAdditional information\nSee Note 5',
    'Прочие сведения – дополнительная финансовая информация\nНаш аудит касается\nдополнительная финансовая информация на страницах 68-71. Эта информация',
    'Supplementary financial information on pages 68-71',
])
def test_unaudited_negation_or_numbered_note_alone_does_not_create_supplement(text):
    pdf=PDFText('c'*64,(Page(1,text),))
    assert scope.primary_view(pdf,scope.inventory(pdf))==pdf


def test_unknown_supplement_is_not_invented_non_ifrs_and_unreadable_boundary_is_unresolved():
    pdf=PDFText('d'*64,(Page(1,'Main'),Page(2,'','unreadable'),Page(3,'Consolidated statement of financial position'),
                          Page(4,'Additional information\nUnaudited IFRS statements')))
    ledger=scope.inventory(pdf)
    assert [s['kind'] for s in ledger['scopes']]==['primary','unresolved','supplementary_unclassified']
    assert [p.text.strip() for p in scope.primary_view(pdf,ledger).pages]==['Main','','','']


@pytest.mark.parametrize('version',[0,2,True,'1'])
def test_unknown_versions_fail(version):
    with pytest.raises(ValueError):scope.inventory(document(),version=version)


def addressed_answer(pdf):
    answer=pipeline_answer()
    def addressed(value):
        if isinstance(value,dict):
            if 'page' in value and 'quote' in value:
                lines=pdf.pages[value['page']-1].text.splitlines()
                n=next(n for n,line in enumerate(lines,1) if ' '.join(value['quote'].split()) in ' '.join(line.split()))
                value.update(start_line=n,end_line=n)
                del value['quote']
            for child in value.values():addressed(child)
        elif isinstance(value,list):
            for child in value:addressed(child)
    addressed(answer)
    return answer


def run(tmp_path,*,version=1,pdf=None,reuse=()):
    pdf=pdf or document()
    answer=addressed_answer(pdf)
    provider=Provider([answer,copy.deepcopy(answer)])
    result=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,
        line_items={'total_assets':config.line_items()['total_assets']},output=tmp_path,
        sections=('balance',),source_scope_version=version,reuse_from=reuse)
    return result,provider


def test_pipeline_masks_source_preserves_raw_snapshot_and_binds_context_and_batches(tmp_path):
    result,provider=run(tmp_path);saved=json.loads(json.dumps(asdict(result),default=str))
    assert all(b['prompt_version']==53 for b in result.batches)
    assert provider.calls[0]['target_pages']==[2]
    assert provider.calls[0]['source_presentation_scope']['version']==1
    assert scope.verify_saved_run(saved,document())
    assert json.loads((tmp_path/'pages.json').read_text())==asdict(document())|{'pages':[asdict(p) for p in document().pages],'warnings':[]}
    altered=replace(document(),pages=(*document().pages[:-1],Page(5,'Changed boundary context')))
    with pytest.raises(ValueError,match='исходному тексту'):scope.verify_saved_run(saved,altered)


@pytest.mark.parametrize('problem',['missing_scope','missing_batch_binding','wrong_digest','wrong_pdf','new_version','supplement_fact','supplement_unit','supplement_context','overlap'])
def test_saved_envelope_cannot_bypass_scope_without_pdf(tmp_path,problem):
    result,_=run(tmp_path);saved=json.loads(json.dumps(asdict(result),default=str));ledger=saved['text_processing']['source_presentation_scope']
    if problem=='missing_scope':del saved['text_processing']['source_presentation_scope']
    if problem=='missing_batch_binding':del saved['batches'][0]['source_scope_version']
    if problem=='wrong_digest':ledger['sha256']='0'*64
    if problem=='wrong_pdf':saved['pdf_sha256']='0'*64
    if problem=='new_version':ledger['version']=True
    proof={'page':4,'start_line':2,'end_line':2,'quote':'other'}
    if problem=='supplement_fact':saved['facts'][0]['evidence']=proof
    if problem=='supplement_unit':saved['facts'][0]['unit_evidence']=proof
    if problem=='supplement_context':saved['contexts'][0]['entity_evidence']=proof
    if problem=='overlap':
        ledger['regions'][1]['start_line']=0
        ledger['sha256']=scope._digest({k:v for k,v in ledger.items() if k!='sha256'})
    with pytest.raises(ValueError):scope.verify_saved_run(saved)


def test_unversioned_runs_remain_legacy_and_cache_hash_cannot_cross_scope(tmp_path):
    legacy,_=run(tmp_path/'legacy',version=None,pdf=pipeline_pdf())
    scoped,_=run(tmp_path/'scoped',pdf=pipeline_pdf())
    assert legacy.batches[0]['prompt_version']==52
    assert scope.verify_saved_run(json.loads(json.dumps(asdict(legacy),default=str))) is None
    assert legacy.batches[0]['page_text_sha256']!=scoped.batches[0]['page_text_sha256']
    changed,_=run(tmp_path/'changed',pdf=replace(document(),pages=(*document().pages[:-1],Page(5,'Other supplemental text'))))
    base,_=run(tmp_path/'base')
    assert base.batches[0]['page_text_sha256']!=changed.batches[0]['page_text_sha256']


@pytest.mark.parametrize('key',['evidence','unit_evidence'])
def test_model_cannot_cite_hidden_presentation_even_when_source_token_exists(tmp_path,key):
    answer=addressed_answer(document());answer['facts'][0][key]['page']=4
    provider=Provider([answer,answer])
    with pytest.raises(ValueError,match='после двух попыток'):
        extract_pdf(document(),provider,ticker='TEST',entity_token='Тест',period=PERIOD,
            line_items={'total_assets':config.line_items()['total_assets']},output=tmp_path,sections=('balance',),source_scope_version=1)
    assert not any(b['accepted'] for b in json.loads((tmp_path/'attempts.json').read_text()))
    assert 'вне разрешённой области' in json.loads((tmp_path/'attempts.json').read_text())[0]['error']


def test_hashless_native_cache_is_allowed_only_by_legacy_contract():
    from agent.extract.cache import ResponseCache,CachedResponse
    from agent.extract.llm import Completion
    record={'target_pages':[2],'extraction_mode':'general'}
    entry=CachedResponse(Completion('{}','test',0),record,'test',frozenset({'total_assets'}))
    cache=ResponseCache((),'a'*64);cache.entries=[entry]
    assert cache.take({2},{'total_assets'},'b'*64,False,general_only=True,require_exact_hash=True) is None
    assert cache.take({2},{'total_assets'},'b'*64,False,general_only=True)==entry


def test_saved_db_read_revalidates_scope_and_leaves_rows_unchanged(tmp_path):
    import hashlib
    from agent.db import init_db
    from agent.extract.store import store_extraction
    from agent.extract.restatements import original_status
    from agent.checks.document import load_document
    result,_=run(tmp_path/'extraction')
    conn=init_db(tmp_path/'source.db')
    with conn:store_extraction(conn,result,ticker='TEST',name='Тест',source_url='https://example.test/annual.pdf',period=PERIOD,local_path='test')
    before='\n'.join(conn.iterdump());_,facts=load_document(conn,document(),'TEST')
    assert len(facts)==1 and '\n'.join(conn.iterdump())==before
    row=conn.execute('SELECT * FROM source_values').fetchone();location=json.loads(row['location'])
    key='ifrs_extraction:'+str(row['document_id'])+':'+location['extraction_sha256']
    data=json.loads(conn.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()['value'])
    del data['text_processing']['source_presentation_scope']
    payload=json.dumps(data,ensure_ascii=False);digest=hashlib.sha256(payload.encode()).hexdigest()
    location['extraction_sha256']=digest
    with conn:
        conn.execute('INSERT INTO meta(key,value) VALUES (?,?)',('ifrs_extraction:'+str(row['document_id'])+':'+digest,payload))
        conn.execute('UPDATE source_values SET location=? WHERE id=?',(json.dumps(location,ensure_ascii=False),row['id']))
    with pytest.raises(ValueError,match='Нет сохранённой области'):
        original_status(conn,conn.execute('SELECT * FROM source_values').fetchone())
    with pytest.raises(ValueError,match='Нет сохранённой области'):load_document(conn,document(),'TEST')
    conn.close()


def test_reference_mode_cannot_silently_opt_into_new_general_scope(tmp_path):
    with pytest.raises(ValueError,match='общему извлечению'):
        extract_pdf(document(),None,ticker='TEST',entity_token='Тест',period=PERIOD,line_items={},output=tmp_path,reference_mode=True,source_scope_version=1)

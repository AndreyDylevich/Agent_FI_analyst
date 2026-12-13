"""Общие темы заголовков, непрерывные границы и изоляция от контекстных упоминаний."""
import json
from dataclasses import asdict,replace

import pytest
from agent import config
from agent.extract import note_scope
from agent.extract.pdf_text import PDFText,Page
from agent.extract.pipeline import extract_pdf
from agent.extract.llm import Completion
from tests.test_extraction_schema import TEXT,PERIOD


def document(title,body='Текст примечания',*,method='native'):
    lines=TEXT.splitlines()[:2]+['ПРИМЕЧАНИЯ К КОНСОЛИДИРОВАННОЙ ФИНАНСОВОЙ ОТЧЕТНОСТИ',
        '(в миллионах российских рублей)','','4. '+title,body,'5. НАЛОГ НА ПРИБЫЛЬ','Текст налога']
    text='\n'.join(lines)+'\n'
    return PDFText('a'*64,(Page(1,text,method,text if method=='ocr' else None),))


@pytest.mark.parametrize('title,topic',[
 ('ПРИОБРЕТЕНИЕ И ВЫБЫТИЕ ДОЧЕРНИХ КОМПАНИЙ','perimeter'),
 ('ПРИОБРЕТЕНИЕ БИЗНЕСА','perimeter'),('ПРОДАЖА ДОЧЕРНЕГО ПРЕДПРИЯТИЯ','perimeter'),
 ('ACQUISITION AND DISPOSAL OF SUBSIDIARIES','perimeter'),
 ('BUSINESS COMBINATIONS','perimeter'),('Acquisitions of businesses','perimeter'),
 ('ФИНАНСОВЫЕ ДОХОДЫ/(РАСХОДЫ) И РЕЗЕРВЫ, НЕТТО','interest'),
 ('ФИНАНСОВЫЕ РАСХОДЫ','interest'),('FINANCIAL INCOME/(EXPENSES), NET','interest'),
 ('INTEREST EXPENSES','interest'),('FINANCE INCOME AND COSTS','interest'),
 ('СУЩЕСТВЕННАЯ ИНФОРМАЦИЯ ОБ УЧЕТНОЙ ПОЛИТИКЕ','basis'),
 ('MATERIAL ACCOUNTING POLICY INFORMATION','basis')])
@pytest.mark.parametrize('method',['native','ocr'])
def test_topic_comes_from_numbered_heading_for_an_unfamiliar_document(title,topic,method):
    pdf=document(title,method=method);before=asdict(pdf)
    spans=note_scope.note_spans(pdf,version=8);assert len(spans)==2
    assert topic in spans[0].topics and spans[0].start_line==6 and spans[0].end_line==7
    assert note_scope.select_sections(pdf,version=8).groups[topic]==(1,)
    assert asdict(pdf)==before


@pytest.mark.parametrize('title',[
 'ПРИОБРЕТЕНИЕ ОСНОВНЫХ СРЕДСТВ','ПРОДАЖА ФИНАНСОВЫХ АКТИВОВ',
 'ОБЯЗАТЕЛЬСТВА ПО АРЕНДЕ','УПРАВЛЕНИЕ ФИНАНСОВЫМИ РИСКАМИ',
 'FINANCIAL ASSETS AND LIABILITIES','PURCHASE OF PROPERTY, PLANT AND EQUIPMENT'])
def test_similar_words_do_not_invent_perimeter_or_interest_topics(title):
    assert not {'perimeter','interest'}.intersection(note_scope.note_spans(document(title),version=8)[0].topics)


def test_mentions_inside_policy_or_asset_notes_remain_context_only():
    pdf=document('УЧЕТНАЯ ПОЛИТИКА','Приобретение бизнеса учитывается следующим образом.\nГруппа капитализировала процентные расходы.')
    spans=note_scope.note_spans(pdf,version=8)
    assert not {'perimeter','interest'}.intersection(spans[0].topics)
    mentions=note_scope.context_mentions(pdf)
    assert {m['topic'] for m in mentions}=={'perimeter','interest'}
    assert all(m['context_only'] and not m['numeric_extraction_eligible'] for m in mentions)
    selected=note_scope.select_sections(pdf,version=8)
    assert selected.groups['perimeter']==selected.groups['interest']==()
    assert all(m['evidence']['end_line']<9 for m in mentions)


def test_continuation_does_not_spill_into_next_note_or_cross_unreadable_page():
    pdf=document('ПРИОБРЕТЕНИЕ БИЗНЕСА')
    lines=pdf.pages[0].text.splitlines()
    pdf=replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines[:7])),
        Page(2,'\n'.join(lines[:5]+['Продолжение раскрытия','5. НАЛОГ НА ПРИБЫЛЬ','Налог'])),
        Page(3,'','unreadable'),Page(4,'\n'.join(lines[:5]+['Еще текст']))))
    spans=note_scope.note_spans(pdf,version=8)
    assert [(s.page,s.start_line,s.end_line) for s in spans if 'perimeter' in s.topics]==[(1,6,7),(2,6,6)]
    assert not any(s.page==4 for s in spans)


@pytest.mark.parametrize('version',[0,9,True,'8'])
def test_unknown_versions_fail_before_extraction(version):
    with pytest.raises(ValueError):note_scope.note_spans(document('Тема'),version=version)


def test_old_versions_keep_their_topic_dictionary_and_default():
    pdf=document('ПРИОБРЕТЕНИЕ И ВЫБЫТИЕ ДОЧЕРНИХ КОМПАНИЙ')
    assert note_scope.VERSION==6
    assert all('perimeter' not in s.topics for v in range(1,8) for s in note_scope.note_spans(pdf,version=v))
    assert 'perimeter' in note_scope.note_spans(pdf,version=8)[0].topics


def test_pipeline_masks_adjacent_notes_and_records_version_for_saved_read(tmp_path):
    pdf=document('ФИНАНСОВЫЕ ДОХОДЫ/(РАСХОДЫ) И РЕЗЕРВЫ, НЕТТО',
        f'{"":55}{"2026":>22}{"2025":>22}\n'+
        f'{"Процентные расходы по арендным обязательствам":55}{"(20)":>22}{"(18)":>22}')
    calls=[]
    class Provider:
        def extract(self,system,text,schema):
            request=json.JSONDecoder().raw_decode(text)[0];calls.append(request)
            obs={key:{'original_name':'Процентные расходы по арендным обязательствам',
                'raw_value':'(20)' if '2026' in key else '(18)',
                'cash_flow_section':None,
                'evidence':{'page':1,'start_line':8,'end_line':8}} for key in schema['properties']['observations']['properties']}
            return Completion(json.dumps({'number_format':'space_grouped_decimal','unit':'млн руб.',
                'unit_evidence':{'page':1,'start_line':4,'end_line':4},'observations':obs},ensure_ascii=False),'synthetic',0)
    items={'note_interest_leases':config.line_items()['note_interest_leases']}
    run=extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
        output=tmp_path/'new',sections=('interest',),compact=True,note_scope_version=8,source_scope_version=1)
    assert len(run.facts)==2 and run.text_processing['note_scope_version']==8
    assert all(b['note_scope_version']==8 for b in run.batches)
    assert 'НАЛОГ НА ПРИБЫЛЬ' not in calls[0]['pages'][0]['text']
    saved=json.loads(json.dumps(asdict(run),default=str))
    note_scope.verify_saved_note_run(saved,pdf,items)
    saved['batches'][0]['source_note_regions'][0]['end_line']+=2
    with pytest.raises(ValueError):note_scope.verify_saved_note_run(saved,pdf,items)
    for problem in ('missing_version','missing_regions','other_note','wrong_topic'):
        altered=json.loads(json.dumps(asdict(run),default=str))
        if problem=='missing_version':del altered['text_processing']['note_scope_version']
        if problem=='missing_regions':del altered['text_processing']['source_note_regions']
        if problem=='other_note':altered['facts'][0]['evidence'].update(start_line=9,end_line=9)
        if problem=='wrong_topic':altered['facts'][0]['item_id']='note_bonds'
        with pytest.raises(ValueError):note_scope.verify_saved_note_envelope(altered,items)
    # Старый режим не подхватывает новые заголовки неявно.
    with pytest.raises(ValueError,match='Не найдены страницы'):
        extract_pdf(pdf,Provider(),ticker='TEST',entity_token='Тест',period=PERIOD,line_items=items,
            output=tmp_path/'old',sections=('interest',),compact=True)

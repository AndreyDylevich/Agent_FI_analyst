"""Физические номера, OCR без замены пустоты нулями, поиск форм и пакеты без обрезки."""

import io

import pytest
from pypdf import PdfWriter

from agent.extract.pdf_text import PDFText, Page, find_sections, page_batches, read_pdf


def test_glyph_spacing_in_report_headings_does_not_hide_history_forms():
    income='ПАО Сегежа\nКОНСОЛИДИРОВАННЫЙ ОТ               ЧЕТ СПЕЦИАЛЬНОГО НАЗНАЧЕНИЯ О ПРИБЫЛЯХ И УБЫТКАХ\nЗА 2024 ГОД'
    balance='ПАО Сегежа\nКОНСОЛИДИРОВАННЫЙ ОТЧЕТ О ФИНАНСОВОМ ПОЛ          ОЖЕНИИ\nНА 31 ДЕКАБРЯ 2024 ГОДА'
    pdf=PDFText('sha',(Page(8,income),Page(9,balance)))
    sections=find_sections(pdf)
    assert sections.groups['income']==(8,) and sections.groups['balance']==(9,)
    assert pdf.pages[0].text==income and pdf.pages[1].text==balance


def test_ocr_orientation_records_processing_without_modifying_original_pdf(tmp_path):
    import hashlib
    from agent.extract.pdf_text import OCRResult,ocr_orientation
    assert ocr_orientation('Rotate: 90\nOrientation confidence: 5.89\n')==(90,5.89)
    assert ocr_orientation('Rotate: 270\nOrientation confidence: 0.2\n')==(0,0.2)
    assert ocr_orientation('Rotate: 90\n')==(0,None)
    path=blank_pdf(tmp_path);original=path.read_bytes()
    pdf=read_pdf(path,use_ocr=True,max_ocr_pages=1,
                 ocr=lambda *args:OCRResult('Консолидированный отчет об изменениях капитала',90,5.89))
    assert pdf.sha256==hashlib.sha256(original).hexdigest() and path.read_bytes()==original
    assert pdf.processing['ocr']['page_orientations']['1']=={'rotation':90,'confidence':5.89}
    assert pdf.pages[0].method=='ocr'


def blank_pdf(tmp_path, count=2, password=None):
    writer = PdfWriter()
    for _ in range(count): writer.add_blank_page(width=100, height=100)
    if password is not None: writer.encrypt(password, algorithm='AES-256')
    path = tmp_path/'scan.pdf'
    with path.open('wb') as stream: writer.write(stream)
    return path


def test_blank_pages_explicitly_unreadable(tmp_path):
    result = read_pdf(blank_pdf(tmp_path))
    assert [p.number for p in result.pages] == [1, 2]
    assert all(p.method == 'unreadable' for p in result.pages) and len(result.warnings) == 2


def test_ocr_limit_does_not_silently_drop_pages(tmp_path):
    calls = []
    def ocr(path, number):
        calls.append(number)
        return 'Консолидированный отчет о финансовом положении. Итого активы 100.'
    result = read_pdf(blank_pdf(tmp_path), use_ocr=True, max_ocr_pages=1, ocr=ocr)
    assert calls == [1] and result.pages[0].method == 'ocr'
    assert result.pages[1].method == 'unreadable' and result.warnings


def test_ocr_failure_retains_warning(tmp_path):
    def ocr(*a): raise ValueError('Нет OCR')
    result = read_pdf(blank_pdf(tmp_path, 1), use_ocr=True, ocr=ocr)
    assert result.pages[0].method == 'unreadable' and result.warnings


def test_encrypted_pdf_empty_password_supported(tmp_path):
    assert read_pdf(blank_pdf(tmp_path, password='')).pages
    with pytest.raises(ValueError): read_pdf(blank_pdf(tmp_path, password='secret'))


def test_contents_not_treated_as_financial_form():
    result = find_sections(PDFText('sha', (Page(1, 'Содержание. Отчет о финансовом положении'),
        Page(5, 'Консолидированный отчет о финансовом положении'),
        Page(8, 'Консолидированный отчет о движении денежных средств'))))
    assert result.groups['balance'] == (5,) and result.groups['cash_flow'] == (8,)
    assert result.missing_forms == ('income', 'equity')


def test_batches_keep_page_numbers_and_full_text():
    pages = tuple(Page(n, 'a'*40) for n in range(1, 5))
    result = page_batches(pages, max_chars=90, max_pages=3)
    assert [[p.number for p in batch] for batch in result] == [[1,2],[3,4]]
    assert sum(len(p.text) for batch in result for p in batch) == 160
    with pytest.raises(ValueError): page_batches((Page(1, 'a'*100),), max_chars=90)
    with pytest.raises(ValueError): page_batches((Page(1, '', 'unreadable'),))


def test_notes_include_continuations_and_exclude_related_party_subset():
    prefix='Примечания к консолидированной отчетности\n'
    pdf=PDFText('sha',(Page(10,prefix+'9. ДОЛГОВЫЕ ОБЯЗАТЕЛЬСТВА\nКредиты и облигации'),
        Page(11,prefix+'Продолжение таблицы. Облигации и курсовые разницы'),
        Page(12,prefix+'10. ФИНАНСОВЫЕ ДОХОДЫ И РАСХОДЫ\nПроценты'),
        Page(13,prefix+'11. АРЕНДА\nПрочее'),
        Page(14,prefix+'16. СВЯЗАННЫЕ СТОРОНЫ\nКредиты и займы связанным сторонам')))
    selected=find_sections(pdf)
    assert selected.groups['debt']==(10,11,12)
    assert selected.groups['interest']==(12,13)


def test_singular_profit_heading_and_wrapped_policy_note_are_found():
    selected=find_sections(PDFText('sha',(
        Page(6,'Промежуточный консолидированный отчет о прибыли или убытке и прочем совокупном доходе'),
        Page(10,'Примечания к отчетности\n2. ПРИНЦИПЫ ПОДГОТОВКИ И СУЩЕСТВЕННЫЕ ПОЛОЖЕНИЯ УЧЕТНОЙ\nПОЛИТИКИ'),
        Page(11,'Примечания к отчетности\nПродолжение учётной политики'))))
    assert selected.groups['income']==(6,) and selected.groups['basis']==(10,11)


def test_note_line_regions_stop_at_next_note_and_keep_real_continuations():
 from agent.extract.note_scope import note_spans,scoped_pages
 prefix='Примечания к консолидированной отчетности\nВ миллионах рублей\n\n'
 pdf=PDFText('sha',(Page(10,prefix+'8. FINANCE INCOME AND\nCOSTS\nРасход 100 90'),
  Page(11,prefix+'8. (continued)\nПродолжение 80 70\n9. RELATED PARTIES\nРасход 999 888'),
  Page(12,prefix+'Продолжение связанных сторон 777 666')))
 spans=tuple(s for s in note_spans(pdf) if 'interest' in s.topics)
 assert [(s.page,s.start_line,s.end_line) for s in spans]==[(10,4,6),(11,4,5)]
 masked=scoped_pages(pdf.pages,spans)
 assert len(masked[1].text.splitlines())<=len(pdf.pages[1].text.splitlines())
 assert masked[1].text.splitlines()[4]=='Продолжение 80 70'
 assert '999' not in masked[1].text and '777' not in masked[2].text
 assert '999' in pdf.pages[1].text  # Оригинал для цитат не меняется.


def test_unreadable_or_non_note_page_does_not_carry_financial_note_scope():
 from agent.extract.note_scope import note_spans
 prefix='Примечания к отчетности\n'
 pdf=PDFText('sha',(Page(1,prefix+'8. FINANCE COSTS\nРасход 100'),Page(2,'','unreadable'),
  Page(3,prefix+'Продолжение неизвестного примечания'),Page(4,'Другая форма 999'),
  Page(5,prefix+'9. RELATED PARTIES\nПроценты 999')))
 assert [s.page for s in note_spans(pdf) if 'interest' in s.topics]==[1]


def test_note_hierarchy_ignores_indented_policy_topics_and_preserves_v1():
 from agent.extract.note_scope import note_spans
 prefix='Примечания к отчетности\nВ миллионах рублей\n'
 pdf=PDFText('sha',(Page(10,prefix+'3. УЧЕТНАЯ ПОЛИТИКА\n     5. ОБЯЗАТЕЛЬСТВА ПО АРЕНДЕ\nОписание оценок'),
  Page(11,prefix+'24. ОБЯЗАТЕЛЬСТВА ПО АРЕНДЕ\nАрендные платежи 100 90'),
  Page(12,prefix+'24. (продолжение)\nПродолжение 80 70\n25. ДРУГИЕ ОБЯЗАТЕЛЬСТВА')))
 assert [s.page for s in note_spans(pdf,version=1) if 'leases' in s.topics]==[10,11,12]
 assert [s.page for s in note_spans(pdf) if 'leases' in s.topics]==[11,12]


def test_standalone_bond_note_is_a_debt_topic_only_for_v3():
 from agent.extract.note_scope import note_spans
 pdf=PDFText('sha',(Page(1,'Примечания к отчетности\nВ миллионах рублей\n8. BONDS\nTotal bonds 100 90\n9. RELATED PARTIES'),))
 assert [s.note_number for s in note_spans(pdf) if 'debt' in s.topics]==[8]
 assert not any('debt' in s.topics for s in note_spans(pdf,version=2))


def test_ocr_tsv_recovers_year_offsets_without_changing_tokens_or_line_numbers():
    from agent.extract.pdf_text import ocr_layout
    text='Примечания к отчетности\n\n2026 год 2025 год\nАмортизация 23 456 21 345\n'
    fields='level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n'
    rows=[(1,10,100,'Примечания'),(1,130,10,'к'),(1,160,100,'отчетности'),
          (2,500,40,'2026'),(2,550,30,'год'),(2,700,40,'2025'),(2,750,30,'год'),
          (3,10,150,'Амортизация'),(3,500,20,'23'),(3,530,30,'456'),(3,700,20,'21'),(3,730,30,'345')]
    tsv=fields+''.join(f'5\t1\t1\t1\t{line}\t1\t{left}\t0\t{width}\t20\t90\t{word}\n'
                      for line,left,width,word in rows)
    layout=ocr_layout(text,tsv)
    assert layout is not None and len(layout.splitlines())==len(text.splitlines())
    assert [' '.join(x.split()) for x in layout.splitlines()]==[' '.join(x.split()) for x in text.splitlines()]
    assert layout.splitlines()[2].index('2026')==layout.splitlines()[3].index('23')
    assert layout.splitlines()[2].index('2025')==layout.splitlines()[3].index('21')
    assert ocr_layout(text.replace('456','457'),tsv) is None
    assert ocr_layout(text,tsv.replace('\t700\t','\t-1\t')) is None
    assert ocr_layout(text,'invalid') is None


def test_read_pdf_retains_tsv_geometry_separately_from_source_text(tmp_path):
    from agent.extract.pdf_text import OCRResult
    text='Примечания к отчетности 2026 год 2025 год\n'
    layout='Примечания к отчетности          2026 год          2025 год\n'
    result=read_pdf(blank_pdf(tmp_path,1),use_ocr=True,ocr=lambda *a:OCRResult(text,0,None,layout))
    assert result.pages[0].text==text and result.pages[0].layout_text==layout
    assert result.processing['ocr']['version']==5

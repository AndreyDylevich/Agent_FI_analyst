"""Границы нумерованных примечаний: адреса текста, без извлечения финансовых сумм."""

import re
from dataclasses import dataclass, replace

from agent.extract.pdf_text import HEADINGS, PDFText, Page
from agent.extract.schemas import check_year_column, year_columns

VERSION = 1


def feedback_summary(error: Exception) -> str:
    """Подробная локальная ошибка может содержать соседние строки; модели нужен безопасный итог."""
    return str(error).split('Рядом в исходнике:',1)[0].split('\n',1)[0][:1400]


INSTRUCTION = '''
Для notes используй source_note_regions: это границы соответствующих примечаний.
Другие строки target_pages скрыты; не используй контекст или соседнее примечание как источник
финансового значения. evidence требует page/start_line/end_line внутри одного разрешённого
диапазона своей темы. unit_evidence — заголовок единицы выбранной страницы либо тот же
разрешённый диапазон. Сохраняй исходную колонку; соседние годы не взаимозаменяемы.'''


@dataclass(frozen=True)
class NoteSpan:
    page: int
    start_line: int
    end_line: int
    note_number: int
    title: str
    topics: tuple[str, ...]


def header_end(page: Page) -> int:
    lines=page.text.splitlines()
    marker=next((i for i,line in enumerate(lines[:12],1) if re.search(r'примечания\s+к|notes\s+to',line,re.I)),0)
    if not marker:return 0
    end=marker
    for n,line in enumerate(lines[marker:],marker+1):
        if not line.strip() or re.search(r'консолидирован|financial statements|миллион|тысяч|\bмлн\b|\bтыс\b|million|thousand|за .{0,70}год|year ended',line,re.I):end=n
        else:break
    return end


def note_spans(pdf: PDFText) -> tuple[NoteSpan, ...]:
    """Продолжение переносится только между последовательными читаемыми страницами notes."""
    result=[];active=None;previous=None
    topics={k:p for k,p in HEADINGS.items() if k not in ('balance','income','cash_flow','equity')}
    for page in pdf.pages:
        prefix=header_end(page)
        if (page.method=='unreadable' or not prefix or re.search(r'содержание|table of contents',page.text[:200],re.I)):
            active=None;previous=page.number;continue
        if previous is not None and page.number!=previous+1:active=None
        previous=page.number;lines=page.text.splitlines();start=prefix+1
        def append(last):
            if active and start<=last and any(s.strip() for s in lines[start-1:last]):
                result.append(NoteSpan(page.number,start,last,*active))
        for n,line in enumerate(lines,1):
            title=re.fullmatch(r'\s*(\d{1,3})[.)]\s+([^\d].{3,180})\s*',line)
            if not title or n<=prefix:continue
            number=int(title[1])
            if active and number<active[0]:continue  # Вложенный нумерованный список не начинает новое примечание.
            if re.search(r'\s{2,}\(?[\d,.]+\)?\s+\(?[\d,.]+\)?\s*$',title[2]):continue
            append(n-1)
            parts=[title[2].strip()]
            for following in lines[n:n+2]:
                if following.strip() and following.strip().isupper() and not re.search(r'\d',following):parts.append(following.strip())
                else:break
            name=' '.join(parts);normalized=' '.join(name.lower().replace('ё','е').split())
            found=tuple(k for k,pattern in topics.items() if re.search(pattern,normalized))
            active=(active if active and number==active[0] and not found and re.search(r'продолж|continued',normalized)
                    else (number,name,found))
            start=n
        append(len(lines))
    return tuple(result)


def scoped_pages(pages: tuple[Page, ...], spans: tuple[NoteSpan, ...]) -> tuple[Page, ...]:
    """Сохраняет физические адреса строк: исключённый текст заменяется пустыми строками."""
    result=[]
    for page in pages:
        keep=set(range(1,header_end(page)+1))
        for span in spans:
            if span.page==page.number:keep.update(range(span.start_line,span.end_line+1))
        result.append(replace(page,text='\n'.join(line if n in keep else '' for n,line in enumerate(page.text.splitlines(),1))))
    return tuple(result)


def verify_note_facts(facts, pdf: PDFText, spans: tuple[NoteSpan, ...], items: dict):
    original={p.number:p for p in pdf.pages};bounded={p.number:p for p in scoped_pages(pdf.pages,spans)}
    for fact in facts:
        proof=fact.evidence;topics=set(items[fact.item_id].get('source_topics',()))
        matching=[s for s in spans if s.page==proof.page and topics.intersection(s.topics)
                  and proof.start_line is not None and s.start_line<=proof.start_line<=proof.end_line<=s.end_line]
        if not matching:raise ValueError(f'{fact.item_id}: значение находится вне выбранного примечания')
        unit=fact.unit_evidence
        allowed_unit=(unit.start_line is not None and unit.page==proof.page and
            (1<=unit.start_line<=unit.end_line<=header_end(original[unit.page]) or
             any(s.page==unit.page and s.start_line<=unit.start_line<=unit.end_line<=s.end_line for s in matching)))
        if not allowed_unit:raise ValueError(f'{fact.item_id}: единица взята вне заголовка/выбранного примечания')
        page=bounded[proof.page]
        if year_columns(page.text.splitlines(),proof.start_line):
            # Годовая таблица с явной строкой годов: проверяем горизонтальную позицию числа.
            body=(r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?' if fact.number_format=='comma_grouped_dot_decimal'
                  else r'(?:\d{1,3}(?: \d{3})+|\d+)(?:[.,]\d+)?')
            pattern=r'(?<![\w.,])(?:\( *'+body+r' *\)|[+\-−]?'+body+r')(?![\w.,])'
            check_year_column(proof,page,fact.raw_value,pattern,fact.end.year)


def unit_is_scoped(proof: dict, pdf: PDFText, spans: tuple[NoteSpan, ...]) -> bool:
    page=next((p for p in pdf.pages if p.number==proof.get('page')),None)
    first,last=proof.get('start_line'),proof.get('end_line')
    return bool(page and type(first) is int and type(last) is int and
        any(s.page==page.number for s in spans) and (1<=first<=last<=header_end(page) or
        any(s.page==page.number and s.start_line<=first<=last<=s.end_line for s in spans)))


def verify_saved_note_run(run: dict, pdf: PDFText, items: dict):
    """Проверяет сохранённые границы заново по PDF, не распространяя их на старые протоколы."""
    from datetime import date
    from types import SimpleNamespace
    from agent.extract.schemas import Citation
    version=run.get('text_processing',{}).get('note_scope_version')
    if version is None:return
    if type(version) is not int or version!=VERSION:raise ValueError('Неизвестная версия границ примечаний')
    actual=set(note_spans(pdf));bindings=[]
    for batch in run['batches']:
        if not batch.get('accepted') or not batch.get('note_scope_version'):continue
        if batch['note_scope_version']!=VERSION:raise ValueError('Неизвестная версия границ пакета')
        spans=tuple(NoteSpan(**{**s,'topics':tuple(s['topics'])}) for s in batch['source_note_regions'])
        if not set(spans)<=actual:raise ValueError('Сохранённые границы примечания не соответствуют PDF')
        bindings.append((set(batch['item_ids']),spans))
    for data in run['facts']:
        if data['statement']!='notes':continue
        spans=tuple(s for keys,regions in bindings if data['item_id'] in keys for s in regions)
        fact=SimpleNamespace(**{**data,'end':date.fromisoformat(data['end']),
            'evidence':Citation(**data['evidence']),'unit_evidence':Citation(**data['unit_evidence'])})
        verify_note_facts((fact,),pdf,spans,items)

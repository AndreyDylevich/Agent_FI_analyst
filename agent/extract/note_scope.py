"""Границы нумерованных примечаний: адреса текста, без извлечения финансовых сумм."""

import re
from dataclasses import dataclass, replace
from datetime import date

from agent.extract.pdf_text import HEADINGS, PDFText, Page
from agent.extract.schemas import check_year_column, year_columns, normalized_text

VERSION = 3
SUPPORTED_VERSIONS = (1, 2, 3)


def feedback_summary(error: Exception) -> str:
    """Подробная локальная ошибка может содержать соседние строки; модели нужен безопасный итог."""
    return str(error).split('Рядом в исходнике:',1)[0].split('\n',1)[0][:1400]


INSTRUCTION = '''
Для notes используй source_note_regions: это границы соответствующих примечаний.
Другие строки target_pages скрыты; не используй контекст или соседнее примечание как источник
финансового значения. evidence требует page/start_line/end_line внутри одного разрешённого
диапазона своей темы. unit_evidence — заголовок единицы выбранной страницы либо тот же
разрешённый диапазон. Сохраняй исходную колонку и полную дату остатка; соседние даты не взаимозаменяемы.
Начальный остаток не подменяет конечный; процентная ставка не является денежной суммой.'''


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


def note_spans(pdf: PDFText, *, version: int = VERSION) -> tuple[NoteSpan, ...]:
    """Продолжение переносится только между последовательными читаемыми страницами notes."""
    if type(version) is not int or version not in SUPPORTED_VERSIONS:raise ValueError('Неизвестная версия границ примечаний')
    result=[];active=None;previous=None
    title_pattern=r'\s*(\d{1,3})[.)]\s+([^\d].{3,180})\s*'
    margins=[len(line)-len(line.lstrip()) for p in pdf.pages if p.method!='unreadable' and header_end(p)
             for line in p.text.splitlines()[header_end(p):] if re.fullmatch(title_pattern,line)]
    margin=min(margins,default=0)
    topics={k:p for k,p in HEADINGS.items() if k not in ('balance','income','cash_flow','equity')}
    if version>=3:topics['debt']='(?:'+topics['debt']+r'|облигаци|\bbonds\b)'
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
            title=re.fullmatch(title_pattern,line)
            if not title or n<=prefix:continue
            if version>=2 and len(line)-len(line.lstrip())>margin:continue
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


def verify_note_facts(facts, pdf: PDFText, spans: tuple[NoteSpan, ...], items: dict, *, version: int = VERSION):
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
        if year_columns(page.text.splitlines(),proof.start_line) or version>=2:
            # Годовая таблица с явной строкой годов: проверяем горизонтальную позицию числа.
            body=(r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?' if fact.number_format=='comma_grouped_dot_decimal'
                  else r'(?:\d{1,3}(?: \d{3})+|\d+)(?:[.,]\d+)?')
            pattern=r'(?<![\w.,])(?:\( *'+body+r' *\)|[+\-−]?'+body+r')(?![\w.,])'
            if version>=2:
                check_dated_column(fact,page,matching,pattern,version=version,item=items[fact.item_id])
                matches=[m for line in proof.quote.splitlines() for m in re.finditer(pattern,line.replace('\u00a0',' ').replace('\u202f',' '))
                         if normalized_text(m[0])==normalized_text(fact.raw_value)]
                monetary=any(not re.match(r'\s*[%‰]',m.string[m.end():]) for m in matches)
                if matches and not monetary:raise ValueError(f'{fact.item_id}: процентная ставка не является денежной суммой')
            else:check_year_column(proof,page,fact.raw_value,pattern,fact.end.year)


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
    if type(version) is not int or version not in SUPPORTED_VERSIONS:raise ValueError('Неизвестная версия границ примечаний')
    actual=set(note_spans(pdf,version=version));bindings=[]
    for batch in run['batches']:
        if not batch.get('accepted') or not batch.get('note_scope_version'):continue
        if batch['note_scope_version']!=version:raise ValueError('Неизвестная версия границ пакета')
        spans=tuple(NoteSpan(**{**s,'topics':tuple(s['topics'])}) for s in batch['source_note_regions'])
        if not set(spans)<=actual:raise ValueError('Сохранённые границы примечания не соответствуют PDF')
        bindings.append((set(batch['item_ids']),spans))
    for data in run['facts']:
        if data['statement']!='notes':continue
        spans=tuple(s for keys,regions in bindings if data['item_id'] in keys for s in regions)
        fact=SimpleNamespace(**{**data,'end':date.fromisoformat(data['end']),
            'evidence':Citation(**data['evidence']),'unit_evidence':Citation(**data['unit_evidence'])})
        verify_note_facts((fact,),pdf,spans,items,version=version)


_MONTHS={name:n for n,names in enumerate((
 ('января','january'),('февраля','february'),('марта','march'),('апреля','april'),
 ('мая','may'),('июня','june'),('июля','july'),('августа','august'),
 ('сентября','september'),('октября','october'),('ноября','november'),('декабря','december')),1) for name in names}
_MONTH='(?:'+'|'.join(_MONTHS)+')'
_FULL_DATE=re.compile(r'(?P<d>\d{1,2})\s+(?P<m>'+_MONTH+r')\s+(?P<y>20\d{2})(?:\s*г(?:ода|од|\.)?)?',re.I)
_NUMERIC_DATE=re.compile(r'(?P<d>\d{1,2})[./](?P<m>\d{1,2})[./](?P<y>20\d{2})')
_DAY_MONTH=re.compile(r'(\d{1,2})\s+('+_MONTH+r')',re.I)
_YEAR_LINE=re.compile(r'\s*(?:20\d{2}(?:\s*г(?:ода|од|\.)?)?\s*){2,4}\s*',re.I)


def dated_columns(lines: list[str], first: int, before: int, *, allow_single: bool = False):
    """Только даты/центры заголовков. Денежные значения не выбираются и не вычисляются."""
    for index in range(before-2,first-2,-1):
        line=lines[index]
        for pattern in (_FULL_DATE,_NUMERIC_DATE):
            matches=list(pattern.finditer(line))
            if len(matches)<(1 if allow_single else 2) or pattern.sub('',line).strip():continue
            result=[]
            for m in matches:
                month=_MONTHS[m['m'].lower()] if pattern is _FULL_DATE else int(m['m'])
                result.append((date(int(m['y']),month,int(m['d'])),m.start('y')+m.end('y')))
            return result
        if not _YEAR_LINE.fullmatch(line):continue
        years=list(re.finditer(r'20\d{2}',line))
        for previous in reversed(lines[max(first-1,index-2):index]):
            parts=list(_DAY_MONTH.finditer(previous))
            if len(parts) not in (1,len(years)) or _DAY_MONTH.sub('',previous).strip():continue
            return [(date(int(y[0]),_MONTHS[parts[0 if len(parts)==1 else n][2].lower()],int(parts[0 if len(parts)==1 else n][1])),y.start()+y.end()) for n,y in enumerate(years)]
        # Ближайшая обычная строка годов относится к своей таблице; не заимствуем дату прежней.
        return None
    return None


def check_dated_column(fact, page: Page, spans: list[NoteSpan], pattern: str, *, version: int = VERSION, item: dict | None = None):
    if page.method!='native':return
    proof=fact.evidence;lines=page.text.splitlines()
    columns=dated_columns(lines,min(s.start_line for s in spans),proof.start_line,allow_single=version>=3)
    if columns:
        if version>=3 and len(columns)==1 and (item or {}).get('source_match',{}).get('reject_shared_date_columns'):
            for line in lines[proof.start_line-1:proof.end_line]:
                tokens=list(re.finditer(pattern,line.replace('\u00a0',' ').replace('\u202f',' ')))
                if len(tokens)>1 and any(normalized_text(m[0])==normalized_text(fact.raw_value) for m in tokens):
                    raise ValueError(f'{fact.item_id}: несколько денежных колонок под общей датой; инструмент не подтверждает полный агрегат')
        possible=set()
        for line in lines[proof.start_line-1:proof.end_line]:
            for m in re.finditer(pattern,line.replace('\u00a0',' ').replace('\u202f',' ')):
                if normalized_text(m[0])!=normalized_text(fact.raw_value):continue
                center=m.start()+m.end();distance=min(abs(center-c) for _,c in columns)
                possible.update(day for day,c in columns if abs(center-c)==distance)
        if fact.start is None and possible and fact.end not in possible:
            raise ValueError(f'{fact.item_id}: исходная колонка имеет дату {sorted(map(str,possible))}, требуется {fact.end}')
        if fact.start is not None and possible and fact.end.year not in {d.year for d in possible}:
            raise ValueError(f'{fact.item_id}: число находится под другим годом')
    else:check_year_column(proof,page,fact.raw_value,pattern,fact.end.year)
    if fact.start is None and re.search(r'на начало|opening|at (?:the )?beginning',fact.original_name,re.I):
        raise ValueError(f'{fact.item_id}: начальный остаток не подменяет остаток на конец периода')


def bind_note_captions(content: str, pdf: PDFText, spans: tuple[NoteSpan, ...]):
    """Уточняет адрес/пробелы выбранной подписи, не выбирая и не меняя денежные значения."""
    import json
    data=json.loads(content);bindings=[];pages={p.number:p for p in pdf.pages}
    for row in data.get('facts',[]):
        proof=row.get('evidence',{});page=pages.get(proof.get('page'));name=row.get('original_name','')
        first,last=proof.get('start_line'),proof.get('end_line')
        if not page or page.method!='native' or type(first) is not int or type(last) is not int:continue
        regions=[s for s in spans if s.page==page.number and s.start_line<=first<=last<=s.end_line]
        if not regions or not name.strip() or re.search(r'\d',name):continue
        # Допустимы только отличия пробелов, в том числе разрыв слова в native layout.
        caption=r'(?<!\w)'+r'\s*'.join(re.escape(c) for c in name if not c.isspace())+r'(?!\w)'
        raw=r'(?<![\w.,])'+r'\s+'.join(re.escape(w) for w in row.get('raw_value','').split())+r'(?![\w.,])'
        if not row.get('raw_value','').strip():continue
        lines=page.text.splitlines();candidates=set()
        for region in regions:
            for start in range(max(region.start_line,first-2),first+1):
                for end in range(last,min(region.end_line,last+1)+1):
                    text='\n'.join(lines[start-1:end])
                    for match in re.finditer(caption,text,re.I):
                        # Сумма должна стоять на той же строке, где заканчивается подпись.
                        if re.search(raw,text[match.end():].split('\n',1)[0]):
                            candidates.add((start,end,normalized_text(match[0])))
        if not candidates:continue
        shortest=min(end-start for start,end,_ in candidates)
        candidates={c for c in candidates if c[1]-c[0]==shortest}
        if len(candidates)!=1:continue
        start,end,source_name=candidates.pop();bound={'page':page.number,'start_line':start,'end_line':end}
        if source_name==name and first==start and last==end:continue
        bindings.append({'item_id':row.get('item_id'),'period_end':row.get('period_end'),
            'model_original_name':name,'model_evidence':dict(proof),'source_original_name':source_name,'source_evidence':bound})
        row.update(original_name=source_name,evidence=bound)
    return json.dumps(data,ensure_ascii=False),bindings

"""Проверяет определение строки операционного примечания; не вычисляет финансовые факты."""

import re
from dataclasses import replace
from types import SimpleNamespace

from agent.extract.schemas import normalized_text,year_columns
from agent.extract.table_cells import numeric_line, numeric_cells


def operating_columns(lines: list[str], first: int, before: int) -> tuple[int, list[tuple[int, int]]]:
    """Ближайший отдельный заголовок годов; OCR-искажения цифр не исправляются."""
    result=(0,[])
    token=r'20\d{2}(?:\s*(?:год(?:а)?|г\.?|years?))?'
    for index in range(first-1,before-1):
        line=lines[index]
        if re.fullmatch(r'\s*'+token+r'(?:\s+'+token+r'){1,3}\s*',line,re.I):
            columns=[(int(m[0]),m.start()+m.end()) for m in re.finditer(r'20\d{2}',line)]
            if len({year for year,_ in columns})==len(columns):result=(index,columns)
    return result


def complete_depreciation_caption(row: dict, page, spans, number_format: str) -> str | None:
    """Дополняет сокращённую моделью подпись только словами того же выбранного ряда.

    Суммы, годы и адреса не выбираются заново. Заголовок соседнего ряда/подытога не подходит.
    """
    name=normalized_text(row.get('original_name','')).casefold()
    if row.get('item_id')!='d_and_a' or name not in ('амортизация','амортизационные расходы',
            'износ и амортизация','depreciation and amortisation','depreciation and amortization'):return None
    proof=row['evidence'];first,last=proof['start_line'],proof['end_line']
    if last-first>2:return None
    geometry=replace(page,text=page.layout_text) if page.method=='ocr' and page.layout_text else page
    if page.method=='ocr' and not page.layout_text:return None
    lines=page.text.splitlines();aligned=geometry.text.splitlines()
    if [normalized_text(s) for s in lines]!=[normalized_text(s) for s in aligned]:return None
    _,columns=operating_columns(aligned,min(s.start_line for s in spans),first)
    if len(columns)!=2:return None
    columns=[(str(year),center) for year,center in columns]
    address=SimpleNamespace(start_line=first,end_line=last)
    try:cells=numeric_cells(geometry,address,columns,number_format)
    except ValueError:return None
    if normalized_text(cells.get(row.get('column_header'),''))!=normalized_text(row.get('raw_value','')):return None
    selected=[]
    for n in range(first,last+1):
        try:single=numeric_cells(geometry,SimpleNamespace(start_line=n,end_line=n),columns,number_format)
        except ValueError:continue
        if single==cells:selected.append(n)
    if len(selected)!=1:return None
    n=selected[0];left=max(0,(3*columns[0][1]-columns[1][1])//4)
    caption=normalized_text(aligned[n-1][:left])
    prefix=lambda s:bool(re.match(re.escape(name)+r'(?!\w)',s.casefold()))
    if not prefix(caption):
        preceding=normalized_text(' '.join(lines[first-1:n-1]))
        if (not prefix(preceding) or preceding.endswith(':') or
                caption and not caption[0].islower()):return None
        caption=normalized_text(preceding+' '+caption)
    full=(re.search(r'основн|property|\bppe\b',caption,re.I) and re.search(r'нематериаль|intangible',caption,re.I)
          and re.search(r'прав[а-я]*\s+пользован|right.{0,8}of.{0,8}use|\brou\b',caption,re.I))
    if not full or re.search(r'\d|в том числе|из них|сегмент|including|of which|segment',caption,re.I):return None
    return caption


def verify(fact,page,spans,item,*,version=4):
    from agent.extract.note_scope import header_end
    match=item.get('source_match',{})
    depreciation=match.get('operating_depreciation_reconciliation')
    impairment=match.get('signed_operating_income_expense')
    if not (depreciation or impairment):return
    if page.method not in (('native','ocr') if version>=5 else ('native',)):
        raise ValueError('Операционное определение примечания требует подтверждённой таблицы')
    proof=fact.evidence;lines=page.text.splitlines()
    if version>=5 and page.layout_text is not None:
        if [normalized_text(line) for line in page.layout_text.splitlines()]!=[normalized_text(line) for line in lines]:
            raise ValueError('Геометрия OCR не соответствует исходным словам и физическим строкам')
    geometry=replace(page,text=page.layout_text) if version>=5 and page.method=='ocr' and page.layout_text else page
    if version>=5:
        header,columns=operating_columns(geometry.text.splitlines(),min(s.start_line for s in spans),proof.start_line)
    else:columns=year_columns(lines,proof.start_line)
    if len(columns)!=2:raise ValueError('Для операционного примечания нужны две однозначные годовые колонки')
    if version>=5:
        cells=numeric_cells(geometry,proof,[(str(year),center) for year,center in columns],fact.number_format)
        if normalized_text(cells.get(str(fact.end.year),''))!=normalized_text(fact.raw_value):
            raise ValueError('Исходное число операционного примечания не совпадает с ячейкой выбранного года')
    else:numeric_line(page,proof,[str(year) for year,_ in columns],fact.number_format)
    context=normalized_text(' '.join([*lines[:header_end(page)],
        *(line for span in spans for line in lines[span.start_line-1:span.end_line])]))
    name=normalized_text(fact.original_name).casefold()
    if depreciation:
        full=(bool(re.search(r'основн|property|\bppe\b',name)) and bool(re.search(r'нематериаль|intangible',name))
              and bool(re.search(r'прав[а-я]*\s+пользован|right.{0,8}of.{0,8}use|\brou\b',name)))
        generic=name in ('амортизация','амортизационные расходы','износ и амортизация',
                         'depreciation and amortisation','depreciation and amortization','d&a')
        # Определение должно относиться к ближайшей таблице, а не к прежней сверке в том же примечании.
        headers=[index for index,line in enumerate(lines[:proof.start_line-1])
                 if re.fullmatch(r'\s*(?:20\d{2}\s+){1,3}20\d{2}\s*',line)]
        end=header if version>=5 else headers[-1] if headers else 0
        while end and not lines[end-1].strip():end-=1
        first=end
        while first and end-first<12 and lines[first-1].strip():
            if first>header_end(page) and not any(span.start_line<=first<=span.end_line for span in spans):break
            first-=1
        introduction=normalized_text(' '.join(lines[first:end]))
        group=re.search(r'консолидированн.{0,40}операционн.{0,30}прибыл|consolidated.{0,40}operating\s+(?:profit|income)',introduction,re.I)
        nearby=normalized_text(' '.join(lines[max(0,proof.start_line-7):proof.end_line+6]))
        operating=re.search(r'операционн.{0,20}прибыл|operating\s+(?:profit|income)',nearby,re.I)
        # Полная явно перечисленная строка допустима также в общей таблице расходов.
        # Общая подпись «Амортизация» по-прежнему требует сверки консолидированной прибыли.
        expense_table=(version>=5 and full and any('operating_expenses' in s.topics for s in spans)
                       and re.search(r'коммерческие|управленческие|административные|операционные расходы|selling|administrative|operating expenses',
                                     ' '.join(s.title for s in spans),re.I)
                       and not re.search(r'сегмент|segment|себестоим|cost of sales|прекращенн|discontinued|в том числе|including',
                                         ' '.join(s.title for s in spans)+' '+introduction+' '+name+' '+
                                         ' '.join(lines[header+1:proof.start_line-1]),re.I))
        if not (expense_table or ((full or generic) and group and operating)):
            raise ValueError('Нужен полный итог амортизации в сверке консолидированной операционной прибыли; компонент или отдельный сегмент не подходит')
    if impairment:
        convention=re.search(r'операционн.{0,35}доходы\s*/\s*\(расходы\)|operating\s+income\s*/\s*\(expenses?\)',context,re.I)
        asset=re.search(r'основн|нематериаль|гудвил|внеоборотн|строительств|property|intangible|goodwill|non.current|construction',name)
        excluded=re.search(r'запас|финансов|дебитор|inventor|financial|receiv|накоплен|accumulated',name)
        if not convention or not re.search(r'обесценен|impairment',name) or not asset or excluded:
            raise ValueError('Знак обесценения требует строки внеоборотных активов в явной таблице операционных доходов/(расходов)')

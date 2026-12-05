"""Общие адреса остатков денег и изменения до/после FX; финансовые суммы не извлекает."""

import re

from agent.extract.pdf_text import Page
from agent.extract.schemas import Citation, cash_change_basis, year_columns

def cash_stock_hints(observation: dict, pages: tuple[Page, ...]) -> None:
    """Находит подписи остатков денег и подсвечивает год, без чтения денежных значений."""
    item=observation['item_id']
    if item not in ('cf_cash_opening','cf_cash_closing_gross','cf_cash_closing_after_hfs'):
        return
    pattern=r'на начало|at (?:the )?beginning' if item=='cf_cash_opening' else r'на конец|at (?:the )?end'
    candidates=[]
    for page in pages:
        if page.method!='native':continue
        lines=page.text.splitlines();rows=[]
        for n,line in enumerate(lines):
            if not re.search(pattern,line,re.I):continue
            captions=[i for i in range(max(0,n-2),n+1)
                      if re.search(r'денежн.{0,60}средств|cash.{0,40}equivalent',lines[i],re.I)
                      and (i==n or not re.search(r'\d|[-—–]\s+[-—–]\s*$',lines[i]))]
            if captions:rows.append((min(captions),n))
        if item!='cf_cash_opening' and len(rows)==2:
            middle=' '.join(lines[rows[0][1]+1:rows[1][0]])
            if not (re.search(r'за (?:минусом|вычетом)|\bless\b|\bdeduct',middle,re.I)
                    and re.search(r'продаж|held.for.sale',middle,re.I)):continue
            rows=[rows[0] if item=='cf_cash_closing_gross' else rows[1]]
        elif len(rows)!=1 or item=='cf_cash_closing_after_hfs':
            continue
        for first,last in rows:candidates.append((page,first,last))
    if len(candidates)!=1:return
    page,first,last=candidates[0];lines=page.text.splitlines()
    observation['source_row_hints']=[{'page':page.number,'start_line':first+1,'end_line':last+1}]
    columns=year_columns(lines,first+1)
    for i,(year,center) in enumerate(columns):
        if str(year)!=observation['column_header']:continue
        start=max(0,((columns[i-1][1]+center) if i else (3*center-columns[i+1][1]))//4)
        end=(center+columns[i+1][1])//4 if i+1<len(columns) else len(lines[last])
        line=lines[last]
        observation['year_column_context']={'page':page.number,'line':last+1,
            'text':line[:start]+' <SELECTED_COLUMN> '+line[start:end]+' </SELECTED_COLUMN> '+line[end:]}



def cash_change_hints(observation: dict, pages: tuple[Page, ...]) -> None:
    """Адрес и дословная подпись итога до/после FX; числа и отсутствующий итог не вычисляет."""
    if observation['item_id'] not in ('cf_cash_change','cf_cash_change_before_fx'):
        return
    candidates=[]
    for page in pages:
        if page.method!='native':continue
        lines=page.text.splitlines()
        for index,line in enumerate(lines):
            if not re.match(r'^\s*(?:чист.{0,6}(?:увелич|уменьш|сниж|измен)|net.{0,8}(?:increase|decrease|change))',line,re.I):
                continue
            text='\n'.join(lines[index:index+3])
            end=re.search(r'эквивалент[а-я]*|\bequivalents?\b',text,re.I)
            if not end:continue
            label=text[:end.end()]
            if not re.search(r'денежн.{0,15}средств|\bcash\b',label,re.I):continue
            last=index+label.count('\n')
            ref=Citation(page.number,'\n'.join(lines[index:last+1]),index+1,last+1)
            basis=cash_change_basis(ref,page)
            if basis:candidates.append((ref,label,basis))
    if len(candidates)!=1:return
    ref,label,basis=candidates[0]
    expected='after_fx' if observation['item_id']=='cf_cash_change' else 'before_fx'
    if basis!=expected:return
    observation['source_row_hints']=[{'page':ref.page,'start_line':ref.start_line,'end_line':ref.end_line}]
    observation['original_name_hints']=[' '.join(label.split())]

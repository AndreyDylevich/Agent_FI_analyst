"""Общая проверка выбранного денежного ряда и подписи; финансовые факты не создаёт."""

import re
from agent.extract.pdf_text import Page
from agent.extract.schemas import year_columns, normalized_text, parse_amount

def numeric_line(page: Page, proof, years: list[str], number_format: str) -> dict[str,str]:
    """Проверяет один выбранный ИИ денежный ряд и его годовые колонки; не извлекает факты."""
    lines=page.text.splitlines();columns=year_columns(lines,proof.start_line)
    if not {int(y) for y in years}<={y for y,_ in columns}:
        raise ValueError('Для описи нужен явный заголовок всех запрошенных годовых колонок')
    candidates=[]
    for line in lines[proof.start_line-1:proof.end_line]:
        cells={};valid=True
        for i,(year,center) in enumerate(columns):
            if str(year) not in years:continue
            left=max(0,(columns[i-1][1]+center)//4 if i else (3*center-columns[i+1][1])//4)
            right=(center+columns[i+1][1])//4 if i+1<len(columns) else len(line)
            cell=normalized_text(line[left:right])
            if cell and cell not in ('-','—','–'):
                try:parse_amount(cell,number_format)
                except ValueError:valid=False;break
            cells[str(year)]=cell
        if valid and any(cells.values()):candidates.append(cells)
    if len(candidates)!=1:
        raise ValueError('Одна позиция должна покрывать ровно один денежный ряд; нельзя объединять суммы соседних строк')
    return candidates[0]


def source_caption(name: str, quote: str) -> str | None:
    """Точная подпись; дефис в слове может быть разорван только переносом PDF."""
    if normalized_text(name).casefold() in normalized_text(quote).casefold():return name
    pattern=r'\s+'.join(re.escape(word) for word in name.split())
    pattern=re.sub(r'(?<=[A-Za-zА-Яа-яЁё])\\-(?=[A-Za-zА-Яа-яЁё])',
        lambda _:r'-(?:[ \t]*\n[ \t]*)?',pattern)
    matches=list(re.finditer(pattern,quote,re.I))
    return matches[0].group() if len(matches)==1 else None

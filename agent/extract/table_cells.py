"""Общая проверка выбранного денежного ряда и подписи; финансовые факты не создаёт."""

import re
from agent.extract.pdf_text import Page
from agent.extract.schemas import year_columns, normalized_text, parse_amount

def numeric_line(page: Page, proof, years: list[str], number_format: str) -> dict[str,str]:
    """Проверяет один выбранный ИИ денежный ряд и его годовые колонки; не извлекает факты."""
    lines=page.text.splitlines();columns=year_columns(lines,proof.start_line)
    if not {int(y) for y in years}<={y for y,_ in columns}:
        raise ValueError('Для описи нужен явный заголовок всех запрошенных годовых колонок')
    return numeric_cells(page,proof,[(str(year),center) for year,center in columns],number_format,wanted=set(years))


def numeric_cells(page: Page, proof, columns: list[tuple[str,int]], number_format: str, *, wanted=None) -> dict[str,str]:
    """Тот же контроль ряда с ключами полных дат; финансовые факты не создаёт."""
    if len(columns)<2 or len({key for key,_ in columns})!=len(columns):
        raise ValueError('Нужны разные однозначные колонки')
    lines=page.text.splitlines()
    candidates=[]
    for line in lines[proof.start_line-1:proof.end_line]:
        cells={};valid=True
        for i,(key,center) in enumerate(columns):
            if wanted is not None and key not in wanted:continue
            left=max(0,(columns[i-1][1]+center)//4 if i else (3*center-columns[i+1][1])//4)
            right=(center+columns[i+1][1])//4 if i+1<len(columns) else len(line)
            # Сдвинутый заголовок не должен разрезать число, включая пробел группировки.
            for boundary in (left,right):
                before=line[:boundary].rstrip();after=line[boundary:].lstrip()
                gap=boundary-len(before)+len(line[boundary:])-len(after)
                if before and after and before[-1].isdigit() and after[0].isdigit() and gap<2:
                    valid=False;break
            if not valid:break
            cell=normalized_text(line[left:right])
            if cell and cell not in ('-','—','–'):
                try:parse_amount(cell,number_format)
                except ValueError:valid=False;break
            cells[key]=cell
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


def check_balance_column(page: Page, proof, raw: str, end, number_format: str) -> dict | None:
    """При подтверждённой геометрии баланса проверяет полную дату, а не только год.

    Старые невыравненные/неоднозначные макеты не получают новой привязки автоматически.
    """
    from agent.extract.table_dates import balance_header
    if page.method != 'native' or proof.start_line is None:
        return
    header = balance_header(page.text.splitlines(), proof.start_line)
    if header is None or header.issue:
        return
    try:
        cells = numeric_cells(page, proof, [(str(day),center) for day,center in header.columns], number_format)
    except ValueError:
        return
    possible = sorted(day for day,value in cells.items() if normalized_text(value)==normalized_text(raw))
    if str(end) not in possible:
        raise ValueError(f'Полная дата денежной колонки {possible} не соответствует остатку на {end}; '
                         'одинаковый год не заменяет день и месяц')
    return {'column_date':str(end),
            'column_qualifiers':[{'text':text,'page':page.number,'line':line} for day,text,line in header.qualifiers if day==end],
            'header_evidence':{'page':page.number,'start_line':header.first_line,'end_line':header.last_line}}

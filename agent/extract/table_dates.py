"""Общие заголовки дат таблиц; денежные значения не выбирает."""

import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

_MONTHS={name:n for n,names in enumerate((
 ('января','january'),('февраля','february'),('марта','march'),('апреля','april'),
 ('мая','may'),('июня','june'),('июля','july'),('августа','august'),
 ('сентября','september'),('октября','october'),('ноября','november'),('декабря','december')),1) for name in names}
_MONTH='(?:'+'|'.join(_MONTHS)+')'
_FULL_DATE=re.compile(r'(?P<d>\d{1,2})\s+(?P<m>'+_MONTH+r')\s+(?P<y>20\d{2})(?:\s*г(?:ода|од|\.)?)?',re.I)
_NUMERIC_DATE=re.compile(r'(?P<d>\d{1,2})[./](?P<m>\d{1,2})[./](?P<y>20\d{2})')
_DAY_MONTH=re.compile(r'(\d{1,2})\s+('+_MONTH+r')',re.I)
_YEAR_LINE=re.compile(r'\s*(?:20\d{2}(?:\s*г(?:ода|од|\.)?)?\s*){2,4}\s*',re.I)


def rollforward_boundary(text, *, prefix=False):
    """Буквальные день/месяц остатка; год может задаваться денежной колонкой."""
    pattern=r'\s*(?:на|at|as at)\s+(?P<d>0?1|31)\s+(?P<m>января|декабря|january|december)(?:\s+(?P<y>20\d{2})(?:\s*г(?:ода|од|\.)?)?)?'
    match=re.match(pattern+r'(?=\s|$)',text,re.I) if prefix else re.fullmatch(pattern+r'\s*',text,re.I)
    if not match:return None
    result=(_MONTHS[match['m'].lower()],int(match['d']),int(match['y']) if match['y'] else None)
    return result if result[:2] in ((1,1),(12,31)) else None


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


@dataclass(frozen=True)
class BalanceHeader:
    columns: tuple[tuple[date, int], ...] = ()
    first_line: int = 0
    last_line: int = 0
    issue: str | None = None
    qualifiers: tuple[tuple[date, str, int], ...] = ()


_ISO_DATE = re.compile(r'(?P<y>20\d{2})-(?P<m>\d{2})-(?P<d>\d{2})')
_MONTH_FIRST = re.compile(r'(?P<m>' + _MONTH + r')\s+(?P<d>\d{1,2}),?\s+(?P<y>20\d{2})', re.I)
_PREFIX = re.compile(r'^\s*(?:Прим\.?|Notes?|По состоянию на|As at|As of|На)(?=\s|$)\s*', re.I)
_QUALIFIER = re.compile(r'\(?(?:пересмотрено|пересчитано|restated|revised)\)?\*?', re.I)
_YEAR_TOKEN = re.compile(r'20\d{2}(?:\s*г(?:ода|од|\.)?)?', re.I)


@lru_cache(maxsize=4096)
def _header_tokens(line):
    remaining = line
    result = []
    for kind, pattern in (('full', _ISO_DATE), ('full', _MONTH_FIRST), ('full', _FULL_DATE),
                          ('full', _NUMERIC_DATE), ('day_month', _DAY_MONTH),
                          ('year', _YEAR_TOKEN),
                          ('qualifier', _QUALIFIER)):
        for match in pattern.finditer(remaining):
            if kind=='full' and re.search(r'[ \t]{2,}',match[0]):
                # День/месяц одной колонки и год соседней могут оказаться на одной строке.
                continue
            result.append((kind, match, line[match.start():match.end()]))
            remaining = remaining[:match.start()] + ' '*(match.end()-match.start()) + remaining[match.end():]
    return result if not remaining.strip() else None


def _extended_balance_header(lines, before):
    """Строгий блок смещённых дат/пометок. Никаких денежных строк и догадок о дате."""
    tokens = [_header_tokens(line) for line in lines]
    anchor = None
    for index in range(min(before-2,len(lines)-1),-1,-1):
        row = tokens[index]
        if row and any(kind in ('year','full') for kind,_,_ in row):
            anchor = index
            break
        # Более близкий неподдержанный заголовок нельзя перескочить.
        if len(re.findall(r'20\d{2}',lines[index]))>=2:
            return False,None
    if anchor is None:
        return False,None
    first = last = anchor
    while first>0 and tokens[first-1]:first-=1
    while last+1<len(lines) and tokens[last+1]:last+=1
    parts = [(kind,match,raw,index+1) for index in range(first,last+1) for kind,match,raw in tokens[index]]
    years = [(match,index) for kind,match,_,index in parts if kind=='year']
    extended = any(kind=='qualifier' for kind,_,_,_ in parts) or len({index for _,index in years})>1
    if not extended:
        return False,None
    if last>=before-1:
        # Вызов на самой строке заголовка: дождаться полного блока, не копить ложный пробел.
        return True,None
    def issue(message):
        return True,BalanceHeader(first_line=first+1,last_line=last+1,issue=message)
    if last-first>4:
        return issue('Блок дат слишком велик для однозначной привязки')
    columns = []
    for kind,match,_,index in parts:
        if kind not in ('year','full'):continue
        center = match.start('y')+match.end('y') if kind=='full' else match.start()+match.start()+4
        columns.append((center,kind,match,index))
    columns.sort(key=lambda value:value[0])
    if len(columns)<2 or any(b[0]-a[0]<8 for a,b in zip(columns,columns[1:])):
        return issue('Нет разных горизонтальных колонок дат')
    if last+1<len(lines):
        following=lines[last+1]
        if following.lstrip().startswith('(') and len(following)-len(following.lstrip())>=columns[0][0]//2-8:
            return issue('Неизвестная пометка под датами колонок')
    def belongs(center, number):
        distances = [abs(center-column[0]) for column in columns]
        return distances[number]==min(distances) and distances.count(min(distances))==1
    result = []
    used = set()
    try:
        for number,(center,kind,match,index) in enumerate(columns):
            if kind=='full':
                month = _MONTHS[match['m'].lower()] if match['m'].lower() in _MONTHS else int(match['m'])
                day = date(int(match['y']),month,int(match['d']))
                date_center=match.start()+match.end()
            else:
                matching = [(part,line) for label,part,_,line in parts if label=='day_month'
                            and 0<=index-line<=2 and belongs(part.start()+part.end(),number)]
                if len(matching)!=1:return issue('День и месяц каждой колонки не подтверждены однозначно')
                part,line = matching[0]
                used.add((line,part.start()))
                day = date(int(match[0][:4]),_MONTHS[part[2].lower()],int(part[1]))
                # Центр всей подписи даты, включая «года», а не последних цифр года.
                date_center=min(match.start(),part.start())+max(match.end(),part.end())
            result.append((day,date_center))
    except ValueError:
        return issue('Некорректная календарная дата')
    if len(used)!=sum(kind=='day_month' for kind,_,_,_ in parts) or len({day for day,_ in result})!=len(result):
        return issue('Даты колонок повторяются или неоднозначны')
    qualifiers = []
    for kind,match,raw,index in parts:
        if kind!='qualifier':continue
        selected = [number for number in range(len(columns)) if belongs(match.start()+match.end(),number)]
        if len(selected)!=1:return issue('Пометка не связана с единственной колонкой')
        number = selected[0]
        # Пометка, пересекающая границу колонок, не приписывается ближайшей дате.
        if not belongs(2*match.start(),number) or not belongs(2*match.end(),number):
            return issue('Пометка пересекает границу колонок')
        qualifiers.append((result[number][0],raw,index))
    return True,BalanceHeader(tuple(result),first+1,last+1,qualifiers=tuple(qualifiers))


def balance_header(lines: list[str], before: int) -> BalanceHeader | None:
    """Ближайший явный заголовок полных дат, без заимствования даты старой таблицы.

    Префикс примечания заменяется пробелами: координаты денежных колонок сохраняются.
    Повторяющиеся даты и квалификаторы требуют отдельного разбора; год не заменяет дату.
    """
    cleaned = []
    for line in lines:
        for _ in range(2):
            match = _PREFIX.match(line)
            if not match:
                break
            line = ' ' * match.end() + line[match.end():]
        cleaned.append(line)

    handled,extended = _extended_balance_header(cleaned,before)
    if handled:
        return extended

    def finish(columns, first, last):
        if len(columns) < 2 or len({day for day, _ in columns}) != len(columns):
            return BalanceHeader(first_line=first, last_line=last, issue='Даты колонок повторяются или неоднозначны')
        return BalanceHeader(tuple(columns), first, last)

    for index in range(min(before - 2, len(cleaned) - 1), -1, -1):
        line = cleaned[index]
        years = list(re.finditer(r'20\d{2}', line))
        if len(years) < 2:
            continue
        for pattern in (_ISO_DATE, _MONTH_FIRST, _FULL_DATE, _NUMERIC_DATE):
            matches = list(pattern.finditer(line))
            if len(matches) >= 2:
                if pattern.sub('', line).strip():
                    return BalanceHeader(first_line=index + 1, last_line=index + 1,
                                         issue='Подпись дат содержит дополнительные квалификаторы')
                try:
                    columns = [(date(int(m['y']), _MONTHS[m['m'].lower()] if pattern in (_MONTH_FIRST, _FULL_DATE)
                                     else int(m['m']), int(m['d'])), m.start('y') + m.end('y')) for m in matches]
                except ValueError:
                    return BalanceHeader(first_line=index + 1, last_line=index + 1, issue='Некорректная календарная дата')
                return finish(columns, index + 1, index + 1)
            if matches and not line[:matches[0].start()].strip():
                return BalanceHeader(first_line=index + 1, last_line=index + 1, issue='Неполные подписи дат колонок')
        if not line[:years[0].start()].strip():
            if not _YEAR_LINE.fullmatch(line):
                return BalanceHeader(first_line=index + 1, last_line=index + 1, issue='Подпись годов неоднозначна')
            month_rows = [text for text in cleaned[max(0,index-2):index] if _DAY_MONTH.search(text)]
            if not month_rows or len(list(_DAY_MONTH.finditer(month_rows[-1]))) != len(years) or _DAY_MONTH.sub('',month_rows[-1]).strip():
                return BalanceHeader(first_line=index + 1, last_line=index + 1,
                                     issue='Полная дата каждой колонки не подтверждена')
            try:
                columns = dated_columns(cleaned, max(1, index - 1), index + 2)
            except ValueError:
                columns = None
            if not columns:
                return BalanceHeader(first_line=index + 1, last_line=index + 1, issue='День и месяц колонок не подтверждены')
            return finish(columns, max(1, index - 1), index + 1)
    return None

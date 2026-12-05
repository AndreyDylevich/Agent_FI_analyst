"""Общие заголовки дат таблиц; денежные значения не выбирает."""

import re
from dataclasses import dataclass
from datetime import date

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


@dataclass(frozen=True)
class BalanceHeader:
    columns: tuple[tuple[date, int], ...] = ()
    first_line: int = 0
    last_line: int = 0
    issue: str | None = None


_ISO_DATE = re.compile(r'(?P<y>20\d{2})-(?P<m>\d{2})-(?P<d>\d{2})')
_MONTH_FIRST = re.compile(r'(?P<m>' + _MONTH + r')\s+(?P<d>\d{1,2}),?\s+(?P<y>20\d{2})', re.I)
_PREFIX = re.compile(r'^\s*(?:Прим\.?|Notes?|По состоянию на|As at|As of|На)(?=\s|$)\s*', re.I)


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

"""Строгий контракт извлечения: исходные числа/цитаты; статусы, единицы и расчёты проверяет Python."""

import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from agent.extract.pdf_text import Page
from agent.config import is_stock, opening_stock, source_forms
from agent.metrics.data import UNIT_MULTIPLIERS, normalize_money
from agent.metrics.engine import Period

VERSION = 16


def _object(properties: dict) -> dict:
    return {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False}


STRING = {'type': 'string'}
NULLABLE_STRING = {'type': ['string', 'null']}
CITATION = _object({'page': {'type': 'integer'}, 'start_line': {'type': 'integer'}, 'end_line': {'type': 'integer'}})


def extraction_schema(item_ids: list[str], *, stock_only: bool = False, flow_only: bool = False,
                      page_numbers: list[int] | None = None) -> dict:
    """Схема выдачи модели; денежные значения обязательно строки, не JSON float."""
    reference = _object({**CITATION['properties'], 'page': {'type':'integer','enum':page_numbers}}) if page_numbers else CITATION
    fact = _object({'item_id': {'type': 'string', 'enum': item_ids}, 'original_name': STRING,
                    'raw_value': {'type': 'string', 'pattern': r'^[-+−(]?[0-9][0-9 ,.()]*$'},
                    'number_format': {'type': 'string', 'enum': ['space_grouped_decimal', 'comma_grouped_dot_decimal']},
                    'unit': {'type': 'string', 'enum': list(UNIT_MULTIPLIERS)},
                    'unit_evidence': reference, 'evidence': reference,
                    'column_header': {'type': 'string', 'pattern': '^20[0-9]{2}$'},
                    'period_start': {'type': 'null'} if stock_only else (STRING if flow_only else NULLABLE_STRING), 'period_end': STRING,
                    'period_type': {'type': 'string', 'enum': ['AT_DATE'] if stock_only else (['FY', 'Q1', 'H1', '9M'] if flow_only else ['AT_DATE', 'FY', 'Q1', 'H1', '9M'])},
                    'statement': {'type': 'string', 'enum': ['balance', 'income', 'cash_flow', 'notes', 'equity']},
                    'cash_flow_section': {'type': ['string', 'null'],
                                          'enum': [None, 'operating', 'investing', 'financing', 'mixed']}})
    return _object({'ticker': STRING, 'entity_name': STRING, 'identity_evidence': reference,
                    'standard': {'type': 'string', 'enum': ['IFRS']}, 'standard_evidence': reference,
                    'scope': {'type': 'string', 'enum': ['group']}, 'scope_evidence': reference,
                    'currency': {'type': 'string', 'enum': ['RUB']}, 'currency_evidence': reference,
                    'period_start': STRING, 'period_end': STRING,
                    'period_type': {'type': 'string', 'enum': ['FY', 'Q1', 'H1', '9M']},
                    'period_evidence': reference, 'facts': {'type': 'array', 'items': fact},
                    'warnings': {'type': 'array', 'items': STRING}})


def normalized_text(text: str) -> str:
    """Нормализуется только пробельное оформление; цифры, знаки и буквы не исправляются."""
    return ' '.join(text.split())


def period_is_cited(quote: str, period: Period) -> bool:
    """Год без даты/длительности не подтверждает окно отчётности."""
    text = normalized_text(quote).lower()
    month = {3: r'март[а-я]*|march', 6: r'июн[а-я]*|june', 9: r'сентябр[а-я]*|september',
             12: r'декабр[а-я]*|december'}[period.end.month]
    end = period.end
    date_pattern = rf'{end.day}\s*(?:{month})\s*{end.year}|{end.day}[./]0?{end.month}[./]{end.year}'
    duration = {'Q1': r'3\s+месяц|три\s+месяц|three.month|первый квартал',
                'H1': r'6\s+месяц|шесть\s+месяц|six.month|полугод',
                '9M': r'9\s+месяц|девять\s+месяц|nine.month',
                'FY': rf'за\s+{end.year}\s*год|годов|год.{{0,15}}закончивш|year ended'}[period.kind]
    return (bool(re.search(date_pattern, text)) or str(end.year) in text) and bool(re.search(duration, text))


def source_context(pages: tuple[Page, ...], *, ticker: str, period: Period,
                   entity_token: str, line_items: dict) -> dict:
    """Подбирает дословные адреса явных метаданных. Финансовые строки и числа здесь не извлекаются.

    Кандидаты проходят тот же валидатор, что ответ модели. Ненайденный/неоднозначный контекст
    остаётся задачей модели, а не дополняется предположениями.
    """
    candidates = {}
    patterns = {'identity_evidence': re.escape(entity_token),
                'standard_evidence': r'мсфо|\bifrs\b|международн.{0,30}стандарт.{0,45}финансов.{0,25}отчет|international financial reporting',
                'scope_evidence': r'консолидир|consolidated|групп|group|и (?:его |ее |её )?дочерни|and.{0,15}subsidiar',
                'currency_evidence': r'руб|rouble|ruble|\bRUB\b'}
    for page in pages:
        if page.method == 'unreadable':
            continue
        lines = page.text.splitlines()
        for index,line in enumerate(lines):
            for key,pattern in patterns.items():
                if key not in candidates and re.search(pattern,line,re.I):
                    first = index
                    if key=='identity_evidence' and index and re.search(r'\bПАО\b|\bPJSC\b|публичное акционерное',lines[index-1],re.I):
                        first = index-1
                    candidates[key] = {'page':page.number,'start_line':first+1,'end_line':index+1}
                    if key=='identity_evidence':
                        candidates['entity_name'] = normalized_text('\n'.join(lines[first:index+1]))
            if 'period_evidence' not in candidates:
                # Заголовок длительности и дата могут занимать соседние строки.
                last = min(index+4,len(lines))
                if period_is_cited('\n'.join(lines[index:last]),period):
                    candidates['period_evidence'] = {'page':page.number,'start_line':index+1,'end_line':last}
    root = {'ticker':ticker,'standard':'IFRS','scope':'group','currency':'RUB',
            'period_start':str(period.start),'period_end':str(period.end),'period_type':period.kind,
            **candidates}
    try:
        parse_extraction(json.dumps({**root,'facts':[],'warnings':[]},ensure_ascii=False),pages,
                         ticker=ticker,period=period,entity_token=entity_token,line_items=line_items)
    except (ValueError,TypeError,KeyError):
        return {}
    return root


def _date_match(text: str, day: date):
    """Адрес даты, без извлечения денежных чисел из строки."""
    months={3:r'март[а-я]*|march',6:r'июн[а-я]*|june',9:r'сентябр[а-я]*|september',
            12:r'декабр[а-я]*|december'}
    year=r'\s*'.join(str(day.year))
    word=rf'\b0?{day.day}\s+(?:{months.get(day.month,"(?!)")})\s+{year}\b'
    numeric=rf'\b0?{day.day}[./]0?{day.month}[./]{year}\b|\b{day.isoformat()}\b'
    return re.search(word+'|'+numeric,text,re.I)


def date_is_cited(text: str, day: date) -> bool:
    """Дата остатка в подписи строки; пробелы между глифами года не изменяют оригинал PDF."""
    return bool(_date_match(text,day))


def dated_row_label(text: str, day: date) -> str | None:
    """Копирует подпись до конца даты; денежные колонки остаются задачей ИИ."""
    match=_date_match(text,day)
    if not match or not re.match(r'^\s*(?:сальдо|остаток|balance|as at|at\b|на\b|\d{1,2}\s)',text,re.I):
        return None
    suffix=re.match(r'\s+года|\s+г\.',text[match.end():],re.I)
    return text[:match.end()+(suffix.end() if suffix else 0)].strip()


def cash_change_basis(evidence, page: Page) -> str | None:
    """Положение строки относительно явно подписанного валютного эффекта, без чтения/сумм чисел."""
    first,last=evidence.start_line,evidence.end_line
    if first is None:
        position=page.text.find(evidence.quote)
        if position<0:return None
        first=page.text[:position].count('\n')+1
        last=first+evidence.quote.count('\n')
    lines=page.text.splitlines()
    pattern=r'(?:влияни|эффект|effect).{0,50}(?:курс|валют|exchange|currency)'
    fx=[n for n in range(max(1,first-12),min(len(lines),last+12)+1)
        if re.search(pattern,lines[n-1],re.I)]
    if len(fx)!=1:return None
    if fx[0]<first:return 'after_fx'
    if fx[0]>last:return 'before_fx'
    return None


def cash_flow_profit_base(name: str) -> str | None:
    """Классифицирует только подпись исходной базы CFO, не читая финансовые числа."""
    name=normalized_text(name).casefold()
    # A qualified subtotal is a different scope/definition, even when it contains
    # the words "profit for the year". It needs its own reviewed source mapping.
    if re.search(r'продолжающ|прекращ[её]н|continuing|discontinued|скорректир|adjusted|нормализ|normali[sz]ed|attributable|приходящ|относящ.{0,18}акционер',name):
        return None
    if re.search(r'(?:прибыл|убыт|profit|loss).{0,35}(?:до.{0,10}(?:налог|налогооблож)|before.{0,10}(?:income.?tax|tax))',name):
        return 'cf_starting_profit_before_tax'
    if re.search(r'операционн.{0,12}(?:прибыл|убыт)|(?:прибыл|убыт).{0,12}от операционн|operating.{0,8}(?:profit|loss)',name):
        return 'cf_starting_operating_profit'
    if re.search(r'чист.{0,12}(?:прибыл|убыт)|(?:прибыл|убыт).{0,15}за (?:год|период)|net.{0,8}(?:profit|loss)|(?:profit|loss) for (?:the )?(?:period|year)',name):
        return 'cf_starting_net_profit'
    return None


def depreciation_asset_groups(text: str) -> tuple[bool,bool]:
    """Явные группы активов в подписи амортизации; не определяет охват операций."""
    rou=r'прав[а-я]*\s+пользован|right[\s-]*of[\s-]*use|\brou\b'
    assets=r'основн|нематериаль|\bОС\b|\bНМА\b|property|intangible|\bPPE\b'
    return bool(re.search(assets,normalized_text(text),re.I)),bool(re.search(rou,normalized_text(text),re.I))


def depreciation_is_component(name: str, evidence, page: Page) -> bool:
    """Частичный состав по подписи и соседней строке ROU; денежные числа не читает."""
    assets,rou=depreciation_asset_groups(name)
    if rou and not assets:
        return True
    if rou or not assets:
        return False
    first,last=evidence.start_line,evidence.end_line
    if first is None:
        position=page.text.find(evidence.quote)
        if position<0:return False
        first=page.text[:position].count('\n')+1
        last=first+evidence.quote.count('\n')
    # Широкая цитата может включать обе строки. Ищем соседей именно подписи,
    # чтобы присутствие ROU в другом ряду не превращало выбранный компонент в итог.
    caption=re.search(r'\s+'.join(re.escape(word) for word in name.split()),evidence.quote,re.I)
    if caption:
        first,last=(first+evidence.quote[:caption.start()].count('\n'),
                    first+evidence.quote[:caption.end()].count('\n'))
    lines=page.text.splitlines()
    for index in range(max(0,first-4),min(len(lines),last+3)):
        if first<=index+1<=last:
            continue
        if not re.search(r'амортизац|износ|depreciat|amorti',lines[index],re.I):
            continue
        if depreciation_asset_groups(' '.join(lines[index:index+2]))[1]:
            return True
    return False


def parse_amount(raw: str, number_format: str = 'space_grouped_decimal') -> Decimal:
    """Скобки/минус и пробелы тысяч сохраняют смысл; прочерк не является числом."""
    text = normalized_text(raw).replace('−', '-')
    if text.startswith('(') and text.endswith(')'):
        text = '-'+text[1:-1].strip()
    if number_format == 'comma_grouped_dot_decimal_native_spacing':
        # Только объявленный новый формат native-ячейки; исходный raw не меняется.
        if ' ' in text and (',' not in text or re.search(r'(?<!\d) | (?!\d)',text)):
            raise ValueError('Неоднозначные пробелы в native-числе с запятыми тысяч')
        text=text.replace(' ','')
        if not re.fullmatch(r'[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?',text):
            raise ValueError('Native-запись не соответствует полным группам тысяч')
        return Decimal(text.replace(',',''))
    if number_format == 'comma_grouped_dot_decimal':
        if not re.fullmatch(r'[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?', text):
            raise ValueError('Число не соответствует заявленному формату с запятыми тысяч')
        return Decimal(text.replace(',', ''))
    if number_format != 'space_grouped_decimal':
        raise ValueError('Неизвестный формат числа')
    if not re.fullmatch(r'[+-]?(?:\d{1,3}(?: \d{3})+|\d+)(?:[.,]\d+)?', text):
        raise ValueError('Исходное значение не является однозначным числом')
    if re.search(r'[.,]\d{3}$', text):
        raise ValueError('Неоднозначный разделитель: три знака могут означать тысячи')
    return Decimal(text.replace(' ', '').replace(',', '.'))


def _keys(data: dict, names: set[str]) -> None:
    if not isinstance(data, dict) or set(data) != names:
        raise ValueError('Ответ не соответствует строгой схеме полей')


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Повторяющийся ключ JSON')
        result[key] = value
    return result


@dataclass(frozen=True)
class Citation:
    page: int
    quote: str
    start_line: int | None = None
    end_line: int | None = None


def citation(data: dict, pages: dict[int, Page], *, max_lines: int = 20, max_chars: int = 4000) -> Citation:
    """Новая модель возвращает адрес строк, текст копируется Python; старые ответы проверяются дословно."""
    if isinstance(data,dict) and set(data)=={'page','start_line','end_line'}:
        number,first,last=data['page'],data['start_line'],data['end_line']
        if any(type(value) is not int for value in (number,first,last)) or number not in pages or pages[number].method=='unreadable':
            raise ValueError('Ссылка на отсутствующую/нечитаемую страницу или нецелые номера строк')
        lines=pages[number].text.splitlines()
        if not 1<=first<=last<=len(lines) or last-first+1>max_lines:
            raise ValueError(f'Страница {number}: неверный диапазон строк {first}–{last}, доступно {len(lines)}, максимум в цитате {max_lines}')
        quote='\n'.join(lines[first-1:last])
        if not quote.strip() or len(quote)>max_chars:
            raise ValueError('Диапазон не содержит короткой непустой цитаты')
        return Citation(number,quote,first,last)
    _keys(data, {'page', 'quote'})
    number, quote = data['page'], data['quote']
    if type(number) is not int or number not in pages or pages[number].method == 'unreadable':
        raise ValueError('Цитата ссылается на отсутствующую/нечитаемую страницу')
    if not isinstance(quote, str) or not quote.strip() or len(quote) > max_chars:
        raise ValueError('Нужна непустая короткая цитата')
    if normalized_text(quote) not in normalized_text(pages[number].text):
        matches = [n for n, page in pages.items() if normalized_text(quote) in normalized_text(page.text)]
        hint = f'; точное совпадение на странице {matches[0]}' if len(matches) == 1 else ''
        raise ValueError(f'Цитата не найдена на странице {number}{hint}')
    # Восстанавливаем исходные пробелы PDF: межколоночный промежуток нельзя принять за разделитель тысяч.
    pattern = r'\s+'.join(re.escape(part) for part in quote.split())
    original = re.search(pattern, pages[number].text)
    if original is None:
        raise ValueError('Не удалось восстановить исходный фрагмент страницы')
    return Citation(number, original.group())


def year_columns(lines: list[str], before_line: int) -> list[tuple[int, int]]:
    """Годы и удвоенные центры колонок ближайшего явного заголовка; суммы не читает."""
    columns = []
    for line in lines[:before_line-1]:
        if re.fullmatch(r'\s*(?:(?:Прим\.?|Notes?)\s+)?(?:20\d{2}\s+){1,3}20\d{2}\s*', line, re.I):
            found = [(int(m[0]), m.start()+m.end()) for m in re.finditer(r'20\d{2}', line)]
            if len({y for y, _ in found}) == len(found):
                columns = found
    return columns


def check_year_column(evidence: Citation, page: Page, raw: str, number_pattern: str, year: int) -> None:
    """Проверяет выбранное ИИ число под явным годом; суммы не извлекает, OCR не трактует."""
    if page.method != 'native' or evidence.start_line is None:
        return
    lines = page.text.splitlines()
    columns = year_columns(lines, evidence.start_line)
    if not columns:
        return
    possible = set()
    for line in lines[evidence.start_line-1:evidence.end_line]:
        for match in re.finditer(number_pattern, line.replace('\u00a0', ' ').replace('\u202f', ' ')):
            if normalized_text(match[0]) != normalized_text(raw):
                continue
            position = match.start()+match.end()
            distance = min(abs(position-center) for _, center in columns)
            possible.update(y for y, center in columns if abs(position-center) == distance)
    if possible and year not in possible:
        raise ValueError(f'Число {raw!r} находится под годом {sorted(possible)}, а требуется колонка {year}. '
                         'Проверь column_header; для начального остатка год колонки отличается от даты остатка. '
                         'Выбери исходное число нужной колонки, ничего не вычисляй.')


@dataclass(frozen=True)
class ExtractedFact:
    item_id: str
    original_name: str
    raw_value: str
    number_format: str
    value: Decimal
    normalized: Decimal
    unit: str
    start: date | None
    end: date
    period_type: str
    statement: str
    evidence: Citation
    unit_evidence: Citation
    column_header: str
    cash_flow_section: str | None
    from_ocr: bool
    model_raw_value: str | None = None
    model_observation_key: str | None = None


@dataclass(frozen=True)
class Extraction:
    context: dict
    facts: tuple[ExtractedFact, ...]
    warnings: tuple[str, ...]


def ocr_caption_is_cited(name: str, quote: str) -> bool:
    """Только одна замена буквы в длинной подписи OCR; цифры, вставки и удаления запрещены."""
    target=normalized_text(name).casefold();text=normalized_text(quote).casefold()
    if len(re.findall(r'[a-zа-яё]',target))<12 or re.search(r'\d',target):return False
    found=set()
    for start in range(len(text)-len(target)+1):
        end=start+len(target)
        if start and text[start-1].isalnum() or end<len(text) and text[end].isalnum():continue
        candidate=text[start:end]
        different=[(a,b) for a,b in zip(target,candidate) if a!=b]
        if len(different)!=1 or not all(a.isalpha() and b.isalpha() for a,b in different):continue
        offset=next(i for i,(a,b) in enumerate(zip(target,candidate)) if a!=b)
        first=offset;last=offset+1
        while first and target[first-1].isalpha():first-=1
        while last<len(target) and target[last].isalpha():last+=1
        if last-first>=5:found.add(candidate)
    return len(found)==1


def parse_extraction(content: str, pages: tuple[Page, ...], *, ticker: str, period: Period,
                     entity_token: str, line_items: dict, unlabelled_sources: tuple[dict, ...] = (),
                     source_observation_validator=None) -> Extraction:
    """Проверяет структуру, источники и периоды. Совпадение цитаты не доказывает выбор колонки."""
    def reject_float(value):
        raise ValueError('JSON float/NaN запрещены')
    data = json.loads(content, object_pairs_hook=_unique_object, parse_float=reject_float, parse_constant=reject_float)
    schema = extraction_schema(list(line_items))
    _keys(data, set(schema['properties']))
    by_number = {p.number: p for p in pages}
    if len(by_number) != len(pages):
        raise ValueError('Повтор физического номера страницы')
    if data['ticker'] != ticker or data['standard'] != 'IFRS' or data['scope'] != 'group' or data['currency'] != 'RUB':
        raise ValueError('Компания/стандарт/охват/валюта не совпадают с ожидаемыми')
    if (data['period_start'], data['period_end'], data['period_type']) != (period.start.isoformat(), period.end.isoformat(), period.kind):
        raise ValueError('Отчётный период не совпадает с ожидаемым')
    contexts = {key: citation(data[key], by_number) for key in ('identity_evidence', 'standard_evidence',
                 'scope_evidence', 'currency_evidence', 'period_evidence')}
    identity = normalized_text(contexts['identity_evidence'].quote).casefold()
    if not isinstance(data['entity_name'], str) or not data['entity_name'].strip():
        raise ValueError('Не извлечено название компании')
    if entity_token.casefold() not in identity or normalized_text(data['entity_name']).casefold() not in identity:
        raise ValueError('Название компании не подтверждено титулом')
    if not re.search(r'мсфо|\bifrs\b|международн.{0,30}стандарт.{0,45}финансов.{0,25}отчет|international financial reporting', contexts['standard_evidence'].quote, re.I|re.S):
        raise ValueError('Нет явного подтверждения МСФО')
    if not re.search(r'консолидир|consolidated|групп|group|и (?:его |ее |её )?дочерни|and.{0,15}subsidiar', contexts['scope_evidence'].quote, re.I):
        raise ValueError('Нет подтверждения группового охвата')
    if not re.search(r'руб|rouble|ruble|RUB', contexts['currency_evidence'].quote, re.I):
        raise ValueError('Нет подтверждения валюты RUB')
    if not period_is_cited(contexts['period_evidence'].quote, period):
        raise ValueError('Окно отчётного периода не подтверждено датой/длительностью')
    if not isinstance(data['facts'], list) or len(data['facts']) > 250:
        raise ValueError('Нужен ограниченный список исходных значений')
    facts, seen, caption_errors = [], set(), []
    units = {'руб.': r'(?<!тыс\. )(?<!млн )рубл|\broubles\b|\brubles\b',
             'тыс. руб.': r'тыс|thousand', 'млн руб.': r'миллион|млн|million'}
    for row in data['facts']:
        _keys(row, set(schema['properties']['facts']['items']['properties']))
        item_id = row['item_id']
        if item_id not in line_items:
            raise ValueError('Неизвестная каноническая статья')
        item = line_items[item_id]
        evidence, unit_evidence = citation(row['evidence'], by_number), citation(row['unit_evidence'], by_number)
        if item_id in ('cf_cash_closing_gross','cf_cash_closing_after_hfs') and evidence.start_line is not None:
            lines=by_number[evidence.page].text.splitlines()
            deductions=[n for n,line in enumerate(lines,1)
                        if re.search(r'за (?:минусом|вычетом)|\bless\b|\bdeduct',line,re.I)
                        and re.search(r'продаж|held.for.sale',' '.join(lines[n-1:n+2]),re.I)]
            closing=[n for n,line in enumerate(lines,1)
                     if re.search(r'на конец|at (?:the )?end',line,re.I)]
            if (len(deductions)==1 and any(n<deductions[0] for n in closing)
                    and any(n>deductions[0] for n in closing)):
                correct=(evidence.end_line<deductions[0] if item_id=='cf_cash_closing_gross'
                         else evidence.start_line>deductions[0])
                if not correct:
                    raise ValueError(f'{item_id}: выбрана строка по другую сторону исключения денег активов для продажи. '
                                     'gross — до исключения, after_hfs — после; совпадение сумм не заменяет выбор строки.')
        if item_id in ('cf_cash_change','cf_cash_change_before_fx'):
            expected='after_fx' if item_id=='cf_cash_change' else 'before_fx'
            if cash_change_basis(evidence,by_number[evidence.page])!=expected:
                raise ValueError(f'{item_id}: положение строки до/после валютного эффекта не подтверждает определение статьи; '
                                 'выбери правильную статью, не вычисляй новый итог и не включай валютную строку в ту же evidence')
        name, raw, unit = row['original_name'], row['raw_value'], row['unit']
        source_bound = bool(source_observation_validator and source_observation_validator(row,evidence))
        amount_evidence=evidence.quote
        if row['statement']=='equity' and item.get('date_role') in ('period_opening','period_closing','equity_january_opening'):
            expected_date=date.fromisoformat(row['period_end'])
            dated_lines=[line for line in evidence.quote.splitlines() if date_is_cited(line,expected_date)]
            if not dated_lines and source_bound:dated_lines=evidence.quote.splitlines()
            if not dated_lines:
                raise ValueError(f'{item_id}: цитата должна содержать строку САЛЬДО на дату {expected_date}; начало и конец разных годовых блоков нельзя подменять')
            # Чужая строка внутри широкого диапазона цитаты не доказывает число нужной даты.
            amount_evidence='\n'.join(dated_lines)
        unnamed = (name == '' and item.get('allow_unlabelled_source') is True
                   and not re.search(r'[A-Za-zА-Яа-яЁё]', evidence.quote)
                   and any(all(source.get(key) == row.get(key) for key in
                               ('item_id', 'statement', 'period_start', 'period_end', 'evidence'))
                           for source in unlabelled_sources))
        if not ((isinstance(name, str) and (name.strip() or unnamed))
                and all(isinstance(v, str) and v.strip() for v in (raw, row['column_header']))):
            raise ValueError(f'{item_id}: нужны непустая исходная подпись строки, число и год колонки. '
                             'Если отдельной подтверждённой строки нет, пропусти факт; в компактном ответе верни null.')
        if raw.strip() in ('-','—','–','n/a','N/A'):
            raise ValueError(f'{item_id}: прочерк не является числовым фактом. Пропусти эту запись facts, не заменяй нулём')
        quote = normalized_text(amount_evidence)
        if row['number_format'] == 'comma_grouped_dot_decimal':
            body = r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?'
        else:
            body = r'(?:\d{1,3}(?: \d{3})+|\d+)(?:[.,]\d+)?'
        number_pattern = r'(?<![\w.,])(?:\( *' + body + r' *\)|[+\-−]?' + body + r')(?![\w.,])'
        original_numbers = amount_evidence.replace('\u00a0', ' ').replace('\u202f', ' ')
        tokens = [match.group() for match in re.finditer(number_pattern, original_numbers)]
        model_raw = raw
        if normalized_text(raw) not in tokens:
            # Модель иногда меняет (55) на -55. Восстанавливаем ИСХОДНЫЙ токен только при
            # точном совпадении Decimal со знаком и единственном варианте записи в цитате.
            # 55 вместо (55), обрезанное число и неясный формат по-прежнему отклоняются.
            amount = parse_amount(raw,row['number_format'])
            matches = set()
            for token in tokens:
                try:
                    if parse_amount(token,row['number_format'])==amount:
                        matches.add(token)
                except ValueError:
                    continue
            if len(matches)==1:
                raw = matches.pop()
        caption_exact=normalized_text(name).casefold() in quote.casefold()
        caption_ocr=(not caption_exact and by_number[evidence.page].method=='ocr'
                     and ocr_caption_is_cited(name,quote))
        if not caption_exact and not caption_ocr:
            nearby=''
            if evidence.start_line is not None:
                lines=by_number[evidence.page].text.splitlines()
                first=max(1,evidence.start_line-2);last=min(len(lines),evidence.end_line+1)
                nearby=' Рядом в исходнике: '+'\n'.join(f'L{n:03d}|{lines[n-1]}' for n in range(first,last+1))[:1200]
            caption_errors.append(f'{item_id} / {row["column_header"]}: original_name {name!r} отсутствует в цитате. '
                                  'Скопируй дословную подпись из evidence без добавленных слов. '
                                  'Включи все строки подписи и строку числа в evidence. '
                                  'Если отдельной исходной строки нет, верни null под соответствующим ключом observations.'+nearby)
            continue
        if normalized_text(raw) not in tokens:
            raise ValueError(f'{item_id}: подпись/число {raw!r} отсутствуют в цитате строки; скопируй исходную запись целиком')
        if not source_bound and normalized_text(row['column_header']).casefold() not in normalized_text(by_number[evidence.page].text).casefold():
            raise ValueError(f"{item_id}: фрагмент заголовка колонки не найден; используй дословный фрагмент с годом, например '2025', не собирай дату из разнесённых строк")
        if unit not in units or not re.search(units[unit], unit_evidence.quote, re.I):
            raise ValueError('Единица не подтверждена цитатой')
        if (re.search(r'\busd\b|\beur\b|доллар|евро',unit_evidence.quote,re.I)
                and not re.search(r'руб|\brub\b|rubl|roubl',unit_evidence.quote,re.I)):
            raise ValueError('Единица строки выражена в иностранной валюте, а не RUB')
        if unit == 'руб.' and re.search(r'тыс|миллион|млн|thousand|million', unit_evidence.quote, re.I):
            raise ValueError('Исходный масштаб не равен рублям')
        if item_id=='interest_paid' and re.search(r'за вычетом.{0,160}(?:капитал|стоимост)|(?:net of|excluding).{0,160}capital',quote,re.I):
            raise ValueError('interest_paid: частичный платёж за вычетом капитализированных процентов нельзя считать полным; пропусти факт и укажи ограничение')
        if item_id in ('cf_starting_net_profit','cf_starting_operating_profit','cf_starting_profit_before_tax') and cash_flow_profit_base(name)!=item_id:
            raise ValueError(f'{item_id}: подпись не подтверждает выбранную базу CFO; чистая, операционная и доналоговая прибыль сохраняются раздельно')
        if item_id=='cf_depreciation_all_operations' and depreciation_is_component(name,evidence,by_number[evidence.page]):
            raise ValueError('cf_depreciation_all_operations: выбран компонент амортизации ОС/НМА или ROU '
                             'вместо отдельно раскрытого полного итога. '
                             'Сохрани компоненты раздельно; не выдавай один компонент или их вычисленную сумму за исходный итог')
        if item_id in ('cf_depreciation_ppe_intangibles','cf_depreciation_rou'):
            assets,rou=depreciation_asset_groups(evidence.quote)
            name_assets,name_rou=depreciation_asset_groups(name)
            different_name_group=(name_rou if item_id=='cf_depreciation_ppe_intangibles' else name_assets)
            different_quote_group=(rou if item_id=='cf_depreciation_ppe_intangibles' else assets)
            if (different_name_group or different_quote_group
                    and not depreciation_is_component(name,evidence,by_number[evidence.page])):
                raise ValueError(f'{item_id}: исходная подпись содержит другую группу активов; '
                                 'полный итог амортизации не подменяет отдельный компонент')
        value = parse_amount(raw, row['number_format'])
        source_rule = item.get('source_match', {})
        if source_rule.get('reject_partial_maturity') and partial_maturity_caption(name):
            raise ValueError(f'{item_id}: одна срочность не подтверждает полный агрегат краткосрочной и долгосрочной частей')
        if source_rule.get('caption_amount_same_row') and not caption_amount_same_row(name,evidence,raw):
            raise ValueError(f'{item_id}: подпись должна заканчиваться на строке выбранного денежного значения, не на заголовке раздела/группы')
        if (source_rule.get('caption_required') and not re.search(source_rule['caption_required'], name, re.I)
                or source_rule.get('exact_caption_forbidden') and re.search(source_rule['exact_caption_forbidden'], name, re.I)):
            raise ValueError(f'{item_id}: подпись не подтверждает денежное определение статьи')
        if (source_rule.get('value_sign') == 'nonnegative' and value < 0
                or source_rule.get('value_sign') == 'nonpositive' and value > 0):
            raise ValueError(f'{item_id}: знак исходного значения не подтверждает направление платежа')
        if item_id == 'income_tax' and value > 0 and not re.search(r'расход|expense|charge', name, re.I):
            raise ValueError('Положительная нейтральная строка налога не подтверждает расход; проверь налоговый доход')
        if item_id == 'income_tax_benefit' and value < 0:
            raise ValueError('Отрицательная строка не подтверждает положительный налоговый доход')
        start = date.fromisoformat(row['period_start']) if row['period_start'] is not None else None
        end = date.fromisoformat(row['period_end'])
        column_year = end.year + 1 if opening_stock(item) else end.year
        if end > period.end or str(column_year) not in row['column_header']:
            raise ValueError(f'{item_id}: дата {end} требует года колонки {column_year}; проверь reporting_windows/cash_stock_dates')
        if row['statement'] in ('balance', 'income', 'cash_flow'):
            try:
                check_year_column(evidence, by_number[evidence.page], raw, number_pattern, column_year)
                if row['statement']=='balance':
                    from agent.extract.table_cells import check_balance_column
                    from agent.extract.balance_sections import check_section
                    check_balance_column(by_number[evidence.page], evidence, raw, end, row['number_format'])
                    check_section(by_number.values(), evidence, item, name)
            except ValueError as error:
                raise ValueError(f'{item_id}: {error}') from None
        if is_stock(item) != (start is None):
            raise ValueError('Остаток/поток не соответствует периоду статьи')
        if item.get('date_role'):
            windows = (period, period.shift_years(-1))
            literal_start=item.get('date_role') in ('literal_period_start','equity_january_opening')
            allowed_dates = {w.start if literal_start else w.start - timedelta(days=1) if opening_stock(item) else w.end for w in windows}
            if end not in allowed_dates:
                raise ValueError('Дата остатка не соответствует началу/концу отчётного окна')
            if item.get('date_role')=='equity_january_opening':
                if (row['statement']!='equity' or not source_bound or start is not None
                        or row['period_type']!='AT_DATE' or (end.month,end.day)!=(1,1)):
                    raise ValueError('Literal January equity opening requires its unique source-bound date and owner')
            elif literal_start:
                from agent.extract.table_dates import rollforward_boundary
                boundary=rollforward_boundary(name)
                if (not item.get('rollforward_only') or row['statement']!='notes' or start is not None
                    or row['period_type']!='AT_DATE' or not boundary or boundary[:2]!=(1,1) or boundary[2] not in (None,end.year)):
                    raise ValueError('Буквальный остаток на начало требует исходной даты 1 января и отдельной статьи движения')
                check_year_column(evidence,by_number[evidence.page],raw,number_pattern,column_year)
        if start:
            Period(start, end, row['period_type'])
            kind = row['period_type']
            if (start,end,kind) not in {(w.start,w.end,w.kind) for w in (period,period.shift_years(-1))}:
                raise ValueError('Поток не относится к отчётному или аналогичному сравнительному окну')
        else:
            kind = row['period_type']
            if kind == 'AT_DATE':
                kind = {(3,31):'Q1',(6,30):'H1',(9,30):'9M',(12,31):'FY'}.get((end.month,end.day))
            if item.get('date_role') in ('literal_period_start','equity_january_opening'):kind='AT_DATE'
            else:Period(date(end.year, 1, 1), end, kind)
        allowed = {item['statement'], 'notes', *source_forms(item)}
        if item_id == 'd_and_a':
            allowed.add('cash_flow')
        if row['statement'] not in allowed:
            raise ValueError('Статья извлечена из несовместимой формы')
        section = row['cash_flow_section']
        if item_id in ('cf_cash_change','cf_cash_change_before_fx','cf_fx_effect') and section not in (None,'mixed'):
            raise ValueError(f'{item_id}: сводное изменение денег и валютный эффект не являются потоком '
                             'отдельного раздела CFO/CFI/CFF; используй null или mixed для общей сверки')
        if section not in (None, 'operating', 'investing', 'financing', 'mixed') or (section and (item['statement'] != 'cash_flow' or is_stock(item))):
            raise ValueError('Несогласованный раздел ОДДС')
        key = (item_id, start, end, section)
        if key in seen:
            raise ValueError('Повтор статьи/периода: нельзя молча складывать итог и компоненты')
        seen.add(key)
        facts.append(ExtractedFact(item_id, name, raw, row['number_format'], value, normalize_money(str(value), unit, item['sign']), unit,
                                   start, end, kind, row['statement'], evidence, unit_evidence,
                                   row['column_header'], section,
                                   any(by_number[c.page].method == 'ocr' for c in (evidence, unit_evidence, *contexts.values())),
                                   model_raw if model_raw!=raw else None))
    if caption_errors:
        # Один повтор должен исправить все неполные подписи пакета, а не только первую.
        raise ValueError('\n'.join(caption_errors))
    if not isinstance(data['warnings'], list) or any(not isinstance(w, str) for w in data['warnings']):
        raise ValueError('Неверный список ограничений извлечения')
    context={k:v for k,v in data.items() if k not in ('facts','warnings')}
    for key,value in contexts.items():
        context[key]={'page':value.page,'quote':value.quote,'start_line':value.start_line,'end_line':value.end_line}
    caption_notes=[f'{f.item_id}: подпись ответа и OCR различаются одной буквой; исходная цитата сохранена, требуется визуальная приёмка'
                   for f in facts if normalized_text(f.original_name).casefold() not in normalized_text(f.evidence.quote).casefold()]
    return Extraction(context, tuple(facts), (*data['warnings'],*caption_notes))


def parse_compact_facts(content: str, pages: tuple[Page, ...], *, allow_partial: bool = False, allow_empty: bool = False, validate_facts=None,
                        **options) -> tuple[Extraction, list[dict]]:
    """Изолирует неверные наблюдения после повтора; контекст и каждое число проверяет строго."""
    data=json.loads(content,object_pairs_hook=_unique_object)
    rows=data.get('facts')
    if not isinstance(rows,list) or len(rows)>250:
        raise ValueError('Нужен ограниченный список исходных значений')
    # До проверки отдельных сумм подтверждается весь контекст, включая поля и warnings.
    base=parse_extraction(json.dumps({**data,'facts':[]},ensure_ascii=False),pages,**options)
    facts,rejected,seen=[],[],set()
    for row in rows:
        if not isinstance(row,dict):raise ValueError('Нужен объект исходного наблюдения')
        key=tuple(row.get(k) for k in ('item_id','period_start','period_end','cash_flow_section'))
        if key in seen:raise ValueError('Повтор статьи/периода: нельзя молча выбирать одну версию')
        seen.add(key)
        try:
            parsed=parse_extraction(json.dumps({**data,'facts':[row]},ensure_ascii=False),pages,**options)
            if validate_facts is not None:validate_facts(parsed.facts)
            facts.extend(parsed.facts)
        except (ValueError,TypeError,KeyError) as error:
            rejected.append({'item_id':row.get('item_id'),'period_start':row.get('period_start'),
                             'period_end':row.get('period_end'),'reason':str(error)})
    messages=[f"{r['item_id']}@{r['period_end']}: {r['reason']}" for r in rejected]
    if rejected and (not allow_partial or not facts and not allow_empty):
        raise ValueError('\n'.join(messages))
    return Extraction(base.context,tuple(facts),(*base.warnings,
                      *(f'Наблюдение отклонено после повтора: {message}' for message in messages))),rejected


def caption_amount_same_row(name: str, evidence: Citation, raw: str) -> bool:
    caption=r'(?<!\w)'+r'\s+'.join(re.escape(word) for word in name.split())+r'(?!\w)'
    number=r'(?<![\w.,])'+r'\s+'.join(re.escape(word) for word in raw.split())+r'(?![\w.,])'
    for match in re.finditer(caption,evidence.quote,re.I):
        before=evidence.quote[:match.start()].rsplit('\n',1)[-1]
        after=evidence.quote[match.end():].split('\n',1)[0]
        if not re.search(r'[A-Za-zА-Яа-яЁё]',before+after) and re.search(number,after):return True
    return False


def partial_maturity_caption(name: str) -> bool:
    name=normalized_text(name).casefold()
    long_part=bool(re.search(r'долгосрочн|long[ -]term|\bnon[ -]?current\b',name))
    current_part=bool(re.search(r'краткосрочн|short[ -]term|\bcurrent\b',re.sub(r'\bnon[ -]?current\b','',name)))
    return long_part != current_part

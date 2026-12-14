"""Версионированный контроль определения строки; не исправляет и не создаёт финансовые числа."""

import re
from collections.abc import Iterable

from agent.extract.pdf_text import PDFText
from agent.extract.schemas import ExtractedFact, caption_amount_same_row, normalized_text

VERSION = 1
INSTRUCTION = '''
Не подменяй equity_parent общим капиталом: нужна исходная строка с явным указанием
акционеров/владельцев материнской компании. Отсутствие строки НКД не доказывает равенство.
capex_total_ppe_intangibles — только отдельно раскрытая строка приобретения И ОС, И НМА.
Раздельные покупки ОС/НМА сохраняй компонентами; не суммируй их и не переименовывай в итог.
cf_cash_opening: год колонки — год потока, дата остатка — предшествующее 31 декабря.
Для скана нужна однозначная строка с двумя раздельными годовыми денежными колонками.
Если определение/колонка не подтверждены, верни null и ограничение, не заменяй исходное число.
'''


def _opening_column(fact: ExtractedFact, pdf: PDFText) -> None:
    page = next(p for p in pdf.pages if p.number == fact.evidence.page)
    if page.method != 'ocr':
        return  # Прежняя геометрическая проверка native остаётся в parse_extraction.
    if fact.evidence.start_line is None:
        raise ValueError('cf_cash_opening: OCR требует адрес строки и явный заголовок годовых колонок')
    years = None
    for line in page.text.splitlines()[:fact.evidence.start_line-1]:
        found = [int(m[0]) for m in re.finditer(r'(?<!\d)20\d{2}(?!\d)', line)]
        rest = re.sub(r'(?<!\d)20\d{2}(?!\d)', '', line)
        rest = re.sub(r'примечания|приме-|чания|прим\.?|notes?|года?|г\.?|years?', '', rest, flags=re.I)
        if len(found) == 2 and len(set(found)) == 2 and not re.sub(r'[\s.,()/-]', '', rest):
            years = found
    if years is None:
        raise ValueError('cf_cash_opening: порядок двух годовых OCR-колонок не подтверждён заголовком')
    # Выбранный моделью токен сравнивается с его слотом; другие значения не вычисляются.
    label = r'\s+'.join(re.escape(word) for word in fact.original_name.split())
    matches = list(re.finditer(label, fact.evidence.quote, re.I))
    if len(matches) != 1:
        raise ValueError('cf_cash_opening: нужна одна полная исходная подпись денежного ряда')
    match = matches[0]
    tail = fact.evidence.quote[match.end():].split('\n', 1)[0].strip()
    cells = re.split(r'[ \t]{2,}', tail)
    money = r'(?:[-−+]?\d[\d .,]*|\([\d .,]+\)|[-—–])'
    if len(cells) != 2 or any(not re.fullmatch(money, c) for c in cells):
        raise ValueError('cf_cash_opening: сжатые или дополнительные OCR-колонки неоднозначны')
    year = fact.end.year + 1
    if year not in years or normalized_text(cells[years.index(year)]) != normalized_text(fact.raw_value):
        raise ValueError(f'cf_cash_opening: выбранное число не находится в колонке {year}; '
                         'год потока отличается от даты начального остатка. Исправь выбор по источнику или верни null')


def verify_primary_facts(facts: Iterable[ExtractedFact], pdf: PDFText) -> None:
    """Отклоняет подмену определения/колонки; успешный контроль не является финансовой приёмкой."""
    for fact in facts:
        name = normalized_text(fact.original_name)
        if fact.item_id == 'equity_parent':
            owner = r'(?:акционер|владел|собственник).{0,55}(?:материн|компани|общества)|(?:материн|компани|общества).{0,55}(?:акционер|владел|собственник)|(?:owners?|shareholders?).{0,35}(?:parent|company)'
            if (not re.search(r'капитал|equity', name, re.I) or not re.search(owner, name, re.I)
                    or re.search(r'неконтрол|non[ -]?controlling|уставн|добавочн|оплаченн|нераспредел|резерв|выкуплен|share\s+capital|paid.?in|retained|reserves?|treasury', name, re.I)
                    or not caption_amount_same_row(name, fact.evidence, fact.raw_value)):
                raise ValueError('equity_parent: общий капитал не подтверждает капитал акционеров материнской компании; '
                                 'нужна полная явная подпись того же денежного ряда, отсутствие НКД не заменяет её')
        elif fact.item_id == 'capex_total_ppe_intangibles':
            if (not re.search(r'приобрет|покупк|acquisit|purchas', name, re.I)
                    or not re.search(r'основн.{0,15}средств|property.{0,15}plant.{0,15}equipment|\bPPE\b', name, re.I)
                    or not re.search(r'нематериаль|intangible', name, re.I)
                    or re.search(r'в том числе|including|из них|of which|выбыти|продаж|disposal|sale|неденеж|non[ -]?cash', name, re.I)
                    or not caption_amount_same_row(name, fact.evidence, fact.raw_value)):
                raise ValueError('capex_total_ppe_intangibles: покупка одного класса активов не является общим CapEx ОС и НМА; '
                                 'нужна отдельная полная исходная строка, компоненты не складываются моделью')
        elif fact.item_id == 'cf_cash_opening':
            if (not re.search(r'на начало|at (?:the )?beginning|opening', name, re.I)
                    or not re.search(r'денежн|деньг|денег|cash', name, re.I)
                    or re.search(r'на конец|at (?:the )?end|closing', name, re.I)):
                raise ValueError('cf_cash_opening: нужна явная подпись денег на начало периода, не конечный остаток')
            if not caption_amount_same_row(name, fact.evidence, fact.raw_value):
                raise ValueError('cf_cash_opening: подпись начальных денег и выбранное число должны относиться к одному ряду')
            _opening_column(fact, pdf)


def verify_saved_primary_run(run: dict, pdf: PDFText) -> None:
    """Новые протоколы повторяют контроль; отсутствие версии сохраняет договор прежних журналов."""
    from agent.extract import income_attribution
    income_attribution.verify_saved_run(run,pdf)
    from agent.extract import equity_coverage
    equity_coverage.verify_saved_run(run,pdf)
    version = run.get('text_processing', {}).get('primary_definition_version')
    if version is None:
        return
    if type(version) is not int or version != VERSION:
        raise ValueError('Неизвестная версия контроля первичных определений')
    from agent.checks.document import _fact
    verify_primary_facts((_fact(f) for f in run['facts']), pdf)

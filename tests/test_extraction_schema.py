"""Проверка ложных цитат, знаков, масштаба, периодов и недопустимых полей ответа ИИ."""

import copy
import json
import re
from datetime import date
from decimal import Decimal as D

import pytest

from agent import config
from agent.extract.pdf_text import Page
from agent.extract.schemas import parse_amount, parse_extraction
from agent.metrics.engine import Period

TEXT = '''ПАО Тест. Консолидированная финансовая отчетность по МСФО.
За шесть месяцев, закончившихся 30 июня 2026 года. В миллионах российских рублей.
30.06.2026 31.12.2025
Итого активы 1 234 1 000
Оборотные активы 400 350
Обязательства 500 450
Выручка 2026 2025
Выручка 100 90
Себестоимость (50) (40)
'''
PAGES = (Page(1, TEXT),)
PERIOD = Period(date(2026, 1, 1), date(2026, 6, 30), 'H1')


def cite(quote): return {'page': 1, 'quote': quote}


def payload():
    return {'ticker': 'TEST', 'entity_name': 'ПАО Тест', 'identity_evidence': cite('ПАО Тест'),
            'standard': 'IFRS', 'standard_evidence': cite('финансовая отчетность по МСФО'),
            'scope': 'group', 'scope_evidence': cite('Консолидированная финансовая отчетность'),
            'currency': 'RUB', 'currency_evidence': cite('В миллионах российских рублей'),
            'period_start': '2026-01-01', 'period_end': '2026-06-30', 'period_type': 'H1',
            'period_evidence': cite('За шесть месяцев, закончившихся 30 июня 2026 года'),
            'facts': [{'item_id': 'total_assets', 'original_name': 'Итого активы', 'raw_value': '1 234',
                       'number_format': 'space_grouped_decimal',
                       'unit': 'млн руб.', 'unit_evidence': cite('В миллионах российских рублей'),
                       'evidence': cite('Итого активы 1 234 1 000'), 'column_header': '30.06.2026',
                       'period_start': None, 'period_end': '2026-06-30', 'period_type': 'H1',
                       'statement': 'balance', 'cash_flow_section': None}], 'warnings': []}


def parse(data, pages=PAGES):
    return parse_extraction(json.dumps(data, ensure_ascii=False), pages, ticker='TEST', period=PERIOD,
                            entity_token='Тест', line_items=config.line_items())


def test_source_and_normalization():
    result = parse(payload())
    row = result.facts[0]
    assert row.value == D('1234') and row.normalized == D('1234000000')
    assert row.evidence.page == 1 and row.column_header == '30.06.2026'
    assert not row.from_ocr


@pytest.mark.parametrize('ppe_label,rou_label',[
    ('Амортизация основных средств и нематериальных активов',
     'Амортизация активов в форме права пользования'),
    ('Depreciation of property, plant and equipment and intangible assets',
     'Depreciation of right-of-use assets'),
],ids=['ru','en'])
def test_separate_depreciation_component_cannot_be_total(ppe_label,rou_label):
    data=payload()
    data['facts'][0].update(item_id='cf_depreciation_all_operations',original_name=ppe_label,
        raw_value='100',evidence=cite(ppe_label+' 100 90'),statement='cash_flow',
        period_start='2026-01-01',cash_flow_section='operating')
    pages=(Page(1,TEXT+'\n'+ppe_label+' 100 90\n'+rou_label+' 20 10\n'),)
    with pytest.raises(ValueError,match='компонент амортизации'):
        parse(data,pages)
    data['facts'][0]['evidence']=cite(ppe_label+' 100 90\n'+rou_label+' 20 10')
    with pytest.raises(ValueError,match='компонент амортизации'):
        parse(data,pages)
    data['facts'][0]['item_id']='cf_depreciation_ppe_intangibles'
    assert parse(data,pages).facts[0].value==100
    data['facts'][0]['evidence']=cite(ppe_label+' 100 90')
    data['facts'][0]['item_id']='cf_depreciation_ppe_intangibles'
    assert parse(data,pages).facts[0].value==100
    data['facts'][0].update(item_id='cf_depreciation_rou',original_name=rou_label,
        raw_value='20',evidence=cite(rou_label+' 20 10'))
    assert parse(data,pages).facts[0].value==20
    data['facts'][0]['evidence']=cite(ppe_label+' 100 90\n'+rou_label+' 20 10')
    assert parse(data,pages).facts[0].value==20
    data['facts'][0]['item_id']='cf_depreciation_all_operations'
    with pytest.raises(ValueError,match='компонент амортизации'):
        parse(data,pages)


@pytest.mark.parametrize('item_id',[
    'cf_depreciation_all_operations','cf_depreciation_ppe_intangibles','cf_depreciation_rou'])
def test_full_depreciation_row_is_not_a_separate_component(item_id):
    label='Амортизация основных средств, НМА и активов в форме права пользования'
    data=payload()
    data['facts'][0].update(item_id=item_id,original_name=label,raw_value='120',
        evidence=cite(label+' 120 90'),statement='cash_flow',period_start='2026-01-01',
        cash_flow_section='operating')
    pages=(Page(1,TEXT+'\n'+label+' 120 90\n'),)
    if item_id=='cf_depreciation_all_operations':
        assert parse(data,pages).facts[0].value==120
    else:
        with pytest.raises(ValueError,match='отдельный компонент'):
            parse(data,pages)


def test_fx_is_not_a_financing_cash_flow_even_when_it_follows_financing_section():
    label='Влияние изменений курса иностранной валюты'
    data=payload()
    data['facts'][0].update(item_id='cf_fx_effect',original_name=label,raw_value='20',
        evidence=cite(label+' 20 10'),statement='cash_flow',period_start='2026-01-01',
        cash_flow_section='financing')
    pages=(Page(1,TEXT+'\n'+label+' 20 10\n'),)
    with pytest.raises(ValueError,match='не являются потоком'):
        parse(data,pages)
    data['facts'][0]['cash_flow_section']=None
    assert parse(data,pages).facts[0].value==20


def test_missing_caption_reports_original_neighbor_addresses_without_accepting_fact():
    data=payload();data['facts'][0].update(original_name='Синтезированная подпись',
        evidence={'page':1,'start_line':4,'end_line':4})
    data['facts'].append({**data['facts'][0], 'item_id':'current_assets',
                          'original_name':'Ещё одна неподтверждённая подпись'})
    with pytest.raises(ValueError,match='L004\\|Итого активы') as error:parse(data)
    assert 'L003|30.06.2026 31.12.2025' in str(error.value)
    assert 'total_assets' in str(error.value) and 'current_assets' in str(error.value)


def test_ocr_source_flag_not_hidden():
    assert parse(payload(), (Page(1, TEXT, 'ocr'),)).facts[0].from_ocr


@pytest.mark.parametrize('change', [
    {'item_id': 'made_up'}, {'raw_value': 1234}, {'raw_value': '234'}, {'raw_value': '0'},
    {'unit': 'руб.'}, {'evidence': cite('Итого активы 9999')}, {'evidence': {'page': 2, 'quote': 'Итого активы'}},
    {'column_header': '2027'}, {'period_end': '2027-06-30'}, {'period_type': 'FY'},
    {'period_start': '2026-01-01'}, {'statement': 'income'}, {'cash_flow_section': 'operating'},
    {'check_status': 'проверено_авто'}, {'normalized': '1234000000'},
])
def test_invalid_facts_rejected(change):
    data = payload(); data['facts'][0].update(change)
    with pytest.raises((ValueError, TypeError)):
        parse(data)


@pytest.mark.parametrize('change', [
    {'ticker': 'OTHER'}, {'standard': 'RSBU'}, {'currency': 'USD'}, {'scope': 'entity'},
    {'entity_name': 'Другая компания'}, {'period_end': '2025-06-30'},
    {'identity_evidence': cite('Обязательства')}, {'standard_evidence': cite('Итого активы')},
    {'scope_evidence': cite('Итого активы')}, {'currency_evidence': cite('Итого активы')},
])
def test_mixed_context_rejected(change):
    data = payload(); data.update(change)
    with pytest.raises(ValueError): parse(data)


def test_duplicates_not_summed():
    data = payload();data['facts'].append(copy.deepcopy(data['facts'][0]))
    with pytest.raises(ValueError): parse(data)


def test_number_substring_and_sign_are_not_evidence():
    for raw in ('234', '123', '1', '50'):
        data = payload();data['facts'][0].update(raw_value=raw)
        if raw == '50':
            data['facts'][0].update(original_name='Себестоимость', evidence=cite('Себестоимость (50) (40)'))
        with pytest.raises(ValueError): parse(data)
    # Число существует в цитате, но соседний год не подтверждает нужную колонку.
    page=Page(2, f'{"":32}{"2026":>12}{"2025":>12}\n'
                 f'{"Итого активы":32}{"1 234":>12}{"1 000":>12}')
    data=payload();data['facts'][0].update(column_header='2026',
        evidence={'page':2,'start_line':2,'end_line':2})
    assert parse(data,(*PAGES,page)).facts[0].value==D('1234')
    data['facts'][0]['raw_value']='1 000'
    with pytest.raises(ValueError,match='колонка 2026'):parse(data,(*PAGES,page))


@pytest.mark.parametrize('raw,value', [('0', '0'), ('1 234', '1234'), ('(1 234)', '-1234'),
                                      ('−123', '-123'), ('12,50', '12.50'), ('12.5', '12.5')])
def test_exact_amounts(raw, value):
    assert parse_amount(raw) == D(value)


@pytest.mark.parametrize('raw', ['-', '—', '', 'NaN', '1,234', '1.234', '1 23', '(-123)', '(123', '123)'])
def test_ambiguous_or_missing_amount_not_zero(raw):
    with pytest.raises(ValueError): parse_amount(raw)


def test_duplicate_json_keys_rejected():
    with pytest.raises(ValueError):
        parse_extraction('{"ticker":"TEST","ticker":"OTHER"}', PAGES, ticker='TEST', period=PERIOD,
                         entity_token='Тест', line_items=config.line_items())


def test_comma_thousands_must_be_explicit():
    assert parse_amount('376,772', 'comma_grouped_dot_decimal') == D('376772')
    assert parse_amount('(1,234,567)', 'comma_grouped_dot_decimal') == D('-1234567')
    with pytest.raises(ValueError): parse_amount('376,772')
    with pytest.raises(ValueError): parse_amount('12,5', 'comma_grouped_dot_decimal')


def test_ending_date_alone_does_not_prove_accumulated_period():
    from agent.extract.schemas import period_is_cited
    assert not period_is_cited('30 июня 2026 года', PERIOD)
    assert not period_is_cited('За три месяца, закончившихся 30 июня 2026 года', PERIOD)
    assert period_is_cited('За шесть месяцев, закончившихся 30 июня 2026 года', PERIOD)


def test_positive_neutral_tax_not_silently_normalized_as_expense():
    data = payload();row = data['facts'][0]
    row.update(item_id='income_tax', original_name='Налог на прибыль', raw_value='50',
               evidence=cite('Налог на прибыль 50'), column_header='2026',
               period_start='2026-01-01', statement='income')
    pages = (Page(1,TEXT+'\nНалог на прибыль 50'),)
    with pytest.raises(ValueError): parse(data,pages)
    row['item_id'] = 'income_tax_benefit'
    assert parse(data,pages).facts[0].normalized == D('50000000')


def test_balance_point_date_and_group_subsidiaries_are_valid_contexts():
    data = payload();data['facts'][0]['period_type'] = 'AT_DATE'
    data['scope_evidence'] = cite('ПАО Тест и дочерние предприятия')
    result = parse(data,(Page(1,TEXT+'\nПАО Тест и дочерние предприятия'),))
    assert result.facts[0].start is None and result.facts[0].period_type == 'H1'


@pytest.mark.parametrize('left,right,fmt', [('480,620','450,572','comma_grouped_dot_decimal'),
                                          ('200','200','space_grouped_decimal')])
def test_column_gap_not_mistaken_for_thousands(left,right,fmt):
    data = payload();row=data['facts'][0]
    row.update(raw_value=left,number_format=fmt,evidence=cite(f'Итого активы {left} {right}'))
    source=TEXT+f'\nИтого активы {left}             {right}\n'
    result=parse(data,(Page(1,source),))
    assert result.facts[0].value == D(left.replace(',',''))
    assert '             ' in result.facts[0].evidence.quote


def test_line_references_copy_original_text_instead_of_model_quotes():
    data=payload()
    def address(evidence):
        line=next(n for n,text in enumerate(TEXT.splitlines(),1) if evidence['quote'] in text)
        return {'page':1,'start_line':line,'end_line':line}
    for key in ('identity_evidence','standard_evidence','scope_evidence','currency_evidence','period_evidence'):
        data[key]=address(data[key])
    for key in ('evidence','unit_evidence'):
        data['facts'][0][key]=address(data['facts'][0][key])
    result=parse(data)
    ref=result.facts[0].evidence
    assert ref.quote==TEXT.splitlines()[ref.start_line-1]
    assert ref.start_line==ref.end_line
    assert result.context['identity_evidence']['quote']==TEXT.splitlines()[0]


@pytest.mark.parametrize('ref',[{'page':1,'start_line':0,'end_line':1},
                               {'page':1,'start_line':2,'end_line':1},
                               {'page':1,'start_line':1,'end_line':999},
                               {'page':1,'start_line':True,'end_line':1},
                               {'page':2,'start_line':1,'end_line':1},
                               {'page':1,'start_line':1,'end_line':1,'quote':'выдумано'}])
def test_invalid_line_reference_not_accepted(ref):
    data=payload();data['facts'][0]['evidence']=ref
    with pytest.raises(ValueError):parse(data)


def test_foreign_currency_table_not_silently_treated_as_rubles():
    data=payload();data['facts'][0]['unit_evidence']={'page':2,'start_line':1,'end_line':1}
    with pytest.raises(ValueError):
        parse(data,(Page(1,TEXT),Page(2,'В миллионах долларов США')))


def test_partial_interest_payment_not_accepted_as_complete_interest_paid():
    label='Уплаченные проценты за вычетом процентов, включенных в стоимость внеоборотных активов'
    data=payload();data['facts'][0].update(item_id='interest_paid',original_name=label,raw_value='(50)',
                                        evidence=cite(label+' (50)'),period_start='2026-01-01',
                                        statement='cash_flow',cash_flow_section='operating')
    with pytest.raises(ValueError,match='частичный платёж'):
        parse(data,(Page(1,TEXT+'\n'+label+' (50)'),))


def test_explicit_document_context_is_copied_and_fully_revalidated():
    from agent.extract.schemas import source_context
    context=source_context(PAGES,ticker='TEST',period=PERIOD,entity_token='Тест',line_items=config.line_items())
    assert context['entity_name']==TEXT.splitlines()[0]
    extracted=parse({**context,'facts':[],'warnings':[]})
    assert extracted.context['standard_evidence']['quote']==TEXT.splitlines()[0]
    assert extracted.context['period_evidence']['quote'].startswith('ПАО Тест')
    assert not extracted.facts


def test_generation_number_pattern_accepts_complete_source_amounts_not_only_one_digit():
    from agent.extract.schemas import extraction_schema
    pattern=extraction_schema(['total_assets'])['properties']['facts']['items']['properties']['raw_value']['pattern']
    for value in ('1,835,600','77,966','(55)','−100','1 234','1.25','0'):
        assert re.fullmatch(pattern,value)
    for value in ('-','—','нет',''):
        assert not re.fullmatch(pattern,value)


def test_source_parentheses_restored_only_for_equal_signed_amount():
    data=payload();row=data['facts'][0]
    row.update(item_id='cost_of_sales',original_name='Себестоимость',raw_value='-50',
               evidence=cite('Себестоимость (50) (40)'),statement='income',
               period_start='2026-01-01')
    result=parse(data).facts[0]
    assert result.raw_value=='(50)' and result.model_raw_value=='-50'
    assert result.value==D('-50') and result.normalized==D('50000000')
    row['raw_value']='50'
    with pytest.raises(ValueError):parse(data)


def test_equivalent_source_format_requires_unique_original_representation():
    data=payload();row=data['facts'][0]
    row.update(raw_value='1234')
    result=parse(data).facts[0]
    assert result.raw_value=='1 234' and result.value==1234
    pages=(Page(1,TEXT.replace('Итого активы 1 234 1 000','Итого активы 1 234 1234')),)
    row.update(evidence=cite('Итого активы 1 234 1234'),raw_value='+1234')
    with pytest.raises(ValueError):parse(data,pages)


def test_equity_opening_requires_its_actual_dated_row_not_previous_june_closing():
    from agent.extract.schemas import date_is_cited
    assert date_is_cited('Сальдо на 31 декабря 202      4 года',date(2024,12,31))
    assert not date_is_cited('Сальдо на 30 июня 2025 года',date(2024,12,31))
    label='Сальдо на 31 декабря 202      4 года'
    pages=(Page(1,TEXT+'\n'+label+' 11,234\nСальдо на 30 июня 2025 года (45,293)'),)
    data=payload();row=data['facts'][0]
    row.update(item_id='eq_opening_total',original_name=label,raw_value='11,234',
               number_format='comma_grouped_dot_decimal',evidence=cite(label+' 11,234'),
               statement='equity',period_end='2024-12-31',period_type='AT_DATE',column_header='2025')
    assert parse(data,pages).facts[0].value==11234
    row.update(original_name='Сальдо на 30 июня 2025 года',raw_value='(45,293)',
               evidence=cite('Сальдо на 30 июня 2025 года (45,293)'))
    with pytest.raises(ValueError,match='САЛЬДО'):parse(data,pages)
    row.update(original_name=label,evidence=cite(label+' 11,234\nСальдо на 30 июня 2025 года (45,293)'))
    with pytest.raises(ValueError,match='отсутствуют'):parse(data,pages)


def test_source_parenthesis_spacing_preserves_negative_value():
    data=payload();row=data['facts'][0]
    row.update(item_id='cost_of_sales',original_name='Себестоимость',raw_value='-50',
               evidence=cite('Себестоимость (50 ) (40)'),statement='income',period_start='2026-01-01')
    result=parse_extraction(json.dumps(data), (Page(1,TEXT+'\nСебестоимость (50 ) (40)'),),ticker='TEST',period=PERIOD,entity_token='Тест',line_items=config.line_items()).facts[0]
    assert result.raw_value=='(50 )' and result.value==D('-50')


@pytest.mark.parametrize('item,label,raw,expected',[
 ('interest_received','Проценты полученные','100','100000000'),
 ('interest_received','Interest received','100','100000000'),
 ('dividends_received','Дивиденды полученные','100','100000000'),
 ('dividends_received','Dividends received','100','100000000'),
 ('income_tax_paid','Налог на прибыль уплаченный','(10)','10000000'),
 ('income_tax_paid','Income taxes paid','(10)','10000000'),
 ('interest_received','Проценты полученные','0','0'),
 ('dividends_received','Дивиденды полученные','0','0'),
 ('income_tax_paid','Платежи по налогу на прибыль','0','0'),
])
def test_cash_receipts_and_tax_paid_preserve_source_direction_and_zero(item,label,raw,expected):
 data=payload();row=data['facts'][0]
 row.update(item_id=item,original_name=label,raw_value=raw,evidence=cite(label+' '+raw+' 9'),
  column_header='2026',statement='cash_flow',period_start='2026-01-01',cash_flow_section='operating')
 page=Page(1,TEXT+'\n'+label+' '+raw+' 9\n')
 fact=parse(data,(page,)).facts[0]
 assert fact.normalized==D(expected) and fact.raw_value==raw and fact.cash_flow_section=='operating'


@pytest.mark.parametrize('item,label,raw',[
 ('interest_received','Проценты уплаченные','(10)'),
 ('interest_received','Процентные доходы, отраженные в прибыли','100'),
 ('dividends_received','Дивиденды выплаченные','(10)'),
 ('dividends_received','Вмененные дивиденды полученные','100'),
 ('income_tax_paid','Расход по налогу на прибыль','(10)'),
 ('income_tax_paid','Возврат налога на прибыль','100'),
 ('interest_received','Проценты полученные','(10)'),
 ('dividends_received','Дивиденды полученные','(10)'),
 ('income_tax_paid','Налог на прибыль уплаченный','100'),
])
def test_new_cash_definitions_reject_accruals_opposite_payments_and_refunds(item,label,raw):
 data=payload();data['facts'][0].update(item_id=item,original_name=label,raw_value=raw,
  evidence=cite(label+' '+raw+' 9'),column_header='2026',statement='cash_flow',
  period_start='2026-01-01',cash_flow_section='operating')
 with pytest.raises(ValueError,match='подпись|знак'):
  parse(data,(Page(1,TEXT+'\n'+label+' '+raw+' 9\n'),))


@pytest.mark.parametrize('caption,quote,expected',[
 ('Итого кредиты и займы','Итого кредиты и займы        100       90',True),
 ('Итого кредиты и займы','Итого кредиты\nи займы          100       90',True),
 ('Долгосрочные кредиты и займы','Долгосрочные кредиты и займы\nБез обеспечения 100 90',False),
 ('Облигации','Долгосрочные облигации   100 90',False),
 ('Краткосрочные','Краткосрочные кредиты банков   100 90',False),
 ('Итого кредиты и займы','Итого кредиты и займы\n100 90',False)])
def test_complete_caption_and_amount_must_end_on_same_physical_row(caption,quote,expected):
 from agent.extract.schemas import caption_amount_same_row,Citation
 assert caption_amount_same_row(caption,Citation(page=2,quote=quote), '100') is expected


@pytest.mark.parametrize('name,partial',[
 ('Итого облигации',False),('Долгосрочные облигации',True),('Краткосрочные облигации',True),
 ('Краткосрочные и долгосрочные облигации',False),('Non-current bonds',True),('Current and non-current bonds',False)])
def test_single_maturity_cannot_be_a_complete_all_maturities_aggregate(name,partial):
 from agent.extract.schemas import partial_maturity_caption
 assert partial_maturity_caption(name) is partial

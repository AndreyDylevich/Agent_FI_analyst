"""General owner/date geometry and fail-closed read-only equity coverage."""
import copy
import json
from dataclasses import asdict, replace
from datetime import date

import pytest

from agent import config
from agent.extract import equity_coverage as coverage
from agent.extract.pdf_text import PDFText, Page
from agent.metrics.engine import Period

PERIOD = Period(date(2024, 1, 1), date(2024, 12, 31), 'FY')
ITEMS = {k: v for k, v in config.extraction_items().items() if 'equity' in config.source_forms(v)}


def document(*, january=False, headers=None, width=58, offset=0, values=('10', '80', '20', '100')):
    headers = headers or ('Share capital', 'Equity attributable to owners', 'Non-controlling interests', 'Total equity')
    def row(label, cells):
        return ' '*offset + label.ljust(65) + ''.join(str(v).rjust(width) for v in cells)
    text = '\n'.join(['CONSOLIDATED STATEMENT OF CHANGES IN EQUITY', '',
        row('', headers), '',
        row('Balance at 1 January 2023' if january else 'Balance at 31 December 2022', values),
        row('Profit for the period', ('-', '80', '20', '100')),
        row('Total comprehensive income', ('-', '80', '20', '100')),
        row('Balance at 31 December 2023', values),
        row('Profit for the period', ('-', '(80)', '(20)', '(100)')),
        row('Total comprehensive income', ('-', '(80)', '(20)', '(100)')),
        row('Balance at 31 December 2024', values)])
    return PDFText('a'*64, (Page(1, text),))


def audit(pdf=None):
    return coverage.audit(pdf or document(), PERIOD, ITEMS)


def find(report, item, year=2024):
    return next(r for r in report['observations'] if r['item_id'] == item and r['column_header'] == str(year))


@pytest.mark.parametrize('width,offset', [(58, 0), (64, 17), (72, 4), (90, 30)])
def test_geometry_all_ten_definitions_two_windows_and_no_financial_values(width, offset):
    pdf = document(width=width, offset=offset);before = asdict(pdf);report = audit(pdf)
    assert report['state_counts'] == {'numeric_candidate': 20}
    assert report['financial_admission'] is False and report['provider_calls'] == report['new_ocr_calls'] == 0
    assert asdict(pdf) == before
    for row in report['observations']:
        assert row['owner_column']['owner'] == row['item_id'].rsplit('_', 1)[-1]
        assert row['header_evidence']['end_line'] < row['column_geometry_evidence']['start_line']
        assert row['evidence'][0]['page'] == 1
    keys = set()
    def walk(v):
        if isinstance(v, dict):
            keys.update(v)
            for child in v.values():walk(child)
        elif isinstance(v, list):
            for child in v:walk(child)
    walk(report)
    assert not keys & {'value', 'raw_value', 'normalized', 'normalized_value', 'facts', 'check_status'}
    coverage.verify_inventory(report['inventory'], pdf)


def test_january_first_is_not_relabelled_previous_december_while_flow_dates_are_valid():
    report = audit(document(january=True))
    assert find(report, 'eq_opening_total', 2023)['source_state'] == 'unresolved'
    assert find(report, 'eq_profit_total', 2023)['source_state'] == 'numeric_candidate'
    assert report['inventory']['tables'][0]['rows'][0]['literal_date'] == '2023-01-01'


@pytest.mark.parametrize('name', ['Share capital', 'Акционерный капитал', 'Уставный капитал', 'Retained earnings'])
def test_component_is_not_parent_equity_even_when_values_coincide(name):
    report = audit(document(headers=('Share capital', name, 'Non-controlling interests', 'Total equity'), values=('80', '80', '20', '100')))
    assert find(report, 'eq_closing_parent')['source_state'] == 'unresolved'
    assert find(report, 'eq_closing_total')['source_state'] == 'numeric_candidate'


def test_absent_nci_does_not_make_total_equity_parent_equity():
    report = audit(document(headers=('Share capital', 'Reserves', 'Retained earnings', 'Total equity')))
    assert find(report, 'eq_closing_parent')['source_state'] == 'unresolved'
    assert find(report, 'eq_closing_nci')['source_state'] == 'unresolved'
    assert find(report, 'eq_closing_total')['source_state'] == 'numeric_candidate'


def test_repeated_owner_columns_are_not_selected_by_equal_amounts():
    report = audit(document(headers=('Non-controlling interests', 'Equity attributable to owners', 'Non-controlling interests', 'Total equity')))
    assert find(report, 'eq_closing_nci')['source_state'] == 'unresolved'


@pytest.mark.parametrize('label', ['Equity attributable to ordinary shareholders',
                                 'Equity attributable to preferred shareholders',
                                 'Капитал обыкновенных акционеров',
                                 'Капитал привилегированных акционеров',
                                 'Капитал акционеров дочерней компании',
                                 'Equity attributable to subsidiary owners',
                                 'Transactions with non-controlling interests'])
def test_share_classes_subsidiary_owners_and_transactions_do_not_replace_owner_totals(label):
    report = audit(document(headers=('Share capital', label, 'Reserves', 'Total equity')))
    assert find(report, 'eq_closing_parent')['source_state'] == 'unresolved'
    assert find(report, 'eq_closing_nci')['source_state'] == 'unresolved'


@pytest.mark.parametrize('replacement', ['31 December 2023 (restated)', '31 December 202 3', '3 1 December 2023', '31 February 2023'])
def test_qualified_or_damaged_dates_fail_closed(replacement):
    pdf = document();page = pdf.pages[0]
    report = audit(replace(pdf, pages=(replace(page, text=page.text.replace('31 December 2023', replacement)),)))
    assert report['state_counts'] == {'unresolved': 20}


@pytest.mark.parametrize('method', ['ocr', 'unreadable'])
def test_unconfirmed_recognition_cannot_create_numeric_candidates(method):
    pdf = document();pdf = replace(pdf, pages=(replace(pdf.pages[0], method=method),))
    assert audit(pdf)['state_counts'] == {'unresolved': 20}


def test_repeated_date_same_amounts_remains_ambiguous():
    pdf = document();pdf = replace(pdf, pages=(*pdf.pages, replace(pdf.pages[0], number=2)))
    report = audit(pdf)
    assert report['state_counts'] == {'ambiguous': 20}


def test_unknown_second_page_does_not_silently_complete_first_page():
    pdf = document();pdf = replace(pdf, pages=(*pdf.pages, replace(pdf.pages[0], number=2, method='ocr')))
    assert audit(pdf)['state_counts'] == {'unresolved': 20}


@pytest.mark.parametrize('label', ['Other comprehensive income', 'Profit from continuing operations for the period',
                                 'Profit before tax for the period', 'Profit attributable to owners for the period',
                                 'Чистый убыток и совокупный расход за год'])
def test_partial_or_combined_caption_does_not_become_total_profit(label):
    pdf = document();page = pdf.pages[0]
    report = audit(replace(pdf, pages=(replace(page, text=page.text.replace('Profit for the period', label)),)))
    assert find(report, 'eq_profit_total')['source_state'] == 'unresolved'


def test_flow_cannot_borrow_next_page_closing_date():
    pdf = document();lines = pdf.pages[0].text.splitlines()
    pdf = replace(pdf, pages=(replace(pdf.pages[0], text='\n'.join(lines[:-1])),
                              Page(2, 'CONSOLIDATED STATEMENT OF CHANGES IN EQUITY\n'+lines[-1])))
    assert find(audit(pdf), 'eq_profit_total')['source_state'] == 'unresolved'


def test_literal_balance_and_flow_dates_are_not_confused():
    report = audit()
    assert find(report, 'eq_opening_total')['literal_date'] == '2023-12-31'
    assert find(report, 'eq_closing_total')['literal_date'] == '2024-12-31'
    assert find(report, 'eq_profit_total')['period_start'] == '2024-01-01'
    assert len(find(report, 'eq_profit_total')['date_evidence']) == 2


def test_russian_headers_and_rows_use_the_same_geometry_contract():
    pdf = document();lines = pdf.pages[0].text.splitlines()
    names = {'Balance at 31 December 2022': 'Сальдо на 31 декабря 2022 года',
             'Balance at 31 December 2023': 'Сальдо на 31 декабря 2023 года',
             'Balance at 31 December 2024': 'Сальдо на 31 декабря 2024 года',
             'Profit for the period': 'Чистая прибыль за год',
             'Total comprehensive income': 'Итого совокупный доход за год'}
    lines[0] = 'КОНСОЛИДИРОВАННЫЙ ОТЧЕТ ОБ ИЗМЕНЕНИЯХ КАПИТАЛА'
    lines[2] = ' '*65 + ''.join(v.rjust(58) for v in ('Акционерный капитал', 'Капитал акционеров Компании', 'Неконтролирующие доли участия', 'Итого капитал'))
    for n in range(4, len(lines)):
        lines[n] = names[lines[n][:65].strip()].ljust(65) + lines[n][65:]
    assert audit(replace(pdf, pages=(replace(pdf.pages[0], text='\n'.join(lines)),)))['state_counts'] == {'numeric_candidate': 20}


@pytest.mark.parametrize('month,day,kind', [('June', 30, 'H1'), ('March', 31, 'Q1'), ('September', 30, '9M')])
def test_interim_dates_require_their_own_exact_window(month, day, kind):
    pdf = document();page = pdf.pages[0]
    text = page.text.replace('31 December 2023', f'{day} {month} 2023').replace('31 December 2024', f'{day} {month} 2024')
    report = coverage.audit(replace(pdf, pages=(replace(page, text=text),)),
        Period(date(2024, 1, 1), date(2024, {'H1': 6, 'Q1': 3, '9M': 9}[kind], day), kind), ITEMS)
    # The first comparative flow has valid January-to-interim bounds. The current
    # one lacks its own January opening; a prior interim closing cannot replace it.
    assert find(report, 'eq_profit_total', 2023)['source_state'] == 'numeric_candidate'
    assert find(report, 'eq_profit_total', 2024)['source_state'] == 'unresolved'


def test_no_monotonic_date_order_is_not_repaired_from_numbers():
    pdf = document();page = pdf.pages[0]
    text = page.text.replace('31 December 2023', '31 December 2025')
    assert audit(replace(pdf, pages=(replace(page, text=text),)))['state_counts'] == {'unresolved': 20}


@pytest.mark.parametrize('date_format', ['iso', 'month_first'])
def test_iso_and_month_first_balance_dates_use_the_same_literal_contract(date_format):
    pdf = document();lines = pdf.pages[0].text.splitlines()
    for n, line in enumerate(lines):
        label = line[:65].strip()
        if label.startswith('Balance at 31 December'):
            year = int(label[-4:]);day = f'{year}-12-31' if date_format == 'iso' else f'December 31, {year}'
            lines[n] = ('Balance at ' + day).ljust(65) + line[65:]
    assert audit(replace(pdf, pages=(replace(pdf.pages[0], text='\n'.join(lines)),)))['state_counts'] == {'numeric_candidate': 20}


@pytest.mark.parametrize('raw,state', [('-', 'dash'), ('—', 'dash'), ('', 'blank'), ('0', 'numeric_candidate')])
def test_dash_blank_and_literal_zero_are_distinct(raw, state):
    pdf = document();lines = pdf.pages[0].text.splitlines();lines[-1] = 'Balance at 31 December 2024'.ljust(65) + ''.join(v.rjust(58) for v in ('10', '80', '20', raw))
    report = audit(replace(pdf, pages=(replace(pdf.pages[0], text='\n'.join(lines)),)))
    assert find(report, 'eq_closing_total')['source_state'] == state


def test_changed_owner_header_on_same_page_is_unresolved():
    pdf = document();lines = pdf.pages[0].text.splitlines();lines.insert(8, lines[2])
    assert audit(replace(pdf, pages=(replace(pdf.pages[0], text='\n'.join(lines)),)))['state_counts'] == {'unresolved': 20}


@pytest.mark.parametrize('change', ['pdf_sha256', 'version', 'source_text', 'columns', 'period'])
def test_saved_inventory_revalidated_against_original_source(change):
    pdf = document();ledger = audit(pdf)['inventory'];data = copy.deepcopy(ledger)
    if change == 'pdf_sha256':data['pdf_sha256'] = 'b'*64
    elif change == 'version':data['version'] = True
    elif change == 'columns':data['tables'][0]['columns'][-1]['owner'] = 'parent'
    elif change == 'period':data['tables'][0]['rows'][1]['period_end'] = '2024-12-31'
    else:pdf = replace(pdf, pages=(replace(pdf.pages[0], text=pdf.pages[0].text+'\nChanged source'),))
    with pytest.raises(ValueError):coverage.verify_inventory(data, pdf)


@pytest.mark.parametrize('version', [True, 0, 2, '1'])
def test_unknown_versions_cannot_supply_coverage(version):
    ledger = audit()['inventory'];ledger['version'] = version
    with pytest.raises(ValueError):coverage.source_coverage(ledger, [])


def test_supplement_is_excluded_before_owner_table_discovery():
    pdf = document();pdf = replace(pdf, pages=(*pdf.pages, Page(2, 'SUPPLEMENTARY FINANCIAL INFORMATION'),
                                              replace(pdf.pages[0], number=3)))
    report = audit(pdf)
    assert report['state_counts'] == {'numeric_candidate': 20}
    assert [t['page'] for t in report['inventory']['tables']] == [1]


def test_cli_preserves_existing_output(tmp_path):
    from agent.tools.check_ifrs_equity_coverage import main
    output = tmp_path/'saved.json';output.write_text('original')
    with pytest.raises(ValueError):main(['--pdf', str(tmp_path/'missing.pdf'), '--year', '2024', '--output', str(output)])
    assert output.read_text() == 'original'

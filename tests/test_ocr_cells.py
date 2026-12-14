"""Whole-token OCR regions, independent raw offsets and read-only equity addresses."""
import re
from dataclasses import asdict, replace

import pytest

from agent.extract import equity_coverage as scope, ocr_cells
from agent.extract.pdf_text import Page
from agent.extract.pipeline import extract_pdf
from tests.test_equity_coverage import document, PERIOD, ITEMS, find
from tests.test_equity_scope import Provider


def scanned(**kwargs):
    pdf = document(**kwargs)
    page = pdf.pages[0]
    # Different physical character offsets, identical token order and identity.
    raw = '\n'.join(re.sub(r' {2,}', '      ', s).strip() for s in page.text.splitlines())
    layout = '\n'.join(' '*13+s if s else '' for s in page.text.splitlines())
    return replace(pdf, pages=(replace(page, text=raw, layout_text=layout, method='ocr'),))


@pytest.mark.parametrize('width,offset', [(58, 0), (64, 17), (72, 4), (90, 30)])
def test_owner_addresses_use_layout_and_cite_original_raw_spans(width, offset):
    pdf = scanned(width=width, offset=offset);before = asdict(pdf)
    report = scope.audit(pdf, PERIOD, ITEMS, version=4)
    assert report['state_counts'] == {'numeric_candidate': 20}
    assert not report['financial_admission'] and report['provider_calls'] == report['new_ocr_calls'] == 0
    for row in report['observations']:
        proof = row['ocr_cell'];page = pdf.pages[0]
        text = ocr_cells.source_text(page, proof)
        assert text in ('80', '20', '100', '(80)', '(20)', '(100)')
        assert proof['raw_start'] != proof['layout_left']
        assert not proof['source_text_changed'] and not proof['financial_admission']
    scope.verify_inventory(report['inventory'], pdf)
    assert asdict(pdf) == before


@pytest.mark.parametrize('version', [1, 2, 3])
def test_legacy_ocr_inventory_stays_unresolved(version):
    assert scope.audit(scanned(), PERIOD, ITEMS, version=version)['state_counts'] == {'unresolved': 20}


@pytest.mark.parametrize('change', ['missing', 'word', 'line', 'tab'])
def test_absent_or_inconsistent_layout_never_produces_candidates(change):
    pdf = scanned();page = pdf.pages[0];layout = page.layout_text
    if change == 'missing':layout = None
    if change == 'word':layout = layout.replace('100', '101', 1)
    if change == 'line':layout = layout.replace('\n', ' ', 1)
    if change == 'tab':layout = '\t'+layout
    report = scope.audit(replace(pdf, pages=(replace(page, layout_text=layout),)), PERIOD, ITEMS, version=4)
    assert report['state_counts'] == {'unresolved': 20}


@pytest.mark.parametrize('left,right', [(4, None), (0, 7), (0, 10), (6, None)])
def test_layout_boundaries_cannot_cut_a_word_or_raw_group(left, right):
    page = Page(1, 'Label      (20 354)', 'ocr', 'Label                (20     354)')
    # 7 and 10 are whitespace before the amount, hence safe label regions.
    if right in (7, 10):
        assert ocr_cells.source_text(page, ocr_cells.region(page, 1, left, right)) == 'Label'
    elif left == 6:
        assert ocr_cells.source_text(page, ocr_cells.region(page, 1, left, right)) == '(20 354)'
    else:
        with pytest.raises(ValueError):ocr_cells.region(page, 1, left, right)


@pytest.mark.parametrize('left,right', [(0, 26), (25, None), (0, 24), (23, None)])
def test_separator_inside_space_grouped_amount_is_rejected(left, right):
    page = Page(1, 'Label      (20 354)', 'ocr', 'Label                (20     354)')
    with pytest.raises(ValueError):ocr_cells.region(page, 1, left, right)


@pytest.mark.parametrize('change', ['span', 'token', 'page', 'line', 'raw_hash', 'layout_hash'])
def test_saved_address_must_revalidate_against_exact_page(change):
    page = Page(7, 'Loss      (20 354)', 'ocr', 'Loss                   (20     354)')
    proof = ocr_cells.region(page, 1, 15)
    if change == 'span':proof['raw_start'] += 1
    if change == 'token':proof['token_indices'] = [0]
    if change == 'page':proof['page'] = 8
    if change == 'line':proof['line'] = 0
    if change == 'raw_hash':page = replace(page, text=page.text+' ')
    if change == 'layout_hash':page = replace(page, layout_text=page.layout_text+' ')
    with pytest.raises(ValueError):ocr_cells.source_text(page, proof)


def test_blank_dash_and_bad_selected_token_are_distinct_and_not_zero():
    pdf = scanned();page = pdf.pages[0];raw = page.text.splitlines();layout = page.layout_text.splitlines()
    for lines in (raw, layout):
        # A blank final slot is preserved without borrowing the preceding component.
        lines[5] = re.sub(r'100\s*$', '', lines[5])
        lines[6] = re.sub(r'100\s*$', '-', lines[6])
        lines[8] = re.sub(r'\(100\)\s*$', '{100)', lines[8])
    pdf = replace(pdf, pages=(replace(page, text='\n'.join(raw), layout_text='\n'.join(layout)),))
    report = scope.audit(pdf, PERIOD, ITEMS, version=4)
    assert find(report, 'eq_profit_total', 2023)['source_state'] == 'blank'
    assert find(report, 'eq_comprehensive_total', 2023)['source_state'] == 'dash'
    assert find(report, 'eq_profit_total')['source_state'] == 'unresolved'


def test_equal_amounts_do_not_infer_parent_owner_or_remove_duplicate_tables():
    pdf = scanned(headers=('Share capital', 'Retained earnings', 'Non-controlling interests', 'Total equity'),
                  values=('100', '100', '100', '100'))
    report = scope.audit(pdf, PERIOD, ITEMS, version=4)
    assert find(report, 'eq_closing_parent')['source_state'] == 'unresolved'
    assert find(report, 'eq_closing_total')['source_state'] == 'numeric_candidate'
    pdf = replace(pdf, pages=(*pdf.pages, replace(pdf.pages[0], number=2)))
    assert find(scope.audit(pdf, PERIOD, ITEMS, version=4), 'eq_closing_total')['source_state'] == 'ambiguous'


def test_january_does_not_replace_previous_december_and_combined_definition_stays_unresolved():
    pdf = scanned(january=True);page = pdf.pages[0]
    pdf = replace(pdf, pages=(replace(page,
        text=page.text.replace('Profit for the period', 'Profit and comprehensive income'),
        layout_text=page.layout_text.replace('Profit for the period', 'Profit and comprehensive income')),))
    report = scope.audit(pdf, PERIOD, ITEMS, version=4)
    assert find(report, 'eq_opening_total', 2023)['source_state'] == 'unresolved'
    assert all(r['source_state'] == 'unresolved' for r in report['observations'] if r['item_id'].startswith('eq_profit_'))


def test_layout_changes_in_whitespace_invalidate_existing_inventory():
    pdf = scanned();ledger = scope.inventory(pdf, version=4);page = pdf.pages[0]
    pdf = replace(pdf, pages=(replace(page, layout_text=page.layout_text+' '),))
    with pytest.raises(ValueError):scope.verify_inventory(ledger, pdf)


def test_unrelated_corrupt_component_is_preserved_and_never_used_as_total():
    pdf = scanned();page = pdf.pages[0]
    pdf = replace(pdf, pages=(replace(page, text=page.text.replace('(80)', '{80)'),
        layout_text=page.layout_text.replace('(80)', '{80)')),))
    before = asdict(pdf);report = scope.audit(pdf, PERIOD, ITEMS, version=4)
    assert find(report, 'eq_profit_parent')['source_state'] == 'unresolved'
    total = find(report, 'eq_profit_total')
    assert total['source_state'] == 'numeric_candidate'
    assert ocr_cells.source_text(pdf.pages[0], total['ocr_cell']) == '(100)'
    assert asdict(pdf) == before


def test_address_inventory_contains_no_financial_values_or_statuses():
    report = scope.audit(scanned(), PERIOD, ITEMS, version=4)
    keys = set()
    def walk(value):
        if isinstance(value, dict):
            keys.update(value)
            for child in value.values():walk(child)
        elif isinstance(value, list):
            for child in value:walk(child)
    walk(report)
    assert not keys & {'value', 'raw_value', 'facts', 'normalized_value', 'check_status'}


def test_read_only_v4_cannot_enter_financial_pipeline(tmp_path):
    pdf = scanned();ledger = scope.inventory(pdf, version=4);provider = Provider()
    with pytest.raises(ValueError):scope.verify_facts([], ledger, PERIOD)
    with pytest.raises(ValueError):scope.schema_validator(ledger, PERIOD)
    with pytest.raises(ValueError):
        extract_pdf(pdf, provider, ticker='TEST', entity_token='ТЕСТ', period=PERIOD,
            line_items=ITEMS, output=tmp_path/'extraction', sections=('equity',), compact=True,
            source_scope_version=1, equity_scope_version=4)
    assert not provider.requests

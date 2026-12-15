"""Complete physical-row coverage and source-backed subtotal membership, without amounts."""
import copy
from dataclasses import asdict,replace

import pytest

from agent.extract import equity_composition as composition
from agent.extract.pdf_text import Page
from tests.test_equity_coverage import document,PERIOD
from tests.test_equity_ocr_contract import scanned


def row(label,values=('-', '5', '2', '7')):
    return label.ljust(65)+''.join(str(v).rjust(58) for v in values)


def source(extra=None):
    pdf=document();lines=pdf.pages[0].text.splitlines()
    lines[9:9]=[row('Other comprehensive income')]
    lines[11:11]=extra if extra is not None else [row('Paid-in capital')]
    return replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)),))


def current(report):return next(w for w in report['windows'] if w['end']=='2024-12-31')


def test_complete_source_rows_exclude_subtotal_components_from_closing_sum():
    pdf=source();before=asdict(pdf);report=composition.inventory(pdf,PERIOD);w=current(report)
    assert w['composition_candidate_complete'] and w['all_physical_lines_accounted']
    nodes={n['kind']:n for n in w['nodes']}
    closing=w['graph']['edges'][-1]
    assert closing['children']==[nodes[k]['id'] for k in ('opening','comprehensive','owner_contribution')]
    assert w['graph']['edges'][0]['children']==[nodes[k]['id'] for k in ('profit','other_comprehensive')]
    assert not report['financial_admission'] and not report['full_equity_bridge_accepted']
    assert report['provider_calls']==report['new_ocr_calls']==0 and asdict(pdf)==before
    composition.verify_inventory(report,pdf,PERIOD)


@pytest.mark.parametrize('caption,kind',[
    ('Чистый убыток и совокупный расход за год','combined_profit_comprehensive'),
    ('Profit and comprehensive income for the year','combined_profit_comprehensive'),
    ('Прочий совокупный доход за период','other_comprehensive'),
    ('Оплаченный акционерами капитал','owner_contribution'),
    ('Эмиссионный доход от размещения акций 19','share_issuance'),
    ('Дивиденды, объявленные компанией','dividends_declared'),
    ('Невостребованные дивиденды','dividends_restored'),
    ('Выкуп неконтролирующих долей владения','nci_purchase'),
    ('Опционы, выданные по программам вознаграждения работников','share_based_payments'),
    ('Переклассификация резерва','internal_transfer_unresolved'),
    ('Прочее','other_movement_unresolved'),('Unknown movement','unresolved')])
def test_generic_source_captions_have_explicit_distinct_semantics(caption,kind):
    assert composition.caption_kind(caption)==kind


def test_combined_definition_is_one_node_and_never_two_profit_and_comprehensive_facts():
    pdf=source();lines=pdf.pages[0].text.splitlines()
    lines[8:11]=[row('Profit and comprehensive income for the year')]
    report=composition.inventory(replace(pdf,pages=(replace(pdf.pages[0],text='\n'.join(lines)),)),PERIOD)
    w=current(report);kinds=[n['kind'] for n in w['nodes']]
    assert kinds==['opening','combined_profit_comprehensive','owner_contribution','closing']
    assert w['composition_candidate_complete'] and len(w['graph']['closing_frontier'])==3


@pytest.mark.parametrize('caption',['Unknown movement','Прочее','Переклассификация между компонентами'])
def test_unknown_or_internal_transfers_block_completeness_without_zero_inference(caption):
    w=current(composition.inventory(source([row(caption)]),PERIOD))
    assert not w['composition_candidate_complete'] and w['graph']['issues']
    assert w['nodes'][-2]['kind'].endswith('unresolved')


def test_owner_subtotal_requires_literal_heading_and_consumes_its_components_once():
    rows=[row('Transactions with owners',('', '', '', '')),row('Paid-in capital'),
          row('Dividends declared'),row('Total transactions with owners')]
    w=current(composition.inventory(source(rows),PERIOD));assert w['composition_candidate_complete']
    assert w['graph']['edges'][-2]['operation']=='owner_transactions'
    assert len(w['graph']['edges'][-2]['children'])==2
    assert len(w['graph']['closing_frontier'])==3
    bad=current(composition.inventory(source(rows[1:]),PERIOD))
    assert not bad['composition_candidate_complete']


def test_heading_with_monetary_content_cannot_hide_a_source_movement():
    w=current(composition.inventory(source([row('Transactions with owners')]),PERIOD))
    assert not w['composition_candidate_complete']
    assert any('heading' in s for s in w['graph']['issues'])


@pytest.mark.parametrize('total',['-','', '{7)'])
def test_missing_dashed_or_corrupt_required_total_is_not_zero(total):
    w=current(composition.inventory(source([row('Paid-in capital',('-', '5','2',total))]),PERIOD))
    assert not w['composition_candidate_complete'] and w['unavailable_total_cells']


def test_multiline_caption_keeps_every_original_line_and_hash():
    w=current(composition.inventory(source([
        'Paid-in',row('capital')]),PERIOD))
    node=w['nodes'][-2]
    assert [p['raw_caption'] for p in node['caption_parts']]==['Paid-in','capital']
    assert node['kind']=='owner_contribution' and len(node['source_line_sha256'])==2
    assert w['composition_candidate_complete']


def test_ocr_uses_independent_raw_cell_spans_and_preserves_literal_january_date():
    pdf=scanned();page=pdf.pages[1]
    pdf=replace(pdf,pages=(pdf.pages[0],replace(page,
        text=page.text.replace('31 December 2022','1 January 2023'),
        layout_text=page.layout_text.replace('31 December 2022','1 January 2023'))))
    report=composition.inventory(pdf,PERIOD)
    assert len(report['windows'])==2
    assert report['windows'][0]['opening_literal_date']=='2023-01-01'
    assert all(n['ocr_cells'] for w in report['windows'] for n in w['nodes'])
    assert all(w['all_physical_lines_accounted'] for w in report['windows'])
    composition.verify_inventory(report,pdf,PERIOD)


def test_identical_duplicate_presentations_remain_ambiguous():
    pdf=source();pdf=replace(pdf,pages=(*pdf.pages,replace(pdf.pages[0],number=2)))
    report=composition.inventory(pdf,PERIOD)
    assert len(report['windows'])==4 and not any(w['composition_candidate_complete'] for w in report['windows'])


def test_repeated_comprehensive_rows_do_not_create_an_additional_movement():
    pdf=source();page=pdf.pages[0];lines=page.text.splitlines();lines.insert(11,lines[10])
    w=current(composition.inventory(replace(pdf,pages=(replace(page,text='\n'.join(lines)),)),PERIOD))
    assert not w['composition_candidate_complete']
    assert any('Repeated comprehensive' in issue for issue in w['graph']['issues'])


@pytest.mark.parametrize('change',['double_child','forward','closing_frontier','unaccounted'])
def test_graph_cannot_double_count_or_omit_a_monetary_node(change):
    w=current(composition.inventory(source(),PERIOD));result=copy.deepcopy(w['graph']);nodes=w['nodes']
    if change=='double_child':result['edges'][-1]['children'].append(result['edges'][0]['children'][0])
    if change=='forward':result['edges'][0]['children']=[nodes[-1]['id']]
    if change=='closing_frontier':result['closing_frontier']=[]
    if change=='unaccounted':result['edges'][0]['children']=[]
    with pytest.raises(ValueError):composition.verify_graph(nodes,result)


def test_original_source_and_saved_caption_changes_invalidate_inventory():
    pdf=source();report=composition.inventory(pdf,PERIOD);changed=copy.deepcopy(report)
    changed['windows'][-1]['nodes'][-2]['caption_parts'][0]['raw_caption']='Different movement'
    with pytest.raises(ValueError):composition.verify_inventory(changed,pdf,PERIOD)
    page=pdf.pages[0];pdf=replace(pdf,pages=(replace(page,text=page.text+'\n '),))
    with pytest.raises(ValueError):composition.verify_inventory(report,pdf,PERIOD)

"""All source rows and subtotal membership in equity windows; no monetary facts or approval."""
import hashlib
import re
from collections import Counter

from agent.extract import equity_coverage as equity, source_scope

VERSION = 1
_OWNERS = {'owner_contribution', 'share_issuance', 'dividends_declared', 'dividends_restored',
           'nci_purchase', 'share_based_payments', 'owner_interest_change'}
_CI_PARTS = {'profit', 'other_comprehensive', 'comprehensive_component'}


def caption_kind(caption,*,version=VERSION):
    if type(version) is not int or version not in (1,2):raise ValueError('Unknown equity composition inventory version')
    """Explicit source semantics only. No nearest dictionary item or amount comparison."""
    text = equity._compact([caption])
    if re.search(r'(?:прибыл|убыт|profit|loss).*(?:\sи\s.*совокупн|\sand\s.*comprehensive)', text):
        return 'combined_profit_comprehensive'
    if equity._flow_kind(text) == 'comprehensive':return 'comprehensive'
    if equity._flow_kind(text) == 'profit':return 'profit'
    if re.match(r'^(?:прочий\s+совокупн\w*\s+(?:доход|расход)|other comprehensive (?:income|loss))\b', text):
        return 'other_comprehensive'
    if (re.search(r'за вычетом налога|net of tax', text) and
            re.match(r'^(?:эффект от пересчет|изменение справедливой стоимости|выбытие дочерн|currency translation|fair value|disposal of subsidiar)', text)):
        return 'comprehensive_component'
    if re.match(r'^(?:итого|всего|total)\b', text) and re.search(r'операци.*(?:владельц|собственник|акционер)|transactions with owners', text):
        return 'owner_subtotal'
    if re.match(r'^(?:операции с (?:владельц|собственник|акционер)|transactions with owners)', text):return 'owner_heading'
    if re.match(r'^(?:прочий совокупн|other comprehensive)', text):return 'comprehensive_heading'
    if re.match(r'^(?:оплаченный(?: акционерами)? капитал|взносы .*в капитал|capital contributions|paid[- ]in capital)', text):
        return 'owner_contribution'
    if re.match(r'^(?:эмиссионный доход от размещения акций|выпуск акций|share issuance|issue of shares)', text):return 'share_issuance'
    if re.match(r'^(?:невостребованн|восстановленн|unclaimed dividends|restored dividends)', text):return 'dividends_restored'
    if re.match(r'^(?:дивиденды.*объявлен|declared dividends|dividends declared)', text):return 'dividends_declared'
    if re.match(r'^(?:выкуп неконтролирующ|purchase of non[- ]controlling)', text):return 'nci_purchase'
    if re.match(r'^(?:опционы.*вознагражден|share[- ]based payments)', text):return 'share_based_payments'
    if re.match(r'^(?:изменение доли неконтролирующ|changes? in non[- ]controlling)', text):return 'owner_interest_change'
    if re.match(r'^(?:перенос|переклассификац|reclassification|transfer between)', text):return 'internal_transfer_unresolved'
    if re.fullmatch(r'прочее|прочие (?:изменения|движения)|other (?:changes|movements)', text):return 'other_reported' if version==2 else 'other_movement_unresolved'
    return 'unresolved'


def _row(page, number, columns):
    raw = page.text.splitlines()[number-1]
    if page.method == 'ocr':
        label, cells, proofs = equity._ocr_row(page, number, columns)
        return label, cells, proofs
    left = columns[0]['left']
    return raw[:left].strip(), equity._cell_states(raw, columns), {}


def _nodes(page, table, opening, closing,*,version=VERSION):
    lines = page.text.splitlines();columns = table['columns'];nodes = [];pending = []
    start = opening['evidence']['start_line'];end = closing['evidence']['start_line']
    ignored = []
    def append(parts, cells, proofs, kind=None, issue=None):
        first, last = parts[0]['line'], parts[-1]['line']
        caption = ' '.join(part['raw_caption'] for part in parts if part['raw_caption'])
        node = {'id':f'p{page.number}-l{first}-{last}',
            'evidence':{'page':page.number,'start_line':first,'end_line':last},
            'caption_parts':parts,'semantic_caption':caption,'kind':kind or caption_kind(caption,version=version),
            'source_line_sha256':[hashlib.sha256(lines[n-1].encode()).hexdigest() for n in range(first,last+1)],
            'cell_states':cells,'ocr_cells':proofs,'issues':[issue] if issue else []}
        nodes.append(node)
    for number in range(start, end+1):
        raw = lines[number-1]
        if not raw.strip():
            ignored.append(number);continue
        try:label,cells,proofs = _row(page,number,columns)
        except ValueError:
            if pending:
                append(pending,{}, {},'unresolved','Unfinished source caption before invalid geometry');pending=[]
            append([{'line':number,'raw_caption':raw}],{}, {},'unresolved','Source caption/cell geometry is unresolved')
            continue
        part = {'line':number,'raw_caption':label}
        if number in (start,end):
            if pending:
                append(pending,{}, {},'unresolved','Caption has no monetary row');pending=[]
            append([part],cells,proofs,'opening' if number==start else 'closing')
            continue
        kind = caption_kind(label,version=version)
        nonblank = any(state != 'blank' for state in cells.values())
        geometry = page.layout_text.splitlines()[number-1] if page.method=='ocr' else raw
        if kind in ('owner_heading','comprehensive_heading') and geometry[columns[0]['left']:].strip():
            append(pending+[part],cells,proofs,'unresolved','Section heading has content in monetary columns');pending=[]
            continue
        # A caption-only physical line may continue into the next monetary row.
        if not nonblank:
            if kind in ('owner_heading','comprehensive_heading'):
                if pending:append(pending,{}, {},'unresolved','Caption interrupted by a section heading');pending=[]
                append([part],cells,proofs,kind)
            elif page.method=='native' and raw[columns[0]['left']:].strip():
                if pending:append(pending,{}, {},'unresolved','Caption has no bound monetary row');pending=[]
                append([{'line':number,'raw_caption':raw}],cells,proofs,'unresolved',
                       'Unclassified content extends into monetary columns')
            else:pending.append(part)
            continue
        parts = pending+[part];pending=[]
        append(parts,cells,proofs,issue=None if any(p['raw_caption'] for p in parts) else 'Monetary row has no source caption')
    if pending:append(pending,{}, {},'unresolved','Unfinished final source caption')
    return nodes, ignored


def graph(nodes):
    """A frontier consumes children once. Unknown/unsupported membership blocks completeness."""
    frontier=[];edges=[];issues=[];ci=[];owners=[];owner_section=False
    ids=[node['id'] for node in nodes]
    if len(ids)!=len(set(ids)):raise ValueError('Repeated equity composition node')
    for index,node in enumerate(nodes):
        identifier=node['id'];kind=node['kind']
        issues.extend(f'{identifier}: {issue}' for issue in node['issues'])
        if kind=='opening':
            if index!=0:issues.append('Opening balance appears inside the window')
            frontier.append(identifier)
        elif kind=='closing':
            if index!=len(nodes)-1:issues.append('Closing balance is not the final source row')
            edges.append({'parent':identifier,'children':list(frontier),'operation':'opening_plus_movements'})
        elif kind=='comprehensive_heading':
            continue
        elif kind=='owner_heading':
            owner_section=True;owners=[]
        elif kind in _CI_PARTS:
            if owner_section or owners:issues.append(f'{identifier}: comprehensive component inside owner transactions')
            ci.append(identifier);frontier.append(identifier)
        elif kind in ('comprehensive','combined_profit_comprehensive'):
            if owner_section or owners:issues.append(f'{identifier}: comprehensive subtotal crosses owner transactions')
            if kind=='combined_profit_comprehensive' and ci:
                issues.append(f'{identifier}: combined definition cannot absorb separately disclosed components')
            children=list(ci) if kind!='combined_profit_comprehensive' else []
            if children:
                if frontier[-len(children):]!=children:
                    issues.append(f'{identifier}: comprehensive children are not a contiguous source frontier')
                else:
                    frontier=frontier[:-len(children)]
                    edges.append({'parent':identifier,'children':children,'operation':'comprehensive_components'})
            frontier.append(identifier);ci=[]
        elif kind=='other_reported':
            if ci or owner_section:
                issues.append(f'{identifier}: reported other aggregate crosses an unfinished comprehensive or owner section')
            frontier.append(identifier)
        elif kind in _OWNERS:
            if ci:issues.append(f'{identifier}: owner movement interrupts comprehensive components without a subtotal')
            owners.append(identifier);frontier.append(identifier)
        elif kind=='owner_subtotal':
            if not owner_section or not owners or frontier[-len(owners):]!=owners:
                issues.append(f'{identifier}: owner subtotal requires a literal heading and contiguous owner children')
            else:
                edges.append({'parent':identifier,'children':list(owners),'operation':'owner_transactions'})
                frontier=frontier[:-len(owners)]
            frontier.append(identifier);owners=[];owner_section=False
        else:
            issues.append(f'{identifier}: unresolved source movement or internal transfer')
            frontier.append(identifier)
    if not nodes or nodes[0]['kind']!='opening' or nodes[-1]['kind']!='closing':issues.append('Literal opening and closing rows required')
    kinds=Counter(n['kind'] for n in nodes)
    if kinds['comprehensive']+kinds['combined_profit_comprehensive']>1:
        issues.append('Repeated comprehensive representations cannot be selected or added by equal amounts')
    if kinds['profit']>1 or kinds['other_comprehensive']>1:
        issues.append('Repeated profit or OCI definitions require a separate source composition decision')
    if kinds['other_reported']>1:
        issues.append('Repeated reported other aggregates require separate source definitions')
    # Components without an explicitly disclosed comprehensive subtotal are not assumed complete.
    if ci:issues.append('No explicit comprehensive subtotal closes the disclosed components')
    result={'edges':edges,'closing_frontier':frontier,'issues':list(dict.fromkeys(issues))}
    verify_graph(nodes,result)
    return result


def verify_graph(nodes, result):
    order={node['id']:i for i,node in enumerate(nodes)};consumed=set()
    if len(order)!=len(nodes):raise ValueError('Repeated equity composition node')
    for edge in result['edges']:
        parent=edge['parent'];children=edge['children']
        if parent not in order or len(children)!=len(set(children)):
            raise ValueError('Unknown or repeated equity graph member')
        for child in children:
            if child not in order or order[child]>=order[parent] or child in consumed:
                raise ValueError('Forward, duplicate or already consumed equity graph member')
            consumed.add(child)
    if len(result['closing_frontier'])!=len(set(result['closing_frontier'])):
        raise ValueError('Duplicate final equity summand')
    if nodes and nodes[-1]['kind']=='closing':
        closing=[e for e in result['edges'] if e['parent']==nodes[-1]['id']]
        if len(closing)!=1 or closing[0]['children']!=result['closing_frontier']:
            raise ValueError('Closing edge differs from the final source frontier')
        required={n['id'] for n in nodes if n['kind'] not in ('closing','owner_heading','comprehensive_heading')}
        if not required<=consumed:raise ValueError('Unaccounted monetary source node')
    return True


def inventory(pdf, period,*,version=VERSION):
    if type(version) is not int or version not in (1,2):raise ValueError('Unknown equity composition inventory version')
    ledger=equity.inventory(pdf,version=5)
    primary=source_scope.primary_view(pdf,source_scope.inventory(pdf));pages={p.number:p for p in primary.pages}
    windows=[];table_issues=[]
    for table in ledger['tables']:
        if table['issues']:
            table_issues.append({'page':table['page'],'issues':table['issues']});continue
        balances=[r for r in table['rows'] if r['kind']=='balance']
        totals=[c for c in table['columns'] if c['owner']=='total']
        for opening,closing in zip(balances,balances[1:]):
            matching=[w for w in opening.get('opening_windows',[]) if w['end']==closing['literal_date']]
            if len(matching)!=1:continue
            window=matching[0]
            if (window['start'],window['end']) not in {(str(w.start),str(w.end)) for w in (period,period.shift_years(-1))}:continue
            page=pages[table['page']];nodes,ignored=_nodes(page,table,opening,closing,version=version);structure=graph(nodes)
            if len(totals)!=1:structure['issues'].append('Missing or repeated explicit total equity column')
            total=totals[0]['id'] if len(totals)==1 else None
            by_id={n['id']:n for n in nodes}
            required=set(structure['closing_frontier'])|{nodes[-1]['id']}
            unavailable=[identifier for identifier in sorted(required) if by_id[identifier]['cell_states'].get(total)!='numeric_candidate']
            if unavailable:structure['issues'].append('Required total cells are blank, dashed or unresolved; no zero is inferred')
            for edge in structure['edges']:
                edge['all_total_members_numeric']=all(by_id[n]['cell_states'].get(total)=='numeric_candidate'
                    for n in [edge['parent'],*edge['children']])
            covered={n for node in nodes for n in range(node['evidence']['start_line'],node['evidence']['end_line']+1)}
            physical=set(range(opening['evidence']['start_line'],closing['evidence']['start_line']+1))
            if covered|set(ignored)!=physical:raise ValueError('Incomplete physical-row composition inventory')
            windows.append({'page':page.number,'method':page.method,'start':window['start'],'end':window['end'],
                'opening_literal_date':opening['literal_date'],'closing_literal_date':closing['literal_date'],
                'evidence':{'page':page.number,'start_line':min(physical),'end_line':max(physical)},
                'nodes':nodes,'ignored_blank_lines':ignored,'all_physical_lines_accounted':True,
                'graph':structure,'unavailable_total_cells':unavailable,
                'composition_candidate_complete':not structure['issues'],'financial_admission':False})
    counts=Counter((w['start'],w['end']) for w in windows)
    for window in windows:
        if counts[(window['start'],window['end'])]>1:
            window['graph']['issues'].append('Repeated complete literal window; no presentation is selected by equal amounts')
            window['composition_candidate_complete']=False
    body={'version':version,'pdf_sha256':pdf.sha256,'report_period':{'start':str(period.start),'end':str(period.end),'kind':period.kind},
        'equity_source_scope':ledger,'windows':windows,'table_issues':table_issues,
        'node_kind_counts':dict(Counter(n['kind'] for w in windows for n in w['nodes'])),
        'provider_calls':0,'new_ocr_calls':0,'source_text_changed':False,'financial_admission':False,
        'source_absence_inferred':False,'full_equity_bridge_accepted':False}
    return {**body,'sha256':equity._digest(body)}


def verify_inventory(report,pdf,period):
    if report!=inventory(pdf,period):raise ValueError('Equity composition differs from the original source and literal window')

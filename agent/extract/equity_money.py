"""Opt-in monetary source composition, portable replay and candidate identities; no implicit admission."""
import json
from dataclasses import asdict
from datetime import date

from agent import config
from agent.extract import equity_composition as composition, equity_coverage as equity
from agent.extract.pdf_text import PDFText,Page
from agent.metrics.engine import Period

VERSION=1
JANUARY_ITEM='eq_opening_january_total'
MAX_SOURCE_BYTES=5_000_000
KINDS={
    'eq_movement_oci_total':'other_comprehensive',
    'eq_movement_owner_contribution_total':'owner_contribution',
    'eq_movement_share_issuance_total':'share_issuance',
    'eq_movement_dividends_declared_total':'dividends_declared',
    'eq_movement_dividends_restored_total':'dividends_restored',
    'eq_movement_nci_purchase_total':'nci_purchase',
    'eq_movement_share_based_payments_total':'share_based_payments',
    'eq_movement_owner_interest_change_total':'owner_interest_change',
    'eq_movement_combined_profit_comprehensive_total':'combined_profit_comprehensive',
    'eq_movement_owner_transactions_total':'owner_subtotal'}
OTHER_ITEM='eq_movement_other_reported_total'
V3_KINDS={OTHER_ITEM:'other_reported'}
BINDING_ITEMS=frozenset(KINDS)|{JANUARY_ITEM}|set(V3_KINDS)
NODE_ITEMS={v:k for k,v in (KINDS|V3_KINDS).items()}|{'opening':'eq_opening_total','closing':'eq_closing_total',
    'profit':'eq_profit_total','comprehensive':'eq_comprehensive_total'}
INSTRUCTION='''
Включён общий денежный состав капитала v1. Новые eq_movement_* используют только
единственную строку полного исходного графа и явную колонку общего капитала.
Не заменяй прочий совокупный доход итогом совокупного дохода. Совмещённая строка
прибыли и совокупного расхода — одно отдельное определение, не два факта.
Взнос владельцев в капитал не является денежным потоком ОДДС. Не подставляй ноль
при отсутствии строки, прочерке или пустоте. Подытог не суммируется повторно с детьми.
Числа копируй буквально из <SELECTED_COLUMN>; состав и финансовый допуск проверяются отдельно.
'''


def instruction(scope):
    if scope['version']==1:return INSTRUCTION
    result=INSTRUCTION+"\nКонтракт v2: eq_opening_january_total — отдельный остаток AT_DATE строго на буквальную дату 1 января. Не подменяй его 31 декабря и не заполняй им eq_opening_total. Если исходная строка дана на 31 декабря, январское наблюдение отсутствует.\n"
    if scope['version']>=3:
        result+="\nКонтракт v3: eq_movement_other_reported_total — только явная исходная строка Прочее/Прочие движения/Other changes как раскрытый агрегат общего капитала. Не расшифровывай его в FX, OCI, субсидии или денежный поток; не вычисляй остатком. Финансовая приёмка определения отдельная. Прочерк и отсутствие не являются нулём.\nДля каждого observations используй только его equity_column_context: raw_value — буквальный срез между SELECTED_COLUMN, включая скобки, знак, запятые и пробелы. Не заменяй скобки минусом, не выбирай число из соседней колонки или полной страницы. Если equity_binding_state не numeric_candidate, верни null даже при видимой похожей строке.\nunit_evidence должна указывать на заголовок единицы НА ТОЙ ЖЕ ФИЗИЧЕСКОЙ СТРАНИЦЕ, что evidence выбранных сумм. Выбери его из source_equity_unit_headers именно этой страницы. Одинаковая единица на предыдущей странице не является допустимым evidence. Не переноси общую unit_evidence с соседней страницы.\n"
    if scope['version']==4:result+='\nКонтракт v4: многострочная native-подпись связывается полным диапазоном evidence и отдельной amount_evidence. Сохрани все caption_parts без исправления текста; raw_value копируй только из исходной денежной строки. OCR-многострочность не разрешена этим контрактом.\n'
    return result


def _canonical(value):
    return json.loads(json.dumps(value,ensure_ascii=False,sort_keys=True,default=str))


def build_scope(pdf,period,*,version=VERSION):
    if type(version) is not int or version not in (1,2,3,4):raise ValueError('Unknown monetary composition version')
    snapshot=asdict(pdf)
    if len(json.dumps(snapshot,ensure_ascii=False).encode())>MAX_SOURCE_BYTES:
        raise ValueError('Portable equity composition source exceeds the explicit size limit')
    report=composition.inventory(pdf,period,**({'version':2} if version>=3 else {}))
    body={'version':version,'pdf_sha256':pdf.sha256,'source_snapshot':snapshot,
        'source_snapshot_sha256':equity._digest(snapshot),'composition':report}
    return {**body,'sha256':equity._digest(body)}


def verify_scope(scope,pdf=None):
    if (not isinstance(scope,dict) or set(scope)!={'version','pdf_sha256','source_snapshot',
            'source_snapshot_sha256','composition','sha256'} or type(scope['version']) is not int or scope['version'] not in (1,2,3,4)):
        raise ValueError('Invalid monetary equity composition scope')
    if equity._digest({k:v for k,v in scope.items() if k!='sha256'})!=scope['sha256']:
        raise ValueError('Monetary equity composition scope checksum differs')
    source=scope['source_snapshot']
    if (not isinstance(source,dict) or set(source)!={'sha256','pages','warnings','processing'}
            or source['sha256']!=scope['pdf_sha256'] or equity._digest(source)!=scope['source_snapshot_sha256']
            or len(json.dumps(source,ensure_ascii=False).encode())>MAX_SOURCE_BYTES):
        raise ValueError('Missing exact portable equity source snapshot')
    try:restored=PDFText(source['sha256'],tuple(Page(**p) for p in source['pages']),tuple(source['warnings']),source['processing'])
    except (TypeError,KeyError) as error:raise ValueError('Invalid portable equity source fields') from error
    if [p.number for p in restored.pages]!=list(range(1,len(restored.pages)+1)) or not restored.pages:
        raise ValueError('Portable equity source physical pages differ')
    if any(not isinstance(p.text,str) or p.method not in ('native','ocr','unreadable') or
           (p.layout_text is not None and not isinstance(p.layout_text,str)) for p in restored.pages):
        raise ValueError('Portable equity source page data differ')
    try:
        raw=scope['composition']['report_period']
        period=Period(date.fromisoformat(raw['start']),date.fromisoformat(raw['end']),raw['kind'])
    except (TypeError,KeyError,ValueError) as error:raise ValueError('Invalid monetary composition report period') from error
    if scope['composition']!=composition.inventory(restored,period,**({'version':2} if scope['version']>=3 else {})):
        raise ValueError('Equity composition/geometry differs from the original portable source')
    if pdf is not None and _canonical(asdict(pdf))!=_canonical(source):
        raise ValueError('Equity composition source differs from the original PDF/OCR')
    return restored,period


def extra_coverage(scope,plan,period):
    report=scope['composition'];ledger=report['equity_source_scope'];result=[]
    kinds=KINDS|V3_KINDS if scope['version']>=3 else KINDS
    for observation in plan:
        item=observation['item_id']
        if item not in kinds:continue
        record={k:observation[k] for k in ('item_id','period_start','period_end','column_header')}
        record.update(statement='equity',source_state='unresolved',evidence=[],equity_coverage_version=5,
            equity_composition_version=scope['version'] if scope['version']>=3 else 1,equity_composition_sha256=scope['sha256'])
        candidates=[]
        for window in report['windows']:
            if (not window['composition_candidate_complete'] or (window['start'],window['end'])!=
                    (observation['period_start'],observation['period_end']) or observation['column_header']!=window['end'][:4]):continue
            table=next(t for t in ledger['tables'] if t['page']==window['page'])
            totals=[c for c in table['columns'] if c['owner']=='total']
            if len(totals)!=1:continue
            column=totals[0]
            for node in window['nodes']:
                if node['kind']!=kinds[item]:continue
                multiline=None
                if node['evidence']['start_line']!=node['evidence']['end_line']:
                    if scope['version']!=4:continue
                    from agent.extract import equity_multiline
                    multiline=equity_multiline.binding(scope['source_snapshot'],table,node,column)
                    if multiline is None:continue
                state=node['cell_states'].get(column['id'])
                if state is None:continue
                bound={'source_state':state,'evidence':[node['evidence']],
                    'source_original_name':node['caption_parts'][0]['raw_caption'],'owner_column':column,
                    'source_line_sha256':node['source_line_sha256'][0],
                    'header_evidence':table['header_evidence'],'column_geometry_evidence':table['column_geometry_evidence'],
                    'date_evidence':[window['nodes'][0]['evidence'],window['nodes'][-1]['evidence']],
                    'composition_node_id':node['id'],'composition_window':{'start':window['start'],'end':window['end']}}
                if multiline is not None:bound.update(multiline,equity_composition_version=4)
                if column['id'] in node['ocr_cells']:bound['ocr_cell']=node['ocr_cells'][column['id']]
                candidates.append(bound)
        if len(candidates)==1:record.update(candidates[0])
        elif candidates:record.update(source_state='ambiguous',evidence=[r['evidence'][0] for r in candidates])
        else:record['binding_issue']='No unique explicit component in a complete source composition window'
        result.append(record)
    if scope['version']>=2:
        january=[r for r in plan if r['item_id']==JANUARY_ITEM]
        for row in equity.source_coverage(ledger,january,period=period):
            row.update(equity_composition_version=scope['version'],equity_composition_sha256=scope['sha256'])
            result.append(row)
    return result


def coverage(scope,plan,period):
    extras=extra_coverage(scope,plan,period)
    legacy=equity.source_coverage(scope['composition']['equity_source_scope'],[r for r in plan if r['item_id'] not in BINDING_ITEMS],period=period)
    return legacy+extras


def all_extras(scope,period):
    from agent.extract.pipeline import observation_plan
    items={k:v for k,v in config.extraction_items(equity_composition=scope['version']).items() if k in BINDING_ITEMS}
    return extra_coverage(scope,observation_plan(items,period),period)


def _node_indices(node,window,facts,*,composition_version=1):
    item=NODE_ITEMS.get(node['kind']);indices=[]
    if composition_version>=2 and node['kind']=='opening' and window['opening_literal_date']==window['start']:
        item=JANUARY_ITEM
    if item is None:return indices
    expected_start=None if node['kind'] in ('opening','closing') else window['start']
    expected_end=window['opening_literal_date'] if node['kind']=='opening' else window['end']
    for i,fact in enumerate(facts):
        evidence={'page':fact.evidence.page,'start_line':fact.evidence.start_line,'end_line':fact.evidence.end_line}
        if (fact.item_id==item and (str(fact.start) if fact.start else None)==expected_start
                and str(fact.end)==expected_end and fact.column_header==window['end'][:4] and evidence==node['evidence']):indices.append(i)
    return indices


def candidate_checks(facts,scope):
    from agent.checks.ifrs import _apply_check
    results=[]
    for window in scope['composition']['windows']:
        if not window['composition_candidate_complete']:continue
        nodes={n['id']:n for n in window['nodes']}
        for edge in window['graph']['edges']:
            ids=[*edge['children'],edge['parent']]
            terms={i:1 for i in edge['children']};terms[edge['parent']]=-1
            by_node={i:_node_indices(nodes[i],window,facts,composition_version=scope['version']) for i in ids}
            by_node={k:v for k,v in by_node.items() if v}
            basis={'equity_composition_version':scope['version'],'scope_sha256':scope['sha256'],
                'source_window':{k:window[k] for k in ('page','start','end')},'source_graph_edge':edge,
                'source_structure_candidate':True,'financial_structure_admitted':False}
            name='equity_composition_closure' if edge['operation']=='opening_plus_movements' else 'equity_composition_subtotal_'+edge['operation']
            check=_apply_check(name,date.fromisoformat(window['start']),date.fromisoformat(window['end']),
                terms,by_node,facts,['не_проверено']*len(facts),basis=basis,
                extra_disputed=tuple(k for k,v in by_node.items() if len(v)>1))
            if check:results.append(check)
    return tuple(results)


def append_checks(facts,scope,checks,statuses):
    extra=candidate_checks(facts,scope);statuses=list(statuses)
    for check in extra:
        if check.result.status=='расхождение':
            for index in check.fact_indices:statuses[index]='расхождение'
    return tuple(checks)+extra,tuple(statuses)


def reconciliation_checks(facts,scopes,admissions):
    """Expose a complete bridge in reports only when its independent journal revalidated."""
    from dataclasses import replace
    result=[]
    for scope in scopes:
        candidates=candidate_checks(facts,scope);result.extend(candidates)
        for check in candidates:
            if check.rule!='equity_composition_closure' or check.result.status!='пройдено':continue
            matching=[a for a in admissions if a['review']['composition_sha256']==scope['sha256']
                and a['review']['window']==check.basis['source_window']]
            if matching:
                result.append(replace(check,rule='complete_equity_rollforward',basis={**check.basis,
                    'financial_structure_admitted':True,'source_structure_reviewed':True,
                    'composition_review_sha256':matching[0]['review_sha256']}))
    return tuple(result)


def saved_bindings(run,pdf,period):
    processing=run['text_processing'];scope=processing.get('equity_composition_scope')
    if processing.get('equity_composition_version') not in (1,2,3,4) or type(processing.get('equity_composition_version')) is not int:
        raise ValueError('Missing monetary equity composition version')
    _,saved_period=verify_scope(scope,pdf)
    if scope['version']!=processing['equity_composition_version'] or scope['pdf_sha256']!=run['pdf_sha256'] or saved_period!=period:
        raise ValueError('Equity composition belongs to another PDF or period')
    if scope['composition']['equity_source_scope']!=processing['equity_source_scope']:
        raise ValueError('Equity composition and owner/date source scopes differ')
    if any(type(b.get('equity_composition_version')) is not int or b.get('equity_composition_version')!=scope['version'] or b.get('equity_composition_sha256')!=scope['sha256'] for b in run.get('batches',())):
        raise ValueError('Missing or inconsistent monetary composition batch binding')
    from agent.checks.document import _fact
    facts=tuple(_fact({**f,'start':str(f['start']) if f['start'] else None,'end':str(f['end'])}) for f in run.get('facts',()))
    from agent.extract.schemas import parse_amount
    from agent.metrics.data import normalize_money
    items=config.line_items()
    if any(parse_amount(f.raw_value,f.number_format)!=f.value or
           normalize_money(str(f.value),f.unit,items[f.item_id]['sign'])!=f.normalized for f in facts):
        raise ValueError('Monetary composition fact differs from its literal raw token or normalization')
    expected=_canonical([asdict(c) for c in candidate_checks(facts,scope)])
    actual=_canonical([c for c in run.get('checks',()) if c.get('rule','').startswith('equity_composition_')])
    if actual!=expected:raise ValueError('Saved equity composition identities differ from source-bound model facts')
    statuses=run.get('statuses',())
    if len(statuses)!=len(facts) or any(f.from_ocr and statuses[i]=='проверено_авто' for i,f in enumerate(facts)):
        raise ValueError('OCR composition cannot be approved automatically by arithmetic')
    for check in candidate_checks(facts,scope):
        if check.result.status=='расхождение' and any(statuses[i]!='расхождение' for i in check.fact_indices):
            raise ValueError('Saved composition hides a failed financial identity')
    return all_extras(scope,period)

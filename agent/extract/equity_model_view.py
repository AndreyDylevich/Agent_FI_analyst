"""Opt-in source-cell model view. Geometry supplies excerpts, never parsed financial amounts."""
import copy,hashlib

from agent import config
from agent.extract import equity_money as money,equity_coverage as equity
from agent.config import is_stock

VERSION=1
INSTRUCTION='''
Модель видит отдельные неизменённые исходные срезы колонок source_equity_cell_view.
Каждый source_fragment — буквальный текст одной выбранной ячейки исходного PDF/OCR;
Python не разбирал его как число. Копируй его в raw_value со скобками, знаком,
разделителями и внутренними пробелами. Не используй соседние значения или память.
original_name и evidence относятся к тому же cells-ключу; единица — только из
unit_headers этой физической страницы. Полные исходные строки сохранены вне model view
и будут проверены по оригиналу. Никаких вычислений, нормализации или статусов в ответе.
'''


def instruction(version):
    if version==1:return INSTRUCTION
    if version==2:return INSTRUCTION+'\nДля native-многострочной подписи caption_parts сохраняет каждую физическую часть. original_name копируй полностью из соответствующего cells-объекта; evidence включает всю подпись, amount_evidence указывает единственную строку денег. source_fragment относится только к amount_evidence, не к предыдущим строкам.\n'
    raise ValueError('Unknown source-cell model view version')


def _key(row):
    return row['item_id'],row['period_start'],row['period_end']


def plan(scope,items,period,*,version=VERSION):
    """Route numeric bindings by physical page/type; explicitly retain every other request."""
    if type(version) is not int or (version,scope['version']) not in ((1,3),(2,4)):raise ValueError('Source-cell view and composition versions differ')
    from agent.extract.pipeline import observation_plan
    requested=observation_plan(dict(sorted(items.items())),period)
    rows=money.coverage(scope,requested,period);by_key={_key(r):r for r in rows}
    if len(by_key)!=len(requested):raise ValueError('Unique source coverage for every requested observation required')
    methods={p['number']:p['method'] for p in scope['source_snapshot']['pages']}
    groups={};skipped=[]
    for observation in requested:
        row=by_key[_key(observation)]
        if row['source_state']!='numeric_candidate':skipped.append(row);continue
        if len(row['evidence'])!=1:raise ValueError('Unique numeric source address required')
        page=row['evidence'][0]['page'];groups.setdefault((not is_stock(items[row['item_id']]),page),[]).append(observation)
    tasks=[]
    for (flow,page),observations in sorted(groups.items()):
        identifiers=sorted({r['item_id'] for r in observations});size=4 if methods[page]=='ocr' else 10
        for offset in range(0,len(identifiers),size):
            selected=identifiers[offset:offset+size]
            tasks.append({'page':page,'item_ids':selected,'observations':[r for r in observations if r['item_id'] in selected]})
    body={'version':version,'pdf_sha256':scope['pdf_sha256'],'composition_sha256':scope['sha256'],
        'requested_observations':requested,'skipped_observations':skipped,'tasks':tasks}
    return {**body,'sha256':equity._digest(body)}


def render(scope,coverage,*,version=VERSION):
    """Copy only the already bound raw column slice and the same-page unit header."""
    if type(version) is not int or (version,scope['version']) not in ((1,3),(2,4)):raise ValueError('Source-cell view and composition versions differ')
    pages={p['number']:p for p in scope['source_snapshot']['pages']};cells=[]
    if not coverage or any(r['source_state']!='numeric_candidate' for r in coverage):
        raise ValueError('Model view contains numeric source bindings only')
    numbers={r['evidence'][0]['page'] for r in coverage}
    if len(numbers)!=1:raise ValueError('A compact source view requires one physical page')
    page=pages[next(iter(numbers))];lines=page['text'].splitlines()
    headers=[u for u in scope['composition']['equity_source_scope']['unit_headers'] if u['page']==page['number']]
    if not headers or len({tuple(u['units']) for u in headers})!=1 or any(len(u['units'])!=1 for u in headers):
        raise ValueError('Unambiguous same-page source unit headers required')
    for header in headers:
        if '\n'.join(lines[header['start_line']-1:header['end_line']])!=header['quote']:
            raise ValueError('Source unit header differs from the original page')
    for row in coverage:
        if len(row['evidence'])!=1:raise ValueError('One source row required')
        ref=row['evidence'][0]
        multiline=ref['start_line']!=ref['end_line']
        extra={}
        if multiline:
            if version!=2 or page['method']!='native':raise ValueError('Multiline source cells require native view v2')
            from types import SimpleNamespace
            from agent.extract import equity_multiline
            quote='\n'.join(lines[ref['start_line']-1:ref['end_line']])
            line=equity_multiline.verify_quote(SimpleNamespace(**ref,quote=quote),row)
            extra={k:row[k] for k in ('multiline_binding_version','caption_parts','amount_evidence','source_span_sha256','source_span_line_sha256')}
        else:
            line=lines[ref['start_line']-1]
        if hashlib.sha256(line.encode()).hexdigest()!=row['source_line_sha256']:
            raise ValueError('Source row checksum differs')
        column=row['owner_column'];ocr=row.get('ocr_cell')
        left=ocr['raw_start'] if ocr else column['left'];right=ocr['raw_end'] if ocr else column['right']
        if right is None:right=len(line)
        if type(left) is not int or type(right) is not int or not 0<=left<right<=len(line):
            raise ValueError('Explicit original source column interval required')
        cells.append({**{k:row[k] for k in ('item_id','period_start','period_end','column_header')},
            'owner':column['owner'],'original_name':row['source_original_name'],'evidence':ref,
            'source_fragment':line[left:right],'source_interval':{'start_char':left,'end_char':right},
            'source_line_sha256':row['source_line_sha256'],'recognition_method':page['method'],**extra})
    body={'version':version,'pdf_sha256':scope['pdf_sha256'],'composition_sha256':scope['sha256'],
        'physical_page':page['number'],'unit_headers':headers,'cells':cells}
    return {**body,'sha256':equity._digest(body)}


def request_view(request,view):
    """Discard alternative columns and previous monetary facts from the model-only input."""
    result=copy.deepcopy(request);by_key={_key(r):r for r in view['cells']}
    result.pop('previous_facts',None);result.pop('source_presentation_scope',None)
    result['pages']=[{'page':view['physical_page'],'method':'source_unit_headers_only',
        'text':'\n'.join(f"L{u['start_line']:03d}|{u['quote']}" for u in view['unit_headers'])}]
    result['source_equity_unit_headers']=view['unit_headers'];result['source_equity_cell_view']=view
    observations=[]
    for old in result['requested_observations']:
        cell=by_key[_key(old)]
        row={k:old[k] for k in ('item_id','period_start','period_end','period_type','column_header')}
        row.update(equity_binding_state='numeric_candidate',original_name_hints=[cell['original_name']],
            source_row_hints=[cell['evidence']],equity_owner=cell['owner'],
            equity_column_context={**cell['evidence'],'owner':cell['owner'],
                'text':cell['original_name']+' <SELECTED_COLUMN> '+cell['source_fragment']+' </SELECTED_COLUMN>'})
        if 'dated_row_hints' in old:row['dated_row_hints']=[cell['evidence']]
        observations.append(row)
    result['requested_observations']=observations
    return result


def verify_saved_run(run,scope,period):
    """Called after ordinary original-source/monetary validation; no financial gate is relaxed."""
    processing=run['text_processing'];marked='equity_model_view_version' in processing or 'equity_model_view_plan' in processing or any(
        any(k.startswith('equity_model_view') for k in b) for b in run.get('batches',()))
    if not marked:return
    if (type(processing.get('equity_model_view_version')) is not int or (processing['equity_model_view_version'],processing.get('equity_composition_version')) not in ((1,3),(2,4))):raise ValueError('Explicit source-cell view1/composition3 or view2/composition4 required')
    manifest=processing.get('equity_model_view_plan')
    if not isinstance(manifest,dict):raise ValueError('Source-cell routing/omission plan required')
    version=processing['equity_model_view_version']
    allowed=config.extraction_items(equity_composition=scope['version'])
    try:items={r['item_id']:allowed[r['item_id']] for r in manifest['requested_observations']}
    except (KeyError,TypeError) as error:raise ValueError('Invalid source-view request definitions') from error
    expected=plan(scope,items,period,version=version)
    if money._canonical(manifest)!=money._canonical(expected):raise ValueError('Source-cell routing or omissions differ from original source coverage')
    routes={(t['page'],tuple(t['item_ids'])):t for t in expected['tasks']}
    for batch in run.get('batches',()):
        route=routes.get((batch['target_pages'][0],tuple(batch['item_ids']))) if len(batch['target_pages'])==1 else None
        if route is None or type(batch.get('equity_model_view_version')) is not int or batch['equity_model_view_version']!=version:
            raise ValueError('Source-cell batch does not belong to its physical-page route')
        view=render(scope,money.coverage(scope,route['observations'],period),version=version)
        if (batch.get('equity_model_view_sha256')!=view['sha256'] or batch.get('equity_model_view_plan_sha256')!=expected['sha256']):
            raise ValueError('Source-cell view/plan checksum differs')
    actual={(f['item_id'],str(f['start']) if f['start'] else None,str(f['end']),'equity') for f in run['facts']}
    requested={(r['item_id'],r['period_start'],r['period_end'],'equity') for r in expected['requested_observations']}
    missing=sorted(requested-actual,key=lambda r:(r[0],r[2],r[3]))
    reported=[(r['item_id'],r['period_start'],r['period_end'],r['statement']) for r in run['missing_observations']]
    if reported!=missing or run.get('requested_observations_count')!=len(requested):
        raise ValueError('Source-cell view cannot hide requested observations or omissions')

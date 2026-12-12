"""Native-матрицы с многострочными подписями и собственным именованным итогом.

Суммы извлекает модель; геометрия только ограничивает и проверяет исходные ячейки.
Контракт v8 не переинтерпретирует описи v6/v7.
"""
import json,re,hashlib
from dataclasses import asdict
from datetime import date
from agent.extract import financing_matrix as base,note_scope
from agent.extract.horizontal_rollforward import boundary_date,compact_caption
from agent.extract.schemas import _keys,_object,_unique_object,citation,normalized_text,parse_amount
from agent.metrics.data import UNIT_MULTIPLIERS,normalize_money
from agent.checks.validate import reconcile

SYSTEM=base.NATIVE_SYSTEM+'''
Контракт v8: подпись одной строки может занимать несколько физических строк.
evidence охватывает ВСЮ её подпись и единственную денежную строку в конце.
values относятся только к end_line; children содержат end_line компонентов.
original_name включает полную собственную подпись, включая ссылки на примечания.
source_column_captions и source_row_labels дают буквальные подписи и физические диапазоны.
Копируй original_name буквально из них и enum, включая е/ё, дефисы, переносы и ссылки.
Орфографию не редактируй. evidence сохраняет разрешённые start_line/end_line.
Печатный итог может иметь собственное имя; скопируй его буквально, не переименовывай.
Все компоненты сохраняй, включая дивиденды, опционы, производные инструменты и прочие.
Это не превращает их в долг. Один конечный итог, без вложенных итогов.
Финансовые и операционные денежные потоки, приобретения/выбытия, FX, OCI,
справедливая стоимость и нераспределённая прибыль — отдельные исходные колонки.
Запятая может разделять тысячи. Для таких native-записей выбирай
comma_grouped_dot_decimal_native_spacing: он допускает пробел между цифрами
в полной группе после запятой, без исправления исходного текста. Иные цифры/знаки
не подставляй. При пробелах тысяч без запятых — space_grouped_decimal.
unit_evidence указывает строку единицы из unit_header_lines, а не строку года.'''


def monetary_line(line,left):
    value=line[left:].strip()
    return bool(value and re.search(r'[\d—–-]',value) and not re.search(r'[A-Za-zА-Яа-яЁё]',value))


def find_regions(pdf,period,*,note_scope_version):
    found=[];issues=[]
    for span in note_scope.note_spans(pdf,version=note_scope_version):
        if not {'debt','leases','financing'}&set(span.topics):continue
        page=pdf.pages[span.page-1]
        if page.method!='native':continue
        lines=page.text.splitlines();intro=normalized_text(' '.join(lines[span.start_line-1:span.end_line]))
        if not (re.search(r'обязательств|liabilit',intro,re.I) and re.search(r'финансов.{0,15}деятельност|financing activit',intro,re.I)):continue
        for bottom in range(span.start_line,span.end_line+1):
            candidates={}
            for gap in range(2,33):
                chunks=list(re.finditer(r'\S.*?(?=\s{'+str(gap)+r',}|$)',lines[bottom-1].rstrip()))
                if not 3<=len(chunks)<=12 or not all((re.fullmatch(r'20\d{2}(?:\s*г(?:ода|од|\.)?)?|года',chunks[i][0],re.I) or boundary_date(chunks[i][0])) for i in (0,-1)):continue
                left=max(0,(3*(chunks[0].start()+chunks[0].end())-(chunks[1].start()+chunks[1].end()))//4);first=bottom
                while first>max(span.start_line,bottom-12):
                    s=lines[first-2]
                    if s[:left].strip() or s.strip() and not re.search(r'[A-Za-zА-Яа-яЁё]',s):break
                    first-=1
                cols=base._columns(lines,first,bottom,chunks)
                if not cols:continue
                caps=['\n'.join(f['text'] for f in c['fragments']) for c in cols];opening,closing=boundary_date(caps[0]),boundary_date(caps[-1])
                if not(opening and closing and closing.year in (period.end.year,period.end.year-1) and opening==date(closing.year-1,12,31)):continue
                start=bottom+1
                while start<=span.end_line and not lines[start-1].strip():start+=1
                end=None;money=[]
                for n in range(start,min(span.end_line,start+80)+1):
                    s=lines[n-1]
                    if not s.strip():continue
                    if re.search(r'[A-Za-zА-Яа-яЁё]',s[left:]):break
                    if monetary_line(s,left):money.append(n);end=n
                if end is None or len(money)<3:continue
                cols=base._gutters(cols,lines,start,end)
                if not cols:continue
                region=base.MatrixRegion('financing',span.note_number,page.number,first,end,bottom,span.title,start,cols,closing.year)
                candidates[json.dumps(asdict(region),sort_keys=True)]=region
            if len(candidates)>1:issues.append(f'p{page.number}/L{bottom}: неоднозначная геометрия многострочной матрицы')
            elif candidates:found.append(next(iter(candidates.values())))
    return tuple(found),issues


def unit_lines(page):
    return [n for n,s in enumerate(page.text.splitlines(),1) if n<=note_scope.header_end(page) and re.search(r'руб|rouble|ruble',s,re.I) and re.search(r'миллион|млн|million|тыс|thousand|руб',s,re.I)]


def source_row_labels(page,region):
    """Только буквальные подписи/границы; денежные значения здесь не разбираются."""
    lines=page.text.splitlines();left=region.columns[0]['data_left'];previous=region.data_start-1;rows=[]
    for n in range(region.data_start,region.end_line+1):
        if not monetary_line(lines[n-1],left):continue
        start=next(j for j in range(previous+1,n+1) if lines[j-1].strip())
        caption='\n'.join(s[:left].strip() for s in lines[start-1:n] if s[:left].strip())
        rows.append({'start_line':start,'end_line':n,'original_name':caption});previous=n
    if not 3<=len(rows)<=15:raise ValueError('Нужны полные физические строки матрицы')
    return rows


def contract(pdf,region,period,*,note_scope_version):
    request,_,_=base.contract(pdf,region,period,note_scope_version=note_scope_version,inventory_version=8)
    request['unit_header_lines']=unit_lines(pdf.pages[region.page-1]);output=base.schema(region)
    labels=source_row_labels(pdf.pages[region.page-1],region)
    captions={c['id']:'\n'.join(f['text'] for f in c['fragments']) for c in region.columns}
    request.update(source_caption_contract=2,source_column_captions=captions,source_row_labels=labels)
    for key,caption in captions.items():output['properties']['columns']['properties'][key]['properties']['original_name']['enum']=[caption]
    rows=output['properties']['rows'];rows.update(minItems=len(labels),maxItems=len(labels));props=rows['items']['properties']
    props['original_name']['enum']=list(dict.fromkeys(r['original_name'] for r in labels))
    for field in ('start_line','end_line'):props['evidence']['properties'][field]={'type':'integer','enum':[r[field] for r in labels]}
    props['children']['items']={'type':'integer','enum':[r['end_line'] for r in labels[:-1]]}
    output['properties']['number_format']['enum'].append('comma_grouped_dot_decimal_native_spacing')
    if not request['unit_header_lines']:raise ValueError('Нет исходного заголовка единицы')
    for key in ('start_line','end_line'):output['properties']['unit_evidence']['properties'][key]={'type':'integer','enum':request['unit_header_lines']}
    digest=hashlib.sha256(json.dumps({'system':SYSTEM,'request':request,'schema':output},ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    return request,output,digest


def validate(content,pdf,region,*,ticker,entity_token,period,context):
    data=json.loads(content,object_pairs_hook=_unique_object);_keys(data,{'number_format','unit','unit_evidence','columns','rows'});ids=[c['id'] for c in region.columns];_keys(data['columns'],set(ids))
    if data['number_format'] not in ('space_grouped_decimal','comma_grouped_dot_decimal','comma_grouped_dot_decimal_native_spacing') or data['unit'] not in UNIT_MULTIPLIERS:raise ValueError('Неизвестный формат/масштаб')
    pages={p.number:p for p in pdf.pages};page=pages[region.page];lines=page.text.splitlines();unit=citation(data['unit_evidence'],pages)
    if page.method!='native' or unit.start_line!=unit.end_line or unit.start_line not in unit_lines(page) or unit.page!=region.page:raise ValueError('Единица требует исходную native-строку заголовка')
    pattern={'руб.':r'рубл|rouble|ruble','тыс. руб.':r'тыс|thousand','млн руб.':r'миллион|млн|million'}[data['unit']]
    if not re.search(pattern,unit.quote,re.I) or data['unit']=='руб.' and re.search(r'тыс|миллион|млн|thousand|million',unit.quote,re.I):raise ValueError('Масштаб не подтверждён заголовком')
    for i,col in enumerate(region.columns):
        v=data['columns'][col['id']];_keys(v,{'role','original_name'});role='opening' if i==0 else 'closing' if i==len(ids)-1 else 'movement'
        if v['role']!=role or compact_caption(v['original_name'])!=compact_caption('\n'.join(f['text'] for f in col['fragments'])):raise ValueError('Нужна полная собственная подпись колонки')
    body=data['rows']
    if not isinstance(body,list) or not 3<=len(body)<=15:raise ValueError('Нужны компоненты и один полный печатный итог')
    previous=region.data_start-1;occupied=set();components=[];rows=[];by_data={};year=str(region.window_year)
    proof=citation({'page':region.page,'start_line':region.start_line,'end_line':region.end_line},pages,max_lines=100,max_chars=24000)
    for i,r in enumerate(body):
        _keys(r,{'original_name','role','evidence','children','values'});_keys(r['values'],set(ids));address=citation(r['evidence'],pages);n=address.end_line
        if address.page!=region.page or not region.data_start<=address.start_line<=n<=region.end_line or address.start_line<=previous:raise ValueError('Строки должны сохранять исходный порядок и полные диапазоны')
        money=[j for j in range(address.start_line,n+1) if monetary_line(lines[j-1],region.columns[0]['data_left'])]
        if money!=[n]:raise ValueError('Нужна ровно одна денежная строка в конце полной подписи')
        occupied.update(j for j in range(address.start_line,n+1) if lines[j-1].strip());previous=n
        label='\n'.join(s[:region.columns[0]['data_left']].strip() for s in lines[address.start_line-1:n] if s[:region.columns[0]['data_left']].strip())
        if not isinstance(r['original_name'],str) or compact_caption(r['original_name'])!=compact_caption(label):raise ValueError('Подпись не покрывает полную многострочную исходную строку')
        if i==len(body)-1:
            if r['role']!='total' or r['children']!=components:raise ValueError('Конечный печатный итог должен покрывать ровно все компоненты')
        else:
            if r['role']!='component' or not label or r['children']:raise ValueError('Нужен собственный компонент без вложенного итога')
            components.append(n)
        by_data[n]=[]
        for col in region.columns:
            key=col['id'];token=normalized_text(lines[n-1][col['data_left']:col['data_right']]);raw=r['values'][key];missing=token in ('','-','—','–')
            if missing:
                if raw not in (None,'','-','—','–'):raise ValueError('Прочерк/пустота не ноль')
                value=None;source_raw=None
            else:
                if not isinstance(raw,str) or not raw.strip() or parse_amount(raw,data['number_format'])!=parse_amount(token,data['number_format']):raise ValueError(f'L{n}/{key}: число/знак не соответствует исходной ячейке')
                source_raw=token;value=normalize_money(str(parse_amount(token,data['number_format'])),data['unit'],'natural')
            role=data['columns'][key]['role'];source_id=f'p{region.page}_h{region.start_line}_r{n}_{key}';by_data[n].append(source_id)
            obs={'column_year':year,'column_start':year+'-01-01','column_end':year+'-12-31','start':year+'-01-01' if role=='movement' else None,'end':str(date(region.window_year-1,12,31)) if role=='opening' else year+'-12-31','kind':'stock' if role in ('opening','closing') else 'flow','raw_value':source_raw,'normalized':value,'missing':missing,
                 'source_cell_binding':{'version':3,'column':col,'data_evidence':r['evidence'],'data_label':r['original_name'],'data_role':r['role'],'component_rows':r['children'],'window_year':year,'source_token':token,'model_raw_value':raw}}
            rows.append({'source_row_id':source_id,'role':role,'original_name':data['columns'][key]['original_name'],'source_caption':data['columns'][key]['original_name'],'aggregate_caption':r['original_name'],'aggregate_role':r['role'],'aggregate_line':n,'evidence':r['evidence'],'source_quote':address.quote,'values':{year:raw},'values_normalized':{year:value},'observations':[obs],'children':[]})
    if occupied!={n for n in range(region.data_start,region.end_line+1) if lines[n-1].strip()}:raise ValueError('Пропущена часть строки или компонент матрицы')
    lookup={r['source_row_id']:r['observations'][0]['normalized'] for r in rows};checks=[]
    def check(kind,target,children):checks.append({'kind':kind,'row':target,'year':year,'children':children,**asdict(reconcile(region.key+'/'+kind+'/'+target,lookup,{**{k:1 for k in children},target:-1}))})
    for n in by_data:check('row_bridge',by_data[n][-1],by_data[n][:-1])
    total=body[-1]['evidence']['end_line']
    for j in range(len(ids)):check('column_sum',by_data[total][j],[by_data[n][j] for n in components])
    status='расхождение' if any(c['status']=='расхождение' for c in checks) else 'недостаточно_данных' if any(c['status']!='пройдено' for c in checks) else 'пройдено'
    return {'region':asdict(region),'layout':base.LAYOUT,'number_format':data['number_format'],'unit':data['unit'],'unit_evidence':data['unit_evidence'],'source_unit_quote':unit.quote,'rows':rows,'checks':checks,'year_summary':[{'year':year,'status':status}],'source_coverage_verified':True,'source_data_rows':body,'source_columns':data['columns'],'source_recognition':'native','matrix_row_binding_version':3}

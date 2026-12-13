"""Распределение прибыли и совокупного дохода: адреса/определения, без денежных расчётов."""
import hashlib
import json
import re
from dataclasses import asdict

from agent.extract.pdf_text import PDFText,find_sections

VERSION=1
ITEM_ROLES={'net_profit_parent':'parent','net_profit_nci':'nci'}


def owner_role(label: str) -> str | None:
    text=' '.join(label.lower().replace('ё','е').split())
    if re.search(r'обыкновенн|привилегирован|\bordinary\b|\bpreferred\b|per share|на акцию',text):return None
    if re.search(r'неконтрол|non[- ‑–]?controlling|\bnci\b',text):return 'nci'
    if re.search(r'акционер|владел|собственник|\bowners?\b|\bshareholders?\b',text):return 'parent'
    return None


def _kind(text):
    text=' '.join(text.lower().replace('ё','е').split())
    if re.match(r'^(?:(?:итого|проч\w*|total|other)\s+)?(?:совокупн|comprehensive)',text):return 'comprehensive'
    if not re.search(r'относящ|приходящ|причитающ|принадлежащ|attribut',text):return None
    if re.search(r'совокупн|comprehensive',text):return 'comprehensive'
    if re.search(r'прибыл|убыт|\bprofit\b|\bloss\b',text):
        return ('partial_profit' if re.search(r'продолжающ|прекращен|continuing|discontinued|до налогооблож|before tax',text) else 'profit')
    return None


def _digest(data):
    return hashlib.sha256(json.dumps(data,ensure_ascii=False,sort_keys=True).encode()).hexdigest()


def total_profit_caption(label: str) -> bool:
    text=' '.join(label.lower().replace('ё','е').split())
    if owner_role(text) or re.search(r'совокупн|comprehensive|на акци|per share|до налогооблож|before tax|продолжающ|прекращен|continuing|discontinued',text):return False
    return bool(re.match(r'^(?:чист\w*\s+(?:прибыл|убыт)|net profit|(?:прибыл\w*|убыт\w*|profit|loss).{0,30}(?:за год|за период|for the year|for the period))',text))


def _unit_names(text):
    result=set();text=text.lower()
    for pattern,name in ((r'тысяч|\bтыс\b|thousands?','тыс. руб.'),(r'миллион|\bмлн\b|millions?','млн руб.'),(r'миллиард|\bмлрд\b|billions?','млрд руб.')):
        if re.search(pattern,text):result.add(name)
    return result or {'руб.'}


def inventory(pdf: PDFText) -> dict:
    selected=set(find_sections(pdf).groups['income']);pages=[p for p in pdf.pages if p.number in selected];regions=[];units=[]
    for page in pages:
        if page.method=='unreadable':continue
        lines=page.text.splitlines();markers=[];skip=0
        for n,line in enumerate(lines[:12],1):
            if (re.match(r'^\s*\(?\s*(?:в\s|in\s|RUB\b|тыс\b|млн\b|thousands?\b|millions?\b)',line,re.I) and
                    re.search(r'руб|roubles?|rubles?|\bRUB\b',line,re.I) and
                    re.search(r'тысяч|миллион|\bтыс\b|\bмлн\b|thousands?|millions?|^\s*\(?\s*(?:в\s|in\s)',line,re.I)):
                units.append({'page':page.number,'start_line':n,'end_line':n,'quote':line})
        for n,line in enumerate(lines,1):
            if n<=skip or not line.strip():continue
            # Широкие пробелы бывают внутри заголовка; они не являются границей его смысла.
            label=line.strip()
            kind=_kind(label);last=n
            if kind is None and re.match(r'^(?:чист\w* |итого |total |net )?(?:прибыл|убыт|profit|loss|совокупн|comprehensive)',label,re.I):
                kind=_kind(label+' '+(lines[n].strip() if n<len(lines) else ''));last=n+1
            if kind is not None:
                markers.append((n,last,kind,owner_role(label) is not None));skip=last
        for i,(first,last,kind,atomic) in enumerate(markers):
            limit=markers[i+1][0]-1 if i+1<len(markers) else len(lines)
            started=False;end=last
            for n in (() if atomic else range(last+1,limit+1)):
                line=lines[n-1]
                if started and not line.strip():break
                if re.search(r'на акци|earnings per share|прилагаемые примечания',line,re.I):break
                if line.strip():started=True
                end=n
            if end<=last and not atomic:continue
            roles=[owner_role(re.split(r'\s{2,}',line.strip(),1)[0]) for line in lines[last:end] if line.strip()]
            if kind=='profit' and any(roles.count(role)>1 for role in ITEM_ROLES.values()):kind='ambiguous'
            regions.append({'page':page.number,'start_line':first,'end_line':end,'kind':kind,
                'header_evidence':{'page':page.number,'start_line':first,'end_line':last,'quote':'\n'.join(lines[first-1:last])}})
    unit_names=set()
    for header in units:
        unit_names.update(_unit_names(header['quote']))
    scope={'version':VERSION,'pdf_sha256':pdf.sha256,'source_text_sha256':_digest([asdict(p) for p in pages]),'regions':regions,'unit_headers':units,'unit_candidates':sorted(unit_names)}
    return {**scope,'sha256':_digest(scope)}


def region_at(scope: dict, page: int, first: int, last: int) -> dict | None:
    found=[r for r in scope['regions'] if r['page']==page and r['start_line']<=first<=last<=r['end_line']]
    return found[0] if len(found)==1 else None


def verify_facts(facts, scope: dict):
    for fact in facts:
        if getattr(fact,'statement',None)=='income':
            unit=fact.unit_evidence
            matches=[u for u in scope['unit_headers'] if u['page']==unit.page and unit.start_line is not None and
                    u['start_line']<=unit.start_line<=unit.end_line<=u['end_line']]
            if not matches:
                raise ValueError('Единица ОПУ должна происходить из заголовка формы; единица прибыли на акцию не заменяет денежный масштаб')
            if not any(_unit_names(u['quote'])=={fact.unit} for u in matches):
                raise ValueError('Масштаб выбранного заголовка не соответствует единице факта')
        role=ITEM_ROLES.get(fact.item_id)
        if role is None:continue
        proof=fact.evidence;first,last=proof.start_line,proof.end_line
        region=region_at(scope,proof.page,first,last) if type(first) is int and type(last) is int else None
        if region is None or region['kind']!='profit' or owner_role(fact.original_name)!=role:
            raise ValueError(f'{fact.item_id}: нужна доля чистой прибыли в явном блоке её распределения; совокупный доход и совпадение сумм не заменяют определение')


def verify_saved_run(run: dict, pdf: PDFText | None = None):
    processing=run.get('text_processing',{});version=processing.get('source_coverage_version')
    marked=any(b.get('source_coverage_version')==6 for b in run.get('batches',()))
    if version!=6 and not marked:return
    if type(version) is not int or version!=6:raise ValueError('Нет согласованной версии охвата 6')
    scope=processing.get('income_attribution_scope')
    if (not isinstance(scope,dict) or type(scope.get('version')) is not int or scope['version']!=VERSION
            or scope.get('pdf_sha256')!=run['pdf_sha256']
            or scope.get('sha256')!=_digest({k:v for k,v in scope.items() if k!='sha256'})):
        raise ValueError('Нет согласованной области распределения прибыли')
    for batch in run.get('batches',()):
        if batch.get('source_coverage_version')!=6 or batch.get('income_attribution_sha256')!=scope['sha256']:
            raise ValueError('Пакет не связан с областью распределения прибыли')
    from types import SimpleNamespace
    from agent.extract.schemas import Citation
    verify_facts((SimpleNamespace(**{**f,'evidence':Citation(**f['evidence']),'unit_evidence':Citation(**f['unit_evidence'])}) for f in run.get('facts',())),scope)
    if pdf is not None:
        from agent.extract import source_scope
        presentation=source_scope.verify_saved_run(run,pdf)
        main=source_scope.primary_view(pdf,presentation) if presentation is not None else pdf
        if inventory(main)!=scope:raise ValueError('Область распределения прибыли не соответствует исходному PDF')

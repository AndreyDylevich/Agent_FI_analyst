"""Общая подготовка адресов для просмотра сопоставимости; решений не принимает."""

import re

from agent.checks.document import load_document
from agent.extract.comparability_review import REPORTED_BASIS,REPORTED_METHOD
from agent.extract.note_scope import note_spans


PATTERNS={
    'accounting_policy':r'учетн.{0,30}политик|принцип.{0,20}подготовки|новые и пересмотренные|accounting polic|basis of preparation',
    'perimeter':r'приобретени.{0,35}(?:дочерн|компан|бизнес)|выбыти.{0,30}(?:компан|предприя)|прекращенн.{0,20}деятельност|изменени.{0,20}структур.{0,15}групп|acquisition|disposal|discontinued',
    'definition':r'выручк|revenue',
    'restatement':r'сравнительн|ретроспектив|пересчитан|пересмотрен|реклассифиц|comparative|restated|reclassified',
}


def prepare(conn,pdf,ticker):
    document,evidence=load_document(conn,pdf,ticker)
    rows=[(fact,proof) for fact,proof in evidence if fact.item_id=='revenue' and fact.statement=='income']
    years={int(document['period_end'][:4]),int(document['period_end'][:4])-1}
    selected=[(fact,proof) for fact,proof in rows if fact.end.year in years]
    issues=[]
    if document['period_type']!='FY' or len(selected)!=2 or {fact.end.year for fact,_ in selected}!=years:
        issues.append('Нужны две однозначные годовые строки выручки текущего и предыдущего года')
    if any(proof['stored_status'] not in ('проверено_авто','проверено_вручную') for _,proof in selected):
        issues.append('Сначала нужна финансовая проверка выбранных исходных сумм')
    selected.sort(key=lambda pair:pair[0].end,reverse=True)
    candidates=[]
    if len(selected)==2:
        a,b=selected[0][0].evidence,selected[1][0].evidence
        if a.page==b.page and a.start_line is not None and b.start_line is not None:
            candidates.append({'topic':'definition','pdf_sha256':pdf.sha256,
                'evidence':{'page':a.page,'start_line':max(1,min(a.start_line,b.start_line)-6),
                            'end_line':max(a.end_line,b.end_line)+1},'kind':'selected_statement_row'})
        else:issues.append('Выбранные значения находятся в разных исходных строках')
    for span in note_spans(pdf):
        page=next(page for page in pdf.pages if page.number==span.page)
        if page.method not in ('native','ocr'):continue
        lines=page.text.splitlines()
        for topic,pattern in PATTERNS.items():
            hits=[number for number in range(span.start_line,span.end_line+1)
                  if re.search(pattern,lines[number-1],re.I)]
            for number in hits:
                candidates.append({'topic':topic,'pdf_sha256':pdf.sha256,
                    'evidence':{'page':page.number,'start_line':max(span.start_line,number-2),
                                'end_line':min(span.end_line,number+4)},'kind':'disclosure_candidate',
                    'note_number':span.note_number,'note_title':span.title})
    unique={}
    for candidate in candidates:
        address=candidate['evidence'];key=(candidate['topic'],address['page'],address['start_line'],address['end_line'])
        if key in unique:continue
        page=next(page for page in pdf.pages if page.number==address['page'])
        address['end_line']=min(address['end_line'],len(page.text.splitlines()))
        unique[key]={**candidate,'text_method':page.method,
            'quote':'\n'.join(page.text.splitlines()[address['start_line']-1:address['end_line']])}
    observations=[{'source_id':proof['source_id'],'pdf_sha256':pdf.sha256,'normalized_value':str(fact.normalized)}
                  for fact,proof in selected]
    draft={'version':2,'ticker':ticker,'reviewer':'','reason':'','decision':'insufficient_data',
           'scope':'group','segment_name':None,'item_id':'revenue','accounting_basis':None,'perimeter_basis':None,
           'methodology_version':REPORTED_METHOD,'source_context_reviewed':False,'observations':observations,
           'evidence':[],'comparison_basis':REPORTED_BASIS,'limitations':[]}
    visual=any(fact.from_ocr for fact,_ in selected) or any(row['text_method']=='ocr' for row in unique.values())
    if visual:
        draft.update(version=3,visual_review_confirmed=False,page_text_sha256={pdf.sha256:{}},
                     annual_columns={'pdf_sha256':pdf.sha256,'header_evidence':None,'years':[]})
    return {'version':1,'ticker':ticker,'pdf_sha256':pdf.sha256,'document_id':document['id'],
            'ready_for_review':not issues,'issues':issues,'evidence_candidates':list(unique.values()),
            'draft':draft,'visual_review_required':visual,'comparison_approved':False,'source_numbers_modified':False,
            'source_financial_statuses_modified':False,'absence_of_disclosure_proven':False,
            'limitation':'Кандидаты требуют просмотра оригинала; наличие ключевого слова не подтверждает сопоставимость.'}

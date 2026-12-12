"""Две оси матрицы, раздельные определения и явный финансовый состав без профиля PDF."""
import json,shutil
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal
from collections import Counter
import pytest
from agent import config,db
from agent.extract import financing_matrix as matrix,rollforward_inventory as inv,rollforward_mapping as mapping,rollforward_import as imported
from agent.extract.pdf_text import PDFText,Page
from agent.extract.schemas import source_context
from agent.extract.llm import Completion
from agent.extract.ocr_review import reference_sha256
from agent.extract.ocr_source_review import apply_ocr_source_review,apply_native_source_review
from agent.extract.rollforward_review import audit_rollforwards
from agent.checks.document import load_document
from agent.metrics.engine import Period
from agent.metrics.data import load_facts

FIELDS=['opening','financing_cash_movements','interest_paid','lease_changes_combined','interest_accrued','other','closing']
def sample():
 period=Period(date(2022,1,1),date(2022,12,31),'FY');fmt=lambda xs:' '*50+''.join(f'{v:^36}' for v in xs)
 lines=['Примечания к консолидированной отчетности','В миллионах российских рублей','9. КРЕДИТЫ И ЗАЙМЫ',
  'Движение обязательств, обусловленных финансовой деятельностью. Изменения включают денежные и неденежные потоки.',
  fmt(['','Денежные','','Новые договоры','','','']),fmt(['31 декабря','потоки от','Уплаченные','аренды, модификации,','Проценты','Прочие','31 декабря']),
  fmt(['2021 года','финансовой деятельности','проценты','пересмотр опционов','начисленные','изменения *','2022 года'])]
 values=[['100','20','-5',None,'7','-2','120'],['50','-3','-1',None,'4','1','51'],['30','-4','-2','6','3','-1','32'],['180','13','-8','6','14','-2','203']]
 labels=['Кредиты и займы','Облигации','Обязательства по аренде',''];rows=[]
 for i,(label,vs) in enumerate(zip(labels,values),8):
  raw=['-' if v is None else '('+str(abs(int(v)))+')' if int(v)<0 else v for v in vs]
  lines.append(f'{label:<50}'+''.join(f'{v:>36}' for v in raw))
  rows.append({'original_name':label,'role':'total' if i==11 else 'component','evidence':{'page':2,'start_line':i,'end_line':i},'children':[8,9,10] if i==11 else [],'values':{f'c{k+1}':None if v=='-' else v for k,v in enumerate(raw)}})
 text='\n'.join(lines);pages=(Page(1,'ПАО Тест. Консолидированная финансовая отчетность по МСФО за 2022 год. В миллионах российских рублей.',method='ocr'),Page(2,text,method='ocr',layout_text=text))
 pdf=PDFText('b'*64,pages,processing={'ocr_requested':True,'ocr':{'version':5,'dpi':400,'languages':'rus+eng','psm':6}});base=replace(pdf,pages=tuple(Page(p.number,'',method='unreadable') for p in pages),processing={})
 regions,issues=inv.find_regions(pdf,'financing',period);assert len(regions)==1 and not issues;r=regions[0]
 columns={c['id']:{'role':'opening' if i==0 else 'closing' if i==6 else 'movement','original_name':' '.join(f['text'] for f in c['fragments'])} for i,c in enumerate(r.columns)}
 data={'number_format':'space_grouped_decimal','unit':'млн руб.','unit_evidence':{'page':2,'start_line':2,'end_line':2},'columns':columns,'rows':rows};kwargs={'ticker':'TEST','entity_token':'Тест','period':period,'topic':'financing'}
 return pdf,base,r,data,kwargs,values

def checked(pdf,r,data,kwargs):
 options={k:v for k,v in kwargs.items() if k!='topic'};options['context']=source_context(pdf.pages,ticker='TEST',period=kwargs['period'],entity_token='Тест',line_items={})
 return inv.validate_inventory(json.dumps(data),pdf,r,**options)

def choices(table):
 out={}
 for row in table['rows']:
  family=['borrowings','bonds','leases','total'][row['aggregate_line']-8];field=FIELDS[int(row['observations'][0]['source_cell_binding']['column']['id'][1:])-1]
  item=None if family in ('borrowings','bonds') and field=='lease_changes_combined' else f'rf_fin_{family}_{field}'
  out[row['source_row_id']]={'item_id':item,'relation':'exact' if item else 'unmapped','reason':'Только полная подпись исходного агрегата и колонки'}
 return out

def test_both_axes_keep_missingness_and_unnamed_total():
 pdf,_,r,data,kwargs,_=sample();table=checked(pdf,r,data,kwargs)
 assert len(table['rows'])==28 and Counter(c['status'] for c in table['checks'])=={'пройдено':8,'недостаточно_данных':3}
 assert len([c for c in table['checks'] if c['kind']=='column_sum'])==7
 assert table['source_data_rows'][-1]['original_name']==''
 assert sum(o['normalized'] is None for row in table['rows'] for o in row['observations'])==2
 with pytest.raises(ValueError):inv.find_regions(pdf,'financing',kwargs['period'],version=5)

@pytest.mark.parametrize('bad',['amount','sign','swap','zero','omit','total_caption','total_children','hidden_total','column_caption','unit'])
def test_wrong_matrix_cannot_hide_components_or_repair_values(bad):
 pdf,_,r,data,kwargs,_=sample()
 if bad=='amount':data['rows'][0]['values']['c2']='21'
 if bad=='sign':data['rows'][0]['values']['c3']='5'
 if bad=='swap':data['rows'][0]['values']['c2'],data['rows'][1]['values']['c2']=data['rows'][1]['values']['c2'],data['rows'][0]['values']['c2']
 if bad=='zero':data['rows'][0]['values']['c4']='0'
 if bad=='omit':data['rows'].pop(1)
 if bad=='total_caption':data['rows'][-1]['original_name']='Итого'
 if bad=='total_children':data['rows'][-1]['children']=[8,10]
 if bad=='hidden_total':data['rows'][-1]['role']='component'
 if bad=='column_caption':data['columns']['c2']['original_name']='Получение кредитов'
 if bad=='unit':data['unit']='тыс. руб.'
 with pytest.raises(ValueError):checked(pdf,r,data,kwargs)

def test_definitions_distinguish_aggregate_and_cash_accrual_expense():
 pdf,_,r,data,kwargs,_=sample();table=checked(pdf,r,data,kwargs);selected=choices(table);items=mapping.mapping_items('financing')
 assert len(items)==26 and mapping.validate_mapping(json.dumps({'selections':selected}),table,items)
 key=next(k for k in selected if k.endswith('_r8_c2'));selected[key]['item_id']='rf_fin_bonds_financing_cash_movements'
 with pytest.raises(ValueError):mapping.validate_mapping(json.dumps({'selections':selected}),table,items)
 request=mapping.mapping_request(table,items);assert all('values' not in row for row in request['source_rows'])
 assert all(row['aggregate_role']=='total' for row in request['source_rows'] if row['aggregate_caption']=='')
 assert not any(v.get('rollforward_only') is False for v in items.values())

@pytest.mark.parametrize('recognition',['ocr','native'])
def test_matrix_portable_import_and_visual_composition_are_separate_from_arithmetic(tmp_path,recognition):
 pdf,base,r,data,kwargs,values=sample();root=tmp_path/'portable'
 if recognition=='native':
  pdf=replace(pdf,pages=tuple(replace(p,method='native',layout_text=None) for p in pdf.pages),processing={});base=pdf
 apply=apply_native_source_review if recognition=='native' else apply_ocr_source_review
 class Source:
  def extract(self,*a):return Completion(json.dumps(data),'synthetic-only-source',1)
 inventory=inv.run_rollforward_inventory(pdf,Source(),output=root/'source_revalidation',**kwargs);assert inventory['ok']
 table=inventory['tables'][0];selected=choices(table)
 class Classifier:
  def extract(self,*a):return Completion(json.dumps({'selections':{k:{'choice':v['relation']+':'+v['item_id'] if v['item_id'] else 'unmapped','reason':v['reason']} for k,v in selected.items()} if recognition=='native' else selected}),'synthetic-only-mapping',1)
 report=mapping.run_mapping(root/'source_revalidation',Classifier(),pdf=pdf,output=root/'mapping',mapping_version=7 if recognition=='native' else 6,**kwargs);assert report['ok'] and len(report['candidate_facts'])==26 and not report['blocked_candidates']
 bundle=imported.load_bundle(root,source_url='https://example.test/annual.pdf',**kwargs);conn=db.init_db(tmp_path/'new.db')
 with conn:receipt=imported.store_rollforward_mapping(conn,base,bundle,name='Тест',local_path='synthetic.pdf')
 assert receipt['inserted']==26 and bundle['version']==(1 if recognition=='native' else 2)
 assert all(c['fact']['from_ocr']==(recognition=='ocr') for c in report['candidate_facts'])
 options={'company_id':receipt['company_id'],'standard':'IFRS','scope':'group','segment_name':None,'line_items':config.line_items()}
 assert all(f.source_issue for f in load_facts(conn,**options))
 rows=[]
 for c in report['candidate_facts']:
  fact=c['fact'];row=next(row for row in table['rows'] if row['source_row_id']==c['source_row_id']);j=int(row['observations'][0]['source_cell_binding']['column']['id'][1:])-1;value=values[row['aggregate_line']-8][j]
  rows.append({**{k:fact[k] for k in ('item_id','statement','cash_flow_section','original_name','raw_value','column_header','start','end')},'value':value,'normalized_value':str(Decimal(value)*1000000),'status':'не_проверено',**{k:{f:fact[k][f] for f in ('page','start_line','end_line')} for k in ('evidence','unit_evidence')}})
 rows=json.loads(json.dumps(rows,default=str))
 reference={'pdf_sha256':pdf.sha256,'source_url':bundle['source_url'],'unit':'млн руб.','rows':rows};proof=lambda a,z:{'page':2,'start_line':a,'end_line':z,'quote':'\n'.join(pdf.pages[1].text.splitlines()[a-1:z])}
 review={'version':9 if recognition=='native' else 8,'ticker':'TEST','reviewer':'Независимый синтетический тест','reason':'Только исходные агрегаты и колонки, не общий долг/ОДДС','pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(reference),'reviewed_pages':[1,2],('source_context_reviewed' if recognition=='native' else 'visual_review_confirmed'):True,'standard':'IFRS','scope':'group','selected_observations':[{k:v[k] for k in ('item_id','statement','start','end')} for v in rows],
  'rollforward_scopes':[{'import_fingerprint':imported.import_fingerprint(bundle),'table':mapping.table_key(table),'aggregate_scope':'disclosed_financing_reconciliation','composition_reason':'Только три исходные строки и их печатный итог, не все обязательства','usage':'source_rollforward_only','limitations':['Нет алиасов к общему долгу и ОДДС; пропуски не нули'],'evidence':[proof(3,4),proof(r.start_line,r.end_line)],
   'definitions':[{'source_row_id':k,'item_id':v['item_id'],'reason':'Полная собственная подпись'} for k,v in selected.items() if v['relation']=='exact'],
   'matrix_aggregates':[{'data_line':src['evidence']['start_line'],'source_caption':src['original_name'],'role':src['role'],'family':family,'component_rows':src['children']} for src,family in zip(data['rows'],('borrowings','bonds','leases','total'))]}]}
 bad=deepcopy(review);bad['rollforward_scopes'][0]['matrix_aggregates'][0]['family']='bonds'
 with pytest.raises(ValueError):
  with conn:apply(conn,pdf,reference,bad)
 weak=deepcopy(review);weak['version']=6 if recognition=='native' else 7;weak['rollforward_scopes'][0].pop('matrix_aggregates')
 with pytest.raises(ValueError):
  with conn:apply(conn,pdf,reference,weak)
 wrong=deepcopy(review);wrong['version']=8 if recognition=='native' else 9
 with pytest.raises(ValueError):
  with conn:apply(conn,pdf,reference,wrong)
 with conn:accepted=apply(conn,pdf,reference,review)
 assert all(f.source_issue is None for f in load_facts(conn,**options))
 assert audit_rollforwards(conn,base,'TEST')['summary']=={'пройдено':8,'недостаточно_данных':3}
 shutil.rmtree(root);assert len(load_document(conn,base,'TEST')[1])==26
 snapshot='\n'.join(conn.iterdump())
 with conn:assert imported.store_rollforward_mapping(conn,base,bundle,name='Тест',local_path='synthetic.pdf')['repeated']
 with conn:assert apply(conn,pdf,reference,review)==accepted
 assert '\n'.join(conn.iterdump())==snapshot
 conn.close()


def test_source_contract_keeps_literal_geometric_cells_and_rejects_empty_number():
 pdf,_,r,data,kwargs,_=sample()
 request,_,_=matrix.contract(pdf,r,kwargs['period'],note_scope_version=inv.note_scope.VERSION)
 lines=pdf.pages[1].layout_text.splitlines()
 assert len(request['ocr_cells'])==4
 for entry in request['ocr_cells']:
  line=lines[entry['line']-1]
  assert entry['row_label_text']==line[:r.columns[0]['data_left']]
  assert entry['cells']=={c['id']:line[c['data_left']:c['data_right']] for c in r.columns}
 data['rows'][0]['values']['c1']=''
 with pytest.raises(ValueError,match='L8/c1'):
  checked(pdf,r,data,kwargs)


def test_native_matrix_requires_version7_and_keeps_literal_cells():
 pdf,_,r,data,kwargs,_=sample()
 pdf=replace(pdf,pages=tuple(replace(p,method='native',layout_text=None) for p in pdf.pages),processing={})
 assert not inv.find_regions(pdf,'financing',kwargs['period'],version=6)[0]
 with pytest.raises(ValueError,match='v7'):
  matrix.contract(pdf,r,kwargs['period'],note_scope_version=inv.note_scope.VERSION)
 request,_,_=inv._contract(pdf,r,kwargs['period'])
 assert 'source_cells' in request and 'ocr_cells' not in request and request['inventory_version']==7
 assert request['source_cells'][0]['cells']['c4'].strip()=='-'
 table=checked(pdf,r,data,kwargs)
 assert table['source_recognition']=='native'
 # A blank formatting row between components must not hide the printed total.
 page=pdf.pages[1];lines=page.text.splitlines();lines.insert(9,'')
 spaced=replace(pdf,pages=(pdf.pages[0],replace(page,text='\n'.join(lines))))
 regions,issues=inv.find_regions(spaced,'financing',kwargs['period'])
 assert len(regions)==1 and not issues and regions[0].end_line==12

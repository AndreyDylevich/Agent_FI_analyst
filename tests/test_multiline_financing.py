"""Полные подписи, самостоятельные оси и отдельный допуск состава v10."""
import json,shutil
from dataclasses import replace
from copy import deepcopy
from pathlib import Path
from decimal import Decimal
import pytest
from agent import config,db
from agent.extract import rollforward_inventory as inv,rollforward_mapping as mapping,rollforward_import as imported
from agent.extract import financing_axes as axes
from agent.extract.pdf_text import Page
from agent.extract.llm import Completion
from agent.extract.schemas import source_context
from agent.extract.ocr_source_review import apply_native_source_review
from agent.extract.ocr_review import reference_sha256
from agent.extract.rollforward_review import audit_rollforwards
from agent.metrics.data import load_facts
from agent.checks.document import load_document
from tests.test_financing_matrix import sample,FIELDS


def fixture():
 old,_,_,old_data,kwargs,values=sample();lines=old.pages[1].text.splitlines()[:7];lines[2]='9. ДВИЖЕНИЕ ОБЯЗАТЕЛЬСТВ В РАМКАХ ФИНАНСОВОЙ ДЕЯТЕЛЬНОСТИ'
 fmt=lambda label,vs:f'{label:<50}'+''.join(f'{v:>36}' for v in vs)
 raw=[[('-' if v is None else '('+str(abs(int(v)))+')' if int(v)<0 else v) for v in vs] for vs in values]
 lines+=['Кредиты и',fmt('займы',raw[0]),fmt('Облигации',raw[1]),fmt('Обязательства по аренде',raw[2]),'Обязательства по',fmt('финансовой деятельности',raw[3])]
 pdf=replace(old,pages=tuple(replace(p,method='native',layout_text=None) for p in (old.pages[0],Page(2,'\n'.join(lines)))),processing={})
 regions,issues=inv.find_regions(pdf,'financing',kwargs['period'],version=8);assert len(regions)==1 and not issues;r=regions[0]
 data=deepcopy(old_data);data['rows']=[]
 for i,(start,end,caption) in enumerate([(8,9,'Кредиты и займы'),(10,10,'Облигации'),(11,11,'Обязательства по аренде'),(12,13,'Обязательства по финансовой деятельности')]):
  data['rows'].append({'original_name':caption,'role':'total' if i==3 else 'component','evidence':{'page':2,'start_line':start,'end_line':end},'children':[9,10,11] if i==3 else [],'values':{f'c{j+1}':None if v=='-' else v for j,v in enumerate(raw[i])}})
 options={k:v for k,v in kwargs.items() if k!='topic'};options['context']=source_context(pdf.pages,ticker='TEST',period=kwargs['period'],entity_token='Тест',line_items={});options['version']=8
 return pdf,r,data,kwargs,options,values

def choices(table):
 return {'aggregates':{str(s['evidence']['end_line']):{'choice':'exact:'+fam,'reason':'Полная собственная подпись'} for s,fam in zip(table['source_data_rows'],('borrowings','bonds','leases','total'))},
  'columns':{f'c{i+1}':{'choice':'exact:'+f,'reason':'Полная собственная колонка'} for i,f in enumerate(FIELDS)}}

def test_scope_and_multiline_rows_keep_all_captions_and_each_literal_cell():
 pdf,r,data,kwargs,options,_=fixture();assert not inv.find_regions(pdf,'financing',kwargs['period'],version=7)[0]
 table=inv.validate_inventory(json.dumps(data),pdf,r,**options);assert table['matrix_row_binding_version']==3 and table['source_recognition']=='native'
 assert table['source_data_rows'][-1]['original_name']=='Обязательства по финансовой деятельности'
 assert table['rows'][0]['evidence']=={'page':2,'start_line':8,'end_line':9} and 'Кредиты и\n' in table['rows'][0]['source_quote']
 req,_,_=inv._contract(pdf,r,kwargs['period'],version=8);assert req['unit_header_lines']==[2]
 items=mapping.mapping_items('financing',8);payload=choices(table);selected=mapping.validate_mapping(json.dumps(payload),table,items,version=8)
 assert len(selected)==28 and sum(c['relation']=='unmapped' for c in selected.values())==2
 request=mapping.mapping_request(table,items,version=8);assert 'source_rows' not in request and 'values' not in json.dumps(request)
 payload['columns']['c2']['choice']='component:financing_cash_movements';selected=mapping.validate_mapping(json.dumps(payload),table,items,version=8);assert all(v['relation']!='exact' for k,v in selected.items() if k.endswith('_c2'))


def test_source_contract_pins_literal_captions_and_full_physical_rows_without_amounts():
 from agent.extract.financing_matrix import schema as legacy_schema
 pdf,r,_,kwargs,_,_=fixture();request,schema,_=inv._contract(pdf,r,kwargs['period'],version=8)
 assert request['source_caption_contract']==2
 literal=request['source_column_captions']['c5'];assert 'начисленные' in literal
 allowed=schema['properties']['columns']['properties']['c5']['properties']['original_name']['enum']
 assert allowed==[literal] and literal.replace('начисленные','начислённые') not in allowed
 rows=schema['properties']['rows'];assert rows['minItems']==rows['maxItems']==4
 assert request['source_row_labels'][0]=={'start_line':8,'end_line':9,'original_name':'Кредиты и\nзаймы'}
 assert rows['items']['properties']['children']['items']['enum']==[9,10,11]
 assert rows['items']['properties']['evidence']['properties']['end_line']['enum']==[9,10,11,13]
 assert all(set(s)=={'start_line','end_line','original_name'} for s in request['source_row_labels'])
 assert 'enum' not in rows['items']['properties']['values']['properties']['c1']
 assert 'enum' not in legacy_schema(r)['properties']['columns']['properties']['c5']['properties']['original_name']

@pytest.mark.parametrize('bad',['partial_label','merged_rows','wrong_total','omitted_row','amount','sign','missing_zero','wrong_column','wrong_unit'])
def test_invalid_source_binding_cannot_invent_or_repair_values(bad):
 pdf,r,data,_,options,_=fixture()
 if bad=='partial_label':data['rows'][0]['evidence']['start_line']=9
 if bad=='merged_rows':data['rows'][1]['evidence']['start_line']=8
 if bad=='wrong_total':data['rows'][-1]['children']=[9,11]
 if bad=='omitted_row':data['rows'].pop(1)
 if bad=='amount':data['rows'][0]['values']['c2']='21'
 if bad=='sign':data['rows'][0]['values']['c3']='5'
 if bad=='missing_zero':data['rows'][0]['values']['c4']='0'
 if bad=='wrong_column':data['columns']['c2']['original_name']='Операционные денежные потоки'
 if bad=='wrong_unit':data['unit']='тыс. руб.'
 with pytest.raises(ValueError):inv.validate_inventory(json.dumps(data),pdf,r,**options)


def test_factored_choices_reject_wrong_aggregate_and_wrong_field_without_amounts():
 pdf,r,data,_,options,_=fixture();table=inv.validate_inventory(json.dumps(data),pdf,r,**options);items=mapping.mapping_items('financing',8);payload=choices(table)
 payload['aggregates']['9']['choice']='exact:common_control_acquisitions'
 with pytest.raises(ValueError):mapping.validate_mapping(json.dumps(payload),table,items,version=8)
 payload=choices(table);payload['columns']['c2']['choice']='exact:operating_cash_movements'
 with pytest.raises(ValueError):mapping.validate_mapping(json.dumps(payload),table,items,version=8)
 payload=choices(table);payload['aggregates']['9']['choice']='unmapped';result=mapping.validate_mapping(json.dumps(payload),table,items,version=8);assert all(c['item_id'] is None for k,c in result.items() if '_r9_' in k)


@pytest.mark.parametrize('number_format',['space_grouped_decimal','comma_grouped_dot_decimal_native_spacing'])
def test_portable_factorized_native_import_requires_full_composition_v10(tmp_path,number_format):
 pdf,r,data,kwargs,options,values=fixture();root=tmp_path/'portable';data['number_format']=number_format
 class Source:
  def extract(self,*a):return Completion(json.dumps(data),'synthetic-only-multiline',1)
 inventory=inv.run_rollforward_inventory(pdf,Source(),output=root/'source_revalidation',inventory_version=8,**kwargs);assert inventory['ok'] and inventory['note_scope_version']==7
 table=inventory['tables'][0]
 class Classifier:
  def extract(self,*a):return Completion(json.dumps(choices(table)),'synthetic-only-axes',1)
 report=mapping.run_mapping(root/'source_revalidation',Classifier(),pdf=pdf,output=root/'mapping',mapping_version=8,**kwargs);assert report['ok'] and len(report['candidate_facts'])==26 and not report['blocked_candidates']
 bundle=imported.load_bundle(root,source_url='https://example.test/annual.pdf',**kwargs);assert bundle['version']==1;conn=db.init_db(tmp_path/'new.db')
 with conn:receipt=imported.store_rollforward_mapping(conn,pdf,bundle,name='Тест',local_path='synthetic.pdf')
 facts=lambda:load_facts(conn,company_id=receipt['company_id'],standard='IFRS',scope='group',segment_name=None,line_items=config.line_items())
 assert len(facts())==26 and all(f.source_issue for f in facts())
 reference_rows=[]
 for c in report['candidate_facts']:
  f=c['fact'];reference_rows.append({**{k:f[k] for k in ('item_id','statement','cash_flow_section','original_name','raw_value','column_header','start','end')},'value':str(f['value']),'normalized_value':str(f['normalized']),'status':'не_проверено',**{k:{j:f[k][j] for j in ('page','start_line','end_line')} for k in ('evidence','unit_evidence')}})
 reference_rows=json.loads(json.dumps(reference_rows,default=str));reference={'pdf_sha256':pdf.sha256,'source_url':bundle['source_url'],'unit':'млн руб.','rows':reference_rows}
 proof=lambda a,z:{'page':2,'start_line':a,'end_line':z,'quote':'\n'.join(pdf.pages[1].text.splitlines()[a-1:z])}
 selected=report['selections'][mapping.table_key(table)];review={'version':10,'ticker':'TEST','reviewer':'Независимый синтетический тест','reason':'Только полные подписи, source-only, не весь долг','pdf_sha256':pdf.sha256,'reference_sha256':reference_sha256(reference),'reviewed_pages':[1,2],'source_context_reviewed':True,'standard':'IFRS','scope':'group','selected_observations':[{k:v[k] for k in ('item_id','statement','start','end')} for v in reference_rows],
  'rollforward_scopes':[{'import_fingerprint':imported.import_fingerprint(bundle),'table':mapping.table_key(table),'aggregate_scope':'disclosed_financing_reconciliation','composition_reason':'Все три компонента и свой именованный итог; не все обязательства','usage':'source_rollforward_only','limitations':['Никаких алиасов к общему долгу и ОДДС; пропуски не нули'],'evidence':[proof(3,4),proof(r.start_line,r.end_line)],
   'definitions':[{'source_row_id':k,'item_id':v['item_id'],'reason':'Полная собственная подпись'} for k,v in selected.items() if v['relation']=='exact' and k in {c['source_row_id'] for c in report['candidate_facts']}],
   'matrix_aggregates':[{'data_line':s['evidence']['end_line'],'source_caption':s['original_name'],'role':s['role'],'family':fam,'component_rows':s['children']} for s,fam in zip(data['rows'],('borrowings','bonds','leases','total'))]}]}
 weak=deepcopy(review);weak['version']=9
 with pytest.raises(ValueError):
  with conn:apply_native_source_review(conn,pdf,reference,weak)
 with conn:accepted=apply_native_source_review(conn,pdf,reference,review)
 assert all(f.source_issue is None for f in facts()) and len(load_document(conn,pdf,'TEST')[1])==26
 assert audit_rollforwards(conn,pdf,'TEST')['summary']=={'пройдено':8,'недостаточно_данных':3}
 snapshot='\n'.join(conn.iterdump());shutil.rmtree(root)
 with conn:assert imported.store_rollforward_mapping(conn,pdf,bundle,name='Тест',local_path='synthetic.pdf')['repeated']
 with conn:assert apply_native_source_review(conn,pdf,reference,review)==accepted
 assert '\n'.join(conn.iterdump())==snapshot;conn.close()


def test_new_axis_definitions_keep_legacy_financing_dictionary_and_have_no_metric_aliases():
 old=mapping.mapping_items('financing',7);new=mapping.mapping_items('financing',8)
 assert len(old)==26 and len(new)==120 and all(new[k]==v for k,v in old.items())
 for key,item in new.items():
  assert item['rollforward_only'] and item['statement']=='notes' and item['sign']=='natural'
  if key not in old:assert item['rollforward_since']==8 and item['ifrs_synonyms']=={'ru':[],'en':[]}


def test_native_comma_spacing_is_explicit_and_never_relaxes_legacy_formats():
 from agent.extract.schemas import parse_amount
 assert parse_amount('(16,51 5)','comma_grouped_dot_decimal_native_spacing')==Decimal('-16515')
 with pytest.raises(ValueError):parse_amount('(16,51 5)','comma_grouped_dot_decimal')
 for value in ('16,51 56','100,000 200','1 234','16,5I5'):
  with pytest.raises(ValueError):parse_amount(value,'comma_grouped_dot_decimal_native_spacing')

"""Горизонтальные источники: ячейка/колонка/год не заменяются соседней суммой."""
import json,shutil
from copy import deepcopy
from datetime import date
from decimal import Decimal
import pytest
from agent import config,db
from agent.extract import horizontal_rollforward as h,rollforward_inventory as inv,rollforward_mapping as mapping,rollforward_import as imported
from agent.extract.pdf_text import PDFText,Page
from agent.extract.schemas import source_context
from agent.extract.llm import Completion
from agent.metrics.engine import Period
from agent.checks.document import load_document
from agent.extract.restatements import original_status


def fixture(row_year=False,missing=False):
    period=Period(date(2022,1,1),date(2022,12,31),'FY')
    first=['На начало','Получение','Курсовые','На конец'] if row_year else ['31 декабря','Получение','Курсовые','31 декабря']
    last=['периода','займов','разницы','периода'] if row_year else ['2021 года','займов','разницы','2022 года']
    fmt=lambda cells:' '*25+''.join(f'{v:^16}' for v in cells)
    lines=['Примечания к консолидированной отчетности','В миллионах российских рублей','9. КРЕДИТЫ И ЗАЙМЫ',
        'Движение по кредитам и займам включает денежные и неденежные изменения:',
        ' '*45+'Неденежные изменения',fmt(first),fmt(last),'']
    pairs=[('100','20','-' if missing else '(1)','119')]
    if row_year:pairs.append(('90','19','(2)','107'))
    data_rows=[]
    for i,values in enumerate(pairs):
        year=str(2022-i);label='Кредиты - '+year if row_year else 'Кредиты и займы';n=len(lines)+1
        lines.append(f'{label:<25}'+''.join(f'{v:^16}' for v in values))
        data_rows.append({'original_name':label,'evidence':{'page':2,'start_line':n,'end_line':n},'year':year,
            'values':{f'c{k+1}':None if v=='-' else v for k,v in enumerate(values)}})
    lines.append('')
    pdf=PDFText('b'*64,(Page(1,'ПАО Тест. Консолидированная финансовая отчетность по МСФО за 2022 год. В миллионах российских рублей.'),Page(2,'\n'.join(lines))))
    regions,issues=inv.find_regions(pdf,'debt',period);assert len(regions)==1 and not issues;region=regions[0]
    captions=[a+' '+b for a,b in zip(first,last)]
    payload={'number_format':'space_grouped_decimal','unit':'млн руб.','unit_evidence':{'page':2,'start_line':2,'end_line':2},
        'columns':{f'c{i+1}':{'role':'opening' if i==0 else 'closing' if i==3 else 'movement','original_name':cap} for i,cap in enumerate(captions)},'rows':data_rows}
    options={'ticker':'TEST','entity_token':'Тест','period':period,'context':source_context(pdf.pages,ticker='TEST',period=period,entity_token='Тест',line_items={})}
    return pdf,region,payload,options


@pytest.mark.parametrize('row_year',[False,True])
def test_horizontal_dates_cells_and_exact_source_signs(row_year):
    pdf,region,payload,options=fixture(row_year);table=inv.validate_inventory(json.dumps(payload),pdf,region,**options)
    assert len(table['rows'])==4 and all(c['status']=='пройдено' for c in table['checks'])
    assert table['rows'][2]['observations'][0]['normalized']==Decimal('-1000000')
    assert table['rows'][0]['observations'][0]['end']=='2021-12-31'
    assert all(o['source_cell_binding']['column']['id']==f'c{i+1}' for i,r in enumerate(table['rows']) for o in r['observations'])
    if row_year:assert [o['end'] for o in table['rows'][0]['observations']]==['2021-12-31','2020-12-31']
    assert inv.find_regions(pdf,'debt',options['period'],version=3)==((),[])


@pytest.mark.parametrize('bad',['amount','sign','column','year','label','header','role','omit_row','omit_column','zero','unit'])
def test_horizontal_rejects_wrong_cell_year_caption_role_missingness_and_scale(bad):
    pdf,region,payload,options=fixture(row_year=True,missing=bad=='zero')
    if bad=='amount':payload['rows'][0]['values']['c2']='21'
    elif bad=='sign':payload['rows'][0]['values']['c3']='1'
    elif bad=='column':payload['rows'][0]['values']['c2'],payload['rows'][0]['values']['c3']=payload['rows'][0]['values']['c3'],payload['rows'][0]['values']['c2']
    elif bad=='year':payload['rows'][0]['year']='2021'
    elif bad=='label':payload['rows'][0]['original_name']='Кредиты'
    elif bad=='header':payload['columns']['c2']['original_name']='Выдача займов'
    elif bad=='role':payload['columns']['c2']['role']='closing'
    elif bad=='omit_row':payload['rows'].pop()
    elif bad=='omit_column':payload['columns'].pop('c3')
    elif bad=='zero':payload['rows'][0]['values']['c3']='0'
    elif bad=='unit':payload['unit']='тыс. руб.'
    with pytest.raises(ValueError):inv.validate_inventory(json.dumps(payload),pdf,region,**options)


def test_horizontal_missing_is_not_zero_and_discrepancy_is_preserved():
    pdf,region,payload,options=fixture(missing=True);table=inv.validate_inventory(json.dumps(payload),pdf,region,**options)
    assert table['year_summary']==[{'year':'2022','status':'недостаточно_данных'}]
    assert table['rows'][2]['observations'][0]['normalized'] is None
    pdf,region,payload,options=fixture();page=pdf.pages[1];from dataclasses import replace
    text=page.text.replace('119','120');pdf=replace(pdf,pages=(pdf.pages[0],replace(page,text=text)));payload['rows'][0]['values']['c4']='120'
    table=inv.validate_inventory(json.dumps(payload),pdf,region,**options);assert table['year_summary']==[{'year':'2022','status':'расхождение'}]


def test_mapping_date_role_survives_numeric_redaction_and_wrong_choice_stays_blocked():
    pdf,region,payload,options=fixture();table=inv.validate_inventory(json.dumps(payload),pdf,region,**options)
    items=mapping.mapping_items('debt');request=mapping.mapping_request(table,items)
    assert request['source_rows'][0]['stock_date_role']=='prior_year_end'
    assert request['source_rows'][-1]['stock_date_role']=='period_end'
    assert request['source_rows'][0]['eligible_item_ids']==['rf_debt_opening']
    assert 'rf_debt_opening_at_period_start' not in request['canonical_items']
    key=next(iter(mapping.money_rows(table)))
    def choices(version):return mapping.mapping_schema(table,items,version=version)['properties']['selections']['properties'][key]['properties']['item_id']['enum']
    assert choices(4)==[None,'rf_debt_opening'] and 'rf_debt_opening_at_period_start' in choices(3)
    assert not any(c.isdigit() for c in request['source_rows'][0]['caption'])
    assert all('stock_date_role' not in r for r in mapping.mapping_request(table,items,version=3)['source_rows'])
    choices={k:{'item_id':None,'relation':'unmapped','reason':'Не выбран'} for k in mapping.money_rows(table)}
    key=next(iter(choices));choices[key]={'item_id':'rf_debt_opening_at_period_start','relation':'exact','reason':'Неверная дата'}
    with pytest.raises(ValueError,match='1 января'):mapping.validate_mapping(json.dumps({'selections':choices}),table,items)
    table['rows'][0]['source_caption']='На 1 января'
    assert mapping.mapping_request(table,items)['source_rows'][0]['stock_date_role']=='literal_period_start'
    assert mapping.mapping_request(table,items)['source_rows'][0]['eligible_item_ids']==['rf_debt_opening_at_period_start']


def test_horizontal_portable_import_and_replay_bind_full_column_provenance(tmp_path):
    pdf,_,payload,options=fixture(row_year=True);kwargs={k:v for k,v in options.items() if k!='context'};kwargs['topic']='debt'
    class Source:
        def extract(self,*args):return Completion(json.dumps(payload),'synthetic-source',1)
    root=tmp_path/'portable';inventory=inv.run_rollforward_inventory(pdf,Source(),output=root/'source_revalidation',inventory_version=6,**kwargs)
    assert inventory['ok'] and inventory['version']==6
    ids=iter(('rf_debt_opening','rf_debt_proceeds','rf_debt_fx','rf_debt_closing'))
    choices={k:{'item_id':next(ids),'relation':'exact','reason':'Точная роль/подпись колонки'} for k in mapping.money_rows(inventory['tables'][0])}
    class Classifier:
        def extract(self,*args):return Completion(json.dumps({'selections':choices}),'synthetic-mapping',1)
    report=mapping.run_mapping(root/'source_revalidation',Classifier(),pdf=pdf,output=root/'mapping',**kwargs)
    assert report['ok'] and len(report['candidate_facts'])==8 and not report['blocked_candidates']
    bundle=imported.load_bundle(root,source_url='https://example.test/annual.pdf',**kwargs);conn=db.init_db(tmp_path/'horizontal.db')
    with conn:receipt=imported.store_rollforward_mapping(conn,pdf,bundle,name='Тест',local_path='synthetic.pdf')
    assert receipt['inserted']==8 and all(original_status(conn,r)=='не_проверено' for r in conn.execute('SELECT * FROM source_values'))
    shutil.rmtree(root);assert len(load_document(conn,pdf,'TEST')[1])==8
    run=json.loads(conn.execute("SELECT value FROM meta WHERE key LIKE 'ifrs_extraction:%'").fetchone()[0]);fact=run['facts'][2]
    assert imported.verify_horizontal_fact(run,pdf,fact)
    from tests.test_rollforward_import import decision
    from agent.extract.ocr_source_review import apply_native_source_review
    from agent.extract.rollforward_review import audit_rollforwards
    reference,review=decision(pdf,bundle);r=inventory['tables'][0]['region'];start=r['start_line'];end=r['end_line']
    review['rollforward_scopes'][0]['evidence'][1]={'page':2,'start_line':start,'end_line':end,'quote':'\n'.join(pdf.pages[1].text.splitlines()[start-1:end])}
    with conn:apply_native_source_review(conn,pdf,reference,review)
    assert audit_rollforwards(conn,pdf,'TEST')['summary']=={'пройдено':2}
    snapshot='\n'.join(conn.iterdump())
    with conn:assert imported.store_rollforward_mapping(conn,pdf,bundle,name='Тест',local_path='synthetic.pdf')['repeated']
    assert '\n'.join(conn.iterdump())==snapshot
    changed=deepcopy(bundle);data=json.loads(changed['inventory_report_json']);data['tables'][0]['rows'][1]['observations'][0]['source_cell_binding']['column']['left']+=1
    changed['inventory_report_json']=json.dumps(data);changed['inventory_report_sha256']=imported._hash(changed['inventory_report_json'])
    with pytest.raises(ValueError):imported.replay_bundle(pdf,changed)
    conn.close()


@pytest.mark.parametrize('topic,caption,item',[('debt','Приобретение дочерней компании','rf_debt_subsidiary_acquisition'),
    ('leases','Приобретение компании Группы','rf_lease_group_company_acquisition'),('leases','Финансовые расходы','rf_lease_finance_expense')])
def test_v4_definitions_do_not_rename_acquisitions_and_finance_expense(topic,caption,item):
    row={'role':'movement','source_caption':caption,'evidence':{'page':2,'start_line':5},'values_normalized':{'2022':10}}
    assert mapping.validate_mapping(json.dumps({'selections':{'p2_l5':{'item_id':item,'relation':'exact','reason':'Полная исходная подпись'}}}),{'rows':[row]},mapping.mapping_items(topic))

"""От ответа ИИ до SQLite: источники, один повтор, проверки и сохранение конфликтов."""

import copy
import json
from dataclasses import replace
from decimal import Decimal as D

import pytest

from agent import config
from agent.checks.ifrs import validate_financials
from agent.db import init_db
from agent.extract.llm import Completion, ProviderError
from agent.extract.pdf_text import PDFText, Page
from agent.extract.pipeline import ExtractionRun, extract_pdf
from agent.extract.store import store_extraction
from tests.test_extraction_schema import PERIOD, TEXT, parse, payload


def facts():
    original = parse(payload()).facts[0]
    values = {'total_assets': '100', 'non_current_assets': '60', 'current_assets': '40',
              'equity_total': '30', 'non_current_liabilities': '50', 'current_liabilities': '20'}
    return tuple(replace(original, item_id=key, value=D(value), normalized=D(value)*1000000,
                         raw_value=value) for key, value in values.items())


def make_run(rows=None):
    rows = rows or facts()
    checks, statuses = validate_financials(rows)
    return ExtractionRun('a'*64, (), ({'scope':'group'},), rows, checks, statuses, ())


def test_complete_balance_passes_and_incomplete_not_assumed_zero():
    checks, statuses = validate_financials(facts())
    assert all(s == 'проверено_авто' for s in statuses)
    assert next(c for c in checks if c.rule == 'balance').result.status == 'пройдено'
    checks, statuses = validate_financials(facts()[:2])
    assert all(c.result.status == 'недостаточно_данных' for c in checks)
    assert set(statuses) == {'не_проверено'}


def test_bad_balance_blocks_involved_values_and_ocr_not_auto_verified():
    rows = list(facts()); rows[0] = replace(rows[0], normalized=D('102000000'))
    checks, statuses = validate_financials(tuple(rows))
    assert 'расхождение' in statuses
    assert next(c for c in checks if c.rule == 'balance').result.delta == 2000000
    rows = list(facts()); rows[2] = replace(rows[2], from_ocr=True)
    _, statuses = validate_financials(tuple(rows))
    assert statuses[2] == 'не_проверено'


def test_conflicting_same_item_not_arbitrarily_selected():
    rows = facts()
    _, statuses = validate_financials((*rows, replace(rows[0], normalized=D('101000000'))))
    assert statuses[0] == statuses[-1] == 'расхождение'


def test_store_is_idempotent_and_keeps_conflicting_history(tmp_path):
    conn = init_db(tmp_path/'test.db')
    options = dict(ticker='TEST', name='Тест', source_url='https://example.test/report.pdf', period=PERIOD, local_path='test.pdf')
    with conn:
        first = store_extraction(conn, make_run(), **options)
        second = store_extraction(conn, make_run(), **options)
    assert first['inserted'] == 6 and second['inserted'] == 0
    assert conn.execute('SELECT count(*) FROM source_values').fetchone()[0] == 6
    row = conn.execute("SELECT * FROM source_values WHERE item_id='current_assets'").fetchone()
    assert row['value_norm'] == '40000000' and row['scope'] == 'group' and row['extracted_by'] == 'gigachat'
    assert json.loads(row['location'])['raw_value'] == '40'
    rows = list(facts());rows[2] = replace(rows[2], normalized=D('42000000'), value=D('42'), raw_value='42')
    with conn:
        revised = store_extraction(conn, make_run(tuple(rows)), **options)
    assert revised['conflicts'] and conn.execute('SELECT count(*) FROM source_values').fetchone()[0] == 12
    assert all(r[0] == 'расхождение' for r in conn.execute("SELECT check_status FROM source_values WHERE item_id='current_assets'"))
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    conn.close()


class Provider:
    def __init__(self, responses, obey_context=True):
        self.responses = responses; self.calls = []; self.schemas = []; self.obey_context=obey_context
    def extract(self, system, text, schema):
        self.schemas.append(schema)
        self.calls.append(json.loads(text.split('\nПовторная проверка')[0]))
        response=copy.deepcopy(self.responses.pop(0))
        if self.obey_context:
            for key,field in schema['properties'].items():
                if 'enum' in field and len(field['enum'])==1 and key in response:
                    response[key]=field['enum'][0]
        return Completion(json.dumps(response, ensure_ascii=False), 'test-model', 10)


def pipeline_pdf():
    return PDFText('a'*64, (Page(1, TEXT), Page(2, 'Консолидированный отчет о финансовом положении\n'+TEXT)))


def pipeline_answer():
    data = payload();data['facts'][0]['evidence']['page'] = 2
    data['facts'][0]['unit_evidence']['page'] = 2
    return data


def test_one_retry_and_original_responses_preserved(tmp_path,monkeypatch):
    import agent.extract.pipeline as pipeline
    def no_reference(*args,**kwargs):raise AssertionError("Обычное извлечение не читает схемы конкретного PDF")
    for name in ("compile_plans","compile_cash_sections","compile_debt_bridges","compile_source_links","compile_reviewed_tables"):
        monkeypatch.setattr(pipeline,name,no_reference)
    correct = pipeline_answer();wrong = copy.deepcopy(correct)
    wrong['facts'][0]['evidence']['quote'] = 'Итого активы 999'
    provider = Provider([wrong, correct])
    run = extract_pdf(pipeline_pdf(), provider, ticker='TEST', entity_token='Тест', period=PERIOD,
                      line_items={"total_assets":config.line_items()["total_assets"]}, output=tmp_path, sections=('balance','equity','cash_flow','debt'))
    assert run.text_processing["extraction_mode"]=="general"
    assert len(provider.calls) == 2 and len(run.facts) == 1
    assert (tmp_path/'batch_1_attempt_1.json').exists() and (tmp_path/'batch_1_attempt_2.json').exists()
    assert run.batches[0]['accepted'] is False and run.batches[1]['accepted'] is True
    assert provider.calls[0]['target_pages'] == [2]
    assert {p['page'] for p in provider.calls[0]['pages']} == {1,2}
    assert provider.calls[1]['verified_context']['scope_evidence'] == provider.calls[0]['verified_context']['scope_evidence']
    assert provider.schemas[1]['properties']['scope_evidence']['enum'] == [provider.calls[0]['verified_context']['scope_evidence']]
    assert provider.calls[1]['previous_facts'] == wrong['facts']


def test_retry_must_not_change_previously_verified_context(tmp_path):
    wrong = pipeline_answer();wrong['facts'][0]['raw_value'] = '-'
    changed = pipeline_answer();changed['scope_evidence'] = changed['identity_evidence']
    provider = Provider([wrong, changed],obey_context=False)
    with pytest.raises(ValueError):
        extract_pdf(pipeline_pdf(), provider, ticker='TEST', entity_token='Тест', period=PERIOD,
                    line_items={"total_assets":config.line_items()["total_assets"]}, output=tmp_path, sections=('balance',))
    assert provider.calls[1]['verified_context']['scope_evidence'] == provider.calls[0]['verified_context']['scope_evidence']


def test_missing_context_not_invented():
    from agent.extract.schemas import source_context
    assert source_context((Page(1,'ПАО Тест\nВыручка 100'),),ticker='TEST',period=PERIOD,
                          entity_token='Тест',line_items=config.line_items())=={}


def test_second_invalid_answer_stops_without_creating_financial_values(tmp_path):
    wrong = pipeline_answer();wrong['facts'][0]['raw_value'] = '999'
    provider = Provider([wrong, wrong])
    with pytest.raises(ValueError):
        extract_pdf(pipeline_pdf(), provider, ticker='TEST', entity_token='Тест', period=PERIOD,
                    line_items={"total_assets":config.line_items()["total_assets"]}, output=tmp_path, sections=('balance',))
    assert len(provider.calls) == 2
    attempts = json.loads((tmp_path/'attempts.json').read_text())
    assert len(attempts) == 2 and all(a['accepted'] is False for a in attempts)


@pytest.mark.parametrize('retry_kind', ['invalid_source', 'missing_row', 'same_discrepancy', 'provider_error'])
def test_source_discrepancy_survives_failed_or_incomplete_retry(tmp_path, retry_kind):
    labels={'total_assets':('Итого активы','100'),
            'non_current_assets':('Внеоборотные активы','60'),
            'current_assets':('Оборотные активы','43')}
    answer=pipeline_answer(); template=answer['facts'][0]
    answer['facts']=[{**template,'item_id':item,'original_name':label,'raw_value':value,
                      'evidence':{'page':2,'quote':label+' '+value}}
                     for item,(label,value) in labels.items()]
    pdf=PDFText('a'*64,(Page(1,TEXT),Page(2,
        'Консолидированный отчет о финансовом положении\n'+TEXT+'\n'+
        '\n'.join(label+' '+value for label,value in labels.values()))))
    retry=copy.deepcopy(answer)
    if retry_kind=='invalid_source': retry['facts'][0]['raw_value']='999'
    if retry_kind=='missing_row': retry['facts'].pop()
    class RetryProvider(Provider):
        def extract(self,*args):
            if retry_kind=='provider_error' and self.calls: raise ProviderError('ReadTimeout')
            return super().extract(*args)
    provider=RetryProvider([answer,retry])
    run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,
                    line_items={key:config.line_items()[key] for key in labels},
                    output=tmp_path,sections=('balance',))
    assert {f.item_id:f.raw_value for f in run.facts}=={key:value for key,(_,value) in labels.items()}
    assert set(run.statuses)=={'расхождение'}
    assert next(c for c in run.checks if c.rule=='assets_components').result.delta==D('-3000000')
    attempts=json.loads((tmp_path/'attempts.json').read_text())
    assert len(attempts)==2
    if retry_kind!='same_discrepancy':
        assert attempts[0]['accepted'] and attempts[0]['retained_with_discrepancy']
        assert not attempts[1]['accepted']


@pytest.mark.parametrize('text,expected', [
    ('Итого 91 746    124 002','space_grouped_decimal'),
    ('Итого 1,651,919 615,848','comma_grouped_dot_decimal'),
    ('Итого 91 746 124,002',None),
    ('Доля 0,125 0,250',None),
    ('Итого 651,919 615,848',None),
    ('Итого 100 90',None),
])
def test_source_number_format_does_not_mix_separator_conventions(text,expected):
    from agent.extract.pipeline import source_number_format
    assert source_number_format((Page(1,text),))==expected


def test_provider_timeout_still_leaves_request_audit(tmp_path):
    class TimedOut:
        def extract(self,*args): raise ProviderError('Извлечение GigaChat: ReadTimeout')
    with pytest.raises(ProviderError):
        extract_pdf(pipeline_pdf(),TimedOut(),ticker='TEST',entity_token='Тест',period=PERIOD,
                    line_items={"total_assets":config.line_items()["total_assets"]},output=tmp_path,sections=('balance',))
    attempts=json.loads((tmp_path/'attempts.json').read_text())
    assert len(attempts)==1 and attempts[0]['provider_error'].endswith('ReadTimeout')
    assert attempts[0]['request_sha256'] and not attempts[0]['accepted']
    assert not list(tmp_path.glob('batch*.json'))


def test_incomplete_model_text_is_audited_without_becoming_facts(tmp_path):
    from agent.extract.llm import IncompleteResponse
    class Partial:
        def extract(self,*args):raise IncompleteResponse(Completion('{"facts":[','model-v1',123),'length')
    with pytest.raises(IncompleteResponse):
        extract_pdf(pipeline_pdf(),Partial(),ticker='TEST',entity_token='Тест',period=PERIOD,
                    line_items={'total_assets':config.line_items()['total_assets']},output=tmp_path,sections=('balance',))
    attempts=json.loads((tmp_path/'attempts.json').read_text())
    assert attempts[0]['finish_reason']=='length' and not attempts[0]['accepted']
    assert (tmp_path/attempts[0]['file']).read_text()=='{"facts":['
    assert (tmp_path/'pages.json').exists()


def test_equity_reconciles_same_dates_and_profit_without_assuming_movements():
    source = parse(payload()).facts[0]
    rows = tuple(replace(source, item_id=key, normalized=D(value), value=D(value), statement=form,
                         start=PERIOD.start if flow else None) for key,value,form,flow in [
        ('equity_total','34662','balance',False), ('equity_parent','4142','balance',False),
        ('non_controlling_interests','30520','balance',False),
        ('eq_closing_total','34662','equity',False), ('eq_closing_parent','4142','equity',False),
        ('eq_closing_nci','30520','equity',False),
        ('net_profit','75858','income',True), ('eq_profit_total','75858','equity',True),
        ('eq_profit_parent','74030','equity',True), ('eq_profit_nci','1828','equity',True)])
    checks, statuses = validate_financials(rows)
    passed = {c.rule for c in checks if c.result.status=='пройдено'}
    assert {'equity_attribution','eq_closing_attribution','eq_closing_total_vs_balance',
            'eq_closing_parent_vs_balance','eq_closing_nci_vs_balance','profit_vs_equity',
            'eq_profit_attribution'} <= passed
    assert set(statuses)=={'проверено_авто'}
    # Отсутствие движения капитала не превращается в доказательство полного rollforward.
    assert not any('rollforward' in rule for rule in passed)
    changed = (*rows[:3],replace(rows[3], normalized=D('38000000')), *rows[4:])
    _, statuses = validate_financials(changed)
    assert statuses[0]==statuses[3]=='расхождение'


def test_amortization_can_be_requested_from_cash_flow(tmp_path):
    label='Амортизация основных средств, НМА и прав пользования'
    data=pipeline_answer();data['facts'][0].update(item_id='cf_depreciation_all_operations', original_name=label,
        raw_value='100',evidence={'page':2,'quote':label+' 100'},statement='cash_flow',
        period_start='2026-01-01',period_type='H1')
    pdf=PDFText('a'*64,(Page(1,TEXT),Page(2,'Консолидированный отчет о движении денежных средств\n'+TEXT+'\n'+label+' 100')))
    provider=Provider([data])
    run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,
                    line_items={'cf_depreciation_all_operations':config.line_items()['cf_depreciation_all_operations']},output=tmp_path,sections=('cash_flow',))
    assert len(provider.calls)==1 and run.facts[0].item_id=='cf_depreciation_all_operations'
    assert set(provider.calls[0]['line_items'])=={'cf_depreciation_all_operations'}


@pytest.mark.parametrize('fx_first',[False,True])
def test_cash_change_hints_follow_source_order_without_deriving_another_total(fx_first):
    from agent.extract.pipeline import cash_change_hints
    label='ЧИСТОЕ УВЕЛИЧЕНИЕ/(УМЕНЬШЕНИЕ) ДЕНЕЖНЫХ СРЕДСТВ И\n ИХ ЭКВИВАЛЕНТОВ'
    amount=label+' 100 90'
    fx='Влияние изменений курса иностранной валюты\n на денежные средства 20 10'
    text='\n'.join((fx,amount) if fx_first else (amount,fx))
    page=Page(7,text)
    correct='cf_cash_change' if fx_first else 'cf_cash_change_before_fx'
    for item in ('cf_cash_change','cf_cash_change_before_fx'):
        row={'item_id':item}
        cash_change_hints(row,(page,))
        if item==correct:
            first=3 if fx_first else 1
            assert row['source_row_hints']==[{'page':7,'start_line':first,'end_line':first+1}]
            assert row['original_name_hints']==[' '.join(label.split())]
        else:
            assert row=={'item_id':item}


def test_equity_stock_packets_have_one_explicit_date_each(tmp_path):
    values=[('2024-12-31','eq_opening_total','Сальдо на 31 декабря 2024 года','100','2025'),
            ('2025-06-30','eq_closing_total','Сальдо на 30 июня 2025 года','120','2025'),
            ('2025-12-31','eq_opening_total','Сальдо на 31 декабря 2025 года','110','2026'),
            ('2026-06-30','eq_closing_total','Сальдо на 30 июня 2026 года','130','2026')]
    text='Консолидированный отчет об изменениях капитала\n'+TEXT+'\n'+'\n'.join(row[2]+' '+row[3] for row in values)
    responses=[]
    for end,item,label,value,column in values:
        data=pipeline_answer();data['facts'][0].update(item_id=item,original_name=label,raw_value=value,
            evidence={'page':2,'quote':label+' '+value},statement='equity',period_end=end,
            period_type='AT_DATE',column_header=column)
        responses.append(data)
    provider=Provider(responses)
    items={key:config.line_items()[key] for key in ('eq_opening_total','eq_closing_total')}
    run=extract_pdf(PDFText('a'*64,(Page(1,TEXT),Page(2,text))),provider,ticker='TEST',entity_token='Тест',
                    period=PERIOD,line_items=items,output=tmp_path,sections=('equity',))
    assert len(run.facts)==len(provider.calls)==4
    for call,schema in zip(provider.calls,provider.schemas):
        plan=call['requested_observations']
        assert len(plan)==1 and plan[0]['dated_row_hints']
        assert schema['properties']['facts']['items']['properties']['period_end']['enum']==[plan[0]['period_end']]


def test_unrequested_balance_date_does_not_enter_run(tmp_path):
    wrong=pipeline_answer();wrong['facts'][0].update(period_end='2025-06-30',period_type='H1',column_header='2025')
    provider=Provider([wrong,wrong])
    with pytest.raises(ValueError):
        extract_pdf(pipeline_pdf(),provider,ticker='TEST',entity_token='Тест',period=PERIOD,
                    line_items={'total_assets':config.line_items()['total_assets']},output=tmp_path,sections=('balance',))
    assert all('незапрошенная' in row['error'] for row in json.loads((tmp_path/'attempts.json').read_text()))


def note_inputs(problem=None):
 from tests.test_extraction_schema import cite
 label='Процентный расход по кредитам'
 rows=['Примечания к консолидированной отчетности','В миллионах российских рублей','',
       '8. ФИНАНСОВЫЕ ДОХОДЫ И РАСХОДЫ',f'{"":55}{"2026":>12}{"2025":>12}',
       f'{label:<55}{"100":>12}{"90":>12}','','9. СВЯЗАННЫЕ СТОРОНЫ',
       f'{"":55}{"2026":>12}{"2025":>12}',f'{label:<55}{"999":>12}{"888":>12}',
       'В тысячах российских рублей']
 pdf=PDFText('a'*64,(Page(1,TEXT),Page(2,'\n'.join(rows))))
 answer=payload();row=answer['facts'][0]
 row.update(item_id='note_interest_borrowings',original_name=label,raw_value='100',
  evidence={'page':2,'start_line':6,'end_line':6},unit_evidence={'page':2,'start_line':2,'end_line':2},
  column_header='2026',statement='notes',period_start='2026-01-01',cash_flow_section=None)
 if problem=='outside':row.update(raw_value='999',evidence={'page':2,'start_line':10,'end_line':10})
 if problem=='crossing':row['evidence']['end_line']=10
 if problem=='unit':row.update(unit='тыс. руб.',unit_evidence={'page':2,'start_line':11,'end_line':11})
 if problem=='year':row['raw_value']='90'
 return pdf,answer


@pytest.mark.parametrize('problem',['outside','crossing','unit','year'])
def test_general_notes_hide_neighbor_and_reject_wrong_scope_unit_or_year(tmp_path,problem):
 pdf,bad=note_inputs(problem);_,good=note_inputs();provider=Provider([bad,good])
 before=pdf.pages
 run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,
  line_items={'note_interest_borrowings':config.line_items()['note_interest_borrowings']},output=tmp_path,sections=('interest',))
 assert len(provider.calls)==2 and len(run.facts)==1 and run.facts[0].normalized==100000000
 assert run.batches[0]['accepted'] is False and run.batches[1]['accepted'] is True
 assert run.batches[1]['note_scope_version']==5
 assert '999' not in provider.calls[0]['pages'][-1]['text']
 assert 'previous_facts' not in provider.calls[1]
 assert pdf.pages==before and '999' in pdf.pages[-1].text
 assert run.statuses==('не_проверено',)


def test_general_notes_do_not_extract_from_unbounded_mentions(tmp_path):
 class NoCall:
  def extract(self,*a):raise AssertionError('Нет нумерованного источника')
 pdf=PDFText('a'*64,(Page(1,TEXT),Page(2,'Финансовые доходы и расходы\nУпоминание процентов 999')))
 with pytest.raises(ValueError,match='ни одного'):
  extract_pdf(pdf,NoCall(),ticker='TEST',entity_token='Тест',period=PERIOD,
   line_items={'note_interest_borrowings':config.line_items()['note_interest_borrowings']},output=tmp_path,sections=('interest',))


def test_saved_note_scope_is_rechecked_against_pdf_before_reading(tmp_path):
 from dataclasses import asdict
 from agent.checks.document import load_document
 from agent.extract.note_scope import verify_saved_note_run
 pdf,answer=note_inputs()
 run=extract_pdf(pdf,Provider([answer]),ticker='TEST',entity_token='Тест',period=PERIOD,
  line_items={'note_interest_borrowings':config.line_items()['note_interest_borrowings']},output=tmp_path/'source',sections=('interest',))
 conn=init_db(tmp_path/'notes.db')
 with conn:store_extraction(conn,run,ticker='TEST',name='Тест',source_url='https://example.test/notes.pdf',period=PERIOD,local_path='synthetic.pdf')
 assert len(load_document(conn,pdf,'TEST')[1])==1
 saved=json.loads(json.dumps(asdict(run),default=str))
 saved['batches'][0]['source_note_regions'][0]['end_line']=11
 with pytest.raises(ValueError,match='границы'):verify_saved_note_run(saved,pdf,config.line_items())
 saved=json.loads(json.dumps(asdict(run),default=str));saved['facts'][0]['evidence'].update(start_line=10,end_line=10)
 with pytest.raises(ValueError,match='вне выбранного'):verify_saved_note_run(saved,pdf,config.line_items())
 conn.close()


def test_note_retry_feedback_does_not_reveal_hidden_neighbor_lines(tmp_path):
 pdf,bad=note_inputs('outside');_,good=note_inputs()
 bad['facts'][0]['original_name']='Несуществующая подпись'
 class Recording(Provider):
  texts=[]
  def extract(self,system,text,schema):
   self.texts.append(text);return super().extract(system,text,schema)
 provider=Recording([bad,good])
 run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,
  line_items={'note_interest_borrowings':config.line_items()['note_interest_borrowings']},output=tmp_path,sections=('interest',))
 assert len(run.facts)==1 and len(provider.texts)==2
 assert '999' not in provider.texts[1] and '888' not in provider.texts[1]
 attempts=json.loads((tmp_path/'attempts.json').read_text())
 assert '999' in attempts[0]['error']  # Полная диагностика остаётся только локально.


@pytest.mark.parametrize('header', ['full','split','numeric','english','shared'])
def test_notes_bind_stock_to_full_column_date(header):
 from datetime import date
 from types import SimpleNamespace
 from agent.extract.note_scope import note_spans,verify_note_facts
 from agent.extract.schemas import Citation
 labels={'full':[f'{"30 июня 2026 года":>64}{"31 декабря 2025 года":>24}'],
  'split':[f'{"30 июня":>64}{"31 декабря":>24}',f'{"2026 года":>64}{"2025 года":>24}'],
  'numeric':[f'{"30.06.2026":>64}{"31.12.2025":>24}'],
  'english':[f'{"30 June 2026":>64}{"31 December 2025":>24}'],
  'shared':[f'{"30 июня":>64}',f'{"2026 года":>64}{"2025 года":>24}']}
 rows=['Примечания к отчетности','В миллионах рублей','24. ОБЯЗАТЕЛЬСТВА ПО АРЕНДЕ',*labels[header],f'{"Обязательства по аренде":<55}{"100":>9}{"90":>24}']
 pdf=PDFText('a'*64,(Page(2,'\n'.join(rows)),));spans=note_spans(pdf)
 fact=SimpleNamespace(item_id='note_lease_present_value',number_format='space_grouped_comma_decimal',raw_value='100',
  start=None,end=date(2026,6,30),original_name='Обязательства по аренде',
  evidence=Citation(page=2,quote=rows[-1],start_line=len(rows),end_line=len(rows)),
  unit_evidence=Citation(page=2,quote=rows[1],start_line=2,end_line=2))
 verify_note_facts([fact],pdf,spans,config.line_items())
 fact.end=date(2026,12,31)
 with pytest.raises(ValueError,match='дат'):verify_note_facts([fact],pdf,spans,config.line_items())
 # Прежняя версия проверяет только год, и сохранённые журналы сохраняют этот смысл.
 verify_note_facts([fact],pdf,spans,config.line_items(),version=1)
 fact.end=date(2025,6,30)
 with pytest.raises(ValueError,match='дат'):verify_note_facts([fact],pdf,spans,config.line_items())


@pytest.mark.parametrize('opening,rate',[(True,False),(False,True)])
def test_notes_reject_opening_stock_or_percentage_as_money(opening,rate):
 from datetime import date
 from types import SimpleNamespace
 from agent.extract.note_scope import note_spans,verify_note_facts
 from agent.extract.schemas import Citation
 label='На начало периода' if opening else 'Ставка дисконтирования'
 row=label+' 100'+('%' if rate else '')
 pdf=PDFText('a'*64,(Page(2,'Примечания к отчетности\nВ миллионах рублей\n24. ОБЯЗАТЕЛЬСТВА ПО АРЕНДЕ\n'+row),))
 fact=SimpleNamespace(item_id='note_lease_present_value',number_format='space_grouped_comma_decimal',raw_value='100',
  start=None,end=date(2026,6,30),original_name=label,
  evidence=Citation(page=2,quote=row,start_line=4,end_line=4),
  unit_evidence=Citation(page=2,quote='В миллионах рублей',start_line=2,end_line=2))
 with pytest.raises(ValueError,match='начальный|процентная'):verify_note_facts([fact],pdf,note_spans(pdf),config.line_items())


def test_general_note_batches_keep_one_physical_page_for_compact_unit(tmp_path):
 import copy
 pdf,answer=note_inputs();lines=pdf.pages[1].text.splitlines()[:7]
 continuation=Page(3,'\n'.join(lines[:3]+['Продолжение примечания',lines[4],lines[5]]))
 pdf=PDFText(pdf.sha256,(pdf.pages[0],Page(2,'\n'.join(lines)),continuation))
 comparative=copy.deepcopy(answer)
 comparative['facts'][0].update(raw_value='90',period_start='2025-01-01',period_end='2025-06-30',
  column_header='2025',evidence={'page':3,'start_line':6,'end_line':6},
  unit_evidence={'page':3,'start_line':2,'end_line':2})
 provider=Provider([answer,comparative])
 run=extract_pdf(pdf,provider,ticker='TEST',entity_token='Тест',period=PERIOD,
  line_items={'note_interest_borrowings':config.line_items()['note_interest_borrowings']},output=tmp_path,sections=('interest',))
 assert len(run.facts)==len(provider.calls)==2
 assert [call['target_pages'] for call in provider.calls]==[[2],[3]]
 assert all(f.unit_evidence.page==f.evidence.page for f in run.facts)


@pytest.mark.parametrize('case',['wrapped','split_word','different_letters','unrelated_amount','neighbor'])
def test_note_caption_binding_is_local_exact_and_does_not_change_money(case):
 from agent.extract.note_scope import bind_note_captions,note_spans
 name='Итого обязательство по аренде в отчете группы'
 body=['Итого обязательство по аренде','в отчете группы          100       90'];first=last=5
 if case=='split_word':
  name='Приведенная стоимость арендных платежей';body=['П риведенная стоимость арендных платежей   100   90'];first=last=4
 if case=='different_letters':name='Итого обязательство по аренде в другом отчете группы'
 if case=='unrelated_amount':body=[name,'Другой показатель    100   90']
 if case=='neighbor':body=['Описание аренды','25. RELATED PARTIES',*body];first=last=7
 pdf=PDFText('a'*64,(Page(2,'\n'.join(['Примечания к отчетности','В миллионах рублей','24. ОБЯЗАТЕЛЬСТВА ПО АРЕНДЕ',*body])),))
 original={'facts':[{'item_id':'note_lease_present_value','period_end':'2026-06-30',
  'original_name':name,'raw_value':'100','evidence':{'page':2,'start_line':first,'end_line':last}}]}
 content,bindings=bind_note_captions(json.dumps(original),pdf,tuple(s for s in note_spans(pdf) if 'leases' in s.topics))
 bound=json.loads(content)
 assert bound['facts'][0]['raw_value']=='100'
 if case in ('wrapped','split_word'):
  assert len(bindings)==1 and bindings[0]['model_original_name']==name
  assert bound['facts'][0]['evidence']['start_line']==4
  if case=='split_word':assert bound['facts'][0]['original_name'].startswith('П риведенная')
 else:assert not bindings and bound==original


@pytest.mark.parametrize('allow_empty',[False,True])
def test_retried_general_note_can_reject_all_wrong_definition_rows_as_missing(allow_empty):
 from agent.extract.schemas import parse_compact_facts
 pdf,answer=note_inputs();row=answer['facts'][0]
 row.update(item_id='note_lease_present_value',period_start=None,period_type='AT_DATE')
 options=dict(ticker='TEST',period=PERIOD,entity_token='Тест',
  line_items={'note_lease_present_value':config.line_items()['note_lease_present_value']},allow_partial=True,allow_empty=allow_empty)
 if not allow_empty:
  with pytest.raises(ValueError,match='определение'):parse_compact_facts(json.dumps(answer),pdf.pages,**options)
 else:
  parsed,rejected=parse_compact_facts(json.dumps(answer),pdf.pages,**options)
  assert not parsed.facts and len(rejected)==1 and 'определение' in rejected[0]['reason']


@pytest.mark.parametrize('two_columns',[False,True])
def test_debt_shared_single_date_is_not_a_comparative_header(two_columns):
 from datetime import date
 from types import SimpleNamespace
 from agent.extract.note_scope import note_spans,verify_note_facts
 from agent.extract.schemas import Citation
 rows=['Примечания к отчетности','В миллионах рублей','9. ДОЛГОВЫЕ ОБЯЗАТЕЛЬСТВА',
  '                         31 декабря 2026 года','               Облигации       Кредиты',
  'Итого долговые обязательства     100'+('          90' if two_columns else '')]
 pdf=PDFText('a'*64,(Page(2,'\n'.join(rows)),));spans=note_spans(pdf)
 fact=SimpleNamespace(item_id='note_debt_total',number_format='space_grouped_decimal',raw_value='100',
  start=None,end=date(2026,12,31),original_name='Итого долговые обязательства',
  evidence=Citation(page=2,quote=rows[-1],start_line=6,end_line=6),unit_evidence=Citation(page=2,quote=rows[1],start_line=2,end_line=2))
 if two_columns:
  with pytest.raises(ValueError,match='общей датой'):verify_note_facts([fact],pdf,spans,config.line_items())
 else:
  verify_note_facts([fact],pdf,spans,config.line_items());fact.end=date(2025,12,31)
  with pytest.raises(ValueError,match='дату'):verify_note_facts([fact],pdf,spans,config.line_items())
 # Сохранённые v2-журналы не получают новую трактовку общей даты.
 verify_note_facts([fact],pdf,spans,config.line_items(),version=2)


def test_compact_note_scope_errors_are_isolated_per_observation_after_retry():
 import copy
 from agent.extract.schemas import parse_compact_facts
 from agent.extract.note_scope import note_spans,verify_note_facts
 pdf,answer=note_inputs();bad=copy.deepcopy(answer['facts'][0]);bad.update(raw_value='888',
  period_start='2025-01-01',period_end='2025-06-30',column_header='2025',evidence={'page':2,'start_line':10,'end_line':10})
 answer['facts'].append(bad);items={'note_interest_borrowings':config.line_items()['note_interest_borrowings']}
 options=dict(ticker='TEST',period=PERIOD,entity_token='Тест',line_items=items,
  validate_facts=lambda facts:verify_note_facts(facts,pdf,note_spans(pdf),items))
 with pytest.raises(ValueError,match='вне выбранного'):parse_compact_facts(json.dumps(answer),pdf.pages,**options)
 parsed,rejected=parse_compact_facts(json.dumps(answer),pdf.pages,allow_partial=True,allow_empty=True,**options)
 assert len(parsed.facts)==1 and len(rejected)==1 and parsed.facts[0].raw_value=='100'

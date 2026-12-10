"""Явный выбор переносимого протокола; неизвестный тип не читается как обычное извлечение."""


def verify_saved_import(run,pdf=None):
    from agent.extract import cash_import,rollforward_import
    protocols={cash_import.KIND:cash_import,rollforward_import.KIND:rollforward_import}
    if run.get('protocol_kind') not in protocols:raise ValueError('Неизвестный тип исходного протокола')
    protocols[run['protocol_kind']].verify_saved_run(run,pdf)


def stock_period_binding(fact,run):
    """SQL v3 хранит отчётный контекст FY; буквальный тип/дата остаются в журнале."""
    if fact['period_type']!='AT_DATE':return None
    bundle=run.get('rollforward_mapping_provenance',{})
    definition=bundle.get('dictionary',{}).get(fact['item_id'],{})
    if (run.get('protocol_kind')!='rollforward_inventory_mapping'
        or definition.get('date_role')!='literal_period_start' or not definition.get('rollforward_only')
        or fact['start'] is not None or not str(fact['end']).endswith('-01-01')
        or bundle.get('period',{}).get('kind')!='FY'):
        raise ValueError('AT_DATE требует проверяемого буквального остатка и годового контекста')
    return {'version':1,'source_period_type':'AT_DATE','stored_period_type':'FY','literal_stock_date':str(fact['end'])}


def stored_period_type(fact,run,location):
    binding=stock_period_binding(fact,run)
    if location.get('stock_period_binding')!=binding:raise ValueError('Привязка буквальной даты к отчётному контексту изменилась')
    return binding['stored_period_type'] if binding else fact['period_type']

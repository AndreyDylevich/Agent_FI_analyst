"""Явный выбор переносимого протокола; неизвестный тип не читается как обычное извлечение."""


def verify_saved_import(run,pdf=None):
    from agent.extract import cash_import,rollforward_import
    protocols={cash_import.KIND:cash_import,rollforward_import.KIND:rollforward_import}
    if run.get('protocol_kind') not in protocols:raise ValueError('Неизвестный тип исходного протокола')
    protocols[run['protocol_kind']].verify_saved_run(run,pdf)

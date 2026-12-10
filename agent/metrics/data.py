"""Нормализация денежных значений и чтение актуальных исходных строк из SQLite."""

import sqlite3
import json
from datetime import date
from decimal import Decimal

from agent.config import is_stock, line_items as configured_line_items
from agent.metrics.engine import Fact, Period

UNIT_MULTIPLIERS = {"руб.": Decimal("1"), "тыс. руб.": Decimal("1000"), "млн руб.": Decimal("1000000")}


def normalize_money(value: str, unit: str, sign: str) -> Decimal:
    """Переводит точную десятичную строку в рубли; расходы/оттоки хранятся положительными.

    Нулевая строка — явный ноль; пустота и неподдерживаемая единица являются ошибками.
    Прибыль/убыток и денежный поток сохраняют исходный знак.
    """
    if unit not in UNIT_MULTIPLIERS:
        raise ValueError(f"Неизвестная денежная единица: {unit}")
    if sign not in ("natural", "outflow"):
        raise ValueError(f"Неизвестное правило знака: {sign}")
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError("Значение должно быть конечным")
    # Рубли = исходное значение × множитель единицы; оттоки — по модулю.
    return (abs(number) if sign == "outflow" else number) * UNIT_MULTIPLIERS[unit]


def queried_observations(conn: sqlite3.Connection, document_ids: set[int]) -> frozenset:
    """Запрошенное отсутствие отделяется от статьи, которую конвейер вообще не искал.

    Общее извлечение первичных форм запрашивает текущее и сравнительное окна.
    У старого протокола без состава запроса отсутствие не считается подтверждённым.
    """
    result = set()
    for document_id in document_ids:
        for row in conn.execute('SELECT value FROM meta WHERE key LIKE ?', (f'ifrs_extraction:{document_id}:%',)):
            run = json.loads(row['value'])
            if run.get('data_scope', 'group') != 'group':
                continue
            items = {item for batch in run.get('batches', []) for item in batch.get('item_ids', [])}
            for context in run.get('contexts', []):
                if not all(context.get(key) for key in ('period_start','period_end','period_type')):
                    continue
                window = Period(date.fromisoformat(context['period_start']), date.fromisoformat(context['period_end']),
                                context['period_type'])
                for period in (window, window.shift_years(-1)):
                    result.update((item, period.start, period.end) for item in items)
    return frozenset(result)


def extraction_gaps(conn: sqlite3.Connection, document_ids: set[int]) -> list[dict]:
    """Пробелы извлечения не являются доказательством отсутствия финансовой статьи."""
    labels = {'numeric_candidate': 'Найдена числовая строка, но корректное значение не извлечено',
              'dash': 'В исходной ячейке прочерк; это не ноль',
              'blank': 'Исходная ячейка пуста; это не ноль',
              'ambiguous': 'Найдено несколько строк или определений; требуется уточнение',
              'unresolved': 'Строка не определена однозначно; отсутствие статьи не подтверждено'}
    result = {}
    definitions = configured_line_items()
    for document_id in sorted(document_ids):
        for saved in conn.execute('SELECT value FROM meta WHERE key LIKE ?', (f'ifrs_extraction:{document_id}:%',)):
            run = json.loads(saved['value'])
            if run.get('data_scope', 'group') != 'group':
                continue
            coverage = {(row['item_id'], row['period_start'], row['period_end']): row
                        for batch in run.get('batches', []) if batch.get('accepted')
                        for row in batch.get('source_coverage', [])}
            missing_rows = {(row['item_id'], row.get('period_start'), row['period_end']): row
                            for row in run.get('missing_observations', [])}
            # В ранних протоколах список пропусков мог отсутствовать. Состав запроса
            # всё равно не доказывает, что невыданная моделью статья не раскрыта.
            flow_items = {item for batch in run.get('batches', []) for item in batch.get('item_ids', [])
                          if item in definitions and not is_stock(definitions[item])}
            for context in run.get('contexts', []):
                if not all(context.get(key) for key in ('period_start','period_end','period_type')):
                    continue
                window = Period(date.fromisoformat(context['period_start']), date.fromisoformat(context['period_end']), context['period_type'])
                for period in (window, window.shift_years(-1)):
                    for item in flow_items:
                        missing_rows.setdefault((item, str(period.start), str(period.end)),
                            {'item_id': item, 'period_start': str(period.start), 'period_end': str(period.end),
                             'statement': definitions[item]['statement']})
            for missing in missing_rows.values():
                key = (missing['item_id'], missing.get('period_start'), missing['period_end'])
                source = coverage.get(key, {})
                state = source.get('source_state', 'unresolved')
                result[document_id, *key] = {**missing, 'document_id': document_id,
                    'source_state': state, 'reason': labels.get(state, labels['unresolved']),
                    'evidence': source.get('evidence', []), 'column_header': source.get('column_header'),
                    'binding_kind': source.get('binding_kind'), 'cash_flow_section': source.get('cash_flow_section'),
                    'column_date': source.get('column_date'),
                    'column_qualifiers': source.get('column_qualifiers', []),
                    'header_evidence': source.get('header_evidence'),
                    'balance_section': source.get('balance_section'),
                    'section_evidence': source.get('section_evidence')}
                if source.get('binding_issue'):
                    result[document_id, *key]['reason'] += ': ' + source['binding_issue']
    # Более позднее извлечение может закрыть старый пропуск. Не показываем его как текущий.
    present = {(row['document_id'], row['item_id'], row['period_start'], row['period_end']) for row in conn.execute(
        "SELECT document_id,item_id,period_start,period_end FROM source_values_current "
        "WHERE standard='IFRS' AND scope='group' AND segment_name IS NULL AND currency='RUB'")}
    return [result[key] for key in sorted(result, key=str) if key not in present]


def gap_reasons(gaps: list[dict]) -> dict:
    return {(row['item_id'], date.fromisoformat(row['period_start']) if row.get('period_start') else None,
             date.fromisoformat(row['period_end'])): row['reason'] for row in gaps}


def load_facts(
    conn: sqlite3.Connection, *, company_id: int, standard: str,
    scope: str, segment_name: str | None, line_items: dict,
) -> list[Fact]:
    """Читает только актуальные рублёвые статьи нужного стандарта и охвата.

    Пересчитанная история остаётся в БД, но superseded-строки не участвуют в новых расчётах.
    Расхождение сохранённой нормализации с исходной строкой — ошибка, а не молчаливый выбор.
    """
    rows = conn.execute(
        "SELECT * FROM source_values_current WHERE company_id = ? AND standard = ? "
        "AND scope = ? AND segment_name IS ? AND currency = 'RUB' ORDER BY id",
        (company_id, standard, scope, segment_name),
    ).fetchall()
    from agent.extract.comparability_review import comparability_for_sources
    comparison=comparability_for_sources(conn,[row['id'] for row in rows]) if standard=='IFRS' else {}
    result = []
    review_cache={'definitions':line_items}
    for row in rows:
        if row["item_id"] not in line_items:
            continue  # операционные/натуральные показатели подключаются отдельно, на этапе 5
        item = line_items[row["item_id"]]
        section = row['cash_flow_section'] if 'cash_flow_section' in row.keys() else None
        if section is not None and item['statement'] != 'cash_flow':
            raise ValueError(f"source_values.id={row['id']}: раздел ОДДС задан не для денежного потока")
        normalized = normalize_money(row["value"], row["unit"], item["sign"])
        if row["value_norm"] is not None and Decimal(row["value_norm"]) != normalized:
            raise ValueError(f"source_values.id={row['id']}: нормализованное значение не совпадает с исходным")
        start = date.fromisoformat(row["period_start"]) if row["period_start"] else None
        end = date.fromisoformat(row["period_end"])
        if is_stock(item) != (start is None):
            raise ValueError(f"source_values.id={row['id']}: остаток/поток не соответствует периоду")
        if start is not None:
            Period(start, end, row["period_type"])
        review_issue=None
        if item.get('rollforward_only'):
            from agent.extract.rollforward_review import source_review_issue
            review_issue=source_review_issue(conn,row,cache=review_cache)
        result.append(Fact(
            source_id=row["id"], company_id=row["company_id"], item_id=row["item_id"], value=normalized,
            start=start, end=end, period_type=row["period_type"], standard=standard, scope=scope,
            segment_name=segment_name, currency=row["currency"], check_status=row["check_status"],
            cash_flow_section=section,
            document_id=row['document_id'],
            source_issue=(review_issue or ('Отрицательное обесценение требует подтверждения направления расхода/восстановления; '
                          'расчёт по модулю недопустим'
                          if row['item_id']=='impairment_noncurrent' and Decimal(row['value']) < 0 else None)),
            **comparison.get(row['id'],{}),
        ))
    return result

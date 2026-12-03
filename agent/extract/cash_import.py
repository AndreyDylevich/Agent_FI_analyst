"""Проверяемый импорт типизации ОДДС: оба модельных этапа сохраняются в одном журнале."""

import hashlib
import json
from collections import Counter
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from pathlib import Path

from agent.extract import cash_inventory, cash_mapping
from agent.extract.pdf_text import PDFText
from agent.extract.pipeline import ExtractionRun
from agent.extract.schemas import (Citation, ExtractedFact, _unique_object, parse_amount,
                                   parse_extraction, source_context)
from agent.metrics.data import normalize_money
from agent.metrics.engine import Period

VERSION = 1
KIND = 'cash_inventory_mapping'
PROPOSALS = ('row_links', 'candidate_facts', 'blocked_candidates', 'missing_values', 'relation_counts')


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _equal(left, right):
    return _json(left) == _json(right)


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _load(text):
    return json.loads(text, object_pairs_hook=_unique_object)


def _read(path: Path, limit=8_000_000):
    if path.stat().st_size > limit: raise ValueError('Превышен размер входного протокола')
    return path.read_text()


def _records(folder, metadata):
    result = []
    for record in metadata:
        content = None
        if record.get('file'):
            path = (folder / record['file']).resolve()
            if not path.is_relative_to(folder.resolve()): raise ValueError('Ответ находится вне каталога протокола')
            content = _read(path, 2_000_000)
            if _hash(content) != record['response_sha256']: raise ValueError('Контрольная сумма ответа изменилась')
        result.append({'metadata': record, 'content': content})
    return result


def load_bundle(folder: Path, *, ticker: str, period: Period, entity_token: str, source_url: str,
                allow_empty_candidates: bool = False) -> dict:
    """Только читает результаты; не создаёт клиент модели и не меняет входные файлы."""
    mapping_text = _read(folder / 'mapping/cash_mapping_check.json')
    inventory_text = _read(folder / 'source_revalidation/cash_inventory_check.json')
    report, inventory = _load(mapping_text), _load(inventory_text)
    if report['ticker'] != ticker or report['period'] != {
            'start': str(period.start), 'end': str(period.end), 'kind': period.kind}:
        raise ValueError('Компания/окно не соответствуют входному сопоставлению')
    items = cash_mapping.mapping_items(version=report['version'])
    if cash_mapping.digest(items) != report['dictionary_fingerprint']:
        raise ValueError('Общий словарь изменился; сначала нужна новая типизация')
    bundle = {'version': VERSION, 'kind': KIND, 'ticker': ticker, 'period': report['period'],
        'pdf_sha256': report['pdf_sha256'], 'source_url': source_url, 'entity_token': entity_token,
        'dictionary': items, 'dictionary_order': list(items),
        'mapping_system': cash_mapping.system_for_version(report['version']),
        'mapping_report_json': mapping_text, 'mapping_report_sha256': _hash(mapping_text),
        'inventory_report_json': inventory_text, 'inventory_report_sha256': _hash(inventory_text),
        'source_records': _records(folder / 'source_revalidation', inventory['batches']),
        'mapping_records': _records(folder / 'mapping', report['batches'])}
    verify_envelope(bundle, allow_empty_candidates=allow_empty_candidates)
    return bundle


def _accepted(records, metadata):
    if not _equal([r['metadata'] for r in records], metadata):
        raise ValueError('Список ответов отличается от исходного журнала')
    selected = {}
    for entry in records:
        record, content = entry['metadata'], entry['content']
        if content is not None:
            if not isinstance(content, str) or len(content.encode()) > 2_000_000 or _hash(content) != record['response_sha256']:
                raise ValueError('Контрольная сумма сохранённого ответа изменилась')
        elif record.get('file') or record.get('accepted'):
            raise ValueError('В журнале отсутствует исходный ответ')
        if record.get('accepted'):
            section = record['section']
            if section in selected: raise ValueError('Неоднозначный принятый ответ раздела')
            selected[section] = entry
    if set(selected) != {'operating', 'investing', 'financing'}:
        raise ValueError('Нужны принятые ответы трёх разделов')
    return selected


def verify_envelope(bundle: dict, *, allow_empty_candidates: bool = False) -> tuple[dict, dict, dict, dict]:
    """Проверяет целостность/связи журнала. Проверка по оригиналу отдельно требует PDF."""
    if bundle['version'] != VERSION or bundle['kind'] != KIND:
        raise ValueError('Неизвестный тип журнала импорта')
    for stage in ('mapping', 'inventory'):
        if _hash(bundle[f'{stage}_report_json']) != bundle[f'{stage}_report_sha256']:
            raise ValueError('Контрольная сумма исходного протокола изменилась')
    report, inventory = _load(bundle['mapping_report_json']), _load(bundle['inventory_report_json'])
    if (type(report['version']) is not int or report['version'] not in cash_mapping.SUPPORTED_VERSIONS
            or inventory['version'] != cash_inventory.VERSION
            or not report['ok'] or not inventory['ok']):
        raise ValueError('Нужны поддерживаемые успешные опись и типизация')
    for data in (report, inventory):
        if any(data[k] != bundle[k] for k in ('ticker', 'period', 'pdf_sha256')):
            raise ValueError('Журнал смешивает разные компании/периоды/PDF')
    snapshot = cash_mapping.source_snapshot(inventory)
    if (not _equal(report['source_inventory'], snapshot)
            or report['source_fingerprint'] != cash_mapping.digest(snapshot)
            or not _equal(report['source_inventory_batches'], inventory['batches'])):
        raise ValueError('Опись и типизация не принадлежат одной цепочке происхождения')
    order = bundle['dictionary_order']
    if len(order) != len(set(order)) or set(order) != set(bundle['dictionary']):
        raise ValueError('Порядок определений исходного контракта изменился')
    # SQLite сериализует объекты с sort_keys; enum схемы сохраняет исходный порядок.
    items = {key: bundle['dictionary'][key] for key in order}
    if cash_mapping.digest(items) != report['dictionary_fingerprint']:
        raise ValueError('Сохранённое определение словаря изменилось')
    candidates = report['candidate_facts']
    if not candidates and not allow_empty_candidates or len(candidates) > 1000:
        raise ValueError('Нет точных канонических кандидатов для импорта либо превышен лимит')
    current = cash_mapping.mapping_items()
    for candidate in candidates:
        key = candidate['item_id']
        if key not in current or not _equal(current[key], items.get(key)):
            raise ValueError('Определение импортируемой статьи изменилось; нужна повторная типизация')
        if candidate['check_status'] != 'не_проверено':
            raise ValueError('Импорт не наследует финансовые статусы')
    sources = _accepted(bundle['source_records'], inventory['batches'])
    mappings = _accepted(bundle['mapping_records'], report['batches'])
    selections = {}
    for section in snapshot['sections']:
        name = section['section']; entry = mappings[name]
        contract = cash_mapping.digest({'version': report['version'], 'system': bundle['mapping_system'],
            'request': cash_mapping.mapping_request(inventory, section, items),
            'schema': cash_mapping.mapping_schema(section, items),
            'source_fingerprint': report['source_fingerprint'], 'dictionary_fingerprint': report['dictionary_fingerprint']})
        if contract != entry['metadata']['contract_sha256']:
            raise ValueError('Контракт классификации не соответствует исходному ответу')
        selections[name] = cash_mapping.validate_mapping(entry['content'], section, items)
    if not _equal(selections, report['selections']): raise ValueError('Выбор статей изменён после ответа модели')
    seen = set()
    for candidate in candidates:
        section = next(s for s in snapshot['sections'] if s['section'] == candidate['section'])
        row = cash_mapping.money_rows(section)[candidate['source_row_id']]
        choice = selections[candidate['section']][candidate['source_row_id']]
        fact = candidate['fact']; year = candidate['year']; key = (candidate['item_id'], candidate['section'], year)
        if key in seen: raise ValueError('Повтор канонического кандидата')
        seen.add(key)
        if choice['relation'] != 'exact' or choice['item_id'] != candidate['item_id']:
            raise ValueError('Компонент или неизвестная строка не могут быть импортированы как итог')
        if (fact['item_id'] != candidate['item_id'] or fact['raw_value'] != row['source_raw_values'][year]
                or fact['original_name'] != row['source_caption'] or fact['cash_flow_section'] != candidate['section']
                or fact['unit'] != section['unit'] or fact['number_format'] != section['number_format']
                or not _equal(fact['evidence'], {**row['evidence'], 'quote': row['source_quote']})
                or not _equal(fact['unit_evidence'], section['unit_evidence'])
                or row['values_normalized'][year] is None
                or Decimal(candidate['source_signed_value_rub']) != Decimal(row['values_normalized'][year])
                or Decimal(fact['value']) != parse_amount(fact['raw_value'], fact['number_format'])
                or Decimal(fact['normalized']) != normalize_money(fact['value'], fact['unit'], items[fact['item_id']]['sign'])
                or fact['start'] != year + '-01-01' or fact['end'] != year + '-12-31'
                or fact['period_type'] != 'FY' or fact['statement'] != 'cash_flow' or fact['from_ocr']):
            raise ValueError('Канонический кандидат не соответствует исходному ряду')
    return report, inventory, sources, mappings


def import_fingerprint(bundle: dict) -> str:
    report, _, sources, mappings = verify_envelope(bundle)
    return cash_mapping.digest({'kind': KIND, 'version': VERSION,
        **{k: bundle[k] for k in ('ticker', 'period', 'pdf_sha256', 'source_url')},
        'source_fingerprint': report['source_fingerprint'], 'dictionary_fingerprint': report['dictionary_fingerprint'],
        'source_responses': {k: v['metadata']['response_sha256'] for k, v in sources.items()},
        'mapping_responses': {k: v['metadata']['response_sha256'] for k, v in mappings.items()},
        'candidates': report['candidate_facts']})


def mapping_coverage(bundle: dict) -> dict:
    """Покрытие исходных позиций, а не процент готовности этапа или финансовый допуск.

    Суммы не агрегируются, unknown/component не превращаются в канонические итоги.
    Вызывающий отдельно воспроизводит журнал по PDF перед аудитом или импортом.
    """
    report, _, _, _ = verify_envelope(bundle, allow_empty_candidates=True)
    signature = lambda c: (c['section'], c['source_row_id'], c['year'])
    candidates = {signature(c) for c in report['candidate_facts']}
    blocked = {signature(c): c['reason'] for c in report['blocked_candidates']}
    rows = []; cells = Counter(); relations = Counter(); sections = []
    for section in report['source_inventory']['sections']:
        section_counts = Counter(); section_rows = 0
        for key, row in cash_mapping.money_rows(section).items():
            name = section['section']; choice = report['selections'][name][key]
            states = {}; reasons = {}; section_rows += 1; relations[choice['relation']] += 1
            for year, value in row['values_normalized'].items():
                address = (name, key, year)
                if value is None: state = 'source_missing'
                elif address in candidates: state = 'canonical_candidate'
                elif choice['relation'] == 'exact':
                    if address not in blocked: raise ValueError('Точный исходный ряд потерян между кандидатами и блокировками')
                    state = 'blocked_exact'; reasons[year] = blocked[address]
                elif choice['relation'] == 'component': state = 'component'
                elif row['role'] in ('subtotal', 'running_subtotal', 'partial_subtotal'): state = 'structural_unmapped'
                else: state = 'unmapped'
                states[year] = state; cells[state] += 1; section_counts[state] += 1
            rows.append({'section': name, 'source_row_id': key, 'role': row['role'],
                'caption': row['source_caption'], 'evidence': row['evidence'], **choice,
                'cell_states': states, 'blocked_reasons': reasons})
        sections.append({'section': section['section'], 'source_rows': section_rows, 'cell_states': dict(section_counts)})
    total = sum(cells.values()); missing = cells['source_missing']; numeric = total - missing
    if cells['canonical_candidate'] != len(report['candidate_facts']):
        raise ValueError('Не все кандидаты связаны с исходной позицией')
    return {'version': 1, 'source_rows': len(rows), 'source_positions': total,
        'numeric_positions': numeric, 'missing_positions': missing,
        'canonical_candidates': cells['canonical_candidate'], 'relation_counts': dict(relations),
        'cell_states': dict(cells), 'sections': sections, 'rows': rows,
        'numeric_positions_with_canonical_candidate_percent':
            str((Decimal(cells['canonical_candidate']) * 100 / numeric).quantize(Decimal('.01'))) if numeric else None,
        'financial_audit_complete': False, 'comparability_approved': False, 'stage4_complete': False,
        'limitation': 'Доля исходных числовых позиций с каноническим кандидатом, не готовность этапа 4. '
            'Unmapped не доказывает отсутствия определения: возможна консервативная/ошибочная классификация. '
            'Структурные подытоги не обязательно требуют отдельной канонической статьи; прочерк не ноль.'}


def _fact(data):
    return ExtractedFact(**{**data, 'value': Decimal(data['value']), 'normalized': Decimal(data['normalized']),
        'start': date.fromisoformat(data['start']), 'end': date.fromisoformat(data['end']),
        'evidence': Citation(**data['evidence']), 'unit_evidence': Citation(**data['unit_evidence'])})


def replay_bundle(pdf: PDFText, bundle: dict, *, allow_empty_candidates: bool = False) -> ExtractionRun:
    """Заново проверяет оба этапа по PDF в памяти, без сети и временных исходных файлов."""
    report, inventory, source_records, mappings = verify_envelope(bundle, allow_empty_candidates=allow_empty_candidates)
    if pdf.sha256 != bundle['pdf_sha256']: raise ValueError('PDF относится к другой версии')
    period = Period(date.fromisoformat(bundle['period']['start']), date.fromisoformat(bundle['period']['end']), bundle['period']['kind'])
    context = source_context(pdf.pages, ticker=bundle['ticker'], period=period,
                             entity_token=bundle['entity_token'], line_items={})
    regions, issues = cash_inventory.find_cash_regions(pdf)
    if not context or issues: raise ValueError('Исходные контекст/разделы не подтверждены оригиналом')
    sections = []
    for name, region in regions.items():
        checked = cash_inventory.validate_inventory(source_records[name]['content'], pdf, region,
            ticker=bundle['ticker'], entity_token=bundle['entity_token'], period=period, context=context)
        if any(c['status'] == 'расхождение' for c in checked['checks']):
            raise ValueError('Опись содержит арифметическое расхождение')
        sections.append(checked)
    restored = {**inventory, 'context': context, 'sections': sections}
    if not _equal(cash_mapping.source_snapshot(restored), report['source_inventory']):
        raise ValueError('Сохранённая опись не воспроизводится по исходным ответам и PDF')
    selected = {s['section']: cash_mapping.validate_mapping(mappings[s['section']]['content'], s, bundle['dictionary'])
                for s in sections}
    proposals = cash_mapping.canonical_candidates(restored, selected, pdf=pdf, period=period,
        entity_token=bundle['entity_token'], items=bundle['dictionary'])
    if any(not _equal(proposals[key], report[key]) for key in PROPOSALS):
        raise ValueError('Типизация/кандидаты не воспроизводятся по исходным ответам и PDF')
    parsed_context = parse_extraction(_json({**context, 'facts': [], 'warnings': []}), pdf.pages,
        ticker=bundle['ticker'], period=period, entity_token=bundle['entity_token'], line_items={}).context
    facts = tuple(_fact(c['fact']) for c in report['candidate_facts'])
    return ExtractionRun(pdf.sha256, tuple(report['batches']), (parsed_context,), facts, (),
        ('не_проверено',) * len(facts),
        ('Типизация не является финансовым допуском; компоненты/unmapped/прочерки сохранены в совместном журнале.',),
        text_processing={'method': KIND, 'source_recognition': 'native', 'import_version': VERSION})


def verify_saved_run(run: dict, pdf: PDFText | None = None):
    """Проверка сохранённого протокола перед чтением или отдельной финансовой приёмкой."""
    bundle = run['cash_mapping_provenance']; report, _, _, _ = verify_envelope(bundle)
    if (run.get('protocol_kind') != KIND or run.get('cash_mapping_import_version') != VERSION
            or run.get('prompt_version') is not None or run['pdf_sha256'] != bundle['pdf_sha256']
            or run.get('data_scope') != 'group' or run.get('segment_name') is not None
            or run['statuses'] != ['не_проверено'] * len(run['facts']) or run['checks']
            or not _equal(run['facts'], [c['fact'] for c in report['candidate_facts']])
            or run['cash_mapping_import_fingerprint'] != import_fingerprint(bundle)):
        raise ValueError('Сохранённый импорт не соответствует совместному журналу')
    if pdf is not None:
        restored = replay_bundle(pdf, bundle)
        if not _equal(run['facts'], [asdict(f) for f in restored.facts]) or not _equal(run['contexts'], restored.contexts):
            raise ValueError('Импорт не воспроизводится по оригиналу')


def store_cash_mapping(conn, pdf: PDFText, bundle: dict, *, name: str, local_path: str) -> dict:
    """Вызывается в транзакции. Повтор исходных ответов не дублирует строки и статусы."""
    from agent.extract.store import store_extraction
    run = replay_bundle(pdf, bundle); identity = import_fingerprint(bundle)
    meta_key = 'cash_mapping_import:' + identity
    old = conn.execute('SELECT value FROM meta WHERE key=?', (meta_key,)).fetchone()
    if old:
        receipt = _load(old['value'])
        signed = {k: v for k, v in receipt.items() if k != 'receipt_sha256'}
        if cash_mapping.digest(signed) != receipt['receipt_sha256'] or receipt['import_fingerprint'] != identity:
            raise ValueError('Журнал идемпотентного импорта изменился')
        saved = conn.execute('SELECT value FROM meta WHERE key=?',
            (f"ifrs_extraction:{receipt['document_id']}:{receipt['run_sha256']}",)).fetchone()
        if not saved or _hash(saved['value']) != receipt['run_sha256']:
            raise ValueError('Исходный протокол импортированных строк отсутствует или изменён')
        verify_saved_run(_load(saved['value']), pdf)
        document = conn.execute('SELECT d.*,c.ticker FROM documents d JOIN companies c ON c.id=d.company_id '
                                'WHERE d.id=?', (receipt['document_id'],)).fetchone()
        if (not document or document['ticker'] != bundle['ticker'] or document['url'] != bundle['source_url']
                or document['sha256'] != bundle['pdf_sha256'] or document['company_id'] != receipt['company_id']):
            raise ValueError('Документ импорта связан с другим источником/компанией')
        rows = conn.execute('SELECT * FROM source_values WHERE document_id=?', (receipt['document_id'],)).fetchall()
        from agent.extract.restatements import original_status
        by_id = {r['id']: r for r in rows}
        expected_ids = {r['id'] for r in rows if _load(r['location']).get('extraction_sha256') == receipt['run_sha256']}
        if set(receipt['source_ids']) != expected_ids or len(receipt['source_ids']) != len(run.facts):
            raise ValueError('Список импортированных строк изменился')
        for source_id in receipt['source_ids']:
            if source_id not in by_id: raise ValueError('Импортированная исходная строка отсутствует')
            original_status(conn, by_id[source_id])
        return {**receipt, 'inserted': 0, 'repeated': True}
    if not conn.in_transaction: conn.execute('BEGIN')
    conn.execute('SAVEPOINT cash_mapping_import')
    try:
        period = Period(date.fromisoformat(bundle['period']['start']), date.fromisoformat(bundle['period']['end']), bundle['period']['kind'])
        saved = store_extraction(conn, run, ticker=bundle['ticker'], name=name, source_url=bundle['source_url'],
            period=period, local_path=local_path, cash_mapping_provenance=bundle)
        rows = conn.execute('SELECT id,location FROM source_values WHERE document_id=? ORDER BY id', (saved['document_id'],)).fetchall()
        ids = [r['id'] for r in rows if _load(r['location']).get('extraction_sha256') == saved['run_sha256']]
        if len(ids) != len(run.facts): raise ValueError('Не все канонические строки связаны с исходным журналом')
        receipt = {'version': VERSION, 'import_fingerprint': identity, **saved, 'source_ids': ids,
            'original_inserted': saved['inserted'], 'repeated': False, 'financial_statuses_promoted': False,
            'comparability_approved': False, 'financial_audit_complete': False}
        receipt['receipt_sha256'] = cash_mapping.digest(receipt)
        conn.execute('INSERT INTO meta(key,value) VALUES (?,?)', (meta_key, _json(receipt)))
        conn.execute('RELEASE cash_mapping_import')
        return receipt
    except Exception:
        conn.execute('ROLLBACK TO cash_mapping_import'); conn.execute('RELEASE cash_mapping_import')
        raise

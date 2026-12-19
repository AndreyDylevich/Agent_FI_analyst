"""Source addresses for equity owner columns and literal date blocks; no financial facts."""

import hashlib
import json
import re
from collections import Counter
from datetime import date, timedelta

from agent.extract import source_scope
from agent.extract.income_attribution import total_profit_caption
from agent.extract.pdf_text import find_sections
from agent.extract.schemas import parse_amount

VERSION = 1
_MONTHS = {'января': 1, 'декабря': 12, 'january': 1, 'december': 12,
           'июня': 6, 'june': 6, 'марта': 3, 'march': 3, 'сентября': 9, 'september': 9,
           'февраля': 2, 'february': 2, 'апреля': 4, 'april': 4, 'мая': 5, 'may': 5,
           'июля': 7, 'july': 7, 'августа': 8, 'august': 8, 'октября': 10, 'october': 10,
           'ноября': 11, 'november': 11}
_MONTH = '(?:' + '|'.join(_MONTHS) + ')'
_PREFIX = r'(?:(?:сальдо|остаток|balance)(?:\s+(?:на|at|as at|as of))?|на|at|as at|as of)\s+'
_DATE = re.compile(r'^(?:' + _PREFIX + r')?(?P<d>\d{1,2})\s+(?P<m>' + _MONTH +
                   r')\s+(?P<y>20\d{2})(?:\s*г(?:ода|од|\.)?)?$', re.I)
_ISO = re.compile(r'^(?:' + _PREFIX + r')?(?P<y>20\d{2})-(?P<m>\d{2})-(?P<d>\d{2})$', re.I)
_MONTH_FIRST = re.compile(r'^(?:' + _PREFIX + r')?(?P<m>' + _MONTH +
                         r')\s+(?P<d>\d{1,2}),?\s+(?P<y>20\d{2})$', re.I)
_NOTE = re.compile(r'^(?:прим\.?|примечания|notes?)$', re.I)


def _digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _compact(parts):
    text = '\n'.join(parts)
    text = re.sub(r'(?<=\w)\s*-\s*\n\s*(?=\w)', '', text)
    return ' '.join(text.lower().replace('ё', 'е').split())


def _owner(label):
    if re.search(r'ordinary|preferred|preference|обыкновенн|привилегир|дочерн|subsidiar|transactions?|операци|dividends?|дивиденд', label):
        return None
    if re.search(r'неконтролир|non[ -]?controlling', label):
        return 'nci'
    if (re.search(r'капитал|equity|attributable', label) and
            re.search(r'акционер(?:ам|ов)\b|владельц|собственник|owners?|shareholders?', label)):
        return 'parent'
    if re.fullmatch(r'(?:итого|всего)(?:\s+(?:собственный\s+)?капитал)?|total(?:\s+equity)?', label):
        return 'total'


def _boundary(label, *, version=1):
    if version >= 3:
        from agent.extract.calendar_parts import proof
        parsed = proof(label.strip())
        if parsed is not None:return date.fromisoformat(parsed["literal_date"])
    for pattern in (_DATE, _ISO, _MONTH_FIRST):
        match = pattern.fullmatch(label.strip())
        if match:
            try:
                month = _MONTHS[match['m'].lower()] if match['m'].lower() in _MONTHS else int(match['m'])
                return date(int(match['y']), month, int(match['d']))
            except ValueError:
                return None


def _chunks(line):
    return list(re.finditer(r'\S.*?(?=\s{2,}|$)', line))


def _header(lines, first_balance):
    last = first_balance - 2
    while last >= 0 and not lines[last].strip():
        last -= 1
    first = last
    while first > 0 and lines[first - 1].strip():
        first -= 1
    if last < 0 or last - first > 12:
        return [], None
    anchors = _chunks(lines[last])
    if len(anchors) < 2:
        return [], None
    centers = [m.start() + m.end() for m in anchors]
    if any(b-a < 8 for a, b in zip(centers, centers[1:])):
        return [], None
    columns = []
    for index, anchor in enumerate(anchors):
        left = (centers[index-1] + centers[index]) / 4 if index else (3*centers[0]-centers[1])/4
        right = (centers[index] + centers[index+1]) / 4 if index+1 < len(anchors) else float('inf')
        parts = []
        for line in lines[first:last+1]:
            matching = [m[0] for m in _chunks(line) if m.start() >= left and m.end() <= right]
            parts.extend(matching)
        caption = _compact(parts)
        if _NOTE.fullmatch(caption):
            continue
        columns.append({'id': str(index), 'center': centers[index], 'caption': caption,
                        'owner': _owner(caption)})
    return columns, {'start_line': first+1, 'end_line': last+1}


def _flow_kind(label):
    text = _compact([label])
    if re.search(r'неконтролир|акционер(?:ов|ам)|owners?|shareholders?|continuing|discontinued|продолжающ|прекращен|before tax|до налогооблож', text):
        return None
    if re.match(r'^(?:итого|всего)\s+совокупн|^total comprehensive', text):
        return 'comprehensive'
    if total_profit_caption(text):
        return 'profit'


def _balance_like(line):
    return (re.match(r'^\s*(?:сальдо|остаток|balance|на\s|at\s|as\s|\d|' + _MONTH + r'\s+\d)', line, re.I)
            and re.search(_MONTH + r'|20\d{2}-\d{2}-\d{2}', line, re.I))


def _calibrate(line, columns, *, version=1):
    """Column separators from one explicit balance row, never from matching amounts."""
    cut = next((m.end() for m in re.finditer(r'\s{2,}(?=[(\-−\d])', line)
                if _boundary(line[:m.start()].strip(), version=version)), None)
    if cut is None:
        return False
    cells = _chunks(line[cut:])
    if len(cells) != len(columns):
        return False
    try:
        for cell in cells:
            if cell[0] not in ('-', '—', '–'):
                parse_amount(cell[0], 'comma_grouped_dot_decimal' if ',' in cell[0] else 'space_grouped_decimal')
    except ValueError:
        return False
    for i, (column, cell) in enumerate(zip(columns, cells)):
        left = cut + (cells[i-1].end()+cell.start())//2 if i else max(0, (3*columns[0]['center']-columns[1]['center'])//4)
        right = cut + (cell.end()+cells[i+1].start())//2 if i+1 < len(cells) else None
        # A header must overlap its own data slot, not a neighbouring component.
        if not left <= column['center']/2 <= (right if right is not None else cut+cell.end()+10):
            return False
        column.update(left=left, right=right)
    return True


def _cell_states(line, columns):
    result = {}
    spans = _chunks(line)
    for column in columns:
        if not column['owner']:
            continue
        left, right = column['left'], column['right']
        right = len(line) if right is None else right
        if any(m.start() < edge < m.end() for m in spans for edge in (left, right)):
            continue
        raw = line[left:right].strip()
        if raw in ('-', '—', '–'):
            result[column['id']] = 'dash'
        elif not raw:
            result[column['id']] = 'blank'
        else:
            for number_format in ('space_grouped_decimal', 'comma_grouped_dot_decimal'):
                try:
                    parse_amount(raw, number_format)
                except ValueError:
                    continue
                result[column['id']] = 'numeric_candidate'
                break
    return result


def _ocr_header(page, first, *, version):
    """Read-only OCR slots; captions and cells retain their independent raw addresses."""
    from agent.extract import ocr_cells
    lines = page.text.splitlines()
    line = lines[first-1]
    cut = next((m.end() for m in re.finditer(r'\s{2,}(?=[(\-−\d])', line)
                if _boundary(line[:m.start()].strip(), version=version)), None)
    if cut is None:
        raise ValueError('No complete literal OCR anchor caption')
    columns = ocr_cells.anchor_columns(page, first, cut)
    last = first-2
    while last >= 0 and not lines[last].strip():
        last -= 1
    start = last
    while start > 0 and lines[start-1].strip():
        start -= 1
    if last < 0 or last-start > 12:
        raise ValueError('OCR owner header block is unresolved')
    for column in columns:
        parts, proofs, issues = [], [], []
        for n in range(start+1, last+2):
            try:
                proof = ocr_cells.region(page, n, column['left'], column['right'])
                text = ocr_cells.source_text(page, proof)
            except ValueError as error:
                issues.append(f'L{n}: {error}')
                continue
            if text:
                parts.append(text);proofs.append(proof)
        caption = _compact(parts)
        column.update(caption=caption, owner=None if issues else _owner(caption),
                      ocr_header_regions=proofs, header_issues=issues)
    return columns, {'start_line': start+1, 'end_line': last+1}


def _ocr_row(page, number, columns):
    from agent.extract import ocr_cells
    label = ocr_cells.source_text(page, ocr_cells.region(page, number, 0, columns[0]['left']))
    cells, proofs = {}, {}
    for column in columns:
        if not column['owner']:
            continue
        try:
            proof = ocr_cells.region(page, number, column['left'], column['right'])
            raw = ocr_cells.source_text(page, proof)
            if not raw:
                state = 'blank'
            elif raw in ('-', '—', '–'):
                state = 'dash'
            else:
                parse_amount(raw, 'comma_grouped_dot_decimal' if ',' in raw else 'space_grouped_decimal')
                state = 'numeric_candidate'
        except ValueError:
            continue
        cells[column['id']] = state;proofs[column['id']] = proof
    return label, cells, proofs


def _table(page, *, version, multiple_forms=False):
    table = {'page': page.number, 'method': page.method, 'columns': [], 'rows': [], 'issues': []}
    if version >= 2 and multiple_forms:
        table['issues'].append('Multiple primary forms on one page; monetary header ownership is unresolved')
        return table
    is_ocr = version in (4, 5) and page.method == 'ocr'
    if page.method != 'native' and not is_ocr:
        if version >= 3 and page.method == 'ocr':
            from agent.extract.calendar_parts import ocr_diagnostics
            table['ocr_diagnostics'] = ocr_diagnostics(page)
        table['issues'].append('Native geometry required; OCR is not accepted by this inventory version')
        return table
    lines = page.text.splitlines()
    # A first literal dated balance must also have a separate numeric tail.
    first = next((n for n, line in enumerate(lines, 1) if _balance_like(line) and len(_chunks(line)) >= 2), None)
    if first is None:
        table['issues'].append('No literal dated balance row with separated columns')
        return table
    if is_ocr:
        try:
            columns, header = _ocr_header(page, first, version=version)
        except ValueError as error:
            table['issues'].append(str(error))
            return table
    else:
        columns, header = _header(lines, first)
    if not columns:
        table['issues'].append('Owner header geometry is unresolved')
        return table
    table.update(columns=columns, header_evidence={'page': page.number, **header})
    if not is_ocr and not _calibrate(lines[first-1], columns, version=version):
        table['issues'].append('Literal first balance and header-to-data column geometry are unresolved')
        return table
    table['column_geometry_evidence'] = {'page': page.number, 'start_line': first, 'end_line': first}
    left = columns[0]['left']
    boundaries = []
    for number, line in enumerate(lines[first-1:], first):
        geometry_line = page.layout_text.splitlines()[number-1] if is_ocr else line
        if (len(geometry_line)-len(geometry_line.lstrip()) >= left and
                re.search(r'неконтролир|акционеров|non[ -]?controlling|total equity', line, re.I)):
            table['issues'].append(f'L{number}: repeated or changed owner header on the same page')
        if is_ocr:
            try:
                label, cells, cell_proofs = _ocr_row(page, number, columns)
            except ValueError:
                if _balance_like(line):
                    table['issues'].append(f'L{number}: OCR caption crosses a column boundary')
                continue
        else:
            label = line[:left].strip()
        boundary = _boundary(label, version=version)
        if _balance_like(label) and not boundary:
            table['issues'].append(f'L{number}: ambiguous or qualified dated balance caption')
        kind = 'balance' if boundary else _flow_kind(label)
        if not kind:
            continue
        proof = {'page': page.number, 'start_line': number, 'end_line': number}
        row = {'kind': kind, 'original_name': label, 'evidence': proof, 'cells': {}}
        if version >= 2:
            row['source_line_sha256'] = hashlib.sha256(line.encode()).hexdigest()
        if boundary:
            row['literal_date'] = str(boundary)
            if version >= 3:
                from agent.extract.calendar_parts import proof
                row['calendar_proof'] = proof(label)
            boundaries.append(row)
        row['cells'] = cells if is_ocr else _cell_states(line, columns)
        if is_ocr:
            row['ocr_cells'] = cell_proofs
        table['rows'].append(row)
    if any(a['literal_date'] > b['literal_date'] for a, b in zip(boundaries, boundaries[1:])):
        table['issues'].append('Non-monotonic balance dates in the same table')
    if version >= 2:
        for opening, closing in zip(boundaries, boundaries[1:]):
            day = date.fromisoformat(opening['literal_date'])
            start = day + timedelta(days=1) if (day.month, day.day) == (12, 31) else day
            end = date.fromisoformat(closing['literal_date'])
            if (start.month, start.day) == (1, 1) and start < end and start.year == end.year:
                window = {'start': str(start), 'end': str(end),
                          'date_evidence': [opening['evidence'], closing['evidence']]}
                opening.setdefault('opening_windows', []).append(window)
                closing.setdefault('closing_windows', []).append(window)
    for row in table['rows']:
        if row['kind'] == 'balance':
            continue
        before = [r for r in boundaries if r['evidence']['start_line'] < row['evidence']['start_line']]
        after = [r for r in boundaries if r['evidence']['start_line'] > row['evidence']['start_line']]
        if before and after:
            opening, closing = before[-1], after[0]
            day = date.fromisoformat(opening['literal_date'])
            start = day + timedelta(days=1) if (day.month, day.day) == (12, 31) else day
            end = date.fromisoformat(closing['literal_date'])
            if (start.month, start.day) == (1, 1) and start < end and start.year == end.year:
                row.update(period_start=str(start), period_end=str(end),
                           date_evidence=[opening['evidence'], closing['evidence']])
    return table


def _unit_headers(pages, *, allow_ocr=False):
    from agent.extract.income_attribution import _unit_names
    units = []
    for page in pages:
        if page.method != 'native' and not (allow_ocr and page.method == 'ocr'):
            continue
        for n, line in enumerate(page.text.splitlines()[:12], 1):
            if (re.match(r'^\s*\(?\s*(?:в\s|in\s|RUB\b|тыс\b|млн\b|thousands?\b|millions?\b)', line, re.I)
                    and re.search(r'руб|roubles?|rubles?|\bRUB\b', line, re.I)
                    and not re.search(r'на акци|per share|сотнях|hundreds?', line, re.I)):
                units.append({'page': page.number, 'start_line': n, 'end_line': n,
                              'quote': line, 'units': sorted(_unit_names(line))})
    return units


def inventory(pdf, *, version=VERSION):
    """Source addresses only. Version 4 adds raw OCR regions without financial admission."""
    if type(version) is not int or version not in (1, 2, 3, 4, 5):
        raise ValueError('Unknown equity inventory version')
    presentation = source_scope.inventory(pdf)
    primary = source_scope.primary_view(pdf, presentation)
    selection = find_sections(primary)
    selected = set(selection.groups['equity'])
    other_forms = {n for form in ('balance', 'income', 'cash_flow') for n in selection.groups[form]}
    pages = [p for p in primary.pages if p.number in selected]
    tables = []
    for page in pages:
        tables.append(_table(page, version=version, multiple_forms=page.number in other_forms))
    body = {'version': version, 'pdf_sha256': pdf.sha256,
            'presentation_scope_sha256': presentation['sha256'],
            'source_pages': [{'page': p.number, 'method': p.method,
                              'text_sha256': hashlib.sha256(p.text.encode()).hexdigest()} for p in pages],
            'tables': tables, 'financial_admission': False, 'source_absence_inferred': False}
    if version in (4, 5):
        body['ocr_cell_address_contract'] = {'version': 2 if version == 5 else 1, 'read_only': True,
            'coordinates': 'zero-based half-open saved-layout character offsets',
            'raw_spans': 'zero-based half-open original OCR character offsets',
            'financial_admission': False}
        for saved, page in zip(body['source_pages'], pages):
            if page.method == 'ocr':
                saved['layout_text_sha256'] = (hashlib.sha256(page.layout_text.encode()).hexdigest()
                                                if page.layout_text is not None else None)
    if version == 5:
        from dataclasses import asdict
        from agent.extract.rollforward_ocr import descriptor
        body['raw_ocr_snapshot'] = descriptor(pdf) if any(p.method == 'ocr' for p in pages) else None
        body['ocr_source_pages'] = [{**asdict(p), 'multiple_primary_forms': p.number in other_forms}
                                    for p in pages if p.method == 'ocr']
    if version >= 2:
        body['unit_headers'] = _unit_headers(pages, allow_ocr=version == 5)
    return {**body, 'sha256': _digest(body)}


def _verify_ocr_metadata(ledger):
    """Replay raw spans, owner headers, date roles and scales without an external PDF read."""
    from agent.extract.pdf_text import Page
    if ledger.get('ocr_cell_address_contract') != {'version':2, 'read_only':True,
            'coordinates':'zero-based half-open saved-layout character offsets',
            'raw_spans':'zero-based half-open original OCR character offsets', 'financial_admission':False}:
        raise ValueError('Missing OCR raw cell address contract')
    saved = ledger.get('ocr_source_pages')
    if not isinstance(saved, list):
        raise ValueError('Missing original OCR source pages')
    expected = [p for p in ledger['source_pages'] if p['method'] == 'ocr']
    if [p.get('number') for p in saved] != [p['page'] for p in expected]:
        raise ValueError('OCR source page scope differs from its saved address inventory')
    if len({p['number'] for p in saved}) != len(saved):
        raise ValueError('Duplicate OCR source page')
    descriptor = ledger.get('raw_ocr_snapshot')
    if saved:
        if (not isinstance(descriptor, dict) or set(descriptor) != {'version','sha256','ocr_pages','raw_ocr_only'}
                or type(descriptor['version']) is not int or descriptor['version'] != 1 or descriptor['raw_ocr_only'] is not True
                or not re.fullmatch(r'[0-9a-f]{64}', str(descriptor['sha256']))
                or not isinstance(descriptor['ocr_pages'], list)
                or any(type(n) is not int or n < 1 for n in descriptor['ocr_pages'])
                or sorted(set(descriptor['ocr_pages'])) != descriptor['ocr_pages']
                or any(p['number'] not in descriptor['ocr_pages'] for p in saved)):
            raise ValueError('Missing portable original OCR snapshot binding')
    elif descriptor is not None:
        raise ValueError('Unexpected original OCR descriptor without OCR equity pages')
    pages = []
    for raw, address in zip(saved, expected):
        if (set(raw) != {'number','text','layout_text','method','multiple_primary_forms'}
                or type(raw['multiple_primary_forms']) is not bool or raw['method'] != 'ocr'):
            raise ValueError('Invalid original OCR source page fields')
        page = Page(**{k:v for k,v in raw.items() if k != 'multiple_primary_forms'})
        if (not isinstance(page.text,str) or not isinstance(page.layout_text,str)
                or hashlib.sha256(page.text.encode()).hexdigest() != address['text_sha256']
                or hashlib.sha256(page.layout_text.encode()).hexdigest() != address['layout_text_sha256']):
            raise ValueError('Original OCR text/layout page checksum differs')
        matches = [t for t in ledger['tables'] if t['page'] == page.number]
        if matches != [_table(page, version=5, multiple_forms=raw['multiple_primary_forms'])]:
            raise ValueError('Saved OCR owner/cell/date geometry differs from the literal source page')
        pages.append(page)
    numbers = {p.number for p in pages}
    if [u for u in ledger['unit_headers'] if u['page'] in numbers] != _unit_headers(pages, allow_ocr=True):
        raise ValueError('Saved OCR monetary headers differ from the literal source page')


def source_coverage(ledger, plan, *, period=None):
    """Address inventory only; no amount, zero, financial check or new source value."""
    body = {k: v for k, v in ledger.items() if k != 'sha256'}
    version = ledger.get('version')
    if type(version) is not int or version not in (1, 2, 3, 4, 5) or _digest(body) != ledger.get('sha256'):
        raise ValueError('Invalid equity coverage inventory version or digest')
    if version == 5:
        _verify_ocr_metadata(ledger)
    if version >= 2 and period is None and plan:
        raise ValueError('Equity coverage v2 requires the exact report period')
    result = []
    incomplete = any(table['issues'] for table in ledger['tables'])
    if version >= 3:
        from agent.extract.calendar_parts import proof
        for table in ledger['tables']:
            for source_row in table['rows']:
                if source_row['kind']=='balance':
                    parsed=proof(source_row['original_name'])
                    if str(_boundary(source_row['original_name'],version=3))!=source_row['literal_date']:
                        raise ValueError('Literal calendar date is not confirmed by the source caption')
                    if parsed is not None and (parsed!=source_row.get('calendar_proof') or parsed['literal_date']!=source_row['literal_date']):
                        raise ValueError('Calendar proof differs from the literal source caption')
                    if parsed is None and source_row.get('calendar_proof') is not None:
                        raise ValueError('Unsupported calendar proof')
    for observation in plan:
        item = observation['item_id']
        role = item.rsplit('_', 1)[-1]
        kind = 'balance' if item.startswith(('eq_opening_', 'eq_closing_')) else 'profit' if item.startswith('eq_profit_') else 'comprehensive' if item == 'eq_comprehensive_total' else None
        record = {k: observation[k] for k in ('item_id', 'period_start', 'period_end', 'column_header')}
        record.update(statement='equity', source_state='unresolved', evidence=[], equity_coverage_version=version)
        candidates = []
        issues = []
        for table in ledger['tables']:
            if table['issues']:
                issues.extend(table['issues'])
                continue
            columns = [c for c in table['columns'] if c['owner'] == role]
            if len(columns) != 1:
                issues.append('Missing or repeated explicit owner column: ' + role)
                continue
            column = columns[0]
            for row in table['rows']:
                matches = row['kind'] == kind and (
                    row.get('literal_date') == observation['period_end'] if kind == 'balance' else
                    (row.get('period_start'), row.get('period_end')) ==
                    (observation['period_start'], observation['period_end']))
                window = None
                if matches and version >= 2 and kind == 'balance':
                    windows = [w for w in (period, period.shift_years(-1)) if str(w.end.year) == observation['column_header']]
                    role_windows = row.get('opening_windows' if item.startswith('eq_opening_') else 'closing_windows', [])
                    found = [w for w in role_windows if len(windows) == 1 and
                             (w['start'], w['end']) == (str(windows[0].start), str(windows[0].end))]
                    matches = len(found) == 1
                    window = found[0] if matches else None
                if matches and column['id'] in row['cells']:
                    candidates.append({'source_state': row['cells'][column['id']], 'evidence': row['evidence'],
                        'source_original_name': row['original_name'], 'owner_column': column,
                        'header_evidence': table['header_evidence'],
                        'column_geometry_evidence': table['column_geometry_evidence'],
                        **({'literal_date': row['literal_date']} if kind == 'balance' else
                           {'date_evidence': row['date_evidence']}),
                        **({'source_line_sha256': row['source_line_sha256']} if version >= 2 else {}),
                        **({'calendar_proof': row.get('calendar_proof')} if version >= 3 and kind == 'balance' else {}),
                        **({'ocr_cell': row['ocr_cells'][column['id']]} if 'ocr_cells' in row else {}),
                        **({'balance_window': window} if window else {})})
        if incomplete:
            record['binding_issue'] = 'The complete primary equity table scope is unresolved: ' + '; '.join(dict.fromkeys(issues))
        elif len(candidates) == 1:
            record.update(candidates[0]);record['evidence'] = [candidates[0]['evidence']]
        elif len(candidates) > 1:
            record.update(source_state='ambiguous', evidence=[r['evidence'] for r in candidates])
        else:
            record['binding_issue'] = '; '.join(dict.fromkeys(issues)) or 'No exact row, owner and literal date block confirmed'
        result.append(record)
    return result


def verify_inventory(ledger, pdf):
    source_coverage(ledger, [])
    if ledger != inventory(pdf, version=ledger['version']):
        raise ValueError('Equity inventory does not match the original PDF text and presentation scope')


def audit(pdf, period, items, *, version=VERSION):
    from agent.extract.pipeline import observation_plan
    ledger = inventory(pdf, version=version)
    rows = source_coverage(ledger, observation_plan(items, period), period=period)
    return {'version': version, 'pdf_sha256': pdf.sha256, 'inventory': ledger, 'observations': rows,
            'state_counts': dict(Counter(r['source_state'] for r in rows)),
            'candidate_addresses_only': True, 'financial_admission': False,
            'source_absence_inferred': False, 'provider_calls': 0, 'new_ocr_calls': 0}


INSTRUCTION = '''
Включена область капитала v2. equity_source_binding задаёт единственную исходную
строку, собственную колонку владельца и буквальное окно дат. Используй её evidence
и original_name_hints. equity_column_context помечает нужную денежную ячейку
<SELECTED_COLUMN>...</SELECTED_COLUMN>; маркеры не входят в raw_value.
Повторные остатки разных окон не взаимозаменяемы даже при одинаковых суммах.
Неподтверждённая привязка требует null; отсутствие не доказано. Единица берётся только
из source_equity_unit_headers. Не вычисляй суммы, не превращай прочерк/пустоту в ноль.
'''

CALENDAR_INSTRUCTION = '''
Область капитала v3 дополнительно проверяет разнесённые цифры дня/года в исходной
подписи. calendar_proof — проверенные календарные части, не исправленный текст PDF.
original_name копируй полностью, включая разрывы цифр; дату ключа наблюдения не меняй.
Совмещённые определения не разбивай на два факта. OCR без отдельной денежной привязки
не допускается к извлечению по этой области.
'''

OCR_INSTRUCTION = '''
Область капитала v5 содержит отдельную проверенную привязку OCR. ocr_cell связывает
полную ячейку layout с raw_start/raw_end неизменённой исходной строки. Контекст
<SELECTED_COLUMN> отмечает именно этот исходный срез, а не символьные позиции layout.
Копируй raw_value буквально, включая пробелы/скобки/знак. Не исправляй OCR и не бери
сумму соседней компоненты даже при совпадении чисел. Неподтверждённая колонка — null.
Единица и её evidence — явный денежный заголовок этой же формы на той же странице.
Геометрия и арифметика не подтверждают точность OCR; отдельная приёмка выполняется позже.
'''


def schema_validator(ledger, period, *, additional_bindings=()):
    """Allow fragmented calendar spelling only for a complete, source-bound v3 observation."""
    from agent import config
    from agent.extract.pipeline import observation_plan
    if ledger.get('version') not in (3,5):raise ValueError('Calendar schema binding requires equity scope v3 or v5')
    items={k:v for k,v in config.extraction_items().items() if 'equity' in config.source_forms(v)}
    if additional_bindings:
        from agent.extract.equity_money import BINDING_ITEMS
        if any(r['item_id'] not in BINDING_ITEMS for r in additional_bindings):
            raise ValueError('Additional composition bindings cannot replace legacy monetary definitions')
    rows=source_coverage(ledger,observation_plan(items,period),period=period)
    rows.extend(additional_bindings)
    bindings={(r['item_id'],r['period_start'],r['period_end']):r for r in rows}
    def confirmed(row,evidence):
        if row.get('statement')!='equity':return False
        bound=bindings.get((row.get('item_id'),row.get('period_start'),row.get('period_end')))
        return bool(bound and bound['source_state']=='numeric_candidate' and row.get('column_header')==bound['column_header']
            and row.get('original_name')==bound['source_original_name']
            and {'page':evidence.page,'start_line':evidence.start_line,'end_line':evidence.end_line} in bound['evidence']
            and hashlib.sha256(evidence.quote.encode()).hexdigest()==bound.get('source_span_sha256',bound['source_line_sha256']))
    return confirmed


def verify_facts(facts, ledger, period, *, additional_bindings=()):
    """Check the model-selected raw token against the bound owner/date cell, never select values."""
    from agent import config
    from agent.extract.pipeline import observation_plan
    from agent.extract.schemas import normalized_text
    if type(ledger.get('version')) is not int or ledger['version'] not in (2,3,5):
        raise ValueError('Monetary equity binding requires inventory v2')
    items = {k: v for k, v in config.extraction_items().items() if 'equity' in config.source_forms(v)}
    if additional_bindings:
        from agent.extract.equity_money import BINDING_ITEMS
        if any(r['item_id'] not in BINDING_ITEMS for r in additional_bindings):
            raise ValueError('Additional composition bindings cannot replace legacy monetary definitions')
    rows = source_coverage(ledger, observation_plan(items, period), period=period)
    rows.extend(additional_bindings)
    bindings = {(r['item_id'], r['period_start'], r['period_end']): r for r in rows}
    for fact in facts:
        if fact.statement != 'equity':
            continue
        key = fact.item_id, str(fact.start) if fact.start else None, str(fact.end)
        row = bindings.get(key)
        if not row or row['source_state'] != 'numeric_candidate' or fact.column_header != row['column_header']:
            raise ValueError('Equity fact has no unique numeric owner/date binding')
        if fact.item_id=='eq_opening_january_total' and (fact.start is not None or fact.period_type!='AT_DATE'):
            raise ValueError('Literal January equity opening retains its AT_DATE stock type')
        proof = fact.evidence
        address = {'page': proof.page, 'start_line': proof.start_line, 'end_line': proof.end_line}
        if address not in row['evidence'] or hashlib.sha256(proof.quote.encode()).hexdigest() != row.get('source_span_sha256',row['source_line_sha256']):
            raise ValueError('Equity fact must cite the exact source row for its window role')
        column = row['owner_column']
        if ledger['version'] == 5:
            page = next(p for p in ledger['source_pages'] if p['page'] == proof.page)
            if fact.from_ocr != (page['method'] == 'ocr'):
                raise ValueError('Equity recognition method differs from the bound source page')
        cell = row.get('ocr_cell')
        monetary_line=proof.quote
        if 'multiline_binding_version' in row:
            if fact.from_ocr:raise ValueError('Native multiline evidence cannot approve OCR geometry')
            from agent.extract import equity_multiline
            monetary_line=equity_multiline.verify_quote(proof,row)
        raw = (monetary_line[cell['raw_start']:cell['raw_end']] if cell is not None else
               monetary_line[column['left']:column['right']].strip())
        if (raw != fact.raw_value if cell is not None else normalized_text(raw) != normalized_text(fact.raw_value)):
            raise ValueError('Equity raw value is outside the selected owner column or has a changed sign/token')
        if fact.original_name != row['source_original_name']:
            raise ValueError('Equity fact must preserve the complete literal source caption')
        if ledger['version'] >= 3 and 'multiline_binding_version' not in row and not proof.quote.lstrip().startswith(row['source_original_name']):
            raise ValueError('Calendar source caption must retain the literal source digit gaps')
        unit = fact.unit_evidence
        if ledger['version'] == 5 and (unit.page != proof.page or
                {tuple(u['units']) for u in ledger['unit_headers'] if u['page'] == proof.page} != {(fact.unit,)}):
            raise ValueError('Equity scale must be unambiguous on the selected source page')
        headers = [u for u in ledger['unit_headers'] if (u['page'], u['start_line'], u['end_line'], u['quote']) ==
                   (unit.page, unit.start_line, unit.end_line, unit.quote) and u['units'] == [fact.unit]]
        if not headers:
            raise ValueError('Equity monetary scale must come from the explicit source form header')


def verify_saved_run(run, pdf=None):
    """Optional v2 envelope, source row hashes and owner windows also checked without PDF at metrics read."""
    processing = run.get('text_processing', {})
    marked = any('equity_scope_version' in b or 'equity_scope_sha256' in b for b in run.get('batches', ()))
    composition_marked=any(k in processing for k in ('equity_composition_version','equity_composition_scope')) or any(
        'equity_composition_version' in b or 'equity_composition_sha256' in b for b in run.get('batches',()))
    composition_marked=composition_marked or any(c.get('rule','').startswith('equity_composition_') for c in run.get('checks',()))
    composition_marked=composition_marked or any(f.get('item_id','').startswith('eq_movement_') or f.get('item_id')=='eq_opening_january_total' for f in run.get('facts',()))
    if composition_marked and processing.get('equity_scope_version')!=5:
        raise ValueError('Monetary equity composition requires its parent owner/date scope v5')
    if not marked and not any(k in processing for k in ('equity_scope_version', 'equity_source_scope', 'equity_scope_period')):
        return
    version = processing.get('equity_scope_version')
    if type(version) is not int or version not in (2,3,5):
        raise ValueError('Missing or inconsistent equity scope version')
    ledger = processing.get('equity_source_scope')
    if not isinstance(ledger, dict) or type(ledger.get('version')) is not int or ledger['version'] != version or ledger.get('pdf_sha256') != run['pdf_sha256']:
        raise ValueError('Missing PDF-bound equity source scope')
    source_coverage(ledger, [])
    presentation = source_scope.verify_saved_run(run, pdf)
    if presentation is None or ledger.get('presentation_scope_sha256') != presentation['sha256']:
        raise ValueError('Equity scope must belong to primary presentation scope v1')
    if any(type(b.get('equity_scope_version')) is not int or b['equity_scope_version'] != version or b.get('equity_scope_sha256') != ledger['sha256'] for b in run.get('batches', ())):
        raise ValueError('Batch does not belong to the saved equity scope')
    from agent.metrics.engine import Period
    data = processing.get('equity_scope_period')
    if not isinstance(data, dict) or set(data) != {'start', 'end', 'kind'}:
        raise ValueError('Missing exact equity report period')
    period = Period(date.fromisoformat(data['start']), date.fromisoformat(data['end']), data['kind'])
    contexts = run.get('contexts', ())
    if not contexts or any((c.get('period_start'), c.get('period_end'), c.get('period_type')) !=
                           (data['start'], data['end'], data['kind']) for c in contexts):
        raise ValueError('Equity source period differs from verified report context')
    from agent.checks.document import _fact
    additional=()
    if composition_marked:
        from agent.extract.equity_money import saved_bindings
        additional=saved_bindings(run,pdf,period)
    # Store checks the dataclass payload before JSON serialization; readers see ISO strings.
    verify_facts((_fact({**f, 'start': str(f['start']) if f['start'] else None, 'end': str(f['end'])})
                  for f in run.get('facts', ())), ledger, period,additional_bindings=additional)
    if pdf is not None:
        verify_inventory(ledger, pdf)

    from agent.extract import equity_model_view
    equity_model_view.verify_saved_run(run,processing.get('equity_composition_scope'),period)

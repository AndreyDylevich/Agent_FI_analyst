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


def _boundary(label):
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


def _calibrate(line, columns):
    """Column separators from one explicit balance row, never from matching amounts."""
    cut = next((m.end() for m in re.finditer(r'\s{2,}(?=[(\-−\d])', line)
                if _boundary(line[:m.start()].strip())), None)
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


def inventory(pdf):
    """Native geometry only. Same-page date blocks; raw amounts never leave this function."""
    presentation = source_scope.inventory(pdf)
    primary = source_scope.primary_view(pdf, presentation)
    selected = set(find_sections(primary).groups['equity'])
    pages = [p for p in primary.pages if p.number in selected]
    tables = []
    for page in pages:
        table = {'page': page.number, 'method': page.method, 'columns': [], 'rows': [], 'issues': []}
        tables.append(table)
        if page.method != 'native':
            table['issues'].append('Native geometry required; OCR is not accepted by this inventory version')
            continue
        lines = page.text.splitlines()
        # A first literal dated balance must also have a separate numeric tail.
        first = next((n for n, line in enumerate(lines, 1) if _balance_like(line) and len(_chunks(line)) >= 2), None)
        if first is None:
            table['issues'].append('No literal dated balance row with separated columns')
            continue
        columns, header = _header(lines, first)
        if not columns:
            table['issues'].append('Owner header geometry is unresolved')
            continue
        table.update(columns=columns, header_evidence={'page': page.number, **header})
        if not _calibrate(lines[first-1], columns):
            table['issues'].append('Literal first balance and header-to-data column geometry are unresolved')
            continue
        table['column_geometry_evidence'] = {'page': page.number, 'start_line': first, 'end_line': first}
        left = columns[0]['left']
        boundaries = []
        for number, line in enumerate(lines[first-1:], first):
            if (len(line)-len(line.lstrip()) >= left and
                    re.search(r'неконтролир|акционеров|non[ -]?controlling|total equity', line, re.I)):
                table['issues'].append(f'L{number}: repeated or changed owner header on the same page')
            label = line[:left].strip()
            boundary = _boundary(label)
            if _balance_like(label) and not boundary:
                table['issues'].append(f'L{number}: ambiguous or qualified dated balance caption')
            kind = 'balance' if boundary else _flow_kind(label)
            if not kind:
                continue
            proof = {'page': page.number, 'start_line': number, 'end_line': number}
            row = {'kind': kind, 'original_name': label, 'evidence': proof, 'cells': {}}
            if boundary:
                row['literal_date'] = str(boundary)
                boundaries.append(row)
            row['cells'] = _cell_states(line, columns)
            table['rows'].append(row)
        if any(a['literal_date'] > b['literal_date'] for a, b in zip(boundaries, boundaries[1:])):
            table['issues'].append('Non-monotonic balance dates in the same table')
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
    body = {'version': VERSION, 'pdf_sha256': pdf.sha256,
            'presentation_scope_sha256': presentation['sha256'],
            'source_pages': [{'page': p.number, 'method': p.method,
                              'text_sha256': hashlib.sha256(p.text.encode()).hexdigest()} for p in pages],
            'tables': tables, 'financial_admission': False, 'source_absence_inferred': False}
    return {**body, 'sha256': _digest(body)}


def source_coverage(ledger, plan):
    """Address inventory only; no amount, zero, financial check or new source value."""
    body = {k: v for k, v in ledger.items() if k != 'sha256'}
    if type(ledger.get('version')) is not int or ledger['version'] != VERSION or _digest(body) != ledger.get('sha256'):
        raise ValueError('Invalid equity coverage inventory version or digest')
    result = []
    incomplete = any(table['issues'] for table in ledger['tables'])
    for observation in plan:
        item = observation['item_id']
        role = item.rsplit('_', 1)[-1]
        kind = 'balance' if item.startswith(('eq_opening_', 'eq_closing_')) else 'profit' if item.startswith('eq_profit_') else 'comprehensive' if item == 'eq_comprehensive_total' else None
        record = {k: observation[k] for k in ('item_id', 'period_start', 'period_end', 'column_header')}
        record.update(statement='equity', source_state='unresolved', evidence=[], equity_coverage_version=VERSION)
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
                if matches and column['id'] in row['cells']:
                    candidates.append({'source_state': row['cells'][column['id']], 'evidence': row['evidence'],
                        'source_original_name': row['original_name'], 'owner_column': column,
                        'header_evidence': table['header_evidence'],
                        'column_geometry_evidence': table['column_geometry_evidence'],
                        **({'literal_date': row['literal_date']} if kind == 'balance' else
                           {'date_evidence': row['date_evidence']})})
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
    if ledger != inventory(pdf):
        raise ValueError('Equity inventory does not match the original PDF text and presentation scope')


def audit(pdf, period, items):
    from agent.extract.pipeline import observation_plan
    ledger = inventory(pdf)
    rows = source_coverage(ledger, observation_plan(items, period))
    return {'version': VERSION, 'pdf_sha256': pdf.sha256, 'inventory': ledger, 'observations': rows,
            'state_counts': dict(Counter(r['source_state'] for r in rows)),
            'candidate_addresses_only': True, 'financial_admission': False,
            'source_absence_inferred': False, 'provider_calls': 0, 'new_ocr_calls': 0}

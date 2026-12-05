"""Консервативный контроль пропусков первичных форм; финансовые факты не создаёт."""

import re
from collections import defaultdict
from types import SimpleNamespace

from agent.config import source_forms
from agent.extract.schemas import normalized_text, year_columns
from agent.extract.table_cells import numeric_line
from agent.extract.cash_observations import cash_stock_hints, cash_change_hints

VERSION = 2


def _label(text):
    return normalized_text(text).casefold().strip(' .:;')


def _cash_coverage(pages, plan, items, pdf):
    # Проверяем смысл на всём наборе первичных страниц ОДДС, а не только в пакете.
    # В соседнем пакете могут находиться второй остаток или исключение денег HFS.
    from agent.extract.pdf_text import find_sections
    from agent.extract.cash_inventory import find_cash_regions
    target = {page.number: page for page in pages}
    primary = tuple(page for page in pdf.pages if page.number in find_sections(pdf).groups['cash_flow']) if pdf else ()
    scope_complete = bool(primary) and all(page.method == 'native' for page in primary)
    need_totals = any(items[row['item_id']].get('inventory_match', {}).get('roles') == ['total'] for row in plan)
    regions, issues = find_cash_regions(pdf) if scope_complete and need_totals else ({}, {})
    total_definitions = defaultdict(set)
    for item_id, item in items.items():
        match = item.get('inventory_match', {})
        if match.get('roles') == ['total'] and len(match.get('sections', [])) == 1:
            total_definitions[match['sections'][0]].add(item_id)
    result = []
    for observation in plan:
        item_id = observation['item_id']
        row = {key: observation[key] for key in ('item_id', 'period_start', 'period_end', 'column_header')}
        row.update(statement='cash_flow', source_state='unresolved', evidence=[])
        if not scope_complete:
            row['binding_issue'] = 'Полный набор первичных страниц ОДДС не подтверждён native-текстом'
            result.append(row)
            continue
        binding = dict(observation)
        for key in ('source_row_hints', 'original_name_hints', 'year_column_context'):
            binding.pop(key, None)
        kind = None
        if item_id in ('cf_cash_opening', 'cf_cash_closing_gross', 'cf_cash_closing_after_hfs'):
            cash_stock_hints(binding, primary)
            kind = 'cash_balance'
        elif item_id in ('cf_cash_change', 'cf_cash_change_before_fx'):
            cash_change_hints(binding, primary)
            kind = 'cash_change_basis'
        else:
            match = items[item_id].get('inventory_match', {})
            sections = match.get('sections', [])
            if match.get('roles') == ['total'] and len(sections) == 1:
                section = sections[0]
                kind = 'cash_section_total'
                row['cash_flow_section'] = section
                if len(total_definitions[section]) != 1:
                    row['source_state'] = 'ambiguous'
                elif section in regions:
                    region = regions[section]
                    binding['source_row_hints'] = [{'page': region.page,
                        'start_line': region.total_start_line, 'end_line': region.end_line}]
                else:
                    row['binding_issue'] = issues.get(section, 'Не определены границы раздела ОДДС')
        if kind:
            row['binding_kind'] = kind
        refs = binding.get('source_row_hints', [])
        if not refs and kind in ('cash_balance', 'cash_change_basis'):
            row['binding_issue'] = ('Не определён единственный остаток с нужным составом денежных средств'
                                    if kind == 'cash_balance' else
                                    'Не подтверждено положение строки до или после валютного эффекта')
        elif len(refs) == 1 and refs[0]['page'] not in target:
            row['binding_issue'] = 'Связанная строка находится вне текущего пакета страниц'
        if len(refs) == 1 and refs[0]['page'] in target:
            ref = refs[0]
            page = target[ref['page']]
            if page.method == 'native':
                columns = year_columns(page.text.splitlines(), ref['start_line'])
                years = [str(year) for year, _ in columns]
                if len(years) >= 2 and row['column_header'] in years:
                    for number_format in ('space_grouped_decimal', 'comma_grouped_dot_decimal'):
                        try:
                            cells = numeric_line(page, SimpleNamespace(**ref), years, number_format)
                        except ValueError:
                            continue
                        raw = cells[row['column_header']]
                        row.update(source_state='dash' if raw in ('-', '—', '–') else 'blank' if not raw else 'numeric_candidate',
                                   evidence=refs)
                        break
                else:
                    row['binding_issue'] = 'Нужный год не подтверждён явным заголовком колонки'
        result.append(row)
    return result


def source_coverage(pages, plan, items, *, form, pdf=None):
    """Native-формы с явными годовыми колонками и подтверждённой привязкой строки.

    ОПУ использует точные подписи; ОДДС — границы разделов и смысл остатков/FX.
    Отсутствие совпадения не доказывает отсутствия статьи. Компоненты, повторные
    строки и разные определения с одинаковой подписью не разрешаются по равенству сумм.
    """
    if form == 'cash_flow':
        return _cash_coverage(pages, plan, items, pdf)
    if form != 'income':
        return []
    aliases = defaultdict(set)
    for item_id, item in items.items():
        if form not in source_forms(item):
            continue
        names = [item['name'], *(name for group in item.get('ifrs_synonyms', {}).values() for name in group)]
        for name in names:
            aliases[_label(name)].add(item_id)
    candidates = defaultdict(list)
    for page in pages:
        if page.method != 'native':
            continue
        lines = page.text.splitlines()
        for number, line in enumerate(lines, 1):
            columns = year_columns(lines, number)
            if len(columns) < 2:
                continue
            left = (3 * columns[0][1] - columns[1][1]) // 4
            if left <= 0 or len(line) <= left:
                continue
            # Не допускаем обрезанный токен на границе денежной колонки.
            if not line[left - 1:left + 1].strip():
                pass
            elif line[left - 1].isdigit() and line[left].isdigit():
                continue
            for first in range(number, max(0, number - 3), -1):
                preceding = lines[first - 1:number - 1]
                if any(re.search(r'\d', text) for text in preceding):
                    continue
                caption = ' '.join(text[:left].strip() for text in lines[first - 1:number])
                names = {_label(caption), _label(re.sub(r'\s+\(?\d+(?:\s*[,;]\s*\d+)*\)?\s*$', '', caption))}
                matched = set().union(*(aliases.get(name, set()) for name in names))
                if not matched:
                    continue
                proof = SimpleNamespace(start_line=number, end_line=number)
                cells = None
                for number_format in ('space_grouped_decimal', 'comma_grouped_dot_decimal'):
                    try:
                        cells = numeric_line(page, proof, [str(year) for year, _ in columns], number_format)
                        break
                    except ValueError:
                        continue
                if cells is None:
                    continue
                for item_id in matched:
                    for year, raw in cells.items():
                        state = ('dash' if raw in ('-', '—', '–') else 'blank' if not raw else 'numeric_candidate')
                        candidates[item_id, year].append({'source_state': state,
                            'evidence': {'page': page.number, 'start_line': first, 'end_line': number},
                            'ambiguous_definition': len(matched) != 1})
                break
    result = []
    for row in plan:
        found = candidates.get((row['item_id'], row['column_header']), [])
        unique = {tuple(proof['evidence'].values()): proof for proof in found}
        state = ('ambiguous' if len(unique) > 1 or any(p['ambiguous_definition'] for p in found) else
                 found[0]['source_state'] if found else 'unresolved')
        result.append({key: row[key] for key in ('item_id', 'period_start', 'period_end', 'column_header')} |
                      {'statement': form, 'source_state': state,
                       'evidence': [proof['evidence'] for proof in unique.values()]})
    return result


def omitted_numeric(coverage, facts):
    actual = {(fact.item_id, str(fact.start) if fact.start else None, str(fact.end)) for fact in facts}
    return [row for row in coverage if row['source_state'] == 'numeric_candidate' and
            (row['item_id'], row['period_start'], row['period_end']) not in actual]

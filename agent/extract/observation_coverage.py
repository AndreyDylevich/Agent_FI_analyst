"""Консервативный контроль пропусков первичных форм; финансовые факты не создаёт."""

import re
from collections import defaultdict
from types import SimpleNamespace

from agent.config import source_forms
from agent.extract.schemas import normalized_text, year_columns
from agent.extract.table_cells import numeric_line, numeric_cells
from agent.extract.table_dates import balance_header
from agent.extract.cash_observations import cash_stock_hints, cash_change_hints
from agent.extract import balance_sections

VERSION = 5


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


def source_coverage(pages, plan, items, *, form, pdf=None, version=VERSION):
    """Native-формы с явными годовыми колонками и подтверждённой привязкой строки.

    ОПУ использует точные подписи; ОДДС — границы разделов и смысл остатков/FX.
    Отсутствие совпадения не доказывает отсутствия статьи. Компоненты, повторные
    строки и разные определения с одинаковой подписью не разрешаются по равенству сумм.
    """
    if type(version) is not int or version not in (5,6):raise ValueError('Неизвестная версия контроля охвата')
    from agent.extract import income_attribution
    attribution=income_attribution.inventory(pdf) if version==6 and form=='income' and pdf else None
    if form == 'cash_flow':
        return _cash_coverage(pages, plan, items, pdf)
    if form not in ('income','balance'):
        return []
    target_numbers = {page.number for page in pages}
    scan_pages = pages
    if form=='balance' and pdf is not None:
        from agent.extract.pdf_text import find_sections
        primary = set(find_sections(pdf).groups['balance'])
        scan_pages = tuple(page for page in pdf.pages if page.number in primary)
    scope_complete = bool(scan_pages) and all(page.method=='native' for page in scan_pages)
    section_regions,section_issue = balance_sections.regions(scan_pages) if form=='balance' else ((),None)
    aliases = defaultdict(set)
    scoped_aliases = defaultdict(set)
    for item_id, item in items.items():
        if form not in source_forms(item):
            continue
        names = [item['name'], *(name for group in item.get('ifrs_synonyms', {}).values() for name in group)]
        for name in names:
            aliases[_label(name)].add(item_id)
        binding=item.get('balance_binding',{}) if form=='balance' else {}
        for name in binding.get('shared_names',[]):
            scoped_aliases[_label(name),binding['section']].add(item_id)
    candidates = defaultdict(list)
    header_issues = []
    dated_headers = defaultdict(set)
    uncertain_headers = defaultdict(set)
    for page in scan_pages:
        if page.method != 'native':
            continue
        lines = page.text.splitlines()
        for number, line in enumerate(lines, 1):
            if form=='balance':
                header = balance_header(lines,number)
                if header is None or header.issue:
                    if header and header.issue:
                        header_issues.append(header.issue)
                        uncertain_headers[page.number].add((header.first_line,header.issue))
                    continue
                dated_headers[page.number].add(header.first_line)
                columns = [(str(day),center) for day,center in header.columns]
            else:
                columns = [(str(year),center) for year,center in year_columns(lines, number)]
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
                income_region=None
                if attribution is not None:
                    income_region=income_attribution.region_at(attribution,page.number,first,number)
                    role=income_attribution.owner_role(caption)
                    matched.difference_update(income_attribution.ITEM_ROLES)
                    if income_region and income_region['kind']=='profit':
                        matched.update(k for k,r in income_attribution.ITEM_ROLES.items() if k in items and r==role)
                    if 'net_profit' in items and income_attribution.total_profit_caption(caption):matched.add('net_profit')
                region = balance_sections.at(section_regions,page.number,first,number) if form=='balance' else None
                if region:
                    matched.update(set().union(*(scoped_aliases.get((name,region.section),set()) for name in names)))
                    matched={item_id for item_id in matched if not items[item_id].get('balance_binding') or
                             items[item_id]['balance_binding']['section']==region.section}
                    matched={item_id for item_id in matched if not (names & {
                        _label(value) for value in items[item_id].get('balance_binding',{}).get('shared_names',[])}) or
                        not balance_sections.component_conflict(region,scan_pages,items[item_id]['balance_binding'])}
                elif form=='balance':
                    matched={item_id for item_id in matched if not names & {
                        _label(value) for value in items[item_id].get('balance_binding',{}).get('shared_names',[])}}
                if not matched:
                    continue
                proof = SimpleNamespace(start_line=number, end_line=number)
                cells = None
                for number_format in ('space_grouped_decimal', 'comma_grouped_dot_decimal'):
                    try:
                        cells = numeric_cells(page, proof, columns, number_format)
                        break
                    except ValueError:
                        continue
                if cells is None:
                    continue
                for item_id in matched:
                    for column, raw in cells.items():
                        state = ('dash' if raw in ('-', '—', '–') else 'blank' if not raw else 'numeric_candidate')
                        source = {'source_state': state,
                            'evidence': {'page': page.number, 'start_line': first, 'end_line': number},
                            'ambiguous_definition': len(matched) != 1}
                        if income_region and item_id in income_attribution.ITEM_ROLES:
                            source['income_attribution_region']=income_region
                        if version==6 and form=='income':source['source_original_name']=caption
                        if form=='balance':
                            if region and items[item_id].get('balance_binding'):
                                source.update(region.metadata())
                            index = next(i for i,(day,_) in enumerate(columns) if day==column)
                            start = max(0,(columns[index-1][1]+columns[index][1])//4 if index else left)
                            end = (columns[index][1]+columns[index+1][1])//4 if index+1<len(columns) else len(line)
                            source['column_date'] = column
                            source['column_qualifiers'] = [{'text':text,'page':page.number,'line':line_number}
                                for day,text,line_number in header.qualifiers if str(day)==column]
                            source['header_evidence'] = {'page':page.number,'start_line':header.first_line,'end_line':header.last_line}
                            source['column_context'] = {'page':page.number,'line':number,'column_date':column,
                                'column_qualifiers':source['column_qualifiers'],'header_evidence':source['header_evidence'],
                                **(region.metadata() if region and items[item_id].get('balance_binding') else {}),
                                'text':line[:start]+' <SELECTED_COLUMN> '+line[start:end]+' </SELECTED_COLUMN> '+line[end:]}
                        candidates[item_id, column].append(source)
                break
    result = []
    date_scope_complete = (form!='balance' or all(dated_headers[page.number] and not any(
        line>=min(dated_headers[page.number]) for line,_ in uncertain_headers[page.number]) for page in scan_pages))
    for row in plan:
        found = candidates.get((row['item_id'], row['period_end'] if form=='balance' else row['column_header']), [])
        unique = {tuple(proof['evidence'].values()): proof for proof in found}
        state = ('ambiguous' if len(unique) > 1 or any(p['ambiguous_definition'] for p in found) else
                 found[0]['source_state'] if found else 'unresolved')
        record = {key: row[key] for key in ('item_id', 'period_start', 'period_end', 'column_header')} | {
                  'statement': form, 'source_state': state,'evidence': [proof['evidence'] for proof in unique.values()]}
        if form=='balance':
            record['binding_kind']='balance_exact_date'
            if not scope_complete:
                record.update(source_state='unresolved',evidence=[],binding_issue='Полный набор страниц баланса не подтверждён native-текстом')
            elif not date_scope_complete:
                record.update(source_state='unresolved',evidence=[],binding_issue='Не все заголовки дат первичного баланса однозначно подтверждены')
            elif any(proof['evidence']['page'] not in target_numbers for proof in found):
                record.update(source_state='unresolved',binding_issue='Связанная строка находится вне текущего пакета страниц')
            elif state in ('numeric_candidate','dash','blank'):
                record['column_date']=found[0]['column_date']
                record['column_context']=found[0]['column_context']
                record['column_qualifiers']=found[0]['column_qualifiers']
                record['header_evidence']=found[0]['header_evidence']
                if found[0].get('balance_section'):
                    for key in ('balance_section','section_evidence','section_bounds'):record[key]=found[0][key]
            elif not found:
                record['binding_issue']='Не найдена однозначная строка с колонкой на требуемую полную дату'
                if items[row['item_id']].get('balance_binding') and section_issue:
                    record['binding_issue']+=': '+section_issue
        if form=='income' and version==6 and state=='numeric_candidate' and len(unique)==1 and found[0].get('income_attribution_region'):
            record['income_attribution_region']=found[0]['income_attribution_region']
        if form=='income' and version==6 and state=='numeric_candidate' and len(unique)==1:
            record['source_original_name']=found[0]['source_original_name']
        result.append(record)
    return result


def omitted_numeric(coverage, facts):
    actual = {(fact.item_id, str(fact.start) if fact.start else None, str(fact.end)) for fact in facts}
    return [row for row in coverage if row['source_state'] == 'numeric_candidate' and
            (row['item_id'], row['period_start'], row['period_end']) not in actual]

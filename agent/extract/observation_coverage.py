"""Консервативный контроль пропусков ОПУ по общему словарю; финансовые факты не создаёт."""

import re
from collections import defaultdict
from types import SimpleNamespace

from agent.config import source_forms
from agent.extract.schemas import normalized_text, year_columns
from agent.extract.table_cells import numeric_line

VERSION = 1


def _label(text):
    return normalized_text(text).casefold().strip(' .:;')


def source_coverage(pages, plan, items, *, form):
    """Только точные подписи, native-текст и явные годовые колонки первичной ОПУ.

    Отсутствие совпадения не доказывает отсутствия статьи. Компоненты, повторные
    строки и разные определения с одинаковой подписью не разрешаются по равенству сумм.
    """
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
        result.append({key: row[key] for key in ('item_id', 'period_start', 'period_end')} |
                      {'statement': form, 'source_state': state,
                       'evidence': [proof['evidence'] for proof in unique.values()]})
    return result


def omitted_numeric(coverage, facts):
    actual = {(fact.item_id, str(fact.start) if fact.start else None, str(fact.end)) for fact in facts}
    return [row for row in coverage if row['source_state'] == 'numeric_candidate' and
            (row['item_id'], row['period_start'], row['period_end']) not in actual]

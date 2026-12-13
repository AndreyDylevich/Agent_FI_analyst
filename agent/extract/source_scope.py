"""Presentation boundaries, without extracting amounts or asserting IFRS compliance.

Version 1 excludes explicitly separate supplements from the primary presentation.
It is opt-in: old extraction protocols and page locators keep their contracts.
"""

import hashlib
import json
import re
from dataclasses import asdict, replace

from agent.extract.pdf_text import PDFText

VERSION = 1
PROMPT_VERSION = 53
INSTRUCTION = '''
source_presentation_scope задаёт разрешённые диапазоны основного комплекта.
Дополнительные комплекты и неразрешённые области скрыты. Не используй их числа,
заголовки, единицы или контекст вместо основного комплекта. Это ограничение области
источника, а не утверждение о соответствии всего основного комплекта МСФО.
'''

_SUPPLEMENT = re.compile(
    r'^(?:дополнительн(?:ая|ые|ое)\s+(?:финансов\w+\s+)?(?:информация|отчетность|сведения)|'
    r'(?:supplementary|supplemental|additional)\s+(?:financial\s+)?(?:information|statements|disclosures))\b', re.I)
_NOT_IFRS = re.compile(
    r'(?:не\s+явля\w*\s+отчетност\w*\s+по\s+мсфо|'
    r'(?:not|does\s+not)\s+(?:constitute\s+|represent\s+)?(?:an?\s+)?(?:ifrs\s+(?:financial\s+)?statements?|'
    r'(?:financial\s+)?statements?\s+(?:under|in\s+accordance\s+with)\s+ifrs))', re.I)


def _digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def inventory(pdf: PDFText, *, version: int = VERSION) -> dict:
    """Partition physical lines. A new form title does not end a supplement.

    After an unreadable page the presentation is unresolved, since a boundary may
    have been hidden there. A subsequent explicit supplement remains excludable.
    Returning to a primary presentation is deliberately unsupported in v1.
    """
    if type(version) is not int or version != VERSION:
        raise ValueError('Неизвестная версия области источника')
    regions, scopes, page_lines = [], [{'id': 'primary', 'kind': 'primary', 'anchors': []}], []
    active = scopes[0]
    for page in pdf.pages:
        lines = page.text.splitlines()
        normalized=' '.join(page.text.lower().replace('ё','е').split())
        contents=bool(re.search(r'содержание|table of contents|^contents\b',normalized[:350]))
        notes_header=bool(re.search(r'примечания\s+к|notes\s+to',normalized[:350]))
        page_lines.append({'page': page.number, 'lines': len(lines), 'method': page.method})
        if page.method == 'unreadable':
            active = {'id': f'unresolved_{page.number}', 'kind': 'unresolved', 'anchors': []}
            scopes.append(active)
        start = 1
        for n, line in enumerate(lines, 1):
            title = ' '.join(line.lower().replace('ё', 'е').split())
            # Standalone headings only: numbered note titles and narrative are
            # not evidence that the whole remaining document is a supplement.
            if (contents or len(title) > 220 or not _SUPPLEMENT.search(title)
                    or not line.lstrip()[0].isupper()
                    or re.search(r'на\s+страниц|on\s+pages?',title)
                    or re.search(r'раскрыт|представлен|приведен|(?:is|are)\s+(?:provided|presented|disclosed)|set\s+out',title)
                    or notes_header and active['id']=='primary' and not _NOT_IFRS.search(normalized)):
                continue
            if n > start:
                regions.append({'page': page.number, 'start_line': start, 'end_line': n-1, 'scope': active['id']})
            anchor = {'page': page.number, 'start_line': n, 'end_line': n, 'quote': line}
            if not active['kind'].startswith('supplementary'):
                active = {'id': f'supplementary_{page.number}_{n}', 'kind': 'supplementary_unclassified', 'anchors': []}
                scopes.append(active)
            active['anchors'].append(anchor)
            start = n
        if lines:
            regions.append({'page': page.number, 'start_line': start, 'end_line': len(lines), 'scope': active['id']})
        # A negation proves a basis only for the already separated presentation.
        # In particular, "unaudited" alone never means non-IFRS.
        if active['kind'].startswith('supplementary'):
            tail = '\n'.join(lines[start-1:])
            if _NOT_IFRS.search(' '.join(tail.lower().replace('ё', 'е').split())):
                active['kind'] = 'supplementary_non_ifrs'
                active['anchors'].append({'page': page.number, 'start_line': start, 'end_line': len(lines), 'quote': tail})
    data = {'version': version, 'pdf_sha256': pdf.sha256,
            'source_text_sha256': _digest([asdict(p) for p in pdf.pages]), 'page_lines': page_lines,
            'scopes': scopes, 'regions': regions}
    return {**data, 'sha256': _digest(data)}


def primary_regions(scope: dict) -> list[dict]:
    return [r for r in scope['regions'] if r['scope'] == 'primary']


def primary_view(pdf: PDFText, scope: dict) -> PDFText:
    """Ephemeral masking; raw snapshots and physical line numbers stay intact."""
    pages = []
    for page in pdf.pages:
        keep = {n for r in primary_regions(scope) if r['page'] == page.number
                for n in range(r['start_line'], r['end_line']+1)}
        def masked(text):
            lines=text.splitlines()
            if all(n in keep for n in range(1,len(lines)+1)):return text
            result='\n'.join(line if n in keep else '' for n,line in enumerate(lines,1))
            return result+'\n' if lines and (not lines[-1] or len(lines) not in keep or text.endswith('\n')) else result
        pages.append(replace(page, text=masked(page.text),
                             layout_text=masked(page.layout_text) if page.layout_text is not None else None))
    return replace(pdf, pages=tuple(pages))


def verify_proof(proof: dict, scope: dict) -> None:
    first, last = proof.get('start_line'), proof.get('end_line')
    if (type(proof.get('page')) is not int or type(first) is not int or type(last) is not int
            or not any(r['page'] == proof['page'] and r['start_line'] <= first <= last <= r['end_line']
                       for r in primary_regions(scope))):
        raise ValueError('Цитата находится вне разрешённой области основного комплекта')


def verify_payload(data: dict, scope: dict) -> None:
    """Check every context/value/unit citation, including nested citations."""
    def walk(value):
        if isinstance(value, dict):
            if 'page' in value and any(k in value for k in ('quote', 'start_line', 'end_line')):
                verify_proof(value, scope)
            for child in value.values():
                walk(child)
        elif isinstance(value, (tuple, list)):
            for child in value:
                walk(child)
    walk(data)


def verify_facts(facts, scope: dict) -> None:
    for fact in facts:
        verify_proof(asdict(fact.evidence), scope)
        verify_proof(asdict(fact.unit_evidence), scope)


def verify_saved_run(run: dict, pdf: PDFText | None = None) -> dict | None:
    """Saved-envelope guard; with PDF also recomputes all boundaries and text hash."""
    scope = run.get('text_processing', {}).get('source_presentation_scope')
    marked = run.get('prompt_version') == PROMPT_VERSION or any(
        b.get('source_scope_version') is not None or b.get('prompt_version') == PROMPT_VERSION
        for b in run.get('batches', ()))
    if scope is None:
        if marked:
            raise ValueError('Нет сохранённой области источника нового протокола')
        return None
    if type(scope.get('version')) is not int or scope['version'] != VERSION:
        raise ValueError('Неизвестная версия области источника')
    if 'prompt_version' in run and run['prompt_version'] != PROMPT_VERSION:
        raise ValueError('Версия запроса не соответствует области источника')
    if (scope.get('pdf_sha256') != run['pdf_sha256']
            or scope.get('sha256') != _digest({k: v for k, v in scope.items() if k != 'sha256'})):
        raise ValueError('Область источника не соответствует протоколу/контрольной сумме')
    # Validate a complete, nonoverlapping physical-line partition without PDF.
    ids = {s['id'] for s in scope['scopes']}
    if len(ids) != len(scope['scopes']) or 'primary' not in ids:
        raise ValueError('Некорректные области источника')
    seen_pages = set()
    for page in scope['page_lines']:
        number = page['page']
        if type(number) is not int or number in seen_pages or type(page['lines']) is not int or page['lines'] < 0:
            raise ValueError('Некорректные страницы области источника')
        seen_pages.add(number)
        cursor = 1
        for r in (r for r in scope['regions'] if r['page'] == number):
            if (r['scope'] not in ids or type(r['start_line']) is not int or type(r['end_line']) is not int
                    or r['start_line'] != cursor or not cursor <= r['end_line'] <= page['lines']):
                raise ValueError('Неполная/перекрывающаяся область источника')
            cursor = r['end_line']+1
        if cursor != page['lines']+1:
            raise ValueError('Неполная область источника')
    if any(r['page'] not in seen_pages for r in scope['regions']):
        raise ValueError('Неизвестная страница области источника')
    for batch in run.get('batches', ()):
        if (batch.get('source_scope_version') != VERSION or batch.get('source_scope_sha256') != scope['sha256']
                or batch.get('prompt_version') != PROMPT_VERSION):
            raise ValueError('Пакет не связан с областью источника')
    verify_payload({'facts': run.get('facts', ()), 'contexts': run.get('contexts', ())}, scope)
    if pdf is not None and inventory(pdf) != scope:
        raise ValueError('Область источника не соответствует исходному тексту PDF')
    return scope

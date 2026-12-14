"""Exact raw-token addresses behind OCR layout regions; no text repair or financial admission.

Coordinates are zero-based, half-open character offsets in the saved TSV layout,
not pixel coordinates. Raw offsets always refer to the unmodified OCR line.
"""
import hashlib
import re

from agent.extract.rollforward_ocr import column_page


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _lines(page, number):
    if page.method != 'ocr':
        raise ValueError('An original OCR page is required')
    geometry = column_page(page)
    if '\t' in geometry.text or '\r' in geometry.text:
        raise ValueError('OCR layout coordinates require spaces and physical newlines')
    raw, layout = page.text.splitlines(), geometry.text.splitlines()
    if type(number) is not int or not 1 <= number <= len(raw):
        raise ValueError('Invalid physical OCR line')
    return raw[number-1], layout[number-1]


def region(page, number, left, right=None):
    """Bind complete raw groups to a layout slot, rejecting cuts through words or amounts.

    Two or more raw spaces separate groups. A region may contain several whole
    groups, but must never split one (including space-grouped monetary tokens).
    No source tokens or interpreted monetary values are stored in the proof.
    """
    raw, layout = _lines(page, number)
    if (type(left) is not int or left < 0 or
            (right is not None and (type(right) is not int or right <= left))):
        raise ValueError('Invalid OCR layout region')
    stop = len(layout) if right is None else right
    raw_tokens = list(re.finditer(r'\S+', raw))
    layout_tokens = list(re.finditer(r'\S+', layout))
    if any(m.start() < edge < m.end() for m in layout_tokens for edge in (left, stop)):
        raise ValueError('OCR region cuts a source token')
    selected = [i for i, m in enumerate(layout_tokens) if left <= m.start() and m.end() <= stop]
    for group in re.finditer(r'\S.*?(?=\s{2,}|$)', raw):
        indices = {i for i, m in enumerate(raw_tokens) if group.start() <= m.start() < group.end()}
        overlap = indices.intersection(selected)
        if overlap and overlap != indices:
            raise ValueError('OCR region splits a raw source group')
    start = raw_tokens[selected[0]].start() if selected else None
    end = raw_tokens[selected[-1]].end() if selected else None
    return {'version': 1, 'page': page.number, 'line': number,
            'layout_left': left, 'layout_right': right,
            'raw_start': start, 'raw_end': end, 'token_indices': selected,
            'source_line_sha256': _sha(raw), 'layout_line_sha256': _sha(layout),
            'raw_page_sha256': _sha(page.text), 'layout_page_sha256': _sha(page.layout_text),
            'source_text_changed': False, 'financial_admission': False}


def source_text(page, proof):
    """Revalidate the complete address before returning its literal raw substring."""
    if proof != region(page, proof['line'], proof['layout_left'], proof['layout_right']):
        raise ValueError('OCR cell address differs from the original page')
    raw, _ = _lines(page, proof['line'])
    return '' if proof['raw_start'] is None else raw[proof['raw_start']:proof['raw_end']]


def anchor_columns(page, number, caption_end):
    """Calibrate slots from separated raw groups in one explicit dated balance row.

    The caller validates the complete literal caption. All anchor cells must have
    valid monetary spelling or a dash. Values and equality never choose slots.
    """
    from agent.extract.schemas import parse_amount
    raw, layout = _lines(page, number)
    if type(caption_end) is not int or not 0 < caption_end < len(raw):
        raise ValueError('Invalid original caption boundary')
    raw_tokens = list(re.finditer(r'\S+', raw))
    layout_tokens = list(re.finditer(r'\S+', layout))
    if any(m.start() < caption_end < m.end() for m in raw_tokens):
        raise ValueError('Caption boundary cuts a source token')
    groups = list(re.finditer(r'\S.*?(?=\s{2,}|$)', raw[caption_end:]))
    if not 2 <= len(groups) <= 32:
        raise ValueError('Separated OCR anchor columns are unresolved')
    boxes = []
    for group in groups:
        token = group[0]
        if token not in ('-', '—', '–'):
            parse_amount(token, 'comma_grouped_dot_decimal' if ',' in token else 'space_grouped_decimal')
        indices = [i for i, m in enumerate(raw_tokens)
                   if caption_end+group.start() <= m.start() < caption_end+group.end()]
        boxes.append((layout_tokens[indices[0]].start(), layout_tokens[indices[-1]].end()))
    caption = [i for i, m in enumerate(raw_tokens) if m.end() <= caption_end]
    if not caption:
        raise ValueError('An explicit OCR anchor caption is required')
    edges = [(layout_tokens[caption[-1]].end()+boxes[0][0])//2]
    edges.extend((a[1]+b[0])//2 for a, b in zip(boxes, boxes[1:]))
    columns = [{'id': str(i), 'left': edges[i],
                'right': edges[i+1] if i+1 < len(edges) else None}
               for i in range(len(boxes))]
    for column in columns:
        region(page, number, column['left'], column['right'])
    return columns

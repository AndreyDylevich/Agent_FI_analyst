"""Literal calendar components and horizontal digit gaps, never monetary values or date inference."""
import hashlib
import re
from datetime import date

_MONTHS={name:n for n,names in enumerate((('января','january'),('февраля','february'),
    ('марта','march'),('апреля','april'),('мая','may'),('июня','june'),('июля','july'),
    ('августа','august'),('сентября','september'),('октября','october'),
    ('ноября','november'),('декабря','december')),1) for name in names}
_GAP=r'[ \t\u00a0\u202f]*'
_PREFIX=r'(?:(?:сальдо|остаток|balance)(?:\s+(?:на|at|as at|as of))?|на|at|as at|as of)\s+'
_PATTERN=re.compile(r'^(?:'+_PREFIX+r')?(?P<day>\d(?:'+_GAP+r'\d)?)\s+'
    r'(?P<month>'+'|'.join(_MONTHS)+r')\s+(?P<year>2'+_GAP+r'0'+_GAP+r'\d'+_GAP+r'\d)'
    r'(?:\s*г(?:ода|од|\.)?)?$',re.I)


def proof(caption):
    """One complete caption on one physical line; no nearest year, digit repair or concatenated columns."""
    if not isinstance(caption,str) or '\n' in caption or '\r' in caption:return None
    match=_PATTERN.fullmatch(caption)
    if match is None:return None
    strip=lambda s:re.sub(r'[ \t\u00a0\u202f]','',s)
    try:day=date(int(strip(match['year'])),_MONTHS[match['month'].lower()],int(strip(match['day'])))
    except ValueError:return None
    return {'version':1,'literal_date':str(day),'source_caption_sha256':hashlib.sha256(caption.encode()).hexdigest(),
        'digit_fragments_present':any(strip(match[k])!=match[k] for k in ('day','year')),
        'components':{k:{'raw':match[k],'start_char':match.start(k)+1,'end_char':match.end(k)}
                      for k in ('day','month','year')},'source_text_changed':False}


def ocr_diagnostics(page):
    """Inspect raw OCR/TSV line identity only. This does not certify owner cells or financial facts."""
    from agent.extract.rollforward_ocr import column_page
    result={'page':page.number,'method':page.method,'exact_line_geometry':False,
            'monetary_binding_approved':False,'source_text_changed':False,'issues':[]}
    try:geometry=column_page(page)
    except ValueError as error:
        result['issues'].append(str(error));return result
    if page.method!='ocr':
        result['issues'].append('An original OCR page is required');return result
    result.update(exact_line_geometry=True,raw_text_sha256=hashlib.sha256(page.text.encode()).hexdigest(),
                  layout_text_sha256=hashlib.sha256(geometry.text.encode()).hexdigest(),physical_lines=len(page.text.splitlines()))
    result['issues'].append('Owner header/cell geometry and raw monetary tokens require a separate binding contract')
    return result

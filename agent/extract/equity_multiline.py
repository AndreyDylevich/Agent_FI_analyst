"""Literal native caption spans and their sole monetary row; no amount parsing or selection."""
import hashlib

VERSION=1


def binding(snapshot,table,node,column):
    """Return source metadata only for an unambiguous native caption-only prefix."""
    ref=node['evidence'];first,last=ref['start_line'],ref['end_line']
    page=next(p for p in snapshot['pages'] if p['number']==ref['page'])
    if page['method']!='native' or not 1<last-first+1<=20:return None
    lines=page['text'].splitlines()[first-1:last];left=table['columns'][0]['left']
    if len(lines)!=last-first+1 or any(line[left:].strip() for line in lines[:-1]) or not lines[-1][left:].strip():return None
    parts=[{'line':first+i,'raw_caption':line[:left].strip()} for i,line in enumerate(lines) if line.strip()]
    hashes=[hashlib.sha256(line.encode()).hexdigest() for line in lines]
    if (parts!=node['caption_parts'] or hashes!=node['source_line_sha256']
            or not any(p['raw_caption'] for p in parts)):return None
    quote='\n'.join(lines)
    return {'multiline_binding_version':VERSION,'source_original_name':' '.join(p['raw_caption'] for p in parts if p['raw_caption']),
        'caption_parts':parts,'caption_column_right':left,'amount_evidence':{'page':ref['page'],'start_line':last,'end_line':last},
        'source_line_sha256':hashes[-1],'source_span_line_sha256':hashes,'source_span_sha256':hashlib.sha256(quote.encode()).hexdigest()}


def verify_quote(proof,bound):
    """Validate the entire unchanged quote before selecting the last physical row for a guard."""
    if (type(bound.get('multiline_binding_version')) is not int or bound['multiline_binding_version']!=VERSION
            or bound.get('equity_composition_version')!=4 or 'ocr_cell' in bound):
        raise ValueError('Native multiline evidence requires its explicit composition v4 binding')
    lines=proof.quote.splitlines();count=proof.end_line-proof.start_line+1
    if not 1<count<=20 or len(lines)!=count:raise ValueError('Complete physical multiline source span required')
    if (hashlib.sha256(proof.quote.encode()).hexdigest()!=bound['source_span_sha256']
            or [hashlib.sha256(line.encode()).hexdigest() for line in lines]!=bound['source_span_line_sha256']):
        raise ValueError('Multiline source quote or physical line hashes differ')
    left=bound['caption_column_right']
    if type(left) is not int or left<1:raise ValueError('Literal caption column interval required')
    parts=[{'line':proof.start_line+i,'raw_caption':line[:left].strip()} for i,line in enumerate(lines) if line.strip()]
    if (type(left) is not int or left<1 or parts!=bound['caption_parts']
            or ' '.join(p['raw_caption'] for p in parts if p['raw_caption'])!=bound['source_original_name']
            or any(line[left:].strip() for line in lines[:-1]) or not lines[-1][left:].strip()):
        raise ValueError('Multiline caption parts or unique monetary row differ')
    if bound['amount_evidence']!={'page':proof.page,'start_line':proof.end_line,'end_line':proof.end_line}:
        raise ValueError('Multiline amount must retain its exact final physical row')
    return lines[-1]

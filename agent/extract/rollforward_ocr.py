"""Переносимый исходный OCR-текст: не исправляет цифры и не даёт финансового допуска."""
import hashlib,json
from dataclasses import asdict,replace
from pathlib import Path
from agent.extract.pdf_text import PDFText,Page

MAX_BYTES=5_000_000

def serialize(pdf):
    return json.dumps(asdict(pdf),ensure_ascii=False,sort_keys=True,separators=(',',':'))

def descriptor(pdf):
    validate(pdf)
    return {'version':1,'sha256':hashlib.sha256(serialize(pdf).encode()).hexdigest(),
        'ocr_pages':[p.number for p in pdf.pages if p.method=='ocr'],'raw_ocr_only':True}

def validate(pdf):
    ocr=pdf.processing.get('ocr',{})
    if (pdf.processing.get('ocr_requested') is not True or ocr.get('version') not in (4,5)
        or ocr.get('dpi') not in (320,400) or ocr.get('languages')!='rus+eng' or ocr.get('psm')!=6
        or any(k in pdf.processing for k in ('visual_ocr_punctuation','source_assembly'))):
        raise ValueError('Нужен исходный OCR с метаданными, без правок/сборки страниц')
    if not 1<=len(pdf.pages)<=200 or [p.number for p in pdf.pages]!=list(range(1,len(pdf.pages)+1)):
        raise ValueError('Состав физических страниц OCR изменён')
    if not any(p.method=='ocr' for p in pdf.pages):raise ValueError('В снимке нет OCR-страниц')
    for p in pdf.pages:
        if p.method not in ('native','ocr','unreadable') or not isinstance(p.text,str):raise ValueError('Неизвестный способ распознавания страницы')
        if p.method=='ocr' and len(''.join(p.text.split()))<30:raise ValueError('Пустая OCR-страница')
        if p.layout_text is not None:
            if not isinstance(p.layout_text,str) or [' '.join(s.split()) for s in p.layout_text.splitlines()]!=[' '.join(s.split()) for s in p.text.splitlines()]:
                raise ValueError('Геометрия OCR изменяет исходные строки/слова/числа')
    if len(serialize(pdf).encode())>MAX_BYTES:raise ValueError('Снимок OCR превышает лимит')

def decode(content):
    if not isinstance(content,str) or len(content.encode())>MAX_BYTES:raise ValueError('Недопустимый размер OCR')
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('Повтор ключа OCR')
            result[key]=value
        return result
    data=json.loads(content,object_pairs_hook=unique)
    if set(data)!={'sha256','pages','warnings','processing'}:raise ValueError('Неизвестные поля снимка OCR')
    pdf=PDFText(data['sha256'],tuple(Page(**p) for p in data['pages']),tuple(data['warnings']),data['processing'])
    validate(pdf);return pdf

def restore(original,content,expected=None):
    saved=decode(content)
    if saved.sha256!=original.sha256 or len(saved.pages)!=len(original.pages):raise ValueError('OCR относится к другому PDF/числу страниц')
    if expected is not None and descriptor(saved)!=expected:raise ValueError('Привязка исходного OCR-текста изменилась')
    if any(p.method=='ocr' for p in original.pages):
        if serialize(saved)!=serialize(original):raise ValueError('Передан другой снимок OCR')
    else:
        for base,p in zip(original.pages,saved.pages,strict=True):
            if base.method=='native' and p!=base:raise ValueError('OCR меняет нативную страницу оригинала')
            if base.method!='native' and p.method=='native':raise ValueError('Скан не становится нативным текстом')
    return saved

def from_file(original,path):
    path=Path(path)
    if path.stat().st_size>MAX_BYTES:raise ValueError('Слишком большой файл OCR')
    return restore(original,path.read_text())

def column_page(page):
    """Те же строки и токены в исходных TSV-координатах; цитаты берутся из raw text."""
    if page.method!='ocr':return page
    if page.layout_text is None:raise ValueError('OCR-таблица требует точной привязки геометрии строк')
    if [' '.join(s.split()) for s in page.layout_text.splitlines()]!=[' '.join(s.split()) for s in page.text.splitlines()]:
        raise ValueError('Геометрия OCR не соответствует исходным строкам')
    return replace(page,text=page.layout_text)

def from_archive(original,folder):
    paths=[p for p in Path(folder).rglob('ocr_original_pages.json') if p.stat().st_size<=MAX_BYTES
           and json.loads(p.read_text()).get('sha256')==original.sha256]
    if len(paths)!=1:raise ValueError('Нужен единственный исходный OCR-снимок закреплённого PDF')
    return from_file(original,paths[0])

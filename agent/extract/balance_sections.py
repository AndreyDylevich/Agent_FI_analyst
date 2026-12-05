"""Границы разделов native-баланса; не выбирает и не суммирует денежные значения."""

import re
from dataclasses import dataclass

from agent.extract.pdf_text import PDFText, find_sections


def label(text):
    return ' '.join(text.split()).casefold().strip(' .:;')


HEADINGS = {
    'non_current_liabilities': {'долгосрочные обязательства', 'non-current liabilities', 'non current liabilities'},
    'current_liabilities': {'краткосрочные обязательства', 'current liabilities'},
    'non_current_assets': {'внеоборотные активы', 'non-current assets', 'non current assets'},
    'current_assets': {'оборотные активы', 'краткосрочные активы', 'current assets'},
    'other': {'активы', 'assets', 'капитал', 'equity', 'капитал и обязательства', 'equity and liabilities'},
}
_TOTAL = re.compile(r'^\s*(?:итого\s+(?:(?:долго|кратко)срочные\s+обязательства|капитал\s+и\s+обязательства)|'
                    r'total\s+(?:(?:non[- ]current|current)\s+liabilities|equity\s+and\s+liabilities))(?=\s{2,}|\s*[:.]?\s*$)',re.I)


@dataclass(frozen=True)
class Region:
    section: str
    page: int
    header_first: int
    header_last: int
    first: int
    last: int

    def metadata(self):
        return {'balance_section': self.section, 'section_evidence': {
            'page': self.page, 'start_line': self.header_first, 'end_line': self.header_last},
            'section_bounds': {'page': self.page, 'start_line': self.first, 'end_line': self.last}}


def primary_pages(pages):
    pdf = PDFText('', tuple(pages))
    numbers = set(find_sections(pdf).groups['balance'])
    return tuple(page for page in pdf.pages if page.number in numbers)


def regions(pages):
    """Только закрытые на той же странице разделы; повторные формы/OCR не разрешаются."""
    if not pages or any(page.method != 'native' for page in pages):
        return (), 'Полный набор страниц баланса не подтверждён native-текстом'
    starts = {key: [] for key in ('non_current_liabilities', 'current_liabilities')}
    result = []
    for page in pages:
        lines = page.text.splitlines()
        anchors = []
        skip = 0
        for number,line in enumerate(lines,1):
            if number <= skip:continue
            heading = None
            last = number
            for count in (2,1):
                chunk=lines[number-1:number-1+count]
                if len(chunk)!=count or any(not text.strip() for text in chunk):continue
                text = label(' '.join(chunk))
                matched = [key for key,names in HEADINGS.items() if text in names]
                if matched:
                    heading = matched[0];last = number+count-1;break
            if heading is not None:
                anchors.append((number,last,heading));skip=last
                if heading in starts:starts[heading].append((page.number,number))
            elif _TOTAL.match(line):
                anchors.append((number,number,'end'))
            elif line.strip() and not re.search(r'\d',line) and (line.strip().isupper() or line.rstrip().endswith(':')):
                anchors.append((number,number,'unknown'))
        for index,(first,last,section) in enumerate(anchors):
            if section not in starts or index+1 == len(anchors):continue
            boundary = anchors[index+1]
            if boundary[2] == 'unknown':continue
            result.append(Region(section,page.number,first,last,last+1,boundary[0]-1))
    if any(len(found)!=1 for found in starts.values()):
        return (), 'Разделы долгосрочных/краткосрочных обязательств отсутствуют или повторяются'
    return tuple(result), None


def at(regions, page, first, last, *, include_header=False):
    found = [region for region in regions if region.page==page and
             (region.header_first if include_header else region.first)<=first<=last<=region.last]
    return found[0] if len(found)==1 else None


def component_conflict(region, pages, binding):
    """Отдельные облигации не позволяют подменить общий долг строкой только кредитов."""
    page = next(page for page in pages if page.number==region.page)
    for text in page.text.splitlines()[region.first-1:region.last]:
        for name in binding.get('separate_components', []):
            if re.match(r'^\s*'+re.escape(name)+r'(?=\s{2,}|\s+\d)',text,re.I):return True
    return False


def check_section(pages, proof, item, name):
    binding = item.get('balance_binding', {})
    if not binding or proof.start_line is None:return None
    primary = primary_pages(pages)
    spans,issue = regions(primary)
    if issue:return None  # Неподдержанные старые макеты сохраняют прежнюю проверку.
    region = at(spans,proof.page,proof.start_line,proof.end_line,include_header=True)
    if region is None or region.section != binding['section']:
        raise ValueError(f"Раздел баланса не подтверждает {binding['section']}; нельзя подменять долгосрочную часть краткосрочной")
    if label(name) in {label(value) for value in binding.get('shared_names',[])} and component_conflict(region,primary,binding):
        raise ValueError('В разделе отдельно раскрыты компоненты долга; строка кредитов не подтверждает полный долг')
    return region.metadata()

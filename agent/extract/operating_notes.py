"""Проверяет определение строки операционного примечания; не вычисляет финансовые факты."""

import re

from agent.extract.schemas import normalized_text,year_columns
from agent.extract.table_cells import numeric_line


def verify(fact,page,spans,item):
    from agent.extract.note_scope import header_end
    match=item.get('source_match',{})
    depreciation=match.get('operating_depreciation_reconciliation')
    impairment=match.get('signed_operating_income_expense')
    if not (depreciation or impairment):return
    if page.method!='native':raise ValueError('Операционное определение примечания требует подтверждённой native-таблицы')
    proof=fact.evidence;lines=page.text.splitlines()
    columns=year_columns(lines,proof.start_line)
    if len(columns)!=2:raise ValueError('Для операционного примечания нужны две однозначные годовые колонки')
    numeric_line(page,proof,[str(year) for year,_ in columns],fact.number_format)
    context=normalized_text(' '.join([*lines[:header_end(page)],
        *(line for span in spans for line in lines[span.start_line-1:span.end_line])]))
    name=normalized_text(fact.original_name).casefold()
    if depreciation:
        full=(bool(re.search(r'основн|property|\bppe\b',name)) and bool(re.search(r'нематериаль|intangible',name))
              and bool(re.search(r'прав[а-я]*\s+пользован|right.{0,8}of.{0,8}use|\brou\b',name)))
        generic=name in ('амортизация','амортизационные расходы','износ и амортизация',
                         'depreciation and amortisation','depreciation and amortization','d&a')
        # Определение должно относиться к ближайшей таблице, а не к прежней сверке в том же примечании.
        headers=[index for index,line in enumerate(lines[:proof.start_line-1])
                 if re.fullmatch(r'\s*(?:20\d{2}\s+){1,3}20\d{2}\s*',line)]
        end=headers[-1] if headers else 0
        while end and not lines[end-1].strip():end-=1
        first=end
        while first and end-first<12 and lines[first-1].strip():
            if first>header_end(page) and not any(span.start_line<=first<=span.end_line for span in spans):break
            first-=1
        introduction=normalized_text(' '.join(lines[first:end]))
        group=re.search(r'консолидированн.{0,40}операционн.{0,30}прибыл|consolidated.{0,40}operating\s+(?:profit|income)',introduction,re.I)
        nearby=normalized_text(' '.join(lines[max(0,proof.start_line-7):proof.end_line+6]))
        operating=re.search(r'операционн.{0,20}прибыл|operating\s+(?:profit|income)',nearby,re.I)
        if not (full or generic) or not group or not operating:
            raise ValueError('Нужен полный итог амортизации в сверке консолидированной операционной прибыли; компонент или отдельный сегмент не подходит')
    if impairment:
        convention=re.search(r'операционн.{0,35}доходы\s*/\s*\(расходы\)|operating\s+income\s*/\s*\(expenses?\)',context,re.I)
        asset=re.search(r'основн|нематериаль|гудвил|внеоборотн|строительств|property|intangible|goodwill|non.current|construction',name)
        excluded=re.search(r'запас|финансов|дебитор|inventor|financial|receiv|накоплен|accumulated',name)
        if not convention or not re.search(r'обесценен|impairment',name) or not asset or excluded:
            raise ValueError('Знак обесценения требует строки внеоборотных активов в явной таблице операционных доходов/(расходов)')

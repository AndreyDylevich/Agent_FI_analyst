"""Рабочий отчёт по данным МСФО; полный отчёт этапа 6 остаётся отдельной задачей."""

import json
from collections import Counter
from dataclasses import asdict, replace
from decimal import Decimal
from html import escape
from pathlib import Path
from sqlite3 import Connection

from agent import config
from agent.checks.document import load_document
from agent.extract.pdf_text import PDFText
from agent.metrics.data import load_facts, queried_observations, extraction_gaps, gap_reasons
from agent.metrics.engine import Calculation, Engine, Period
from agent.metrics.registry import REGISTRY, Status, get


DEFAULT_METRICS = (
    'current_ratio', 'operating_margin', 'net_margin', 'ebitda', 'ebitda_margin',
    'net_debt', 'net_debt_incl_leases', 'cash_to_short_term_debt',
    'capex', 'fcf_simple', 'cash_conversion', 'revenue_yoy',
)
LABELS = {'verified': 'По проверенным данным', 'preliminary': 'Предварительно',
          'insufficient': 'Недостаточно данных', 'not_applicable': 'Неприменимо'}
PRIMARY_ITEMS = ('revenue', 'operating_profit', 'net_profit', 'total_assets', 'equity_total',
                 'cash_and_equivalents', 'cfo', 'cfi', 'cff')


def _calculation(calculation: Calculation) -> dict:
    """Включает зависимости: причины и источники не теряются за формулой."""
    return {**asdict(calculation.result), 'status': calculation.result.status.value,
            'period': asdict(calculation.period),
            'inputs': {name: {'value': part.value, 'reason': part.reason,
                              'source_ids': list(part.source_ids),
                              'dependencies': [_calculation(c) for c in part.calculations]}
                       for name, part in calculation.inputs.items()}}


def _sources(calculation: Calculation) -> set[int]:
    result = set()
    for part in calculation.inputs.values():
        result.update(part.source_ids)
        for child in part.calculations:
            result.update(_sources(child))
    return result


def build_report(conn: Connection, pdf: PDFText, *, ticker: str, period: Period,
                 metric_ids=DEFAULT_METRICS) -> dict:
    """Повторно сверяет протокол с PDF; расчёты и статусы источников не записывает.

    Предварительный результат разрешён только по сверенным native-цитатам.
    OCR без приёмки, расхождения и несопоставимые периоды сохраняют блокировки.
    """
    company = next(c for c in config.load('watchlist')['companies'] if c['ticker'] == ticker)
    items = config.line_items()
    document, evidence = load_document(conn, pdf, ticker)
    if (document['period_start'], document['period_end'], document['period_type']) != (
            str(period.start), str(period.end), period.kind):
        raise ValueError('Период отчёта не совпадает с периодом исходного PDF')
    facts = [fact for fact in load_facts(conn, company_id=document['company_id'], standard='IFRS',
                                       scope='group', segment_name=None, line_items=items)
             if fact.document_id == document['id']]
    saved = {row['id']: dict(row) for row in conn.execute(
        'SELECT * FROM source_values_current WHERE document_id=?', (document['id'],))}
    source_issues = {fact.source_id: fact.source_issue for fact in facts if fact.source_issue}
    for original, proof in evidence:
        row = saved[proof['source_id']]
        expected = (str(original.value), str(original.normalized), original.unit,
                    str(original.start) if original.start else None, str(original.end), original.item_id)
        actual = (row['value'], row['value_norm'], row['unit'], row['period_start'],
                  row['period_end'], row['item_id'])
        if actual != expected:
            raise ValueError(f"Источник {row['id']}: число/единица/период не совпадает с протоколом")
    eligible = {proof['source_id'] for _, proof in evidence
                if proof['citation_rechecked_from_pdf'] or proof['manual_source_review_verified']}
    # Не удаляем проблемные строки: это могло бы незаметно включить fallback.
    usable = [fact if fact.source_id in eligible else replace(fact, check_status='расхождение')
              for fact in facts]
    gaps = extraction_gaps(conn, {document['id']})
    options = dict(company_id=document['company_id'], standard='IFRS', scope='group',
                   industry_id=company['industry']['id'], industries=config.industries(),
                   require_comparability=True, queried_observations=queried_observations(conn, {document['id']}),
                   unavailable_observations=gap_reasons(gaps))
    verified = Engine(usable, require_verified=True, **options)
    preliminary = Engine(usable, **options)
    sources = []
    from agent.extract.table_cells import check_balance_column
    from agent.extract.balance_sections import check_section
    pages = {page.number:page for page in pdf.pages}
    for original, proof in evidence:
        row = saved[proof['source_id']]
        column = (check_balance_column(pages[original.evidence.page],original.evidence,original.raw_value,
                                       original.end,original.number_format) or {}) if original.statement=='balance' else {}
        if original.statement=='balance':
            column.update(check_section(pages.values(),original.evidence,items[original.item_id],original.original_name) or {})
        sources.append({**proof, 'item_id': original.item_id, 'name': items[original.item_id]['name'],
                        'original_name': original.original_name, 'value': original.normalized,
                        'raw_value': original.raw_value, 'unit': original.unit,
                        'start': original.start, 'end': original.end,
                        'quote': original.evidence.quote, 'unit_quote': original.unit_evidence.quote,
                        'source_url': document['url'], 'from_ocr': original.from_ocr,
                        'cash_flow_section': row['cash_flow_section'],
                        'calculation_issue': source_issues.get(row['id']), **column})
    reviews = []
    manual = {source['source_id'] for source in sources if source['stored_status'] == 'проверено_вручную'}
    for row in conn.execute("SELECT value FROM meta WHERE key LIKE 'ifrs_source_review:%' OR key LIKE 'ifrs_ocr_review:%'"):
        journal = json.loads(row['value'])
        linked = sorted(manual.intersection(change['source_id'] for change in journal.get('changes', [])))
        if journal.get('document_id') != document['id'] or not linked:
            continue
        decision = journal['review']
        reviews.append({'review_sha256': journal['review_sha256'], 'reviewer': decision['reviewer'],
                        'reason': decision['reason'], 'reviewed_pages': decision['reviewed_pages'],
                        'source_ids': linked, 'reviewed_at_utc': journal['reviewed_at_utc']})
    comparison_reviews=[]
    effective={key for fact in facts for key in fact.comparability_review_ids}
    for row in conn.execute("SELECT key,value FROM meta WHERE key LIKE 'ifrs_comparability_review:%'"):
        journal=json.loads(row['value']);decision=journal['payload']['review']
        linked=sorted(set(saved).intersection(s['id'] for s in journal['payload']['snapshots']))
        if not linked:continue
        comparison_reviews.append({'review_key':row['key'],'reviewer':decision['reviewer'],'reason':decision['reason'],
            'decision':decision['decision'],'effective':row['key'] in effective,
            'visual_review_confirmed':decision.get('visual_review_confirmed',False),
            'comparison_basis':decision.get('comparison_basis'),'limitations':decision.get('limitations',[]),
            'source_ids':linked,'evidence':journal['payload']['evidence']})
    metrics = []
    for metric_id in metric_ids:
        definition = get(metric_id)
        strict = verified.calculate(metric_id, period)
        chosen = strict
        state = ('verified' if strict.result.value is not None and not strict.blocked else
                 'not_applicable' if strict.result.status is Status.NOT_APPLICABLE else 'insufficient')
        if state == 'insufficient':
            candidate = preliminary.calculate(metric_id, period)
            if candidate.result.value is not None and not candidate.blocked:
                chosen, state = candidate, 'preliminary'
        used = sorted(_sources(chosen))
        comparison_basis=None
        if metric_id=='revenue_yoy' and used and {fact.comparison_basis for fact in usable if fact.source_id in used}=={'reported_annual_revenue'}:
            comparison_basis='reported_annual_revenue'
        unchecked = [source for source in used if saved[source]['check_status'] == 'не_проверено']
        metrics.append({'id': metric_id, 'name': 'Рост выручки по опубликованным данным' if comparison_basis else definition.name, 'state': state,
                        'comparison_basis':comparison_basis,
                        'unit': definition.unit, 'formula': definition.formula,
                        'meaning': definition.meaning, 'limitations': definition.limitations,
                        'source_ids': used, 'unchecked_source_ids': unchecked,
                        'calculation': _calculation(chosen), 'verified_calculation': _calculation(strict)})
    return {'version': 1, 'ticker': ticker, 'company': company['name'],
            'industry_confirmed': company['industry']['confirmed'], 'period': asdict(period),
            'pdf_sha256': pdf.sha256, 'source_url': document['url'],
            'financial_audit_complete': False, 'comparability_approved': False,
            'stage4_complete': False, 'messages_sent': 0,
            'summary': dict(Counter(metric['state'] for metric in metrics)),
            'metrics': metrics, 'sources': sources, 'source_reviews': reviews, 'extraction_gaps': gaps,
            'comparability_reviews':comparison_reviews}


def _number(value, unit='руб.') -> str:
    if value is None:
        return '—'
    number = Decimal(str(value))
    if unit == 'руб.':
        number /= Decimal('1000000')
    return f'{number:,.2f}'.replace(',', ' ').replace('.', ',')


def render_html(report: dict, *, pdf_href: str) -> str:
    """Автономный HTML: все значения и ссылки экранируются."""
    e = lambda value: escape(str(value))
    items = config.line_items()

    def input_html(calculation):
        definition = get(calculation['metric_id'])
        rows = []
        for name, part in calculation['inputs'].items():
            canonical = definition.input_items.get(name, name)
            label = (items[canonical]['name'] if canonical in items else
                     get(canonical).name if canonical in REGISTRY else name)
            unit = get(canonical).unit if canonical in REGISTRY else definition.input_units.get(name, 'руб.')
            display_unit = 'млн руб.' if unit == 'руб.' else unit
            links = ', '.join(f"<a href='#source-{source}'>#{source}</a>" for source in part['source_ids'])
            dependencies = ''.join(input_html(child) for child in part['dependencies'])
            rows.append(f"<li>{e(label)}: {_number(part['value'], unit)} {e(display_unit)}"
                        f"{(' · ' + e(part['reason'])) if part['reason'] else ''} · {links}"
                        f"{dependencies}</li>")
        return '<ul>' + ''.join(rows) + '</ul>'
    period = report['period']
    summary = ' · '.join(f'{LABELS[state]}: {count}' for state, count in report['summary'].items())
    primary = []
    for source in report['sources']:
        if source['item_id'] in PRIMARY_ITEMS:
            primary.append(f"<tr><td>{e(source['name'])}</td><td>{e(source['end'])}</td>"
                           f"<td>{_number(source['value'])}</td><td>{e(source['stored_status'])}</td>"
                           f"<td><a href='#source-{source['source_id']}'>стр. {source['page']}</a></td></tr>")
    cards = []
    for metric in report['metrics']:
        calc = metric['calculation']
        unit = 'млн руб.' if metric['unit'] == 'руб.' else metric['unit']
        reason = calc['reason'] or ''
        if metric.get('comparison_basis')=='reported_annual_revenue':
            reason='Годовая пара выбранного отчёта; отражённые изменения состава группы входят в рост.'
        if metric['state'] == 'preliminary':
            reason = 'Исходные суммы сверены с текстом PDF; финансовая проверка не завершена.'
        links = ', '.join(f"<a href='#source-{source}'>#{source}</a>" for source in metric['source_ids'])
        notes = ''.join(f'<li>{e(note)}</li>' for note in calc['notes'])
        cards.append(f"<article class='{metric['state']}'><h3>{e(metric['name'])}</h3>"
                     f"<p class='value'>{_number(calc['value'], metric['unit'])} {e(unit) if calc['value'] is not None else ''}</p>"
                     f"<p><b>{LABELS[metric['state']]}</b>. {e(reason)}</p>"
                     f"<p>{e(metric['formula'])}</p><p>{e(calc['explanation'] or '')}</p>"
                     f"<details><summary>Расчёт и ограничения</summary><p>{e(metric['meaning'])}</p>"
                     f"<p>{e(metric['limitations'])}</p><ul>{notes}</ul><p>Источники: {links or 'нет'}</p>"
                     f"{input_html(calc)}"
                     f"</details></article>")
    citations = []
    for source in report['sources']:
        qualifiers = ', '.join(note['text'] for note in source.get('column_qualifiers', []))
        column_note = f"<p>Пометка колонки: {e(qualifiers)}. Сопоставимость требует отдельной проверки.</p>" if qualifiers else ''
        section_label={'non_current_liabilities':'Долгосрочные обязательства','current_liabilities':'Краткосрочные обязательства'}.get(source.get('balance_section'))
        if section_label:column_note+=f"<p>Раздел баланса: {e(section_label)}.</p>"
        citations.append(f"<details id='source-{source['source_id']}'><summary>#{source['source_id']} · "
                         f"{e(source['name'])} · {e(source['end'])} · {_number(source['value'])} млн руб. · "
                         f"{e(source['stored_status'])}</summary><p><a href='{e(pdf_href)}#page={source['page']}'>"
                         f"PDF, стр. {source['page']}</a> · {e(source['original_name'])}</p>"
                         f"<p>В источнике: {e(source['raw_value'])}; единица: {e(source['unit'])}</p>"
                         f"{column_note}"
                         f"<p>{e(source.get('calculation_issue') or '')}</p>"
                         f"<pre>{e(source['quote'])}</pre><pre>{e(source['unit_quote'])}</pre></details>")
    problems = ''.join(f"<li>{e(stage['name'])}: {e(stage.get('error') or 'есть расхождения; см. протокол извлечения')}</li>"
                       for stage in report.get('extraction_stages', []) if not stage['ok'])
    reviews = ''.join(f"<li>{e(review['reviewer'])}: {e(review['reason'])} "
                      f"Страницы PDF: {e(', '.join(map(str, review['reviewed_pages'])))}.</li>"
                      for review in report.get('source_reviews', []))
    review_html = ('<h2>Проверка источников</h2><p>Часть сумм сверена вручную по оригиналу PDF; '
                   'это отмечено в статусах источников. Полная финансовая приёмка этим не подтверждается.</p>'
                   f'<ul>{reviews}</ul>') if reviews else ''
    comparison_rows=[]
    for review in report.get('comparability_reviews',[]):
        links=', '.join(f"<a href='{e(pdf_href)}#page={proof['page']}'>PDF, стр. {proof['page']}</a>"
                        for proof in review['evidence'] if proof['pdf_sha256']==report['pdf_sha256'])
        label='Рост по представленным годовым данным' if review.get('comparison_basis')=='reported_annual_revenue' else 'Адресная проверка сопоставимости'
        limitations=' '.join(review.get('limitations',[]))
        state='Допуск действует' if review['effective'] else 'Расчёт этим решением не допущен'
        visual=' OCR-раскрытия и порядок годовых колонок визуально проверены.' if review.get('visual_review_confirmed') else ''
        comparison_rows.append(f"<li><b>{e(label)}</b>. {e(state)}. {e(review['reviewer'])}: {e(review['reason'])} "
                               f"{e(limitations)}.{visual} {links}</li>")
    comparison_html=('<h2>Основание сравнения выручки</h2><ul>'+''.join(comparison_rows)+'</ul>') if comparison_rows else ''
    gap_rows = []
    for row in report.get('extraction_gaps', []):
        links = ', '.join(f"<a href='{e(pdf_href)}#page={proof['page']}'>PDF, стр. {proof['page']}</a>"
                          for proof in row.get('evidence', []))
        column_label = row.get('column_date') or row.get('column_header')
        column = f" · колонка {e(column_label)}" if column_label and links else ''
        qualifiers = ', '.join(note['text'] for note in row.get('column_qualifiers', []))
        if qualifiers:column += f" · {e(qualifiers)}"
        gap_rows.append(f"<tr><td>{e(items.get(row['item_id'], {}).get('name', row['item_id']))}</td>"
                        f"<td>{e(row['period_end'])}</td><td>{e(row['reason'])}</td><td>{links or '—'}{column}</td></tr>")
    gaps = ''.join(gap_rows)
    gap_html = ('<h2>Что не удалось извлечь</h2><p>Пропуск извлечения не доказывает отсутствия статьи.</p>'
                '<table><tr><th>Статья</th><th>Дата</th><th>Причина</th><th>Источник</th></tr>'+gaps+'</table>') if gaps else ''
    return f'''<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{e(report['ticker'])} — МСФО</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:1100px;margin:32px auto;padding:0 20px;color:#152536;background:#f7f9fc}}
h1,h2,h3{{line-height:1.2}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px}}
article{{background:white;padding:20px;border:1px solid #d5dfe8;border-top:4px solid #617588;border-radius:8px;min-width:0}}
article.verified{{border-top-color:#228361}}article.preliminary{{border-top-color:#c58720}}.value{{font-size:28px;margin:12px 0}}
table{{border-collapse:collapse;width:100%;background:white}}td,th{{padding:8px;text-align:left;border-bottom:1px solid #d5dfe8}}
pre{{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px}}details{{margin:12px 0}}a{{color:#1454a1}}.notice{{padding:16px;background:#fff2d6}}
@media print{{body{{background:white}}article{{break-inside:avoid}}}}</style>
<h1>{e(report['company'])} · МСФО {e(period['kind'])} {e(str(period['end'])[:4])}</h1>
<p>{e(period['start'])} — {e(period['end'])} · группа · RUB</p>
<p class="notice">Рабочий отчёт по доступным данным. Предварительные расчёты требуют финансовой проверки.
Пустые показатели не заменены нулями. Полная приёмка отчётности и этап 4 не завершены.</p>
<p>{e(summary)}</p><p>{'Отраслевая классификация из watchlist не подтверждена.' if not report['industry_confirmed'] else ''}</p>
<ul>{problems}</ul><p><a href="{e(pdf_href)}">Исходный PDF</a> · <a href="report.json">Данные отчёта JSON</a></p>
<h2>Показатели</h2><div class="grid">{''.join(cards)}</div>
<h2>Основные исходные суммы</h2><p>Млн руб.; каждая дата показана отдельно.</p>
<div style="overflow-x:auto"><table><tr><th>Статья</th><th>Дата</th><th>Млн руб.</th><th>Проверка</th><th>Источник</th></tr>{''.join(primary)}</table></div>
{gap_html}{review_html}{comparison_html}<h2>Источники и цитаты</h2>{''.join(citations)}<p>SHA256 PDF: <code>{e(report['pdf_sha256'])}</code></p></html>'''


def write_report(report: dict, output: Path, *, pdf_href: str) -> None:
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, default=str, indent=2) + '\n', encoding='utf-8')
    (output / 'report.html').write_text(render_html(report, pdf_href=pdf_href), encoding='utf-8')

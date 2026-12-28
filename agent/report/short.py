"""Короткое сообщение для Telegram (разметка HTML). Все числа подставляет Python."""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from html import escape

from agent.analysis.alerts import find_alerts
from agent.analysis.background import ALL_TITLES, EXTRA, Background, Change, quarter_only
from agent.config import line_items
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import MONEY_UNIT, REGISTRY, format_number, get
from agent.pipeline import Driver

NAMES = {"Q1": "1 квартал", "H1": "1 полугодие", "9M": "9 месяцев", "FY": "год"}
FLOWS = (("revenue", "Выручка"), ("ebitda", "EBITDA"), ("operating_profit", "Операционная прибыль"),
         ("net_profit", "Чистая прибыль"), ("cfo", "Операционный денежный поток"), ("capex", "Капитальные затраты"),
         ("fcf_simple", "Свободный денежный поток"))
RATIOS = ("net_debt", "net_debt_to_ebitda", "net_debt_incl_leases_to_ebitda", "ebitda_interest_coverage",
          "ebitda_cash_interest_coverage",
          "short_term_debt_share", "cash_to_short_term_debt", "current_ratio")
# Если в группе есть банк, вклады и кредиты клиентов попадают в эти показатели и искажают их
OUTFLOW_WORD = {"cfo": "отток", "fcf_simple": "отток", "ebitda": "минус", "equity_parent": "дефицит",
                "income_tax": "налоговый доход"}   # остальное со знаком минус — убыток
BANK_DISTORTED = {"cfo", "fcf_simple", "current_ratio", "cash_to_short_term_debt"}


def _bln(value: Decimal | None) -> str:
    return "н/д" if value is None else format_number(value / 1000, MONEY_UNIT) + " млрд"


def _reason(text: str) -> str:
    """Причина простыми словами: без технических названий и повторов."""
    names = {k: v["name"] for k, v in line_items().items()} | {k: d.name for k, d in REGISTRY.items()}
    first = re.sub(r"\b[a-z]+(?:_[a-z0-9]+)*\b", lambda m: names.get(m[0], m[0]), text.split(";")[0])
    return first.replace("— показатель неприменим", "").strip()


def _percent(change: Decimal) -> str:
    return f"{change.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP):f}".replace(".", ",").replace("-", "−")


def _change(now: Decimal | None, before: Decimal | None, label: str, item: str = "") -> str:
    """« (2025: 370,9 млрд, +11,8%)». Изменение % = (сейчас / было − 1) × 100.

    Две отрицательные величины сравниваются по модулю словами; при смене знака процент смысла не имеет."""
    if now is None or before is None:
        return ""
    text = f"{label}: {_bln(before)}"
    if before > 0 and now > 0:
        change = (now / before - 1) * 100
        text += f", {'+' if change >= 0 else ''}{_percent(change)}%"
    elif before < 0 and now < 0:
        change = (now / before - 1) * 100
        word = OUTFLOW_WORD.get(item, "убыток")
        text += f", {word} {'больше' if change >= 0 else 'меньше'} на {_percent(abs(change))}%"
    elif before > 0 > now:
        text += ", теперь налоговый доход" if item == "income_tax" else ", теперь минус"
    elif before < 0 < now:
        text += ", теперь налоговый расход" if item == "income_tax" else ", теперь плюс"
    return f" ({text})"


def _drivers(drivers: list[Driver], unit: str, year: int) -> list[str]:
    """Вклад строки в изменение прибыли = сейчас − год назад (доход > 0, расход < 0)."""
    scale = Decimal("1000") if unit == "млн руб." else Decimal("1000000")

    def shown(value: Decimal) -> str:
        return _percent(value / scale) + " млрд" if value else "не было"
    return [f"• {escape(d.label)}: {shown(d.now)} ({year - 1}: {shown(d.before)}) → "
            f"{'прибавило' if d.now > d.before else 'отняло'} {_percent(abs(d.now - d.before) / scale)} млрд" for d in drivers]


def _source(article) -> str:
    return f'<a href="{escape(article.link, quote=True)}">{escape(article.source)}, {article.published:%d.%m.%Y}</a>'


def _news_for(metric: str, background: Background | None, shown: set[str]) -> list[str]:
    """Новость сразу под изменившейся цифрой. Повторно та же новость даётся одной ссылкой."""
    if background is None:
        return []
    lines = []
    for title, found in (("Причина", background.causes), ("Возможно, связано", background.related)):
        for c in found:
            if c.metric == metric:
                quote = f"«{escape(c.quote)}»" if title == "Причина" else escape(c.quote)
                lines.append(f"   📰 {title}: {'та же новость' if c.quote in shown else quote}"
                             f"{' (о квартале)' if title == 'Причина' and quarter_only(c.article, c.quote) else ''} — {_source(c.article)}")
                shown.add(c.quote)
    return lines


def _other_changes(changes: list[Change], background: Background | None, year: int, shown: set[str]) -> list[str]:
    """Остальные статьи отчёта с резким изменением: цифра и новость под ней."""
    lines = []
    for c in changes:
        if c.metric in EXTRA:
            label = f"31.12.{year - 1}" if c.stock else str(year - 1)
            lines += [f"• {EXTRA[c.metric]}: {_bln(c.now)}{_change(c.now, c.before, label, c.metric)}",
                      *_news_for(c.metric, background, shown)]
    return ["", "<b>Что ещё резко изменилось в отчёте</b>", *lines] if lines else []


def _names(metrics: tuple[str, ...]) -> str:
    return ", ".join(t if (t := ALL_TITLES[m]).isupper() else t[:1].lower() + t[1:] for m in metrics)


def _news(background: Background) -> list[str]:
    lines = []
    if background.causes:
        lines.append("Цитаты дословные; «о квартале» — статья разбирает отдельный квартал, а не весь период")
    if background.related:
        lines.append("«Возможно, связано» — событие по теме, но причиной изменения в статье оно прямо не названо")
    if background.unexplained:
        where = "пресс-релизе компании и новостях" if background.has_release else "новостях (пресс-релиза за период на сайте компании нет)"
        lines.append(f"Причину искали в {where}, но не нашли: {_names(background.unexplained)}")
    if background.unchecked:
        lines.append(f"Новости проверить не удалось (модель не ответила): {_names(background.unchecked)}")
    lines = ["", *lines] if lines else []
    if background.context:
        lines += ["", "<b>Что ещё происходило в этот период</b>"]
        lines += [f"• {escape(a.title)} — {_source(a)}" for a in background.context]
    if background.events:
        lines += ["", "<b>Что случилось после отчётной даты</b>"]
        lines += [f"• {escape(a.title)} — {_source(a)}" for a in background.events]
    return lines


def build(name: str, engine: Engine, period: Period, notes: list[str], *, bank: bool = False,
          drivers: list[Driver] = (), unit: str = "млн руб.", background: Background | None = None,
          changes: list[Change] = (), link: str | None = None) -> str:
    def star(metric: str) -> str:
        return " *" if bank and metric in BANK_DISTORTED else ""

    year = period.end.year
    span = "" if period.kind == "FY" else f"; в скобках — {NAMES[period.kind]} {year - 1}"
    lines = [f"<b>{escape(name)}: МСФО, {NAMES[period.kind]} {year}</b>", f"Рубли{span}", ""]
    before, shown = period.shift_years(-1), set()
    for item, title in FLOWS:
        now = engine._flow(item, period).value
        lines.append(f"• {title}: {_bln(now)}{_change(now, engine._flow(item, before).value, str(year - 1), item)}{star(item)}")
        lines += _news_for(item, background, shown)
    roe = engine.calculate("roe", period).result
    roe_text = f"{format_number(roe.value, '%')}%" if roe.value is not None else f"{roe.status.value.replace('_', ' ')} ({escape(_reason(roe.reason))})"
    lines.append(f"• ROE за 12 месяцев: {roe_text}")
    if drivers:
        lines += ["", "<b>Что сильнее всего изменило прибыль (строки отчёта; расход со знаком минус)</b>", *_drivers(drivers, unit, year)]
    lines += _other_changes(changes, background, year, shown)
    if background is not None:
        lines += _news(background)

    # остатки сравниваем с началом года: баланс на ту же дату год назад в отчёте не приводится
    opening = Period(date(year - 1, 1, 1), date(year - 1, 12, 31), "FY")
    lines += ["", f"<b>Долг и ликвидность на {period.end:%d.%m.%Y}</b>", f"В скобках — на {opening.end:%d.%m.%Y}"]
    for metric in RATIOS:
        d, r = get(metric), engine.calculate(metric, period).result
        old = engine.calculate(metric, opening).result.value
        if r.value is None:
            lines.append(f"• {d.name}: {r.status.value.replace('_', ' ')} ({escape(_reason(r.reason))})")
        elif d.unit == MONEY_UNIT:
            lines.append(f"• {d.name}: {_bln(r.value)}{_change(r.value, old, str(year - 1))}{star(metric)}")
            lines += _news_for(metric, background, shown)
        else:
            was = f" ({year - 1}: {format_number(old, d.unit)}{d.unit})" if old is not None else ""
            lines.append(f"• {d.name}: {format_number(r.value, d.unit)}{d.unit}{was}{star(metric)}")

    alerts, unchecked = find_alerts(engine, period)
    doubtful = [a for a in alerts if star(a.metric)]
    alerts = [a for a in alerts if not star(a.metric)]
    lines += ["", "<b>Тревожные сигналы</b>"]
    for a in alerts:
        lines.append(f"{'🔴' if a.severity == 'critical' else '🟠'} <b>{escape(a.message)}</b>")
        lines += [f"Что это значит: {escape(a.means)}."] if a.means else []
        lines += [f"К чему может привести: {escape(a.leads_to)}.", ""] if a.leads_to else [""]
    if not alerts:
        lines.append("• по проверенным порогам нет")
    if doubtful:
        lines.append("Ниже порога, но искажено банком: " + "; ".join(escape(a.message) for a in doubtful)
                     + ". Вклады клиентов считаются краткосрочными обязательствами, поэтому для группы с банком это само по себе не признак нехватки денег")
    if unchecked:
        lines.append(f"Не проверено (нет данных): {escape('; '.join(unchecked))}")
    if bank:
        lines.append("* с операциями банка группы: вклады и кредиты клиентов входят в показатель")
    if notes:
        lines += ["", "<b>Оговорки</b>"] + [f"• {escape(n)}" for n in notes]
    if link:
        lines += ["", f'<a href="{escape(link, quote=True)}">Исходный отчёт на сайте компании</a>']
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))

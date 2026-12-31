"""Сообщение для Telegram (разметка HTML): показатели по категориям, факторы, сигналы, ссылка на отчёт.

Все числа подставляет Python. Показатель, который нельзя посчитать, в отчёт не попадает."""

import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from html import escape

from agent.analysis.alerts import Alert, find_alerts, find_positive
from agent.analysis.background import ALL_TITLES, Background, Change, base_date, by_end, is_balance, quarter_only
from agent.analysis.factors import from_report
from agent.config import load
from agent.metrics.engine import Engine, Period
from agent.metrics.registry import PeriodRule, get
from agent.numbers import bln, change_percent, ratio
from agent.numbers import signed as _signed
from agent.pipeline import Driver
from agent.report.names import NAMES

MONTHS = {3: "марта", 6: "июня", 9: "сентября", 12: "декабря"}
# Категория → суммы, которые показываются всегда, и строки отчёта, которые показываются только при сильном изменении.
# У банков и бирж свои категории: sections в config/industries.yaml
SECTIONS = {
    "Результаты": (("revenue", "ebitda", "operating_profit", "net_profit"),
                   ("cost_of_sales", "impairment_noncurrent", "interest_total", "income_tax")),
    "Рентабельность": ((), ()),
    "Оборачиваемость": ((), ()),
    "Денежный поток": (("cfo", "capex", "fcf_simple"), ("interest_paid", "dividends_paid")),
    "Долг и ликвидность": (("net_debt",), ("debt_short_term", "debt_long_term", "lease_liabilities_long", "cash_and_equivalents")),
    "Баланс": ((), ("equity_parent", "ppe", "right_of_use_assets", "goodwill", "intangible_assets", "inventories",
                    "trade_receivables", "short_term_investments", "trade_payables")),
}
GROUPS = {"profitability": "Рентабельность", "turnover": "Оборачиваемость", "cash_flow": "Денежный поток"}
DEBT_RATIOS = ("short_term_debt_share", "cash_to_short_term_debt", "current_ratio")
# обе цифры отрицательные: называем прямо убытком или оттоком и пишем без минуса, тогда «−30%» значит «убыток меньше»
LOSS_TITLES = {"net_profit": "Чистый убыток", "operating_profit": "Операционный убыток", "ebitda": "Отрицательная EBITDA",
               "cfo": "Отток денег от операционной деятельности", "fcf_simple": "Отрицательный свободный денежный поток",
               "equity_parent": "Дефицит капитала", "income_tax": "Налоговый доход", "net_debt": "Чистый запас денег",
               "credit_losses": "Восстановление резервов по кредитам", "other_provisions": "Восстановление прочих резервов"}
INCOME_IF_NEGATIVE = {"income_tax", "credit_losses", "other_provisions"}   # расход, который бывает и доходом
# Если в группе есть банк, вклады и кредиты клиентов попадают в эти показатели и искажают их
BANK_DISTORTED = {"cfo", "fcf_simple", "current_ratio", "cash_to_short_term_debt"}
SHARP = "🔸 "   # значок сильного изменения


def _block(title: str, now: tuple[str, str], before: tuple[str, str] | None, change: str = "", *, bold: bool = False,
           mark: str = "") -> list[str]:
    """Название и по строке на каждый период, ниже — изменение в скобках. Сильное изменение — со значком и жирным курсивом:
    курсив видно не во всех приложениях Telegram."""
    lines = [f"{title}:", f"{now[0]}: {now[1]}{mark}"]
    lines += [f"{before[0]}: {before[1]}"] if before else []
    lines += [f"({change})"] if change else []
    return [(SHARP if i == 0 else "") + f"<b><i>{line}</i></b>" if bold else line for i, line in enumerate(lines)]


def _source(article) -> str:
    return f'<a href="{escape(article.link, quote=True)}">{escape(article.source)}, {article.published:%d.%m.%Y}</a>'


def _factor(change: Change, background: Background | None, engine: Engine, period: Period, drivers: list[Driver],
            unit: str) -> list[str]:
    """Фактор сильного изменения: причина из релиза или новости без чужих цифр, а если её нет — расчёт по строкам отчёта."""
    causes = [c for c in background.causes if c.metric == change.metric] if background else []
    causes.sort(key=lambda c: "скан" in c.article.source)   # распознанный текст бывает с опечатками
    text = from_report(change, engine, period, drivers, unit)
    # новость об одном квартале объясняет весь период хуже, чем строки отчёта за этот период
    causes = [c for c in causes if not (text and quarter_only(c.article, c.quote))]
    if causes:
        best = causes[0]
        note = " (о квартале)" if quarter_only(best.article, best.quote) else ""
        return [f"Фактор{note}: {escape(best.reason, quote=False)} — {_source(best.article)}"]
    return [f"Фактор (из отчёта): {escape(text, quote=False)}"] if text else []


def _explain_sum(metric: str, now: Decimal, before: Decimal | None, day: str) -> list[str]:
    """Что сумма долга значит для компании."""
    texts = load("explain")["metrics"].get(metric)
    if not texts or before is None:
        return []
    if now < 0 and "negative" in texts:
        kind = "negative"
    else:
        kind = "up" if now > before else "down"
        if "flat" in texts and abs(now - before) < abs(before) * 3 / 100:
            kind = "flat"
    return [f"Что это значит: {texts[kind].format(m=bln(abs(now)) + ' ₽', d=bln(abs(now - before)) + ' ₽', day=day)}."]


def _explain_ratio(metric: str, value: Decimal) -> list[str]:
    texts = load("explain")["metrics"].get(metric)
    if not texts:
        return []
    text = next(b["text"] for b in texts["bands"] if "below" not in b or value < Decimal(b["below"]))
    percent = (value * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    shown = ratio(value, "%").removesuffix("%") if get(metric).unit == "%" else _short(value)   # то же число, что строкой выше
    return [f"Что это значит: {text.format(v=shown, p=percent)}."]


def _short(value: Decimal) -> str:
    """Коэффициент в тексте: один знак после запятой, маленький — два."""
    digits = "0.1" if abs(value) >= 1 else "0.01"
    return f"{value.quantize(Decimal(digits), rounding=ROUND_HALF_UP):f}".replace(".", ",").replace("-", "−")


def _labels(period: Period, last: date) -> tuple[str, str]:
    """«2026» и «2025», если даты совпадают с точностью до года; иначе — полные даты, чтобы разница была видна."""
    if (period.end.month, period.end.day) == (last.month, last.day):
        return str(period.end.year), str(last.year)
    return f"{period.end:%d.%m.%Y}", f"{last:%d.%m.%Y}"


def _sum(metric: str, engine: Engine, period: Period, change: Change | None, factor: list[str], mark: str, means: str = "") -> list[str]:
    """means — что это за остаток, если без пояснения его легко понять неверно (means в config/industries.yaml)."""
    stock = is_balance(metric)
    if stock:
        last = base_date(engine, period).end
        now, before = engine._stock(metric, period.end).value, engine._stock(metric, last).value
        labels, day = _labels(period, last), f"на {last:%d.%m.%Y}"
    else:
        now, before = engine._flow(metric, period).value, engine._flow(metric, period.shift_years(-1)).value
        labels, day = _labels(period, period.shift_years(-1).end), ""
    if now is None:
        return []
    title, shown_now, shown_before, percent = ALL_TITLES.get(metric, "Долг (кредиты, займы, облигации)"), now, before, None
    if before is not None:
        percent = change_percent(now, before)
        if now < 0 and before < 0 and metric in LOSS_TITLES:
            title, shown_now, shown_before = LOSS_TITLES[metric], -now, -before
    def money(value: Decimal) -> str:
        return bln(value) + " ₽" + (" (доход)" if metric in INCOME_IF_NEGATIVE and value < 0 else "")
    return [*_block(title, (labels[0], money(shown_now)), (labels[1], money(shown_before)) if before is not None else None,
                    _signed(percent, "%") if percent is not None else "", bold=change is not None, mark=mark),
            *factor, *([f"Что это значит: {means}."] if means else [] if mark else _explain_sum(metric, now, before, day)), ""]


def _ratio(metric: str, engine: Engine, period: Period, mark: str) -> list[str]:
    """Коэффициент. Сравнивается с тем же периодом или той же датой прошлого года."""
    d = get(metric)
    last = period.shift_years(-1) if d.result_period is PeriodRule.FLOW else base_date(engine, period)
    now, before = engine.calculate(metric, period).result.value, engine.calculate(metric, last).result.value
    if now is None:
        return []
    # одно значение по среднему остатку, другое только по остатку на конец — такие числа не сравниваем
    if by_end(engine, metric, period) != by_end(engine, metric, last):
        before = None
    labels = _labels(period, last.end)
    details = ["за 12 месяцев"] * (d.result_period is PeriodRule.LTM and period.kind != "FY")
    if by_end(engine, metric, period):   # баланса на начало срока в базе нет: делим не на средний остаток, и читатель должен это знать
        details.append("по остатку на конец периода, а не среднему")
    name = d.name + (f" ({', '.join(details)})" if details else "")

    change = ""
    if before is not None:
        if d.unit == "%":
            change = _signed(now - before, " п.п.")   # разница двух процентов — в процентных пунктах
        elif now > 0 and before > 0:
            percent = change_percent(now, before)
            change = _signed(percent, "%") if percent is not None else ""
    explained = (["Что это значит: вклады клиентов банка группы искажают показатель, судить по нему о нехватке денег нельзя."]
                 if mark else _explain_ratio(metric, now))
    return [*_block(name, (labels[0], ratio(now, d.unit)), (labels[1], ratio(before, d.unit)) if before is not None else None, change, mark=mark),
            *explained, ""]


def _debt_ratios(engine: Engine, period: Period, leases_matter: bool) -> list[str]:
    """Один вариант нагрузки и один вариант покрытия процентов: какой можно посчитать и какой важнее для отрасли."""
    def first(*metrics: str) -> list[str]:
        return [m for m in metrics if m in engine.allowed and engine.calculate(m, period).result.value is not None][:1]
    load_ = ("net_debt_to_ebitda", "net_debt_incl_leases_to_ebitda")
    return [*first(*(reversed(load_) if leases_matter else load_)),
            *first("ebitda_interest_coverage", "ebitda_cash_interest_coverage"),
            *(m for m in DEBT_RATIOS if m in engine.allowed)]


def _sections(industry: dict, engine: Engine, period: Period, chosen: list[str]) -> list[tuple[str, tuple, tuple, list[str]]]:
    """Категории отчёта: название, суммы всегда, суммы при сильном изменении, коэффициенты."""
    if "sections" not in industry:
        debt = _debt_ratios(engine, period, industry.get("leases_matter", False))
        return [(title, always, if_sharp, debt if title == "Долг и ликвидность" else [m for m in chosen if GROUPS.get(get(m).group) == title])
                for title, (always, if_sharp) in SECTIONS.items()]
    found = []
    for s in industry["sections"]:
        ratios = []
        for metric in s.get("ratios", []):   # список внутри списка — варианты одного показателя: берётся первый, который есть в отчёте
            options = metric if isinstance(metric, list) else [metric]
            ratios += [m for m in options if m in engine.allowed and engine.calculate(m, period).result.value is not None][:1]
        found.append((s["title"], tuple(s.get("always", ())), tuple(s.get("if_sharp", ())), ratios))
    return found


def _news(background: Background, period: Period, today: date) -> list[str]:
    lines, inside = [], []
    for article in [*background.context, *(c.article for c in background.related)]:
        if article.title not in [a.title for a in inside]:
            inside.append(article)
    for title, since, until, articles in (
            ("Что ещё происходило в этот период", period.start, period.end, inside[:4]),
            ("Что случилось после отчётной даты", period.end + timedelta(days=1), today, background.events)):
        if articles:
            lines += [f"<b>{title}</b>", f"{since:%d.%m.%Y} – {until:%d.%m.%Y}",
                      *(f"• {escape(a.title, quote=False)} — {_source(a)}" for a in articles), ""]
    return lines


def _signals(title: str, alerts: list[Alert], explained: set[str], bank: bool) -> list[str]:
    lines = [f"<b>{title}</b>"]
    alerts = [a for a in alerts if not (bank and a.metric in BANK_DISTORTED)]
    for a in alerts:
        lines.append(f"<b>{escape(a.message)}</b>")
        if a.means and a.metric not in explained:   # иначе то же самое уже сказано выше, под показателем
            lines.append(f"Что это значит: {escape(a.means.rstrip('.'), quote=False)}.")
        if a.source:
            link = f'<a href="{escape(a.source[1], quote=True)}">{escape(a.source[0])}</a>'
            lines.append(f"В отчёте сказано: «{escape(a.quote, quote=False)}» — {link}" if a.quote else f"Где это написано: {link}")
        lines += [f"Для инвестора: {escape(a.leads_to, quote=False)}.", ""] if a.leads_to else [""]
    return lines if alerts else [*lines, "По рассчитанным показателям сигналов нет", ""]


def build(name: str, engine: Engine, period: Period, notes: list[str], *, bank: bool = False, industry: dict | None = None,
          extra_metrics: tuple[str, ...] = (), drivers: list[Driver] = (), unit: str = "млн руб.",
          background: Background | None = None, changes: list[Change] = (), sources: list[tuple[str, str]] = (),
          disclosures: list[Alert] = (), today: date | None = None, newer_balance: str = "") -> str:
    """industry — запись из config/industries.yaml; sources — (название отчёта, ссылка); disclosures — сигналы из текста отчёта;
    newer_balance — оговорка о более свежем балансе (config/watchlist.yaml), если он есть или может быть."""
    industry, sharp = industry or {}, {c.metric: c for c in changes}
    chosen = [m for m in dict.fromkeys([*industry.get("key_metrics", ["ebitda_margin"]), *extra_metrics]) if m in engine.allowed]

    def star(metric: str) -> str:
        return " *" if bank and metric in BANK_DISTORTED else ""

    head = f"<b>{escape(name)}</b>" + (f" · {escape(industry['name'])}" if industry.get("name") else "")
    lines = [head, f"МСФО, {NAMES[period.kind]} {period.end.year}"]
    if period.kind != "FY":
        lines.append(f"{period.end.year} и {period.end.year - 1} — {NAMES[period.kind]} каждого года")
    if base_date(engine, period) == period.shift_years(-1):
        what = "Баланс и капитал" if "sections" in industry else "Долг, ликвидность и баланс"
        lines.append(f"{what} — на {period.end.day} {MONTHS[period.end.month]} каждого года")
    lines.append("")
    explained, fresh_shown = set(), False
    for section, always, if_sharp, ratios in _sections(industry, engine, period, chosen):
        body = []
        if always == ("net_debt",) and engine._stock("net_debt", period.end).value is None:
            always = ("total_debt",)   # остаток денег не раскрыт: показываем сам долг, а не молчим о нём
        for metric in [*always, *(m for m in if_sharp if m in sharp)]:
            factor = _factor(sharp[metric], background, engine, period, drivers, unit) if metric in sharp else []
            body += _sum(metric, engine, period, sharp.get(metric), factor, star(metric), industry.get("means", {}).get(metric, ""))
        for metric in ratios:
            block = _ratio(metric, engine, period, star(metric))
            explained |= {metric} if block else set()
            body += block
        if body:
            dated = section == "Долг и ликвидность" or not fresh_shown and any(is_balance(m) for m in always if "sections" in industry)
            fresh = [f"Баланс — на {period.end:%d.%m.%Y}. {escape(newer_balance, quote=False)}" if newer_balance else
                     f"Последний опубликованный баланс — на {period.end:%d.%m.%Y}, более свежего компания ещё не раскрыла"] if dated else []
            fresh_shown = fresh_shown or dated
            lines += [f"<b>{section.upper()}</b>", *fresh, "", *body]
    lines += _signals("ТРЕВОЖНЫЕ СИГНАЛЫ", [*disclosures, *find_alerts(engine, period)[0]], explained, bank)
    lines += _signals("ПОЗИТИВНЫЕ СИГНАЛЫ", find_positive(engine, period, changes), explained, bank)
    if background is not None:
        lines += _news(background, period, today or date.today())
    small = []
    if any(c.years for c in changes):
        small.append("🔸 — изменения сильнее обычных для этой компании (больше, чем в трёх четвертях её прошлых лет), а также рост вдвое и падение больше чем наполовину")
    elif changes:
        small.append(f"🔸 — изменения от {load('news')['sharp_change_percent']}% (истории компании пока мало для сравнения)")
    if bank:
        small.append("* вклады и кредиты клиентов банка группы входят в показатель")
    lines += small
    if notes:
        lines += ["", "<b>Важно знать о цифрах</b>", *(f"• {escape(n, quote=False)}" for n in notes)]
    if sources:
        lines += ["", "<b>Откуда цифры</b>", *(f'📄 <a href="{escape(link, quote=True)}">{escape(title)}</a>' for title, link in sources)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))

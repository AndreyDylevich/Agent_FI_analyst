"""Полный отчёт в PDF: 11 разделов по docs/requirements.md (раздел 11) и приложение «Что не рассчитано».

Все числа и фразы приходят готовыми из dossier.py; здесь только раскладка по страницам.
"""

import re
from datetime import date
from decimal import Decimal
from html import escape
from pathlib import Path

from reportlab.graphics.shapes import Drawing
from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import BaseDocTemplate, CondPageBreak, Flowable, Frame, PageTemplate, Paragraph, Spacer, Table, TableStyle

from agent.analysis import restated, valuation
from agent.analysis.alerts import Alert
from agent.analysis.background import ALL_TITLES, by_end, is_balance
from agent.analysis.industry import amount, movement
from agent.analysis.dynamics import ASK, BAD, GOOD, NO_MEANING, Point, period_name, value
from agent.analysis.peers import FORMULAS
from agent.config import ROOT, line_items
from agent.metrics.engine import Period
from agent.metrics.registry import MONEY_UNIT, REGISTRY, PeriodRule, format_number, get
from agent.numbers import bln, change_percent, ratio, signed
from agent.report import charts
from agent.report.dossier import Dossier, not_calculated
from agent.report.formulas import formula_of
from agent.report.names import report_title
from agent.report.short import LOSS_TITLES

FONT, BOLD = "FiraSans", "FiraSans-SemiBold"
INK, MUTED, ACCENT, RULE, SOFT = (HexColor(c) for c in ("#191919", "#5c5c5c", "#1b62b5", "#d0d0d0", "#f3f6fa"))
WIDTH = A4[0] - 36 * mm
HALF, CHART = WIDTH / 2 - 4 * mm, 33 * mm   # график: два в ряд, между ними просвет
DASH = "—"
ROUGH = "* Остатка на начало периода в отчётах нет, поэтому взят остаток на конец, а не средний: с другими столбцами такое число не сравнивайте."


def _style(name: str, size: float, lead: float, **more) -> ParagraphStyle:
    return ParagraphStyle(name, fontName=more.pop("fontName", FONT), fontSize=size, leading=lead, textColor=more.pop("textColor", INK), **more)


TITLE = _style("title", 22, 26, fontName=BOLD)
LEAD = _style("lead", 10.5, 15, textColor=MUTED)
HEAD = _style("head", 14, 18, fontName=BOLD, spaceBefore=14, spaceAfter=6, keepWithNext=1)
SUB = _style("sub", 10, 14, fontName=BOLD, spaceBefore=8, spaceAfter=3, keepWithNext=1)
SUB_LONG = _style("sub_long", 10, 14, fontName=BOLD, spaceBefore=8, spaceAfter=3)   # над длинной таблицей: ей можно перейти на другую страницу
TEXT = _style("text", 9.5, 13.5, spaceAfter=4)
ITEM = _style("item", 9.5, 13.5, spaceAfter=3, leftIndent=10, bulletIndent=0)
NOTE = _style("note", 8, 11, textColor=MUTED, spaceAfter=3)
CELL = _style("cell", 8, 10.5)
CELL_BOLD = _style("cell_bold", 8, 10.5, fontName=BOLD)
NUMBER = _style("number", 8, 10.5, alignment=TA_RIGHT)
NUMBER_BOLD = _style("number_bold", 8, 10.5, alignment=TA_RIGHT, fontName=BOLD)
FORMULA = _style("formula", 7.5, 9.5, textColor=MUTED)
ALARM, GAIN = HexColor("#fbeeec"), HexColor("#ecf6ee")   # шапки таблиц с рисками и с плюсами

# графики разделов: по четыре, берутся первые, по которым набралось хотя бы три числа
RESULT_CHARTS = ("revenue", "ebitda", "operating_profit", "net_profit")
MARGIN_CHARTS = ("ebitda_margin", "net_margin", "roic", "roe", "roa", "gross_margin", "operating_margin")
CASH_CHARTS = ("cfo", "capex", "fcf_simple", "dividends_paid", "fcf_to_equity")
CHARTS, KNOWN = 4, 3
# таблицы разделов: только расчётные показатели, у каждого формула. Суммы по годам — на графиках, всё остальное — в Excel
MARGINS = ("gross_margin", "ebitda_margin", "operating_margin", "net_margin", "roe", "roa", "roic", "inventory_days", "receivables_days", "payables_days")
CASH = ("fcf_simple", "fcf_to_equity", "cash_conversion", "capex_to_revenue")
DEBT = ("total_debt", "net_debt", "net_debt_to_ebitda", "net_debt_incl_leases_to_ebitda", "ebitda_interest_coverage", "ebitda_cash_interest_coverage",
        "short_term_debt_share", "cash_to_short_term_debt", "current_ratio", "quick_ratio", "debt_to_equity")
EXPLAINED_ABSENCE = (*MARGINS, "capex", *CASH, *DEBT[:2], "net_debt_incl_leases", *DEBT[2:], "equity_ratio")
KEY = (*RESULT_CHARTS, "cfo", "capex", "fcf_simple", "net_debt", "equity_total")
TILES = (("revenue", "Выручка"), ("ebitda", "EBITDA"), ("net_profit", "Чистая прибыль"), ("net_debt", "Чистый долг"))

# банки и биржи: выручки, EBITDA и чистого долга нет, у каждого раздела свои показатели
CAPITAL = ("capital_adequacy_group", "capital_adequacy_basel", "capital_adequacy_bank")
FIN_KEY = ("net_interest_income", "net_fee_income", "total_income", "credit_losses", "operating_expenses", "net_profit", "loans_to_customers", "client_funds", "total_assets", "equity_total")
FIN_TILES = (("total_income", "Операционные доходы"), ("net_profit", "Чистая прибыль"), ("loans_to_customers", "Кредиты клиентам"), ("equity_total", "Капитал"), ("net_fee_income", "Комиссионный доход"))
FIN_RESULT_CHARTS = ("total_income", "net_interest_income", "net_fee_income", "net_profit")
FIN_MARGIN_CHARTS = ("roe", "cost_to_income", "cost_of_risk", "net_interest_to_assets", "fee_share", "roa")
FIN_MARGINS = ("roe", "roa", "cost_to_income", "fee_share", "cost_of_risk", "net_interest_to_assets")
CLIENT_CHARTS = ("loans_to_customers", "client_funds", "loans_to_deposits", "dividends_paid", "total_assets")
CLIENTS = ("client_funds", "loans_to_deposits")
CAPITAL_CHARTS = ("equity_total", "equity_to_assets", *CAPITAL, "cash_and_equivalents")
CAPITAL_TABLE = ("equity_to_assets", *CAPITAL)
FEW = 3     # до стольких строк приложение пишется коротко
SPAN = {"Q1": "3 мес.", "H1": "6 мес.", "9M": "9 мес."}
YEARS = 3   # сколько последних лет в таблицах: остальные годы на графиках


def _fonts() -> None:
    if FONT not in pdfmetrics.getRegisteredFontNames():
        for name in (FONT, BOLD):
            pdfmetrics.registerFont(TTFont(name, str(ROOT / "assets" / "fonts" / f"{name if name != FONT else 'FiraSans-Regular'}.ttf")))
        pdfmetrics.registerFontFamily(FONT, normal=FONT, bold=BOLD, italic=FONT, boldItalic=BOLD)


# короткие названия для узкой колонки; остальные — из реестра и словаря статей
SHORT = {"equity_total": "Капитал", "total_debt": "Долг без аренды", "fcf_to_equity": "Свободный поток для акционеров", "equity_ratio": "Капитал / активы",
         "cash_conversion": "Операционный поток / EBITDA", "roic": "ROIC", "roe": "ROE", "roa": "ROA", "inventory_days": "Оборот запасов",
         "receivables_days": "Оплата от покупателей", "payables_days": "Оплата поставщикам", "dividends_paid": "Выплаченные дивиденды",
         "total_assets": "Активы", "total_income": "Операционные доходы до резервов", "cost_to_income": "Расходы / доходы", "net_interest_to_assets": "Процентный доход / активы"}


def name_of(metric: str) -> str:
    return SHORT.get(metric) or ALL_TITLES.get(metric) or (get(metric).name if metric in REGISTRY else line_items()[metric]["name"])


def unit_of(metric: str) -> str:
    return get(metric).unit if metric in REGISTRY else MONEY_UNIT


def shown(metric: str, number: Decimal | None) -> str:
    """Ячейка таблицы: суммы в млрд ₽ с одним знаком, коэффициенты со своей единицей, нет числа — прочерк."""
    if number is None or (metric in ("roe", "roic", "roa") and abs(number) > NO_MEANING):
        return DASH
    unit = unit_of(metric)
    return format_number(number / 1000, MONEY_UNIT) if unit == MONEY_UNIT else ratio(number, unit)


def _text(value: str) -> str:
    """Сумма не разрывается между строками: «1 055,9 млрд ₽» держится вместе."""
    return escape(re.sub(r"(?<=\d) (?=\d{3}\b|млрд|млн|мес\.|п\.п\.)|(?<=млрд) (?=₽)|(?<=×) (?=100%)", "\u00a0", value), quote=False)


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def _low(text: str) -> str:
    """Начало фразы внутри предложения; сокращения вроде EBITDA не трогаем."""
    return text[:1].lower() + text[1:] if text[1:2].islower() else text


def _items(points: list[Point], *topics: str) -> list[Flowable]:
    """Выводы раздела. То, что уже видно на графиках и в таблице, словами не повторяем."""
    return [Paragraph(_text(p.text), ITEM, bulletText="•") for p in points if p.topic in topics and not p.charted]


def _grid(rows: list[list], widths: list[float], *, head: bool = True, extra: tuple = ()) -> Table:
    style = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), 0.4, RULE), ("LEFTPADDING", (0, 0), (-1, -1), 3),
             ("RIGHTPADDING", (0, 0), (-1, -1), 3), ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5), *extra]
    if head:
        style += [("BACKGROUND", (0, 0), (-1, 0), SOFT), ("VALIGN", (0, 0), (-1, 0), "BOTTOM")]
    return Table(rows, colWidths=widths, repeatRows=1 if head else 0, style=TableStyle(style))


def ratios_table(d: Dossier, metrics: tuple[str, ...], note: str = "") -> list[Flowable]:
    """Расчётные показатели: формула и последние периоды. Строка без единого числа не показывается."""
    yearly = [c for c in d.columns if c[1].kind == "FY"]
    columns = yearly[-YEARS if d.period.kind != "FY" else -5:] + [c for c in d.columns if c[1].kind != "FY"]
    name, cell, starred = 43 * mm, 14 * mm, False
    rows = [[Paragraph("показатель", CELL_BOLD), Paragraph("формула", CELL_BOLD), *(Paragraph(label, NUMBER_BOLD) for label, _ in columns)]]
    for metric in metrics:
        if metric in REGISTRY and metric not in d.engine.allowed:
            continue
        cells = [shown(metric, value(d.engine, metric, p)) for _, p in columns]
        if any(c != DASH for c in cells):
            rough = [by_end(d.engine, metric, p) for _, p in columns]
            if not all(rough):   # на начало периода баланса нет: посчитано по остатку на конец, с соседними числами не сравнить
                cells = [c + "*" if r and c != DASH else c for c, r in zip(cells, rough)]
                starred = starred or any(c.endswith("*") for c in cells)
            title = name_of(metric) + (", млрд ₽" if unit_of(metric) == MONEY_UNIT else "")
            rows.append([Paragraph(_text(title), CELL), Paragraph(_text(formula_of(metric)), FORMULA), *(Paragraph(c, NUMBER) for c in cells)])
    if len(rows) == 1:
        return []
    extra: tuple = ()
    if starred:   # сноска — последняя строка самой таблицы: на следующую страницу она одна не уйдёт
        rows.append([Paragraph(ROUGH, NOTE), *[""] * (len(columns) + 1)])
        extra = (("SPAN", (0, -1), (-1, -1)), ("NOSPLIT", (0, -2), (-1, -1)), ("LINEBELOW", (0, -1), (-1, -1), 0.4, HexColor("#FFFFFF")))
    return [CondPageBreak(min(len(rows), 4) * 11 * mm), *([Paragraph(_text(note), NOTE)] if note else []),   # одна строка таблицы внизу страницы не остаётся
            _grid(rows, [name, WIDTH - name - cell * len(columns), *[cell] * len(columns)], extra=extra)]


def _change(metric: str, now: Decimal, before: Decimal | None) -> str:
    if before is None:
        return DASH
    unit = unit_of(metric)
    if unit == "%":
        return signed(now - before, " п.п.")
    if unit == "x":
        return signed(now - before, "x") if abs(now - before) >= Decimal("0.05") else "без изменений"
    percent = change_percent(now, before)
    return signed(percent, "%") if percent is not None else DASH if now * before >= 0 else "из минуса в плюс" if now > 0 else "из плюса в минус"


def _meaning(d: Dossier, metric: str, now: Decimal, before: Decimal | None) -> str:
    """Короткое пояснение к строке главной таблицы — из других рассчитанных чисел."""
    def get_(name: str, period: Period = d.period) -> Decimal | None:
        return value(d.engine, name, period)
    share = None if d.financial else {"ebitda": "ebitda_margin", "operating_profit": "operating_margin", "net_profit": "net_margin"}.get(metric)
    if share:
        percent = get_(share)
        return "" if percent is None else f"{ratio(percent, '%')} выручки" if percent >= 0 else "отрицательная" if metric == "ebitda" else "убыток"
    if metric == "revenue" and before is not None:
        return "продажи выросли" if now > before else "продажи снизились"
    if metric == "cfo":
        turned = get_("cash_conversion")
        return "деньги ушли из бизнеса" if now < 0 else f"{ratio(turned * 100, '%')} EBITDA превратилось в деньги" if turned is not None else "поток положительный"
    if metric == "capex":
        part = get_("capex_to_revenue")
        return f"{ratio(part, '%')} выручки" if part is not None else ""
    if metric == "fcf_simple":
        return "осталось после инвестиций" if now >= 0 else "инвестиции больше потока от бизнеса"
    if metric == "net_debt":
        for m in ("net_debt_to_ebitda", "net_debt_incl_leases_to_ebitda"):
            if get_(m) is not None:
                return f"{ratio(get_(m), 'x')} EBITDA" + (" с учётом аренды" if m != "net_debt_to_ebitda" else "")
        return "EBITDA отрицательная, нагрузку не измерить" if (get_("ebitda", d.period.ltm()) or 0) < 0 else ""
    if metric == "total_debt":
        return "остаток денег не раскрыт"
    earned = get_("total_income")
    if earned and earned > 0:   # банк или биржа: всё соразмеряется с доходами до резервов
        part = ratio(abs(now) / earned * 100, "%")
        words = {"net_interest_income": f"{part} доходов", "net_fee_income": f"{part} доходов", "operating_expenses": f"забрали {part} доходов", "net_profit": f"осталось {part} доходов",
                 "credit_losses": f"забрали {part} доходов" if now > 0 else "резервы вернулись в прибыль", "total_income": "до резервов, расходов и налога"}
        if metric in words:
            return words[metric] if metric != "net_profit" or now >= 0 else "убыток"
    if metric == "loans_to_customers":
        part = get_("loans_to_deposits")
        return f"{ratio(part, '%')} средств клиентов" if part is not None else ""
    if metric == "client_funds":
        owed = get_("total_liabilities")
        return f"{ratio(now / owed * 100, '%')} обязательств" if owed else ""
    if metric == "equity_total" and d.financial:
        part = get_("equity_to_assets")
        return "обязательств больше, чем активов" if now < 0 else f"{ratio(part, '%')} активов" if part is not None else ""
    if metric == "equity_total":
        part = get_("equity_ratio")
        return "обязательств больше, чем активов" if now < 0 else f"{ratio(part * 100, '%')} активов" if part is not None else ""
    return ""


def debt_shown(d: Dossier) -> str:
    """Чистый долг, а если остаток денег компания не раскрыла — сам долг."""
    return "total_debt" if value(d.engine, "net_debt", d.period) is None else "net_debt"


def key_table(d: Dossier) -> Table:
    """Последний период против сопоставимого прошлого: потоки — тот же период, остатки — та же дата."""
    columns = [Paragraph(t, s) for t, s in (("млрд ₽", CELL), ("формула", CELL_BOLD), (d.columns[-1][0], NUMBER_BOLD), ("годом ранее", NUMBER_BOLD), ("изменение", NUMBER_BOLD), ("что это значит", CELL_BOLD))]
    rows = [columns]
    for metric in FIN_KEY if d.financial else [debt_shown(d) if m == "net_debt" else m for m in KEY]:
        if metric in REGISTRY and metric not in d.engine.allowed:
            continue
        stock = is_balance(metric)
        now, before = value(d.engine, metric, d.period), value(d.engine, metric, d.base if stock else d.period.shift_years(-1))
        if now is None:
            continue
        title = name_of(metric)
        if before is not None and now < 0 and before < 0 and metric in LOSS_TITLES:   # обе цифры отрицательные: «убыток» без минусов
            title, now_shown, before_shown = LOSS_TITLES[metric], -now, -before
        else:
            now_shown, before_shown = now, before
        if stock:
            title += f" на {d.period.end:%d.%m.%Y}" + ("" if d.base == d.period.shift_years(-1) else f" (сравнение — с {d.base.end:%d.%m.%Y})")
        rows.append([Paragraph(_text(title), CELL), Paragraph(_text(formula_of(metric)), FORMULA), Paragraph(shown(metric, now_shown), NUMBER_BOLD), Paragraph(shown(metric, before_shown), NUMBER),
                     Paragraph(_change(metric, now, before), NUMBER), Paragraph(_text(_meaning(d, metric, now, before)), CELL)])
    return _grid(rows, [36 * mm, 43 * mm, 17 * mm, 18 * mm, 21 * mm, WIDTH - 135 * mm])


def _lines(metric: str) -> set[str]:
    """Статьи отчёта, из которых складывается показатель."""
    return {metric} if metric not in REGISTRY else {leaf for name in (*get(metric).inputs, *get(metric).optional_inputs) if name not in get(metric).parameter_inputs
                                                    for leaf in _lines(get(metric).input_items.get(name, name))}


def _series(d: Dossier, metric: str) -> charts.Points:
    """Значения по годам и за 12 месяцев до отчётной даты; остатки и нагрузка — на саму дату.

    У банков и бирж доли и ставки — с начала года, как в таблицах; сумма за 12 месяцев не показывается, если прошлый год и вычитаемый период
    посчитаны по разным правилам (Dossier.mixed)."""
    found = [(label, value(d.engine, metric, p)) for label, p in d.columns if p.kind == "FY"]
    if d.period.kind != "FY":
        if is_balance(metric):
            found.append((f"{d.period.end:%m.%y}", value(d.engine, metric, d.period)))
        elif metric in REGISTRY and get(metric).result_period is PeriodRule.LTM:
            found.append(("12 мес.", value(d.engine, metric, d.period)))   # такой показатель и так считается за 12 месяцев
        elif d.financial and unit_of(metric) == "%":
            found.append((SPAN[d.period.kind], value(d.engine, metric, d.period)))
        elif d.financial and _lines(metric) & d.mixed:
            pass
        elif metric in REGISTRY:
            found.append(("12 мес.", value(d.engine, metric, d.period.ltm())))
        else:
            found.append(("12 мес.", d.engine._resolve(metric, PeriodRule.LTM, d.period).value))
    shown = {label: p for label, p in d.columns if p.kind == "FY"} | ({} if d.period.kind == "FY" else {"12 мес.": d.period if metric in REGISTRY and get(metric).result_period is PeriodRule.LTM
                                                                                                     else d.period.ltm(), SPAN[d.period.kind]: d.period})
    shown = {label: shown[label] for label, _ in found if label in shown}
    rough = {label for label, p in shown.items() if by_end(d.engine, metric, p)} if metric in REGISTRY else set()
    rough = rough if len(rough) < len(shown) else set()   # все столбцы посчитаны одинаково — сравнивать можно
    return [(label + "*" * (label in rough and v is not None), None if v is not None and metric in ("roe", "roic", "roa") and abs(v) > NO_MEANING else v) for label, v in found]


def _picked(d: Dossier, metrics: tuple[str, ...], limit: int = CHARTS) -> dict[str, charts.Points]:
    """Какие показатели попадут на графики: первые из списка, у которых хватает значений."""
    found = {}
    for metric in metrics:
        if (metric not in REGISTRY or metric in d.engine.allowed) and len(found) < limit:
            points = _series(d, metric)
            if sum(v is not None for _, v in points) >= min(KNOWN, len(points)):
                found[metric] = points
    return found


def _drawings(d: Dossier, metrics: tuple[str, ...], limit: int = CHARTS) -> list[Drawing]:
    drawings = []
    for metric, points in _picked(d, metrics, limit).items():
        unit = unit_of(metric)
        title = {"net_debt_to_ebitda": "Чистый долг / EBITDA", "net_debt_incl_leases_to_ebitda": "Чистый долг с арендой / EBITDA"}.get(metric) or name_of(metric)
        drawings.append(charts.columns(title + (", млрд ₽" if unit == MONEY_UNIT else ""), points, HALF, CHART, (FONT, BOLD), unit))
    return drawings


def _pairs_of(drawings: list[Drawing]) -> list[Flowable]:
    """Графики по два в ряд."""
    rows = [drawings[i:i + 2] + [""] * (2 - len(drawings[i:i + 2])) for i in range(0, len(drawings), 2)]
    plain = TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)])
    return [Table(rows, colWidths=[WIDTH - HALF, HALF], style=plain)] if rows else []


def result_charts(d: Dossier) -> list[Flowable]:
    """Результаты по годам и пояснение, как читать все графики отчёта."""
    results, others = (FIN_RESULT_CHARTS, FIN_MARGIN_CHARTS[:3]) if d.financial else (RESULT_CHARTS, (*MARGIN_CHARTS[:3], *CASH_CHARTS))
    drawings = _drawings(d, results)
    shown_here = [_series(d, m) for m in (*results, *others) if m not in REGISTRY or m in d.engine.allowed]
    labels = {label for points in shown_here for label, _ in points}
    notes = [f"«12 мес.» — двенадцать месяцев до {d.period.end:%d.%m.%Y}"] * ("12 мес." in labels)
    if d.financial and (span := SPAN.get(d.period.kind)) in labels:
        notes.append(f"«{span}» — с начала {d.period.end.year} года, ставки приведены к году")
    if any(_lines(m) & d.mixed for m in results if d.financial):
        notes.append("суммы за 12 месяцев есть не везде: часть цифр прошлого года компания пересчитала, а год целиком — нет")
    notes += ["звёздочка — остатка на начало этого срока в отчётах нет, взят остаток на конец"] * any(label.endswith("*") for label in labels)
    notes += ["«нет» — посчитать нельзя: не хватает строк отчёта или делить не на что"] * any(v is None for points in shown_here for _, v in points)
    return [*_pairs_of(drawings), *([Paragraph("На всех графиках: " + "; ".join(notes) + ".", NOTE)] if drawings and notes else [])]


def debt_charts(d: Dossier) -> list[Flowable]:
    """Чистый долг, нагрузка, покрытие процентов и хватает ли денег на ближайшие выплаты."""
    loads = ("net_debt_to_ebitda", "net_debt_incl_leases_to_ebitda")
    loads = loads[::-1] if d.industry.get("leases_matter") else loads
    load = max(loads, key=lambda m: sum(v is not None for _, v in _series(d, m)) if m in d.engine.allowed else -1)   # при равенстве — первый
    drawings = _drawings(d, ("net_debt", load, "ebitda_interest_coverage"))
    short, cash = _series(d, "debt_short_term"), _series(d, "cash_and_equivalents")
    if not d.bank and sum(None not in (a[1], b[1]) for a, b in zip(short, cash)) >= min(KNOWN, len(short)):
        drawings.append(charts.columns("Долг к возврату за год и деньги, млрд ₽", short, HALF, CHART, (FONT, BOLD), MONEY_UNIT, cash, ("краткосрочный долг", "деньги на счетах")))
    else:
        drawings += _drawings(d, ("equity_total",))
    return _pairs_of(drawings[:CHARTS])


def _tiles(d: Dossier) -> Table:
    """Четыре главных числа сверху первой страницы."""
    cells = []
    for metric, title in FIN_TILES if d.financial else [("total_debt", "Долг") if m == "net_debt" and debt_shown(d) != m else (m, t) for m, t in TILES]:
        if metric in REGISTRY and metric not in d.engine.allowed or len(cells) == 4:
            continue
        now = value(d.engine, metric, d.period)
        if now is None:
            continue
        stock = is_balance(metric)
        before = value(d.engine, metric, d.base if stock else d.period.shift_years(-1))
        name = LOSS_TITLES[metric] if now < 0 and metric in LOSS_TITLES else title
        change = _change(metric, now, before) if before is not None else DASH
        since = "за год" if not stock or d.base == d.period.shift_years(-1) else f"с {d.base.end:%d.%m.%Y}"
        if before and (now * before < 0 or "%" not in change):   # знак сменился или прошлое число было близко к нулю
            was = f"долг {bln(before)}" if metric == "net_debt" and before > 0 else bln(before)
            change = f"{'годом ранее' if since == 'за год' else since.replace('с', 'на', 1)} {was} ₽"
        cells.append([Paragraph(name, NOTE), Paragraph(f"{bln(abs(now))} ₽", _style("tile", 14, 18, fontName=BOLD)),
                      Paragraph(_text(f"{change} {since}" if "%" in change else change), NOTE)])
    return Table([cells], colWidths=[WIDTH / len(cells)] * len(cells),
                 style=TableStyle([("BACKGROUND", (0, 0), (-1, -1), SOFT), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 8),
                                   ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))


def _pairs(rows: list[tuple[str, str]], first: float = 45 * mm) -> Table:
    return _grid([[Paragraph(_text(a), CELL_BOLD), Paragraph(b, CELL)] for a, b in rows], [first, WIDTH - first], head=False)


def _link(url: str, title: str) -> str:
    return f'<link href="{escape(url)}" color="#1b62b5">{_text(title)}</link>' if url.startswith("http") else _text(title)


def profile(d: Dossier) -> list[Flowable]:
    rows = [("Компания", _text(f"{d.company['legal_name']}, тикер {d.ticker}"))]
    if about := d.sector.activity:   # слова самой компании, поэтому в кавычках и со страницей
        page = about["location"].removeprefix("стр. ")
        rows.append(("Чем занимается", f"«{_text(about['business_model'])}» — {_link(about['url'] + '#page=' + page, report_title(about) + ', ' + about['location'])}"))
    rows.append(("Отрасль", _text(d.industry["name"])))
    if d.sector.segments:
        rows.append(("Сегменты", _text("; ".join(s.name for s in d.sector.segments.lines if not s.other))))
    rows += [
            ("Отчётность", "МСФО, консолидированная отчётность группы, рубли"),
            ("Последний период", _text(". ".join([f"{period_name(d.period)}; баланс на {d.period.end:%d.%m.%Y}", *([d.company["newer_balance"]] if d.company.get("newer_balance") else [])]))),
            ("История в отчёте", _text(f"{d.columns[0][1].end.year}–{[p for _, p in d.columns if p.kind == 'FY'][-1].end.year} годы и промежуточные периоды"
                                       if d.period.kind != "FY" else f"{d.columns[0][1].end.year}–{d.period.end.year} годы"))]
    if d.bank:
        rows.append(("Особенность", "В группу входит банк: вклады и кредиты его клиентов попадают в денежный поток и ликвидность, поэтому судить по ним о самом бизнесе труднее"))
    return [_pairs(rows)]


def _sector_table(d: Dossier) -> list[Flowable]:
    """Рассчитанные показатели, по которым судят об отрасли, и почему они важны."""
    why, rows = d.industry.get("why", {}), []
    for metric in d.industry.get("key_metrics", ("ebitda_margin",)):
        now = value(d.engine, metric, d.period) if metric in d.engine.allowed else None
        if now is not None:
            past = d.period.shift_years(-1)
            before = value(d.engine, metric, past) if by_end(d.engine, metric, past) == by_end(d.engine, metric, d.period) else None   # иначе числа посчитаны по-разному
            rows.append([Paragraph(_text(name_of(metric)), CELL), Paragraph(_text(formula_of(metric)), FORMULA), Paragraph(shown(metric, now), NUMBER_BOLD), Paragraph(shown(metric, before), NUMBER),
                         Paragraph(_text(why.get(metric) or get(metric).meaning), CELL)])
    head = [Paragraph(t, s) for t, s in (("показатель", CELL_BOLD), ("формула", CELL_BOLD), (d.columns[-1][0], NUMBER_BOLD), ("годом ранее", NUMBER_BOLD), ("почему это важно", CELL_BOLD))]
    return [_grid([head, *rows], [36 * mm, 43 * mm, 17 * mm, 18 * mm, WIDTH - 114 * mm]), Spacer(1, 6)] if rows else []


def _facts_table(d: Dossier) -> list[Flowable]:
    """Что компания сообщает о производстве, клиентах, магазинах: по показателям, с пояснением и ссылкой."""
    facts = d.sector.facts
    if not facts:
        return []
    past, moved = any(f["value_before"] for f in facts), any(f["value_before"] or f["change"] for f in facts)
    heads = [("", CELL), (facts[0]["period"], NUMBER_BOLD), *[("годом ранее", NUMBER_BOLD)] * past, *[("изменение", NUMBER_BOLD)] * moved]
    rows, extra = [[Paragraph(t, s) for t, s in heads]], []   # пустых столбцов не показываем
    for metric in d.sector.metrics:
        own = [f for f in facts if f["metric_id"] == metric["id"]]
        if not own:
            continue
        extra += [("SPAN", (0, len(rows)), (-1, len(rows)))]
        rows.append([Paragraph(f"<b>{_text(metric['name'])}.</b> {_text(metric['why'])}.", CELL), *[""] * (len(heads) - 1)])
        rows += [[Paragraph(_text(f["name"]), CELL), Paragraph(amount(f["value"], f["unit"]), NUMBER_BOLD),
                  *[Paragraph(amount(f["value_before"], f["unit"]), NUMBER)] * past, *[Paragraph(movement(f), NUMBER)] * moved] for f in own]
    source = facts[0]
    return [Paragraph("Операционные показатели", SUB), _grid(rows, [WIDTH - 38 * mm - 38 * mm * past - 26 * mm * moved, 38 * mm, *[38 * mm] * past, *[26 * mm] * moved], extra=tuple(extra)), Spacer(1, 3),
            Paragraph(f"Источник — {_link(source['url'], 'таблицы компании' if source['url'].lower().endswith('.xlsx') else 'пресс-релиз компании')}, {source['period']}."
                      + (" Процент изменения указала сама компания." if moved and not past else "")
                      + (" Более свежих данных в релизах на сайте компании нет." if source["period_end"] < str(d.period.end) else ""), NOTE)]


def _segments_table(d: Dossier) -> list[Flowable]:
    found = d.sector.segments
    if not found:
        return []
    profit = bool(found.result_name)
    heads = ["млрд ₽", "выручка", "годом ранее", "доля", *([found.result_name, "годом ранее", "рентабельность"] if profit else [])]
    rows = [[Paragraph(_text(h), CELL if i == 0 else NUMBER_BOLD) for i, h in enumerate(heads)]]
    for line in found.lines:
        cells = [shown("revenue", line.revenue), shown("revenue", line.revenue_before), DASH if line.other and line.revenue <= 0 else ratio(found.share(line), "%")]
        if profit:
            cells += [shown("revenue", line.result), shown("revenue", line.result_before), DASH if line.margin is None else ratio(line.margin, "%")]
        rows.append([Paragraph(_text(line.name), CELL), *(Paragraph(c, NUMBER) for c in cells)])
    known = [[getattr(line, name) for line in found.lines] for name in ("revenue", "revenue_before", "result", "result_before")]
    sums = [shown("revenue", sum(v, Decimal(0)) if None not in v else None) for v in known]
    rows.append([Paragraph("Группа", CELL_BOLD), *(Paragraph(c, NUMBER_BOLD) for c in [*sums[:2], "100%", *([*sums[2:], ""] if profit else [])])])
    widths = [WIDTH - 118 * mm, 19 * mm, 20 * mm, 16 * mm, 19 * mm, 20 * mm, 24 * mm] if profit else [WIDTH - 65 * mm, 22 * mm, 23 * mm, 20 * mm]
    kind = (f"Выручка сегментов — вместе с продажами друг другу; их вычитает строка «{found.mixed.name}», поэтому доли сегментов в сумме больше 100%. "
            if found.mixed else "Выручка — от внешних покупателей. ")
    note = (kind + "Доля = выручка сегмента / выручка группы × 100%. "
            + (f"Рентабельность = {found.result_name} сегмента / вся его выручка{'' if found.mixed else ' вместе с продажами другим сегментам'} × 100%. " if profit else ""))
    chart = charts.bars([(line.name, line.revenue, line.result) for line in found.lines], ("Выручка, млрд ₽", f"{found.result_name}, млрд ₽" if profit else ""), WIDTH, (FONT, BOLD))
    return [Paragraph(f"Сегменты за {period_name(found.period)}", SUB), chart, Spacer(1, 8), CondPageBreak(30 * mm),
            _grid(rows, widths, extra=(("NOSPLIT", (0, -3), (-1, -1)),)), Spacer(1, 3),   # строка «Группа» не остаётся одна на новой странице
           
            Paragraph(_text(note) + f"Источник — {_link(found.url, found.title)}.", NOTE)]


def industry_section(d: Dossier) -> list[Flowable]:
    story = [*_sector_table(d), *_facts_table(d), *_segments_table(d), *_items(d.points, "segments")]
    absent = []
    if d.sector.missing:
        absent.append("в последних релизах и таблицах компании не нашлись: " + ", ".join(_low(m) for m in d.sector.missing))
    if not d.sector.segments:
        absent.append("прибыль по сегментам агент у банков и бирж пока не разбирает, она есть в примечаниях к отчёту" if d.financial else "выручку по сегментам компания в отчётах не раскрывает")
    if absent:
        story.append(Paragraph(_text(_cap("; ".join(absent)) + "."), NOTE))
    return story


def _leases(d: Dossier) -> Decimal | None:
    """Аренда = чистый долг с арендой − чистый долг."""
    full, plain = value(d.engine, "net_debt_incl_leases", d.period), value(d.engine, "net_debt", d.period)
    return None if None in (full, plain) else full - plain


def _no_multiples(d: Dossier) -> tuple[list[str], str]:
    """Мультипликаторы без числа и причина, если она у всех одна: её проще назвать сразу, без приложения."""
    lost = [m for m, c in d.multiples.items() if c.result.value is None]
    reasons = {reason for name, reason in not_calculated(d, ()) if name in {get(m).name for m in lost}}
    return lost, reasons.pop() if len(reasons) == 1 else ""


def market(d: Dossier) -> list[Flowable]:
    if d.quote is None:
        return [Paragraph(_text(d.quote_note), TEXT)]
    shares = "; ".join(f"{'обыкновенные' if s.kind == 'common' else 'привилегированные'}: {format_number(s.price, '')} ₽ × "
                       f"{f'{s.count:,.0f}'.replace(',', ' ')} шт." for s in d.quote.shares)
    story = [Paragraph(f"Капитализация на {d.quote.day:%d.%m.%Y} — <b>{bln(d.quote.market_cap)} ₽</b> ({shares}). Цена закрытия Мосбиржи. "
                       f"{'Прибыль' if d.financial else 'Прибыль, выручка и EBITDA'} — за 12 месяцев до {d.period.end:%d.%m.%Y}, {'капитал' if d.financial else 'долг и капитал'} — на эту же дату.", TEXT)]
    if d.quote_note:
        story.append(Paragraph(_text(d.quote_note), NOTE))
    rows = [[Paragraph(t, NUMBER_BOLD if t == "значение" else CELL_BOLD) for t in ("показатель", "формула", "значение", "что показывает")]]
    for metric, c in d.multiples.items():
        if c.result.value is not None:
            m = get(metric)
            rows.append([Paragraph(_text(m.name), CELL), Paragraph(_text(m.formula), FORMULA), Paragraph(ratio(c.result.value, m.unit), NUMBER_BOLD), Paragraph(_text(m.meaning), CELL)])
    parts = [("капитализация (доля акционеров)", d.quote.market_cap), ("чистый долг", value(d.engine, "net_debt", d.period)), ("аренда", _leases(d))]
    if all(v is not None and v >= 0 for _, v in parts[:2]):   # запас денег больше долга — делить нечего
        story += [charts.split("Кому принадлежит бизнес: акционерам и кредиторам, млрд ₽", [(n, v) for n, v in parts if v], WIDTH, (FONT, BOLD)), Spacer(1, 8)]
    if len(rows) > 1:
        story += [CondPageBreak(40 * mm), _grid(rows, [38 * mm, 58 * mm, 18 * mm, WIDTH - 114 * mm])]
    lost, reason = _no_multiples(d)
    if lost:
        names = "; ".join(_low(get(m).name) for m in lost)
        story += [Spacer(1, 4), Paragraph(_text(f"Не показаны: {names}. " + (f"Причина: {reason}." if reason else "Причины — в приложении.")), NOTE)]
    if any("EV" in get(m).formula for m, c in d.multiples.items() if c.result.value is not None):
        story += [Spacer(1, 4), Paragraph("EV — стоимость всего бизнеса: капитализация + чистый долг + доли других акционеров в дочерних компаниях; «с арендой» — ещё и аренда.", NOTE)]
    limits = ["Мультипликатор сам по себе не говорит, дорогая компания или дешёвая: важны " + (("рост, рентабельность и запас капитала" + (", качество кредитов." if value(d.engine, "loans_to_customers", d.period) is not None else ".")) if d.financial else "рост, рентабельность, долг и качество денежного потока."),
              "Число акций — все выпущенные, вместе с теми, что компания выкупила у рынка."]
    if issued := valuation.issue_note(d.company.get("share_issue"), d.quote, d.period.end):
        limits.insert(0, issued)
    if d.bank:
        limits.append("В денежном потоке есть вклады клиентов банка группы, поэтому доходность FCF здесь ненадёжна.")
    return story + [Spacer(1, 4), *(Paragraph(_text(t), ITEM, bulletText="•") for t in limits)]


def peers_section(d: Dossier) -> list[Flowable]:
    if not d.peers.rows:
        known = f" Есть только {', '.join(d.peers.names)}." if d.peers.names else ""
        return [Paragraph(_text(f"Сравнивать пока не с кем: в списке наблюдения нет хотя бы двух других компаний сектора «{d.industry['name']}».{known} "
                                "Когда они появятся, здесь будет таблица с медианой по аналогам."), TEXT)]
    tickers = list(d.peers.rows[0][1])
    first, second = 34 * mm, 48 * mm
    width = (WIDTH - first - second) / (len(tickers) + 1)
    rows = [[Paragraph("показатель", CELL_BOLD), Paragraph("формула", CELL_BOLD), *(Paragraph(_text(d.peer_names[t]), NUMBER_BOLD) for t in tickers), Paragraph("медиана аналогов", NUMBER_BOLD)]]
    units = {"Выручка за 12 месяцев": MONEY_UNIT, "Активы": MONEY_UNIT, "P/B": "x", "Чистый долг / EBITDA": "x", "EV/EBITDA": "x", "P/E": "x"}
    for title, numbers, middle in d.peers.rows:
        def cell(v, unit=units.get(title, "%")):
            return DASH if v is None else f"{bln(v)} ₽" if unit == MONEY_UNIT else ratio(v, unit)
        rows.append([Paragraph(_text(title), CELL), Paragraph(_text(FORMULAS[title]), FORMULA), *(Paragraph(cell(numbers[t]), NUMBER) for t in tickers), Paragraph(cell(middle), NUMBER_BOLD)])
    later = [f"{d.peer_names[t]} — {end:%d.%m.%Y}" for t, end in d.peers.ends.items() if t in tickers and end != d.period.end]
    dates = f"Последний отчёт у компаний на разные даты: {d.peer_names[d.ticker]} — {d.period.end:%d.%m.%Y}, {', '.join(later)}. " if later else ""
    return [_grid(rows, [first, second, *[width] * (len(tickers) + 1)]), Spacer(1, 4),
            Paragraph(_text(dates) + "Медиана считается без самой компании. У компаний одного сектора могут различаться масштаб, продукты и рынки, поэтому сравнение — ориентир, а не оценка.", NOTE)]


def _signals(alerts: list[Alert], tint: HexColor) -> Table:
    """Сигнал, его смысл и последствие для инвестора — в одной строке таблицы."""
    rows = [[Paragraph(t, CELL_BOLD) for t in ("сигнал", "что это значит", "для инвестора")]]
    for a in alerts:
        middle = [Paragraph(_text(a.means.rstrip(".")) + ".", CELL)] if a.means else []
        if a.source:
            link = _link(a.source[1], a.source[0])
            middle.append(Paragraph(f"В отчёте: «{_text(a.quote)}» — {link}" if a.quote else link, CELL))
        rows.append([Paragraph(_text(a.message), CELL_BOLD), middle, Paragraph(_text(a.leads_to) + "." if a.leads_to else "", CELL)])
    return _grid(rows, [38 * mm, 66 * mm, WIDTH - 104 * mm], extra=(("BACKGROUND", (0, 0), (-1, 0), tint),))


def _listed(points: list[Point], tone: str) -> list[Flowable]:
    """Выводы одной фразой: подробно они уже разобраны в разделах выше."""
    return [Paragraph(_text(_cap(p.short)), _style("short", 8, 10.5, spaceAfter=2, leftIndent=9), bulletText="•") for p in points if p.tone == tone and p.short]


def _side_by_side(bad: list[Flowable], good: list[Flowable]) -> list[Flowable]:
    """Что ухудшилось — слева, что улучшилось — справа."""
    if not bad and not good:
        return []
    nothing = [Paragraph("По рассчитанным показателям — ничего.", NOTE)]
    table = Table([[Paragraph("Что ухудшилось", CELL_BOLD), "", Paragraph("Что улучшилось", CELL_BOLD)], [bad or nothing, "", good or nothing]],
                  colWidths=[WIDTH / 2 - 3 * mm, 6 * mm, WIDTH / 2 - 3 * mm],
                  style=TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                                    ("BACKGROUND", (0, 0), (0, 0), ALARM), ("BACKGROUND", (2, 0), (2, 0), GAIN), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                                    ("NOSPLIT", (0, 0), (-1, -1))]))   # шапка не отрывается от списков
    return [Spacer(1, 10), table]


def _not_checked(d: Dossier) -> str:
    why = " Ликвидность не оценивается: в неё входят вклады клиентов банка группы." if d.bank else ""
    return f"Не удалось проверить пороги: {'; '.join(_low(u) for u in d.unchecked)}. Причины — в приложении.{why}" if d.unchecked else ""


def risks(d: Dossier) -> list[Flowable]:
    good, bad, ask = (_listed(d.points, tone) for tone in (GOOD, BAD, ASK))
    # заголовок держится у таблицы: первая строка с цитатой из отчёта бывает высокой
    title = [CondPageBreak(75 * mm if any(a.quote for a in d.alerts[:1]) else 0), Paragraph("9. Риски и положительные факторы", HEAD)]
    story: list[Flowable] = [*title, Paragraph("Тревожные сигналы", SUB_LONG)]
    story.append(_signals(d.alerts, ALARM) if d.alerts else Paragraph("По показателям, которые удалось рассчитать, тревожных сигналов нет.", TEXT))
    if d.unchecked:
        story += [Spacer(1, 3), Paragraph(_text(_not_checked(d)), NOTE)]
    if d.positives:
        story += [CondPageBreak(35 * mm), Paragraph("Позитивные сигналы", SUB_LONG), _signals(d.positives, GAIN)]
    story += _side_by_side(bad, good)
    if ask:
        story += [CondPageBreak(25 * mm), Paragraph("Что стоит проверить", SUB), *ask]
    return story


def summary(d: Dossier) -> list[Flowable]:
    """Резюме: по абзацу на тему. Плохое не опускается: в каждый абзац входят все главные выводы, хорошие и плохие.

    Вопросы для проверки стоят строкой выше, в разделе 9; здесь остаются только вопросы к качеству денежного потока.
    """
    def prose(*topics: str) -> str:
        return "; ".join(p.short for p in d.points if p.short and p.topic in topics and (p.main and p.tone != ASK or p.tone == ASK and p.topic == "cash"))

    critical, other = ([_low(a.message) for a in d.alerts if (a.severity == "critical") == flag] for flag in (True, False))
    parts = [("Результаты", prose("growth", "margin")), ("Сегменты", prose("segments")), ("Деньги", prose("cash", "capex", "dividends")), ("Долг", prose("debt")),
             ("Кредиты и вклады", prose("clients")), ("Капитал", prose("capital")),
             ("Главные риски", "; ".join(critical)), ("На что обратить внимание", "; ".join(other))]
    story = [Paragraph(f"<b>{title}.</b> {_text(_cap(text))}" + ("" if text[-1] in "?." else "."), TEXT) for title, text in parts if text]
    if not d.alerts:
        story.append(Paragraph("<b>Риски.</b> По показателям, которые удалось рассчитать, тревожных сигналов нет.", TEXT))
    return story


def sources(d: Dossier) -> list[Flowable]:
    dated = any(doc.published for doc in d.documents)   # не каждый сайт сообщает дату файла; ни одной нет — столбец не нужен
    rows = [[Paragraph(t, CELL_BOLD) for t in ("документ", *(["на сайте с"] if dated else []), "где взяты цифры")]]
    for doc in d.documents:
        title = _link(doc.url, doc.title)
        day = f"{date.fromisoformat(doc.published):%d.%m.%Y}" if doc.published else DASH
        rows.append([Paragraph(title, CELL), *([Paragraph(day, CELL)] if dated else []), Paragraph(_text(", ".join(doc.pages).replace(", стр. ", ", ").replace(", лист ", ", ")), CELL)])
    notes = ["«На сайте с» — дата файла на сайте компании."] if dated else []
    if d.quote:
        notes.append(f"Цена и число акций — Московская биржа, режим TQBR, {d.quote.day:%d.%m.%Y}.")
    notes.append("Исходные цифры со страницами отчётов и расчёт каждого показателя — в файле Excel, который приходит вместе с этим отчётом.")
    return [_grid(rows, [82 * mm, 24 * mm, WIDTH - 106 * mm] if dated else [82 * mm, WIDTH - 82 * mm]), Spacer(1, 4), Paragraph(" ".join(notes), NOTE)]


def appendix(d: Dossier) -> list[Flowable]:
    """Чего нет в отчёте и почему. Пара строк не занимает отдельную страницу: они идут под источниками мелким шрифтом."""
    known = any(m in d.engine.allowed and value(d.engine, m, d.period) is not None for m in CAPITAL)   # нормативов три вида, компании раскрывают не все
    listed = (*FIN_MARGINS, *CLIENTS, "equity_to_assets", *(() if known else CAPITAL[:1])) if d.financial else EXPLAINED_ABSENCE
    lost, title = not_calculated(d, listed), "Приложение. Что не рассчитано и почему"
    explained, reason = _no_multiples(d)
    if reason:   # об этих уже сказано в разделе 7
        lost = [(name, why) for name, why in lost if name not in {get(m).name for m in explained}]
    if len(lost) <= FEW:
        return [Paragraph(title, SUB), *(Paragraph(f"{_text(name)}: {_text(reason)}.", NOTE) for name, reason in lost)] if lost else []
    return [Paragraph(title, HEAD), _pairs([(name, _text(reason)) for name, reason in lost], 62 * mm)]


def _table_note(d: Dossier) -> str:
    return "В таблицах — последние годы, остальные — на графиках и в файле Excel." + (
        " Показатели «за 12 мес.» в столбцах неполного года посчитаны за двенадцать месяцев до его конца." if d.period.kind != "FY" else "")


def business_sections(d: Dossier) -> list[Flowable]:
    """Разделы 4–6 обычной компании."""
    return [
        CondPageBreak(90 * mm), Paragraph("4. Прибыльность и эффективность", HEAD), *_pairs_of(_drawings(d, MARGIN_CHARTS)), *_items(d.points, "margin", "returns"), Spacer(1, 4),
        *ratios_table(d, MARGINS, _table_note(d)),
        CondPageBreak(90 * mm), Paragraph("5. Денежные потоки", HEAD), *_pairs_of(_drawings(d, CASH_CHARTS)), *_items(d.points, "cash", "capex", "dividends", "working"), Spacer(1, 4), *ratios_table(d, CASH),
        CondPageBreak(90 * mm), Paragraph("6. Финансовая устойчивость", HEAD), *debt_charts(d), *_items(d.points, "debt"), Spacer(1, 4), *ratios_table(d, DEBT)]


def financial_sections(d: Dossier) -> list[Flowable]:
    """Разделы 4–6 банка или биржи: вместо денежного потока — кредиты, вклады и дивиденды, вместо долга — капитал."""
    lends = value(d.engine, "loans_to_customers", d.period) is not None
    means = d.industry.get("means", {}).get("cash_and_equivalents")
    cash = [Paragraph(_text(f"Денежные средства: {_low(means)}."), NOTE)] if means and "cash_and_equivalents" in _picked(d, CAPITAL_CHARTS) else []
    return [
        CondPageBreak(90 * mm), Paragraph("4. Прибыльность и эффективность", HEAD), *_pairs_of(_drawings(d, FIN_MARGIN_CHARTS)), *_items(d.points, "margin", "returns"), Spacer(1, 4),
        *ratios_table(d, FIN_MARGINS, _table_note(d)),
        CondPageBreak(90 * mm), Paragraph("5. Кредиты, вклады и дивиденды" if lends else "5. Баланс и дивиденды", HEAD), *_pairs_of(_drawings(d, CLIENT_CHARTS)), *_items(d.points, "clients", "dividends"),
        Spacer(1, 4), *ratios_table(d, CLIENTS), Spacer(1, 3),
        Paragraph("Денежный поток здесь не разбирается: у банков и бирж он состоит в основном из денег клиентов и о качестве прибыли не говорит.", NOTE),
        CondPageBreak(90 * mm), Paragraph("6. Финансовая устойчивость", HEAD), *_pairs_of(_drawings(d, CAPITAL_CHARTS)), *cash, *_items(d.points, "capital", "debt"), Spacer(1, 4), *ratios_table(d, CAPITAL_TABLE)]


def build(d: Dossier, path: Path, today: date | None = None) -> Path:
    _fonts()
    today = today or date.today()

    def footer(canvas, document) -> None:
        canvas.saveState()
        canvas.setFont(FONT, 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(18 * mm, 8 * mm, f"{d.company['name']}, {period_name(d.period)}. Анализ отчётности, а не совет покупать или продавать.")
        canvas.drawRightString(A4[0] - 18 * mm, 8 * mm, str(document.page))
        canvas.restoreState()

    story: list[Flowable] = [
        Paragraph(_text(d.company["name"]), TITLE), Paragraph(_text(f"{d.industry['name']} · МСФО за {period_name(d.period)} · отчёт собран {today:%d.%m.%Y}"), LEAD),
        Spacer(1, 8), _tiles(d),
        Paragraph("1. Профиль компании", HEAD), *profile(d),
        Paragraph("2. Ключевые финансовые результаты", HEAD), key_table(d), Spacer(1, 6), *(Paragraph(_text(t) + ".", NOTE) for t in restated.shifted_note(d.shifted, d.base)),
        *_items(d.points, "growth", "one_off"), Spacer(1, 6), *result_charts(d),
        CondPageBreak(60 * mm), Paragraph("3. Отраслевая аналитика", HEAD), *industry_section(d),
        *(financial_sections(d) if d.financial else business_sections(d)),
        CondPageBreak(60 * mm), Paragraph("7. Рыночная оценка", HEAD), *market(d),
        CondPageBreak(40 * mm), Paragraph("8. Сравнение с аналогами", HEAD), *peers_section(d),
        CondPageBreak(60 * mm), *risks(d),
        CondPageBreak(60 * mm), Paragraph("10. Итоговое резюме", HEAD), *summary(d),
        CondPageBreak(50 * mm), Paragraph("11. Источники", HEAD), *sources(d), *appendix(d)]
    document = BaseDocTemplate(str(path), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=14 * mm,
                               title=f"{d.company['name']}: полный отчёт, {period_name(d.period)}", author="Агент финансового анализа")
    frame = Frame(18 * mm, 14 * mm, WIDTH, A4[1] - 30 * mm, leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    document.addPageTemplates(PageTemplate(id="page", frames=[frame], onPage=footer))
    document.build(story)
    return path

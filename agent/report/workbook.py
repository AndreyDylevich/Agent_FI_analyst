"""Excel к полному отчёту: исходные цифры со страницами и живые формулы.

Каждый показатель на листе «Расчёты» — формула, которая ссылается на листы «Исходные» и «Рынок» или на другие расчёты.
Формула собирается из описания показателя в реестре и сверяется с расчётом агента: не совпала — ставится число с пометкой,
молча разойтись файл и отчёт не могут.
"""

import re
from decimal import Decimal
from pathlib import Path

import xlsxwriter
from xlsxwriter.utility import xl_rowcol_to_cell

from agent.analysis import bridges
from agent.analysis.industry import movement
from agent.analysis.dynamics import fiscal, period_name, readable, value
from agent.checks import accounting
from agent.config import is_stock, line_items
from agent.metrics.data import UNIT_MULTIPLIERS
from agent.metrics.engine import Calculation, Period, Prepared
from agent.metrics.registry import MONEY_UNIT, REGISTRY, PeriodRule, get
from agent.report.dossier import Dossier, why_not
from agent.report.formulas import FROM_REPORT, formula_of
from agent.report.full_report import CAPITAL, FIN_MARGINS, MARGINS, name_of, unit_of
from agent.report.names import report_title

MILLION = Decimal(10) ** 6
SOURCE, CALC, MARKET, KEY, SECTOR, CHECKS, DOCS = "Исходные", "Расчёты", "Рынок", "Показатели", "Отрасль", "Проверки", "Источники"
# в Excel — полный набор показателей за все годы; в PDF вошли главные
RESULTS = ("revenue", "ebitda", "operating_profit", "net_profit")
CASH = ("cfo", "capex", "fcf_simple", "fcf_to_equity", "dividends_paid", "cash_conversion", "capex_to_revenue")
DEBT = ("total_debt", "debt_short_term", "cash_and_equivalents", "net_debt", "net_debt_incl_leases", "equity_total", "net_debt_to_ebitda",
        "net_debt_incl_leases_to_ebitda", "ebitda_interest_coverage", "ebitda_cash_interest_coverage", "debt_to_equity", "equity_ratio",
        "short_term_debt_share", "current_ratio", "quick_ratio", "cash_to_short_term_debt")
# разделы листа «Показатели»: у банков и бирж свои
SECTIONS = (("Результаты", RESULTS), ("Прибыльность и эффективность", ("revenue_yoy", *MARGINS)), ("Денежные потоки", CASH), ("Долг и ликвидность", DEBT))
FIN_SECTIONS = (
    ("Результаты", ("interest_income", "interest_cost", "net_interest_income", "fee_income", "fee_cost", "net_fee_income", "total_income", "credit_losses", "other_provisions", "operating_expenses",
                    "profit_before_tax", "income_tax", "net_profit", "net_profit_parent")),
    ("Прибыльность и эффективность", ("total_income_yoy", *FIN_MARGINS)),
    ("Кредиты и средства клиентов", ("loans_to_customers", "client_funds", "loans_to_deposits", "due_from_banks", "due_to_banks", "cash_and_equivalents", "total_assets", "dividends_paid")),
    ("Капитал", ("equity_total", "equity_parent", "equity_to_assets", *CAPITAL)))
CLOSE = Decimal("1e-9")   # относительная погрешность при сверке формулы с расчётом агента


def _factor(unit: str) -> Decimal:
    """Во сколько раз умножить число отчёта, чтобы получить млн ₽. Проценты (нормативы капитала) остаются процентами."""
    return Decimal(1) if unit == "%" else UNIT_MULTIPLIERS[unit] / MILLION


def _mln(number: Decimal, unit: str) -> Decimal:
    return number / MILLION if unit == MONEY_UNIT else number


class Workbook:
    def __init__(self, d: Dossier, path: Path) -> None:
        self.d, self.book = d, xlsxwriter.Workbook(str(path), {"default_date_format": "dd.mm.yyyy"})
        self.book.set_calc_mode("auto")
        self.items = line_items()
        font = {"font_name": "Arial", "font_size": 10, "valign": "top"}
        self.formats = {name: self.book.add_format({**font, **more}) for name, more in {
            "text": {}, "wrap": {"text_wrap": True}, "head": {"bold": True, "bg_color": "#F3F6FA", "text_wrap": True, "bottom": 1},
            "title": {"bold": True, "font_size": 14}, "note": {"font_color": "#5C5C5C", "text_wrap": True}, "link": {"font_color": "#1B62B5", "underline": 1},
            "input": {"font_color": "#0000FF", "num_format": "#,##0.0##;-#,##0.0##;0"}, "multiplier": {"font_color": "#0000FF", "num_format": "General"},
            "money": {"num_format": "#,##0.0;-#,##0.0;0.0"}, "%": {"num_format": '0.0"%"'}, "x": {"num_format": '0.00"x"'}, "дн.": {"num_format": '0" дн."'},
            "cross": {"num_format": "#,##0.0;-#,##0.0;0.0", "font_color": "#008000"}, "cross%": {"num_format": '0.0"%"', "font_color": "#008000"},
            "crossx": {"num_format": '0.00"x"', "font_color": "#008000"}, "crossдн.": {"num_format": '0" дн."', "font_color": "#008000"},
            "year": {"bold": True, "bg_color": "#F3F6FA", "align": "right", "bottom": 1}}.items()}
        self.sheets = {name: self.book.add_worksheet(name) for name in (KEY, SECTOR, CALC, SOURCE, MARKET, CHECKS, DOCS)}
        self.cells: dict[int, tuple[str, Decimal, tuple]] = {}      # id исходной строки → ячейка, млн руб., (начало, конец)
        self.done: dict[tuple[str, Period], tuple[str, Decimal] | None] = {}   # расчёт → ячейка и значение
        self.market_cell: tuple[str, Decimal] | None = None
        self.next = 3   # первая свободная строка листа «Расчёты»
        self.replaced: list[str] = []   # формулы, которые не удалось подтвердить

    # ---------- Исходные цифры ----------

    def sources(self) -> None:
        sheet, f = self.sheets[SOURCE], self.formats
        sheet.write(0, 0, "Исходные цифры из отчётности", f["title"])
        sheet.write(1, 0, "Синим — перенесено из отчёта как есть. «млн ₽» считает формула: расходы и выплаты здесь без минуса." + (" Нормативы капитала — в процентах." if self.d.financial else ""), f["text"])
        heads = ("статья", "как названа в отчёте", "с", "по", "значение в отчёте", "единица", "множитель", "млн ₽", "документ", "место", "проверка", "№ в базе")
        for c, head in enumerate(heads):
            sheet.write(3, c, head, f["head"])
        order = {k: i for i, k in enumerate(self.items)}
        rows = sorted(self.d.rows, key=lambda r: (order.get(r["item_id"], 999), r["period_end"], r["period_start"] or "", r["id"]))
        for n, row in enumerate(rows, 4):
            item, raw = self.items[row["item_id"]], Decimal(row["value"])
            factor = _factor(row["unit"])
            number = (abs(raw) if item["sign"] == "outflow" else raw) * factor
            sheet.write_string(n, 0, item["name"], f["text"])
            sheet.write_string(n, 1, row["original_name"] or "", f["text"])
            for c, day in ((2, row["period_start"]), (3, row["period_end"])):
                sheet.write_string(n, c, ".".join(reversed(day.split("-"))) if day else "", f["text"])
            sheet.write_number(n, 4, float(raw), f["input"])
            sheet.write_string(n, 5, row["unit"], f["text"])
            sheet.write_number(n, 6, float(factor), f["multiplier"])
            a, b = xl_rowcol_to_cell(n, 4), xl_rowcol_to_cell(n, 6)
            sheet.write_formula(n, 7, f"=ABS({a})*{b}" if item["sign"] == "outflow" else f"={a}*{b}", f["money"], float(number))
            title = report_title({"url": row["url"], "period_type": row["doc_kind"], "period_end": row["doc_end"]})
            page = re.sub(r"\D", "", row["location"] or "")
            if row["url"].startswith("https://") and len(row["url"]) < 2000:
                sheet.write_url(n, 8, row["url"] + (f"#page={page}" if page and row["url"].lower().endswith(".pdf") else ""), f["link"], title)
            else:
                sheet.write_string(n, 8, title, f["text"])
            sheet.write_string(n, 9, row["location"] or "", f["text"])
            sheet.write_string(n, 10, row["check_status"].replace("_", " "), f["text"])
            sheet.write_number(n, 11, row["id"], f["text"])
            self.cells[row["id"]] = (f"'{SOURCE}'!{xl_rowcol_to_cell(n, 7, True, True)}", number, (row["period_start"], row["period_end"]))
        for c, width in enumerate((34, 44, 11, 11, 16, 10, 10, 14, 30, 10, 16, 9)):
            sheet.set_column(c, c, width)
        sheet.freeze_panes(4, 1)
        sheet.autofilter(3, 0, 3 + len(rows), len(heads) - 1)

    def market(self) -> None:
        sheet, f, quote = self.sheets[MARKET], self.formats, self.d.quote
        sheet.write(0, 0, "Цена и капитализация", f["title"])
        sheet.set_column(0, 0, 30)
        sheet.set_column(1, 5, 18)
        if quote is None:
            sheet.write(2, 0, self.d.quote_note, f["text"])
            return
        for c, head in enumerate(("акции", "дата цены", "цена закрытия, ₽", "выпущено, шт.", "капитализация, млн ₽", "источник")):
            sheet.write(2, c, head, f["head"])
        for n, s in enumerate(quote.shares, 3):
            sheet.write(n, 0, "обыкновенные" if s.kind == "common" else "привилегированные", f["text"])
            sheet.write(n, 1, f"{s.day:%d.%m.%Y}", f["text"])
            sheet.write_number(n, 2, float(s.price), f["multiplier"])
            sheet.write_number(n, 3, float(s.count), self.formats["input"])
            sheet.write_formula(n, 4, f"=C{n + 1}*D{n + 1}/1000000", f["money"], float(s.price * s.count / MILLION))
            sheet.write(n, 5, "Мосбиржа, TQBR", f["text"])
        last = 3 + len(quote.shares)
        total = quote.market_cap / MILLION
        sheet.write(last, 0, "Всего", f["head"])
        sheet.write_formula(last, 4, f"=SUM(E4:E{last})", f["money"], float(total))
        self.market_cell = (f"'{MARKET}'!$E${last + 1}", total)

    # ---------- Расчёты ----------

    def _source_term(self, prepared: Prepared, rule: PeriodRule, period: Period) -> tuple[str, Decimal] | None:
        """Вход из исходных строк: одна ячейка, (начало + конец) / 2 или год + с начала года − прошлый год."""
        groups: dict[tuple, tuple[str, Decimal]] = {}
        for number in prepared.source_ids:
            if number not in self.cells:
                return None
            cell, amount, dates = self.cells[number]
            if groups.setdefault(dates, (cell, amount))[1] != amount:   # платёж разбит по разделам отчёта: складывать наугад нельзя
                return None
        parts = sorted(groups.items(), key=lambda g: (g[0][1], g[0][0] or ""))
        if len(parts) == 1:
            return parts[0][1]
        if rule is PeriodRule.AVERAGE and len(parts) == 2:
            (a, x), (b, y) = parts[0][1], parts[1][1]
            return f"(({a}+{b})/2)", (x + y) / 2
        return self._ltm([g[1] for g in self._ltm_order(parts, period)])

    @staticmethod
    def _ltm_order(parts: list, period: Period) -> list:
        """Год (t−1), с начала года (t), с начала года (t−1) — в этом порядке, иначе пусто."""
        year = period.end.year
        wanted = ((f"{year - 1}-01-01", f"{year - 1}-12-31"), (f"{year}-01-01", str(period.end)), (f"{year - 1}-01-01", str(period.end.replace(year=year - 1))))
        found = dict(parts)
        return [(w, found[w]) for w in wanted] if set(found) == set(wanted) else []

    @staticmethod
    def _ltm(terms: list[tuple[str, Decimal]]) -> tuple[str, Decimal] | None:
        # 12 месяцев = год(t−1) + с начала года(t) − с начала года(t−1)
        return (f"({terms[0][0]}+{terms[1][0]}-{terms[2][0]})", terms[0][1] + terms[1][1] - terms[2][1]) if len(terms) == 3 else None

    def _term(self, name: str, prepared: Prepared, rule: PeriodRule, period: Period, unit: str) -> tuple[str, Decimal] | None:
        """Один вход формулы: текст для Excel и его значение."""
        if name == "market_cap":
            return self.market_cell
        if prepared.value == 0 and any("повторно не вычитается" in n for n in prepared.notes):
            return "0", Decimal(0)   # платёж уже внутри операционного потока
        if prepared.calculations:
            parts = [self.calculation(c) for c in prepared.calculations]
            if len(parts) == 2 and parts[0] is None and rule is not PeriodRule.AVERAGE:
                parts = parts[1:]   # основной показатель не определён, взят резервный (например, номинальная ставка налога)
            if None in parts:
                return None
            if len(parts) == 1:
                return parts[0]
            if rule is PeriodRule.AVERAGE and len(parts) == 2:
                return f"(({parts[0][0]}+{parts[1][0]})/2)", (parts[0][1] + parts[1][1]) / 2
            return self._ltm(parts)
        if prepared.source_ids:
            return self._source_term(prepared, rule, period)
        return (repr(float(prepared.value)), prepared.value) if prepared.value is not None else None   # допущение из настроек, например ставка налога

    def calculation(self, c: Calculation) -> tuple[str, Decimal] | None:
        """Строка листа «Расчёты» (входы раньше неё). Возвращает ячейку с результатом; не рассчитан — None."""
        d, key = get(c.result.metric_id), (c.result.metric_id, c.period)
        if key in self.done:
            return self.done[key]
        if c.result.value is None:
            self.done[key] = None
            return None
        number, terms, fine = _mln(c.result.value, d.unit), {}, True
        rules = {**d.inputs, **d.optional_inputs}
        for name, prepared in c.inputs.items():
            if prepared.value is None:   # необязательной строки в отчёте нет
                terms[name] = ("0", Decimal(0))
                continue
            item = d.input_items.get(name, name)
            unit = REGISTRY[item].unit if item in REGISTRY else d.input_units.get(name, MONEY_UNIT)
            term, expected = self._term(item, prepared, rules[name], c.period, unit), _mln(prepared.value, unit)
            if term is None or abs(term[1] - expected) > CLOSE * max(abs(expected), Decimal(1)):
                term, fine = (repr(float(expected)), expected), False   # состав входа формулой не передать: ставим число
            terms[name] = term
        pattern = d.expression.replace("−", "-").replace("×", "*").replace("100%", "100")
        formula = pattern.format_map({k: v[0] for k, v in terms.items()})
        exact = pattern.replace("^", "**").format_map({k: f"({float(v[1])!r})" for k, v in terms.items()})
        try:
            right = abs(Decimal(eval(exact, {"__builtins__": {}})) - number) <= Decimal("1e-6") * max(abs(number), Decimal(1))   # шаблон — из нашего реестра
        except (ArithmeticError, TypeError, SyntaxError):
            right = False
        row, self.next = self.next, self.next + 1
        sheet, f = self.sheets[CALC], self.formats
        style = f["money"] if d.unit == MONEY_UNIT else f[d.unit]
        sheet.write_string(row, 0, d.name, f["text"])
        sheet.write_string(row, 1, period_name(c.period) if d.result_period is not PeriodRule.AT_DATE else f"на {c.period.end:%d.%m.%Y}", f["text"])
        if right:
            sheet.write_formula(row, 2, "=" + formula, style, float(number))
        else:
            sheet.write_number(row, 2, float(number), style)
            self.replaced.append(f"{d.name}, {period_name(c.period)}")
        sheet.write_string(row, 3, "млн ₽" if d.unit == MONEY_UNIT else d.unit, f["text"])
        for column, text in ((4, d.formula), (5, c.result.explanation or ""), (6, "" if right and fine else "часть входов вставлена числом" if right else "число посчитал агент, формулой не передать"),
                             (7, d.meaning), (8, d.limitations)):
            sheet.write_string(row, column, text, f["text"])
        self.done[key] = (f"'{CALC}'!{xl_rowcol_to_cell(row, 2, True, True)}", number)
        return self.done[key]

    def calculations(self) -> None:
        sheet, f = self.sheets[CALC], self.formats
        sheet.write(0, 0, "Расчёты: каждая цифра — формула со ссылкой на исходные строки", f["title"])
        for c, head in enumerate(("показатель", "период", "значение", "единица", "формула словами", "подстановка", "пометка", "что показывает", "ограничения")):
            sheet.write(2, c, head, f["head"])
        for c, width in enumerate((44, 26, 15, 9, 60, 60, 24, 60, 60)):
            sheet.set_column(c, c, width)
        sheet.freeze_panes(3, 1)

    # ---------- Сводная таблица ----------

    def _direct(self, item: str, period: Period) -> tuple[str, Decimal] | None:
        """Статья отчёта без расчёта: ссылка на исходную строку."""
        d = self.d
        prepared = d.engine._stock(item, period.end) if self.items[item]["value_kind"] == "stock" else d.engine._flow(item, period)
        rule = PeriodRule.AT_DATE if self.items[item]["value_kind"] == "stock" else PeriodRule.FLOW
        return self._source_term(prepared, rule, period) if prepared.value is not None and prepared.source_ids else None

    def key(self) -> None:
        d, sheet, f = self.d, self.sheets[KEY], self.formats
        sheet.write(0, 0, f"{d.company['name']} ({d.ticker}): показатели за {period_name(d.period)} и историю", f["title"])
        sheet.write(1, 0, "Суммы — млн ₽. Зелёным — ссылки на другие листы файла. Пустая ячейка: в отчётах нет нужной строки или показатель не имеет смысла.", f["text"])
        columns, row = d.columns, 3
        sheet.set_column(0, 0, 46)
        sheet.set_column(1, len(columns), 13)
        sheet.set_column(len(columns) + 1, len(columns) + 1, 80)   # формула словами: справа, чтобы не мешать смотреть годы подряд
        for title, metrics in FIN_SECTIONS if d.financial else SECTIONS:
            sheet.write(row, 0, title, f["head"])
            for c, (label, _) in enumerate(columns, 1):
                sheet.write(row, c, label, f["year"])
            sheet.write(row, len(columns) + 1, "формула", f["head"])
            row += 1
            for metric in metrics:
                if metric in REGISTRY and metric not in d.engine.allowed:
                    continue
                found = [self.calculation(d.engine.calculate(metric, p)) if metric in REGISTRY else self._direct(metric, p) for _, p in columns]
                if not any(found):
                    continue
                unit = unit_of(metric)
                sheet.write_string(row, 0, name_of(metric), f["text"])
                words = formula_of(metric)
                sheet.write_string(row, len(columns) + 1, get(metric).formula if words == FROM_REPORT and metric in REGISTRY else words, f["text"])
                for c, cell in enumerate(found, 1):
                    if cell:
                        sheet.write_formula(row, c, f"={cell[0]}", f["cross" + (unit if unit != MONEY_UNIT else "")], float(cell[1]))
                row += 1
            row += 1
        shown = {m: self.calculation(c) for m, c in d.multiples.items()}
        if any(shown.values()):
            sheet.write(row, 0, "Рыночная оценка", f["head"])
            sheet.write(row, 1, f"{d.quote.day:%d.%m.%Y}" if d.quote else "", f["year"])
            sheet.write(row, len(columns) + 1, "формула", f["head"])
            row += 1
            for metric, cell in shown.items():
                sheet.write_string(row, 0, get(metric).name, f["text"])
                sheet.write_string(row, len(columns) + 1, get(metric).formula, f["text"])
                if cell:
                    sheet.write_formula(row, 1, f"={cell[0]}", f["cross" + get(metric).unit], float(cell[1]))
                else:
                    sheet.write_string(row, 1, why_not(d.multiples[metric]), f["text"])
                row += 1
        sheet.freeze_panes(3, 1)

    # ---------- Сегменты и операционные показатели ----------

    def sector(self) -> None:
        """Сегменты: доля и рентабельность формулами, сумма сверена с выручкой группы. Операционные показатели — с фразой из источника."""
        d, sheet, f, row = self.d, self.sheets[SECTOR], self.formats, 0
        found, facts = d.sector.segments, d.sector.facts
        sheet.write(0, 0, "Сегменты и операционные показатели", f["title"])
        row = 2
        if found:
            name = found.result_name or "прибыль сегмента"
            sheet.write_url(row, 0, found.url, f["link"], f"{found.title}: сегменты за {period_name(found.period)}, млн ₽") if found.url.startswith("https://") else \
                sheet.write(row, 0, found.title, f["text"])
            row += 1
            heads = ("сегмент", "выручка от внешних покупателей", "то же годом ранее", "изменение, %", "доля в выручке, %", "вся выручка сегмента", "то же годом ранее",
                     name, "то же годом ранее", "рентабельность, %", "годом ранее, %")
            for c, head in enumerate(heads):
                sheet.write(row, c, head, f["head"])
            first, last = row + 2, row + 1 + len(found.lines)   # номера строк Excel
            for n, line in enumerate(found.lines, row + 1):
                sheet.write_string(n, 0, line.name, f["text"])
                for c, number in ((1, line.revenue), (2, line.revenue_before), (5, line.turnover), (6, line.turnover_before), (7, line.result), (8, line.result_before)):
                    if number is not None:
                        sheet.write_number(n, c, float(number / MILLION), f["input"])
                if line.revenue_before and line.revenue_before > 0 and line.revenue >= 0:
                    sheet.write_formula(n, 3, f"=(B{n + 1}/C{n + 1}-1)*100", f["%"], float((line.revenue / line.revenue_before - 1) * 100))
                sheet.write_formula(n, 4, f"=B{n + 1}/B${last + 1}*100", f["%"], float(found.share(line)))
                for c, margin, top, base in ((9, line.margin, "H", "F"), (10, line.margin_before, "I", "G")):
                    if margin is not None:
                        sheet.write_formula(n, c, f"={top}{n + 1}/{base}{n + 1}*100", f["%"], float(margin))
            row = last
            sheet.write(row, 0, "Сумма сегментов", f["head"])
            for c, name in ((1, "revenue"), (2, "revenue_before"), (7, "result"), (8, "result_before")):
                numbers = [getattr(line, name) for line in found.lines]
                if None not in numbers:
                    sheet.write_formula(row, c, f"=SUM({'ABCDEFGHI'[c]}{first}:{'ABCDEFGHI'[c]}{last})", f["money"], float(sum(numbers, Decimal(0)) / MILLION))
            whole = self._direct("revenue", found.period)
            if whole:
                sheet.write(row + 1, 0, "Выручка группы из отчёта о прибылях и убытках", f["text"])
                sheet.write_formula(row + 1, 1, f"={whole[0]}", f["cross"], float(whole[1]))
                gap = found.total / MILLION - whole[1]
                sheet.write(row + 2, 0, "Разница (допустимо округление)", f["text"])
                sheet.write_formula(row + 2, 1, f"=ROUND(B{row + 1}-B{row + 2},3)", f["money"], float(gap))
            row += 5
        if facts:
            sheet.write(row, 0, "Операционные показатели: как их раскрывает сама компания", f["head"])
            row += 1
            for c, head in enumerate(("показатель", "период", "значение", "единица", "годом ранее", "изменение", "источник", "строка или фраза источника")):
                sheet.write(row, c, head, f["head"])
            for n, fact in enumerate(facts, row + 1):
                sheet.write_string(n, 0, fact["name"], f["text"])
                sheet.write_string(n, 1, fact["period"], f["text"])
                sheet.write_number(n, 2, float(fact["value"]), f["input"])
                sheet.write_string(n, 3, fact["unit"], f["text"])
                if fact["value_before"] is not None:
                    sheet.write_number(n, 4, float(fact["value_before"]), f["input"])
                sheet.write_string(n, 5, movement(fact), f["text"])
                page = re.sub(r"\D", "", fact["location"])
                if fact["url"].startswith("https://"):
                    sheet.write_url(n, 6, fact["url"] + (f"#page={page}" if page else ""), f["link"], "открыть" + (f", {fact['location']}" if page else ""))
                sheet.write_string(n, 7, fact["quote"], f["text"])
        if not found and not facts:
            sheet.write(row, 0, "Прибыль по сегментам банков и бирж агент пока не разбирает, а операционных показателей в последних релизах компании не нашлось." if d.financial else
                        "Компания не раскрывает сегменты, а операционных показателей в её последних релизах не нашлось.", f["text"])
        for c, width in enumerate((48, 20, 16, 14, 16, 18, 18, 18, 18, 16, 14)):
            sheet.set_column(c, c, width)

    # ---------- Проверки и источники ----------

    def checks(self) -> None:
        """Равенства отчётности по показанным периодам: слева сумма, справа итог, разница — формулой."""
        d, sheet, f = self.d, self.sheets[CHECKS], self.formats
        sheet.write(0, 0, "Проверка: сходятся ли цифры внутри отчётности", f["title"])
        sheet.write(1, 0, "Допуск — только округление: по половине единицы отчёта на каждую строку равенства.", f["text"])
        for c, head in enumerate(("равенство", "период", "слева, млн ₽", "справа, млн ₽", "разница", "допуск", "итог")):
            sheet.write(3, c, head, f["head"])
        row = 4
        # до чего округлён отчёт: до единицы или, если суммы напечатаны с десятыми, до десятой
        tenths = {r["document_id"] for r in d.rows if r["unit"] != "%" and "." in r["value"]}
        steps = {r["id"]: _factor(r["unit"]) / (10 if r["document_id"] in tenths else 1) for r in d.rows}
        own = [(accounting.FINANCIAL_RULES, None)] if d.financial else [(accounting.BALANCE_RULES, False), (accounting.FLOW_RULES, True)]
        for rules, flow in [((rule,), is_flow if is_flow is not None else not is_stock(self.items[rule.total])) for group, is_flow in own for rule in group]:
            for rule in rules:
                if "cash_opening" in [n for _, n in rule.terms]:
                    continue   # остатки денег из отчёта о движении средств проверяются при чтении отчёта и в базе не хранятся
                for label, p in d.columns:
                    parts = {n: self._direct(n, p) for n in (*[n for _, n in rule.terms], rule.total)}
                    parts = {n: cell for n, cell in parts.items() if cell or n not in rule.optional}   # такой строки у большинства компаний нет
                    terms = [(sign, n) for sign, n in rule.terms if n in parts]
                    if None in parts.values():
                        continue
                    left = "".join(f"{'+' if sign > 0 else '-'}{parts[n][0]}" for sign, n in terms)
                    total = sum((sign * parts[n][1] for sign, n in terms), Decimal(0))
                    ids = [i for n in parts for i in (d.engine._flow(n, p) if flow else d.engine._stock(n, p.end)).source_ids]
                    allowed = max(steps[i] for i in ids) * len(parts) / 2
                    sheet.write_string(row, 0, rule.name, f["text"])
                    sheet.write_string(row, 1, label if flow else f"{p.end:%d.%m.%Y}", f["text"])
                    sheet.write_formula(row, 2, "=" + left.lstrip("+"), f["money"], float(total))
                    sheet.write_formula(row, 3, f"={parts[rule.total][0]}", f["cross"], float(parts[rule.total][1]))
                    gap = total - parts[rule.total][1]
                    sheet.write_formula(row, 4, f"=ROUND(C{row + 1}-D{row + 1},3)", f["money"], float(gap))
                    sheet.write_number(row, 5, float(allowed), f["multiplier"])
                    sheet.write_formula(row, 6, f'=IF(ABS(E{row + 1})<=F{row + 1},"сошлось","не сошлось")', f["text"], "сошлось" if abs(gap) <= allowed else "не сошлось")
                    row += 1
        self._bridges(row + 1)
        for c, width in enumerate((62, 14, 16, 16, 16, 16, 24, 16, 16, 16, 30)):
            sheet.set_column(c, c, width)
        sheet.freeze_panes(4, 0)

    def _place(self, name: str, period: Period) -> tuple[str, Decimal] | None:
        """Ячейка статьи или показателя, уже посчитанного на листе «Расчёты»."""
        return self._direct(name, period) if name in self.items else self.calculation(self.d.engine.calculate(name, period))

    def _bridges(self, row: int) -> None:
        """Что связывает баланс с прибылью и деньгами: «прочее» — то, чего они не объясняют."""
        d, sheet, f = self.d, self.sheets[CHECKS], self.formats
        for kind in bridges.SHAPES:
            found = [(label, b) for label, p in d.columns if (b := bridges.bridge(d.engine, kind, p))]
            if not found or kind == "debt" and d.bank:
                continue
            _, stock, needed, optional = bridges.SHAPES[kind]
            names = [n for n, _ in (*needed, *optional)]
            title = {"cash": "Деньги: баланс против отчёта о движении средств (прочее должно быть нулевым, кроме денег выбывающих подразделений)",
                     "equity": "Капитал: что его изменило (прочее — выпуск и выкуп акций, переоценка, ещё не выплаченные дивиденды)",
                     "debt": "Чистый долг: что его изменило (прочее — покупка компаний, обмен долга на акции, проценты к уплате, курс)"}[kind]
            for c, head in enumerate((title, "период", "на начало года, млн ₽", *(name_of(n) for n in names), "на конец, млн ₽", "прочее, млн ₽")):
                sheet.write(row, c, head, f["head"])
            for label, b in found:
                row += 1
                cells = [(self._place(stock, fiscal(b.period.end.year - 1)), 1)]
                known = {n: sign for n, sign, _ in b.moves}
                cells += [(self._place(n, b.period) if n in known else None, known.get(n, 0)) for n in names]
                last = self._place(stock, b.period)
                sheet.write_string(row, 0, b.name, f["text"])
                sheet.write_string(row, 1, label, f["text"])
                terms = []
                for c, (cell, sign) in enumerate(cells, 2):
                    if cell:
                        sheet.write_formula(row, c, f"={cell[0]}", f["cross"], float(cell[1]))
                        terms.append(f"{'-' if sign > 0 else '+'}{xl_rowcol_to_cell(row, c)}")
                end = 2 + len(cells)
                sheet.write_formula(row, end, f"={last[0]}", f["cross"], float(last[1]))
                sheet.write_formula(row, end + 1, f"={xl_rowcol_to_cell(row, end)}{''.join(terms)}", f["money"], float(b.other / MILLION))
            row += 2

    def documents(self) -> None:
        sheet, f = self.sheets[DOCS], self.formats
        sheet.write(0, 0, "Откуда взяты цифры", f["title"])
        for c, head in enumerate(("документ", "на сайте компании с", "страницы", "ссылка")):
            sheet.write(2, c, head, f["head"])
        for n, doc in enumerate(self.d.documents, 3):
            sheet.write_string(n, 0, doc.title, f["text"])
            sheet.write_string(n, 1, ".".join(reversed(doc.published.split("-"))) if doc.published else "", f["text"])
            sheet.write_string(n, 2, ", ".join(doc.pages), f["text"])
            if doc.url.startswith("https://"):
                sheet.write_url(n, 3, doc.url, f["link"], "открыть")
        for c, width in enumerate((40, 20, 60, 12)):
            sheet.set_column(c, c, width)


def build(d: Dossier, path: Path) -> list[str]:
    """Пишет файл; возвращает показатели, для которых формулу подтвердить не удалось."""
    w = Workbook(d, path)
    w.sources()
    w.market()
    w.calculations()
    w.key()
    w.sector()
    w.checks()
    w.documents()
    w.book.close()
    return w.replaced

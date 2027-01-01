"""Обработка одного отчёта МСФО: PDF или таблицы Excel → извлечение → проверки → база. Одинакова для всех компаний."""

import hashlib
import re
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from pathlib import Path

from agent.analysis import disclosures
from agent.checks import accounting
from agent import db
from agent.config import is_stock, items_for, line_items
from agent.extract import discontinued, financial, notes
from agent.extract.llm import LLMError, Provider
from agent.extract.excel import read_excel, year_ago
from agent.extract.layout import NUMBER, in_tenths, label_totals, to_tenths, two_columns
from agent.extract.pdf_text import NOTE_INTEREST, Page, find_pages, flat, ocr, read_pdf, tidy
from agent.extract.statements import DEPRECIATION, ROW_END, Extracted, Rejected, extract, parse_number
from agent.metrics.data import UNIT_MULTIPLIERS, normalize_money

MONTHS = {"марта": 3, "июня": 6, "сентября": 9, "декабря": 12, "march": 3, "june": 6, "september": 9, "december": 12}
KINDS = {3: "Q1", 6: "H1", 9: "9M", 12: "FY"}
LAST_DAY = {3: 31, 6: 30, 9: 30, 12: 31}
# предлог не проверяем: на скане «(в миллионах» читается как «(8 миллионах»
UNITS = {r"миллиардах|млрд\.? ?руб|billions of (?:russian )?rou?bles": "млрд руб.", r"тысячах|тыс\.? ?руб|thousands of (?:russian )?rou?bles": "тыс. руб.", r"миллионах|млн\.? ?руб|millions of (?:russian )?rou?bles": "млн руб."}
FOREIGN = r"(?:тысячах|миллионах|миллиардах|тыс\.?|млн\.?|млрд\.?) (?:долл|евро|юан)|(?:thousands|millions|billions) of (?:us |u\.s\. )?(?:dollar|euro|yuan)"
# сокращённая версия отчёта для публикации: часть форм и строк компания вправе не показывать
DISCLOSED = r"(?:раскрываем|обобщенн)\w+ (?:[\w-]+ ){0,3}консолидированн\w+ (?:[\w-]+ ){0,3}финансов\w+ отчетност"
WIDE_DEPRECIATION = r"внеоборотных активов"   # вместе с контентом и прочим, что в EBITDA не прибавляется
RETRY_DPI = 400   # повторное распознавание страницы скана, если равенство не сошлось


@dataclass(frozen=True)
class Driver:
    """Строка отчёта, заметно изменившая прибыль, в единицах отчёта: доход > 0, расход < 0."""

    label: str
    now: Decimal
    before: Decimal
    operating: bool = False   # стоит выше операционной прибыли


@dataclass
class Report:
    """Результат обработки одного файла."""

    path: Path
    end: date
    unit: str
    rows: dict[str, Extracted]
    rejected: list[Rejected]
    checks: list[tuple[str, accounting.CheckResult]] = field(default_factory=list)
    ocr: bool = False
    tokens: int = 0
    notes: list[str] = field(default_factory=list)   # оговорки к отчёту
    drivers: list[Driver] = field(default_factory=list)
    findings: list[disclosures.Finding] = field(default_factory=list)   # тревожные места в тексте
    pages: list[Page] = field(default_factory=list)   # текст отчёта: по нему ищутся сегменты и описание бизнеса
    year_ago: dict[str, Decimal] = field(default_factory=dict)   # остатки на ту же дату прошлого года: есть только в таблицах Excel
    accounts: str = "corporate"   # чья отчётность: обычной компании или финансовой (банк, биржа)
    step: Decimal = Decimal("1")  # до чего округлены суммы: до единицы отчёта или до её десятой доли («1 698,6 млрд»)

    @property
    def kind(self) -> str:
        return KINDS[self.end.month]

    @property
    def missing_core(self) -> list[str]:
        return [k for k, v in items_for(self.accounts).items() if v.get("core") and k not in self.rows]


def detect_end(pages: list[Page]) -> date:
    """Отчётная дата — первая полная дата конца квартала в начале документа либо «за 2025 год»."""
    text = flat(" ".join(p.text for p in pages[:6]))
    dated = re.search(rf"(30|31) ({'|'.join(MONTHS)}) (20\d{{2}})", text)
    yearly = re.search(r"за (20\d{2}) год", text)
    if yearly and (not dated or yearly.start() < dated.start()):
        return date(int(yearly[1]), 12, 31)
    if not dated:   # в кратких формах дата бывает только цифрами: «30.09.2026»
        numeric = re.search(r"\b(30|31)\.(03|06|09|12)\.(20\d{2})\b", text)
        if not numeric:
            raise ValueError("Не удалось определить отчётную дату")
        return date(int(numeric[3]), int(numeric[2]), LAST_DAY[int(numeric[2])])
    month = MONTHS[dated[2]]
    return date(int(dated[3]), month, LAST_DAY[month])


def detect_unit(*forms: list[Page]) -> str:
    """Единица — из первой формы, где она читается: в скане слово бывает испорчено («миллиарлах»), а в соседней форме цело."""
    texts = [flat(" ".join(p.text for p in pages)) for pages in forms]
    if any(re.search(FOREIGN, text) for text in texts):
        raise ValueError("Отчёт не в рублях — нужна рублёвая версия")
    found = next((units for text in texts if (units := {unit for pattern, unit in UNITS.items() if re.search(pattern, text)})), set())
    if len(found) != 1:
        raise ValueError(f"Не удалось однозначно определить единицу измерения: {found or 'не указана'}")
    return found.pop()


def process(path: Path, provider: Provider, accounts: str = "corporate") -> Report:
    """accounts — вид отчётности по отрасли компании (config.accounts_of): у банков и бирж свои статьи и свой разбор прибыли."""
    excel = path.suffix.lower() == ".xlsx"
    pages = read_excel(path) if excel else read_pdf(path)
    end = detect_end(pages)
    forms = find_pages(pages)
    empty = [name for name in ("balance", "income", "cash_flow") if not forms[name]]
    # отчёта о движении денег может не быть только в сокращённой версии; иначе это ошибка чтения. У банков из него нужны одни дивиденды
    if empty and not (empty == ["cash_flow"] and (accounts == "financial" or re.search(DISCLOSED, flat(" ".join(p.text for p in pages))))):
        raise ValueError(f"Не найдены формы: {', '.join(empty)}")
    unit, tenths = detect_unit(forms["balance"], forms["income"]), in_tenths([*forms["balance"], *forms["income"]])
    forms = {name: prepare(name, group, end, tenths=tenths) for name, group in forms.items()}
    report = Report(path, end, unit, {}, [], ocr=any(p.ocr for group in forms.values() for p in group), accounts=accounts)
    if accounts == "financial":
        return process_financial(report, pages, forms, provider, tenths)
    if excel:
        report.notes.append("Источник — официальные таблицы компании в Excel, а не полный отчёт с примечаниями; "
                            "кварталы ОПУ сложены с начала года")
    for source, group in forms.items():
        if not group:
            continue
        rows, rejected, tokens = extract(source, group, provider)
        report.rows |= {r.item_id: r for r in rows}
        report.rejected += rejected
        report.tokens += tokens
    # итог процентов в примечании бывает без подписи, но та же сумма часто есть в корректировках ОДДС;
    # амортизация в сокращённых отчётах стоит не в ОДДС, а отдельной строкой в отчёте о прибылях
    for item_id, source, words in (("interest_expense", "cash_flow", NOTE_INTEREST), ("d_and_a", "income", DEPRECIATION)):
        if item_id in report.rows or not any(re.search(words, flat(p.text)) for p in forms[source]):
            continue
        try:
            rows, _, tokens = extract(source, forms[source], provider, only={item_id})
        except LLMError:
            rows, tokens = [], 0   # вопрос дополнительный: его сбой не должен останавливать отчёт
        report.rows |= {r.item_id: r for r in rows}
        report.tokens += tokens
    report.rows |= notes.flow_depreciation(report.rows, pages, end) | notes.operating_impairment(report.rows, forms["income"], pages, end)
    report.rows |= named_depreciation(report, pages)
    if gone := discontinued.read(report.rows, forms["income"]):
        report.notes.append(discontinued.note(gone, report.rows.get("d_and_a"), end.year))
        report.rows |= gone
    report.rows |= proven_rows(report, forms)
    report.rows |= undivided(report, forms)
    if "interest_expense" not in report.rows and {"interest_expense_loans", "lease_interest_expense"} <= report.rows.keys():
        report.notes.append("Общего итога процентных расходов в отчёте нет: взята сумма процентов по займам и по аренде")
    if not forms["note_interest"] and "lease_interest_expense" not in report.rows:
        report.notes.append("В кратких формах нет примечания о процентах по аренде: показатели, где они нужны, не посчитаны")
    report.findings, report.pages = [] if excel else disclosures.find(pages), pages
    if excel:   # та же строка того же листа: число на отчётную дату обязано совпасть с уже прочитанным
        past, items = year_ago(path), line_items()
        report.year_ago = {k: past[place][1] for k, r in report.rows.items() if is_stock(items[k])
                           and (place := (r.page, r.line)) in past and past[place][0] == (r.current or 0)}
    report.checks = run_checks(report)
    if report.ocr:
        reread(report, forms, provider)
    report.drivers = profit_drivers(report, forms["income"])
    if not tenths:   # эти оговорки берут суммы прямо со страницы
        report.notes += fx_in_operating_profit(report, forms["income"]) + mixed_impairment(report, forms["income"]) + impairment_inside(report)
    return in_units(report) if tenths else report


def in_units(report: Report) -> Report:
    """Суммы с десятыми («1 698,6 млрд») читались и проверялись в целых десятых долях. Здесь они возвращаются к единице отчёта."""
    ten, printed = Decimal(10), line_items()

    def back(value: Decimal | None) -> Decimal | None:
        return None if value is None else value / ten
    report.rows = {k: r if printed[k].get("unit") else replace(r, current=back(r.current), previous=back(r.previous)) for k, r in report.rows.items()}
    report.drivers = [replace(d, now=d.now / ten, before=d.before / ten) for d in report.drivers]
    report.checks = [(column, replace(r, difference=back(r.difference))) for column, r in report.checks]
    report.step = 1 / ten
    return report


def process_financial(report: Report, pages: list[Page], forms: dict[str, list[Page]], provider: Provider, tenths: bool) -> Report:
    """Банк или биржа: баланс выбирает модель, отчёт о прибылях складывает Python, если сумма строк дала чистую прибыль."""
    items = items_for("financial")
    income = financial.read_income(forms["income"])
    if income is None:   # разобрать строки не удалось: хотя бы прибыль и налог, расходы и резервы попадут в список ненайденных
        print("  отчёт о прибылях: сумма строк не дала чистую прибыль, расходы и резервы не сложены", flush=True)
    asked = {"balance": {k for k, v in items.items() if v["source"] == "balance"}}
    if income is None:
        asked["income"] = {k for k, v in items.items() if v["source"] == "income"}
    if forms["cash_flow"]:
        asked["cash_flow"] = {k for k, v in items.items() if v["source"] == "cash_flow"}
    for source, wanted in asked.items():
        try:
            rows, rejected, tokens = extract(source, forms[source], provider, only=wanted)
        except LLMError:
            if source != "cash_flow":
                raise
            continue   # из движения денег нужны только дивиденды: без них отчёт остаётся полным
        report.rows |= {r.item_id: r for r in rows}
        report.rejected += rejected
        report.tokens += tokens
    report.rows |= income.rows if income else {}
    report.rows |= undivided(report, forms)
    report.rows |= financial.capital_ratios(pages, report.end)
    report.findings, report.pages, report.checks = disclosures.find(pages), pages, run_checks(report)
    if report.ocr:
        reread(report, forms, provider, tenths=tenths)
    if income:
        report.drivers = _strongest([Driver(*part) for part in income.parts if not re.search(financial.TAX, flat(part[0]))], report.rows["net_profit"])
    return in_units(report) if tenths else report


def proven_rows(report: Report, forms: dict[str, list[Page]]) -> dict[str, Extracted]:
    """Модель пропустила одну строку равенства (например, денежный поток от финансовой деятельности). Остальные строки говорят, каким это
    число должно быть; берём строку формы, где напечатаны именно такие числа в обеих колонках. Само число не вычисляется — только ищется."""
    found: dict[str, Extracted] = {}

    def search(item_id: str, wanted: list[Decimal]) -> bool:
        taken = {(r.page, r.line) for r in (report.rows | found).values()}
        for page in forms[line_items()[item_id]["source"]]:
            same = [r for r in discontinued.rows_of(page) if (page.number, r[0]) not in taken and all(w and abs(v - w) <= 2 for v, w in zip(r[2:], wanted))]
            if len(same) == 1:
                index, label, now, before = same[0]
                found[item_id] = Extracted(item_id, page.number, label, now, before, index)
                return True
        return False

    before_tax, tax = report.rows.get("profit_before_tax"), report.rows.get("income_tax")
    if "net_profit" not in report.rows and before_tax and tax and None not in (before_tax.current, before_tax.previous, tax.current, tax.previous):
        for sign in (-1, 1):   # налог печатают и как «205», и как «(205)»: верный знак — тот, при котором строка прибыли нашлась
            if search("net_profit", [before_tax.current + sign * tax.current, before_tax.previous + sign * tax.previous]):
                found["income_tax"] = replace(tax, current=-sign * tax.current, previous=-sign * tax.previous)
                break
    for rule in (*accounting.BALANCE_RULES, *(r for r in accounting.FLOW_RULES if r.id == "cash_movement")):
        rows = report.rows | found
        names = [name for _, name in rule.terms] + [rule.total]
        missing = [name for name in names if name not in rows]
        if len(missing) != 1 or any(None in (rows[n].current, rows[n].previous) for n in names if n in rows):
            continue
        signs = {name: sign for sign, name in rule.terms} | {rule.total: -1}   # Σ (знак × строка) − итог = 0
        wanted = [-signs[missing[0]] * sum(signs[n] * getattr(rows[n], column) for n in names if n in rows) for column in ("current", "previous")]
        search(missing[0], wanted)
    return found


def undivided(report: Report, forms: dict[str, list[Page]]) -> dict[str, Extracted]:
    """В форме нет доли других владельцев — значит, «Итого капитал» целиком принадлежит акционерам, и чистая прибыль тоже.
    Таблицы Excel сокращены: отсутствие строки о прибыли других владельцев там ничего не доказывает."""
    found = {}
    profit, share = report.rows.get("net_profit"), report.rows.get("net_profit_parent")
    if share and (not profit or (profit.current, profit.previous) != (share.current, share.previous)):
        return {}   # прибыль делится с другими владельцами — значит, и капитал тоже, даже если в кратком балансе об этом не сказано
    for whole, own, form in (("equity_total", "equity_parent", "balance"), ("net_profit", "net_profit_parent", "income")):
        if own in report.rows or whole not in report.rows or form == "income" and report.path.suffix.lower() == ".xlsx":
            continue
        if not any(re.search(r"неконтролир|меньшинств|non-controlling|minorit", flat(p.text)) for p in forms[form]):
            found[own] = replace(report.rows[whole], item_id=own)
    return found


def named_depreciation(report: Report, pages: list[Page]) -> dict[str, Extracted]:
    """«Амортизация внеоборотных активов» в ОДДС бывает шире нужной: в ней и контент, и лицензии. В EBITDA прибавляется амортизация основных
    средств, нематериальных активов и прав пользования, поэтому берём строку, где они названы, если она в отчёте одна и та же везде."""
    row = report.rows.get("d_and_a")
    if row is None or row.current is None or row.previous is None or not re.search(WIDE_DEPRECIATION, flat(row.label)) or "основных средств" in flat(row.label):
        return {}
    found: dict[tuple[Decimal, Decimal], Extracted] = {}
    for page in pages:
        if "пользовани" not in page.text or "мортизаци" not in page.text:
            continue
        lines = two_columns(page, report.end, strict=False).text.splitlines()
        for index, line in enumerate(lines):
            if not re.match(r"[аa]мортизация основных средств", flat(line)):   # первая буква бывает латинской
                continue
            block = lines[index:index + 4]
            numbers = next((n for text in block if len(n := [parse_number(x) for x in NUMBER.findall(text)]) >= 2), [])
            label = " ".join(NUMBER.sub(" ", " ".join(block)).split())
            named = re.match(r".*?нематериальн.*?прав\w* пользовани\w*", label, re.I)
            if named and len(numbers) == 2 and None not in numbers:
                now, before = (abs(n) for n in numbers)
                found.setdefault((now, before), Extracted("d_and_a", page.number, named[0], now, before, index))
    if len(found) != 1:
        return {}
    [((now, before), better)] = found.items()
    if not (0 < now <= abs(row.current) and 0 < before <= abs(row.previous)):
        return {}
    print(f"  амортизация: взята строка «{better.label}» ({now}), а не «{row.label}» ({abs(row.current)})", flush=True)
    return {"d_and_a": better}


def prepare(source: str, group: list[Page], end: date, *, tenths: bool = False) -> list[Page]:
    """Две колонки нужных периодов; в балансе — подписи у безымянных итогов разделов. tenths — суммы напечатаны с десятыми."""
    pages = [two_columns(to_tenths(page) if tenths else page, end, strict=not source.startswith("note")) for page in group]
    return [label_totals(page) for page in pages] if source == "balance" else pages


def reread(report: Report, forms: dict[str, list[Page]], provider: Provider, *, tenths: bool = False) -> None:
    """Скан: равенство не сошлось — распознаём страницы этой формы заново в другом разрешении.

    Числа не подбираются: новое чтение принимается, только если расхождений стало меньше."""
    def failed(checks: list) -> set[str]:
        return {name for _, r in checks if r.status == accounting.MISMATCH
                for name in [n for _, n in r.rule.terms] + [r.rule.total]}

    items = line_items()
    for source in ("balance", "income", "cash_flow"):
        wrong = [k for k in failed(report.checks) if items[k]["source"] == source]
        group = [p for p in forms[source] if p.ocr]
        if not wrong or not group:
            continue
        again = [replace(p, text=tidy(ocr(report.path, p.number, RETRY_DPI), scan=True)) for p in group]
        wanted = {k for k, v in items_for(report.accounts).items() if v["source"] == source}
        rows, _, tokens = extract(source, prepare(source, again, report.end, tenths=tenths), provider, only=wanted)
        report.tokens += tokens
        trial = replace(report, rows=report.rows | {r.item_id: r for r in rows})
        trial.checks = run_checks(trial)
        count = [sum(r.status == accounting.MISMATCH for _, r in checks) for checks in (report.checks, trial.checks)]
        if count[1] < count[0]:
            changed = [items[k]["name"] for k, r in trial.rows.items() if k in report.rows
                       and (r.current, r.previous) != (report.rows[k].current, report.rows[k].previous)]
            report.rows, report.checks = trial.rows, trial.checks
            report.notes.append(f"Скан прочитан повторно, исправлено чтение статей: {', '.join(changed) or 'добавлены недостающие'}")


def profit_drivers(report: Report, pages: list[Page]) -> list[Driver]:
    """Строки ОПУ, сильнее всего изменившие чистую прибыль (не меньше пятой части её изменения).

    Знак приводится к одному смыслу: доход > 0, расход < 0. Правильность разбора проверяется: сумма всех строк
    без промежуточных итогов должна дать чистую прибыль в обеих колонках, иначе ничего не показываем."""
    profit, revenue = report.rows.get("net_profit"), report.rows.get("revenue")
    page = next((p for p in pages if profit and revenue and p.number == profit.page == revenue.page), None)
    if page is None or None in (profit.current, profit.previous):
        return []
    totals = {r.line for k, r in report.rows.items() if r.page == page.number and k in (
        "gross_profit", "operating_profit", "profit_before_tax")}
    operating = report.rows.get("operating_profit")
    border = operating.line if operating and operating.page == page.number else 0
    found, pending, sign = [], [], None
    for index, line in enumerate(page.text.splitlines()[:profit.line]):
        if index < revenue.line:
            continue
        numbers = [parse_number(n) for n in NUMBER.findall(line)][-2:]
        words = " ".join(NUMBER.sub(" ", line).split())
        if len(numbers) < 2 or not ROW_END.search(line):
            pending = [*pending, words][-2:] if words else []
            continue
        # продолжение подписи начинается со строчной буквы или совсем короткое
        name = " ".join([*pending, words]) if words[:1].islower() or words[:1] == "«" or len(words) < 12 else words
        name, pending = re.sub(r"\b([ГПРД]) (?=[а-я]{4})", r"\1", name).strip(), []
        if index in totals or re.search(discontinued.GOING, flat(name)) and not re.search(discontinued.GONE, flat(name)):
            continue   # прибыль продолжающейся деятельности — промежуточный итог
        now, before = (n or Decimal("0") for n in numbers)
        if index != revenue.line:
            if sign is None:   # первая строка после выручки — себестоимость или расходы: по ней видно, как пишут расход
                sign = -1 if (now or before) > 0 else 1
            now, before = now * sign, before * sign
        if flat(name).startswith("итого") and any(len(found) > n and abs(sum(d.now for d in found[-n:]) - now) <= n and
                                                  abs(sum(d.before for d in found[-n:]) - before) <= n for n in range(2, 7)):
            continue   # итог нескольких строк выше: сами строки уже учтены
        found.append(Driver(name, now, before, index < border))
    # расходы выше операционной прибыли бывают без скобок, а ниже неё — в скобках (Роснефть): тогда нижнюю часть читаем с обратным знаком
    for turn in (1, -1):
        rows = [d if d.operating else replace(d, now=d.now * turn, before=d.before * turn) for d in found]
        if all(abs(sum(getattr(d, column) for d in rows) - total) <= Decimal(len(rows) + 1) / 2
               for column, total in (("now", profit.current), ("before", profit.previous))):
            return _strongest(rows, profit)
    return []


def _strongest(found: list[Driver], profit: Extracted) -> list[Driver]:
    """Не больше трёх строк, давших хотя бы пятую часть изменения чистой прибыли."""
    least = abs(profit.current - profit.previous) / 5
    # налог — следствие прибыли, а не причина
    found = [d for d in found if abs(d.now - d.before) >= least and "налог на прибыль" not in flat(d.label)
             and "налогу на прибыль" not in flat(d.label)]
    return sorted(found, key=lambda d: -abs(d.now - d.before))[:3]


def mixed_impairment(report: Report, pages: list[Page]) -> list[str]:
    """Обесценение одной строкой с другими расходами: в EBITDA не возвращаем, но предупреждаем."""
    for page in pages:
        lines = page.text.splitlines()
        for index, line in enumerate(lines):
            for row in lines[index:index + 3] if "обесценени" in flat(line) else []:
                numbers = [parse_number(n) for n in NUMBER.findall(row)][-2:]
                if len(numbers) == 2 and numbers[0] and ROW_END.search(row):
                    label = flat(" ".join(lines[index:lines.index(row, index) + 1]))
                    if re.search(r"обесценени.*\bи (другие|прочие)", label):
                        return [f"Обесценение показано вместе с другими расходами ({abs(numbers[0] or 0):,} {report.unit}) "
                                "и в EBITDA не возвращено: без него EBITDA была бы выше".replace(",", " ", 1)]
                    break
    return []


def impairment_inside(report: Report) -> list[str]:
    """Амортизация и обесценение одной строкой: списания попадают в EBITDA вместе с амортизацией. Говорим, если эта строка сильно изменилась:
    иначе непонятно, почему EBITDA выросла намного больше операционной прибыли."""
    row, profit = report.rows.get("d_and_a"), report.rows.get("operating_profit")
    if not row or not profit or not re.search(r"обесценени|impairment", flat(row.label)) or None in (row.current, row.previous, profit.current, profit.previous):
        return []
    now, before = abs(row.current), abs(row.previous)
    change, whole = now - before, now - before + profit.current - profit.previous
    if not before or abs(change) < before / 5 or abs(change) < abs(whole) / 2:   # изменилась меньше чем на 20% или объясняет меньше половины
        return []
    said = [f"{v:,}".replace(",", " ") for v in (now, before)]
    return [f"Обесценение активов и амортизация показаны в отчёте одной строкой: {said[0]} {report.unit} за этот период и {said[1]} {report.unit} "
            f"за тот же период {report.end.year - 1} года. EBITDA считается до этой строки, поэтому изменилась не так, как операционная прибыль"]


def fx_in_operating_profit(report: Report, pages: list[Page]) -> list[str]:
    """Курсовые разницы выше строки операционной прибыли попадают в EBITDA — об этом нужна оговорка."""
    profit = report.rows.get("operating_profit")
    page = next((p for p in pages if profit and p.number == profit.page), None)
    if page is None:
        return []
    lines = page.text.splitlines()[:profit.line]
    for index, line in enumerate(lines):
        if "курсов" in flat(line):
            for row in lines[index:index + 3]:   # подпись бывает в две-три строки
                numbers = [parse_number(n) for n in NUMBER.findall(row)][-2:]
                if len(numbers) == 2 and ROW_END.search(row):
                    now, before = (f"{n:,}".replace(",", " ") if n is not None else "—" for n in numbers)
                    return [f"Курсовые разницы входят в операционную прибыль и EBITDA: {now} {report.unit} "
                            f"({report.end.year - 1}: {before})".replace("-", "−")]
    return []


def columns(report: Report) -> dict[str, dict[str, Decimal | None]]:
    """Значения двух колонок со знаками по словарю статей (расходы — положительные), в единицах отчёта."""
    items = line_items()

    def normal(item_id: str, value: Decimal | None) -> Decimal | None:
        return abs(value) if value is not None and items[item_id]["sign"] == "outflow" else value

    return {"current": {k: normal(k, r.current) for k, r in report.rows.items()},
            "previous": {k: normal(k, r.previous) for k, r in report.rows.items()},
            **({"year_ago": {k: normal(k, v) for k, v in report.year_ago.items()}} if report.year_ago else {})}


def run_checks(report: Report) -> list[tuple[str, accounting.CheckResult]]:
    rules = accounting.FINANCIAL_RULES if report.accounts == "financial" else accounting.BALANCE_RULES + accounting.FLOW_RULES
    if report.accounts != "financial" and "held_for_resale_result" in report.rows:   # часть прибыли дал прекращённый бизнес
        rules = tuple(accounting.WITH_DISCONTINUED if r.id == "net_profit" else r for r in rules)
    return [(column, r) for column, values in columns(report).items() for r in accounting.check_all(rules, values)]


def _statuses(report: Report, column: str) -> dict[str, str]:
    """Статья из несошедшегося равенства — «расхождение» и в расчёты не идёт.

    Текст PDF сверен дословно, поэтому остальное — «проверено_авто». Для скана дословная сверка доказывает
    меньше (цифру могло исказить распознавание), поэтому там нужна подтверждающая проверка равенством."""
    status = {k: "не_проверено" if report.ocr else "проверено_авто" for k in report.rows}
    results = [r for name, r in report.checks if name == column]
    for wanted, value in ((accounting.OK, "проверено_авто"), (accounting.MISMATCH, "расхождение")):
        for r in results:
            if r.status == wanted:
                for name in [n for _, n in r.rule.terms] + [r.rule.total]:
                    if name in status:
                        status[name] = value
    return status


def _cash_section(report: Report, row: Extracted) -> str | None:
    """Раздел ОДДС — по положению строки относительно итогов разделов."""
    if line_items()[row.item_id]["statement"] != "cash_flow" or row.item_id != "interest_paid":
        return None
    place = (row.page, row.line)
    for total, section in (("cfo", "operating"), ("cfi", "investing"), ("cff", "financing")):
        if total in report.rows and place <= (report.rows[total].page, report.rows[total].line):
            return section
    return None


def save(conn: sqlite3.Connection, company_id: int, report: Report, *, url: str, source: str) -> int:
    """Записывает документ и значения. Повторная обработка того же файла ничего не дублирует."""
    sha = hashlib.sha256(report.path.read_bytes()).hexdigest()
    known = conn.execute("SELECT id FROM documents WHERE sha256 = ? AND company_id = ?", (sha, company_id)).fetchone()
    if known and conn.execute("SELECT 1 FROM source_values WHERE document_id = ?", (known["id"],)).fetchone():
        return known["id"]
    items, year = line_items(), report.end.year
    place = "лист" if report.path.suffix.lower() == ".xlsx" else "стр."
    start = date(year, 1, 1)
    with conn:
        document_id = known["id"] if known else conn.execute(
            "INSERT INTO documents (company_id, url, sha256, title, doc_type, standard, period_start, period_end, "
            "period_type, status, source, local_path) VALUES (?, ?, ?, ?, 'ifrs', 'IFRS', ?, ?, ?, 'extracted', ?, ?)",
            (company_id, url, sha, report.path.name, str(start), str(report.end), report.kind, source,
             report.path.name)).lastrowid
        for column in ("current", "previous", "year_ago"):
            statuses = _statuses(report, column)
            shift = 0 if column == "current" else 1
            for item_id, row in report.rows.items():
                unit = items[item_id].get("unit", report.unit)
                value = report.year_ago.get(item_id) if column == "year_ago" else getattr(row, column)
                if value is None and place == "стр." and column != "year_ago":
                    value = Decimal("0")   # строка в отчёте есть, а вместо числа прочерк: суммы за этот период не было
                if value is None or item_id in ("cash_opening", "cash_closing"):
                    continue   # остатки ОДДС нужны только для проверки движения денег
                if is_stock(items[item_id]):
                    # сравнительная колонка баланса — всегда 31 декабря прошлого года
                    begin, end, kind = None, {"current": report.end, "previous": date(year - 1, 12, 31)}.get(column) or report.end.replace(year=year - 1), None
                else:
                    begin, end, kind = start.replace(year=year - shift), report.end.replace(year=year - shift), report.kind
                conn.execute(
                    "INSERT INTO source_values (company_id, item_id, original_name, value, unit, value_norm, currency, "
                    "cash_flow_section, period_start, period_end, period_type, standard, scope, document_id, source, "
                    "location, extracted_by, check_status) VALUES (?, ?, ?, ?, ?, ?, 'RUB', ?, ?, ?, ?, 'IFRS', "
                    "'group', ?, ?, ?, 'gigachat', ?)",
                    (company_id, item_id, row.label, str(value), unit,
                     str(normalize_money(str(value), unit, items[item_id]["sign"])), _cash_section(report, row),
                     str(begin) if begin else None, str(end), kind, document_id, source, f"{place} {row.page}",
                     statuses[item_id]))
    settle(conn, document_id, report.unit, report.step)
    report.notes += restated_note(conn, document_id)
    return document_id


FEW_NAMES = 5   # столько пересчитанных строк перечисляем в отчёте целиком


def restated_note(conn: sqlite3.Connection, document_id: int) -> list[str]:
    """Оговорка для отчёта: какие прошлые цифры компания изменила. Читается из базы, поэтому доступна и после загрузки."""
    items = line_items()
    rows = conn.execute("SELECT DISTINCT item_id FROM source_values WHERE document_id = ? AND is_restated = 1 AND scope = 'group'", (document_id,)).fetchall()
    changed = {r["item_id"] for r in rows}
    names = [_low(v["name"]) for k, v in items.items() if k in changed]
    listed = ", ".join(names if len(names) <= FEW_NAMES else [*names[:FEW_NAMES - 1], f"и другие, всего строк: {len(names)}"])
    return [f"Компания пересчитала прошлые данные, взяты новые: {listed}"] if names else []


def _low(text: str) -> str:
    return text[:1].lower() + text[1:] if text[1:2].islower() else text


def settle(conn: sqlite3.Connection, document_id: int, unit: str, step: Decimal = Decimal("1")) -> list[str]:
    """Одно и то же значение из двух документов с разными числами: действует более поздний отчёт.

    Старая строка остаётся в базе со ссылкой на новую. Значение с несошедшимся равенством проверенное не заменяет.
    Новый отчёт округлён сильнее («125,8 млрд» вместо «125 789 млн»), а разница только в округлении — остаётся точная цифра.
    Возвращает статьи, которые компания пересчитала (разница больше округления)."""
    restated = []
    pairs = conn.execute(
        "SELECT n.id AS new, o.id AS old, n.item_id, n.value_norm AS now, o.value_norm AS before, n.unit AS new_unit, o.unit AS old_unit, "
        "n.check_status = 'расхождение' AS new_bad, o.check_status = 'расхождение' AS old_bad, "
        "dn.period_end >= do.period_end AS later FROM source_values n "
        "JOIN source_values o ON o.company_id = n.company_id AND o.item_id = n.item_id AND o.id <> n.id "
        "AND o.period_end = n.period_end AND o.period_start IS n.period_start AND o.standard = n.standard "
        "AND o.scope = n.scope AND o.segment_name IS n.segment_name AND o.document_id <> n.document_id "
        "JOIN documents dn ON dn.id = n.document_id JOIN documents do ON do.id = o.document_id "
        "WHERE n.document_id = ? AND n.superseded_by IS NULL AND o.superseded_by IS NULL "
        "AND (o.value_norm <> n.value_norm OR o.cash_flow_section IS NOT n.cash_flow_section "
        "OR (n.check_status = 'расхождение') <> (o.check_status = 'расхождение')) ORDER BY o.id", (document_id,)).fetchall()
    gone = set()
    for row in pairs:
        if row["new"] in gone:
            continue
        rounding = normalize_money(str(2 * step), unit, "natural")
        close = abs(Decimal(row["now"]) - Decimal(row["before"])) <= rounding
        wins = row["old_bad"] and not row["new_bad"] or (row["old_bad"] == row["new_bad"] and row["later"])
        if close and not row["old_bad"] and UNIT_MULTIPLIERS[row["old_unit"]] < UNIT_MULTIPLIERS[row["new_unit"]]:
            wins = False
        old, new = (row["old"], row["new"]) if wins else (row["new"], row["old"])
        db.supersede(conn, old, new)
        gone.add(old)
        if wins and not close:
            with conn:
                conn.execute("UPDATE source_values SET is_restated = 1 WHERE id = ?", (new,))
            restated.append(row["item_id"])
    return restated

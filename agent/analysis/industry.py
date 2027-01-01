"""Отраслевая аналитика для полного отчёта: сегменты и операционные показатели из базы, выводы по ним.

Доли и рентабельность считает Python; фразы собраны из чисел отчёта, модель здесь не участвует.
"""

import sqlite3
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from agent.analysis.dynamics import BAD, GOOD, PLAIN, Point
from agent.extract import activity, operating
from agent.metrics.engine import Period
from agent.numbers import bln, change_percent, ratio, signed
from agent.report.names import report_title

NOTABLE = Decimal(5)   # сегмент меньше 5% выручки в выводах о росте не упоминаем
VISIBLE = Decimal("50000000")   # 0,05 млрд ₽: меньшая сумма в отчёте выглядит как «0,0»


@dataclass(frozen=True)
class Line:
    """Сегмент за период и за тот же период прошлого года, в рублях."""

    name: str
    other: bool                       # не сегмент: корпоративный центр, операции между сегментами
    revenue: Decimal                  # от внешних покупателей
    revenue_before: Decimal | None
    turnover: Decimal | None          # вместе с продажами другим сегментам
    turnover_before: Decimal | None
    result: Decimal | None
    result_before: Decimal | None

    @staticmethod
    def _margin(result: Decimal | None, turnover: Decimal | None) -> Decimal | None:
        """Прибыль сегмента / вся его выручка × 100. Выручки почти нет, а расходы есть — процент (−4 800%) ничего не говорит."""
        if result is None or not turnover or turnover < 0 or abs(result) > turnover:
            return None
        return result / turnover * 100

    @property
    def margin(self) -> Decimal | None:
        return None if self.other else self._margin(self.result, self.turnover)

    @property
    def margin_before(self) -> Decimal | None:
        return None if self.other else self._margin(self.result_before, self.turnover_before)


@dataclass(frozen=True)
class Segments:
    period: Period
    result_name: str   # «OIBDA»; пусто — прибыли по сегментам нет
    lines: tuple[Line, ...]
    title: str
    url: str           # со ссылкой на страницу

    @property
    def total(self) -> Decimal:
        return sum((line.revenue for line in self.lines), Decimal(0))

    @property
    def mixed(self) -> Line | None:
        """Строка, которая вычитает продажи сегментов друг другу. Есть она — выручка сегментов показана вместе с этими продажами."""
        return next((line for line in self.lines if line.other and line.revenue < -self.total / 100), None)   # мелкие доли процента не в счёт

    def share(self, line: Line) -> Decimal:
        """Доля в выручке группы, %."""
        return line.revenue / self.total * 100


@dataclass(frozen=True)
class Industry:
    segments: Segments | None
    facts: list[sqlite3.Row]        # операционные показатели за самый свежий период
    activity: sqlite3.Row | None    # чем занимается компания, дословно из годового отчёта
    metrics: list[dict]             # какие показатели важны отрасли

    @property
    def missing(self) -> list[str]:
        known = {f["metric_id"] for f in self.facts}
        return [m["name"] for m in self.metrics if m["id"] not in known]


def _segments(conn: sqlite3.Connection, company_id: int, until: date) -> Segments | None:
    """Самый свежий период, за который раскрыты сегменты, и тот же период прошлого года. Сегменты старше года не показываем: компания
    перестала их раскрывать, и выводы о них читались бы как свежие (Роснефть — с 2022 года)."""
    last = conn.execute("SELECT v.period_end, v.period_type, v.document_id, v.location, d.url, d.period_type AS kind, d.period_end AS doc_end FROM source_values_current v "
                        "JOIN documents d ON d.id = v.document_id WHERE v.company_id = ? AND v.scope = 'segment' AND v.item_id = 'revenue' AND v.period_end <= ? AND v.period_end > ? "
                        "ORDER BY v.period_end DESC, d.period_end DESC, v.id", (company_id, str(until), str(until.replace(year=until.year - 1)))).fetchone()
    if last is None:
        return None
    end = date.fromisoformat(last["period_end"])
    before = str(end.replace(year=end.year - 1))
    rows = conn.execute("SELECT item_id, segment_name, original_name, value_norm, period_end FROM source_values WHERE document_id = ? AND scope = 'segment' ORDER BY id",
                        (last["document_id"],)).fetchall()
    values = {(r["item_id"], r["segment_name"], r["period_end"]): Decimal(r["value_norm"]) for r in rows}
    current = [r for r in rows if r["item_id"] == "revenue" and r["period_end"] == str(end)]

    def pair(item: str, name: str) -> tuple[Decimal | None, Decimal | None]:
        return values.get((item, name, str(end))), values.get((item, name, before))
    lines = tuple(Line(r["segment_name"], r["original_name"] == "прочее", *pair("revenue", r["segment_name"]), *pair("segment_turnover", r["segment_name"]),
                       *pair("segment_result", r["segment_name"])) for r in current)
    page = last["location"].removeprefix("стр. ")
    title = f"{report_title({'url': last['url'], 'period_type': last['kind'], 'period_end': last['doc_end']})}, {last['location']}"
    name = next((r["original_name"] for r in rows if r["item_id"] == "segment_result"), "")
    return Segments(Period(date(end.year, 1, 1), end, last["period_type"]), name, lines, title, f"{last['url']}#page={page}")


def collect(conn: sqlite3.Connection, company_id: int, industry: dict, until: date) -> Industry:
    return Industry(_segments(conn, company_id, until), operating.latest(conn, company_id), activity.current(conn, company_id), industry["metrics"])


def points(found: Segments | None) -> list[Point]:
    """Выводы по сегментам: кто даёт выручку, кто растёт, кто убыточен."""
    own = [line for line in found.lines if not line.other] if found else []
    if len(own) < 2 or not found.total:
        return []
    name, result = found.result_name, []
    main = max(own, key=lambda line: line.revenue)
    text = f"Больше всего выручки даёт сегмент «{main.name}» — {ratio(found.share(main), '%')}"
    earned = [line for line in own if line.result is not None]
    if earned:
        best = max(earned, key=lambda line: line.result)
        text += f", больше всего {name} — {'он же' if best is main else f'«{best.name}»'}: {bln(best.result)} ₽"
    result.append(Point("segments", PLAIN, text + ".", True, text[:1].lower() + text[1:]))
    moved = [(change, line) for line in own if found.share(line) >= NOTABLE and line.revenue_before
             and (change := change_percent(line.revenue, line.revenue_before)) is not None]
    if moved:
        (low, worst), (high, first) = min(moved, key=lambda m: m[0]), max(moved, key=lambda m: m[0])
        among = "" if len(moved) == len(own) else "Среди крупных сегментов "   # мелкие сравниваются с крохотной базой
        if high > 0:
            result.append(Point("segments", PLAIN, f"{among + 'быстрее' if among else 'Быстрее'} всего растёт выручка сегмента «{first.name}»: {signed(high, '%')} к прошлому году."))
        if low < 0:
            result.append(Point("segments", PLAIN, f"{among + 'сильнее' if among else 'Сильнее'} всего снизилась выручка сегмента «{worst.name}»: {signed(low, '%')} к прошлому году."))
    earned = [line for line in earned if abs(line.result) >= VISIBLE]
    losing = [line for line in earned if line.result < 0]
    if len(losing) > 2:   # длинный перечень убыточных сегментов — одной фразой
        listed = "; ".join(f"«{line.name}» {bln(line.result)} ₽" + ("" if line.result_before is None else f" (годом ранее {bln(line.result_before)} ₽)")
                           for line in losing)
        result.append(Point("segments", BAD, f"Убыточных сегментов — {len(losing)}, {name}: {listed}.", False, f"убыточных сегментов — {len(losing)}"))
    for line in earned:
        before = line.result_before
        if line.result < 0 and len(losing) > 2:
            continue
        if line.result < 0:
            past = "" if before is None else f", годом ранее {'убыток ' if before < 0 else ''}{bln(abs(before))} ₽"
            result.append(Point("segments", BAD, f"Сегмент «{line.name}» убыточен: {name} −{bln(-line.result)} ₽{past}.", False,
                                f"сегмент «{line.name}» убыточен ({name} −{bln(-line.result)} ₽)"))
        elif before is not None and before < 0:
            result.append(Point("segments", GOOD, f"Сегмент «{line.name}» вышел из убытка: {name} {bln(line.result)} ₽ против −{bln(-before)} ₽ годом ранее.", False,
                                f"сегмент «{line.name}» вышел из убытка"))
    return result


def amount(raw: str | Decimal | None, unit: str) -> str:
    """«84,4 млн», «146 131 тонн», «32,2%»: большие числа — без дробной части."""
    if raw is None:
        return "—"
    number = Decimal(raw)
    whole = number == number.to_integral_value() and not (unit == "%" and number.as_tuple().exponent < 0)   # «9.00» в процентах — это «9,0%»
    text = f"{number:,.0f}" if abs(number) >= 10000 or whole else f"{number:,.1f}"
    text = text.replace(",", " ").replace(".", ",").replace("-", "−")
    return text + unit if unit == "%" else f"{text} {unit}".strip()


def movement(fact: sqlite3.Row) -> str:
    """Изменение к прошлому году: наш расчёт по двум значениям либо процент самой компании."""
    if fact["value_before"] is not None:
        now, before = Decimal(fact["value"]), Decimal(fact["value_before"])
        if fact["unit"] == "%":
            return signed(now - before, " п.п.")
        percent = change_percent(now, before)
        return signed(percent, "%") if percent is not None else "—"
    if fact["change"] is None:
        return "—"
    own = Decimal(fact["change"])   # процент самой компании показываем с её точностью: «−21%»
    return f"{'+' if own > 0 else ''}{own}%".replace(".", ",").replace("-", "−")

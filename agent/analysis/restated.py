"""Что компания пересчитала задним числом и с чем поэтому нельзя сравнивать напрямую. Читается из базы: старая строка хранится рядом с новой."""

import sqlite3
from decimal import Decimal

from agent import config
from agent.metrics.engine import Period

NOTICEABLE = Decimal("1")   # %: меньшие поправки сравнению не мешают


def _changes(rows: list[sqlite3.Row]) -> dict[str, Decimal]:
    """Статья → самая большая поправка в процентах, если она заметная."""
    found: dict[str, Decimal] = {}
    for r in rows:
        now, before = Decimal(r["now"]), Decimal(r["before"])
        if before and abs(share := (now - before) / abs(before) * 100) > max(NOTICEABLE, abs(found.get(r["item_id"], Decimal(0)))):
            found[r["item_id"]] = share
    return found


def mixed_items(conn: sqlite3.Connection, company_id: int, period: Period) -> frozenset[str]:
    """Статьи, которые компания пересчитала за прошлогодний промежуточный период, но не за прошлый год целиком.

    12 месяцев = прошлый год + с начала года − тот же период прошлого года: год остался по старым правилам, а вычли бы новую цифру."""
    if period.kind == "FY":
        return frozenset()
    return frozenset(_changes(conn.execute(
        "SELECT n.item_id, n.value_norm AS now, o.value_norm AS before FROM source_values n JOIN source_values o ON o.superseded_by = n.id "
        "WHERE n.company_id = ? AND n.is_restated = 1 AND n.scope = 'group' AND n.period_type = ? AND n.period_end = ?",
        (company_id, period.kind, str(period.shift_years(-1).end))).fetchall()))


def shifted_items(conn: sqlite3.Connection, company_id: int, period: Period, base: Period) -> dict[str, Decimal]:
    """Остатки, с которыми сравнение примерное: статья → поправка, %.

    Прошлогодний остаток на промежуточную дату взят из старого отчёта. Если компания позже пересчитала эту статью на 31 декабря,
    то и промежуточный остаток по новым правилам был бы другим, но его она не публиковала."""
    if period.kind == "FY" or base != period.shift_years(-1):
        return {}
    return _changes(conn.execute(
        "SELECT n.item_id, n.value_norm AS now, o.value_norm AS before FROM source_values n JOIN source_values o ON o.superseded_by = n.id "
        "JOIN documents d ON d.id = n.document_id JOIN source_values b ON b.company_id = n.company_id AND b.item_id = n.item_id "
        "AND b.scope = 'group' AND b.superseded_by IS NULL AND b.period_start IS NULL AND b.period_end = ? JOIN documents old ON old.id = b.document_id "
        "WHERE n.company_id = ? AND n.is_restated = 1 AND n.scope = 'group' AND n.period_start IS NULL AND d.period_end > old.period_end "
        "ORDER BY n.id", (str(base.end), company_id)).fetchall())


def shifted_note(shifted: dict[str, Decimal], base: Period) -> list[str]:
    """Оговорка к сравнению остатков, если она нужна."""
    if not shifted:
        return []
    names = {k: v["name"] for k, v in config.line_items().items()}
    listed = ", ".join(f"{names[k][:1].lower()}{names[k][1:]} (на {f'{abs(v):.1f}'.replace('.', ',')}% {'больше' if v > 0 else 'меньше'})" for k, v in shifted.items())
    return [f"Сравнение с {base.end:%d.%m.%Y} примерное: позже компания пересчитала прошлые остатки, а на эту дату новых цифр не дала. Это {listed}"]

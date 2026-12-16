"""Загрузка конфигов из каталога config/ (watchlist, industries, line_items, thresholds)."""

from pathlib import Path
from typing import Any

import yaml

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


def load(name: str) -> dict[str, Any]:
    """Читает config/<name>.yaml и возвращает словарь."""
    with open(CONFIG_DIR / f"{name}.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def line_items() -> dict[str, dict[str, Any]]:
    """Канонические статьи: id → описание статьи."""
    return {item["id"]: item for item in load("line_items")["items"]}


def extraction_items(*, equity_composition: bool | int = False) -> dict[str, dict[str, Any]]:
    """Общий словарь извлечения; контрольные строки отдельных эталонов сюда не входят."""
    reference_fields=('reviewed_table','source_link','cash_component','debt_bridge_role','equity_bridge_role','reference_only','rollforward_only')
    return {key:item for key,item in line_items().items()
            if not any(item.get(field) for field in reference_fields)
            and (not item.get('equity_composition_only') or bool(equity_composition)
                 and int(equity_composition)>=item.get('equity_composition_min_version',1))}


def industries() -> dict[str, dict[str, Any]]:
    """Справочник отраслей: id → описание отрасли."""
    return {ind["id"]: ind for ind in load("industries")["industries"]}


def is_stock(item: dict[str, Any]) -> bool:
    """Остаток определяется природой величины, а не только названием формы (деньги начала ОДДС)."""
    return item.get('value_kind', 'stock' if item['statement'] == 'balance' else 'flow') == 'stock'


def source_forms(item: dict[str, Any], *, reference_mode: bool = False) -> tuple[str, ...]:
    """Где искать статью: форма источника может отличаться от её экономической категории."""
    forms=item.get('source_forms', [item['statement']])
    if reference_mode:
        forms=(*forms,*item.get('reference_source_forms',()))
    return tuple(dict.fromkeys(forms))


def opening_stock(item: dict[str, Any]) -> bool:
    """Начальный остаток ОДДС или отчёта об изменениях капитала."""
    return item.get('date_role') in ('cash_opening', 'period_opening')

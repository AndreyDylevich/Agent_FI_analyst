"""Чтение конфигов из каталога config/."""

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"


def load(name: str) -> dict[str, Any]:
    """Читает config/<name>.yaml."""
    with open(CONFIG_DIR / f"{name}.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def line_items() -> dict[str, dict[str, Any]]:
    """Канонические статьи: id → описание."""
    return {item["id"]: item for item in load("line_items")["items"]}


def industries() -> dict[str, dict[str, Any]]:
    """Справочник отраслей: id → описание."""
    return {row["id"]: row for row in load("industries")["industries"]}


def companies() -> dict[str, dict[str, Any]]:
    """Список наблюдения: тикер → описание компании."""
    return {row["ticker"]: row for row in load("watchlist")["companies"]}


def is_stock(item: dict[str, Any]) -> bool:
    """True — остаток на дату, False — поток за период."""
    return item["value_kind"] == "stock"

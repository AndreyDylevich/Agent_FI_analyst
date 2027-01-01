"""Чтение конфигов из каталога config/."""

from copy import deepcopy
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"


@lru_cache(maxsize=None)
def _parsed(path: Path, changed: int) -> dict[str, Any]:
    """Разобранный файл; changed — время изменения: поправили файл — читается заново."""
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load(name: str) -> dict[str, Any]:
    """Читает config/<name>.yaml. Копия своя у каждого вызова: её можно менять, не испортив настройки другим."""
    path = CONFIG_DIR / f"{name}.yaml"
    return deepcopy(_parsed(path, path.stat().st_mtime_ns))


def line_items() -> dict[str, dict[str, Any]]:
    """Канонические статьи: id → описание."""
    return {item["id"]: item for item in load("line_items")["items"]}


def items_for(accounts: str) -> dict[str, dict[str, Any]]:
    """Статьи, которые бывают в отчётности такого вида: corporate — обычная компания, financial — банк или биржа."""
    return {k: v for k, v in line_items().items() if accounts in v.get("accounts", ["corporate"])}


def accounts_of(company: dict[str, Any]) -> str:
    """Вид отчётности компании — по отрасли."""
    return industries()[company["industry"]["id"]].get("accounts", "corporate")


def industries() -> dict[str, dict[str, Any]]:
    """Справочник отраслей: id → описание."""
    return {row["id"]: row for row in load("industries")["industries"]}


def companies() -> dict[str, dict[str, Any]]:
    """Список наблюдения: тикер → описание компании."""
    return {row["ticker"]: row for row in load("watchlist")["companies"]}


def hosts_of(company: dict[str, Any]) -> list[str]:
    """С каких адресов можно скачивать файлы компании: адреса её страниц и file_hosts (файлы, ссылки на которые дают вручную)."""
    return sorted({h for page in company["ir_pages"] for h in page["allowed_hosts"]} | set(company.get("file_hosts", [])))


def newer_balance(company: dict[str, Any], end: date) -> str:
    """Оговорка о более свежем балансе. Если в watchlist.yaml названа его дата, оговорка нужна, только пока в базе баланс старше."""
    note = company.get("newer_balance", "")
    return next((text for known, text in sorted(note.items()) if known > end), "") if isinstance(note, dict) else note


def is_stock(item: dict[str, Any]) -> bool:
    """True — остаток на дату, False — поток за период."""
    return item["value_kind"] == "stock"

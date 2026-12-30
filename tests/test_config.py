"""Конфиги согласованы между собой и с реестром формул."""

from decimal import Decimal

import agent.metrics  # noqa: F401
from agent import config
from agent.metrics.registry import REGISTRY, validate_registry


def test_line_items_complete_and_unique():
    rows = config.load("line_items")["items"]
    assert len({r["id"] for r in rows}) == len(rows)
    for r in rows:
        assert r["statement"] in ("balance", "income", "cash_flow", "market")
        assert r["value_kind"] in ("stock", "flow") and r["sign"] in ("natural", "outflow")
        assert r["name"] and r["ru"] and r["en"]


def test_registry_matches_line_items():
    assert validate_registry(config.line_items()) == []


def test_dictionary_has_no_company_specific_rules():
    text = (config.CONFIG_DIR / "line_items.yaml").read_text(encoding="utf-8").lower()
    assert not [name for name in ("мтс", "видео", "сегеж") if name in text]


def test_watchlist_refers_to_known_industries():
    for company in config.companies().values():
        assert company["industry"]["id"] in config.industries()
        assert all(page["url"].startswith("https://") for page in company["ir_pages"])


def test_industries_reference_existing_groups_and_metrics():
    groups = set(config.load("industries")["all_common_groups"])
    for industry in config.industries().values():
        assert set(industry["common_groups"]) <= groups
        # ev_to_ebitda появится на этапе рыночных данных
        assert set(industry["exclude_metrics"]) - set(REGISTRY) <= {"ev_to_ebitda"}


def test_threshold_metrics_exist():
    for signal in config.load("thresholds")["quantitative"]:
        assert signal["metric"] in REGISTRY or signal["metric"] in config.line_items(), signal["id"]
        Decimal(signal["threshold"])


def test_sector_metrics_are_described():
    """Каждый операционный показатель сектора можно найти в релизе (слова) и объяснить читателю (зачем он)."""
    import re
    for name, industry in config.industries().items():
        ids = [m["id"] for m in industry["metrics"]]
        assert len(ids) == len(set(ids)), name
        for metric in industry["metrics"]:
            assert metric["name"] and metric["words"] and metric["why"], f"{name}: {metric['id']}"
            re.compile(metric["words"])

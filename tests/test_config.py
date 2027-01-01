"""Конфиги согласованы между собой и с реестром формул."""

from datetime import date
from decimal import Decimal

import agent.metrics  # noqa: F401
from agent import config
from agent.metrics.registry import REGISTRY, validate_registry


def test_line_items_complete_and_unique():
    rows = config.load("line_items")["items"]
    assert len({r["id"] for r in rows}) == len(rows)
    for r in rows:
        assert r["statement"] in ("balance", "income", "cash_flow", "market", "capital")
        assert r["value_kind"] in ("stock", "flow") and r["sign"] in ("natural", "outflow")
        assert r["name"] and r["ru"] and (r["en"] or r["statement"] == "capital")


def test_registry_matches_line_items():
    assert validate_registry(config.line_items()) == []


def test_dictionary_has_no_company_specific_rules():
    text = (config.CONFIG_DIR / "line_items.yaml").read_text(encoding="utf-8").lower()
    assert not [name for name in ("мтс", "видео", "сегеж") if name in text]


def test_watchlist_refers_to_known_industries():
    for company in config.companies().values():
        assert company["industry"]["id"] in config.industries()
        assert all(page["url"].startswith("https://") for page in company["ir_pages"])
        assert config.hosts_of(company), company["ticker"]   # откуда-то отчёты скачиваются
        if not company["ir_pages"]:   # новые отчёты сами не находятся: читатель должен об этом знать
            assert company["file_hosts"] and company["newer_balance"], company["ticker"]
        assert isinstance(company.get("share_issue", date.min), date), company["ticker"]


def test_financial_accounts_have_their_own_items_and_sections():
    corporate, financial = config.items_for("corporate"), config.items_for("financial")
    assert "revenue" in corporate and "revenue" not in financial
    assert "loans_to_customers" in financial and "loans_to_customers" not in corporate
    assert "total_assets" in corporate and "total_assets" in financial
    for name, industry in config.industries().items():
        assert (industry.get("accounts") == "financial") == ("sections" in industry), name
        for section in industry.get("sections", []):
            chosen = [m for r in section.get("ratios", []) for m in (r if isinstance(r, list) else [r])]
            for metric in [*section.get("always", []), *section.get("if_sharp", []), *chosen]:
                assert metric in REGISTRY or metric in financial, f"{name}: {metric}"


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


def test_note_about_newer_balance_disappears_when_it_is_loaded():
    company = {"newer_balance": {date(2026, 9, 30): "Отчёт за 9 месяцев уже вышел"}}
    assert config.newer_balance(company, date(2026, 6, 30)) == "Отчёт за 9 месяцев уже вышел"
    assert config.newer_balance(company, date(2026, 9, 30)) == ""
    assert config.newer_balance({"newer_balance": "Страница закрыта"}, date(2026, 9, 30)) == "Страница закрыта" and config.newer_balance({}, date(2026, 9, 30)) == ""

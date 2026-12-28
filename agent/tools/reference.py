"""Расчёт показателей по эталонным значениям, выписанным из отчётов вручную.

Запуск:  .venv/bin/python -m agent.tools.reference MTSS
Нужен, чтобы сверить формулы до подключения GigaChat; в базу ничего не пишет.
"""

import sys
from decimal import Decimal
from itertools import count
from pathlib import Path
from typing import Any

import yaml

import agent.metrics  # noqa: F401 — регистрирует формулы
from agent import config
from agent.checks import accounting
from agent.metrics.data import normalize_money
from agent.metrics.engine import Engine, Fact, Period
from agent.metrics.registry import MONEY_UNIT, REGISTRY, Status, format_number

REFERENCE_DIR = config.ROOT / "tests" / "reference"


def load(ticker: str) -> dict[str, Any]:
    return yaml.safe_load((REFERENCE_DIR / f"{ticker}.yaml").read_text(encoding="utf-8"))


def to_facts(data: dict[str, Any]) -> list[Fact]:
    """Эталонные значения → входы движка (в рублях)."""
    items, ids, facts = config.line_items(), count(1), []

    def add(item_id: str, raw: str, end, **period) -> None:
        section = data["interest_paid_section"] if item_id == "interest_paid" else None
        facts.append(Fact(next(ids), 1, item_id, normalize_money(raw, data["unit"], items[item_id]["sign"]), end,
                          check_status="проверено_вручную", cash_flow_section=section, **period))

    for balance in data["balances"]:
        for item_id, (raw, _page) in balance["values"].items():
            add(item_id, raw, balance["date"])
    for flow in data["flows"]:
        start, end, kind = flow["period"]
        for item_id, (raw, _page) in flow["values"].items():
            add(item_id, raw, end, start=start, period_type=kind)
    return facts


def run_checks(data: dict[str, Any]) -> list[tuple[str, accounting.CheckResult]]:
    """Бухгалтерские равенства по каждой дате и каждому периоду."""
    results = []
    for balance in data["balances"]:
        values = {k: Decimal(v[0]) for k, v in balance["values"].items()}
        results += [(str(balance["date"]), r) for r in accounting.check_all(accounting.BALANCE_RULES, values)]
    for flow in data["flows"]:
        values = {k: Decimal(v[0]) for k, v in flow["values"].items()}
        values |= {"cash_opening": Decimal(flow["cash"]["opening"]), "cash_closing": Decimal(flow["cash"]["closing"])}
        label = f"{flow['period'][2]} {flow['period'][1].year}"
        results += [(label, r) for r in accounting.check_all(accounting.FLOW_RULES, values)]
    return results


def build_engine(data: dict[str, Any]) -> Engine:
    company = config.companies()[data["ticker"]]
    return Engine(to_facts(data), company_id=1, standard="IFRS", scope="group",
                  industry_id=company["industry"]["id"], industries=config.industries())


def main(argv: list[str]) -> int:
    available = sorted(p.stem for p in Path(REFERENCE_DIR).glob("*.yaml"))
    if len(argv) != 1 or argv[0] not in available:
        print(f"Укажите тикер: {', '.join(available)}")
        return 2
    data = load(argv[0])
    print(f"=== {argv[0]}: бухгалтерские проверки")
    for label, r in run_checks(data):
        detail = f"разница {r.difference}" if r.difference is not None else f"нет: {', '.join(r.missing)}"
        print(f"  [{r.status}] {label}: {r.rule.name} ({detail})")
    engine = build_engine(data)
    period = Period(*data["flows"][0]["period"])
    print(f"=== {argv[0]}: показатели на {period.end}")
    for metric_id, definition in REGISTRY.items():
        if metric_id not in engine.allowed or "IFRS" not in definition.standards:
            continue
        result = engine.calculate(metric_id, period).result
        if result.status is Status.CALCULATED:
            unit = "млн руб." if definition.unit == MONEY_UNIT else definition.unit
            print(f"  {definition.name}: {format_number(result.value, definition.unit)} {unit}")
        else:
            print(f"  {definition.name}: {result.status.value} — {result.reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

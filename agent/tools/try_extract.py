"""Пробное извлечение из PDF и сверка с эталоном. В базу ничего не пишет.

Запуск:  .venv/bin/python -m agent.tools.try_extract <файл.pdf> [ТИКЕР_ЭТАЛОНА]
"""

import sys
from decimal import Decimal
from pathlib import Path

from agent.config import line_items
from agent.checks import accounting
from agent.extract.llm import GigaChatProvider
from agent.pipeline import process
from agent.tools import reference


def expected_values(ticker: str) -> dict[str, tuple[Decimal | None, Decimal | None]]:
    """Эталон: статья → (текущий период, аналогичный прошлый). По балансу прошлой колонки в эталоне нет."""
    data = reference.load(ticker)
    current, previous = data["flows"][0], data["flows"][1]
    result = {k: (Decimal(v[0]), None) for k, v in data["balances"][0]["values"].items()}
    for k, v in current["values"].items():
        result[k] = (Decimal(v[0]), Decimal(previous["values"][k][0]))
    for k in ("opening", "closing"):
        result[f"cash_{k}"] = (Decimal(current["cash"][k]), Decimal(previous["cash"][k]))
    return result


def main(argv: list[str]) -> int:
    report = process(Path(argv[0]), GigaChatProvider())
    found, tokens = report.rows, report.tokens
    print(f"{report.kind} {report.end}, {report.unit}, скан: {'да' if report.ocr else 'нет'}")
    for column, r in report.checks:
        if r.status != accounting.INCOMPLETE:
            print(f"  [{r.status}] {column}: {r.rule.name}")
    for r in report.rejected:
        print(f"  отклонено {r.item_id}: {r.reason}")
    if len(argv) < 2:
        for r in found.values():
            print(f"  {r.item_id} = {r.current} / {r.previous} (стр. {r.page}, «{r.label}»)")
        return 0
    items, wrong, missing, right = line_items(), [], [], 0
    expected = expected_values(argv[1])
    for item_id, (now, before) in expected.items():
        got = found.get(item_id)
        if got is None:
            missing.append(item_id)
            continue
        norm = (lambda v: abs(v) if v is not None and items[item_id]["sign"] == "outflow" else v)
        ok = norm(got.current) == now and (before is None or norm(got.previous) == before)
        right += ok
        if not ok:
            wrong.append(f"{item_id}: получено {got.current} / {got.previous}, эталон {now} / {before} — «{got.label}»")
    print(f"ИТОГ: верно {right} из {len(expected)}, неверно {len(wrong)}, пропущено {len(missing)}, токенов {tokens}")
    for line in wrong:
        print("  НЕВЕРНО", line)
    print("  пропущено:", ", ".join(missing) or "—")
    extra = sorted(set(found) - set(expected))
    for k in extra:
        print(f"  сверх эталона {k} = {found[k].current} / {found[k].previous} — «{found[k].label}»")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

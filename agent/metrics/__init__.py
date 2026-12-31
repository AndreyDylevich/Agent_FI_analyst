"""Показатели: импорт пакета регистрирует все формулы в реестре."""

from agent.metrics import registry  # noqa: F401 — сначала реестр, затем модули с формулами
from agent.metrics.common import cash_flow, financial, growth, leverage, liquidity, market, profitability, turnover  # noqa: F401
from agent.metrics.industries import banks  # noqa: F401

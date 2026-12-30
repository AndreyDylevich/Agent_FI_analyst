"""Рыночная оценка: капитализация к результатам за 12 месяцев и к последнему балансу.

Определения — CLAUDE.md, раздел 7. Капитализация приходит с Мосбиржи на свою дату, остальное — из отчётности;
входы готовит agent/analysis/valuation.py. Низкое или высокое значение само по себе не означает «дёшево» или «дорого».
"""

from decimal import Decimal

from agent.metrics.registry import MONEY_UNIT, RATIO_UNIT, PeriodRule, Values, metric

AT, LTM, FLOW = PeriodRule.AT_DATE, PeriodRule.LTM, PeriodRule.FLOW
_NO_DATA = "Нет обязательного входа — не рассчитывается."
_CAP = "Капитализация — по всем выпущенным акциям, включая выкупленные самой компанией; цена и отчётность — на разные даты."


def _positive(name: str, reason: str):
    return lambda x: None if x[name] > 0 else reason


@metric(
    id="profit_to_shareholders", name="Прибыль акционеров", industry="common", group="market", standards=("IFRS",),
    formula="Чистая прибыль акционеров материнской компании; если доли других владельцев нет — чистая прибыль",
    expression="{net_profit}", inputs={"net_profit": FLOW}, input_items={"net_profit": "net_profit_parent"},
    input_fallbacks={"net_profit": "net_profit_total"}, unit=MONEY_UNIT, result_period=FLOW, missing_data_rule=_NO_DATA,
    meaning="Часть прибыли группы, которая принадлежит владельцам акций.",
    limitations="Если в отчёте нет разделения прибыли, берётся вся чистая прибыль.", version=1)
def profit_to_shareholders(x: Values) -> Decimal:
    return x["net_profit"]


@metric(
    id="net_profit_total", name="Чистая прибыль группы", industry="common", group="market", standards=("IFRS",),
    formula="Чистая прибыль", expression="{net_profit}", inputs={"net_profit": FLOW}, unit=MONEY_UNIT, result_period=FLOW,
    missing_data_rule=_NO_DATA, meaning="Вся прибыль группы, включая доли других владельцев.",
    limitations="Нужна, когда в отчёте прибыль не разделена между владельцами.", version=1)
def net_profit_total(x: Values) -> Decimal:
    return x["net_profit"]


@metric(
    id="equity_group", name="Капитал группы", industry="common", group="market", standards=("IFRS",),
    formula="Итого капитал", expression="{equity_total}", inputs={"equity_total": AT}, unit=MONEY_UNIT, result_period=AT,
    missing_data_rule=_NO_DATA, meaning="Активы за вычетом всех обязательств, включая доли других владельцев.",
    limitations="Нужен, когда в отчёте капитал не разделён между владельцами.", version=1)
def equity_group(x: Values) -> Decimal:
    return x["equity_total"]


@metric(
    id="enterprise_value", name="Стоимость бизнеса (EV) без аренды", industry="common", group="market", standards=("IFRS",),
    formula="Капитализация + Чистый долг + Неконтролирующие доли",
    expression="{market_cap} + {net_debt} + {non_controlling_interests}", inputs={"market_cap": AT, "net_debt": AT},
    optional_inputs={"non_controlling_interests": AT}, unit=MONEY_UNIT, result_period=AT, missing_data_rule=_NO_DATA,
    meaning="Во сколько рынок оценивает весь бизнес: и долю акционеров, и долю кредиторов.", limitations=_CAP, version=1)
def enterprise_value(x: Values) -> Decimal:
    return x["market_cap"] + x["net_debt"] + x.get("non_controlling_interests", Decimal("0"))


@metric(
    id="enterprise_value_incl_leases", name="Стоимость бизнеса (EV) с арендой", industry="common", group="market", standards=("IFRS",),
    formula="Капитализация + Чистый долг с арендой + Неконтролирующие доли",
    expression="{market_cap} + {net_debt_incl_leases} + {non_controlling_interests}", inputs={"market_cap": AT, "net_debt_incl_leases": AT},
    optional_inputs={"non_controlling_interests": AT}, unit=MONEY_UNIT, result_period=AT, missing_data_rule=_NO_DATA,
    meaning="То же, но обязательства по аренде считаются долгом.", limitations=_CAP, version=1)
def enterprise_value_incl_leases(x: Values) -> Decimal:
    return x["market_cap"] + x["net_debt_incl_leases"] + x.get("non_controlling_interests", Decimal("0"))


@metric(
    id="pe", name="P/E", industry="common", group="market", standards=("IFRS",),
    formula="Капитализация / Прибыль акционеров за 12 месяцев", expression="{market_cap} / {profit_to_shareholders}",
    inputs={"market_cap": AT, "profit_to_shareholders": LTM}, unit=RATIO_UNIT, result_period=AT, missing_data_rule=_NO_DATA,
    applicable=_positive("profit_to_shareholders", "за 12 месяцев получен убыток, P/E смысла не имеет"),
    meaning="Сколько годовых прибылей стоит компания.",
    limitations="Разовые доходы и курсовые разницы искажают прибыль. " + _CAP, version=1)
def pe(x: Values) -> Decimal:
    return x["market_cap"] / x["profit_to_shareholders"]


@metric(
    id="pb", name="P/B", industry="common", group="market", standards=("IFRS",),
    formula="Капитализация / Капитал акционеров", expression="{market_cap} / {equity}",
    inputs={"market_cap": AT, "equity": AT}, input_items={"equity": "equity_parent"},
    input_fallbacks={"equity": "equity_group"}, unit=RATIO_UNIT, result_period=AT,
    missing_data_rule=_NO_DATA, applicable=_positive("equity", "капитал акционеров отрицательный, P/B смысла не имеет"),
    meaning="Сколько рынок платит за рубль капитала по балансу.",
    limitations="Капитал по балансу — не рыночная стоимость активов; выкуп акций и дивиденды его уменьшают. " + _CAP, version=1)
def pb(x: Values) -> Decimal:
    return x["market_cap"] / x["equity"]


@metric(
    id="ps", name="P/S", industry="common", group="market", standards=("IFRS",),
    formula="Капитализация / Выручка за 12 месяцев", expression="{market_cap} / {revenue}",
    inputs={"market_cap": AT, "revenue": LTM}, unit=RATIO_UNIT, result_period=AT, missing_data_rule=_NO_DATA,
    applicable=_positive("revenue", "нет выручки"), meaning="Сколько рынок платит за рубль выручки.",
    limitations="Не учитывает ни рентабельность, ни долг. " + _CAP, version=1)
def ps(x: Values) -> Decimal:
    return x["market_cap"] / x["revenue"]


@metric(
    id="ev_to_ebitda", name="EV/EBITDA (без аренды)", industry="common", group="market", standards=("IFRS",),
    formula="EV без аренды / EBITDA после арендных платежей за 12 месяцев", expression="{enterprise_value} / {ebitda_after_leases}",
    inputs={"enterprise_value": AT, "ebitda_after_leases": LTM}, unit=RATIO_UNIT, result_period=AT, missing_data_rule=_NO_DATA,
    applicable=_positive("ebitda_after_leases", "EBITDA за 12 месяцев отрицательная, показатель смысла не имеет"),
    meaning="Сколько годовых EBITDA стоит весь бизнес вместе с долгом.",
    limitations="EBITDA не учитывает капитальные затраты и налоги. " + _CAP, version=1)
def ev_to_ebitda(x: Values) -> Decimal:
    return x["enterprise_value"] / x["ebitda_after_leases"]


@metric(
    id="ev_incl_leases_to_ebitda", name="EV/EBITDA (с арендой)", industry="common", group="market", standards=("IFRS",),
    formula="EV с арендой / EBITDA за 12 месяцев", expression="{enterprise_value_incl_leases} / {ebitda}",
    inputs={"enterprise_value_incl_leases": AT, "ebitda": LTM}, unit=RATIO_UNIT, result_period=AT, missing_data_rule=_NO_DATA,
    applicable=_positive("ebitda", "EBITDA за 12 месяцев отрицательная, показатель смысла не имеет"),
    meaning="Сколько годовых EBITDA стоит весь бизнес вместе с долгом и арендой.",
    limitations="EBITDA не учитывает капитальные затраты и налоги. " + _CAP, version=1)
def ev_incl_leases_to_ebitda(x: Values) -> Decimal:
    return x["enterprise_value_incl_leases"] / x["ebitda"]


@metric(
    id="ev_to_ebit", name="EV/EBIT", industry="common", group="market", standards=("IFRS",),
    formula="EV с арендой / Операционная прибыль за 12 месяцев", expression="{enterprise_value_incl_leases} / {operating_profit}",
    inputs={"enterprise_value_incl_leases": AT, "operating_profit": LTM}, unit=RATIO_UNIT, result_period=AT, missing_data_rule=_NO_DATA,
    applicable=_positive("operating_profit", "операционный убыток за 12 месяцев, показатель смысла не имеет"),
    meaning="То же, что EV/EBITDA, но износ оборудования учтён.",
    limitations="Проценты по аренде в операционную прибыль не входят, поэтому EV берётся с арендой. " + _CAP, version=1)
def ev_to_ebit(x: Values) -> Decimal:
    return x["enterprise_value_incl_leases"] / x["operating_profit"]


@metric(
    id="fcf_yield", name="Доходность свободного денежного потока", industry="common", group="market", standards=("IFRS",),
    formula="FCF для акционеров за 12 месяцев / Капитализация × 100%", expression="{fcf_to_equity} / {market_cap} × 100",
    inputs={"fcf_to_equity": LTM, "market_cap": AT}, unit="%", result_period=AT, missing_data_rule=_NO_DATA,
    applicable=_positive("market_cap", "нет капитализации"),
    meaning="Сколько денег за год остаётся акционерам после инвестиций, процентов и аренды — на рубль цены акций.",
    limitations="FCF за один год сильно зависит от инвестиций и движения запасов. " + _CAP, version=1)
def fcf_yield(x: Values) -> Decimal:
    return x["fcf_to_equity"] / x["market_cap"] * 100


@metric(
    id="dividend_yield", name="Дивидендная доходность", industry="common", group="market", standards=("IFRS",),
    formula="Дивиденды, выплаченные за 12 месяцев / Капитализация × 100%", expression="{dividends_paid} / {market_cap} × 100",
    inputs={"dividends_paid": LTM, "market_cap": AT}, unit="%", result_period=AT, missing_data_rule=_NO_DATA,
    applicable=_positive("market_cap", "нет капитализации"),
    meaning="Сколько компания уже выплатила за год на рубль сегодняшней цены акций.",
    limitations="Прошлые выплаты, а не прогноз. Сумма из отчёта о движении денег, в неё могут входить дивиденды владельцам долей в дочерних компаниях. " + _CAP,
    version=1)
def dividend_yield(x: Values) -> Decimal:
    return x["dividends_paid"] / x["market_cap"] * 100


@metric(
    id="dividend_payout", name="Доля прибыли, выплаченная дивидендами", industry="common", group="market", standards=("IFRS",),
    formula="Дивиденды, выплаченные за 12 месяцев / Прибыль акционеров за 12 месяцев × 100%",
    expression="{dividends_paid} / {profit_to_shareholders} × 100", inputs={"dividends_paid": LTM, "profit_to_shareholders": LTM},
    unit="%", result_period=LTM, missing_data_rule=_NO_DATA,
    applicable=_positive("profit_to_shareholders", "за 12 месяцев получен убыток"),
    meaning="Какая часть прибыли ушла акционерам. Больше 100% — платили из запасов или в долг.",
    limitations="Выплаты и прибыль относятся к разным периодам: дивиденды платят после объявления итогов.", version=1)
def dividend_payout(x: Values) -> Decimal:
    return x["dividends_paid"] / x["profit_to_shareholders"] * 100

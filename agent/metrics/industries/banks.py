"""Показатели банков. Нормативы капитала берутся готовыми из отчёта, сами их не считаем (CLAUDE.md, раздел 7)."""

from decimal import Decimal

from agent.metrics.registry import MONEY_UNIT, PeriodRule, Values, metric

AT, FLOW, AVERAGE = PeriodRule.AT_DATE, PeriodRule.FLOW, PeriodRule.AVERAGE
_NO_DATA = "Нет обязательного входа — не рассчитывается; отсутствующее значение не заменяется нулём."
_BANKS = dict(industry="banks", group="banks", standards=("IFRS",), missing_data_rule=_NO_DATA)
_YEAR = {"year_factor": AT}   # 12 месяцев / месяцев в периоде


def _above_zero(name: str):
    return lambda x: None if x[name] > 0 else f"Знаменатель {name} ≤ 0 — показатель неприменим"


@metric(
    id="client_funds_sum", name="Средства клиентов по видам", formula="Средства физических лиц + Средства корпоративных клиентов",
    expression="{customer_accounts_retail} + {customer_accounts_corporate}",
    inputs={"customer_accounts_retail": AT, "customer_accounts_corporate": AT}, unit=MONEY_UNIT, result_period=AT,
    meaning="Вклады и счета людей и компаний вместе.", limitations="Нужен, когда в балансе нет общей строки.", version=1, **_BANKS)
def client_funds_sum(x: Values) -> Decimal:
    return x["customer_accounts_retail"] + x["customer_accounts_corporate"]


@metric(
    id="client_funds", name="Средства клиентов", formula="Средства клиентов из баланса; если строки две — люди и компании вместе",
    expression="{customer_accounts}", inputs={"customer_accounts": AT}, input_fallbacks={"customer_accounts": "client_funds_sum"},
    unit=MONEY_UNIT, result_period=AT, meaning="Вклады и счета клиентов: главный источник денег банка.",
    limitations="Состав строки зависит от банка.", version=1, **_BANKS)
def client_funds(x: Values) -> Decimal:
    return x["customer_accounts"]


@metric(
    id="cost_of_risk", name="Стоимость риска", formula="Резервы по кредитам × (12 / число месяцев) / Средний кредитный портфель × 100",
    expression="{credit_losses} × {year_factor} / {loans_to_customers} × 100",
    inputs={"credit_losses": FLOW, "loans_to_customers": AVERAGE, **_YEAR}, parameter_inputs={"year_factor": "year_factor"},
    input_units={"year_factor": "x"}, unit="%", result_period=FLOW,
    meaning="Сколько банк за год теряет на плохих кредитах с каждых 100 ₽ портфеля.",
    limitations="Портфель — по балансу, после вычета резерва; резервы — по всем долговым активам. Банки считают от портфеля до резерва, их число бывает чуть ниже.",
    version=1, applicable=_above_zero("loans_to_customers"), **_BANKS)
def cost_of_risk(x: Values) -> Decimal:
    return x["credit_losses"] * x["year_factor"] / x["loans_to_customers"] * Decimal("100")


@metric(
    id="net_interest_to_assets", name="Чистый процентный доход к активам",
    formula="Чистый процентный доход × (12 / число месяцев) / Средние активы × 100",
    expression="{net_interest_income} × {year_factor} / {total_assets} × 100",
    inputs={"net_interest_income": FLOW, "total_assets": AVERAGE, **_YEAR}, parameter_inputs={"year_factor": "year_factor"},
    input_units={"year_factor": "x"}, unit="%", result_period=FLOW,
    meaning="Сколько банк зарабатывает на разнице между ставками по кредитам и вкладам со 100 ₽ активов.",
    limitations="Проще официальной процентной маржи (NIM): в знаменателе все активы, а не только приносящие проценты, поэтому число ниже.",
    version=1, applicable=_above_zero("total_assets"), **_BANKS)
def net_interest_to_assets(x: Values) -> Decimal:
    return x["net_interest_income"] * x["year_factor"] / x["total_assets"] * Decimal("100")


@metric(
    id="loans_to_deposits", name="Кредиты / средства клиентов", formula="Кредиты клиентам / Средства клиентов × 100",
    expression="{loans_to_customers} / {client_funds} × 100", inputs={"loans_to_customers": AT, "client_funds": AT},
    unit="%", result_period=AT, meaning="Какая часть вкладов и счетов клиентов роздана в кредиты.",
    limitations="Кредиты — после вычета резерва.", version=1, applicable=_above_zero("client_funds"), **_BANKS)
def loans_to_deposits(x: Values) -> Decimal:
    return x["loans_to_customers"] / x["client_funds"] * Decimal("100")


@metric(
    id="equity_to_assets", name="Капитал / активы", formula="Итого капитал / Активы × 100", expression="{equity_total} / {total_assets} × 100",
    inputs={"equity_total": AT, "total_assets": AT}, unit="%", result_period=AT,
    meaning="Какая часть активов оплачена деньгами акционеров, а не вкладчиков.",
    limitations="Простая доля без учёта риска активов. Нормативы Банка России считаются иначе и показаны отдельно.",
    version=1, applicable=_above_zero("total_assets"), **_BANKS)
def equity_to_assets(x: Values) -> Decimal:
    return x["equity_total"] / x["total_assets"] * Decimal("100")


def _printed(metric_id: str, item: str, name: str, meaning: str) -> None:
    """Норматив, напечатанный в отчёте: берётся как есть."""
    metric(id=metric_id, name=name, formula="Число из отчёта компании", expression="{" + item + "}", inputs={item: AT},
           input_units={item: "%"}, unit="%", result_period=AT, meaning=meaning,
           limitations="Считает сама компания по правилам регулятора; здесь не пересчитывается.", version=1, **_BANKS)(lambda x: x[item])


_printed("capital_adequacy_group", "capital_ratio_group", "Достаточность капитала группы (Н20.0)",
         "Капитал группы к её активам с учётом риска. Ниже минимума Банка России опускаться нельзя.")
_printed("capital_adequacy_basel", "capital_ratio_basel", "Достаточность капитала группы (Базель III)",
         "Капитал группы к активам с учётом риска по международным правилам.")
_printed("capital_adequacy_bank", "capital_ratio_bank", "Достаточность капитала банка (Н1.0)",
         "То же, но для самого банка без дочерних компаний.")

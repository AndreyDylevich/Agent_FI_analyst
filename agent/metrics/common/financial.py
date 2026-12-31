"""Показатели финансовых компаний: банков и бирж. Выручки, EBITDA и чистого долга у них нет, поэтому свой набор.

Операционные доходы здесь — всё заработанное до резервов, расходов на работу и налога. Так же считает ВТБ (чистые операционные доходы
до резервов); другие компании могут включать туда другие строки, поэтому их официальный показатель иногда отличается.
"""

from decimal import Decimal

from agent.metrics.registry import MONEY_UNIT, PeriodRule, Values, metric

AT, FLOW, AVERAGE = PeriodRule.AT_DATE, PeriodRule.FLOW, PeriodRule.AVERAGE
_NO_DATA = "Нет обязательного входа — не рассчитывается; отсутствующее значение не заменяется нулём."
_COMMON = dict(industry="common", group="financial", standards=("IFRS",), missing_data_rule=_NO_DATA)


def _above_zero(name: str):
    return lambda x: None if x[name] > 0 else f"Знаменатель {name} ≤ 0 — показатель неприменим"


@metric(
    id="total_income", name="Операционные доходы (до резервов)",
    formula="Прибыль до налога + Операционные расходы + Резервы по кредитам + Прочие резервы",
    expression="{profit_before_tax} + {operating_expenses} + {credit_losses} + {other_provisions}",
    inputs={"profit_before_tax": FLOW, "operating_expenses": FLOW, "credit_losses": FLOW}, optional_inputs={"other_provisions": FLOW},
    unit=MONEY_UNIT, result_period=FLOW,
    meaning="Всё, что компания заработала за период: проценты, комиссии и остальные доходы — до резервов, расходов на работу и налога.",
    limitations="Собирается из прибыли до налога обратным счётом: строки доходов у компаний разные. Официальный показатель компании может отличаться составом.",
    version=1, **_COMMON)
def total_income(x: Values) -> Decimal:
    return x["profit_before_tax"] + x["operating_expenses"] + x["credit_losses"] + x.get("other_provisions", Decimal("0"))


@metric(
    id="cost_to_income", name="Расходы / доходы (CIR)", formula="Операционные расходы / Операционные доходы до резервов × 100",
    expression="{operating_expenses} / {total_income} × 100", inputs={"operating_expenses": FLOW, "total_income": FLOW},
    unit="%", result_period=FLOW, meaning="Сколько из каждых 100 ₽ дохода уходит на персонал, офисы, технологии и рекламу.",
    limitations="Состав доходов и расходов у компаний разный: официальный CIR может отличаться на несколько пунктов.",
    version=1, applicable=_above_zero("total_income"), **_COMMON)
def cost_to_income(x: Values) -> Decimal:
    return x["operating_expenses"] / x["total_income"] * Decimal("100")


@metric(
    id="fee_share", name="Доля комиссий в доходах", formula="Чистый комиссионный доход / Операционные доходы до резервов × 100",
    expression="{net_fee_income} / {total_income} × 100", inputs={"net_fee_income": FLOW, "total_income": FLOW},
    unit="%", result_period=FLOW, meaning="Какая часть дохода приходит от комиссий: они меньше процентов зависят от ставки.",
    limitations="Одни компании показывают прямые расходы на комиссии отдельно, другие — вместе с остальными расходами.",
    version=1, applicable=_above_zero("total_income"), **_COMMON)
def fee_share(x: Values) -> Decimal:
    return x["net_fee_income"] / x["total_income"] * Decimal("100")


@metric(
    id="total_income_yoy", name="Рост операционных доходов год к году", formula="(Доходы за период / Доходы за тот же период прошлого года − 1) × 100",
    expression="({income_current} / {income_previous} − 1) × 100", inputs={"income_current": FLOW, "income_previous": FLOW},
    input_items={"income_current": "total_income", "income_previous": "total_income"}, input_year_offsets={"income_previous": -1},
    unit="%", result_period=FLOW, meaning="Насколько больше или меньше компания заработала до резервов и расходов.",
    limitations="Разовые доходы, например от переоценки или покупки бизнеса, тоже входят.",
    version=1, applicable=_above_zero("income_previous"), **_COMMON)
def total_income_yoy(x: Values) -> Decimal:
    return (x["income_current"] / x["income_previous"] - 1) * Decimal("100")

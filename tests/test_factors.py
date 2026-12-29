"""Факторы по строкам самого отчёта."""

from decimal import Decimal as D

from agent.analysis.background import Change
from agent.analysis.factors import from_report
from agent.metrics.engine import Period
from agent.pipeline import Driver
from agent.tools import reference


def lines(metric, now, before, *drivers):
    return from_report(Change(metric, D(now) * 10 ** 9, D(before) * 10 ** 9), None, None, list(drivers), "млн руб.")


def test_only_lines_that_pushed_the_same_way():
    cost, revenue = Driver("Себестоимость", D(-302500), D(-241600), True), Driver("Выручка", D(446000), D(441000), True)
    assert lines("operating_profit", 77, 115, cost, revenue) == "себестоимость: 241,6 → 302,5 млрд ₽"


def test_gain_that_became_loss_keeps_sign_and_is_not_operating():
    fx = Driver("Прибыль/(убыток) от курсовых разниц", D(-17800), D(25000))
    assert lines("net_profit", 31, 96, fx) == "прибыль/(убыток) от курсовых разниц: 25,0 → −17,8 млрд ₽"
    assert lines("operating_profit", 31, 96, fx) is None


def test_long_debt_moved_to_short():
    data = reference.load("SGZH_9M26")
    engine, period = reference.build_engine(data), Period(*data["flows"][0]["period"])
    now, before = (engine._stock("debt_short_term", d).value for d in (period.end, period.year_end().end))
    assert "долгосрочный долг снизился на 15,8 млрд ₽" in from_report(Change("debt_short_term", now, before, True), engine, period, [], "млн руб.")


def test_label_reads_as_part_of_sentence():
    assert lines("net_profit", 10, 30, Driver("ИТОГО ВЫРУЧКА", D(100000), D(120000))) == "выручка: 120,0 → 100,0 млрд ₽"
    loss = Driver("Убыток от обесценения активов, нетто", D(-7600), D(-31800))
    assert lines("net_profit", 60, 40, loss) == "убыток от обесценения активов, нетто: 31,8 → 7,6 млрд ₽"

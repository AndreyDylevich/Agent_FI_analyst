"""Проверка ответов модели по тексту страницы. Сети нет, модель подменена."""

from decimal import Decimal as D

import pytest

from agent.config import line_items
from agent.extract.llm import Answer, LLMBlocked, LLMError
from agent.extract.pdf_text import Page
from agent.extract.statements import Extracted, Rejected, extract, fix_tax_sign, parse_number, verify

BALANCE = Page(6, """
ДОЛГОСРОЧНЫЕ ОБЯЗАТЕЛЬСТВА:
Кредиты и займы                    12      27 240     45 076
КРАТКОСРОЧНЫЕ ОБЯЗАТЕЛЬСТВА:
Кредиты и займы                    12      51 212     24 972
Торговая и прочая кредиторская
 задолженность                     13      15,086     14,254
Итого капитал                             (15 008)       255
Дивиденды к уплате                              -        229
""")


def check(item_id, label, current, previous, page=6):
    row = dict(item_id=item_id, page=page, label=label, current=current, previous=previous)
    return verify(row, {6: BALANCE}, line_items())


@pytest.mark.parametrize("raw,expected", [("(1 577)", "-1577"), ("1,835,600", "1835600"), ("−5", "-5"), ("229", "229")])
def test_parse_number(raw, expected):
    assert parse_number(raw) == D(expected)


def test_dash_is_not_zero():
    assert parse_number("-") is None


def test_accepts_exact_rows():
    assert check("debt_long_term", "Кредиты и займы", "27 240", "45 076").current == D("27240")
    assert check("equity_total", "Итого капитал", "(15 008)", "255").current == D("-15008")
    assert isinstance(check("trade_payables", "Торговая и прочая кредиторская задолженность", "15 086", "14 254"), Extracted)


@pytest.mark.parametrize("args", [
    ("debt_long_term", "Кредиты и займы", "51 212", "24 972"),    # краткосрочный долг вместо долгосрочного
    ("debt_long_term", "Кредиты и займы", "45 076", "27 240"),    # колонки перепутаны
    ("debt_long_term", "Кредиты и займы", "27 241", "45 076"),    # числа нет в отчёте
    ("equity_total", "Выручка", "(15 008)", "255"),                # чужая подпись
    ("equity_total", "Итого капитал", "15 008", "255"),            # потерян знак
])
def test_rejects_wrong_rows(args):
    assert isinstance(check(*args), Rejected)


def test_tax_sign_comes_from_equation():
    def rows(pbt, tax, net):
        return [Extracted(k, 5, k, D(v), None) for k, v in
                (("profit_before_tax", pbt), ("income_tax", tax), ("net_profit", net))]
    tax = lambda *v: fix_tax_sign(rows(*v))[1].current
    assert tax("86243", "10385", "75858") == D("10385")      # расход без скобок
    assert tax("86243", "-10385", "75858") == D("10385")     # расход в скобках
    assert tax("-16715", "1452", "-15263") == D("-1452")     # налоговый доход


class FakeProvider:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    def ask_json(self, system, text, schema):
        self.calls += 1
        return Answer({"rows": self.answers.pop(0) if self.answers else []}, 10)


def test_wrong_answer_is_retried_once():
    wrong = dict(item_id="debt_long_term", page=6, label="Кредиты и займы", current="51 212", previous="24 972")
    right = dict(wrong, current="27 240", previous="45 076")
    provider = FakeProvider([wrong], [right])
    rows, rejected, tokens = extract("balance", [BALANCE], provider)
    assert [r.current for r in rows] == [D("27240")] and not rejected
    assert provider.calls == 2 and tokens == 20


def test_unanswered_long_question_is_split():
    """Модель стабильно отдаёт пустой ответ на весь список — статьи спрашиваются двумя частями. Фильтр содержания так не обойти."""
    right = dict(item_id="debt_long_term", page=6, label="Кредиты и займы", current="27 240", previous="45 076")

    class Silent(FakeProvider):
        def ask_json(self, system, text, schema):
            wanted = schema["properties"]["rows"]["items"]["properties"]["item_id"]["enum"]
            asked.append(len(wanted))
            if error is LLMBlocked or len(wanted) > 10 and len(asked) == 1:
                raise error("нет ответа")
            return Answer({"rows": [right] if "debt_long_term" in wanted else []}, 10)
    asked, error = [], LLMError
    rows, _, _ = extract("balance", [BALANCE], Silent())
    assert [r.current for r in rows] == [D("27240")] and asked[1] + asked[2] == asked[0]
    asked, error = [], LLMBlocked
    with pytest.raises(LLMBlocked):
        extract("balance", [BALANCE], Silent())
    assert len(asked) == 1


def test_combined_capex_and_mixed_impairment():
    page = Page(8, "Приобретение основных средств и нематериальных активов   (1 840)   (2 863)\n"
                   "Убыток от обесценения и другие расходы   (700)   (5 574)\n")
    ask = lambda i, l, a, b: verify(dict(item_id=i, page=8, label=l, current=a, previous=b), {8: page}, line_items())
    assert ask("capex_ppe", "Приобретение основных средств и нематериальных активов", "(1 840)", "(2 863)").item_id == "capex_combined"
    assert isinstance(ask("impairment_noncurrent", "Убыток от обесценения и другие расходы", "(700)", "(5 574)"), Rejected)


def test_label_of_neighbour_row_is_not_accepted():
    page = Page(27, "Процентный расход по кредитам    (17 147)   (20 481)\nИтого финансовые расходы    (22 373)   (26 632)\n")
    row = dict(item_id="interest_expense", page=27, label="Итого процентный расход", current="(22 373)", previous="(26 632)")
    assert isinstance(verify(row, {27: page}, line_items()), Rejected)


def test_part_of_interest_is_not_total():
    page = Page(27, "Процентный расход по кредитам    (17 147)   (20 481)\n")
    row = dict(item_id="interest_expense", page=27, label="Процентный расход по кредитам", current="(17 147)", previous="(20 481)")
    assert verify(row, {27: page}, line_items()).item_id == "interest_expense_loans"   # часть, а не итог


def test_paid_interest_is_not_accrued():
    page = Page(10, "Проценты уплаченные    (45 914)   (81 355)\n")
    row = dict(item_id="interest_expense", page=10, label="Проценты уплаченные", current="(45 914)", previous="(81 355)")
    assert isinstance(verify(row, {10: page}, line_items()), Rejected)


def test_net_profit_is_not_total_comprehensive_income():
    page = Page(6, """Убыток до налога            (47 889)   (33 686)
Доходы по налогу            11 771     8 527
Итого совокупный расход     (36 118)   (25 159)
Прочий совокупный доход     -          6 354
Итого совокупный расход     (36 118)   (18 805)
""")
    ask = lambda i, l, a, b: dict(item_id=i, page=6, label=l, current=a, previous=b)
    provider = FakeProvider([ask("profit_before_tax", "Убыток до налога", "(47 889)", "(33 686)"),
                             ask("income_tax", "Доходы по налогу", "11 771", "8 527"),
                             ask("net_profit", "Итого совокупный расход", "(36 118)", "(18 805)")])
    rows = {r.item_id: r for r in extract("income", [page], provider)[0]}
    assert rows["net_profit"].previous == D("-25159")
    assert rows["income_tax"].current == D("-11771") and rows["income_tax"].previous == D("-8527")


@pytest.mark.parametrize("item_id,label,fits", [
    ("d_and_a", "Корректировки к прибыли до налога на прибыль", False), ("d_and_a", "Износ, истощение и амортизация", True),
    ("operating_profit", "Прибыль до налогообложения", False), ("operating_profit", "Прибыль от операционной деятельности", True),
    ("inventories", "Запасы и прочие оборотные активы", False), ("inventories", "Запасы", True)])
def test_similar_rows_are_not_confused(item_id, label, fits):
    page = Page(1, f"Оборотные активы\n{label}      463 248      405 585")
    row = dict(item_id=item_id, page=1, label=label, current="463 248", previous="405 585")
    assert isinstance(verify(row, {1: page}, line_items()), Extracted) == fits


def test_note_number_taken_for_the_first_column():
    """Модель ответила «11 и 3 482»: 11 — номер примечания. В строке ровно три числа, поэтому настоящие суммы — два последних."""
    page = Page(5, "Денежные средства и их эквиваленты        11     3 482     2 960\nСредства в банках        12     2 700     2 615     1 900\n")
    ask = lambda label, a, b: verify(dict(item_id="cash_and_equivalents", page=5, label=label, current=a, previous=b), {5: page}, line_items())
    got = ask("Денежные средства и их эквиваленты", "11", "3 482")
    assert (got.current, got.previous) == (3482, 2960)
    assert isinstance(ask("Денежные средства и их эквиваленты", "12", "3 482"), Rejected)   # такого номера в строке нет
    assert isinstance(ask("Средства в банках", "12", "2 700"), Rejected)                    # четыре числа: где суммы, неясно


def test_part_of_client_money_is_not_the_total():
    page = Page(5, "Средства физических лиц        12     4 700     4 500\nДивиденды полученные        9     30     20\n")
    ask = lambda item, label, a, b: verify(dict(item_id=item, page=5, label=label, current=a, previous=b), {5: page}, line_items())
    assert isinstance(ask("customer_accounts", "Средства физических лиц", "4 700", "4 500"), Rejected)
    assert isinstance(ask("customer_accounts_retail", "Средства физических лиц", "4 700", "4 500"), Extracted)
    assert isinstance(ask("dividends_paid", "Дивиденды полученные", "30", "20"), Rejected)

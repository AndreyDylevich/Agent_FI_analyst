"""Тревожные места в тексте отчёта. Фразы — из настоящих отчётов, имена компаний убраны."""

import pytest

from agent import db
from agent.analysis import disclosures
from agent.extract.pdf_text import Page

BOILERPLATE = ("Делаем вывод о правомерности применения руководством допущения непрерывности деятельности, а на основании полученных "
               "аудиторских доказательств – вывод о том, имеется ли существенная неопределенность в связи с событиями или условиями, "
               "в результате которых могут возникнуть значительные сомнения в способности Группы продолжать непрерывно свою деятельность. "
               "Если мы приходим к выводу о наличии существенной неопределенности, мы должны модифицировать наше мнение.")


def signals(text, number=4):
    return {f.signal: f.quote for f in disclosures.find([Page(number, text)])}


@pytest.mark.parametrize("text", [
    BOILERPLATE,
    "Руководство заключило, что существенная неопределенность, которая может вызвать значительные сомнения в ее способности "
    "продолжать свою деятельность непрерывно отсутствуют.",
    "Данные факторы не указывают на наличие существенной неопределенности в отношении непрерывности деятельности.",
    "У Группы не было прочих нарушений ограничительных условий кредитных соглашений с банками.",
    "Группа подтверждает намерения соблюдать ковенанты и не ожидает их нарушения в течение 12 месяцев.",
    "Группа должна соблюдать определенные финансовые и нефинансовые ковенанты на конец каждого периода.",
    "Дебитор нарушил финансовое условие (условия).",
    "По нашему мнению, за исключением влияния вопроса, изложенного в разделе «Основание для выражения мнения с оговоркой» нашего заключения."])
def test_ordinary_text_is_not_a_signal(text):
    assert signals(text) == {}


def test_going_concern():
    assert set(signals(BOILERPLATE + " Данные события и условия, изложенные в Примечании 2, указывают на наличие существенной неопределённости, "
                       "которая может вызвать значительные сомнения в способности Группы продолжать непрерывно свою деятельность.")) == {"going_concern"}


@pytest.mark.parametrize("text,start", [
    ("На Группу распространяются определенные финансовые ограничительные условия, которые на 30 июня 2026 года не были соблюдены Группой.", "На Группу"),
    ("Обстоятельства: ° EBITDA составила (14 725); ° по состоянию на 30 июня 2026 года Группа нарушила ряд финансовых ковенант.", "По состоянию"),
    ("Группа отразила в составе краткосрочных кредитов задолженность, по которой были нарушены ограничительные условия.", "Группа отразила")])
def test_covenant_breach(text, start):
    assert signals(text)["covenant_breach"].startswith(start)


def test_opinion_reason_is_quoted_only_from_opinion():
    text = ("Основание для выражения мнения с оговоркой В примечаниях к отчетности руководство Группы не раскрыло информацию о сегментах "
            "за год. Раскрытие указанной информации является нецелесообразным.")
    assert signals(text) == {"modified_audit_opinion": "В примечаниях к отчетности руководство Группы не раскрыло информацию о сегментах за год"}
    assert signals(text, number=40) == {}


def test_latest_document_wins_and_nothing_is_doubled(tmp_path):
    conn = db.init_db(tmp_path / "a.db")
    conn.execute("INSERT INTO companies (id, ticker, name) VALUES (1, 'A', 'Альфа')")
    for i, (kind, end) in enumerate([("FY", "2024-12-31"), ("FY", "2025-12-31"), ("H1", "2026-06-30")], 1):
        conn.execute("INSERT INTO documents (id, company_id, url, doc_type, period_type, period_end, status) "
                     "VALUES (?, 1, ?, 'ifrs', ?, ?, 'extracted')", (i, f"https://a.example/{i}.pdf", kind, end))
    old, new = disclosures.Finding("covenant_breach", 9, "старое"), disclosures.Finding("covenant_breach", 7, "новое")
    disclosures.save(conn, 1, 1, [disclosures.Finding("going_concern", 1, "два года назад")])
    disclosures.save(conn, 1, 2, [old])
    for _ in range(2):
        disclosures.save(conn, 1, 3, [new])
    assert conn.execute("SELECT count(*) FROM alerts").fetchone()[0] == 3
    [alert] = disclosures.current(conn, 1, "2026-09-30")
    assert alert.quote == "новое" and alert.source == ("Отчёт МСФО за 1 полугодие 2026, стр. 7", "https://a.example/3.pdf#page=7")
    assert [a.quote for a in disclosures.current(conn, 1, "2025-12-31")] == ["старое"]


def test_opinion_reason_may_stand_on_the_next_page():
    """Заголовок раздела внизу одной страницы, причина — на следующей; ссылка ведёт туда, где причина."""
    first = Page(4, "Основание для выражения вывода с оговоркой Мы провели обзорную проверку в соответствии с международным стандартом обзорных проверок. 4")
    second = Page(5, "Нам не удалось получить достаточные доказательства в отношении стороны, обладающей конечным контролем. Прочие сведения.")
    [found] = disclosures.find([first, second])
    assert (found.signal, found.page) == ("modified_audit_opinion", 5) and found.quote.startswith("Нам не удалось получить")
    [alone] = disclosures.find([first])
    assert alone.page == 4 and alone.quote.startswith("Мы провели обзорную проверку")

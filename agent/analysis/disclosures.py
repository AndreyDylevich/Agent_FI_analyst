"""Тревожные места в тексте отчёта: сомнения в непрерывности деятельности, нарушенные ковенанты, оговорки аудитора.

Ищет Python по точным формулировкам, модель не участвует. В каждом аудиторском заключении есть стандартный абзац
с теми же словами («делаем вывод о том, имеется ли существенная неопределённость…») — он сигналом не считается.
"""

import re
import sqlite3
from dataclasses import dataclass

from agent.analysis.alerts import Alert
from agent.config import load
from agent.extract.pdf_text import Page
from agent.report.names import report_title

QUOTE = 330          # длиннее — обрезаем по слову
OPINION_PAGES = 10   # заключение аудитора всегда в начале
BREACH = r"не (?:был[аи]? |был )?соблюд(?:ен|ал)|(?<!не )был[аио]? нарушен|(?<!не )допустил\w* нарушени|(?<!не )нарушил[аи]? "
# «нарушений не было», «не ожидает нарушения», условия в договорах покупателей — не нарушение компании
NO_BREACH = r"не было (?:прочих |иных |каких-либо )?нарушени|не ожидает|дебитор|в случае|в течение .{0,40}не наруш"


@dataclass(frozen=True)
class Finding:
    signal: str   # id из config/thresholds.yaml, qualitative
    page: int
    quote: str


def _text(page: Page) -> str:
    return re.sub(r"\s+", " ", page.text.replace("ё", "е"))


def _sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?;])\s+(?=[А-Я])|[;•°]\s+", text)   # и пункты списка


def _short(quote: str) -> str:
    quote = quote.strip().rstrip(".")
    quote = quote[:1].upper() + quote[1:]
    return quote if len(quote) <= QUOTE else quote[:QUOTE].rsplit(" ", 1)[0] + "…"


def _going_concern(sentence: str) -> bool:
    low = sentence.lower()
    return bool(re.search(r"(?<!не )указыва\w+ на наличие существенн\w+ неопределенност", low)) and "непрерывн" in low


def _covenant(sentence: str) -> bool:
    low = sentence.lower()
    return bool(re.search(r"ковенант|ограничительн\w+ (?:финансов\w+ )?услови|финансов\w+ услови", low)
                and re.search(BREACH, low) and not re.search(NO_BREACH, low))


FAILED = r"не удалось|не име\w+ возможност|не смог|не раскры|не представ|не предостав|отсутству|не получ"   # чего аудитору не хватило
OPINION = (r"Основани[ея] для (?:выражения )?(?:(?:мнения|вывода) с оговоркой|отрицательного (?:мнения|вывода)|"
           r"отказа от выражения (?:мнения|вывода))\s+(?=[А-Я])")


def _opinion(text: str, after: str) -> tuple[str, bool] | None:
    """Причина из раздела «Основание для выражения мнения с оговоркой»: фраза, где сказано, чего аудитору не хватило; нет такой — первая.
    Раздел часто переходит на следующую страницу (after); второе значение — фраза стоит уже там."""
    head = re.search(OPINION, text)
    if head is None:
        return None
    here = re.sub(r"\s+\d{1,3}\s*$", "", text[head.end():])   # номер внизу страницы
    whole = f"{here} {after}"
    sentences = [s.strip() for s in re.findall(r"(.{40,}?\.)(?=\s+[А-Я]|\s*$)", whole)[:3] if len(s) <= 900]
    if not sentences:
        return None
    reason = next((s for s in sentences if re.search(FAILED, s.lower())), sentences[0])
    return reason, whole.find(reason) >= len(here)


def find(pages: list[Page]) -> list[Finding]:
    """По одному месту на каждый вид сигнала — первое в документе."""
    found: dict[str, Finding] = {}
    for index, page in enumerate(pages):
        text = _text(page)
        if page.number <= OPINION_PAGES and (opinion := _opinion(text, _text(pages[index + 1]) if index + 1 < len(pages) else "")):
            reason, later = opinion
            found.setdefault("modified_audit_opinion", Finding("modified_audit_opinion", page.number + later, _short(reason)))
        for sentence in _sentences(text):
            for signal, test in (("going_concern", _going_concern), ("covenant_breach", _covenant)):
                if signal not in found and test(sentence):
                    found[signal] = Finding(signal, page.number, _short(sentence))
    return list(found.values())


def save(conn: sqlite3.Connection, company_id: int, document_id: int, findings: list[Finding]) -> None:
    """Повторная обработка того же документа ничего не дублирует."""
    severity = {s["id"]: s["severity"] for s in load("thresholds")["qualitative"]}
    end = conn.execute("SELECT period_end FROM documents WHERE id = ?", (document_id,)).fetchone()["period_end"]
    with conn:
        for f in findings:
            if not conn.execute("SELECT 1 FROM alerts WHERE document_id = ? AND signal_id = ?", (document_id, f.signal)).fetchone():
                conn.execute("INSERT INTO alerts (company_id, signal_id, kind, severity, period_end, document_id, location, message) "
                             "VALUES (?, ?, 'qualitative', ?, ?, ?, ?, ?)",
                             (company_id, f.signal, severity[f.signal], end, document_id, f"стр. {f.page}", f.quote))


def current(conn: sqlite3.Connection, company_id: int, until: str) -> list[Alert]:
    """Сигналы из последнего годового отчёта и всех более поздних; по каждому виду — самый свежий документ."""
    year = conn.execute("SELECT max(period_end) FROM documents WHERE company_id = ? AND doc_type = 'ifrs' AND period_type = 'FY' "
                        "AND status = 'extracted' AND period_end <= ?", (company_id, until)).fetchone()[0]
    rows = conn.execute("SELECT a.*, d.url, d.period_type, d.title FROM alerts a JOIN documents d ON d.id = a.document_id "
                        "WHERE a.company_id = ? AND a.kind = 'qualitative' AND a.period_end BETWEEN ? AND ? "
                        "ORDER BY a.period_end DESC, a.id", (company_id, year or until, until)).fetchall()
    latest: dict[str, sqlite3.Row] = {}
    for row in rows:
        latest.setdefault(row["signal_id"], row)
    result = []
    for signal in load("thresholds")["qualitative"]:
        row = latest.get(signal["id"])
        if row:
            page = row["location"].removeprefix("стр. ")
            source = (f"{report_title(row)}, {row['location']}", f"{row['url']}#page={page}")
            result.append(Alert(signal["severity"], signal["message"], None, "", signal.get("means", ""), signal.get("leads_to", ""),
                                quote=row["message"] if signal.get("quote") else "", source=source))
    return result

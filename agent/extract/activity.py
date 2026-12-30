"""Чем занимается компания — её же словами из годового отчёта: одна фраза дословно и страница."""

import re
import sqlite3

from agent.analysis.disclosures import _sentences, _text
from agent.extract.pdf_text import Page

LENGTH = 460   # длиннее — обрезаем по запятой
PAGES = 45   # описание бизнеса всегда в первых примечаниях
# от прямого определения к описанию через сегменты; берётся первое, что нашлось
PATTERNS = (
    r"основн\w+ (?:вид\w*|направлени\w+) (?:\w+ )?деятельности\b.{0,120}\bявля",
    r"^(?:группа|компания|общество)\b.{0,80}(?:специализируется на|предоставляет широкий|занимается|производит|является одн\w+ из (?:крупнейш|ведущ))",
    r"^(?:группа|компания)\b.{0,40}осуществляет деятельность в рамках следующих .{0,20}сегментов",
)


def _tidy(sentence: str) -> str:
    text = " ".join(re.sub(r"[\uf000-\uf0ff•▪]", " ", sentence).split()).rstrip(".")
    text = re.sub(r" ([,.;:)])", r"\1", text)
    return text if len(text) <= LENGTH else re.split(r"[,;] [^,;]*$", text[:LENGTH])[0] + "…"


def find(pages: list[Page]) -> tuple[int, str] | None:
    sentences = [(p.number, s.strip()) for p in pages[:PAGES] for s in _sentences(_text(p)) if 60 <= len(s.strip()) <= 1500]
    for pattern in PATTERNS:
        for number, sentence in sentences:
            if re.search(pattern, sentence.lower()):
                return number, _tidy(sentence)
    return None


def save(conn: sqlite3.Connection, company_id: int, document_id: int, industry_id: str, found: tuple[int, str]) -> None:
    if conn.execute("SELECT 1 FROM company_industry WHERE document_id = ?", (document_id,)).fetchone():
        return
    page, quote = found
    with conn:
        conn.execute("INSERT INTO company_industry (company_id, industry_id, business_model, document_id, location, origin, valid_from) "
                     "SELECT ?, ?, ?, id, ?, 'auto', period_end FROM documents WHERE id = ?", (company_id, industry_id, quote, f"стр. {page}", document_id))


def current(conn: sqlite3.Connection, company_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT i.business_model, i.location, d.url, d.period_type, d.period_end, d.title FROM company_industry i "
                        "JOIN documents d ON d.id = i.document_id WHERE i.company_id = ? AND i.business_model IS NOT NULL "
                        "ORDER BY i.valid_from DESC, i.id DESC", (company_id,)).fetchone()

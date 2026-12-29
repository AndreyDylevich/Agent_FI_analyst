"""PDF → текст страниц и поиск нужных форм. Числа здесь не извлекаются."""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader

from agent.config import ROOT


@dataclass(frozen=True)
class Page:
    number: int          # физический номер страницы PDF, с единицы
    text: str
    ocr: bool = False    # текст распознан с картинки


def ocr(path: Path, number: int, dpi: int = 300) -> str:
    """Распознанная страница; повторно тот же файл не распознаём — результат лежит в data/cache."""
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:24]
    cached = ROOT / "data" / "cache" / f"ocr_{digest}_{number}_{dpi}.txt"
    if not cached.exists():
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_text(_recognize(path, number, dpi), encoding="utf-8")
    return cached.read_text(encoding="utf-8")


def _recognize(path: Path, number: int, dpi: int) -> str:
    """Распознаёт одну страницу локально (Poppler + Tesseract), сохраняя расстояния между колонками."""
    if not shutil.which("pdftoppm") or not shutil.which("tesseract"):
        raise RuntimeError("Страница без текста, а для распознавания нужны pdftoppm и tesseract")
    with tempfile.TemporaryDirectory() as directory:
        image = Path(directory) / "page"
        subprocess.run(["pdftoppm", "-f", str(number), "-singlefile", "-r", str(dpi), "-png", str(path), str(image)],
                       check=True, capture_output=True, timeout=60)
        result = subprocess.run(["tesseract", f"{image}.png", "stdout", "-l", "rus+eng", "--psm", "6",
                                 "-c", "preserve_interword_spaces=1"],
                                check=True, capture_output=True, text=True, timeout=90,
                                env={**os.environ, "OMP_THREAD_LIMIT": "1"})
        # распознавание путает круглые скобки с фигурными и квадратными, а рамки — с «|»
        return result.stdout.translate(str.maketrans("{}[]|", "()() "))


def read_pdf(path: Path, limit: int | None = None) -> list[Page]:
    """limit — прочитать только первые страницы: распознавание длинного скана занимает минуты."""
    reader = PdfReader(path)
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("PDF защищён паролем")
    texts = {n: p.extract_text(extraction_mode="layout") or "" for n, p in enumerate(reader.pages[:limit], 1)}
    scanned = [n for n, text in texts.items() if len(re.sub(r"\s", "", text)) < 30]
    if _cyrillic("".join(texts.values())) > 0.5:
        # в русском отчёте страница из латиницы — испорченный текст под картинкой («Bblpy4Ka» вместо «Выручка»)
        scanned += [n for n, text in texts.items() if n not in scanned and _cyrillic(text) < 0.3]
    with ThreadPoolExecutor(max_workers=4) as pool:   # распознавание долгое — по 4 страницы сразу
        recognized = dict(zip(scanned, pool.map(lambda n: ocr(path, n), scanned)))
    return [Page(n, recognized.get(n, text), ocr=n in recognized) for n, text in texts.items()]


def _cyrillic(text: str) -> float:
    """Доля кириллицы среди букв."""
    letters = [c for c in text.lower() if c.isalpha()]
    return sum("а" <= c <= "я" or c == "ё" for c in letters) / len(letters) if letters else 1.0


def flat(text: str) -> str:
    """Нижний регистр, ё → е, одиночные пробелы — для поиска."""
    return " ".join(text.lower().replace("ё", "е").split())


FORMS = {
    "balance": r"отчеты?(?: .{0,40}?)? о финансовом положении|statement of financial position",
    "income": r"отчеты?(?: .{0,40}?)? о прибылях (?:и|или) убытках|отчеты?(?: .{0,40}?)? о прибыли|statement of profit or loss|income statement",
    "cash_flow": r"отчеты?(?: .{0,40}?)? о движении денежных средств|statement of cash flows",
}
NOTE_INTEREST = r"процентны[йе]\s+расход|расходы по процентам|interest expense"
NOT_A_FORM = r"содержание|примечания к|заключение|notes to|table of contents"


def find_pages(pages: list[Page]) -> dict[str, list[Page]]:
    """Основные формы — по заголовку вверху страницы; примечание о процентах — по содержанию."""
    found: dict[str, list[Page]] = {name: [] for name in (*FORMS, "note_interest")}
    reserve = []   # примечания, где есть строка с процентами по аренде, но нет процентных доходов
    for page in pages:
        head, body = flat(page.text)[:400], flat(page.text)
        if not re.search(NOT_A_FORM, head):
            for name, pattern in FORMS.items():
                # в части PDF слова разорваны пробелами («ОТ ЧЕТ О ПРИБЫЛЯХ»), поэтому сравниваем и без пробелов
                if (re.search(pattern, head) or re.search(pattern.replace(" ", ""), head.replace(" ", ""))) and len(re.findall(r"\d[ ,]\d{3}\b", body)) >= 5:
                    found[name].append(page)
                    break
        elif re.search(r"примечания к|notes to", head):
            # нужна таблица с процентами по аренде и по кредитам, а не простое упоминание
            if (re.search(NOTE_INTEREST, body) and re.search(r"аренд|lease", body)
                    and re.search(r"финансовые (доходы|расходы)|finance (income|costs)", body)
                    and re.search(r"процентные доходы|процентный доход|interest income", body)):
                found["note_interest"].append(page)
            elif (re.search(NOTE_INTEREST, body) and re.search(r"финансовые расходы|finance costs", body)
                  and any(re.search(r"аренд|lease", flat(line)) and re.search(r"\s{2,}\(?\d[\d ,]*\)?\s*$", line)
                          for line in page.text.splitlines())):
                reserve.append(page)
    found["note_interest"] = (found["note_interest"] or reserve)[:3]
    return found

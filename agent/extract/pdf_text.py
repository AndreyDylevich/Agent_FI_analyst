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


def _torn(texts: dict[int, str]) -> bool:
    """Буквы в файле расставлены так, что слова и числа рвутся: «202  5 г.», «16   68  5» вместо «16 685». Видно по разорванным годам."""
    return len(re.findall(r"(?<!\d)20(?: {1,4}\d ?\d|\d {1,4}\d) ?г(?:\.|од)", "\n".join(texts.values()))) >= 3


def _poppler(path: Path) -> dict[int, str]:
    """Тот же текст, прочитанный другой программой (pdftotext): она собирает разорванные числа по расстояниям между буквами."""
    if not shutil.which("pdftotext"):
        return {}
    done = subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True, capture_output=True, timeout=60)
    return dict(enumerate(done.stdout.decode("utf-8", "replace").split("\f"), 1))


def read_pdf(path: Path, limit: int | None = None) -> list[Page]:
    """limit — прочитать только первые страницы: распознавание длинного скана занимает минуты."""
    reader = PdfReader(path)
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("PDF защищён паролем")
    texts = {n: p.extract_text(extraction_mode="layout") or "" for n, p in enumerate(reader.pages[:limit], 1)}
    if _torn(texts):
        texts |= {n: text for n, text in _poppler(path).items() if n in texts and text.strip()}
    scanned = [n for n, text in texts.items() if len(re.sub(r"\s", "", text)) < 30]
    if _cyrillic("".join(texts.values())) > 0.5:
        # в русском отчёте страница из латиницы — испорченный текст под картинкой («Bblpy4Ka» вместо «Выручка»)
        scanned += [n for n, text in texts.items() if n not in scanned and _cyrillic(text) < 0.3]
    with ThreadPoolExecutor(max_workers=4) as pool:   # распознавание долгое — по 4 страницы сразу
        recognized = dict(zip(scanned, pool.map(lambda n: ocr(path, n), scanned)))
    return [Page(n, tidy(recognized.get(n, text), scan=n in recognized), ocr=n in recognized) for n, text in texts.items()]


def tidy(text: str, *, scan: bool = False) -> str:
    """Разделитель тысяч бывает апострофом: «816'587» → «816 587», дальше все числа читаются одинаково."""
    return re.sub(r"(?<=\d)['’‘`´](?=\d{3}(?!\d))", " ", _glued(text) if scan else text)


def _glued(text: str) -> str:
    """Скан: распознавание теряет или добавляет пробел внутри числа. Исправляется, только если прочитать можно одним способом:
    «1925 482» → «1 925 482» (в первой группе не бывает четырёх цифр), «1 925.482» → «1 925 482», «828'67 1» → «828'671» (после апострофа всегда три цифры)."""
    text = re.sub(r"(?<![\w.,'’])(?<!\d )(\d)(\d{3}) (\d{3})(?= \d{3}(?!\d)|\)|\s{2}|\s*$)", r"\1 \2 \3", text, flags=re.M)
    # «23932 879» → «23 932 879»: пять цифр не могут быть продолжением числа, значит, с них начинается новое
    text = re.sub(r"(?<![\w.,'’])(\(?)(\d{2})(\d{3}) (\d{3})(?= \d{3}(?!\d)|\)|\s{2}|\s*$)", r"\1\2 \3 \4", text, flags=re.M)
    text = re.sub(r"(?<![\w.,'’])(\(?\d{1,3}(?: \d{3})*) (\d{3})(\d{3})(?=\)|\s\(?\d{1,3} \d{3}|\s{2}|\s*$)", r"\1 \2 \3", text, flags=re.M)   # «4 531986» → «4 531 986»
    text = re.sub(r"(?<=\d \d{3})[.,](?=\d{3}(?:\)|\s{2}|\s*$))", " ", text, flags=re.M)
    text = re.sub(r"(?<=\s\s)[=~](?=\s\s)", "-", text)   # прочерк в пустой ячейке читается как «=»
    return re.sub(r"(?<=\d)(['’‘`´])(\d) ?(\d) ?(\d)(?=\)|\s{2}|\s*$)", r"\1\2\3\4", text, flags=re.M)


def _cyrillic(text: str) -> float:
    """Доля кириллицы среди букв."""
    letters = [c for c in text.lower() if c.isalpha()]
    return sum("а" <= c <= "я" or c == "ё" for c in letters) / len(letters) if letters else 1.0


def flat(text: str) -> str:
    """Нижний регистр, ё → е, одиночные пробелы — для поиска."""
    return " ".join(text.lower().replace("ё", "е").split())


FORMS = {
    "balance": r"отчеты?(?: .{0,40}?)? о финансовом положении|консолидированн\w+ (?:[\w-]+ )?баланс\b|statement of financial position",
    "income": r"отчеты?(?: .{0,40}?)? о прибылях (?:и|или) убытках|отчеты?(?: .{0,40}?)? о прибыли|statement of profit or loss|income statement",
    "cash_flow": r"отчеты?(?: .{0,40}?)? о движении денежных средств|statement of cash flows",
}
# прибыль и прочий совокупный доход бывают одним отчётом; если есть отдельный отчёт о прибылях, эта форма не нужна
SINGLE_INCOME = r"отчеты?(?: .{0,40}?)? о совокупном доходе|statement of comprehensive income"
NOTE_INTEREST = r"процентны[йе]\s+расход|расходы по процентам|interest expense"
NOT_A_FORM = r"содержание|примечания к|заключение|notes to|table of contents"


def _head(page: Page) -> str:
    """Начало страницы. На скане логотип попадает внутрь заголовка («отчет о Х5 финансовом положении»), поэтому обрывки
    короче четырёх букв, кроме предлогов и союзов, отбрасываются."""
    text = flat(page.text)[:400]
    small = {"о", "об", "и", "или", "к", "за", "по", "на", "of", "or", "and", "to"}
    return " ".join(w for w in text.split() if len(w) > 3 or w in small) if page.ocr else text


def _interest_rows(page: Page) -> bool:
    """Рядом стоят две строки таблицы: проценты по кредитам и проценты по аренде. Заголовок примечания при этом бывает любым."""
    rows = [flat(line) for line in page.text.splitlines() if re.search(r"\s{2,}\(?\d[\d ,]*\)?\s*$", line)]
    loans = [i for i, r in enumerate(rows) if re.match(r"(?:процент|расходы в виде процент|interest).{0,40}(?:кредит|займ|заем|облигац|долгов|loans|borrowings)", r)]
    return any(re.match(r"(?:процент|расходы в виде процент|interest).{0,40}(?:аренд|lease)", r) for i in loans for r in rows[i + 1:i + 4])


def find_pages(pages: list[Page]) -> dict[str, list[Page]]:
    """Основные формы — по заголовку вверху страницы; примечание о процентах — по содержанию."""
    found: dict[str, list[Page]] = {name: [] for name in (*FORMS, "note_interest")}
    single: list[Page] = []
    reserve = []   # примечания, где есть строка с процентами по аренде, но нет процентных доходов
    for page in pages:
        head, body = _head(page), flat(page.text)
        if not re.search(NOT_A_FORM, head):
            for name, pattern in FORMS.items():
                # в части PDF слова разорваны пробелами («ОТ ЧЕТ О ПРИБЫЛЯХ»), поэтому сравниваем и без пробелов
                if (re.search(pattern, head) or re.search(pattern.replace(" ", ""), head.replace(" ", ""))) and len(re.findall(r"\d[ ,]\d{3}\b", body)) >= 5:
                    found[name].append(page)
                    break
            else:
                if re.search(SINGLE_INCOME, head) and re.search(r"выручк|revenue|процентные доходы", body) and len(re.findall(r"\d[ ,]\d{3}\b", body)) >= 5:
                    single.append(page)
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
            elif _interest_rows(page):
                reserve.append(page)
    found["income"] = found["income"] or single
    found["note_interest"] = (found["note_interest"] or reserve)[:3]
    return found

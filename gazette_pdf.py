"""Read Gazette position tables and OCR image-only pages without mixing positions."""

from dataclasses import dataclass
from contextlib import closing
import datetime as dt
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
import threading

import pdfplumber
import pypdfium2
from pypdf import PdfReader

from education import fold


PDFIUM_LOCK = threading.Lock()
POSITION_HEADERS = {
    "unvan", "unvani", "kadro unvani", "pozisyon unvani", "kadro", "pozisyon",
    "kadro pozisyon unvani", "kadro unvan",
}
CONDITION_HEADERS = {
    "niteligi", "nitelikler", "nitelikleri", "aranan nitelikler", "aranilan nitelikler", "ogrenim sarti",
    "ozel sartlar", "aranan ozel sartlar", "basvuru sartlari", "aciklama", "aciklamalar", "mezuniyet sarti",
}
CODE_HEADERS = {
    "sira no", "sira", "ilan no", "ilan numarasi", "ilan kodu", "pozisyon kodu", "kadro kodu", "kadro no",
}
ROLE_LINE = re.compile(
    r"(?m)^\s*(?P<code>[A-ZÇĞİÖŞÜ]{1,8}[ -]?\d{1,4})\s*[-–:.)]\s*(?P<title>[^\n]{4,140})"
)
ROLE_TITLE = re.compile(
    r"\b(?:muhendis|memur(?:u)?|tekniker|teknisyen|personel(?:i)?|hemsire|veteriner|avukat|zabita|"
    r"gorevlisi|uzman|psikolog|diyetisyen|sehir plancisi|istatistikci)\b"
)
TEXT_BULLET = re.compile(r"(?m)^[ \t]*(?:[a-zçğıöşü][.)-]|[-•–])", re.IGNORECASE)
PAGE_LIMIT = 60
MIN_OCR_CONFIDENCE = 80


@dataclass(frozen=True)
class Position:
    code: str
    title: str
    conditions: str
    page: int
    method: str


def image_content(resources, depth=0):
    objects = resources.get_object().get("/XObject") if resources else None
    if not objects or depth > 4:
        return False
    for reference in objects.get_object().values():
        obj = reference.get_object()
        if obj.get("/Subtype") == "/Image" and obj.get("/Width", 0) * obj.get("/Height", 0) >= 800_000:
            return True
        if obj.get("/Subtype") == "/Form" and image_content(obj.get("/Resources"), depth + 1):
            return True
    return False


class Ocr:
    def __init__(self):
        self.process = None
        self.lock = threading.Lock()

    def read(self, raw, indexes):
        if not indexes:
            return {}
        with tempfile.TemporaryDirectory(prefix="kpss-ocr-") as scratch:
            files = []
            # PDFium methods cannot run concurrently within a process.
            with PDFIUM_LOCK, pypdfium2.PdfDocument(raw) as document:
                for index in indexes:
                    file = Path(scratch) / f"page-{index}.png"
                    with closing(document[index]) as page:
                        scale = min(2.6, 2400 / max(page.get_size()))
                        with closing(page.render(scale=scale, grayscale=True)) as bitmap:
                            bitmap.to_pil().save(file)
                    files.append(str(file))
            with self.lock:
                if self.process is None or self.process.poll() is not None:
                    self.process = subprocess.Popen(
                        ["node", str(Path(__file__).with_name("ocr.cjs"))],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                    )
                self.process.stdin.write(json.dumps(files) + "\n")
                self.process.stdin.flush()
                reply = self.process.stdout.readline()
                results = json.loads(reply) if reply else None
                if not isinstance(results, list) or len(results) != len(files):
                    raise ValueError("OCR yanıtı alınamadı")
            return dict(zip(indexes, results))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.process is not None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process.stdout.close()


class Document:
    def __init__(self, raw):
        self.raw = raw
        if not raw.startswith(b"%PDF-"):
            raise ValueError("Resmî Gazete PDF biçimi değişti")
        reader = PdfReader(io.BytesIO(raw))
        if not 0 < len(reader.pages) <= PAGE_LIMIT:
            raise ValueError("PDF sayfa sınırı aşıldı")
        self.pages = [page.extract_text() or "" for page in reader.pages]
        self.images = [
            index for index, (page, text) in enumerate(zip(reader.pages, self.pages))
            if len("".join(text.split())) < 250 and image_content(page.get("/Resources"))
        ]
        self.ocr_pages = {}

    def read_images(self, ocr, indexes):
        missing = [index for index in indexes if index not in self.ocr_pages]
        self.ocr_pages.update(ocr.read(self.raw, missing))

    def text(self, index):
        return self.ocr_pages[index]["text"] if self.has_ocr_text(index) else self.pages[index]

    def has_ocr_text(self, index):
        result = self.ocr_pages.get(index)
        return bool(result and result["confidence"] >= MIN_OCR_CONFIDENCE and result["text"].strip())

    def positions(self):
        positions = []
        with pdfplumber.open(io.BytesIO(self.raw)) as tables:
            for index, text in enumerate(self.pages):
                if index not in self.images and re.search(r"\b(?:unvan[ıi]?|nitelik\w*|pozisyon)\b", text, re.I):
                    for cells in tables.pages[index].extract_tables():
                        positions.extend(table_positions(cells, index + 1))
                source = self.text(index)
                method = "ocr" if self.has_ocr_text(index) else "text"
                positions.extend(labelled_positions(source, index + 1, method))
        return positions


def table_positions(cells, page):
    for index, row in enumerate(cells):
        headers = [fold(cell or "") for cell in row]
        title_columns = [column for column, name in enumerate(headers) if name in POSITION_HEADERS]
        condition_columns = [column for column, name in enumerate(headers) if name in CONDITION_HEADERS]
        if len(title_columns) != 1 or len(condition_columns) != 1:
            continue
        code_column = next((column for column, name in enumerate(headers) if name in CODE_HEADERS), None)
        title_column, condition_column = title_columns[0], condition_columns[0]
        for data in cells[index + 1:]:
            title = " ".join((data[title_column] or "").split())
            conditions = data[condition_column]
            if not title or not conditions:
                continue
            code = " ".join((data[code_column] or "").split()) if code_column is not None else ""
            yield Position(code, title, conditions, page, "table")
        return


def labelled_positions(text, page, method):
    headings = list(ROLE_LINE.finditer(text))
    for index, heading in enumerate(headings):
        title = heading["title"].strip()
        if not ROLE_TITLE.search(fold(title)):
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        body = text[heading.end():end].strip()
        if TEXT_BULLET.match(body):
            yield Position(heading["code"], title, body, page, method)


def verified_positions(positions, catalog):
    groups = {}
    for position in positions:
        identity = fold(position.code).replace(" ", "") if position.code else fold(position.title)
        groups.setdefault(identity, []).append(position)
    for identity, group in groups.items():
        requirements = {catalog.requirement(position.conditions) for position in group}
        if len(requirements) == 1 and None not in requirements and len({fold(row.title) for row in group}) == 1:
            code = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
            yield code, group[0], requirements.pop()


def application_times(text, timezone):
    def read(label):
        dates = re.findall(
            rf"{label}[ \t]*:?[ \t]*(\d{{1,2}}[./]\d{{1,2}}[./]20\d{{2}})"
            r"[ \t]*(?:[-–]|saat)?[ \t]*(\d{1,2}[:.]\d{2})(?!\d)", text, re.IGNORECASE,
        )
        if len(set(dates)) != 1:
            return 0
        day, clock = dates[0]
        try:
            result = dt.datetime.strptime(day.replace("/", ".") + " " + clock.replace(".", ":"), "%d.%m.%Y %H:%M")
            return int(result.replace(tzinfo=timezone).timestamp() * 1000)
        except ValueError:
            return 0

    start = read(r"başvuru başlangıç tarihi(?: ve saati)?")
    end = read(r"son başvuru tarihi(?: ve saati)?")
    return (start, end) if 0 < start < end else (0, 0)

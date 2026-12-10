"""Read Gazette position tables and OCR image-only pages without mixing positions."""

from dataclasses import dataclass, replace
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
from PIL import Image, ImageOps

from education import fold
from raster_table import Word, ocr_words, recognize_cells, ruled_grids, table_image
from spatial_table import spatial_rows


PDFIUM_LOCK = threading.Lock()
POSITION_HEADERS = {
    "unvan", "unvani", "kadro unvani", "pozisyon unvani", "kadro", "pozisyon",
    "kadro pozisyon unvani", "kadro unvan", "pozisyon adi", "pozisyonu", "kadro adi", "kadrosu",
}
CONDITION_HEADERS = {
    "niteligi", "nitelikler", "nitelikleri", "aranan nitelikler", "aranilan nitelikler", "ogrenim sarti",
    "ozel sartlar", "aranan ozel sartlar", "basvuru sartlari", "aciklama", "aciklamalar", "mezuniyet sarti",
    "aranilan nitelikler gorev tanimi", "aranan nitelikler gorev tanimi", "ogrenim dallari ve ozel sartlar",
    "ilan sarti", "ilan sartlari", "ozel kosullar", "nitelik ve ozel sartlar", "ozel nitelikler",
    "nitelik aciklamasi",
}
EDUCATION_HEADERS = {"ogrenim durumu", "mezuniyet", "egitim durumu", "mezuniyet durumu", "ogrenim"}
CODE_HEADERS = {
    "sira no", "sira", "ilan no", "ilan numarasi", "ilan kodu", "pozisyon kodu", "kadro kodu", "kadro no",
    "unvan kodu", "ilan sira no", "ilan detay no", "s no", "sno", "basvuru no",
}
SUBJECT_HEADERS = {"bolum", "bolumu", "bolum anabilim dali program", "bolum ana bilim dali program", "program"}
POSITION_CODE = re.compile(r"[A-ZÇĞİÖŞÜ]{0,8}[- ./]?\d{1,8}(?:[./-]\d{1,8}){0,2}", re.I)
LEVEL_HINTS = {"lisans": "LISANS", "on lisans": "ON_LISANS", "onlisans": "ON_LISANS",
               "ortaogretim": "ORTAOGRETIM", "lise": "ORTAOGRETIM"}
ROLE_LINE = re.compile(
    r"(?m)^\s*(?P<code>[A-ZÇĞİÖŞÜ]{1,8}[ -]?\d{1,4})\s*[-–:.)]\s*(?P<title>[^\n]{4,140})"
)
ROLE_TITLE = re.compile(
    r"\b(?:muhendis(?:i)?|memur(?:u)?|tekniker(?:i)?|teknisyen(?:i)?|personel(?:i)?|hemsire|veteriner|avukat|zabita|isci|"
    r"gorevlisi|uzman|psikolog|diyetisyen|sehir plancisi|istatistikci|ogretim uyesi|ars gor|ogr gor|"
    r"profesor|docent|laborant|tabibi|eczaci|fizyoterapist|isletmeni|ebe|biolog|biyolog)\b"
)
SPATIAL_TITLE = re.compile(
    r"(?:(?:dr )?(?:ogr|ogretim) uyesi|doktor ogretim uyesi|(?:ars gor|arastirma gorevlisi)|"
    r"(?:ogr gor|ogretim gorevlisi)(?: ders vermekle gorevli| ders verecek| uygulamali birim)?|"
    r"prof(?: dr)?|profesor|doc(?: dr)?|docent|tekniker|teknisyen|zabita memuru|buro personeli|muhendis|hemsire|"
    r"destek personeli|avukat|psikolog|saglik teknikeri|mufettis yardimcisi|uzman yardimcisi)"
)
TEXT_BULLET = re.compile(r"(?m)^[ \t]*(?:[a-zçğıöşü][.)-]|[-•–])", re.IGNORECASE)
SECTION_HEADING = re.compile(
    r"(?im)^[ \t]*(?:(?P<section>[^\r\n:]{4,90})\s+teşkilatında\s+istihdam\s+edilecek\s+pozisyonlar"
    r"|(?P<role>[^\r\n:]{4,100})\s+pozisyonu\s+için)[ \t]*:[ \t]*$"
)
FIRST_REQUIREMENT = re.compile(r"(?ms)^\s*a[.)][ \t]*(.+?)(?=^[ \t]*b[.)][ \t]*)")
PAGE_LIMIT = 60
MIN_OCR_CONFIDENCE = 80


@dataclass(frozen=True)
class Position:
    code: str
    title: str
    conditions: str
    page: int
    method: str
    level_hint: str | None = None


@dataclass(frozen=True)
class Columns:
    title: int
    conditions: int
    code: int | None
    subject: int | None
    education: int | None = None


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
                    self.render(document, index).save(file)
                    files.append(str(file))
            return dict(zip(indexes, self.recognize(files)))

    def read_tables(self, raw, indexes):
        if not indexes:
            return []
        with tempfile.TemporaryDirectory(prefix="kpss-ocr-table-") as scratch:
            tables = []
            with PDFIUM_LOCK, pypdfium2.PdfDocument(raw) as document:
                for index in indexes:
                    image = self.render(document, index)
                    for number, grid in enumerate(ruled_grids(image)):
                        sheet, cells = table_image(image, grid)
                        path = Path(scratch) / f"table-{index}-{number}.png"
                        sheet.save(path)
                        tables.append((path, index + 1, number, cells))
            results = self.recognize([str(path) for path, _, _, _ in tables], table=True)
            rows = []
            for (path, page, number, boxes), result in zip(tables, results):
                if result and result.get("tsv"):
                    cells = recognize_cells(result["tsv"], boxes)
                    self.recover_structure(path, cells, boxes)
                    rows.append((page, number, cells))
                elif result is None:
                    raise ValueError("Tablo OCR yanıtı alınamadı")
            return rows

    def recover_structure(self, path, cells, boxes):
        if table_header(cells) is None:
            # Re-read the leading cells when OCR left a likely header incomplete.
            candidates = [index for index, row in enumerate(cells[:2])
                          if any(fold(text) in POSITION_HEADERS | CONDITION_HEADERS | CODE_HEADERS | EDUCATION_HEADERS
                                 for text in row)]
            self.recover_cells(path, cells, boxes, [(row, col) for row in candidates for col in range(len(cells[row]))])
        header = table_header(cells)
        if header:
            first, columns = header
            missing = [(index, columns.title) for index, row in enumerate(cells[first + 1:], first + 1)
                       if not ROLE_TITLE.search(fold(row[columns.title])) and (
                           row[columns.conditions] or (columns.education is not None and row[columns.education])
                       )]
            self.recover_cells(path, cells, boxes, missing)

    def recover_cells(self, path, cells, boxes, indexes):
        if not indexes:
            return
        files = []
        with Image.open(path) as sheet:
            for row, column in indexes:
                source = sheet.crop(boxes[row][column])
                enlarged = source.resize((source.width * 2, source.height * 2), Image.Resampling.BICUBIC)
                destination = path.with_name(f"{path.stem}-cell-{row}-{column}.png")
                ImageOps.expand(enlarged, border=20, fill=255).save(destination)
                files.append(str(destination))
        for (row, column), result in zip(indexes, self.recognize(files, cell=True)):
            if result and result["confidence"] >= 78 and result["text"].strip():
                cells[row][column] = result["text"].strip()

    @staticmethod
    def render(document, index):
        with closing(document[index]) as page:
            scale = min(2.6, 2400 / max(page.get_size()))
            with closing(page.render(scale=scale, grayscale=True)) as bitmap:
                return bitmap.to_pil().convert("L").copy()

    def recognize(self, files, table=False, cell=False):
        if not files:
            return []
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                self.process = subprocess.Popen(
                    ["node", str(Path(__file__).with_name("ocr.cjs"))],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                )
            self.process.stdin.write(json.dumps({"files": files, "table": table, "cell": cell}) + "\n")
            self.process.stdin.flush()
            reply = self.process.stdout.readline()
            results = json.loads(reply) if reply else None
            if not isinstance(results, list) or len(results) != len(files):
                raise ValueError("OCR yanıtı alınamadı")
        return results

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

    def positions(self, ocr=None):
        positions = []
        previous = []
        section = ""
        raster = []
        spatial = []
        with pdfplumber.open(io.BytesIO(self.raw)) as tables:
            for index in range(len(self.pages)):
                page, layouts = index + 1, []
                count = len(positions)
                if index not in self.images:
                    for table in tables.pages[index].find_tables():
                        cells = table.extract()
                        edges = tuple(column.bbox[0] for column in table.columns) + (table.bbox[2],)
                        header = table_header(cells)
                        if header:
                            first, columns = header
                            positions.extend(column_positions(cells[first + 1:], columns, page))
                            layouts.append((edges, columns))
                        else:
                            positions.extend(labelled_table(cells, page))
                            columns = next((columns for old_edges, columns in previous
                                            if len(edges) == len(old_edges)
                                            and max(abs(a - b) for a, b in zip(edges, old_edges)) <= 4), None)
                            if columns and table.bbox[1] < 180:
                                recovered = list(column_positions(cells, columns, page, continuation=True))
                                if recovered:
                                    positions.extend(recovered)
                                    layouts.append((edges, columns))
                previous = layouts
                source = self.text(index)
                method = "ocr" if self.has_ocr_text(index) else "text"
                positions.extend(labelled_positions(source, index + 1, method))
                positions_for_section, section = scoped_positions(source, index + 1, method, section)
                positions.extend(positions_for_section)
                if index in self.images:
                    result = self.ocr_pages.get(index)
                    words = list(ocr_words(result.get("tsv") or "")) if result else []
                else:
                    words = [Word(word["text"], word["x0"], word["top"], word["x1"] - word["x0"],
                                  word["bottom"] - word["top"], 100)
                             for word in tables.pages[index].extract_words(x_tolerance=1.8, y_tolerance=2.2)]
                recovered, spatial = spatial_rows(words, spatial)
                if len(positions) == count:
                    positions.extend(Position(f"position-{page}-{anchor}", title, conditions, page, "spatial")
                                     for anchor, title, conditions in recovered if SPATIAL_TITLE.fullmatch(fold(title)))
                if len(positions) == count and (index in self.images or likely_digital_table(source)):
                    raster.append(index)
        if ocr is not None:
            for page, number, cells in ocr.read_tables(self.raw, raster):
                positions.extend(scanned_table_positions(cells, page, number))
        return positions


def likely_digital_table(text):
    normalized = fold(text)
    return bool(re.search(r"\b(?:unvan|unvani|pozisyon)\b", normalized)
                and re.search(r"\b(?:niteligi|nitelikler|ozel sartlar|kosullar|ilan sarti|aciklama|mezuniyet)\b", normalized))


def scanned_table_positions(cells, page, table_index=0):
    header = table_header(cells)
    if not header:
        return
    first, columns = header
    for index, row in enumerate(cells[first + 1:], first + 1):
        for position in column_positions([row], columns, page, method="ocr-table"):
            if position.conditions and ROLE_TITLE.search(fold(position.title)):
                yield replace(position, code=f"ocr-table-{page}-{table_index}-{index}")


def table_header(cells):
    for index, row in enumerate(cells):
        headers = [fold(cell or "") for cell in row]
        title_columns = [column for column, name in enumerate(headers) if name in POSITION_HEADERS]
        condition_columns = [column for column, name in enumerate(headers) if name in CONDITION_HEADERS]
        if len(title_columns) != 1 or len(condition_columns) != 1:
            continue
        code = next((column for column, name in enumerate(headers) if name in CODE_HEADERS), None)
        subject = next((column for column, name in enumerate(headers) if name in SUBJECT_HEADERS), None)
        education = next((column for column, name in enumerate(headers) if name in EDUCATION_HEADERS), None)
        return index, Columns(title_columns[0], condition_columns[0], code, subject, education)
    return None


def column_positions(cells, columns, page, continuation=False, method="table"):
    current = None
    for data in cells:
        title = " ".join((data[columns.title] or "").split())
        conditions = data[columns.conditions] or ""
        education = (data[columns.education] or "") if columns.education is not None else ""
        level_hint = LEVEL_HINTS.get(fold(education))
        if education and level_hint is None:
            conditions = f"- {education}\n- {conditions}" if conditions else education
        code = re.sub(r"\s+", "", data[columns.code] or "") if columns.code is not None else ""
        if not title:
            # A vertically merged title/code cell may have additional lines within its own row.
            if current and conditions and data[columns.title] is None and (
                columns.code is None or data[columns.code] is None
            ):
                current = Position(current.code, current.title, current.conditions + "\n" + conditions,
                                   page, method, current.level_hint)
            elif code and current:
                yield current
                current = None
            continue
        if current:
            yield current
            current = None
        subject = " ".join((data[columns.subject] or "").split()) if columns.subject is not None else ""
        if continuation and (not ROLE_TITLE.search(fold(title)) or not (
            POSITION_CODE.fullmatch(code) if columns.code is not None else subject and conditions
        )):
            continue
        if not code and subject and fold(subject) != fold(title):
            title = f"{title} · {subject}"
        current = Position(code, title, conditions, page, method, level_hint)
    if current:
        yield current


def labelled_table(cells, page):
    if len(cells) < 3 or not cells[0][0] or not cells[1][0]:
        return
    title = " ".join(cells[0][0].split())
    if not ROLE_TITLE.search(fold(title)) or fold(cells[1][0]) != "nitelik ve ozel sartlar":
        return
    conditions = []
    for row in cells[2:]:
        if any(row[1:]):
            break
        if row[0]:
            conditions.append(row[0])
    if conditions:
        yield Position("", title, "\n".join(conditions), page, "table")


def table_positions(cells, page):
    header = table_header(cells)
    if header:
        first, columns = header
        yield from column_positions(cells[first + 1:], columns, page)
    else:
        yield from labelled_table(cells, page)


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


def scoped_positions(text, page, method, section):
    positions = []
    headings = list(SECTION_HEADING.finditer(text))
    for index, heading in enumerate(headings):
        if heading["section"]:
            section = heading["section"].strip()
            continue
        title = heading["role"].strip()
        if not ROLE_TITLE.search(fold(title)):
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        condition = FIRST_REQUIREMENT.match(text[heading.end():end])
        if condition:
            identity = f"{section} {title}" if section else title
            positions.append(Position(identity, title, condition[1], page, method))
    return positions, section


def verified_positions(positions, catalog):
    groups = {}
    for position in positions:
        identity = fold(position.code).replace(" ", "") if position.code else fold(position.title)
        groups.setdefault(identity, []).append(position)
    for identity, group in groups.items():
        requirements = {catalog.requirement(position.conditions, position.level_hint) for position in group}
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

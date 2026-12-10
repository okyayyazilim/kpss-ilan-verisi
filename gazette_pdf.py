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
EDUCATION_HEADERS = {
    "ogrenim durumu", "mezuniyet", "egitim durumu", "mezuniyet durumu", "ogrenim",
    "basvuru turu", "puan turu", "kpss puan turu", "kpss",
}
CODE_HEADERS = {
    "sira no", "sira", "ilan no", "ilan numarasi", "ilan kodu", "pozisyon kodu", "kadro kodu", "kadro no",
    "unvan kodu", "ilan sira no", "ilan detay no", "s no", "sno", "basvuru no",
}
SUBJECT_HEADERS = {
    "bolum", "bolumu", "bolumler", "bolumleri", "bolum anabilim dali program",
    "bolum ana bilim dali program", "program", "ogrenim dali", "mezun olunan bolum", "mezuniyet bolumu",
    "fakulte", "fakultesi", "fakulteler", "fakulteleri",
}
TURKISH_MONTHS = {
    "ocak": 1, "subat": 2, "mart": 3, "nisan": 4, "mayis": 5, "haziran": 6,
    "temmuz": 7, "agustos": 8, "eylul": 9, "ekim": 10, "kasim": 11, "aralik": 12,
}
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
        subject = next((column for column, name in enumerate(headers) if name in SUBJECT_HEADERS), None)
        education = next((column for column, name in enumerate(headers) if name in EDUCATION_HEADERS), None)
        code = next((column for column, name in enumerate(headers) if name in CODE_HEADERS), None)
        if len(title_columns) == 1 and len(condition_columns) == 1:
            return index, Columns(title_columns[0], condition_columns[0], code, subject, education)
        if subject is not None and (education is not None or len(title_columns) == 1 or len(condition_columns) == 1):
            title_col = title_columns[0] if len(title_columns) == 1 else subject
            cond_col = condition_columns[0] if len(condition_columns) == 1 else subject
            return index, Columns(title_col, cond_col, code, subject, education)
    return None


def _infer_kpss_level(text):
    folded = fold(text)
    found = set()
    if re.search(r"\b(?:kpss\s*p\s*94|p\s*94)\b", folded):
        found.add("ORTAOGRETIM")
    if re.search(r"\b(?:kpss\s*p\s*93|p\s*93)\b", folded):
        found.add("ON_LISANS")
    if re.search(r"\b(?:kpss\s*p\s*(?:[1-8]\d?|9[0-2]?)|kpssp\s*(?:[1-8]\d?|9[0-2]?))\b", folded):
        found.add("LISANS")
    return next(iter(found)) if len(found) == 1 else None


def column_positions(cells, columns, page, continuation=False, method="table"):
    current = None
    for data in cells:
        title = " ".join((data[columns.title] or "").split())
        conditions = data[columns.conditions] or ""
        education = (data[columns.education] or "") if columns.education is not None else ""
        level_hint = LEVEL_HINTS.get(fold(education)) or _infer_kpss_level(education) or _infer_kpss_level(conditions)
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
        if columns.title == columns.subject:
            title = f"Kadro · {title}" if len(title) > 80 else title
        elif not code and subject and fold(subject) != fold(title):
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
    for index, position in enumerate(positions):
        if position.code:
            code_norm = fold(position.code).replace(" ", "")
            identity = f"{code_norm}:{fold(position.title)}" if code_norm.isdigit() else code_norm
        else:
            # Uncoded rows (e.g. separate department tables) are distinct positions unless merged in table extraction.
            identity = f"{fold(position.title)}:{position.page}:{index}"
        groups.setdefault(identity, []).append(position)
    for identity, group in groups.items():
        if len(group) == 1:
            pos = group[0]
            reqs = catalog.requirements(pos.conditions, pos.level_hint)
            if not reqs:
                continue
            base = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
            for req in reqs:
                code = base if len(reqs) == 1 else f"{base}-{req.level.lower()}"
                yield code, pos, req
            continue
        requirements = {catalog.requirement(position.conditions, position.level_hint) for position in group}
        if len(requirements) == 1 and None not in requirements and len({fold(row.title) for row in group}) == 1:
            code = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
            yield code, group[0], requirements.pop()


def _parse_date(date_str, default_year=None, default_month=None):
    cleaned = date_str.strip()
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})[./](20\d{2})", cleaned)
    if m:
        try:
            return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    parts = fold(cleaned).split()
    if len(parts) == 3 and parts[0].isdigit() and parts[1] in TURKISH_MONTHS and parts[2].isdigit():
        try:
            return dt.date(int(parts[2]), TURKISH_MONTHS[parts[1]], int(parts[0]))
        except ValueError:
            return None
    if len(parts) == 2 and parts[0].isdigit() and parts[1] in TURKISH_MONTHS and default_year:
        try:
            return dt.date(default_year, TURKISH_MONTHS[parts[1]], int(parts[0]))
        except ValueError:
            return None
    if len(parts) == 1 and parts[0].isdigit() and default_year and default_month:
        try:
            return dt.date(default_year, default_month, int(parts[0]))
        except ValueError:
            return None
    return None


def _to_ms(day, clock_str, timezone, end_of_day=False):
    hour, minute = 23, 59
    if clock_str:
        parts = re.split(r"\s*[:.]\s*", clock_str.strip())
        hour, minute = int(parts[0]), int(parts[1])
    elif not end_of_day:
        hour, minute = 0, 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return 0
    sec = 59 if ((end_of_day and not clock_str) or (hour == 23 and minute == 59)) else 0
    return int(dt.datetime(day.year, day.month, day.day, hour, minute, sec, tzinfo=timezone).timestamp() * 1000)


def application_times(text, timezone, published_day=None):
    compact = " ".join(text.split())
    date_pat = r"(\d{1,2}[./]\d{1,2}[./]20\d{2}|\d{1,2}\s+[A-Za-zÇĞİÖŞÜçğıöşü]+\s+20\d{2})"
    partial_date_pat = r"(\d{1,2}[./]\d{1,2}[./]20\d{2}|\d{1,2}(?:\s+[A-Za-zÇĞİÖŞÜçğıöşü]+)?(?:\s+20\d{2})?)"
    time_pat = r"(?:(?:saat|saati)\s*:?\s*)?(\d{1,2}\s*[:.]\s*\d{2})(?!\d)"

    def read_labeled(label, is_end):
        matches = re.findall(
            rf"{label}[ \t]*(?:olan)?[ \t]*:?[ \t]*{date_pat}"
            rf"(?:[^.;\n]{{0,35}}?{time_pat})?",
            compact, re.IGNORECASE,
        )
        parsed = []
        for date_str, clock_str in matches:
            day = _parse_date(date_str)
            if not day:
                continue
            if not clock_str and is_end and re.search(rf"{re.escape(date_str)}[^.;\n]{{0,45}}mesai\s+(?:bitimi|saati\s+sonu)", compact, re.I):
                clock_str = "17:30"
            ms = _to_ms(day, clock_str, timezone, end_of_day=is_end)
            if ms:
                parsed.append(ms)
        return parsed[0] if len(set(parsed)) == 1 else 0

    start = read_labeled(r"başvuru başla(?:ngıç|yış) tarihi(?: ve saati)?", is_end=False)
    end = read_labeled(r"(?:son başvuru|başvuru bitiş|son müracaat) tarihi(?: ve saati)?", is_end=True)

    # Catch "DATE1 ... başlayıp ... DATE2 ... sona erecektir / (saat HH:MM)"
    if not end:
        started = re.search(
            rf"(?:başvuru(?:lar)?|müracaat(?:lar)?)[^;\n]{{0,45}}?{date_pat}[^;\n]{{0,65}}?başlayıp[,]?\s*{date_pat}(?:[^;\n]{{0,55}}?(?:sona\s+erecek|kadar|itibaren)[^;\n]{{0,20}}?{time_pat})?",
            compact, re.IGNORECASE,
        )
        if not started:
            started = re.search(
                rf"(?:başvuru(?:lar)?|müracaat(?:lar)?)[^;\n]{{0,45}}?{date_pat}[^;\n]{{0,65}}?başlayıp[,]?\s*{date_pat}(?:[^;\n]{{0,45}}?{time_pat})?",
                compact, re.IGNORECASE,
            )
        if started:
            p1, p2 = _parse_date(started.group(1)), _parse_date(started.group(2))
            if p1 and p2 and p1 <= p2:
                start = start or _to_ms(p1, None, timezone, end_of_day=False)
                end = _to_ms(p2, started.group(3), timezone, end_of_day=True)

    # Catch "Başvuru Tarihleri: DATE1 - DATE2" or "DATE1 - DATE2 tarihleri arasında"
    if not end:
        labeled_ranges = re.findall(
            rf"(?:başvuru|müracaat)\s+tarih(?:i|leri)\s*:?\s*{partial_date_pat}\s*[-–—]\s*{date_pat}",
            compact, re.IGNORECASE,
        )
        for d1, d2 in labeled_ranges:
            p2 = _parse_date(d2)
            p1 = _parse_date(d1, default_year=p2.year, default_month=p2.month) if p2 else None
            if p1 and p2 and p1 <= p2:
                start = start or _to_ms(p1, None, timezone, end_of_day=False)
                end = _to_ms(p2, None, timezone, end_of_day=True)

    if not end:
        ranges = re.findall(
            rf"{partial_date_pat}\s*[-–—]\s*{date_pat}\s*tarihleri\s+arasında(?:[^;\n]{{0,80}}?(?:bitiş\s+tarihinde|son\s+günü|sona\s+erecek\w*)[^;\n]{{0,20}}?{time_pat})?",
            compact, re.IGNORECASE,
        )
        for d1, d2, clk in ranges:
            p2 = _parse_date(d2)
            p1 = _parse_date(d1, default_year=p2.year, default_month=p2.month) if p2 else None
            if p1 and p2 and p1 <= p2:
                start = start or _to_ms(p1, None, timezone, end_of_day=False)
                end = _to_ms(p2, clk, timezone, end_of_day=True)

    # Catch "başlayarak DATE2 (günü) mesai saati sonuna kadar / en geç DATE2"
    if not end:
        late = re.findall(
            rf"(?:başlayarak|en geç|son günü olan)\s+{date_pat}(?:[^.\n]{{0,45}}?(?:kadar|sonuna kadar)\b)?(?:[^.\n]{{0,35}}?{time_pat})?",
            compact, re.IGNORECASE,
        )
        parsed = []
        for d, clk in late:
            day = _parse_date(d)
            if day:
                if not clk and re.search(rf"{re.escape(d)}[^.\n]{{0,45}}mesai", compact, re.I):
                    clk = "17:30"
                parsed.append(_to_ms(day, clk, timezone, end_of_day=True))
        if len(set(parsed)) == 1:
            end = parsed[0]

    # Relative to Resmî Gazete publication day: "yayım tarihinden itibaren 15 gün içinde"
    if not end and published_day is not None:
        rel = re.search(
            r"(?:başvuru(?:lar)?|müracaat)[^.\n]{0,80}?(?:yayım(?:landığı)?|ilan)\s+tarih(?:in)?den\s+itibaren\s+(\d{1,2})\s*(?:\([^)]+\)\s*)?(?:takvim\s+|iş\s+)?gün"
            r"|yayım(?:landığı)?\s+tarih(?:in)?den\s+itibaren\s+(\d{1,2})\s*(?:\([^)]+\)\s*)?(?:takvim\s+|iş\s+)?gün\s+(?:içinde|içerisinde|süresince|zarfında)",
            compact, re.IGNORECASE,
        )
        if rel:
            days = int(rel.group(1) or rel.group(2))
            if 1 <= days <= 45:
                end_day = published_day + dt.timedelta(days=days - 1)
                clk_m = re.search(r"son başvuru günü saat\s*(\d{1,2}\s*[:.]\s*\d{2})", compact, re.I)
                clk = clk_m.group(1) if clk_m else ("17:30" if "mesai" in compact.lower() else None)
                end = _to_ms(end_day, clk, timezone, end_of_day=True)

    if end and not start and published_day is not None:
        candidate_start = _to_ms(published_day, None, timezone, end_of_day=False)
        if candidate_start < end:
            start = candidate_start

    return (start, end) if 0 < start < end else (0, 0)


def is_kpss_notice(title, text=""):
    combined = fold(f"{title} {text[:4000]}")
    if re.search(r"\b(?:kpss\w*|ekpss|merkezi yerlestirme)\b", combined):
        return True
    if re.search(r"\b(?:ogretim uyesi|docent|profesor|dr ogr uyesi|doktor ogretim uyesi)\b", fold(title)):
        return False
    return bool(re.search(
        r"\b(?:memur(?:u)?|zabita|itfaiye|sozlesmeli personel|657|4/b|4 b|uzman yardimci\w*|mufettis yardimci\w*|denetmen|pomem|pmyo|paem)\b",
        combined,
    ))

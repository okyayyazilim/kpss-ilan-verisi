"""Find table rows from text geometry when the PDF has no usable grid."""

from dataclasses import dataclass
import re
from statistics import median

from education import fold
from raster_table import Word


FIELD_NAMES = {
    "title": {"unvan", "unvani", "kadro unvani", "pozisyon", "pozisyon unvani", "kadro adi", "pozisyon adi"},
    "conditions": {"nitelik", "niteligi", "nitelikleri", "aranan nitelikler", "aranilan nitelikler", "ozel sartlar",
                   "alim sartlari", "basvuru sartlari", "ilan sarti", "ilan sartlari", "aciklama", "aciklamalar",
                   "ozel kosullar", "ogrenim dallari ve ozel sartlar", "basvuru kosullari", "nitelik aciklamasi"},
    "anchor": {"ilan no", "ilan sira", "ilan sira no", "ilan kodu", "sira no", "sira", "s no", "sno", "unvan kodu",
               "kadro kodu", "pozisyon kodu", "kadro sayisi", "kadro adedi", "adet", "adedi", "basvuru no"},
}
ALIAS = {label: field for field, labels in FIELD_NAMES.items() for label in labels}
FOOTER = re.compile(
    r"^(?:genel (?:ve ozel )?sartlar|basvuru (?:islemleri|sekli|takvimi|sartlari|genel|sureleri)|"
    r"adaylardan istenen|adaylarin basvuru|istenen belgeler|basvuruda istenen|basvuru icin gerekli|"
    r"\d+ (?:ozgecmis|nufus|basvuru dilekcesi)|ilan olunur|duyurulur|cesitli ilanlar)\b"
)
ANCHOR = re.compile(r"(?:[A-Za-zÇĞİÖŞÜçğıöşü]{0,5}\d{1,8})(?:[./-]\d{1,8}){0,3}\.?")


@dataclass(frozen=True)
class Header:
    field: str
    label: str
    left: float
    right: float
    top: float
    bottom: float

    @property
    def x(self):
        return (self.left + self.right) / 2

    @property
    def y(self):
        return (self.top + self.bottom) / 2


@dataclass(frozen=True)
class Layout:
    title: tuple
    conditions: tuple
    anchor: tuple


def y_of(word):
    return word.y + word.height / 2


def text_lines(words):
    rows = []
    for word in sorted(words, key=lambda value: (y_of(value), value.x)):
        if rows and abs(y_of(rows[-1][0]) - y_of(word)) <= max(2, word.height * .48):
            rows[-1].append(word)
        else:
            rows.append([word])
    return [sorted(row, key=lambda word: word.x) for row in rows]


def fragments(lines, height):
    for index, line in enumerate(lines):
        for first in range(len(line)):
            if first and line[first].x - (line[first - 1].x + line[first - 1].width) <= height * .55:
                continue
            for last in range(first + 1, min(first + 6, len(line) + 1)):
                if last > first + 1 and line[last - 1].x - (line[last - 2].x + line[last - 2].width) > height * .79:
                    break
                if last < len(line) and line[last].x - (line[last - 1].x + line[last - 1].width) <= height * .48:
                    continue
                span = line[first:last]
                label = fold(" ".join(word.text for word in span))
                if any(alias.startswith(label) or alias.endswith(label) for alias in ALIAS) and label:
                    yield index, Header(ALIAS.get(label, ""), label, span[0].x, span[-1].x + span[-1].width,
                                        min(word.y for word in span), max(word.y + word.height for word in span))


def header_labels(lines, height):
    pieces = list(fragments(lines, height))
    labels = [piece for _, piece in pieces if piece.field]
    for index, first in pieces:
        for later, second in pieces:
            if not index < later <= index + 2 or second.top - first.bottom > height * 1.2:
                continue
            label = f"{first.label} {second.label}"
            if label in ALIAS and abs(first.x - second.x) <= height * 1.55:
                labels.append(Header(ALIAS[label], label, min(first.left, second.left), max(first.right, second.right),
                                     first.top, second.bottom))
    return labels


def body_words(lines, start, height, finish):
    body = []
    for row in lines:
        y = y_of(row[0])
        if y <= start or y >= finish:
            continue
        text = fold(" ".join(word.text for word in row))
        if FOOTER.match(text) or re.match(r"^\d{4,6} \d \d \d(?:$| )", text):
            break
        if len(row) > 3 and body and min(word.y for word in row) - max(word.y + word.height for word in body[-1]) > height * 4:
            break
        body.append(row)
    return [word for row in body for word in row]


def column_spans(words, height):
    intervals = []
    for word in sorted(words, key=lambda item: item.x):
        start, end = word.x, word.x + word.width
        if not intervals or start - intervals[-1][1] >= height * .43:
            intervals.append([start, end])
        else:
            intervals[-1][1] = max(intervals[-1][1], end)
    return [tuple(interval) for interval in intervals]


def column_for(header, intervals, height):
    hits = [span for span in intervals if span[0] - height * .12 <= header.x <= span[1] + height * .12]
    return hits[0] if len(hits) == 1 else None


def in_column(words, span):
    return [word for word in words if span[0] - 1 <= word.x and word.x + word.width <= span[1] + 1]


def lines_text(lines):
    return "\n".join(" ".join(word.text for word in line) for line in lines)


def recover_rows(words, layout, height):
    titles = in_column(words, layout.title)
    conditions = text_lines(in_column(words, layout.conditions))
    anchors = text_lines(in_column(words, layout.anchor))
    anchors = [y_of(row[0]) for row in anchors if len(row) == 1 and ANCHOR.fullmatch(row[0].text)]
    if not anchors or not conditions or len(anchors) > 35 or len(titles) < len(anchors):
        return []
    if any(b - a < height * 1.22 for a, b in zip(anchors, anchors[1:])):
        return []

    results = []
    current = 0
    # For centered cells, the first and last condition line surround the row anchor symmetrically.
    for anchor in anchors:
        if current >= len(conditions):
            return []
        start = y_of(conditions[current][0])
        end_candidates = [index for index in range(current, len(conditions))
                          if abs((start + y_of(conditions[index][0])) / 2 - anchor) <= height * .32]
        if len(end_candidates) != 1:
            return []
        end = end_candidates[0]
        if end + 1 < len(conditions):
            final_word = fold(conditions[end][-1].text)
            following = fold(conditions[end + 1][0].text)
            if (not conditions[end][-1].text.endswith((".", ";")) and
                    final_word not in {"olmak", "bulunmak", "saglamak", "yapmak", "sahip"}):
                return []
            if following in {"ve", "veya", "ya", "olmak", "mezunu", "mezun", "programindan", "programlarindan"}:
                return []
        last = y_of(conditions[end][0])
        leading = (start + y_of(conditions[current - 1][0])) / 2 if current else start - height * .8
        trailing = (last + y_of(conditions[end + 1][0])) / 2 if end + 1 < len(conditions) else last + height * .8
        title_words = [word for word in titles if leading <= y_of(word) < trailing]
        if not title_words or abs((min(map(y_of, title_words)) + max(map(y_of, title_words))) / 2 - anchor) > height * .7:
            return []
        selected = conditions[current:end + 1]
        all_words = title_words + [word for line in selected for word in line]
        if sum(word.confidence for word in all_words) / len(all_words) < 80:
            return []
        results.append((round(anchor), " ".join(lines_text(text_lines(title_words)).split()), lines_text(selected)))
        current = end + 1
    if current < len(conditions) and re.search(r"\b(?:lisans|mezun|mezunu|mezuniyet)\b",
                                               fold(lines_text(conditions[current:]))):
        return []
    return results


def spatial_rows(words, previous=()):
    if len(words) < 12:
        return [], []
    height = median(word.height for word in words)
    lines = text_lines(words)
    labels = header_labels(lines, height)
    titles = sorted((label for label in labels if label.field == "title"), key=lambda label: (label.y, -len(label.label)))
    rows, layouts = [], []
    used = set()
    for title in titles:
        if any(abs(title.y - y) <= height * 1.3 for y in used):
            continue
        nearby = [label for label in labels if abs(title.y - label.y) <= height * 1.8]
        choices = {field: sorted((label for label in nearby if label.field == field),
                                 key=lambda label: (-len(label.label), abs(label.y - title.y)))
                   for field in ("anchor", "conditions")}
        if not choices["anchor"] or not choices["conditions"]:
            continue
        anchor, condition = choices["anchor"][0], choices["conditions"][0]
        if condition.x <= title.x:
            continue
        start = max(title.bottom, anchor.bottom, condition.bottom)
        finish = next((later.top for later in titles if later.top > start + height * 3), float("inf"))
        words_for_table = body_words(lines, start, height, finish)
        intervals = column_spans(words_for_table, height)
        regions = tuple(column_for(label, intervals, height) for label in (title, condition, anchor))
        if None in regions or len(set(regions)) != 3:
            continue
        layout = Layout(*regions)
        recovered = recover_rows(words_for_table, layout, height)
        if recovered:
            rows.extend(recovered)
            layouts.append(layout)
            used.add(title.y)
    if not layouts and not titles:
        words_for_table = body_words(lines, -1, height, float("inf"))
        for layout in previous:
            recovered = recover_rows(words_for_table, layout, height)
            if recovered:
                rows.extend(recovered)
                layouts.append(layout)
    return rows, layouts

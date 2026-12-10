"""Recover table cells from ruled images before interpreting their OCR text."""

from collections import defaultdict
from dataclasses import dataclass
import csv
from io import StringIO
import re

import numpy as np
from PIL import Image


PAD = 16
MAX_TABLES = 3


def clusters(points, maximum_gap):
    if len(points):
        return np.split(points, np.flatnonzero(np.diff(points) > maximum_gap) + 1)
    return []


def horizontal_rules(ink):
    minimum = max(130, int(ink.shape[1] * .32))
    groups = []
    for y in np.flatnonzero(ink.sum(axis=1) >= minimum * .87):
        for run in clusters(np.flatnonzero(ink[y]), 6):
            left, right = int(run[0]), int(run[-1])
            if right - left < minimum or len(run) < (right - left) * .88:
                continue
            group = next((g for g in groups if abs(g[0] - left) <= 9 and abs(g[1] - right) <= 9), None)
            if group is None:
                groups.append((left, right, [y]))
            else:
                group[2].append(y)
    return sorted(groups, key=lambda group: group[1] - group[0], reverse=True)


def ruled_grids(image):
    ink = np.asarray(image) < 166
    horizontal = ink.copy()
    vertical_ink = ink.copy()
    for offset in (1, 2):
        horizontal[offset:, :] |= ink[:-offset, :]
        horizontal[:-offset, :] |= ink[offset:, :]
        vertical_ink[:, offset:] |= ink[:, :-offset]
        vertical_ink[:, :-offset] |= ink[:, offset:]
    found = []
    for left, right, rules in horizontal_rules(horizontal):
        ys = [int(np.median(stroke)) for stroke in clusters(np.unique(rules), 4)]
        bands = []
        for top, bottom in zip(ys, ys[1:]):
            if bottom - top < 20:
                continue
            start = max(0, left - 6)
            interior = vertical_ink[top + 4:bottom - 4, start:right + 7]
            vertical = np.flatnonzero(interior.mean(axis=0) >= .74) + start
            edges = tuple(int(np.median(stroke)) for stroke in clusters(vertical, 4))
            if (len(edges) < 4 or len(edges) > 15 or abs(edges[0] - left) > 9 or abs(edges[-1] - right) > 9
                    or min(np.diff(edges)) < 19):
                continue
            bands.append((top, bottom, edges))
        group = []
        for band in bands:
            if group and (group[-1][1] != band[0] or len(group[-1][2]) != len(band[2])
                          or max(abs(a - b) for a, b in zip(group[-1][2], band[2])) > 7):
                if 2 <= len(group) <= 35:
                    found.append(with_header_band(group, ys, vertical_ink))
                group = []
            group.append(band)
        if 2 <= len(group) <= 35:
            found.append(with_header_band(group, ys, vertical_ink))
    # Nested horizontal strokes may describe the same physical table.
    selected = []
    for grid in found:
        top, bottom = grid[0][0], grid[-1][1]
        left, right = grid[0][2][0], grid[0][2][-1]
        if any(min(bottom, b) - max(top, t) > 15 and min(right, r) - max(left, l) > 60
               for l, t, r, b in selected):
            continue
        selected.append((left, top, right, bottom))
        yield grid
        if len(selected) == MAX_TABLES:
            return


def with_header_band(grid, rules, ink):
    top, _, edges = grid[0]
    previous = next((rule for rule in reversed(rules) if rule < top), None)
    if previous is None or not 20 <= top - previous <= 120:
        return grid
    # A short, dark-text header can obscure short interior strokes. Keep the row
    # only when its enclosing rules connect to the same table.
    inside = ink[previous + 5:top - 5]
    if all(inside[:, max(0, x - 3):x + 4].any(axis=1).mean() >= .67 for x in (edges[0], edges[-1])):
        return [(previous, top, edges), *grid]
    return grid


def table_image(image, bands):
    """Remove ruling and add gutters so OCR cannot combine adjacent cells."""
    widths = np.max([np.diff(edges) for _, _, edges in bands], axis=0)
    sheet = Image.new("L", (int(widths.sum()) + PAD * 2 * len(widths),
                            sum(bottom - top + PAD * 2 for top, bottom, _ in bands)), 255)
    cells = []
    y = PAD
    for top, bottom, edges in bands:
        x = PAD
        boxes = []
        for column, (left, right) in enumerate(zip(edges, edges[1:])):
            crop = image.crop((left + 4, top + 4, right - 4, bottom - 4))
            sheet.paste(crop, (x, y))
            boxes.append((x, y, x + crop.width, y + crop.height))
            x += int(widths[column]) + PAD * 2
        cells.append(boxes)
        y += bottom - top + PAD * 2
    return sheet, cells


@dataclass(frozen=True)
class Word:
    text: str
    x: int
    y: int
    width: int
    height: int
    confidence: float


def ocr_words(tsv):
    for row in csv.reader(StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if len(row) < 12 or row[0] != "5" or not row[11].strip():
            continue
        word = Word(row[11], int(row[6]), int(row[7]), int(row[8]), int(row[9]), float(row[10]))
        if word.confidence >= 0:
            yield word


def recognize_cells(tsv, boxes):
    assignments = defaultdict(list)
    for word in ocr_words(tsv):
        for row_index, line in enumerate(boxes):
            for column, (left, top, right, bottom) in enumerate(line):
                if (left - 1 <= word.x and word.x + word.width <= right + 1
                        and top - 1 <= word.y and word.y + word.height <= bottom + 1):
                    assignments[row_index, column].append(word)
                    break
    return [[cell_text(assignments[ri, ci]) for ci in range(len(line))] for ri, line in enumerate(boxes)]


def cell_text(words):
    if not words:
        return ""
    lengths = [max(1, len(re.sub(r"\W", "", word.text))) for word in words]
    if sum(word.confidence * length for word, length in zip(words, lengths)) / sum(lengths) < 78:
        return ""
    lines = []
    for word in sorted(words, key=lambda item: (item.y + item.height / 2, item.x)):
        center = word.y + word.height / 2
        line = next((line for line in reversed(lines)
                     if abs(center - (line[0].y + line[0].height / 2)) <= max(5, word.height * .47)), None)
        if line is None:
            lines.append([word])
        else:
            line.append(word)
    return "\n".join(" ".join(word.text for word in sorted(line, key=lambda item: item.x)) for line in lines)

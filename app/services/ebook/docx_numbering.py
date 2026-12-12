"""The list numbers Word would show, read from the DOCX's numbering definitions.

mammoth turns numbered paragraphs into <ol>/<li>, which loses what outlines depend on:
every empty paragraph (kept as note space) ends the list so numbering restarts at 1, a sub-point
list ("a.", "i.") renders as decimal, and a list that starts at level 2 gains an empty bullet
parent. Here each numbered paragraph gets its real label ("2.", "b.", "iii.") the way Word counts:
per abstract list, continuing across separate list instances unless one overrides its start.
"""

import re
import xml.etree.ElementTree as ElementTree
import zipfile
from dataclasses import dataclass

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
BULLETS = ("•", "◦", "▪")
ROMAN = [(1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
         (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")]


@dataclass(frozen=True)
class ListLabel:
    level: int
    label: str        # "2.", "b)", "•"; "" for a level whose format is "none"


@dataclass(frozen=True)
class _Level:
    fmt: str
    text: str
    start: int


def list_labels(path: str) -> list[ListLabel]:
    """One label per numbered paragraph, in document order. Empty if the file has no numbering."""
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        if "word/numbering.xml" not in names:
            return []
        numbering = ElementTree.fromstring(archive.read("word/numbering.xml"))
        document = ElementTree.fromstring(archive.read("word/document.xml"))
        styles = ElementTree.fromstring(archive.read("word/styles.xml")) if "word/styles.xml" in names else None

    levels, abstract_of, overrides = _definitions(numbering)
    style_numbering = _style_numbering(styles) if styles is not None else {}
    counters: dict[str, dict[int, int]] = {}
    started: set[str] = set()
    labels: list[ListLabel] = []

    body = document.find(f"{W}body")
    for paragraph in body.iter(f"{W}p") if body is not None else ():
        num_id, level = _numbering_of(paragraph, style_numbering)
        if num_id is None or num_id == "0" or num_id not in abstract_of:
            continue
        abstract = abstract_of[num_id]
        count = counters.setdefault(abstract, {})
        if num_id not in started:
            started.add(num_id)
            for (override_num, override_level), start in overrides.items():
                if override_num == num_id:
                    count[override_level] = start - 1
        definition = levels.get((abstract, level), _Level("decimal", f"%{level + 1}.", 1))
        count[level] = count.get(level, definition.start - 1) + 1
        for deeper in [k for k in count if k > level]:
            del count[deeper]   # a new point restarts its sub-points
        labels.append(ListLabel(level, _render(definition, level, count, abstract, levels)))
    return labels


def _definitions(numbering):
    levels: dict[tuple[str, int], _Level] = {}
    for abstract in numbering.iter(f"{W}abstractNum"):
        abstract_id = abstract.get(f"{W}abstractNumId")
        for lvl in abstract.iter(f"{W}lvl"):
            levels[(abstract_id, int(lvl.get(f"{W}ilvl", "0")))] = _Level(
                fmt=_val(lvl, "numFmt") or "decimal",
                text=_val(lvl, "lvlText") or "",
                start=int(_val(lvl, "start") or 1),
            )
    abstract_of: dict[str, str] = {}
    overrides: dict[tuple[str, int], int] = {}
    for num in numbering.iter(f"{W}num"):
        num_id = num.get(f"{W}numId")
        abstract_ref = num.find(f"{W}abstractNumId")
        if abstract_ref is None:
            continue
        abstract_of[num_id] = abstract_ref.get(f"{W}val")
        for override in num.iter(f"{W}lvlOverride"):
            start = override.find(f"{W}startOverride")
            if start is not None:
                overrides[(num_id, int(override.get(f"{W}ilvl", "0")))] = int(start.get(f"{W}val"))
    return levels, abstract_of, overrides


def _style_numbering(styles) -> dict[str, tuple[str | None, int]]:
    """Paragraph styles that carry their own numbering ("List Number" and friends)."""
    found = {}
    for style in styles.iter(f"{W}style"):
        num_pr = style.find(f"{W}pPr/{W}numPr")
        if num_pr is not None:
            found[style.get(f"{W}styleId")] = _num_pr(num_pr)
    return found


def _numbering_of(paragraph, style_numbering) -> tuple[str | None, int]:
    properties = paragraph.find(f"{W}pPr")
    if properties is None:
        return None, 0
    num_pr = properties.find(f"{W}numPr")
    style = properties.find(f"{W}pStyle")
    from_style = style_numbering.get(style.get(f"{W}val")) if style is not None else None
    if num_pr is None:
        return from_style or (None, 0)
    num_id, level = _num_pr(num_pr)
    if num_id is None and from_style:
        num_id = from_style[0]
    return num_id, level


def _num_pr(num_pr) -> tuple[str | None, int]:
    level = num_pr.find(f"{W}ilvl")
    num_id = num_pr.find(f"{W}numId")
    return (num_id.get(f"{W}val") if num_id is not None else None,
            int(level.get(f"{W}val")) if level is not None else 0)


def _render(definition: _Level, level: int, count: dict[int, int], abstract: str, levels) -> str:
    if definition.fmt == "bullet":
        return BULLETS[min(level, len(BULLETS) - 1)]
    if definition.fmt == "none":
        return ""

    def number(match: re.Match) -> str:
        k = int(match.group(1)) - 1
        other = levels.get((abstract, k), _Level("decimal", "", 1))
        return format_number(count.get(k, other.start), other.fmt)

    return re.sub(r"%(\d)", number, definition.text)


def format_number(n: int, fmt: str) -> str:
    if fmt in ("lowerLetter", "upperLetter"):
        letters = ""
        while n > 0:
            n, rest = divmod(n - 1, 26)
            letters = chr(97 + rest) + letters
        return letters if fmt == "lowerLetter" else letters.upper()
    if fmt in ("lowerRoman", "upperRoman"):
        roman = ""
        for value, numeral in ROMAN:
            while n >= value:
                roman += numeral
                n -= value
        return roman if fmt == "lowerRoman" else roman.upper()
    if fmt == "decimalZero":
        return f"{n:02d}"
    return str(n)


def _val(element, tag: str) -> str | None:
    child = element.find(f"{W}{tag}")
    return child.get(f"{W}val") if child is not None else None

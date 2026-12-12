"""Turn a PDF into a stream of headings, paragraphs and images.

Strategy: PyMuPDF gives us every text line with its font, size, weight and
position. Lines are merged into paragraphs by proximity, headings are picked by
size and weight relative to the document's body text, and a per-page layout pass
recognises the two-column "label | body" pattern that bulletins use. Pages with
no extractable text (scans, flattened designs) are rendered to an image so
nothing silently disappears.
"""

import logging
import re
import statistics
from html import escape

import pymupdf

from app.services.ebook.devices import DeviceProfile
from app.services.ebook.model import Asset, Block, Book

LOGGER = logging.getLogger(__name__)

BOLD_FLAG = 16
ITALIC_FLAG = 2
SUPERSCRIPT_FLAG = 1
MIN_IMAGE_POINTS = 14         # displayed size below this is decoration (icons, bullets)
LABEL_ZONE_RATIO = 0.3        # left 30% of the page may hold labels
HEADING_SCALE = 1.25          # size relative to body text that makes a heading
IMAGE_MIN_WIDTH_PCT = 30
NOTE_GAP_SCALE = 2.8          # a vertical gap this many body sizes tall is deliberate blank space
LINE_HEIGHT_SCALE = 1.4
MAX_NOTE_SPACE_EM = 12.0
MIN_NOTE_SPACE_EM = 2.5       # anything smaller is a section gap, not room to write
FOOTER_ZONE_RATIO = 0.78
# Photos go in as JPEG (a fifth of the size); flat artwork (logos, QR codes, text panels) stays PNG
# so its edges stay crisp. Size can't tell them apart, colours can: on a 64-pixel-wide thumbnail,
# this year's QR codes and logos have at most ~360 colours and photos and illustrations 900 or more.
PHOTO_MIN_PIXELS = 40_000
PHOTO_MIN_COLOURS = 600
COLOUR_SAMPLE_WIDTH = 64
# A list number ("1.", "a)", "(iv)") that the PDF puts in its own column, left of its text.
LIST_NUMBER_RE = re.compile(r"^\(?(\d{1,2}|[a-zA-Z]|[ivxIVX]{1,4})[.)]$")


def read_pdf(path: str, device: DeviceProfile, title: str) -> Book:
    doc = pymupdf.open(path)
    try:
        book = Book(title=(doc.metadata or {}).get("title") or title)
        pages = [_page_lines(page) for page in doc]
        body_size = _body_size(pages)
        image_counter = [0]
        for page, lines in zip(doc, pages):
            blocks = _page_blocks(page, lines, body_size, device, book.assets, image_counter)
            book.blocks.extend(blocks)
        _drop_repeated_section_headers(book.blocks)
        return book
    finally:
        doc.close()


# --- line extraction ---------------------------------------------------------

class _Line:
    __slots__ = ("x0", "y0", "x1", "y1", "size", "bold", "italic", "text", "html")

    def __init__(self, x0, y0, x1, y1, size, bold, italic, text, html):
        self.x0, self.y0, self.x1, self.y1 = x0, y0, x1, y1
        self.size, self.bold, self.italic = size, bold, italic
        self.text, self.html = text, html


SUPERSCRIPT_RATIO = 0.75      # a span this much smaller than its line is a floating superscript


def _page_lines(page: pymupdf.Page) -> list[_Line]:
    links = [(pymupdf.Rect(l["from"]), l["uri"]) for l in page.get_links() if l.get("uri")]
    raw: list[list[dict]] = []
    data = page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
    for block in data["blocks"]:
        if block["type"] != 0:
            continue
        for line in block["lines"]:
            spans = _text_spans(line["spans"])
            if spans:
                raw.append(spans)
    raw = _fold_floating_superscripts(raw)
    raw = _attach_list_numbers(raw)

    lines: list[_Line] = []
    for spans in raw:
        main = max((s for s in spans if not s.get("floating")), key=lambda s: len(s["text"]), default=spans[0])
        x0 = min(s["bbox"][0] for s in spans); x1 = max(s["bbox"][2] for s in spans)
        y0 = min(s["bbox"][1] for s in spans if not s.get("floating")) if any(not s.get("floating") for s in spans) else min(s["bbox"][1] for s in spans)
        y1 = max(s["bbox"][3] for s in spans)
        lines.append(_Line(
            x0, y0, x1, y1,
            size=round(main["size"], 1),
            bold=_is_bold(main),
            italic=_is_italic(main),
            text="".join(s["text"] for s in spans).strip(),
            html=_spans_html(spans, links),
        ))
    return lines


def _fold_floating_superscripts(raw: list[list[dict]]) -> list[list[dict]]:
    """Move verse numbers that PDF exporters place as separate tiny lines back into their line.

    A candidate is a line made of one short span far smaller than the text line
    whose vertical extent and horizontal span contain it. It is inserted at its
    x position and flagged so it renders as <sup>.
    """
    floating: list[dict] = []
    kept: list[list[dict]] = []
    for spans in raw:
        if len(spans) == 1 and len(spans[0]["text"].strip()) <= 4:
            floating.append(spans[0])
        else:
            kept.append(spans)
    unplaced: list[list[dict]] = []
    for span in floating:
        x0, y0, x1, y1 = span["bbox"]
        home, best = None, None
        for spans in kept:
            line_size = max(s["size"] for s in spans)
            if span["size"] > SUPERSCRIPT_RATIO * line_size:
                continue
            ly0 = min(s["bbox"][1] for s in spans); ly1 = max(s["bbox"][3] for s in spans)
            lx0 = min(s["bbox"][0] for s in spans); lx1 = max(s["bbox"][2] for s in spans)
            inside = x0 >= lx0 - line_size and x1 <= lx1 + 2
            # Some exporters set the verse number in a margin, a few points left of the text.
            in_margin = x1 <= lx0 + 2 and lx0 - x1 < 3 * line_size
            if y1 > ly0 - 0.3 * line_size and y0 < ly1 and (inside or in_margin):
                distance = abs(y0 - ly0)
                if best is None or distance < best:
                    home, best = spans, distance
        if home is None:
            unplaced.append([span])
            continue
        span["floating"] = True
        _insert_at_x(home, span)
    return kept + unplaced


def _text_spans(spans: list[dict]) -> list[dict]:
    """The spans that carry text. A space set as a span of its own (often in another font, as in
    "is a| |transformed") is dropped with the rest but kept as a trailing space on the span before."""
    kept: list[dict] = []
    for span in spans:
        if span["text"].strip():
            kept.append(dict(span))
        elif kept and span["text"] and not kept[-1]["text"][-1:].isspace():
            kept[-1]["text"] += " "
    return kept


def _attach_list_numbers(raw: list[list[dict]]) -> list[list[dict]]:
    """Join a lone list number ("1.", "b)") to the text that starts on its baseline just to the right.

    Bulletins set discussion questions with the number in a hanging column, so the PDF has the
    number and the question as separate lines that don't overlap and would become separate paragraphs.
    """
    numbers = [spans for spans in raw if len(spans) == 1 and LIST_NUMBER_RE.match(spans[0]["text"].strip())]
    if not numbers:
        return raw
    taken: set[int] = set()
    for number_spans in numbers:
        number = number_spans[0]
        nx1, ny0, size = number["bbox"][2], number["bbox"][1], number["size"]
        best, best_gap = None, None
        for index, spans in enumerate(raw):
            if not spans or spans is number_spans or index in taken:  # empty: a number already moved
                continue
            first = min(spans, key=lambda s: s["bbox"][0])
            gap = first["bbox"][0] - nx1
            if 0 <= gap < 3 * size and abs(first["bbox"][1] - ny0) < 0.5 * size and (best_gap is None or gap < best_gap):
                best, best_gap = index, gap
        if best is not None:
            taken.add(best)
            raw[best][:0] = [dict(number, text=number["text"].strip() + " ")]
            number_spans.clear()
    return [spans for spans in raw if spans]


def _insert_at_x(spans: list[dict], floating: dict) -> None:
    """Place a floating span inside the line at its horizontal position, splitting the span under it."""
    x = floating["bbox"][0]
    for index, span in enumerate(spans):
        sx0, _, sx1, _ = span["bbox"]
        if not (sx0 <= x <= sx1) or sx1 <= sx0:
            continue
        text = span["text"]
        estimate = round((x - sx0) / (sx1 - sx0) * len(text))
        cut = _nearest_gap(text, estimate)
        left = dict(span, text=text[:cut], bbox=(sx0, span["bbox"][1], x, span["bbox"][3]))
        right = dict(span, text=text[cut:], bbox=(x, span["bbox"][1], sx1, span["bbox"][3]))
        spans[index:index + 1] = [part for part in (left, floating, right) if part is floating or part["text"]]
        return
    spans.append(floating)
    spans.sort(key=lambda s: s["bbox"][0])


def _nearest_gap(text: str, estimate: int) -> int:
    """Prefer the double space exporters leave where the superscript sat, then any space near the estimate."""
    candidates = [m.start() + 1 for m in re.finditer(r"  ", text)]
    candidates += [m.start() + 1 for m in re.finditer(r" ", text)]
    if not candidates:
        return max(0, min(len(text), estimate))
    return min(candidates, key=lambda i: (abs(i - estimate) > 4, abs(i - estimate)))


def _is_bold(span: dict) -> bool:
    font = span["font"].lower()
    return bool(span["flags"] & BOLD_FLAG) or any(w in font for w in ("bold", "semibold", "black", "heavy"))


def _is_italic(span: dict) -> bool:
    font = span["font"].lower()
    return bool(span["flags"] & ITALIC_FLAG) or "italic" in font or "oblique" in font


def _spans_html(spans: list[dict], links: list[tuple[pymupdf.Rect, str]]) -> str:
    parts: list[str] = []
    for span in spans:
        text = span["text"]
        if not text:
            continue
        html = escape(text.strip() if span.get("floating") else text)
        if span["flags"] & SUPERSCRIPT_FLAG or span.get("floating"):
            html = f"<sup>{html}</sup>"
        if _is_bold(span):
            html = f"<strong>{html}</strong>"
        if _is_italic(span):
            html = f"<em>{html}</em>"
        href = _link_for(pymupdf.Rect(span["bbox"]), links)
        if href:
            html = f'<a href="{escape(href, quote=True)}">{html}</a>'
        parts.append(html)
    return re.sub(r" {2,}", " ", "".join(parts)).strip()


def _link_for(rect: pymupdf.Rect, links: list[tuple[pymupdf.Rect, str]]) -> str | None:
    for area, uri in links:
        overlap = rect & area
        if not overlap.is_empty and overlap.get_area() > 0.5 * rect.get_area():
            return uri
    return None


def _body_size(pages: list[list[_Line]]) -> float:
    sizes: list[float] = []
    for lines in pages:
        for line in lines:
            sizes.extend([line.size] * len(line.text))
    return statistics.median(sizes) if sizes else 10.0


# --- paragraph assembly ------------------------------------------------------

def _merge_lines(lines: list[_Line]) -> list[Block]:
    """Join consecutive lines into paragraphs; keep bold/italic runs intact."""
    paragraphs: list[Block] = []
    open_lines: list[list[_Line]] = []
    for line in sorted(lines, key=lambda l: (round(l.y0), l.x0)):
        target = None
        for group in open_lines:
            last = group[-1]
            gap = line.y0 - last.y1
            same_size = abs(line.size - last.size) <= 0.6
            overlaps_x = line.x0 < last.x1 and line.x1 > last.x0
            if same_size and overlaps_x and -0.2 * line.size <= gap <= 0.7 * line.size:
                target = group
                break
        if target is None:
            open_lines.append([line])
        else:
            target.append(line)

    for group in open_lines:
        paragraphs.append(Block(
            kind="p", html=_join_html(group), text=_join_text([l.text for l in group]),
            x0=min(l.x0 for l in group), y0=min(l.y0 for l in group),
            x1=max(l.x1 for l in group), y1=max(l.y1 for l in group),
            size=group[0].size,
            bold=group[0].bold,
        ))
    return paragraphs


def _join_html(group: list[_Line]) -> str:
    """Join lines with a space where the text wraps, and a line break where it does not.

    A break is kept when the style changes (title over presenter name), when both
    lines are bold (stacked titles), or when a short line ends without a
    continuation mark and the next starts a new sentence.
    """
    widest = max(l.x1 - l.x0 for l in group)
    verse_like = _looks_like_verse(group)
    out = group[0].html
    for previous, line in zip(group, group[1:]):
        style_changed = (previous.bold, previous.italic) != (line.bold, line.italic)
        short_line = (previous.x1 - previous.x0) < 0.6 * widest
        fresh_start = line.text[:1].isupper() and not previous.text.endswith((",", ";", "-", "and", "or", "the", "to", "of"))
        if verse_like or style_changed or (previous.bold and line.bold) or (short_line and fresh_start):
            out += "<br/>" + line.html
        elif out.endswith("-</em>") or out.endswith("-</strong>") or out.endswith("-"):
            out += line.html
        else:
            out += " " + line.html
    return _merge_adjacent_tags(out)


def _looks_like_verse(group: list[_Line]) -> bool:
    """Song lyrics and poetry: most lines start capitalised and few end in sentence punctuation."""
    if len(group) < 3:
        return False
    capitalised = sum(l.text[:1].isupper() for l in group)
    terminated = sum(l.text.rstrip().endswith((".", "!", "?", ":")) for l in group)
    return capitalised >= 0.8 * len(group) and terminated <= 0.2 * len(group)


def _merge_adjacent_tags(html: str) -> str:
    for tag in ("em", "strong"):
        html = html.replace(f"</{tag}> <{tag}>", " ").replace(f"</{tag}><br/><{tag}>", "<br/>")
    return html


def _join_text(pieces: list[str]) -> str:
    out = ""
    for piece in pieces:
        if out.endswith("-") and piece[:1].islower():
            out = out[:-1] + piece
        elif out:
            out += " " + piece
        else:
            out = piece
    return out


# --- classification and page layout -----------------------------------------

def _classify(block: Block, body_size: float) -> None:
    words = block.text.split()
    letters = [c for c in block.text if c.isalpha()]
    all_caps = bool(letters) and all(c.isupper() for c in letters)
    if all_caps and len(words) <= 6 and block.bold and block.size >= 0.9 * body_size:
        block.kind = "h1"
    elif block.size >= HEADING_SCALE * body_size and len(words) <= 12:
        block.kind = "h2"


def _page_blocks(
    page: pymupdf.Page,
    lines: list[_Line],
    body_size: float,
    device: DeviceProfile,
    assets: list[Asset],
    counter: list[int],
) -> list[Block]:
    width, height = page.rect.width, page.rect.height
    texts = [b for b in _merge_lines(lines) if not _is_page_number(b, height)]
    if not texts:
        image = _render_region(page, page.rect, device, 100, assets, counter)
        return [image] if image else []

    for block in texts:
        _classify(block, body_size)

    images = _page_images(page, device, assets, counter)
    label_zone = width * LABEL_ZONE_RATIO
    right_texts = [b for b in texts if b.x0 >= label_zone]
    for block in texts:
        if block.kind == "p" and block.x0 < label_zone and len(block.text.split()) <= 6:
            if any(r.x0 > block.x1 + 4 and _overlap_y(block, r) > 0 for r in right_texts):
                block.kind = "h3"

    has_left_anchor = any(b.kind == "h3" for b in texts) or any(i.x0 < label_zone for i in images)
    if not has_left_anchor:
        return _with_note_space(sorted(texts + images, key=lambda b: (b.y0, b.x0)), body_size, height)

    anchors = sorted(
        [b for b in texts if b.x0 < label_zone] + images,
        key=lambda b: (b.y0, b.x0),
    )
    attached: dict[int, list[Block]] = {i: [] for i in range(len(anchors))}
    leading: list[Block] = []
    for block in sorted(right_texts, key=lambda b: (b.y0, b.x0)):
        owner = None
        for index, anchor in enumerate(anchors):
            if anchor.y0 - 0.6 * block.size <= block.y0:
                owner = index
        (attached[owner] if owner is not None else leading).append(block)

    ordered = list(leading)
    for index, anchor in enumerate(anchors):
        ordered.append(anchor)
        ordered.extend(attached[index])
    return _with_note_space(ordered, body_size, height)


def _with_note_space(blocks: list[Block], body_size: float, page_height: float) -> list[Block]:
    """Keep the blank room outlines leave for handwritten notes, as KoboForge does.

    A gap between consecutive text blocks that is far taller than a paragraph
    break becomes an empty block of proportional height, capped so a mostly
    empty page does not turn into many empty screens.
    """
    out: list[Block] = []
    for previous, block in zip([None] + blocks, blocks):
        if (
            previous is not None
            and previous.kind not in ("img", "h1")   # room under a page's section title is layout, not notes
            and block.kind != "img"
            and block.y0 < FOOTER_ZONE_RATIO * page_height   # gaps above a footer box are layout too
        ):
            gap = block.y0 - previous.y1
            if gap > NOTE_GAP_SCALE * body_size:
                height = min(MAX_NOTE_SPACE_EM, (gap / (LINE_HEIGHT_SCALE * body_size) - 1) * 1.4)
                if height >= MIN_NOTE_SPACE_EM:
                    out.append(Block(kind="space", height_em=round(height, 1)))
        out.append(block)
    return out


def _is_page_number(block: Block, page_height: float) -> bool:
    return block.text.isdigit() and len(block.text) <= 3 and block.y0 > 0.88 * page_height


def _overlap_y(a: Block, b: Block) -> float:
    return min(a.y1, b.y1) - max(a.y0, b.y0)


def _drop_repeated_section_headers(blocks: list[Block]) -> None:
    """Bulletins repeat the section title on every page; keep the first only.

    Filtered by position, not with list.remove: blocks compare equal by value, so remove() would
    delete the first header (the one that starts the section) instead of the repeat."""
    kept: list[Block] = []
    current = None
    for block in blocks:
        if block.kind == "h1":
            if block.text == current:
                continue
            current = block.text
        kept.append(block)
    blocks[:] = kept


# --- images ------------------------------------------------------------------

def _page_images(
    page: pymupdf.Page, device: DeviceProfile, assets: list[Asset], counter: list[int]
) -> list[Block]:
    blocks: list[Block] = []
    seen: set[tuple[int, int, int, int]] = set()
    for info in page.get_image_info():  # only positions; xrefs=True would hash every image (seconds)
        rect = pymupdf.Rect(info["bbox"]) & page.rect
        if rect.is_empty or rect.width < MIN_IMAGE_POINTS or rect.height < MIN_IMAGE_POINTS:
            continue
        key = tuple(int(v) for v in rect)
        if key in seen:
            continue
        seen.add(key)
        pct = max(IMAGE_MIN_WIDTH_PCT, min(100, round(rect.width / page.rect.width * 100)))
        block = _render_region(page, rect, device, pct, assets, counter)
        if block:
            blocks.append(block)
    return blocks


def _is_photo(pix: pymupdf.Pixmap) -> bool:
    if pix.width * pix.height < PHOTO_MIN_PIXELS:
        return False
    height = max(1, round(pix.height * COLOUR_SAMPLE_WIDTH / pix.width))
    sample = pymupdf.Pixmap(pix, COLOUR_SAMPLE_WIDTH, height, None)  # counting the full image takes ~50 ms
    return sample.color_count() >= PHOTO_MIN_COLOURS


def _render_region(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    device: DeviceProfile,
    width_pct: int,
    assets: list[Asset],
    counter: list[int],
) -> Block | None:
    target_px = device.screen_width * width_pct / 100
    zoom = min(target_px / rect.width, 4.0)
    colorspace = pymupdf.csRGB if device.colour else pymupdf.csGRAY
    try:
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=rect, colorspace=colorspace, alpha=False)
    except Exception as exc:
        LOGGER.warning("Could not render PDF region on page %s: %s", page.number + 1, exc)
        return None
    if _is_photo(pix):
        data, ext, media = pix.tobytes("jpeg", jpg_quality=80), "jpg", "image/jpeg"
    else:
        data, ext, media = pix.tobytes("png"), "png", "image/png"
    counter[0] += 1
    asset = Asset(name=f"img{counter[0]:03d}.{ext}", media_type=media, data=data)
    assets.append(asset)
    return Block(kind="img", asset=asset, width_pct=width_pct, x0=rect.x0, y0=rect.y0, x1=rect.x1, y1=rect.y1)

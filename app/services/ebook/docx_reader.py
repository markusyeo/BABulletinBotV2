"""DOCX to block stream via mammoth, with images captured as EPUB assets.

Runs of empty paragraphs are the writing space sermon outlines leave for notes;
they are kept as blank blocks instead of being collapsed away. Numbered lists are
written out with the numbers Word shows (see docx_numbering), not left to <ol>.
"""

import logging
import re
from html import unescape

import mammoth
from bs4 import BeautifulSoup

from app.services.ebook.docx_numbering import list_labels
from app.services.ebook.model import Asset, Block, Book

LOGGER = logging.getLogger(__name__)

EMPTY_LINE_EM = 1.4
MAX_NOTE_SPACE_EM = 12.0

STYLE_MAP = "\n".join([
    "p[style-name='Title'] => h1:fresh",
    "p[style-name='Heading 1'] => h1:fresh",
    "p[style-name='Heading 2'] => h2:fresh",
    "p[style-name='Heading 3'] => h3:fresh",
])


def read_docx(path: str, title: str) -> Book:
    book = Book(title=title)
    counter = [0]

    def save_image(image):
        counter[0] += 1
        ext = image.content_type.split("/")[-1].replace("jpeg", "jpg")
        name = f"img{counter[0]:03d}.{ext}"
        with image.open() as fh:
            book.assets.append(Asset(name=name, media_type=image.content_type, data=fh.read()))
        return {"src": f"images/{name}"}

    with open(path, "rb") as fh:
        result = mammoth.convert_to_html(
            fh,
            style_map=STYLE_MAP,
            convert_image=mammoth.images.img_element(save_image),
            ignore_empty_paragraphs=False,
        )

    soup = BeautifulSoup(result.value, "html.parser")
    _write_out_list_numbers(soup, path)
    empty_run = 0
    for element in soup.find_all(recursive=False):
        is_empty = element.name == "p" and not element.get_text(strip=True) and not element.find("img")
        if is_empty:
            empty_run += 1
            continue
        if empty_run:
            book.blocks.append(Block(kind="space", height_em=round(min(MAX_NOTE_SPACE_EM, empty_run * EMPTY_LINE_EM), 1)))
            empty_run = 0
        if element.name in ("h1", "h2", "h3"):
            book.blocks.append(Block(kind=element.name, html=element.decode_contents(), text=element.get_text(" ", strip=True)))
        elif element.name == "img":
            book.blocks.append(_image_block(element, book))
        elif element.name == "p":
            book.blocks.append(Block(kind="p", html=element.decode_contents(), text=element.get_text(" ", strip=True),
                                     css_class=" ".join(element.get("class", []))))
        else:
            book.blocks.append(Block(kind="raw", html=element.decode(), text=element.get_text(" ", strip=True)))
    if empty_run:
        book.blocks.append(Block(kind="space", height_em=round(min(MAX_NOTE_SPACE_EM, empty_run * EMPTY_LINE_EM), 1)))
    return book


def _write_out_list_numbers(soup: BeautifulSoup, path: str) -> None:
    """Replace mammoth's lists with one paragraph per point, labelled as in Word.

    mammoth's <li>s and Word's numbered paragraphs are matched in document order. If their
    counts differ (some construct one side reads differently) the lists are left as they are.
    """
    try:
        labels = list_labels(path)
    except Exception as exc:
        LOGGER.warning("Could not read list numbering from %s: %s", path, exc)
        return
    lists = [el for el in soup.find_all(["ol", "ul"]) if el.find_parent(["ol", "ul"]) is None and not _is_notes(el)]
    points = [li for el in lists for li in el.find_all("li") if not _is_wrapper(li)]
    if not labels or len(points) != len(labels):
        if labels:
            LOGGER.info("List numbering left to mammoth for %s: %d points vs %d numbered paragraphs",
                        path, len(points), len(labels))
        return
    queue = iter(labels)
    for element in lists:
        element.replace_with(*_flatten(soup, element, queue))


def _flatten(soup: BeautifulSoup, list_element, labels) -> list:
    paragraphs = []
    for li in list_element.find_all("li", recursive=False):
        wrapper = _is_wrapper(li)
        nested = [child.extract() for child in li.find_all(["ol", "ul"], recursive=False)]
        if not wrapper:
            label = next(labels)
            paragraph = soup.new_tag("p", attrs={"class": f"li l{min(label.level, 4)}"})
            if label.label:
                number = soup.new_tag("span", attrs={"class": "num"})
                number.string = label.label
                paragraph.append(number)
                paragraph.append(" ")
            for child in list(li.contents):
                paragraph.append(child.extract())
            paragraphs.append(paragraph)
        for child in nested:
            paragraphs.extend(_flatten(soup, child, labels))
    return paragraphs


def _is_wrapper(li) -> bool:
    """An <li> mammoth invents to hold a list that starts at a deeper level: nothing of its own."""
    own = [child for child in li.contents if getattr(child, "name", None) not in ("ol", "ul")]
    if len(own) == len(li.contents):
        return False
    return not any(child.get_text(strip=True) if hasattr(child, "get_text") else str(child).strip() for child in own) \
        and not any(getattr(child, "name", None) == "img" or (hasattr(child, "find") and child.find("img")) for child in own)


def _is_notes(list_element) -> bool:
    """Footnotes and endnotes, which mammoth appends as an <ol> of their own."""
    first = list_element.find("li")
    return first is not None and first.get("id", "").startswith(("footnote-", "endnote-"))


def _image_block(img, book: Book) -> Block:
    name = re.sub(r"^images/", "", img.get("src", ""))
    asset = next((a for a in book.assets if a.name == name), None)
    return Block(kind="img", asset=asset, width_pct=100, text=unescape(img.get("alt", "")))

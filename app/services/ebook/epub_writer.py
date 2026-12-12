"""Write a Book as a reflowable EPUB 3, optionally in Kobo's KEPUB dialect.

Package layout and the reflowable stylesheet are adapted from KoboForge's
epub-package.js (Alphaeus Ng, MIT). KEPUB support wraps each sentence in the
``koboSpan`` elements Kobo's native reader uses for pagination and highlights,
which is what the kepubify tool does.
"""

import re
import uuid
import zipfile
from datetime import datetime, timezone
from html import escape
from html.parser import HTMLParser

from app.services.ebook.model import Block, Book

STYLESHEET = """
html,body{height:auto !important;max-height:none !important;overflow:visible !important;}
body{font-family:Georgia,"Times New Roman",serif;line-height:1.5;margin:3% 4%;color:#111;orphans:2;widows:2;}
h1,h2,h3{line-height:1.25;page-break-after:avoid;}
h1{font-size:1.4em;margin:1.2em 0 .6em;text-transform:uppercase;letter-spacing:.04em;}
h2{font-size:1.2em;margin:1.1em 0 .4em;}
h3{font-size:1em;margin:1.1em 0 .25em;font-weight:700;color:#333;}
p{margin:0 0 .7em;text-align:left;}
h3 + p{margin-top:0;}
sup{font-size:.72em;line-height:1;vertical-align:super;}
a{color:inherit;text-decoration:underline;}
figure{margin:.8em auto;text-align:center;page-break-inside:avoid;}
.space{display:block;width:100%;margin:0;}
figure img{display:inline-block;max-width:100%;height:auto;}
ul,ol{margin:0 0 .7em 1.25em;padding-left:.5em;}
p.li{margin:0 0 .4em;padding-left:1.8em;text-indent:-1.8em;}
p.l1{margin-left:1.5em;}
p.l2{margin-left:3em;}
p.l3,p.l4{margin-left:4.5em;}
li{margin:.25em 0;}
table{width:100%;border-collapse:collapse;margin:1em 0;font-size:.9em;}
th,td{border:1px solid #555;padding:4px 6px;text-align:left;vertical-align:top;}
""".strip()

# Every character lands in exactly one match, so wrapping sentences never drops text
# (the old pattern skipped punctuation at the start of a run, like the "." after </strong>).
SENTENCE_RE = re.compile(r"[^.!?]*[.!?]+\s*|[^.!?]+$")


def write_epub(book: Book, output_path: str, kepub: bool, author: str) -> None:
    chapters = _chapters(book)
    identifier = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, output_path)}"
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with zipfile.ZipFile(output_path, "w") as zf:
        zf.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", CONTAINER_XML, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/styles.css", STYLESHEET, compress_type=zipfile.ZIP_DEFLATED)
        for asset in book.assets:
            # JPEG and PNG are compressed already; deflating them again costs time and saves nothing.
            zf.writestr(f"OEBPS/images/{asset.name}", asset.data, compress_type=zipfile.ZIP_STORED)
        for index, (title, blocks) in enumerate(chapters, start=1):
            body = _chapter_body(blocks, kepub)
            zf.writestr(f"OEBPS/chapter-{index}.xhtml", _chapter_xhtml(title, body, book.language), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", _nav_xhtml(chapters, book.language), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/toc.ncx", _ncx(book.title, identifier, chapters), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", _opf(book, chapters, identifier, modified, author), compress_type=zipfile.ZIP_DEFLATED)


# --- structure ---------------------------------------------------------------

MANY_SUBHEADINGS = 4
FEW_SECTIONS = 2


def _chapters(book: Book) -> list[tuple[str, list[Block]]]:
    h1_count = sum(b.kind == "h1" for b in book.blocks)
    h2_count = sum(b.kind == "h2" for b in book.blocks)
    # A songbook has one or two section titles and hundreds of song titles: split on the songs.
    split_kind = "h2" if (h1_count <= FEW_SECTIONS and h2_count >= MANY_SUBHEADINGS) or not h1_count else "h1"
    chapters: list[tuple[str, list[Block]]] = []
    current_title = book.title
    current: list[Block] = []
    for block in book.blocks:
        if block.kind == split_kind and current:
            chapters.append((current_title, current))
            current = []
        if block.kind == split_kind:
            current_title = block.text or current_title
        current.append(block)
    if current or not chapters:
        chapters.append((current_title, current or [Block(kind="p", html="(Empty document)", text="")]))
    return chapters


def _chapter_body(blocks: list[Block], kepub: bool) -> str:
    """One chapter's body as XHTML, tidied and, for Kobo, sentence-wrapped, in one pass."""
    writer = _ChapterWriter(kepub)
    writer.feed("".join(_block_html(b) for b in blocks))
    writer.close()
    body = "".join(writer.out)
    return f'<div id="book-columns"><div id="book-inner">{body}</div></div>' if kepub else body


def _block_html(block: Block) -> str:
    if block.kind == "img":
        if block.asset is None:
            return ""
        alt = escape(block.text or "image", quote=True)
        return (f'<figure><img src="images/{block.asset.name}" alt="{alt}" '
                f'style="width:{block.width_pct}%"/></figure>')
    if block.kind == "space":
        return f'<div class="space" style="height:{block.height_em}em"></div>'
    if block.kind == "raw":
        return block.html
    attrs = f' class="{escape(block.css_class, quote=True)}"' if block.css_class else ""
    return f"<{block.kind}{attrs}>{block.html}</{block.kind}>"


HEADINGS = frozenset({"h1", "h2", "h3"})
HEADING_INLINE = frozenset({"strong", "em", "b", "i", "span"})  # headings have their own typography
WRAPPED = frozenset({"h1", "h2", "h3", "p", "li", "td", "th", "figure"})  # Kobo's "paragraphs"
VOID = frozenset({"area", "base", "basefont", "bgsound", "br", "col", "command", "embed", "frame", "hr", "image",
                  "img", "input", "isindex", "keygen", "link", "menuitem", "meta", "nextid", "param", "source",
                  "spacer", "track", "wbr"})
PRESERVE_SPACE = frozenset({"pre", "textarea"})
RAW_TEXT = frozenset({"script", "style"})
LIST_ATTRS = frozenset({"class", "accesskey", "dropzone"})  # space-separated lists, written back single-spaced
ASCII_SPACES = frozenset(" \n\t\x0c\r")


class _ChapterWriter(HTMLParser):
    """Re-serialise a chapter's HTML as well-formed XHTML.

    Void elements self-close (<br/>), attributes are sorted and quoted, text is escaped,
    unmatched end tags are dropped and open tags closed. Inline bold/italic is dropped from headings,
    keeping links and breaks. With ``kepub``, each sentence is wrapped in the koboSpan Kobo's reader
    uses for pages and highlights, as kepubify does: numbered per outermost h1-h3/p/li/td/th/figure.
    It streams instead of building a tree: the songbook's KEPUB is written in 0.5 s instead of 2.7 s.
    """

    def __init__(self, kepub: bool):
        super().__init__(convert_charrefs=True)
        self.kepub = kepub
        self.out: list[str] = []
        self.open: list[tuple[str, bool]] = []  # (tag, written); a dropped heading tag is not written
        self.headings = self.preserve = self.raw = 0
        self.piece: list[str] = []  # text since the last tag
        self.run: list[str] = []    # text pieces that join into one string (split only by dropped tags)
        self.paragraph = 0
        self.owner: int | None = None  # number of the outermost open wrapped element
        self.owner_depth = 0
        self.segment = 0

    # -- parser events

    def handle_starttag(self, tag, attrs):
        self._end_piece()
        if self.headings and tag in HEADING_INLINE:
            self.open.append((tag, False))
            return
        self._flush()
        self.out.append(f"<{tag}{_attributes(attrs)}{'/>' if tag in VOID else '>'}")
        if tag in VOID:
            return
        self.open.append((tag, True))
        self._count(tag, 1)
        if tag in WRAPPED:
            self.paragraph += 1
            if self.owner is None:
                self.owner, self.owner_depth, self.segment = self.paragraph, len(self.open), 0

    def handle_endtag(self, tag):
        self._end_piece()
        if not any(name == tag for name, _ in self.open):
            if not self.headings:
                self._flush()  # the text either side stays two strings (two Kobo sentences)
            return
        while self.open:
            name, written = self.open[-1]
            if written:
                self._flush()
                self.out.append(f"</{name}>")
                self._count(name, -1)
            self.open.pop()
            if self.owner is not None and len(self.open) < self.owner_depth:
                self.owner = None
            if name == tag:
                break

    def handle_data(self, data):
        self.piece.append(data)

    def handle_comment(self, data):
        self._flush()
        self.out.append(f"<!--{data}-->")

    def close(self):
        super().close()
        while self.open:
            self.handle_endtag(self.open[-1][0])
        self._flush()

    # -- text

    def _count(self, tag: str, step: int) -> None:
        if tag in HEADINGS:
            self.headings += step
        elif tag in PRESERVE_SPACE:
            self.preserve += step
        elif tag in RAW_TEXT:
            self.raw += step

    def _end_piece(self) -> None:
        if not self.piece:
            return
        text = "".join(self.piece)
        self.piece.clear()
        if not self.preserve and all(c in ASCII_SPACES for c in text):
            text = "\n" if "\n" in text else " "  # whitespace between tags
        self.run.append(text)

    def _flush(self) -> None:
        self._end_piece()
        if not self.run:
            return
        text = "".join(self.run)
        self.run.clear()
        if self.raw:
            self.out.append(text)
        elif self.kepub and self.owner is not None and text.strip():
            for sentence in SENTENCE_RE.findall(text):
                self.segment += 1
                span_id = f"kobo.{self.owner}.{self.segment}"
                self.out.append(f'<span class="koboSpan" id="{span_id}">{_escape_text(sentence)}</span>')
        else:
            self.out.append(_escape_text(text))


def _escape_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _attributes(attrs: list[tuple[str, str | None]]) -> str:
    values: dict[str, str] = {}
    for name, value in attrs:
        value = value or ""
        values[name] = " ".join(value.split()) if name in LIST_ATTRS else value
    out = []
    for name, value in sorted(values.items()):
        value = _escape_text(value)
        quote = '"'
        if '"' in value:
            if "'" in value:
                value = value.replace('"', "&quot;")
            else:
                quote = "'"
        out.append(f" {name}={quote}{value}{quote}")
    return "".join(out)


# --- package files -----------------------------------------------------------

CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""


def _chapter_xhtml(title: str, body: str, lang: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{escape(lang)}" lang="{escape(lang)}">
<head>
  <title>{escape(title)}</title>
  <link rel="stylesheet" type="text/css" href="styles.css"/>
</head>
<body>
{body}
</body>
</html>"""


def _nav_xhtml(chapters, lang: str) -> str:
    items = "\n".join(
        f'      <li><a href="chapter-{i}.xhtml">{escape(title)}</a></li>'
        for i, (title, _) in enumerate(chapters, start=1)
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{escape(lang)}">
<head><title>Contents</title><link rel="stylesheet" type="text/css" href="styles.css"/></head>
<body>
  <nav epub:type="toc" id="toc">
    <h1>Contents</h1>
    <ol>
{items}
    </ol>
  </nav>
</body>
</html>"""


def _ncx(title: str, identifier: str, chapters) -> str:
    points = "\n".join(
        f"""    <navPoint id="navPoint-{i}" playOrder="{i}">
      <navLabel><text>{escape(chapter_title)}</text></navLabel>
      <content src="chapter-{i}.xhtml"/>
    </navPoint>"""
        for i, (chapter_title, _) in enumerate(chapters, start=1)
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head>
    <meta name="dtb:uid" content="{escape(identifier)}"/>
    <meta name="dtb:depth" content="1"/>
    <meta name="dtb:totalPageCount" content="0"/>
    <meta name="dtb:maxPageNumber" content="0"/>
  </head>
  <docTitle><text>{escape(title)}</text></docTitle>
  <navMap>
{points}
  </navMap>
</ncx>"""


def _opf(book: Book, chapters, identifier: str, modified: str, author: str) -> str:
    chapter_items = "\n".join(
        f'    <item id="ch{i}" href="chapter-{i}.xhtml" media-type="application/xhtml+xml"/>'
        for i in range(1, len(chapters) + 1)
    )
    image_items = "\n".join(
        f'    <item id="img{i}" href="images/{escape(a.name)}" media-type="{escape(a.media_type)}"/>'
        for i, a in enumerate(book.assets, start=1)
    )
    spine = "\n".join(f'    <itemref idref="ch{i}"/>' for i in range(1, len(chapters) + 1))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<package version="3.0" unique-identifier="bookid" xmlns="http://www.idpf.org/2007/opf">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">{escape(identifier)}</dc:identifier>
    <dc:title>{escape(book.title)}</dc:title>
    <dc:language>{escape(book.language)}</dc:language>
    <dc:creator>{escape(author)}</dc:creator>
    <meta property="dcterms:modified">{modified}</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="css" href="styles.css" media-type="text/css"/>
{chapter_items}
{image_items}
  </manifest>
  <spine toc="ncx">
{spine}
  </spine>
</package>"""

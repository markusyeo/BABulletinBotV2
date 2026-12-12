"""The e-reader conversion keeps list numbers, punctuation and headings where the source has them."""

import zipfile

import pymupdf
from bs4 import BeautifulSoup

from app.services.ebook import get_device
from app.services.ebook.docx_numbering import format_number, list_labels
from app.services.ebook.docx_reader import read_docx
from app.services.ebook.epub_writer import _chapter_body
from app.services.ebook.model import Block
from app.services.ebook.pdf_reader import _is_photo, read_pdf

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _docx(path, paragraphs: list[tuple[str, int | None]]) -> str:
    """A minimal Word file. Each paragraph is (text, list level or None); one decimal / a. / i. list."""
    body = []
    for text, level in paragraphs:
        numbering = f'<w:pPr><w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="1"/></w:numPr></w:pPr>' if level is not None else ""
        run = f"<w:r><w:t>{text}</w:t></w:r>" if text else ""
        body.append(f"<w:p>{numbering}{run}</w:p>")
    levels = "".join(
        f'<w:lvl w:ilvl="{i}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/><w:lvlText w:val="%{i + 1}."/></w:lvl>'
        for i, fmt in enumerate(("decimal", "lowerLetter", "lowerRoman"))
    )
    files = {
        "[Content_Types].xml": '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
        "</Types>",
        "_rels/.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>",
        "word/_rels/document.xml.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>'
        "</Relationships>",
        "word/document.xml": f'<?xml version="1.0"?><w:document {W}><w:body>{"".join(body)}</w:body></w:document>',
        "word/numbering.xml": f'<?xml version="1.0"?><w:numbering {W}><w:abstractNum w:abstractNumId="0">{levels}</w:abstractNum>'
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num></w:numbering>',
    }
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return str(path)


def test_word_list_numbers_survive_note_space_and_sub_points(tmp_path):
    path = _docx(tmp_path / "outline.docx", [
        ("Main point", 0), ("Sub point", 1), ("", None), ("", None),
        ("Second point", 0), ("First sub", 1), ("Second sub", 1), ("Detail", 2),
    ])
    assert [label.label for label in list_labels(path)] == ["1.", "a.", "2.", "a.", "b.", "i."]

    book = read_docx(path, "outline")
    points = [b for b in book.blocks if b.css_class.startswith("li")]
    assert [b.text for b in points] == ["1. Main point", "a. Sub point", "2. Second point", "a. First sub", "b. Second sub", "i. Detail"]
    assert [b.css_class for b in points][:2] == ["li l0", "li l1"]
    assert any(b.kind == "space" for b in book.blocks), "the empty paragraphs are still note space"


def test_number_formats():
    assert [format_number(n, "lowerLetter") for n in (1, 26, 27)] == ["a", "z", "aa"]
    assert format_number(14, "upperRoman") == "XIV"
    assert format_number(7, "decimal") == "7"


def test_hanging_list_numbers_stay_with_their_question(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page(width=420, height=595)
    page.insert_text((40, 100), "1.", fontsize=10, fontname="helv")
    page.insert_text((58, 100), "What does trusting God look like", fontsize=10, fontname="helv")
    page.insert_text((58, 113), "for you this week?", fontsize=10, fontname="helv")
    page.insert_text((40, 140), "2.", fontsize=10, fontname="helv")
    page.insert_text((58, 140), "Who could you pray for?", fontsize=10, fontname="helv")
    path = tmp_path / "questions.pdf"
    doc.save(path)

    texts = [b.text for b in read_pdf(str(path), get_device("libra-colour"), "q").blocks if b.kind == "p"]
    assert texts == ["1. What does trusting God look like for you this week?", "2. Who could you pray for?"]


def test_a_space_set_in_another_font_is_not_lost(tmp_path):
    # As in the bulletin's "Our vision is a transformed people": the space between "a" and
    # "transformed" is its own italic span, which is dropped like any whitespace-only span.
    doc = pymupdf.open()
    page = doc.new_page(width=420, height=595)
    x = 40
    for text, font in (("Our vision is a", "helv"), (" ", "heit"), ("transformed people", "helv")):
        page.insert_text((x, 100), text, fontsize=9, fontname=font)
        x += pymupdf.get_text_length(text, font, 9)
    path = tmp_path / "spaced.pdf"
    doc.save(path)

    texts = [b.text for b in read_pdf(str(path), get_device("libra-colour"), "s").blocks if b.kind == "p"]
    assert texts == ["Our vision is a transformed people"]


def test_repeated_section_header_keeps_its_first_place(bulletin_pdf):
    blocks = read_pdf(bulletin_pdf, get_device("libra-colour"), "bulletin").blocks
    assert blocks[0].kind == "h1" and blocks[0].text == "ORDER OF GATHERING"
    assert [b.kind for b in blocks].count("h1") == 1


def test_kepub_wrapping_keeps_every_character():
    html = "<p><strong>Note</strong>. Then more! <em>Why</em>? ... yes</p><p>No stop at the end</p>"
    wrapped = _chapter_body([Block(kind="raw", html=html)], kepub=True)
    assert BeautifulSoup(wrapped, "html.parser").get_text() == BeautifulSoup(html, "html.parser").get_text()
    assert 'id="kobo.1.1"' in wrapped and 'id="kobo.2.1"' in wrapped


def test_kepub_headings_and_nested_points():
    def kepub(html):
        return _chapter_body([Block(kind="raw", html=html)], kepub=True).removeprefix(
            '<div id="book-columns"><div id="book-inner">').removesuffix("</div></div>")

    # Bold and italic go from headings, links stay, and the pieces join into one sentence.
    assert kepub('<h2><strong>Hello</strong> <em>World.</em> <a href="x?a=1&amp;b=2"><b>Link</b></a></h2>') == (
        '<h2><span class="koboSpan" id="kobo.1.1">Hello World. </span>'
        '<a href="x?a=1&amp;b=2"><span class="koboSpan" id="kobo.1.2">Link</span></a></h2>')
    # A sub-point's sentences number on from its point's; the sub-point still counts as a paragraph.
    assert kepub("<ul>\n<li>One. Two<ul><li>Three.</li></ul></li>\n</ul><p>Four.</p>") == (
        '<ul>\n<li><span class="koboSpan" id="kobo.1.1">One. </span><span class="koboSpan" id="kobo.1.2">Two</span>'
        '<ul><li><span class="koboSpan" id="kobo.1.3">Three.</span></li></ul></li>\n</ul>'
        '<p><span class="koboSpan" id="kobo.3.1">Four.</span></p>')


def test_chapter_html_comes_out_as_well_formed_xhtml():
    def epub(html):
        return _chapter_body([Block(kind="raw", html=html)], kepub=False)

    assert epub("""<p class="  li   l1 " title='say "hi"'>a  <b>b</b>\n  \n<i>c</i> &amp; &lt;br&gt;<br>x</p>""") == (
        """<p class="li l1" title='say "hi"'>a  <b>b</b>\n<i>c</i> &amp; &lt;br&gt;<br/>x</p>""")
    assert epub("<p>unclosed <b>bold</p>stray</i> end") == "<p>unclosed <b>bold</b></p>stray end"


def test_photos_become_jpeg_but_flat_artwork_stays_png():
    flat = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 300, 300), False)
    flat.clear_with(255)
    for i in range(0, 300, 20):
        flat.set_rect(pymupdf.IRect(i, i, i + 10, i + 10), (0, 0, 0))
    assert not _is_photo(flat)

    photo = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 300, 300), False)
    for x in range(0, 300, 3):
        for y in range(0, 300, 3):
            photo.set_rect(pymupdf.IRect(x, y, x + 3, y + 3), ((x * 7 + y) % 256, (y * 5) % 256, (x * y) % 256))
    assert _is_photo(photo)


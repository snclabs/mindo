"""Word files. Everything is said by styles, so that whoever goes on writing in the file has
headings, bullets and tables that are ones."""

import io
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from docx import Document as open_document
from docx.enum.section import WD_ORIENT
from docx.oxml.ns import qn
from docx.shared import Mm, Pt
from lxml import etree

from mindo.docs.check import Seen
from mindo.docs.measure import Measured, column_widths, load_fonts, measured
from mindo.docs.spec import Broken, Document, Table, shown

_FONT = "맑은 고딕"  # which is there with every Korean Windows, and replaced elsewhere
_SHORT, _LONG = 595.3, 841.9  # the edges of a page, in points
_MARGIN = 20 * 72 / 25.4
_GAP = 5.0  # between the words of a cell and its edge
_NARROWEST = 36.0
_SLACK = 1.12  # the font of whoever opens it may be wider than the one that is measured
_LONG_CELL = 400  # signs; a row with one of those may go on on the next page
_MOST_ROWS = 10_000
_SIZES = (9.5, 8.5, 7.5)  # of the words in a table, as many columns ask for
_LONGEST_PROPERTY = 255
_LINE, _TAB = chr(10), chr(9)
_HEAD = "EEF1F5"
# The size of each style, whether it is bold, and the space before and after it, in points.
_STYLES = {
    "Normal": (10.5, False, 0, 6),
    "Title": (20, True, 0, 12),
    "Heading 1": (14, True, 14, 4),
    "List Bullet": (10.5, False, 0, 3),
    "Footer": (8, False, 0, 0),
}


def _put(parent: Any, name: str, **values: Any) -> Any:
    one = etree.SubElement(parent, qn(f"w:{name}"))
    for key, value in values.items():
        one.set(qn(f"w:{key}"), str(value))
    return one


def _twentieths(points: float) -> int:
    return round(points * 20)


def _set_styles(book: Any) -> None:
    styles = book.styles.element
    # Each style has a font of its theme, which has none for Korean: there is to be one font.
    for one in list(styles.iter(qn("w:rFonts"))):
        one.getparent().remove(one)
    plain = styles.find(f"{qn('w:docDefaults')}/{qn('w:rPrDefault')}/{qn('w:rPr')}")
    fonts = etree.Element(qn("w:rFonts"))
    for kind in ("ascii", "hAnsi", "eastAsia", "cs"):
        fonts.set(qn(f"w:{kind}"), _FONT)
    plain.insert(0, fonts)
    plain.find(qn("w:lang")).set(qn("w:eastAsia"), "ko-KR")
    for name, (size, bold, before, after) in _STYLES.items():
        style = book.styles[name]
        style.font.size, style.font.bold = Pt(size), bold
        about = style.paragraph_format
        about.space_before, about.space_after = (Pt(one) for one in (before, after))
        about.line_spacing = 1.25
        if name in ("Title", "Heading 1"):
            style.font.color.rgb = None
            for color in list(style.element.iter(qn("w:color"), qn("w:pBdr"))):
                color.getparent().remove(color)
            about.keep_with_next = True


def _leave_out_what_is_of_the_template(book: Any) -> None:
    """Its picture, which would be shown for this file, and that it is of an older Word."""
    rels = book.part.package.rels
    for key in [key for key, one in rels.items() if one.reltype.endswith("/thumbnail")]:
        del rels[key]
    book.settings.element.find(qn("w:zoom")).set(qn("w:percent"), "100")  # it has to have one
    for one in book.settings.element.iter(qn("w:compatSetting")):
        if one.get(qn("w:name")) == "compatibilityMode":
            one.set(qn("w:val"), "15")


def _write(paragraph: Any, text: str) -> None:
    """The words in a run, with their lines and their tabs."""
    run = _put(paragraph, "r")
    for number, line in enumerate(text.split(_LINE)):
        if number:
            _put(run, "br")
        for place, piece in enumerate(line.split(_TAB)):
            if place:
                _put(run, "tab")
            if piece:
                said = _put(run, "t")
                said.text = piece
                said.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")


def _paragraph(body: Any, text: str, style: str) -> None:
    paragraph = _put(body, "p")
    _put(_put(paragraph, "pPr"), "pStyle", val=style)
    _write(paragraph, text)


def _laid_out(table: Measured, room: float) -> tuple[float, list[float]] | None:
    """The size of its letters and the widths of its columns, in which no number is broken."""
    ways = [(table.whole, size) for size in _SIZES[:-1]]
    for least, size in [*ways, *((table.needed, size) for size in _SIZES)]:
        widths = column_widths(
            table.wanted, least, room, size * _SLACK, gap=_GAP, narrowest=_NARROWEST
        )
        if widths is not None:
            return size, widths
    return None


def _cell_style(row: Any, width: float, *, head: bool) -> Any:
    cell = _put(row, "tc")
    about = _put(cell, "tcPr")
    _put(about, "tcW", w=_twentieths(width), type="dxa")
    if head:
        _put(about, "shd", val="clear", color="auto", fill=_HEAD)
    return cell


def _table(body: Any, given: Table, size: float, widths: list[float]) -> None:
    table = _put(body, "tbl")
    about = _put(table, "tblPr")
    _put(about, "tblStyle", val="TableGrid")
    _put(about, "tblW", w=sum(map(_twentieths, widths)), type="dxa")
    _put(about, "tblLayout", type="fixed")
    edges = _put(about, "tblCellMar")
    for side in ("left", "right"):
        _put(edges, side, w=_twentieths(_GAP), type="dxa")
    columns = _put(table, "tblGrid")
    for width in widths:
        _put(columns, "gridCol", w=_twentieths(width))
    for number, cells in enumerate([list[Any](given.columns), *given.rows]):
        row = _put(table, "tr")
        kept = _put(row, "trPr")
        if max(len(shown(one)) for one in cells) < _LONG_CELL:
            _put(kept, "cantSplit")
        if number == 0:
            _put(kept, "tblHeader")  # it is there on every page again
        for one, width in zip(cells, widths, strict=True):
            paragraph = _put(_cell_style(row, width, head=number == 0), "p")
            _put(_put(paragraph, "pPr"), "pStyle", val=_IN_HEAD if number == 0 else _IN_CELL)
            _write(paragraph, shown(one))
    # Without something between them two tables become one, and a file may not end with one.
    _paragraph(body, "", _IN_CELL)


_IN_CELL, _IN_HEAD = "TableText", "TableHead"


def _add_cell_styles(book: Any, size: float) -> None:
    for name, bold in ((_IN_CELL, False), (_IN_HEAD, True)):
        style = book.styles.add_style(name, 1)
        style.base_style = book.styles["Normal"]
        style.font.size, style.font.bold = Pt(size), bold
        style.paragraph_format.space_after = Pt(0)
        # Word puts gaps between Korean and other signs by itself, which nobody has measured.
        gaps = [etree.Element(qn(f"w:autoSpace{kind}")) for kind in ("DE", "DN")]
        for one in gaps:
            one.set(qn("w:val"), "0")
            style.element.pPr.find(qn("w:spacing")).addprevious(one)


def _number_pages(section: Any) -> None:
    paragraph = section.footer.paragraphs[0]
    paragraph.alignment = 1
    field = _put(paragraph._p, "fldSimple", instr="PAGE")
    _put(_put(field, "r"), "t").text = "1"


def _page_for(tables: list[Measured]) -> tuple[bool, list[tuple[float, list[float]]]]:
    """Whether the pages lie on their side, and how the tables go onto them."""
    for lying in (False, True):
        room = (_LONG if lying else _SHORT) - 2 * _MARGIN
        ways = [_laid_out(one, room) for one in tables]
        good = all(way is not None and (lying or way[0] == _SIZES[0]) for way in ways)
        if good or lying:
            break
    if None in ways:
        most = int((_LONG - 2 * _MARGIN) // _NARROWEST)
        raise Broken(
            f"a table is too wide for a docx page, where at most {most} columns have room and no"
            " number is broken in two: use fewer columns, or xlsx or csv"
        )
    return lying, [way for way in ways if way is not None]


def make_docx(document: Document) -> bytes:
    load_fonts()
    given = [one.table for one in document.sections if one.table is not None]
    if any(len(one.rows) > _MOST_ROWS for one in given):
        raise Broken(f"a docx file takes {_MOST_ROWS} rows at most: use xlsx or csv")
    lying, ways = _page_for([measured(one) for one in given])
    # All tables have letters of one size, for which there is a style.
    book = open_document()
    _leave_out_what_is_of_the_template(book)
    _set_styles(book)
    _add_cell_styles(book, min((size for size, _ in ways), default=_SIZES[0]))
    page = book.sections[0]
    wide, high = (_LONG, _SHORT) if lying else (_SHORT, _LONG)
    page.orientation = WD_ORIENT.LANDSCAPE if lying else WD_ORIENT.PORTRAIT
    page.page_width, page.page_height = (Pt(one) for one in (wide, high))
    page.left_margin = page.right_margin = page.top_margin = page.bottom_margin = Mm(20)
    _number_pages(page)
    about = book.core_properties
    about.title, about.comments = document.title[:_LONGEST_PROPERTY], ""
    about.author = about.last_modified_by = "mindo"
    about.created = about.modified = datetime.now(UTC).replace(tzinfo=None)
    about.language = "ko-KR"
    body = book.element.body
    end = body.sectPr
    body.remove(end)
    if document.title:
        _paragraph(body, document.title, "Title")
    remaining = iter(ways)
    for section in document.sections:
        if section.heading:
            _paragraph(body, section.heading, "Heading1")
        for one in section.paragraphs:
            _paragraph(body, one, "Normal")
        for one in section.bullets:
            _paragraph(body, one, "ListBullet")
        if section.table is not None:
            size, widths = next(remaining)
            _table(body, section.table, size, widths)
    body.append(end)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _said(paragraph: Any) -> Iterator[str]:
    signs = {qn("w:br"): _LINE, qn("w:tab"): _TAB}
    for run in paragraph.iter(qn("w:r")):
        for one in run:
            yield signs.get(one.tag) or (one.text or "" if one.tag == qn("w:t") else "")


def open_docx(content: bytes) -> Seen:
    """How many pages it has only Word knows; there is one as soon as anything is in it."""
    book = open_document(io.BytesIO(content))
    body, there = book.element.body, {one.style_id for one in book.styles}
    for one in body.iter(qn("w:pStyle"), qn("w:tblStyle")):
        if one.get(qn("w:val")) not in there:
            raise ValueError(f"there is no style {one.get(qn('w:val'))}")
    said = ["".join(_said(one)) for one in body.iter(qn("w:p"))]
    return Seen(int(any(map(str.strip, said))), _LINE.join(said))

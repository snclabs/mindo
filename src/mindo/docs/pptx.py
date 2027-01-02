"""PowerPoint files. A section is a slide, or several where it does not fit on one: what sticks
out of a slide nobody sees."""

import io
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from lxml import etree
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Pt

from mindo.docs.check import Seen
from mindo.docs.measure import (
    BOLD,
    PLAIN,
    Measured,
    column_widths,
    lines_in,
    load_fonts,
    measured,
)
from mindo.docs.spec import Broken, Document, Section, Table, shown

_FONT = "Malgun Gothic"  # which is there with every Korean Windows, and replaced elsewhere
# All in points. The font of whoever opens it may be a little wider than the one measured.
_WIDE, _HIGH = 960.0, 540.0
_LEFT, _ROOM = 48.0, 864.0
_TITLE_TOP, _TITLE_HIGH = 28.0, 60.0
_TOP, _LOW = 100.0, 400.0
_SLACK = 1.12
_LEADING = 1.35
_SIZES = (20.0, 18.0, 16.0, 14.0)
_TABLE_SIZES = (14.0, 12.0, 10.0, 9.0)
_GAP, _GAP_DOWN = 4.0, 3.0
_INDENT = 20.0
_BETWEEN = 6.0  # paragraphs
_NARROWEST = 44.0
_MOST_ROWS = 400
_LINE = chr(10)
_DARK = "1F2937"
_FILLS = tuple(map(RGBColor.from_string, ("EEF1F5", "FFFFFF")))  # of the head, and below
_GRID = "{5940675A-B579-460E-94D1-54222C63F5DA}"  # the style of a table with plain lines
_LONGEST_PROPERTY = 255


@dataclass(frozen=True)
class _Item:
    """A paragraph, or a point."""

    text: str
    point: bool

    def high(self, size: float) -> float:
        room = (_ROOM - (_INDENT if self.point else 0.0)) / (size * _SLACK)
        return lines_in(self.text, PLAIN, room) * size * _LEADING + _BETWEEN


def _letters(about: Any, size: float, *, bold: bool) -> None:
    """Say how letters look, to the element that holds that."""
    about.set("lang", "ko-KR")
    about.set("sz", str(int(size * 100)))
    about.set("b", str(int(bold)))
    color = etree.SubElement(etree.SubElement(about, qn("a:solidFill")), qn("a:srgbClr"))
    color.set("val", _DARK)
    # The first is for Latin letters alone; Korean has one of its own.
    for tag in ("a:latin", "a:ea", "a:cs"):
        etree.SubElement(about, qn(tag)).set("typeface", _FONT)


def _write(paragraph: Any, text: str, size: float, *, bold: bool = False) -> None:
    """Put the words into a paragraph, each line of them on its own. Where there are none the
    size is said as well: an empty line would be as high as the template has it."""
    ours = paragraph._p
    for number, line in enumerate(text.expandtabs(4).split(_LINE)):
        if number:
            between = etree.SubElement(ours, qn("a:br"))
            _letters(etree.SubElement(between, qn("a:rPr")), size, bold=bold)
        if line:
            run = paragraph.add_run()
            run.text = line
            _letters(run._r.get_or_add_rPr(), size, bold=bold)
    _letters(etree.SubElement(ours, qn("a:endParaRPr")), size, bold=bold)


def _bulleted(paragraph: Any, *, point: bool) -> None:
    """Say of the paragraph itself whether it is a point, whatever the template says."""
    about = paragraph._p.get_or_add_pPr()
    about.set("marL", str(Pt(_INDENT) if point else 0))
    about.set("indent", str(-Pt(_INDENT) if point else 0))
    if point:
        etree.SubElement(about, qn("a:buFont")).set("typeface", "Arial")
        etree.SubElement(about, qn("a:buChar")).set("char", "•")
    else:
        etree.SubElement(about, qn("a:buNone"))


def _largest(heading: str, sizes: tuple[float, ...], high: float) -> float:
    """The largest size in which a heading fits into its place."""
    for size in sizes:
        if lines_in(heading, BOLD, _ROOM / (size * _SLACK)) * size * _LEADING <= high:
            return size
    raise Broken(f"a heading is too long for a slide, say it in fewer words: {heading[:40]}")


class _Deck:
    def __init__(self, title: str) -> None:
        self._file = Presentation()
        package = self._file.part.package
        for key in [one.rId for one in package._rels.values() if "thumbnail" in one.reltype]:
            package._rels.pop(key)  # the picture of the template, which is not one of this file
        about, now = self._file.core_properties, datetime.now(UTC).replace(tzinfo=None)
        about.title = title[:_LONGEST_PROPERTY]
        about.author = about.last_modified_by = "mindo"
        about.created = about.modified = now
        about.comments = ""
        grow = Pt(_WIDE) / self._file.slide_width
        self._file.slide_width, self._file.slide_height = Pt(_WIDE), Pt(_HIGH)
        size = self._file.slides._sldIdLst.getparent().find(qn("p:sldSz"))
        size.attrib.pop("type", None)  # which says that it is the narrow one
        master = self._file.slide_master
        for holder in (master, *master.slide_layouts):  # the template is less wide
            for shape in holder.placeholders:
                place = shape._element.spPr.find(qn("a:xfrm"))
                if place is None:
                    continue  # it is where that of the master is
                for part, side in ((place.off, "x"), (place.ext, "cx")):
                    part.set(side, str(int(int(part.get(side)) * grow)))

    def slide(self, layout: int) -> Any:
        return self._file.slides.add_slide(self._file.slide_layouts[layout])

    def titled(self, layout: int, heading: str) -> Any:
        slide = self.slide(layout)
        holder = slide.shapes.title
        if not heading:
            holder._element.getparent().remove(holder._element)
            return slide
        holder.left, holder.top = Pt(_LEFT), Pt(_TITLE_TOP)
        holder.width, holder.height = Pt(_ROOM), Pt(_TITLE_HIGH)
        frame = holder.text_frame
        frame.word_wrap, frame.vertical_anchor = True, MSO_ANCHOR.MIDDLE
        frame.paragraphs[0].alignment = PP_ALIGN.LEFT
        size = _largest(heading, (28.0, 24.0, 20.0, 18.0, 16.0), _TITLE_HIGH)
        _write(frame.paragraphs[0], heading, size, bold=True)
        return slide

    def done(self) -> bytes:
        out = io.BytesIO()
        self._file.save(out)
        return out.getvalue()


def _cover(deck: _Deck, title: str) -> None:
    slide = deck.slide(0)
    for holder in list(slide.placeholders)[1:]:
        holder._element.getparent().remove(holder._element)
    holder = slide.shapes.title
    holder.left, holder.top, holder.width, holder.height = Pt(_LEFT), Pt(150), Pt(_ROOM), Pt(240)
    frame = holder.text_frame
    frame.word_wrap, frame.vertical_anchor = True, MSO_ANCHOR.MIDDLE
    frame.paragraphs[0].alignment = PP_ALIGN.CENTER
    size = _largest(title, (40.0, 32.0, 26.0, 20.0, 16.0), 240)
    _write(frame.paragraphs[0], title, size, bold=True)


def _spread(items: list[_Item]) -> tuple[float, list[list[_Item]]]:
    """The size of the letters, and what goes on each slide: on one if it can be."""
    for size in _SIZES:
        if sum(one.high(size) for one in items) <= _LOW:
            return size, [items]
    size = _SIZES[-2]
    slides: list[list[_Item]] = [[]]
    left = _LOW
    for one in items:
        high = one.high(size)
        if high > _LOW:
            raise Broken(
                "a paragraph or bullet is longer than a slide: say it in fewer words, or in several"
            )
        if high > left:
            slides.append([])
            left = _LOW
        slides[-1].append(one)
        left -= high
    return size, slides


def _text_slides(deck: _Deck, heading: str, items: list[_Item]) -> Iterator[Any]:
    size, slides = _spread(items)
    for some in slides:
        slide = deck.titled(1, heading)
        body = next(one for one in slide.placeholders if one.placeholder_format.idx == 1)
        body.left, body.top, body.width, body.height = (Pt(_LEFT), Pt(_TOP), Pt(_ROOM), Pt(_LOW))
        if not some:  # nothing but the heading
            body._element.getparent().remove(body._element)
        frame = body.text_frame
        frame.word_wrap = True
        frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
        for number, item in enumerate(some):
            paragraph = frame.paragraphs[0] if number == 0 else frame.add_paragraph()
            paragraph.space_before, paragraph.space_after = Pt(0), Pt(_BETWEEN)
            _bulleted(paragraph, point=item.point)
            _write(paragraph, item.text, size)
        yield slide


def _laid_out(table: Measured) -> tuple[float, list[float]]:
    """The size of the letters in a table, and the width of its columns."""
    count = len(table.wanted)
    if count * _NARROWEST > _ROOM:
        most = int(_ROOM // _NARROWEST)
        raise Broken(f"a slide has room for {most} columns at most: use xlsx or csv")
    for least in (table.whole, table.needed):
        for size in _TABLE_SIZES:
            widths = column_widths(
                table.wanted, least, _ROOM, size * _SLACK, gap=_GAP, narrowest=_NARROWEST
            )
            if widths is not None:
                return size, widths
    raise Broken(
        "a table is too wide for a slide, and its numbers would be broken in two: use fewer"
        " columns, or xlsx or csv"
    )


def _table_slides(deck: _Deck, heading: str, given: Table) -> Iterator[Any]:
    table = measured(given)
    if len(table.cells) - 1 > _MOST_ROWS:
        raise Broken(f"a pptx file takes {_MOST_ROWS} rows at most: use xlsx or csv")
    size, widths = _laid_out(table)

    def high(row: list[tuple[str, float]], name: str) -> float:
        rooms = [(width - 2 * _GAP) / (size * _SLACK) for width in widths]
        lines = max(lines_in(text, name, room) for (text, _), room in zip(row, rooms, strict=True))
        return lines * size * _LEADING + 2 * _GAP_DOWN

    # What is measured was made ready for that; what is written is what was given.
    head = given.columns
    top = high(table.cells[0], BOLD)
    pages: list[list[tuple[list[Any], float]]] = [[]]
    left = _LOW - top
    for words, row in zip(given.rows, table.cells[1:], strict=True):
        needs = high(row, PLAIN)
        if needs > _LOW - top:
            raise Broken("a cell of a table is higher than a slide: put its text into a paragraph")
        if needs > left:
            pages.append([])
            left = _LOW - top
        pages[-1].append((list(words), needs))
        left -= needs
    for page in pages:
        slide = deck.titled(5, heading)
        rows = [(list[Any](head), top), *page]
        total = sum(needs for _, needs in rows)
        shape = slide.shapes.add_table(
            len(rows), len(widths), Pt(_LEFT), Pt(_TOP), Pt(sum(widths)), Pt(total)
        )
        drawn = shape.table
        drawn._tbl.tblPr.find(qn("a:tableStyleId")).text = _GRID
        for column, width in zip(drawn.columns, widths, strict=True):
            column.width = Pt(width)
        for place, (row, needs) in enumerate(rows):
            drawn.rows[place].height = Pt(needs)
            for number, one in enumerate(row):
                cell = drawn.cell(place, number)
                cell.margin_left = cell.margin_right = Pt(_GAP)
                cell.margin_top = cell.margin_bottom = Pt(_GAP_DOWN)
                cell.fill.solid()
                cell.fill.fore_color.rgb = _FILLS[place > 0]
                _write(cell.text_frame.paragraphs[0], shown(one), size, bold=place == 0)
        yield slide


def _slides(deck: _Deck, section: Section) -> Iterator[Any]:
    items = [_Item(one, False) for one in section.paragraphs]
    items += [_Item(one, True) for one in section.bullets]
    if items or section.table is None:
        yield from _text_slides(deck, section.heading, items)
    if section.table is not None:
        yield from _table_slides(deck, section.heading, section.table)


def make_pptx(document: Document) -> bytes:
    load_fonts()
    deck = _Deck(document.title)
    if document.title:
        _cover(deck, document.title)
    for section in document.sections:
        for number, slide in enumerate(_slides(deck, section)):
            if section.notes and number == 0:
                slide.notes_slide.notes_text_frame.text = section.notes
    return deck.done()


def _said(slide: Any) -> Iterator[str]:
    for shape in slide.shapes:
        if shape.has_text_frame:
            yield from (one.text for one in shape.text_frame.paragraphs)
        elif shape.has_table:
            for row in shape.table.rows:
                yield from (cell.text for cell in row.cells)
    if slide.has_notes_slide:
        yield slide.notes_slide.notes_text_frame.text


def open_pptx(content: bytes) -> Seen:
    slides = Presentation(io.BytesIO(content)).slides
    return Seen(len(slides), _LINE.join(one for slide in slides for one in _said(slide)))

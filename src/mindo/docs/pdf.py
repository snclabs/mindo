"""PDF files. They bring their font along, so that Korean is shown wherever they are opened."""

import io
import re
import threading
import unicodedata
from dataclasses import dataclass
from importlib.resources import as_file, files
from typing import Any, cast
from xml.sax.saxutils import escape

from pypdf import PdfReader
from pypdf.generic import DictionaryObject
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    CondPageBreak,
    Flowable,
    LongTable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
)
from reportlab.platypus.doctemplate import LayoutError

from mindo.docs.check import Seen, visible
from mindo.docs.spec import Broken, Document, Table, shown

_PLAIN, _BOLD = "NotoSansKR-Regular", "NotoSansKR-Bold"
_MARGIN = 20 * mm
_GAP = 4.0  # between the words of a cell and its edge
_NARROWEST = 36.0  # of a column, in points
_MOST_ROWS = 10_000
_SIZES = (9.0, 7.5, 6.5)  # of the words in a table, as many columns ask for
# A word with a figure in it is a number, a date, a code: broken in two it would be read as
# another one. Longer ones have to be broken somewhere.
_LONGEST_PIECE = 24
_MOST_TOLD = 10
_LEAST_BELOW = 90.0  # points from a heading to the end of the page
_LINE = chr(10)
_fonts = threading.Lock()


def _style(name: str, size: float, **more: Any) -> ParagraphStyle:
    bold = name.startswith("h")
    return ParagraphStyle(
        name,
        fontName=_BOLD if bold else _PLAIN,
        fontSize=size,
        leading=size * 1.6,
        bulletFontName=_PLAIN,
        bulletFontSize=size,
        **more,
    )


_TITLE = _style("h1", 20, spaceAfter=10)
_HEADING = _style("h2", 14, spaceBefore=12, spaceAfter=4)
_TEXT = _style("text", 10.5, spaceAfter=6)
_BULLET = _style("bullet", 10.5, leftIndent=14, bulletIndent=2, spaceAfter=2)


def _load_fonts() -> None:
    with _fonts:
        for name in (_PLAIN, _BOLD):
            if name not in pdfmetrics.getRegisteredFontNames():
                with as_file(files("mindo.docs") / "fonts" / f"{name}.ttf") as path:
                    pdfmetrics.registerFont(TTFont(name, str(path)))


def _ready(text: str) -> str:
    """Text as the font can show it: every gap is a space, and what shows nothing is left out.
    Nothing is measured or drawn that has not been through this."""
    return "".join(
        " " if char.isspace() and char != _LINE else char for char in visible(text).expandtabs(4)
    )


def _can_be_shown(char: str, there: Any) -> bool:
    """A sign that is drawn onto another one, or is a part of a syllable, would stand by
    itself; and those beyond the first plane cannot be read again from the file."""
    code = ord(char)
    return (
        code in there
        and code <= 0xFFFF
        and unicodedata.category(char)[0] != "M"
        and not (0x1100 <= code <= 0x11FF or 0xA960 <= code <= 0xA97F or 0xD7B0 <= code <= 0xD7FF)
    )


def _look_for_signs(document: Document) -> None:
    """Raises Broken for what the font cannot show: nobody is to get a page of boxes."""
    there = pdfmetrics.getFont(_PLAIN).face.charToGlyph
    lacking = [
        char
        for char in dict.fromkeys("".join(map(_ready, document.texts())))
        if char != _LINE and not _can_be_shown(char, there)
    ]
    if lacking:
        named = " ".join(f"{char} (U+{ord(char):04X})" for char in lacking[:_MOST_TOLD])
        raise Broken(f"a pdf file cannot show these characters, write it without them: {named}")


def _gapped(text: str) -> str:
    """Text with its gaps as a Paragraph keeps them: of several spaces it would keep one, and
    of those at the beginning of a line none."""
    lines = []
    for line in text.split(_LINE):
        gap = len(line) - len(line.lstrip())
        rest = re.sub("  +", lambda run: chr(0xA0) * (len(run[0]) - 1) + " ", line[gap:])
        lines.append(chr(0xA0) * gap + rest)
    return _LINE.join(lines)


def _marked(text: str) -> str:
    """Text as a Paragraph shows it: as it is, with its lines and its gaps."""
    return escape(_gapped(text)).replace(_LINE, "<br/>")


def _must_be_whole(word: str) -> bool:
    return any(map(str.isdecimal, word)) and len(word.strip()) <= _LONGEST_PIECE


def _breaks_a_number(text: str, paragraph: Paragraph, width: float) -> bool:
    """Whether a number is broken in two when this is laid out. That is not worked out here,
    but seen from the lines that the layout has made."""
    if not any(map(str.isdecimal, text)):
        return False
    paragraph.wrap(width, 1e6)
    drawn: list[str] = []
    for line in paragraph.blPara.lines:
        words = line[1] if isinstance(line, tuple) else [part.text for part in line.words]
        drawn += ("" if not isinstance(line, tuple) else " ").join(words).split()
    pieces = iter(drawn)
    for word in text.split():
        piece = next(pieces, "")
        if piece == word:
            continue
        while len(piece) < len(word) and (more := next(pieces, "")):
            piece += more
        if piece != word or _must_be_whole(word):
            return True
    return False


def _wide(text: str, name: str) -> float:
    """How wide the longest line of a text is, in a font of one point."""
    return max(float(pdfmetrics.stringWidth(line, name, 1)) for line in text.split(_LINE))


@dataclass(frozen=True)
class _Measured:
    """A table as it is to be drawn, with the width of every cell and column. All widths are
    for a font of one point: they grow with its size."""

    cells: list[list[tuple[str, float]]]
    wanted: list[float]  # in which every cell has its lines whole
    whole: list[float]  # in which every word stays in one piece
    needed: list[float]  # in which every number, date and code does


def _measured(table: Table) -> _Measured:
    cells = [
        [(text, _wide(text, name)) for text in (_ready(shown(one)) for one in row)]
        for row, name in [
            (list[Any](table.columns), _BOLD),
            *((list[Any](row), _PLAIN) for row in table.rows),
        ]
    ]
    wanted, whole, needed = [], [], []
    for column in zip(*cells, strict=True):
        wanted.append(max(wide for _, wide in column))
        # A gap in front of a word goes wherever the word does.
        words = {word for text, _ in column for word in re.split("[ " + _LINE + "]", _gapped(text))}
        wides = {word: _wide(word, _BOLD) for word in words if len(word.strip()) <= _LONGEST_PIECE}
        whole.append(max(wides.values(), default=0.0))
        needed.append(
            max((wide for word, wide in wides.items() if _must_be_whole(word)), default=0.0)
        )
    return _Measured(cells, wanted, whole, needed)


def _widths(wide: list[float], narrow: list[float], room: float, size: float) -> list[float] | None:
    """How wide each column is: as its cells want it, and where that is too much, the wide
    ones share what the narrow ones leave. None where one would have to be narrower than it
    may be."""

    def points(widths: list[float]) -> list[float]:
        return [max(one * size + 2 * _GAP + 1, _NARROWEST) for one in widths]

    wanted, least = points(wide), points(narrow)
    if sum(wanted) <= room:
        return wanted
    if sum(least) > room:
        return None
    given: dict[int, float] = {}
    while len(given) < len(wanted):
        others = [one for one in range(len(wanted)) if one not in given]
        share = (room - sum(given.values())) / len(others)
        # Those that need more than their share come first: it makes the share smaller.
        now = {one: least[one] for one in others if least[one] > share}
        now = now or {one: wanted[one] for one in others if wanted[one] <= share}
        given |= now or dict.fromkeys(others, share)
    return [given[one] for one in range(len(wanted))]


def _page_for(tables: list[_Measured]) -> tuple[float, float]:
    """Upright, unless a table has many columns, or is too wide for that."""
    room = _room(A4)
    for one in tables:
        names = sum(wide * _SIZES[0] + 2 * _GAP + 1 for _, wide in one.cells[0])
        fits = _widths(one.wanted, one.whole, room, _SIZES[0]) is not None
        if len(one.wanted) > 6 or names > room or not fits:
            return cast("tuple[float, float]", landscape(A4))
    return cast("tuple[float, float]", A4)


def _room(page: tuple[float, float]) -> float:
    return float(page[0] - 2 * _MARGIN - 12)  # a frame keeps six points to itself on either side


def _rows(table: _Measured, widths: list[float], size: float) -> list[list[Any]] | None:
    """The cells as they are drawn; None when a number would be broken in two."""
    styles = {
        name: ParagraphStyle(name, fontName=name, fontSize=size, leading=size * 1.5)
        for name in (_PLAIN, _BOLD)
    }
    rows = []
    for place, row in enumerate(table.cells):
        cells: list[Any] = []
        for (text, wide), width in zip(row, widths, strict=True):
            room = width - 2 * _GAP
            if _LINE not in text and wide * size <= room:
                cells.append(text)  # one line, which is far quicker
                continue
            paragraph = Paragraph(_marked(text), styles[_PLAIN if place else _BOLD])
            if _breaks_a_number(text, paragraph, room):
                return None
            cells.append(paragraph)
        rows.append(cells)
    return rows


def _table(table: _Measured, room: float) -> Flowable:
    if len(table.wanted) * _NARROWEST > room:
        most = int(room // _NARROWEST)
        raise Broken(f"a pdf page has room for {most} columns at most: use xlsx or csv")
    sizes = _SIZES if len(table.wanted) <= 8 else _SIZES[1:]
    ways = [(table.whole, size) for size in sizes[:-1]] + [(table.needed, size) for size in sizes]
    for least, size in ways:
        widths = _widths(table.wanted, least, room, size)
        rows = None if widths is None else _rows(table, widths, size)
        if rows is not None:
            break
    else:
        raise Broken(
            "a table is too wide for a pdf page, and its numbers would be broken in two: use"
            " fewer columns, or xlsx or csv"
        )
    return LongTable(
        rows,
        colWidths=widths,
        repeatRows=1,
        hAlign="LEFT",
        spaceBefore=4,
        spaceAfter=10,
        style=[
            ("FONT", (0, 0), (-1, -1), _PLAIN, size, size * 1.5),
            ("FONT", (0, 0), (-1, 0), _BOLD, size, size * 1.5),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef1f5")),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#aab2bd")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), _GAP),
            ("RIGHTPADDING", (0, 0), (-1, -1), _GAP),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ],
    )


def _flow(document: Document, tables: list[_Measured], room: float) -> list[Flowable]:
    flow: list[Flowable] = []
    remaining = iter(tables)
    if document.title:
        flow.append(Paragraph(_marked(_ready(document.title)), _TITLE))
    for section in document.sections:
        if section.heading:
            # It does not stand by itself at the end of a page.
            flow.append(CondPageBreak(_LEAST_BELOW))
            flow.append(Paragraph(_marked(_ready(section.heading)), _HEADING))
        flow += [Paragraph(_marked(_ready(one)), _TEXT) for one in section.paragraphs]
        flow += [
            Paragraph(_marked(_ready(one)), _BULLET, bulletText="•") for one in section.bullets
        ]
        if section.bullets:
            flow.append(Spacer(1, 6))
        if section.table is not None:
            flow.append(_table(next(remaining), room))
    return flow


def _number(canvas: Any, template: Any) -> None:
    canvas.saveState()
    canvas.setFont(_PLAIN, 8)
    canvas.drawCentredString(template.pagesize[0] / 2, _MARGIN / 2, str(canvas.getPageNumber()))
    canvas.restoreState()


def make_pdf(document: Document) -> bytes:
    _load_fonts()
    _look_for_signs(document)
    given = [one.table for one in document.sections if one.table is not None]
    if any(len(one.rows) > _MOST_ROWS for one in given):
        raise Broken(f"a pdf file takes {_MOST_ROWS} rows at most: use xlsx or csv")
    tables = [_measured(one) for one in given]
    page = _page_for(tables)
    out = io.BytesIO()
    template = SimpleDocTemplate(
        out,
        pagesize=page,
        leftMargin=_MARGIN,
        rightMargin=_MARGIN,
        topMargin=_MARGIN,
        bottomMargin=_MARGIN,
        title=document.title or None,
        author="mindo",
        lang="ko",
        initialFontName=_PLAIN,
    )
    flow = _flow(document, tables, _room(page))
    try:
        template.build(flow, onFirstPage=_number, onLaterPages=_number)
    except LayoutError:
        why = "a cell of a table is higher than a page: put its text into a paragraph"
        raise Broken(why) from None
    return out.getvalue()


def open_pdf(content: bytes) -> Seen:
    reader = PdfReader(io.BytesIO(content), strict=True)
    said: list[str] = []
    missing: dict[str, None] = {}

    def words(text: str, cm: Any, tm: Any, font: Any, size: Any) -> None:
        if tm[4] * cm[1] + tm[5] * cm[3] + cm[5] > _MARGIN * 0.75:  # not the number of the page
            said.append(text)

    for page in reader.pages:
        page.extract_text(visitor_text=words)
        resources: Any = page["/Resources"].get_object()
        for one in (resources.get("/Font") or {}).values():
            font = one.get_object()
            for part in font.get("/DescendantFonts", [font]):
                about = part.get_object().get("/FontDescriptor", DictionaryObject()).get_object()
                if not any(f"/FontFile{kind}" in about for kind in ("", "2", "3")):
                    missing[str(font.get("/BaseFont", "?")).lstrip("/")] = None
    return Seen(len(reader.pages), "".join(said), tuple(missing))

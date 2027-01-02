"""How much room words take. In a PDF file they are drawn in the font that is measured here;
in others the font is that of whoever opens the file, which is much the same in width."""

import re
import threading
from dataclasses import dataclass
from importlib.resources import as_file, files
from typing import Any

from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

from mindo.docs.check import visible
from mindo.docs.spec import Table, shown

PLAIN, BOLD = "NotoSansKR-Regular", "NotoSansKR-Bold"
# A word with a figure in it is a number, a date, a code: broken in two it would be read as
# another one. Longer ones have to be broken somewhere.
LONGEST_PIECE = 24
_WIDER = 0.45  # than the whole square that is reckoned for it
_LINE = chr(10)
_fonts = threading.Lock()


def load_fonts() -> None:
    with _fonts:
        for name in (PLAIN, BOLD):
            if name not in pdfmetrics.getRegisteredFontNames():
                with as_file(files("mindo.docs") / "fonts" / f"{name}.ttf") as path:
                    pdfmetrics.registerFont(TTFont(name, str(path)))


def ready(text: str) -> str:
    """Text as the font can show it: every gap is a space, and what shows nothing is left out.
    Nothing is measured or drawn that has not been through this."""
    return "".join(
        " " if char.isspace() and char != _LINE else char for char in visible(text).expandtabs(4)
    )


def gapped(text: str) -> str:
    """Text with its gaps as a Paragraph keeps them: of several spaces it would keep one, and
    of those at the beginning of a line none."""
    lines = []
    for line in text.split(_LINE):
        gap = len(line) - len(line.lstrip())
        rest = re.sub("  +", lambda run: chr(0xA0) * (len(run[0]) - 1) + " ", line[gap:])
        lines.append(chr(0xA0) * gap + rest)
    return _LINE.join(lines)


def must_be_whole(word: str) -> bool:
    return any(map(str.isdecimal, word)) and len(word.strip()) <= LONGEST_PIECE


def width_of(text: str, name: str) -> float:
    """How wide the longest line of a text is, in a font of one point. A sign that this font
    does not have, as a picture of a face, comes from another one, where it is wider."""
    there = pdfmetrics.getFont(name).face.charToGlyph

    def wide(line: str) -> float:
        others = 0 if line.isascii() else sum(ord(char) not in there for char in line)
        return float(pdfmetrics.stringWidth(line, name, 1)) + others * _WIDER

    return max(map(wide, text.split(_LINE)))


@dataclass(frozen=True)
class Measured:
    """A table as it is to be drawn, with the width of every cell and column. All widths are
    for a font of one point: they grow with its size."""

    cells: list[list[tuple[str, float]]]
    wanted: list[float]  # in which every cell has its lines whole
    whole: list[float]  # in which every word stays in one piece
    needed: list[float]  # in which every number, date and code does


def measured(table: Table) -> Measured:
    cells = [
        [(text, width_of(text, name)) for text in (ready(shown(one)) for one in row)]
        for row, name in [
            (list[Any](table.columns), BOLD),
            *((list[Any](row), PLAIN) for row in table.rows),
        ]
    ]
    wanted, whole, needed = [], [], []
    for column in zip(*cells, strict=True):
        wanted.append(max(wide for _, wide in column))
        # A gap in front of a word goes wherever the word does.
        words = {word for text, _ in column for word in re.split("[ " + _LINE + "]", gapped(text))}
        wides = {word: width_of(word, BOLD) for word in words if len(word.strip()) <= LONGEST_PIECE}
        whole.append(max(wides.values(), default=0.0))
        needed.append(
            max((wide for word, wide in wides.items() if must_be_whole(word)), default=0.0)
        )
    return Measured(cells, wanted, whole, needed)


def column_widths(
    wide: list[float],
    narrow: list[float],
    room: float,
    size: float,
    *,
    gap: float,
    narrowest: float,
) -> list[float] | None:
    """How wide each column is: as its cells want it, and where that is too much, the wide
    ones share what the narrow ones leave. None where one would have to be narrower than it
    may be. gap is what stays empty on either side of the words, narrowest what a column has
    at least; both are in points, as the room is."""

    def points(widths: list[float]) -> list[float]:
        return [max(one * size + 2 * gap + 1, narrowest) for one in widths]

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


def lines_in(text: str, name: str, room: float) -> int:
    """How many lines the text takes where a line has so much room, for a font of one point."""
    lines = 0
    for line in gapped(ready(text)).split(_LINE):
        lines += 1
        left = room
        for word in re.split("(?<= )", line):
            wide = width_of(word.rstrip(" "), name)
            if wide > left and left < room:
                lines, left = lines + 1, room
            if wide > room:  # a word that is broken fills line after line with what fits
                wide = 0.0
                for char in word.rstrip(" "):
                    one = width_of(char, name)
                    if wide and wide + one > room:
                        lines, wide = lines + 1, 0.0
                    wide += one
            left -= wide + (width_of(" ", name) if word.endswith(" ") else 0.0)
    return lines

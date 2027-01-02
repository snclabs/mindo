"""What a document consists of, whatever kind of file it becomes."""

import re
import unicodedata
from collections.abc import Iterator, Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)

_MOST_SECTIONS = 300
_MOST_ROWS = 20_000
_MOST_COLUMNS = 100
_MOST_CELLS = 200_000
_MOST_SAID = 10


class Broken(ValueError):
    """The description cannot become a document. The words say what to change."""


def _clean(text: str) -> str:
    """Words as they can stand in any file: composed, and without characters that control
    something and show nothing."""
    text = chr(10).join(text.splitlines()) + chr(10) * text.endswith(chr(10))
    if chr(0xFFFD) in text:
        raise ValueError("holds the character U+FFFD, which stands for one that was lost")
    return "".join(
        char
        for char in unicodedata.normalize("NFC", text)
        if char in (chr(9), chr(10))
        or not (unicodedata.category(char) in ("Cc", "Cs") or ord(char) in (0xFEFF, 0xFFFE, 0xFFFF))
    )


def _words(text: str) -> str:
    """The same without empty lines around it."""
    lines = _clean(text).split(chr(10))
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return chr(10).join(lines)


def _one_line(text: str) -> str:
    return " ".join(_clean(text).split())


Words = Annotated[StrictStr, Field(max_length=20_000), AfterValidator(_words)]
Line = Annotated[StrictStr, Field(max_length=500), AfterValidator(_one_line)]


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


_IN_QUOTES = re.compile("""("[^"]*"|'[^']*')""")


class Formula(_Part):
    """What is worked out from other cells, where a file can do that."""

    formula: Annotated[StrictStr, Field(min_length=1, max_length=1_000), AfterValidator(_clean)]

    @model_validator(mode="after")
    def _plain(self) -> Formula:
        # Names of functions and cells are written large; words in quotes are left alone.
        parts = re.split(_IN_QUOTES, self.formula.replace(chr(10), " ").strip().lstrip("= "))
        self.formula = "".join(one if one[:1] in ("'", '"') else one.upper() for one in parts)
        return self


Cell = (
    Annotated[StrictStr, Field(max_length=30_000), AfterValidator(_clean)]
    | StrictBool
    | StrictInt
    | StrictFloat
    | Formula
    | None
)
Format = Literal["general", "integer", "decimal", "percent", "won", "date"]


def shown(cell: Any) -> str:
    """A cell as it reads."""
    if cell is None:
        return ""
    if isinstance(cell, bool):
        return "TRUE" if cell else "FALSE"
    if isinstance(cell, Formula):
        return f"={cell.formula}"
    if isinstance(cell, float):
        # What comes after fifteen figures is an error of reckoning.
        said = f"{cell + 0.0:.15g}"  # and nothing is less than nothing
        if abs(cell) < 1e15 and float(said) != cell == round(cell, 2):
            return repr(cell)  # unless it is an amount of money
        return f"{Decimal(said):f}" if 1e15 <= abs(cell) < 1e21 else said
    return str(cell)


class Table(_Part):
    columns: list[Line] = Field(min_length=1, max_length=_MOST_COLUMNS)
    rows: list[list[Cell]] = Field(max_length=_MOST_ROWS)
    formats: list[Format] | None = None  # of each column; only sheets have them

    @model_validator(mode="after")
    def _fits(self) -> Table:
        for number, row in enumerate(self.rows, 1):
            if len(row) != len(self.columns):
                raise ValueError(
                    f"row {number} has {len(row)} cells, and there are {len(self.columns)} columns"
                )
        if self.formats is not None and len(self.formats) != len(self.columns):
            raise ValueError(f"formats has to have one for each of {len(self.columns)} columns")
        if len(self.rows) * len(self.columns) > _MOST_CELLS:
            raise ValueError(f"the table has more than {_MOST_CELLS} cells")
        return self

    def places(self) -> Iterator[tuple[str, str]]:
        for number, one in enumerate(self.columns, 1):
            yield f"column {number} of the table", one
        for place, row in enumerate(self.rows, 1):
            for number, cell in enumerate(row, 1):
                yield f"row {place}, column {number} of the table", shown(cell)


class Section(_Part):
    heading: Line = ""
    paragraphs: list[Words] = Field(default_factory=list, max_length=500)
    bullets: list[Words] = Field(default_factory=list, max_length=500)
    table: Table | None = None
    notes: Words = ""  # for whoever presents it; only slides have them

    def places(self) -> Iterator[tuple[str, str]]:
        yield "the heading", self.heading
        for number, one in enumerate(self.paragraphs, 1):
            yield f"paragraph {number}", one
        for number, one in enumerate(self.bullets, 1):
            yield f"bullet {number}", one
        if self.table is not None:
            yield from self.table.places()
        yield "the notes", self.notes


class Document(_Part):
    """A title, and sections that hold paragraphs, bullets and a table, in this order."""

    title: Line = ""
    sections: list[Section] = Field(default_factory=list, max_length=_MOST_SECTIONS)

    def places(self) -> Iterator[tuple[str, str]]:
        """Every text in it, and where that is."""
        yield "the title", self.title
        for number, section in enumerate(self.sections, 1):
            for where, text in section.places():
                yield f"section {number}, {where}", text

    def texts(self) -> Iterator[str]:
        """Everything that has to be found in the file, in order."""
        return (text for _, text in self.places())


def read(given: Mapping[str, Any]) -> Document:
    """The description the LLM gave. Raises Broken when it is none."""
    try:
        document = Document.model_validate(given)
    except ValidationError as error:
        said = [
            f"{'.'.join(str(part) for part in one['loc']) or 'document'}: {one['msg']}"
            for one in error.errors(include_url=False, include_input=False)[:_MOST_SAID]
        ]
        raise Broken("; ".join(said)) from None
    if not any(text.strip() for text in document.texts()):
        raise Broken("there is nothing in it")
    return document

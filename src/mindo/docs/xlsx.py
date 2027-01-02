"""Excel files. A section is a sheet: its table begins in the first cell, so that whoever
writes a formula knows where everything is, and its words stand below."""

import io
import re
import zipfile
from collections.abc import Iterator, Mapping
from datetime import date, datetime
from typing import Any

from lxml import etree
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from mindo.docs.check import Seen
from mindo.docs.formula import Cell, NoFormula, Sheets, Unusable, Value, as_words, days, named
from mindo.docs.measure import BOLD, PLAIN, lines_in, load_fonts, ready, width_of
from mindo.docs.spec import Broken, Document, Formula, Section, Table, shown

_FONT = "Malgun Gothic"
_FORMATS = {
    "general": "General",
    "integer": "#,##0",
    "decimal": "#,##0.00",
    "percent": "0.0%",
    "won": '"₩"#,##0',
    "date": "yyyy-mm-dd",
}
_NEVER_IN_A_NAME = re.compile(r"[][:*?/\\]")
_LONGEST_NAME = 31
_LONGEST_WORDS = 32_767
_MOST_FORMULAS = 5_000
_MOST_EXACT = 15  # figures of a number; Excel makes zeros of those after them
_MOST_FIGURES = 21  # with the zeros; what is longer is 1E+21 everywhere
_FIRST_DAY = date(1900, 3, 1)  # before that Excel counts a day that never was
_MOST_PLAIN = 1e11  # from there on Excel shows 1.2E+11, unless it is told otherwise
_NARROWEST, _WIDEST = 8.0, 60.0  # of a column, in figures
_SLACK = 1.08
_MOST_WORDS = (_WIDEST - 2) / _SLACK
_ROOM_FOR_WORDS = 80.0
_USUAL = 8.43  # the width of a column of which nothing is said
_LINE_HIGH = 16.5  # points
_HIGHEST = 400.0  # a row; Excel has none beyond 409
_LINE = chr(10)
_THIN = Side(style="thin", color="AAB2BD")
_GRID = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
# What Excel reads as the number of a character: the sign before it has to be written so.
_LIKE_A_NUMBER = re.compile("_(?=x[0-9A-Fa-f]{4}_)")
_SIGN = "_x005F_"


def _long(text: str) -> int:
    """The length of a text as Excel counts it: many a picture counts for two."""
    return len(text.encode("utf-16-le", "replace")) // 2


def _names(document: Document) -> list[str]:
    names: list[str] = []
    for number, section in enumerate(document.sections, 1):
        name = section.heading or f"Sheet{number}"
        amiss = (
            _long(name) > _LONGEST_NAME
            or _NEVER_IN_A_NAME.search(name)
            or name[0] == "'"
            or name[-1] == "'"
            or name.casefold() == "history"
        )
        if amiss:
            raise Broken(
                f"section {number}: its heading is the name of a sheet, which has"
                f" {_LONGEST_NAME} characters at most and none of [ ] : * ? / {chr(92)}"
            )
        if name.casefold() in {one.casefold() for one in names}:
            raise Broken(f"section {number}: there is a sheet of that name already")
        names.append(name)
    return names


def _day(text: str) -> date | None:
    if not re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", text.strip()):
        return None
    try:
        day = date.fromisoformat(text.strip())
    except ValueError:
        return None
    return day if day >= _FIRST_DAY else None


def _held(one: Any, kind: str, at: Cell) -> Any:
    """What a cell holds in the file: words, a number, a day, or a formula."""
    if isinstance(one, str):
        if _long(one) > _LONGEST_WORDS:
            raise Broken(f"{named(at)}: a cell holds {_LONGEST_WORDS} characters at most")
        # Nothing at all leaves the cell empty: a formula takes it for 0, and not for words.
        return (_day(one) if kind == "date" else None) or one or None
    if isinstance(one, bool) or one is None or isinstance(one, Formula):
        return one
    if kind == "date":
        raise Broken(f"{named(at)}: in a column of dates a day is given as 2027-01-02")
    if isinstance(one, int):
        figures = str(abs(one))
        too_long = len(figures.rstrip("0")) > _MOST_EXACT or len(figures) > _MOST_FIGURES
        return Unusable(str(one)) if too_long else one
    return float(shown(one))


def _for_formulas(held: Any) -> Any:
    return days(held) if isinstance(held, date) else None if isinstance(held, Formula) else held


def _worked_out(tables: Mapping[str, list[list[Any]]]) -> dict[Cell, Value]:
    """What the formulas come to. Raises Broken for one that comes to nothing."""
    sheets = Sheets(
        {name: [[*map(_for_formulas, row)] for row in rows] for name, rows in tables.items()}
    )
    formulas = {
        (name, column, row): one.formula
        for name, rows in tables.items()
        for row, cells in enumerate(rows, 1)
        for column, one in enumerate(cells, 1)
        if isinstance(one, Formula)
    }
    if len(formulas) > _MOST_FORMULAS:
        raise Broken(f"an xlsx file takes {_MOST_FORMULAS} formulas at most: write results")
    for at, formula in formulas.items():
        try:
            sheets.add(at, formula)
        except NoFormula as error:
            raise Broken(f"{named(at)}: {error}: {formula[:60]}") from None
    try:
        return sheets.work_out()
    except NoFormula as error:
        raise Broken(str(error)) from None


def _is_no_day(value: Any) -> bool:
    """Whether a result cannot be shown as a day: Excel has hash signs for it."""
    number = isinstance(value, int | float) and not isinstance(value, bool)
    return number and not 61 <= value < 2_958_466


def _format_of(value: Any, kind: str) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float | date):
        return "General"
    if kind == "general" and not isinstance(value, date) and _MOST_PLAIN <= abs(value) < 1e21:
        return "0" if float(value).is_integer() else "0.00"
    return _FORMATS[kind]


def _as_seen(value: Any, kind: str) -> str:
    """A value as Excel shows it, by which it is known how much room it needs."""
    if isinstance(value, Unusable):
        return value.shown
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool) or not isinstance(value, int | float):
        return as_words(value)
    if kind == "date":
        return "2027-01-02"
    return {
        "0": "{:.0f}",
        "0.00": "{:.2f}",
        "#,##0": "{:,.0f}",
        "#,##0.00": "{:,.2f}",
        "0.0%": "{:.1%}",
        _FORMATS["won"]: "₩{:,.0f}",
    }.get(_format_of(value, kind), "{:.11g}").format(value)


def _write_words(cell: Any, words: str) -> None:
    """Words stay words, whatever they begin with."""
    cell.value = _LIKE_A_NUMBER.sub(_SIGN, words)
    cell.data_type = "s"
    cell.quotePrefix = words.startswith("=")


def _fill(
    sheet: Worksheet, rows: list[list[Any]], kinds: list[str], results: Mapping[Cell, Value]
) -> None:
    digit = width_of("0", BOLD)
    widest = [0.0] * len(kinds)
    head, plain = Font(name=_FONT, size=10, bold=True), Font(name=_FONT, size=10)
    top = Alignment(vertical="top")
    wrapped = Alignment(vertical="top", wrap_text=True)
    fill = PatternFill("solid", fgColor="EEF1F5")
    for row, cells in enumerate(rows, 1):
        for column, held in enumerate(cells, 1):
            cell, kind = sheet.cell(row, column), kinds[column - 1]
            value = results[sheet.title, column, row] if isinstance(held, Formula) else held
            if isinstance(held, Formula):
                cell.value = shown(held)
            elif isinstance(held, Unusable):
                _write_words(cell, held.shown)
            elif isinstance(held, str):
                _write_words(cell, held)
            else:
                cell.value = held
            if kind == "date" and _is_no_day(value):
                raise Broken(
                    f"{named((sheet.title, column, row))}: {value:.15g} is no date, as its column"
                    " has them: a count of days goes into a column of integers"
                )
            cell.number_format = _format_of(value, kind)
            cell.border = _GRID
            text = ready(_as_seen(value, kind))
            wide = width_of(text, BOLD) / digit
            words = isinstance(value, str)
            # A number that has no room is shown as a row of hash signs, and is never cut.
            widest[column - 1] = max(widest[column - 1], min(wide, _MOST_WORDS) if words else wide)
            cell.alignment = wrapped if words and (wide > _MOST_WORDS or _LINE in text) else top
            cell.font = plain
            if row == 1:
                cell.font, cell.fill, cell.alignment = head, fill, wrapped
    for column, wide in enumerate(widest, 1):
        letter = get_column_letter(column)
        sheet.column_dimensions[letter].width = min(max(wide * _SLACK + 2, _NARROWEST), 255.0)
    sheet.freeze_panes = "A2"
    if len(rows) > 1:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(kinds))}{len(rows)}"


def _pieces(text: str, room: float) -> Iterator[str]:
    """A text, in as many parts as it needs: what is beyond the highest row nobody sees."""
    if len(text) < 2 or lines_in(text, PLAIN, room) * _LINE_HIGH <= _HIGHEST:
        yield text
        return
    half = len(text) // 2
    gap = max(text.rfind(" ", 1, half), text.rfind(_LINE, 1, half))
    place = half if gap < 0 else gap + 1
    yield from _pieces(text[:place], room)
    yield from _pieces(text[place:], room)


def _write_below(sheet: Worksheet, section: Section, columns: int, row: int) -> None:
    """The paragraphs and bullets, across as many columns as give them room."""
    if not columns:
        sheet.column_dimensions["A"].width = _ROOM_FOR_WORDS
    last, room = 0, 0.0
    while last < columns or room < _ROOM_FOR_WORDS:
        last += 1
        known = last <= max(columns, 1)
        letter = get_column_letter(last)
        room += sheet.column_dimensions[letter].width if known else _USUAL
    inside = room * width_of("0", PLAIN) / 1.12
    texts = (*section.paragraphs, *(f"• {point}" for point in section.bullets))
    for one in (piece for text in texts for piece in _pieces(text, inside)):
        cell = sheet.cell(row, 1)
        _write_words(cell, one)
        cell.font = Font(name=_FONT, size=10)
        cell.alignment = Alignment(vertical="top", wrap_text=True)
        if last > 1:
            sheet.merge_cells(start_row=row, end_row=row, start_column=1, end_column=last)
        # A row with cells that are joined does not grow by itself.
        sheet.row_dimensions[row].height = lines_in(one, PLAIN, inside) * _LINE_HIGH
        row += 1


def _put_result(cell: Any, value: Value) -> None:
    held = cell.find(f"{_MAIN}v")
    if held is None:
        held = etree.SubElement(cell, f"{_MAIN}v")
    cell.attrib.pop("t", None)
    if isinstance(value, bool):
        cell.set("t", "b")
        held.text = str(int(value))
    elif isinstance(value, str):
        cell.set("t", "str")
        held.text = value
    else:
        held.text = repr(value)


def _with_results(content: bytes, results: Mapping[Cell, Value], names: list[str]) -> bytes:
    """The file with the results beside the formulas, for programs that work nothing out."""
    by_sheet: dict[str, dict[str, Value]] = {}
    for (name, column, row), value in results.items():
        place = f"xl/worksheets/sheet{names.index(name) + 1}.xml"
        by_sheet.setdefault(place, {})[f"{get_column_letter(column)}{row}"] = value
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(content)) as old:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new:
            for part in old.namelist():
                said = old.read(part)
                if part in by_sheet:
                    sheet = etree.fromstring(said)
                    for cell in sheet.iter(f"{_MAIN}c"):
                        if cell.find(f"{_MAIN}f") is not None:
                            _put_result(cell, by_sheet[part][cell.get("r")])
                    said = etree.tostring(sheet, encoding="UTF-8", standalone=True)
                new.writestr(part, said)
    return out.getvalue()


def _kinds(table: Table) -> list[str]:
    return [str(one) for one in table.formats or ["general"] * len(table.columns)]


def _table(name: str, table: Table) -> list[list[Any]]:
    """What every cell holds, the names of the columns first."""
    kinds = _kinds(table)
    return [
        list[Any](table.columns),
        *(
            [
                _held(one, kind, (name, column, row))
                for column, (one, kind) in enumerate(zip(cells, kinds, strict=True), 1)
            ]
            for row, cells in enumerate(table.rows, 2)
        ),
    ]


def make_xlsx(document: Document) -> bytes:
    load_fonts()
    if not document.sections:
        raise Broken("an xlsx file has at least one section, which is a sheet")
    names = _names(document)
    tables = {
        name: _table(name, one.table)
        for name, one in zip(names, document.sections, strict=True)
        if one.table is not None
    }
    results = _worked_out(tables)
    book = Workbook()
    book.remove(book.active)
    book.properties.title, book.properties.creator = document.title, "mindo"
    book.properties.lastModifiedBy = "mindo"
    book.calculation.fullCalcOnLoad = True  # Excel has the last word on what they come to
    for name, section in zip(names, document.sections, strict=True):
        sheet = book.create_sheet(name)
        rows = tables.get(name, [])
        if section.table is not None:
            _fill(sheet, rows, _kinds(section.table), results)
        _write_below(sheet, section, len(rows[0]) if rows else 0, len(rows) + 2 if rows else 1)
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
    out = io.BytesIO()
    book.save(out)
    return _with_results(out.getvalue(), results, names)


def _must_have_results(content: bytes) -> None:
    with zipfile.ZipFile(io.BytesIO(content)) as parts:
        for part in parts.namelist():
            if part.startswith("xl/worksheets/sheet"):
                for cell in etree.fromstring(parts.read(part)).iter(f"{_MAIN}c"):
                    has_formula = cell.find(f"{_MAIN}f") is not None
                    if has_formula and not cell.findtext(f"{_MAIN}v") and cell.get("t") != "str":
                        raise ValueError(f"there is no result in {cell.get('r')} of {part}")


def open_xlsx(content: bytes) -> Seen:
    book = load_workbook(io.BytesIO(content))
    _must_have_results(content)
    said = [str(book.properties.title or "")]
    for sheet in book.worksheets:
        said.append(sheet.title)
        for row in sheet.iter_rows():
            for cell in row:
                one = cell.value
                day = one.date().isoformat() if isinstance(one, datetime) else None
                said.append(day or shown(one).replace(_SIGN, "_"))
    return Seen(len(book.worksheets), _LINE.join(said))

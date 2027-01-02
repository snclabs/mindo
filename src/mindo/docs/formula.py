"""Formulas of a sheet, worked out here before Excel does.

Only what can be worked out is taken. So a formula that Excel would not read, or that would
show an error, is told before there is a file; its result is known, and with it the room it
takes; and it is in the file for programs that show sheets without working anything out.
"""

import math
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any, NoReturn, TypeIs

from openpyxl.utils import column_index_from_string, get_column_letter

Cell = tuple[str, int, int]  # the sheet, the column, the row
Block = tuple[str, int, int, int, int]  # the sheet, its first column and row, and the last
Value = float | str | bool | None

_BEGINNING = date(1899, 12, 30)  # from which Excel counts days
_LONGEST_WORDS = 255  # that stand in a formula
_LONGEST_RESULT = 32_767
_MOST_GIVEN = 255  # arguments of a function
_MOST_LOOKED_AT = 10_000_000  # cells, by all formulas of a file together
_DEEPEST = 40
_TOKEN = re.compile(
    r"""\s*(?:
    (?P<number>(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:E[+-]?[0-9]{1,3})?(?![0-9A-Z_.가-힣]))
    |(?P<words>"(?:[^"]|"")*")
    |(?P<cells>(?:(?:'(?:[^']|'')+'|[가-힣A-Z]*[가-힣][가-힣A-Z]*)!)?
        \$?[A-Z]{1,3}\$?[1-9][0-9]{0,6}(?::\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6})?(?![0-9A-Z_.(!:]))
    |(?P<function>[A-Z][A-Z0-9.]*)\(
    |(?P<truth>TRUE|FALSE)(?![0-9A-Z_.(!:])
    |(?P<sign><>|<=|>=|[-+*/^&=<>%(),])
    )""",
    re.VERBOSE | re.ASCII,
)
_NUMBER = re.compile(
    "[-+]?(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:[.][0-9]*)?|[.][0-9]+)(?:[eE][+-]?[0-9]{1,3})?%?"
)
_DAY = re.compile("([0-9]{4})[-/]([0-9]{1,2})[-/]([0-9]{1,2})")


_WHY = (  # what people write that is none, and what to write
    ("[^!'(,]*!", ", the name of a sheet stands in quotes ('...'!A2)"),
    ("[$]?[A-Z]+:[$]?[A-Z]+", ", whole columns are not to be had: name the cells (B2:B9)"),
    ("[A-Z]+ +[(]", ", a bracket stands right behind its function"),
)


class NoFormula(ValueError):
    """It is none that can be worked out. The words say why."""


class _Error(Exception):
    """The result is an error, such as #DIV/0!."""


@dataclass(frozen=True)
class _Call:
    name: str
    given: tuple[Any, ...]


@dataclass(frozen=True)
class _Joined:
    sign: str
    left: Any
    right: Any


@dataclass(frozen=True)
class _Before:
    sign: str
    what: Any


@dataclass(frozen=True)
class _Percent:
    what: Any


@dataclass(frozen=True)
class _Fixed:
    value: Value


@dataclass(frozen=True)
class _Cells:
    block: Block

    @property
    def single(self) -> bool:
        return self.block[1:3] == self.block[3:5]


# What goes into a function, in order: v a value, b a block of cells, a either, x what may be
# worked out cell by cell. First what it needs, then what it may have, then what may come
# again and again. Excel does not open a file in which that is otherwise.
_TAKES: dict[str, tuple[str, str, str]] = {
    **dict.fromkeys(("SUM", "AVERAGE", "MIN", "MAX", "COUNT", "COUNTA"), ("a", "", "a")),
    **dict.fromkeys(("PRODUCT", "MEDIAN", "STDEV", "AND", "OR"), ("a", "", "a")),
    **dict.fromkeys(("ABS", "INT", "SQRT", "NOT", "LEN", "TRIM", "UPPER"), ("v", "", "")),
    **dict.fromkeys(("LOWER", "VALUE", "YEAR", "MONTH", "DAY", "ISBLANK"), ("v", "", "")),
    **dict.fromkeys(("ISNUMBER", "ISTEXT", "ISERROR"), ("v", "", "")),
    **dict.fromkeys(("ROUND", "ROUNDUP", "ROUNDDOWN", "MOD", "POWER"), ("vv", "", "")),
    **dict.fromkeys(("EDATE", "EOMONTH", "IFERROR"), ("vv", "", "")),
    **dict.fromkeys(("LEFT", "RIGHT"), ("v", "v", "")),
    **dict.fromkeys(("SUMIF", "AVERAGEIF"), ("bv", "b", "")),
    **dict.fromkeys(("SUMIFS", "AVERAGEIFS"), ("bbv", "", "bv")),
    **dict.fromkeys(("LARGE", "SMALL"), ("bv", "", "")),
    "IF": ("vv", "v", ""),
    "COUNTIF": ("bv", "", ""),
    "COUNTIFS": ("bv", "", "bv"),
    "COUNTBLANK": ("b", "", ""),
    "RANK": ("vb", "v", ""),
    "MATCH": ("vb", "v", ""),
    "INDEX": ("bv", "v", ""),
    "VLOOKUP": ("vbv", "v", ""),
    "SUMPRODUCT": ("x", "", "x"),
    "CONCATENATE": ("v", "", "v"),
    "MID": ("vvv", "", ""),
    "SUBSTITUTE": ("vvv", "", ""),
    "DATE": ("vvv", "", ""),
    "TODAY": ("", "", ""),
}


class _Reader:
    """Takes a formula apart: what belongs together, and in which order it is worked out."""

    def __init__(self, text: str, sheet: str, sheets: Mapping[str, str]) -> None:
        self._sheet, self._sheets = sheet, sheets
        self._tokens: list[tuple[str, str]] = []
        self._place = self._depth = 0
        begin, text = 0, text.rstrip()
        while begin < len(text):
            found = _TOKEN.match(text, begin)
            if found is None:
                rest = text[begin:].strip()
                why = next((why for like, why in _WHY if re.match(like, rest)), "")
                raise NoFormula(f"this cannot be read{why}: {rest[:30]}")
            kind = str(found.lastgroup)
            self._tokens.append((kind, found[kind]))
            begin = found.end()

    def read(self) -> Any:
        whole = self._compared()
        _one_value(whole)
        if self._place < len(self._tokens):
            raise NoFormula(f"this is one too many: {self._tokens[self._place][1][:30]}")
        return whole

    def _next(self) -> tuple[str, str]:
        if self._place >= len(self._tokens):
            raise NoFormula("it ends in the middle")
        self._place += 1
        return self._tokens[self._place - 1]

    def _is(self, *signs: str) -> str | None:
        """The next sign, if it is one of these; it is taken then."""
        if self._place < len(self._tokens):
            kind, said = self._tokens[self._place]
            if kind == "sign" and said in signs:
                self._place += 1
                return said
        return None

    def _joined(self, part: Callable[[], Any], *signs: str) -> Any:
        left = part()
        while sign := self._is(*signs):
            left = _Joined(sign, left, part())
        return left

    def _compared(self) -> Any:
        return self._joined(self._put_together, "=", "<>", "<", ">", "<=", ">=")

    def _put_together(self) -> Any:
        return self._joined(self._added, "&")

    def _added(self) -> Any:
        return self._joined(self._multiplied, "+", "-")

    def _multiplied(self) -> Any:
        return self._joined(self._raised, "*", "/")

    def _raised(self) -> Any:
        return self._joined(self._signed, "^")

    def _signed(self) -> Any:
        # In Excel a sign before a number goes first: -2^2 is 4.
        if sign := self._is("-", "+"):
            return _Before(sign, self._signed())
        what = self._single()
        while self._is("%"):
            what = _Percent(what)
        return what

    def _single(self) -> Any:
        kind, said = self._next()
        if kind == "number":
            if math.isinf(float(said)):
                raise NoFormula("it comes to the error #NUM!")
            return _Fixed(float(said))
        if kind == "truth":
            return _Fixed(said == "TRUE")
        if kind == "words":
            words = said[1:-1].replace('""', '"')
            if len(words) > _LONGEST_WORDS:
                raise NoFormula(f"words in it have {_LONGEST_WORDS} characters at most")
            return _Fixed(words)
        if kind == "cells":
            return self._cells(said)
        if kind == "sign" and said != "(":
            raise NoFormula(f"something is missing before {said}")
        self._depth += 1
        if self._depth > _DEEPEST:
            raise NoFormula("there is too much within each other in it")
        what = self._call(said) if kind == "function" else self._compared()
        if kind == "sign" and not self._is(")"):
            raise NoFormula("a bracket is not closed")
        self._depth -= 1
        return what

    def _cells(self, said: str) -> _Cells:
        sheet, named, cells = said.rpartition("!")
        if sheet.startswith("'"):
            sheet = sheet[1:-1].replace("''", "'")
        there = self._sheets.get(sheet.casefold()) if named else self._sheet
        if there is None:
            raise NoFormula(f"there is no sheet named {sheet[:40]} with a table in this file")
        corners = [
            (column_index_from_string(letters), int(row))
            for letters, row in re.findall("([A-Z]+)([0-9]+)", cells.replace("$", ""))
        ]
        columns, rows = zip(*corners, strict=True)
        return _Cells((there, min(columns), min(rows), max(columns), max(rows)))

    def _call(self, name: str) -> _Call:
        if name not in _TAKES:
            raise NoFormula(
                f"the function {name[:40]} is not to be had here, only {', '.join(sorted(_TAKES))}"
            )
        given: list[Any] = []
        if not self._is(")"):
            while True:
                given.append(self._compared())
                if self._is(")"):
                    break
                if not self._is(","):
                    if self._place >= len(self._tokens):
                        raise NoFormula("a bracket is not closed")
                    said = self._tokens[self._place][1][:30]
                    raise NoFormula(f"something has to join {said} to what is before it")
        needs, may, again = _TAKES[name]
        kinds = needs + may
        while again and len(kinds) < len(given):
            kinds += again
        fits = len(needs) <= len(given) <= len(kinds)
        if not fits or (again and len(given) not in (len(needs), len(kinds))):
            raise NoFormula(f"{name} does not go with {len(given)} arguments")
        if len(given) > _MOST_GIVEN:
            raise NoFormula(
                f"{name} takes {_MOST_GIVEN} arguments at most: give it a block of cells"
            )
        for kind, one in zip(kinds, given, strict=False):
            if kind == "v" or (kind == "a" and not isinstance(one, _Cells)):
                _one_value(one)
            if kind == "b" and not isinstance(one, _Cells):
                raise NoFormula(f"{name} takes cells there, and nothing that is worked out")
        return _Call(name, tuple(given))


def _one_value(part: Any) -> None:
    """Whether or not that part is ever worked out, Excel has to make one value of it."""
    if isinstance(part, _Cells) and not part.single:
        raise NoFormula("a block of cells stands where there has to be one value")
    if isinstance(part, _Joined):
        _one_value(part.left)
        _one_value(part.right)
    elif isinstance(part, _Before | _Percent):
        _one_value(part.what)


def _blocks(part: Any) -> Iterator[Block]:
    if isinstance(part, _Cells):
        yield part.block
    elif isinstance(part, _Call):
        for one in part.given:
            yield from _blocks(one)
    elif isinstance(part, _Joined):
        yield from _blocks(part.left)
        yield from _blocks(part.right)
    elif isinstance(part, _Before | _Percent):
        yield from _blocks(part.what)


def _is_number(one: Any) -> TypeIs[float]:
    return isinstance(one, int | float) and not isinstance(one, bool)


def _wrong() -> NoReturn:
    raise _Error("#VALUE!")


def _as_number(words: str) -> float | None:
    """What Excel takes words for that look like a number, or like a day."""
    words = words.strip(" ")
    if _NUMBER.fullmatch(words):
        number = float(words.rstrip("%").replace(",", ""))
        return number / 100 if words.endswith("%") else number
    if found := _DAY.fullmatch(words):
        try:
            day = date(int(found[1]), int(found[2]), int(found[3]))
        except ValueError:
            return None
        return days(day) if day.year >= 1900 else None
    return None


def _number(one: Value) -> float:
    found = _as_number(one) if isinstance(one, str) else float(one or 0)
    if found is None:
        _wrong()
    if not math.isfinite(found):
        raise _Error("#NUM!")
    return found


def _same_size(words: str) -> str:
    if len(words) > _LONGEST_RESULT:
        _wrong()
    return words


def as_words(one: Value) -> str:
    if one is None:
        return ""
    if isinstance(one, bool):
        return "TRUE" if one else "FALSE"
    return one if isinstance(one, str) else f"{one + 0.0:.15g}".upper()


def _truth(one: Value) -> bool:
    if isinstance(one, str):
        if one.upper() in ("TRUE", "FALSE"):
            return one.upper() == "TRUE"
        _wrong()
    return bool(one)


def _seen(number: float) -> float:
    """With as many figures as Excel compares: 0.1 + 0.2 is 0.3."""
    return float(f"{number:.15g}")


def _order(one: Value, other: Value) -> int:
    """-1, 0 or 1: numbers come before words, and words before TRUE and FALSE."""

    def ranked(value: Value, beside: Value) -> tuple[int, Any]:
        if value is None:
            value = "" if isinstance(beside, str) else False if isinstance(beside, bool) else 0.0
        if isinstance(value, bool):
            return 2, value
        return (1, value.casefold()) if isinstance(value, str) else (0, _seen(value))

    left, right = ranked(one, other), ranked(other, one)
    return (left > right) - (left < right)


_COMPARED: dict[str, Callable[[int], bool]] = {
    "=": lambda order: order == 0,
    "<>": lambda order: order != 0,
    "<": lambda order: order < 0,
    ">": lambda order: order > 0,
    "<=": lambda order: order <= 0,
    ">=": lambda order: order >= 0,
}


def _join(sign: str, left: Value, right: Value) -> Value:
    if sign in _COMPARED:
        return _COMPARED[sign](_order(left, right))
    if sign == "&":
        return _same_size(as_words(left) + as_words(right))
    one, other = _number(left), _number(right)
    try:
        if sign in "+-":
            total = _number(one + other if sign == "+" else one - other)
            # What is left where nothing ought to be: 0.1 + 0.2 - 0.3 is 0.
            return total if abs(total) > abs(one) * 1e-15 else 0.0
        if sign == "*":
            return _number(one * other)
        if sign == "/":
            return _number(one / other)
        if one == 0 and other == 0:
            raise _Error("#NUM!")
        raised = one**other
    except ZeroDivisionError:
        raise _Error("#DIV/0!") from None
    except OverflowError:
        raise _Error("#NUM!") from None
    if isinstance(raised, complex):
        raise _Error("#NUM!")
    return _number(raised)


def _like(wanted: str) -> Callable[[str], bool]:
    """A star stands for any words, a question mark for one sign, ~ before one for itself."""
    signs = {"?": ".", "~*": "[*]", "~?": "[?]", "~~": "~"}
    pieces = [""]
    for one in re.split("(~[*?~]|[*?])", wanted):
        if one == "*":
            pieces.append("")
        else:
            pieces[-1] += signs.get(one) or re.escape(one)
    first, *others = pieces
    if others:
        # Each piece at the first place where it goes: so nothing is ever tried twice.
        last = others.pop()
        first += "".join(f"(?>.*?{one})" for one in others if one) + f".*{last}"
    pattern = re.compile(first, re.IGNORECASE | re.DOTALL)
    return lambda one: pattern.fullmatch(one) is not None


def _meets(wanted: Value) -> Callable[[Value], bool]:
    """The test that COUNTIF and its like make of what they are told: ">3", "가*", 5."""
    sign, found = "=", None
    if isinstance(wanted, str):
        found = re.match("<>|<=|>=|=|<|>", wanted)
        if found:
            sign, wanted = found[0], wanted[found.end() :]
        if wanted.upper() in ("TRUE", "FALSE"):
            wanted = wanted.upper() == "TRUE"
        else:
            number = _as_number(wanted)
            wanted = wanted if number is None else number
    wanted = 0.0 if wanted is None else wanted
    compare, equal = _COMPARED[sign], sign in ("=", "<>")
    if isinstance(wanted, str) and equal:
        said, like = wanted, _like(wanted)
        # Told nothing at all it is every cell that shows nothing; "=" is those that are empty.
        empty = (None,) if found else (None, "")
        return lambda one: (
            (one in empty if said == "" else isinstance(one, str) and like(one)) == (sign == "=")
        )

    def test(one: Value) -> bool:
        if equal and _is_number(wanted) and isinstance(one, str):
            number = _as_number(one)  # 5 is found as well where it stands as words
            one = one if number is None else number
        same_kind = type(one) is type(wanted) or (_is_number(one) and _is_number(wanted))
        return compare(_order(one, wanted)) if same_kind else sign == "<>"

    return test


def days(one: date) -> float:
    """A date as the number that Excel has for it."""
    return float((one - _BEGINNING).days)


def _date(number: Value) -> date:
    count = int(_number(number))
    if not 61 <= count < 2_958_466:  # before that Excel counts a day that never was
        raise _Error("#NUM!")
    return _BEGINNING + timedelta(days=count)


def _month(begin: Value, more: Value, *, end: bool) -> float:
    one = _date(begin)
    months = one.year * 12 + one.month - 1 + int(_number(more))
    first = date(months // 12, months % 12 + 1, 1)
    last = (date(first.year + first.month // 12, first.month % 12 + 1, 1) - timedelta(days=1)).day
    return days(first.replace(day=last if end else min(one.day, last)))


def _rounded(one: Value, places: Value, how: str) -> float:
    number, count = _number(one), int(_number(places))
    scale = 10.0**count
    # As it is written, and not as it is kept: 1.005 is rounded to 1.01.
    scaled = float(f"{abs(number) * scale:.15g}")
    whole = {"ROUND": math.floor(scaled + 0.5), "ROUNDUP": math.ceil(scaled)}.get(
        how, math.floor(scaled)
    )
    return math.copysign(float(f"{whole / scale:.15g}"), number) if whole else 0.0


class Sheets:
    """The tables of a file: their values, and what their formulas come to."""

    def __init__(self, tables: Mapping[str, list[list[Any]]]) -> None:
        """Of every sheet the rows from the first on, each cell a value, or a Text."""
        self._rows = {name: [list(row) for row in rows] for name, rows in tables.items()}
        self._names = {name.casefold(): name for name in tables}
        self._read: dict[Cell, Any] = {}
        self._looked_at = 0
        self._kept: dict[Block, list[Value]] = {}

    def add(self, at: Cell, text: str) -> None:
        """Take a formula on. Raises NoFormula."""
        whole = _Reader(text, at[0], self._names).read()
        for _, left, top, right, bottom in _blocks(whole):
            self._look_at((right - left + 1) * (bottom - top + 1))
        for sheet, _, _, right, bottom in _blocks(whole):
            rows = self._rows[sheet]
            if bottom > len(rows) or right > len(rows[0]):
                last = f"{get_column_letter(len(rows[0]))}{len(rows)}"
                raise NoFormula(
                    f"{get_column_letter(right)}{bottom} is outside of the table, which ends"
                    f" at {last}"
                )
        self._read[at] = whole

    def _look_at(self, cells: int) -> None:
        self._looked_at += cells
        if self._looked_at > _MOST_LOOKED_AT:
            raise NoFormula("the formulas up to here look at too many cells: write results")

    def work_out(self) -> dict[Cell, Value]:
        """What every formula comes to. Raises NoFormula, which begins with the cell."""
        results: dict[Cell, Value] = {}
        for at in self._in_order():
            try:
                result = self._value(self._read[at])
            except _Error as error:
                raise NoFormula(f"{named(at)}: it comes to the error {error}") from None
            except NoFormula as error:
                raise NoFormula(f"{named(at)}: {error}") from None
            if result is None:
                result = 0.0  # as an empty cell is shown that a formula looks at
            results[at] = result
            self._rows[at[0]][at[2] - 1][at[1] - 1] = result
        return results

    def _in_order(self) -> list[Cell]:
        """Every formula after those whose results it needs."""
        by_column: dict[tuple[str, int], list[int]] = {}
        for sheet, column, row in self._read:
            by_column.setdefault((sheet, column), []).append(row)

        def needs(at: Cell) -> Iterator[Cell]:
            for sheet, left, top, right, bottom in _blocks(self._read[at]):
                for column in range(left, right + 1):
                    rows = by_column.get((sheet, column), [])
                    if bottom - top < len(rows):
                        rows = [
                            row
                            for row in range(top, bottom + 1)
                            if (sheet, column, row) in self._read
                        ]
                    yield from ((sheet, column, row) for row in rows if top <= row <= bottom)

        done: dict[Cell, None] = {}
        for start in self._read:
            path = [] if start in done else [(start, needs(start))]
            on_the_way = {start}
            while path:
                here, others = path[-1]
                following = next((one for one in others if one not in done), None)
                if following is None:
                    done[here] = None
                    on_the_way.discard(here)
                    path.pop()
                elif following in on_the_way:
                    raise NoFormula(
                        f"{named(following)}: it needs its own result: leave its own cell out"
                    )
                else:
                    on_the_way.add(following)
                    path.append((following, needs(following)))
        return list(done)

    def _all(self, block: Block) -> list[Value]:
        """The values of a block, row after row."""
        if block not in self._kept:
            sheet, left, top, right, bottom = block
            rows = self._rows[sheet][top - 1 : bottom]
            self._kept[block] = [one for row in rows for one in row[left - 1 : right]]
        return self._kept[block]

    def _value(self, part: Any) -> Value:
        if isinstance(part, _Fixed):
            return part.value
        if isinstance(part, _Cells):
            sheet, column, row, _, _ = part.block
            return _known(self._rows[sheet][row - 1][column - 1])
        if isinstance(part, _Joined):
            return _join(part.sign, self._value(part.left), self._value(part.right))
        if isinstance(part, _Before):
            value = self._value(part.what)
            return 0.0 - _number(value) if part.sign == "-" else value
        if isinstance(part, _Percent):
            return _number(self._value(part.what)) / 100
        try:
            return self._call(part.name, part.given)
        except NoFormula:
            raise
        except ArithmeticError, ValueError:  # beyond what a number or a date can be
            raise _Error("#NUM!") from None

    def _numbers(self, given: tuple[Any, ...]) -> list[float]:
        """The numbers among what is given: of cells those that are numbers, and every value
        that is given by itself."""
        found: list[float] = []
        for one in given:
            if isinstance(one, _Cells):
                found += [
                    float(value) for value in map(_known, self._all(one.block)) if _is_number(value)
                ]
            else:
                found.append(_number(self._value(one)))
        return found

    def _how_many(self, one: Any) -> int:
        if isinstance(one, _Cells):
            return len(self._numbers((one,)))
        value = self._value(one)
        return int(
            value is not None and (not isinstance(value, str) or _as_number(value) is not None)
        )

    def _each(self, part: Any) -> tuple[tuple[int, int], list[Value]]:
        """What is worked out cell by cell: its columns and rows, and the values."""
        if isinstance(part, _Cells):
            _, left, top, right, bottom = part.block
            return (right - left + 1, bottom - top + 1), list(map(_known, self._all(part.block)))
        if isinstance(part, _Joined):
            size, ones = self._each(part.left)
            other, others = self._each(part.right)
            if size != other and (1, 1) not in (size, other):
                raise NoFormula("blocks of cells of different sizes are worked out together")
            count = max(len(ones), len(others))
            pairs = zip(ones * (count // len(ones)), others * (count // len(others)), strict=True)
            larger = size if len(ones) == count else other
            return larger, [_join(part.sign, *pair) for pair in pairs]
        if isinstance(part, _Before):
            size, values = self._each(part.what)
            return size, [-_number(one) for one in values] if part.sign == "-" else values
        if isinstance(part, _Percent):
            size, values = self._each(part.what)
            return size, [_number(one) / 100 for one in values]
        return (1, 1), [self._value(part)]

    def _chosen(self, pairs: tuple[Any, ...], like: _Cells) -> list[int]:
        """Which cells of the blocks meet what is wanted of them, by their places."""
        count = len(self._all(like.block))
        places = list(range(count))
        for cells, wanted in zip(pairs[::2], pairs[1::2], strict=True):
            values = self._all(cells.block)
            if _size(cells) != _size(like):
                raise NoFormula("its blocks of cells are of different sizes")
            what = self._value(wanted)
            if isinstance(what, str) and "*" in what:
                # Words are gone through sign by sign for that: twenty are about one cell.
                self._look_at(sum(len(one) for one in values if isinstance(one, str)) // 20)
            test = _meets(what)
            places = [place for place in places if test(_known(values[place]))]
        return places

    def _picked(self, cells: _Cells, places: list[int]) -> list[float]:
        values = [_known(self._all(cells.block)[place]) for place in places]
        return [float(one) for one in values if _is_number(one)]

    def _call(self, name: str, given: tuple[Any, ...]) -> Value:
        if name == "IF":
            if _truth(self._value(given[0])):
                return self._value(given[1])
            return self._value(given[2]) if len(given) > 2 else False
        if name in ("IFERROR", "ISERROR"):
            try:
                value = self._value(given[0])
            except _Error:
                return True if name == "ISERROR" else self._value(given[1])
            return False if name == "ISERROR" else value
        if name in _OF_NUMBERS:
            return _OF_NUMBERS[name](self._numbers(given))
        if name in ("AND", "OR"):
            truths = []
            for one in given:
                if isinstance(one, _Cells):
                    values = map(_known, self._all(one.block))
                    truths += [bool(v) for v in values if v is not None and not isinstance(v, str)]
                else:
                    truths.append(_truth(self._value(one)))
            if not truths:
                _wrong()
            return all(truths) if name == "AND" else any(truths)
        if name == "COUNT":  # words are not counted, and are no error either
            return float(sum(self._how_many(one) for one in given))
        if name == "COUNTA":
            several = [
                self._all(one.block) if isinstance(one, _Cells) else [self._value(one)]
                for one in given
            ]
            return float(sum(one is not None for values in several for one in values))
        if name == "COUNTBLANK":
            return float(sum(one in (None, "") for one in self._all(given[0].block)))
        if name in ("COUNTIF", "COUNTIFS"):
            return float(len(self._chosen(given, given[0])))
        if name in ("SUMIF", "AVERAGEIF", "SUMIFS", "AVERAGEIFS"):
            if name.endswith("S"):
                of, pairs = given[0], given[1:]
            else:
                of, pairs = (given[2] if len(given) > 2 else given[0]), given[:2]
            numbers = self._picked(of, self._chosen(pairs, of))
            return math.fsum(numbers) if name.startswith("SUM") else _mean(numbers)
        if name == "SUMPRODUCT":
            parts = [self._each(one) for one in given]
            if len({size for size, _ in parts}) > 1:
                raise NoFormula("its blocks of cells are of different sizes")
            return math.fsum(
                math.prod(one if _is_number(one) else 0.0 for one in row)
                for row in zip(*(values for _, values in parts), strict=True)
            )
        if name in ("LARGE", "SMALL"):
            numbers = sorted(self._numbers(given[:1]), reverse=name == "LARGE")
            place = math.ceil(_number(self._value(given[1])))
            if not 1 <= place <= len(numbers):
                raise _Error("#NUM!")
            return numbers[place - 1]
        if name == "RANK":
            number, numbers = _number(self._value(given[0])), self._numbers(given[1:2])
            if number not in numbers:
                raise _Error("#N/A")
            upward = len(given) > 2 and _number(self._value(given[2])) != 0
            return float(1 + sum(one < number if upward else one > number for one in numbers))
        if name in ("MATCH", "VLOOKUP", "INDEX"):
            return self._look_up(name, given)
        return _SIMPLE[name](*(self._value(one) for one in given))

    def _found_in(self, cells: _Cells) -> tuple[tuple[int, int], list[Value]]:
        """The columns, rows and values of a block where they are looked up, and not reckoned
        with: a number that stands there as words is words."""
        wide, high = _size(cells)
        there = self._all(cells.block)
        return (wide + 1, high + 1), [o.shown if isinstance(o, Unusable) else o for o in there]

    def _look_up(self, name: str, given: tuple[Any, ...]) -> Value:
        if name == "INDEX":
            (wide, high), values = self._found_in(given[0])
            numbers = [int(_number(self._value(one))) for one in given[1:]]
            if len(numbers) == 1:
                if 1 not in (wide, high):
                    raise NoFormula("INDEX needs a row and a column for a block like that")
                numbers = [1, numbers[0]] if high == 1 else [numbers[0], 1]
            row, column = numbers
            if not (1 <= row <= high and 1 <= column <= wide):
                raise _Error("#REF!")
            return values[(row - 1) * wide + column - 1]
        wanted = self._value(given[0])
        (wide, high), values = self._found_in(given[1])
        if name == "MATCH" and 1 not in (wide, high):
            raise _Error("#N/A")
        last = given[2:] if name == "MATCH" else given[3:]
        kind = _number(self._value(last[0])) if last else 1.0
        first = values if name == "MATCH" else values[::wide]
        words = isinstance(wanted, str)
        alike = [
            place
            for place, one in enumerate(first)
            if one is not None and isinstance(one, str) == words
        ]
        if kind == 0:
            test = _like(wanted) if isinstance(wanted, str) else None
            found = [
                place
                for place in alike
                if (test(str(first[place])) if test else _order(first[place], wanted) == 0)
            ][:1]
        else:  # the last that is not beyond it, in a list that is in order
            steps = [_order(first[one], first[other]) for one, other in pairwise(alike)]
            if any(one > 0 if kind > 0 else one < 0 for one in steps):
                raise NoFormula(f"{name} needs 0 as its last argument: its list is not in order")
            orders = ((place, _order(first[place], wanted)) for place in alike)
            found = [place for place, one in orders if (one <= 0 if kind > 0 else one >= 0)][-1:]
        if not found:
            raise _Error("#N/A")
        if name == "MATCH":
            return float(found[0] + 1)
        column = int(_number(self._value(given[2])))
        if not 1 <= column <= wide:
            raise _Error("#REF!")
        return values[found[0] * wide + column - 1]


@dataclass(frozen=True)
class Unusable:
    """A cell that stands in the file as words although it is a number: nothing may be worked
    out with it, or it would be left out without a word."""

    shown: str


def _known(one: Any) -> Value:
    if isinstance(one, Unusable):
        raise NoFormula(
            f"{one.shown} has too many figures for Excel to work with: leave its cell out"
        )
    value: Value = one
    return value


def _size(cells: _Cells) -> tuple[int, int]:
    _, left, top, right, bottom = cells.block
    return right - left, bottom - top


def _mean(numbers: list[float]) -> float:
    if not numbers:
        raise _Error("#DIV/0!")
    return math.fsum(numbers) / len(numbers)


def _spread(numbers: list[float]) -> float:
    if len(numbers) < 2:
        raise _Error("#DIV/0!")
    mean = _mean(numbers)
    return math.sqrt(math.fsum((one - mean) ** 2 for one in numbers) / (len(numbers) - 1))


def _middle(numbers: list[float]) -> float:
    if not numbers:
        raise _Error("#NUM!")
    there, half = sorted(numbers), len(numbers) // 2
    return there[half] if len(there) % 2 else (there[half - 1] + there[half]) / 2


def _remainder(one: Value, other: Value) -> float:
    if _number(other) == 0:
        raise _Error("#DIV/0!")
    return _number(one) % _number(other)


def _root(one: Value) -> float:
    if _number(one) < 0:
        raise _Error("#NUM!")
    return math.sqrt(_number(one))


def _part(words: Value, begin: int, count: Value) -> str:
    if begin < 0 or _number(count) < 0:
        _wrong()
    return as_words(words)[begin : begin + int(_number(count))]


def _replaced(words: Value, old: Value, new: Value) -> str:
    said, before, after = as_words(words), as_words(old), as_words(new)
    if not before:
        return said
    if len(said) + said.count(before) * (len(after) - len(before)) > _LONGEST_RESULT:
        _wrong()
    return said.replace(before, after)


def _day(year: Value, month: Value, day: Value) -> float:
    months = int(_number(year)) * 12 + int(_number(month)) - 1
    if not 1900 * 12 <= months < 10_000 * 12:
        raise _Error("#NUM!")
    found = days(date(months // 12, months % 12 + 1, 1)) + int(_number(day)) - 1
    _date(found)
    return found


_OF_NUMBERS: dict[str, Callable[[list[float]], float]] = {
    "SUM": math.fsum,
    "AVERAGE": _mean,
    "MIN": lambda numbers: min(numbers, default=0.0),
    "MAX": lambda numbers: max(numbers, default=0.0),
    "PRODUCT": lambda numbers: _number(math.prod(numbers)) if numbers else 0.0,
    "MEDIAN": _middle,
    "STDEV": _spread,
}
_SIMPLE: dict[str, Callable[..., Value]] = {
    "ABS": lambda one: abs(_number(one)),
    "INT": lambda one: float(math.floor(_number(one))),
    "SQRT": _root,
    "NOT": lambda one: not _truth(one),
    "LEN": lambda one: float(len(as_words(one).encode("utf-16-le")) // 2),
    "TRIM": lambda one: re.sub(" +", " ", as_words(one)).strip(" "),
    "UPPER": lambda one: as_words(one).upper(),
    "LOWER": lambda one: as_words(one).lower(),
    "VALUE": _number,
    "YEAR": lambda one: float(_date(one).year),
    "MONTH": lambda one: float(_date(one).month),
    "DAY": lambda one: float(_date(one).day),
    "ISBLANK": lambda one: one is None,
    "ISNUMBER": lambda one: isinstance(one, int | float) and not isinstance(one, bool),
    "ISTEXT": lambda one: isinstance(one, str),
    "ROUND": lambda one, places: _rounded(one, places, "ROUND"),
    "ROUNDUP": lambda one, places: _rounded(one, places, "ROUNDUP"),
    "ROUNDDOWN": lambda one, places: _rounded(one, places, "ROUNDDOWN"),
    "MOD": _remainder,
    "POWER": lambda one, other: _join("^", one, other),
    "EDATE": lambda one, more: _month(one, more, end=False),
    "EOMONTH": lambda one, more: _month(one, more, end=True),
    "LEFT": lambda words, count=1.0: _part(words, 0, count),
    "RIGHT": lambda words, count=1.0: _part(
        words, max(0, len(as_words(words)) - int(_number(count))), count
    ),
    "MID": lambda words, begin, count: _part(words, int(_number(begin)) - 1, count),
    "CONCATENATE": lambda *words: _same_size("".join(map(as_words, words))),
    "SUBSTITUTE": _replaced,
    "DATE": _day,
    "TODAY": lambda: days(datetime.now(UTC).astimezone().date()),
}


def named(at: Cell) -> str:
    return f"{get_column_letter(at[1])}{at[2]} of {at[0]}"

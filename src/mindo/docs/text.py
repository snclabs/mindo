"""The files that are nothing but text."""

import csv
import html
import io
import re
import unicodedata
from collections.abc import Iterator
from html.parser import HTMLParser
from typing import Any

from markdown_it import MarkdownIt

from mindo.docs.check import Seen
from mindo.docs.spec import Broken, Document, Table, shown

_LINE = chr(10)
_BACKSLASH = chr(92)
_MARKS = _BACKSLASH + "`*_[]<>|#~&$@"
_NUMBERED = re.compile(f"([0-9]+)([.)])(?=[ {chr(9)}]|$)")
# A program that opens the file as a table would run a cell that begins with one of these.
_RUNS = ("=", "+", "-", "@")
_STYLE = (
    "body{font-family:sans-serif;max-width:50rem;margin:2rem auto;padding:0 1rem;line-height:1.6}"
    "h1,h2,p,li,th,td{white-space:pre-wrap}table{border-collapse:collapse}"
    "th,td{border:1px solid #999;padding:.3rem .6rem;text-align:left}"
)


def _decoded(content: bytes) -> str:
    return content.decode("utf-8-sig")


def _rows(table: Table) -> list[list[Any]]:
    return [list(table.columns), *table.rows]


# Plain text


def make_txt(document: Document) -> bytes:
    parts = [document.title] if document.title else []
    for section in document.sections:
        parts += [section.heading] if section.heading else []
        parts += section.paragraphs
        if section.bullets:
            parts.append(_LINE.join(f"- {one}" for one in section.bullets))
        if section.table is not None:
            rows = _rows(section.table)
            parts.append(
                _LINE.join(chr(9).join(" ".join(shown(one).split()) for one in row) for row in rows)
            )
    return ((_LINE * 2).join(parts) + _LINE).encode()


def open_txt(content: bytes) -> Seen:
    text = _decoded(content)
    return Seen(1 if text.strip() else 0, text)


# Markdown


def _words_md(text: str) -> str:
    """Words in which nothing is taken for a mark of Markdown. An address is words too: where
    it ends nobody can tell for certain, and a link that leads elsewhere is worse than none."""
    kept = "".join(_BACKSLASH + char if char in _MARKS else char for char in text)
    return kept.replace("www.", f"www{_BACKSLASH}.").replace("://", f"{_BACKSLASH}://")


def _marked(text: str) -> str:
    """Text as Markdown that is shown as it is."""
    lines = []
    for line in text.split(_LINE):
        start = line.strip()
        # Spaces of the common kind would be dropped, or make code of the line.
        gap = len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip())
        first = chr(0xA0) * gap if start else ""
        number = _NUMBERED.match(start)
        if start[:1] in ("-", "+", "=", ":"):
            first, start = first + _BACKSLASH + start[0], start[1:]
        elif number:
            first, start = f"{first}{number[1]}{_BACKSLASH}{number[2]}", start[number.end() :]
        lines.append(first + _words_md(start))
    return _LINE.join(lines)


def _cell_md(cell: Any) -> str:
    return _marked(shown(cell)).replace(_LINE, "<br>")


def _table_md(table: Table) -> str:
    head, *rest = [[_cell_md(one) for one in row] for row in _rows(table)]
    rows = [head, ["---"] * len(head), *rest]
    return _LINE.join(f"| {' | '.join(row)} |" for row in rows)


def make_md(document: Document) -> bytes:
    parts = [f"# {_marked(document.title)}"] if document.title else []
    for section in document.sections:
        parts += [f"## {_marked(section.heading)}"] if section.heading else []
        # Two spaces at the end of a line keep the break.
        parts += [_marked(one).replace(_LINE, "  " + _LINE) for one in section.paragraphs]
        if section.bullets:
            parts.append(
                _LINE.join(
                    f"- {_marked(one).replace(_LINE, '  ' + _LINE + '  ')}"
                    for one in section.bullets
                )
            )
        if section.table is not None:
            parts.append(_table_md(section.table))
    return ((_LINE * 2).join(parts) + _LINE).encode()


def open_md(content: bytes) -> Seen:
    """It is opened as a program that shows Markdown does, and not by the marks made here."""
    text = _decoded(content)
    shows = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])
    body = _Body()
    body.inside = True
    body.feed(shows.render(text))
    body.close()
    return Seen(1 if text.strip() else 0, _LINE.join(body.said))


# HTML


def _blocks(document: Document) -> Iterator[str]:
    def words(text: str) -> str:
        return html.escape(text).replace(_LINE, "<br>")

    if document.title:
        yield f"<h1>{words(document.title)}</h1>"
    for section in document.sections:
        if section.heading:
            yield f"<h2>{words(section.heading)}</h2>"
        for one in section.paragraphs:
            yield f"<p>{words(one)}</p>"
        if section.bullets:
            yield "<ul>" + "".join(f"<li>{words(one)}</li>" for one in section.bullets) + "</ul>"
        if section.table is not None:
            head = "".join(f"<th>{words(one)}</th>" for one in section.table.columns)
            yield f"<table><thead><tr>{head}</tr></thead><tbody>"
            for row in section.table.rows:
                yield f"<tr>{''.join(f'<td>{words(shown(one))}</td>' for one in row)}</tr>"
            yield "</tbody></table>"


def make_html(document: Document) -> bytes:
    head = (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(document.title)}</title><style>{_STYLE}</style></head><body>"
    )
    return _LINE.join([head, *_blocks(document), "</body></html>", ""]).encode()


class _Body(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.inside = self.ended = False
        self.said: list[str] = []

    def handle_starttag(self, tag: str, attrs: object) -> None:
        self.inside = self.inside or tag == "body"

    def handle_endtag(self, tag: str) -> None:
        self.ended = self.ended or tag == "html"

    def handle_data(self, data: str) -> None:
        if self.inside:
            self.said.append(data)


def open_html(content: bytes) -> Seen:
    body = _Body()
    body.feed(_decoded(content))
    body.close()
    if not body.ended:
        raise ValueError("it breaks off before its end")
    text = _LINE.join(body.said)
    return Seen(1 if text.strip() else 0, text)


# CSV


def _one_table(document: Document) -> Table:
    tables = [one.table for one in document.sections if one.table is not None]
    others = any(one.heading or one.paragraphs or one.bullets for one in document.sections)
    if len(tables) != 1 or others or document.title:
        raise Broken("a csv file is one table: one section with a table, and nothing else")
    return tables[0]


def _runs(cell: str) -> bool:
    """Whether a program may take the words for something to be worked out."""
    seen = "".join(char for char in cell if unicodedata.category(char) != "Cf")
    said = unicodedata.normalize("NFKC", seen).strip()
    return said.startswith(_RUNS) and said != "-"  # which stands for nothing in many a table


def make_csv(document: Document) -> bytes:
    table = _one_table(document)
    out = io.StringIO()
    writer = csv.writer(out)
    for row in _rows(table):
        writer.writerow(
            f"'{one}" if isinstance(one, str) and _runs(one) else shown(one) for one in row
        )
    # With the mark in front, a table program reads Korean as what it is.
    return out.getvalue().encode("utf-8-sig")


def open_csv(content: bytes) -> Seen:
    rows = list(csv.reader(io.StringIO(_decoded(content), newline=""), strict=True))
    if len({len(row) for row in rows}) > 1:
        raise ValueError("its rows are not of the same length")
    return Seen(1 if rows else 0, _LINE.join(one for row in rows for one in row))

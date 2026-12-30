"""Reading the configuration file as strict YAML.

Whatever the file holds, reading it ends in a document or in ConfigError. No error
from the YAML library travels with that ConfigError and no message quotes the
file, because a line that fails to parse is often a secret written by mistake.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mindo.config.problems import ConfigError, Problem

BYTE_ORDER_MARK = b"\xef\xbb\xbf"
LARGEST_FILE_BYTES = 1_000_000
# The hints below read the text line by line; a longer line is left out of them.
_LONGEST_LINE_FOR_HINTS = 2000

# Where a secret goes, as the keys leading to it. "*" stands for any key.
_SECRET_PATHS = (
    ("database_url",),
    ("emergency_webhook",),
    ("llm", "token"),
    ("mcp_servers", "token"),
    ("mcp_servers", "env", "*"),
    ("apis", "auth", "token"),
    ("apis", "auth", "value"),
    ("apis", "auth", "password"),
    ("messengers", "bot_token"),
    ("messengers", "app_token"),
    ("resources", "token"),
    ("executors", "token"),
)
_SETTING = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_REFERENCE_AS_WRITTEN = re.compile(r"""(["']?)\$\{[A-Za-z_][A-Za-z0-9_]*\}\1\s*(?:#.*)?""")


@dataclass
class Document:
    """What the file holds, and for every mapping in it where each key is written."""

    data: dict[str, Any]
    # id(mapping) -> (written inside {...}?, key -> (line, column))
    key_marks: dict[int, tuple[bool, dict[str, tuple[int, int]]]] = field(default_factory=dict)

    def place_of(self, mapping: Any, key: str) -> str | None:
        """ "line 12", or "line 3, column 40" for a key inside {...}; None when not known."""
        braced, marks = self.key_marks.get(id(mapping), (False, {}))
        mark = marks.get(key)
        if mark is None:
            return None
        return f"line {mark[0]}, column {mark[1]}" if braced else f"line {mark[0]}"


class _Refused(Exception):
    """The file cannot be used. Carries the reason and, when known, the line."""

    def __init__(
        self,
        reason: str,
        line: int | None = None,
        syntax: bool = False,
        bracket_line: int | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.line = line
        self.syntax = syntax
        self.bracket_line = bracket_line


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader with fewer surprises.

    A plain value is a boolean only as true/false, a number only as plain decimal
    digits, and otherwise text: dates, yes/no and numbers with leading zeros stay
    as written. Anchors, aliases, repeated keys and keys that are not text are refused.
    """

    yaml_implicit_resolvers = {}  # noqa: RUF012 - replaced, not shared with SafeLoader

    def __init__(self, stream: str, setting_names: frozenset[str] = frozenset()) -> None:
        super().__init__(stream)
        self.setting_names = setting_names
        self.key_marks: dict[int, tuple[bool, dict[str, tuple[int, int]]]] = {}

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node:
        event = self.peek_event()  # type: ignore[no-untyped-call]
        line = event.start_mark.line + 1
        if isinstance(event, yaml.AliasEvent):
            raise _Refused("uses a YAML alias, which is not supported", line, syntax=True)
        if getattr(event, "anchor", None) is not None:
            raise _Refused("uses a YAML anchor, which is not supported", line, syntax=True)
        return super().compose_node(parent, index)

    def construct_object(self, node: yaml.Node, deep: bool = False) -> Any:
        if isinstance(node, yaml.ScalarNode) and node.tag not in self.yaml_constructors:
            # An unknown tag such as "!abc": keep what was written, as text.
            return f"{node.tag} {node.value}".strip()
        line = node.start_mark.line + 1
        try:
            value = super().construct_object(node, deep=deep)
        except _Refused, yaml.YAMLError:
            raise
        except Exception:
            raise _Refused("has a value that cannot be read", line) from None
        if isinstance(value, str) and any(
            0xD800 <= ord(character) <= 0xDFFF for character in value
        ):
            # A character written as two escapes arrives as its two halves.
            try:
                value = value.encode("utf-16", "surrogatepass").decode("utf-16")
            except UnicodeError:
                raise _Refused("has text that is not valid Unicode", line) from None
        return value

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[str] = set()
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=True)
            line = key_node.start_mark.line + 1
            if not isinstance(key, str):
                raise _Refused("has a key that is not plain text", line)
            if key in seen:
                # Named only when it is a setting: text after a comma in an unquoted value
                # ends up as a key too.
                named = f"the key {key}" if key in self.setting_names else "the same key"
                raise _Refused(f"has {named} twice", line)
            empty = isinstance(value_node, yaml.ScalarNode) and not value_node.value
            if node.flow_style and empty and value_node.style is None:
                raise _Refused(
                    "has an entry without a value inside {...}; "
                    "a value that contains a comma must be in quotes",
                    line,
                    syntax=True,
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _construct_map(loader: _StrictLoader, node: yaml.MappingNode) -> Any:
    data: dict[str, Any] = {}
    yield data
    data.update(loader.construct_mapping(node))
    marks = {
        key_node.value: (key_node.start_mark.line + 1, key_node.start_mark.column + 1)
        for key_node, _value_node in node.value
        if isinstance(key_node, yaml.ScalarNode)
    }
    loader.key_marks[id(data)] = (bool(node.flow_style), marks)


_StrictLoader.add_constructor("tag:yaml.org,2002:map", _construct_map)
_StrictLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$"), list("tf")
)
_StrictLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int", re.compile(r"^(?:0|-?[1-9][0-9]{0,17})$"), list("-0123456789")
)
_StrictLoader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"^-?(?:0|[1-9][0-9]{0,17})\.[0-9]{1,17}$"),
    list("-0123456789"),
)
_StrictLoader.add_implicit_resolver(
    "tag:yaml.org,2002:null", re.compile(r"^(?:null|~|)$"), ["n", "~", ""]
)

# ---------------------------------------------------------------------------------------
# Hints for a file that is not valid YAML. They read the text as written, line by line and
# with plain string operations (no pattern that could take long on an odd line), because
# YAML could not parse it. They add to the message; they never replace where YAML stopped.
# ---------------------------------------------------------------------------------------


def _split(line: str) -> tuple[int, str, str] | None:
    """(indent, key, what follows it) of a "key: value" line; the key is "" for "- {...}"."""
    if len(line) > _LONGEST_LINE_FOR_HINTS:
        return None
    body = line.lstrip(" ")
    indent = len(line) - len(body)
    while body.startswith("- "):
        rest = body[2:].lstrip(" ")
        indent += len(body) - len(rest)
        body = rest
    if body.startswith("{"):
        return indent, "", body
    colon = body.find(": ")
    if colon == -1:
        stripped = body.rstrip()
        if not stripped.endswith(":"):
            return None
        key, written = stripped[:-1], ""
    else:
        key, written = body[:colon], body[colon + 2 :]
    key = key.strip()
    if not key or key[0] in "#\"'[&*!|>%@`" or any(character in key for character in "{}[],"):
        return None
    return indent, key, written


def _braced_entries(written: str) -> list[tuple[str, str]]:
    """The "key: value" pairs written directly inside a one-line {...}."""
    pieces: list[str] = []
    piece: list[str] = []
    depth = 0
    quote = ""
    position = 0
    while position < len(written):
        character = written[position]
        if quote:
            piece.append(character)
            if character == quote:
                quote = ""
        elif character in "\"'":
            quote = character
            piece.append(character)
        elif written.startswith("${", position):
            end = written.find("}", position)
            end = len(written) - 1 if end == -1 else end
            piece.append(written[position : end + 1])
            position = end
        elif character in "{[":
            depth += 1
            if depth > 1:
                piece.append(character)
        elif character in "}]":
            depth -= 1
            if depth <= 0:
                break
            piece.append(character)
        elif character == "," and depth == 1:
            pieces.append("".join(piece))
            piece = []
        else:
            piece.append(character)
        position += 1
    pieces.append("".join(piece))
    entries = []
    for entry in pieces:
        key, colon, value = entry.partition(":")
        if colon and _SETTING.fullmatch(key.strip()):
            entries.append((key.strip(), value))
    return entries


def _is_secret_path(path: tuple[str, ...]) -> bool:
    return any(
        len(path) == len(known) and all(k in ("*", p) for k, p in zip(known, path, strict=True))
        for known in _SECRET_PATHS
    )


def _is_literal(written: str) -> bool:
    written = written.strip()
    if not written or written.startswith(("#", "|", ">")):
        # Nothing on this line, or text that starts on the next one: not known.
        return False
    if written[0] in "\"'":
        end = _closing_quote(written, written[0], 1)
    elif written.startswith("${"):
        end = written.find("}")
    else:
        return True
    if end == -1:
        return True
    # Inside {...} more may follow the value on its line: ", other: x}", "}" or a comment.
    # Anything else after a reference is text that was typed in.
    value, rest = written[: end + 1], written[end + 1 :]
    followed_by_text = rest.strip() != "" and not rest.startswith((",", "}", " #", "\t#"))
    return followed_by_text or not _REFERENCE_AS_WRITTEN.fullmatch(value)


def _closing_quote(text: str, quote: str, start: int = 0) -> int:
    """Where the quote opened earlier closes in `text`, from `start` on; -1 when it does not."""
    position = start
    while position < len(text):
        character = text[position]
        if quote == '"' and character == "\\":
            position += 2
            continue
        if character == quote:
            if quote == "'" and text[position + 1 : position + 2] == "'":
                position += 2  # '' inside single quotes is a quote character, not the end
                continue
            return position
        position += 1
    return -1


def _key_lines(lines: list[str]) -> Iterator[tuple[int, int, str, str]]:
    """Each "key: value" line as (number, indent, key, what follows), "" for "- {...}".

    Lines of a text that starts with | or > are that text, whatever they look like, and
    are left out.
    """
    text_indent: int | None = None
    for number, line in enumerate(lines, start=1):
        if text_indent is not None:
            if not line.strip() or len(line) - len(line.lstrip(" ")) > text_indent:
                continue
            text_indent = None
        parts = _split(line)
        if parts is None:
            continue
        indent, key, written = parts
        if written.lstrip().startswith(("|", ">")):
            text_indent = len(line) - len(line.lstrip(" "))
        yield number, indent, key, written


def _literal_secrets(lines: list[str]) -> list[tuple[int, str]]:
    """Lines that set a secret to something other than ${NAME}, each with its key.

    Follows indentation to know which keys lead to a line, so a setting that only
    shares its name with a secret (a tool called "token", say) is not taken for one.
    """
    found: list[tuple[int, str]] = []
    open_keys: list[tuple[int, str]] = []
    for number, indent, key, written in _key_lines(lines):
        while open_keys and open_keys[-1][0] >= indent:
            open_keys.pop()
        path = tuple(name for _indent, name in open_keys)
        if key:
            path = (*path, key)
            open_keys.append((indent, key))
            if _is_secret_path(path) and _is_literal(written):
                found.append((number, key))
        if key == "" or written.lstrip().startswith("{"):
            for inner_key, inner_written in _braced_entries(written):
                if _is_secret_path((*path, inner_key)) and _is_literal(inner_written):
                    found.append((number, inner_key))
    return found


def _open_quote(lines: list[str], stopped: int | None) -> int | None:
    """The first line, up to where reading stopped, whose value opens a quote and leaves it open.

    YAML carries such a quote on to the next quote character in the file, often many
    lines down, and reports the trouble there.
    """
    limit = len(lines) if stopped is None else min(stopped, len(lines))
    closed_through = 0
    for number, _indent, _key, written in _key_lines(lines):
        if number > limit:
            break
        written = written.strip()
        quote = written[:1]
        if number <= closed_through or quote not in ('"', "'"):
            continue
        if _closing_quote(written, quote, 1) != -1:
            continue
        # The quote is open at the end of this line. A quoted value may run over several
        # lines; it is a mistake when it closes on a "key: value" line.
        closing = number + 1
        while closing <= limit and _closing_quote(lines[closing - 1], quote) == -1:
            closing += 1
        if closing > limit or _is_key_line_closing(lines[closing - 1], quote):
            return number
        closed_through = closing
    return None


def _is_key_line_closing(line: str, quote: str) -> bool:
    """Whether the line a quote closes on is itself a "key: value" line.

    Either the line starts as one, or the closing quote is in fact the opening quote of
    that line's own quoted key ("a key": value).
    """
    after = line[_closing_quote(line, quote) + 1 :]
    return _split(line) is not None or ": " in after or after.rstrip().endswith(":")


def _bare_reference_in_braces(line: str) -> bool:
    """Whether a ${NAME} is written without quotes inside {...}, where YAML cannot read it."""
    if len(line) > _LONGEST_LINE_FOR_HINTS:
        return False
    depth = 0
    quote = ""
    for position, character in enumerate(line):
        if quote:
            quote = "" if character == quote else quote
        elif character in "\"'":
            quote = character
        elif line.startswith("${", position):
            if depth > 0:
                return True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth = max(depth - 1, 0)
    return False


def _describe(refused: _Refused, text: str) -> str:
    lines = text.splitlines()
    # Reading can stop one past the end of the file; point at a line that exists.
    line = min(refused.line, max(len(lines), 1)) if refused.line is not None else None
    message = refused.reason + (f" (line {line})" if line is not None else "")
    if not refused.syntax:
        return message
    bracket = refused.bracket_line
    # YAML's own idea of where the bracket is can be the line after it, or past the end.
    opens_there = (
        bracket is not None
        and line is not None
        and bracket < line
        and any(character in lines[bracket - 1] for character in "[{")
    )
    if not opens_there:
        bracket = None
    if bracket is not None:
        message += f"; the {{...}} or [...] it is in opens on line {bracket}"
    opened = _open_quote(lines, line)
    if opened is not None and opened != line:
        message += f"; a quote opened on line {opened} is not closed on that line"
    near = [n for n in (line, bracket) if n is not None and 1 <= n <= len(lines)]
    if any(_bare_reference_in_braces(lines[n - 1]) for n in near):
        message += "; inside {...} a ${NAME} reference must be written in quotes"
    # A secret typed in directly is the usual cause, and it is at or before the line where
    # reading stopped: the line of the open quote or bracket if it is one, else the nearest.
    literals = [
        literal for literal in _literal_secrets(lines) if line is None or literal[0] <= line
    ]
    origins = [origin for origin in (opened, bracket) if origin is not None]
    chosen = next((literal for literal in literals if literal[0] in origins), None)
    if chosen is None and literals:
        chosen = literals[-1]
    if chosen is not None:
        secret_line, key = chosen
        # Under env any key is allowed, so that key is text from the file: not repeated.
        what = key if any(key == known[-1] for known in _SECRET_PATHS) else "a secret"
        message += (
            f"; line {secret_line} sets {what} to something other than an environment variable "
            "reference such as ${NAME}, and a secret is never written in the file itself"
        )
    return message


def _refused_by_yaml(error: yaml.MarkedYAMLError) -> _Refused:
    """Where YAML stopped, and for trouble inside {...} or [...] where that bracket opens."""
    mark = error.problem_mark or error.context_mark
    line = mark.line + 1 if mark is not None else None
    in_bracket = error.context is not None and "flow" in error.context
    bracket = error.context_mark.line + 1 if in_bracket and error.context_mark else None
    return _Refused("is not valid YAML", line, syntax=True, bracket_line=bracket)


def _parse(raw: bytes, setting_names: frozenset[str]) -> tuple[Document | None, str | None]:
    """Return (document, None), or (None, why the file cannot be used)."""
    if len(raw) > LARGEST_FILE_BYTES:
        return None, f"is larger than {LARGEST_FILE_BYTES} bytes"
    if raw.startswith(BYTE_ORDER_MARK):
        return None, "starts with a byte order mark; save it as UTF-8 without one"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        line = raw.count(b"\n", 0, error.start) + 1
        return None, f"is not UTF-8 (line {line}); save it as UTF-8"
    try:
        # Creating the loader already reads the text, and refuses some characters.
        loader = _StrictLoader(text, setting_names)
        try:
            data = loader.get_single_data()
        finally:
            loader.dispose()
    except _Refused as refused:
        return None, _describe(refused, text)
    except yaml.MarkedYAMLError as error:
        return None, _describe(_refused_by_yaml(error), text)
    except Exception:
        return None, "cannot be read as YAML"
    if data is None:
        return Document({}), None
    if not isinstance(data, dict):
        return None, "must be a mapping of keys to values at the top level"
    return Document(data, loader.key_marks), None


def read_yaml(path: Path, setting_names: frozenset[str] = frozenset()) -> Document:
    """Return what the file holds, or raise ConfigError saying why it cannot be read.

    `setting_names` are the keys a message may repeat (when one is written twice).
    """
    document: Document | None = None
    try:
        with path.open("rb") as file:
            # One byte past the limit is enough to know the file is too large.
            raw = file.read(LARGEST_FILE_BYTES + 1)
    except OSError as error:
        failure: str | None = f"cannot read {path}: {error.strerror}"
    else:
        document, failure = _parse(raw, setting_names)
    if document is None:
        # Raised here, outside any except block, so no earlier error is attached to it.
        raise ConfigError([Problem("file", failure or "cannot be read")])
    return document

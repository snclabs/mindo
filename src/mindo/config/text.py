"""Reading the configuration file as strict YAML.

Whatever the file holds, reading it ends in a mapping or in ConfigError. No error
from the YAML library travels with that ConfigError and no message quotes the
file, because a line that fails to parse is often a secret written by mistake.
"""

import re
from pathlib import Path
from typing import Any

import yaml

from mindo.config.problems import ConfigError, Problem

BYTE_ORDER_MARK = b"\xef\xbb\xbf"
LARGEST_FILE_BYTES = 1_000_000

_SECRET_KEYS = frozenset(
    {"database_url", "token", "bot_token", "app_token", "value", "password", "emergency_webhook"}
)
_KEY_AND_VALUE = re.compile(r"\s*(?:-\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*:[ \t]*(.*)")
_REFERENCE_AS_WRITTEN = re.compile(r"""(["']?)\$\{[A-Za-z_][A-Za-z0-9_]*\}\1\s*(?:#.*)?""")


class _Refused(Exception):
    """The file cannot be used. Carries the reason and, when known, the line."""

    def __init__(self, reason: str, line: int | None = None, syntax: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.line = line
        self.syntax = syntax


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader with fewer surprises.

    A plain value is a boolean only as true/false, a number only as plain decimal
    digits, and otherwise text: dates, yes/no and numbers with leading zeros stay
    as written. Aliases, repeated keys and keys that are not text are refused.
    """

    yaml_implicit_resolvers = {}  # noqa: RUF012 - replaced, not shared with SafeLoader

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node:
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()  # type: ignore[no-untyped-call]
            line = event.start_mark.line + 1
            raise _Refused("uses a YAML alias, which is not supported", line, syntax=True)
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
            raise _Refused("has text that is not valid Unicode", line)
        return value

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[str] = set()
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=True)
            line = key_node.start_mark.line + 1
            if not isinstance(key, str):
                raise _Refused("has a key that is not plain text", line)
            if key in seen:
                # The key is not named: text after a comma in an unquoted value ends up as one.
                raise _Refused("has the same key twice", line)
            if node.flow_style and isinstance(value_node, yaml.ScalarNode) and not value_node.value:
                if value_node.style is None:
                    raise _Refused(
                        "has an entry without a value inside {...}; "
                        "a value that contains a comma must be in quotes",
                        line,
                        syntax=True,
                    )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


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


def _literal_secret(text: str) -> tuple[int, str] | None:
    """The first line that sets a secret key to something other than ${NAME}, with the key.

    Read from the text as written, so it works on a file YAML could not parse: a secret
    typed in directly is the usual reason for that, and YAML may give up many lines later.
    """
    for number, line in enumerate(text.splitlines(), start=1):
        match = _KEY_AND_VALUE.fullmatch(line)
        if match is None or match.group(1) not in _SECRET_KEYS:
            continue
        written = match.group(2).strip()
        if written and not written.startswith("#") and not _REFERENCE_AS_WRITTEN.fullmatch(written):
            return number, match.group(1)
    return None


def _describe(refused: _Refused, text: str) -> str:
    where = f" (line {refused.line})" if refused.line is not None else ""
    message = f"{refused.reason}{where}"
    literal = _literal_secret(text) if refused.syntax else None
    if literal is not None:
        line, key = literal
        message += (
            f"; line {line} sets {key} to something other than an environment variable "
            "reference such as ${NAME}; a secret is never written in the file itself"
        )
    return message


def _line_of(error: yaml.MarkedYAMLError) -> int | None:
    """The line to point at: where an unfinished value began, else where reading stopped."""
    began = error.context_mark
    unfinished = error.context is not None and (
        "flow" in error.context or "quoted" in error.context
    )
    mark = began if began is not None and unfinished else (error.problem_mark or began)
    return mark.line + 1 if mark is not None else None


def _parse(raw: bytes) -> tuple[dict[str, Any] | None, str | None]:
    """Return (mapping, None), or (None, why the file cannot be used)."""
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
        data = yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - a SafeLoader subclass
    except _Refused as refused:
        return None, _describe(refused, text)
    except yaml.MarkedYAMLError as error:
        return None, _describe(_Refused("is not valid YAML", _line_of(error), syntax=True), text)
    except Exception:
        return None, "cannot be read as YAML"
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return None, "must be a mapping of keys to values at the top level"
    return data, None


def read_yaml(path: Path) -> dict[str, Any]:
    """Return the file's top-level mapping, or raise ConfigError saying why it cannot be read."""
    data: dict[str, Any] | None = None
    try:
        with path.open("rb") as file:
            # One byte past the limit is enough to know the file is too large.
            raw = file.read(LARGEST_FILE_BYTES + 1)
    except OSError as error:
        failure: str | None = f"cannot read {path}: {error.strerror}"
    else:
        data, failure = _parse(raw)
    if data is None:
        # Raised here, outside any except block, so no earlier error is attached to it.
        raise ConfigError([Problem("file", failure or "cannot be read")])
    return data

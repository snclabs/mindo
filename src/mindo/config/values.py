"""Value types used in the configuration: secrets, durations and web addresses."""

import ipaddress
import re
import unicodedata
from datetime import timedelta
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import AfterValidator, BeforeValidator, PlainValidator, ValidationInfo
from pydantic_core import PydanticCustomError

_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DURATION = re.compile(r"(\d{1,12})([smhdy])")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# A label of a host name: letters of any script, digits, "_" and, inside, "-".
_HOST_LABEL = r"\w(?:[\w-]{0,61}\w)?"
_HOST_NAME = re.compile(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})*")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "y": 365 * 86400}
LONGEST_DURATION_SECONDS = 100 * _UNIT_SECONDS["y"]


class Secret:
    """A secret read from an environment variable. Printing it never shows the value."""

    __slots__ = ("_value", "variable")

    def __init__(self, variable: str, value: str) -> None:
        self.variable = variable
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"Secret(${{{self.variable}}})"

    __str__ = __repr__


def _resolve_secret(value: Any, info: ValidationInfo) -> Secret:
    match = _REFERENCE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise PydanticCustomError(
            "secret_literal",
            "must be an environment variable reference such as ${NAME}; "
            "secrets are not written in the file",
        )
    variable = match.group(1)
    environment = (info.context or {}).get("env", {})
    actual = environment.get(variable, "")
    if actual.strip() == "":
        raise PydanticCustomError(
            "secret_unset",
            "environment variable {variable} is not set or is empty",
            {"variable": variable},
        )
    return Secret(variable, actual)


def duration_seconds(value: Any) -> int:
    """The length in seconds of a duration such as "7d". Never overflows, however long."""
    if isinstance(value, timedelta):
        return int(value.total_seconds())
    match = _DURATION.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise PydanticCustomError(
            "duration",
            "must be a number followed by s, m, h, d or y (for example 7d)",
        )
    return int(match.group(1)) * _UNIT_SECONDS[match.group(2)]


def _parse_duration(value: Any) -> timedelta:
    seconds = duration_seconds(value)
    if seconds == 0:
        raise PydanticCustomError("duration_zero", "must be longer than zero")
    if seconds > LONGEST_DURATION_SECONDS:
        raise PydanticCustomError("duration_too_long", "is too long; the longest duration is 100y")
    return timedelta(seconds=seconds)


def host_of(url: str) -> str:
    """The host name in a web address, lower case; empty when there is none."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _web_address(value: str) -> str:
    try:
        scheme = urlsplit(value).scheme
    except ValueError:
        scheme = ""
    one_piece = not any(character.isspace() or not character.isprintable() for character in value)
    if scheme not in ("http", "https") or not host_of(value) or not one_piece:
        raise PydanticCustomError(
            "web_address", "must be an http or https address with a host and no spaces"
        )
    return value


def _is_address(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _host_name(value: str) -> str:
    named = len(value) <= 253 and _HOST_NAME.fullmatch(value) is not None
    if not named and not _is_address(value):
        raise PydanticCustomError(
            "host_name",
            "must be a host name or address alone, such as pypi.org: "
            "no scheme, port, path or wildcard",
        )
    return value.lower()


SecretValue = Annotated[Secret, PlainValidator(_resolve_secret)]
Duration = Annotated[timedelta, BeforeValidator(_parse_duration)]


def _item_name(value: str) -> str:
    # A quote left open on the name's line runs the next lines into the name; those
    # lines are "key: value", so a name with a colon is refused.
    # Spaces of any script are fine (a no-break space, an ideographic space); control
    # characters and line or paragraph separators are not.
    one_line = not any(unicodedata.category(c) in ("Cc", "Zl", "Zp", "Cs") for c in value)
    plain = one_line and ":" not in value and value == value.strip()
    if not 1 <= len(value) <= 60 or not plain:
        raise PydanticCustomError(
            "item_name",
            "must be a name of at most 60 characters on one line, without a colon, a control "
            "character, or a space at either end",
        )
    return value


def _repository(value: str) -> str:
    if not _REPOSITORY.fullmatch(value):
        raise PydanticCustomError("repository", "must look like owner/name")
    return value


WebAddress = Annotated[str, AfterValidator(_web_address)]
HostName = Annotated[str, AfterValidator(_host_name)]
ItemName = Annotated[str, AfterValidator(_item_name)]
Repository = Annotated[str, AfterValidator(_repository)]

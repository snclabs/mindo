"""Value types used in the configuration: secrets, durations and web addresses."""

import re
from datetime import timedelta
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import AfterValidator, BeforeValidator, PlainValidator, ValidationInfo
from pydantic_core import PydanticCustomError

_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DURATION = re.compile(r"(\d{1,12})([smhdy])")
_HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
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
    if scheme not in ("http", "https") or not host_of(value):
        raise PydanticCustomError("web_address", "must be an http or https address with a host")
    return value


def _host_name(value: str) -> str:
    if len(value) > 253 or not _HOST_NAME.fullmatch(value):
        raise PydanticCustomError(
            "host_name",
            "must be a host name alone, such as pypi.org: no scheme, port, path or wildcard",
        )
    return value.lower()


SecretValue = Annotated[Secret, PlainValidator(_resolve_secret)]
Duration = Annotated[timedelta, BeforeValidator(_parse_duration)]
WebAddress = Annotated[str, AfterValidator(_web_address)]
HostName = Annotated[str, AfterValidator(_host_name)]

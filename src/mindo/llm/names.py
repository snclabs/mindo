"""Tool names as the LLM APIs accept them.

The APIs take letters, digits, "_" and "-", at most 64 of them. A tool of an MCP server or
an API is named after what the operator registered ("mcp.wiki.search"), which may hold
anything.
"""

import hashlib
import re
from collections.abc import Iterable, Iterator

_ACCEPTED = re.compile(r"[A-Za-z0-9_-]{1,64}")
_NOT_ACCEPTED = re.compile(r"[^A-Za-z0-9_-]")
_LONGEST = 64


def _marked(name: str, size: int) -> str:
    """The name with its other characters replaced and some of its hash added."""
    mark = hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()[:size]
    return f"{_NOT_ACCEPTED.sub('_', name)[: _LONGEST - size - 1]}_{mark}"


def wire_name(name: str) -> str:
    """The name to send for a tool: its own when the APIs accept that, else one made from
    it that stays the same from one request to the next."""
    return name if _ACCEPTED.fullmatch(name) else _marked(name, 8)


def _candidates(name: str) -> Iterator[str]:
    """Names to send the tool under, the usual one first; they never run out."""
    yield wire_name(name)
    for size in range(12, _LONGEST - 3, 4):
        yield _marked(name, size)
    number = 2
    while True:
        yield f"{_marked(name, 8)[: _LONGEST - 1 - len(str(number))]}_{number}"
        number += 1


def wire_names(names: Iterable[str]) -> dict[str, str]:
    """The name to send for each tool, a different one for each.

    It is wire_name() of the tool, unless two tools would then be sent under one name.
    """
    sent: dict[str, str] = {}
    taken: set[str] = set()
    # The names that are sent as they are come first, so they are the ones that stay.
    for name in sorted(set(names), key=lambda name: (_ACCEPTED.fullmatch(name) is None, name)):
        sent[name] = next(candidate for candidate in _candidates(name) if candidate not in taken)
        taken.add(sent[name])
    return sent

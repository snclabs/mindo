"""Hiding registered secrets in text and data before they leave the process.

A secret is hidden where it stands as it is, and where one of these wrote it: percent-
encoding, the backslash escapes of JSON and repr, XML and HTML entities, or base64 of any
text that holds it. So is a secret that JSON or percent-encoding wrote twice.

It is not hidden once it has been changed in another way: hashed, compressed, written in
hexadecimal, cut over several texts, or wrapped over lines inside base64.
"""

import base64
import json
import re
import string
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any
from urllib.parse import quote, unquote, urlsplit

MASK = "***"
# A part of a secret (the password in an address, one line of a key, its base64 form) is
# hidden on its own only from this length on; a shorter one would hide ordinary words.
_SHORTEST_PART = 8
_DEEPEST = 100
_TOO_DEEP = "(nested too deeply to show)"
# None of the encodings changes these characters, so they are looked for as they are.
_PLAIN = frozenset(string.ascii_letters + string.digits + "-._")
_PLAIN_RUN = re.compile(r"[A-Za-z0-9._-]+")
_SHORT_ESCAPES = {"\b": "b", "\t": "t", "\n": "n", "\f": "f", "\r": "r"}
_ENTITIES = {"&": "amp", "<": "lt", ">": "gt", '"': "quot", "'": "apos"}
_URL_SAFE = str.maketrans("+/", "-_")
# One base64 character, and the padding, however they are written.
_PACKED = r"(?:%2[BbFf]|\\/|[A-Za-z0-9+/_-])"
_PACKED_BEFORE = re.compile(_PACKED + r"\Z")
_PACKED_AFTER = re.compile(_PACKED + r"?(?:=|%3[Dd]){0,2}")

_Spell = Callable[[str], str]


def _as_bytes(text: str) -> bytes:
    try:
        # A secret read from the environment holds bytes that are not text in this form.
        return text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        # Half a pair that did not come from there; it has no bytes of its own.
        return text.encode("utf-8", "surrogatepass")


def _hex(digits: str) -> str:
    """A pattern for hexadecimal digits written in either case."""
    return "".join(f"[{d.lower()}{d.upper()}]" if d.isalpha() else d for d in digits)


def _each_byte(char: str, mark: str) -> str:
    return "".join(f"{mark}{_hex(format(byte, '02x'))}" for byte in _as_bytes(char))


# Each of the three functions below gives the pattern for one character of a secret under
# one encoding. Within an encoding the character that starts an escape is itself always
# escaped, so the ways to write a character differ within their first few characters:
# a pattern never tries long readings against each other, whatever the text or the secret.
def _in_percent_encoding(char: str) -> str:
    if char == "%":
        return "%25"
    if char == "\\":
        return _each_byte(char, "%")
    if char == " ":
        return rf"(?: |\+|{_each_byte(char, '%')})"
    # The backslash is for JSON that escapes the slashes of an address.
    return rf"(?:\\?{re.escape(char)}|{_each_byte(char, '%')})"


def _in_backslash_escapes(char: str) -> str:
    code = ord(char)
    ways = [r"\\\\" if char == "\\" else rf"\\?{re.escape(char)}"]
    if char in _SHORT_ESCAPES:
        ways.append(rf"\\{_SHORT_ESCAPES[char]}")
    if code > 0x7F:  # as repr writes bytes
        ways.append(_each_byte(char, r"\\x"))
    if code <= 0xFF:
        ways.append(rf"\\x{_hex(format(code, '02x'))}")
    if code <= 0xFFFF:
        ways.append(rf"\\u{_hex(format(code, '04x'))}")
    else:
        high = 0xD800 + ((code - 0x10000) >> 10)
        low = 0xDC00 + ((code - 0x10000) & 0x3FF)
        ways.append(rf"\\u{_hex(format(high, '04x'))}\\u{_hex(format(low, '04x'))}")
        ways.append(rf"\\U{_hex(format(code, '08x'))}")
    return f"(?:{'|'.join(ways)})"


def _in_entities(char: str) -> str:
    code = ord(char)
    ways = [] if char == "&" else [re.escape(char)]
    if char in _ENTITIES:
        ways.append(f"&{_ENTITIES[char]};")
    ways.append(f"&#0*{code};")
    ways.append(f"&#[xX]0*{_hex(format(code, 'x'))};")
    return f"(?:{'|'.join(ways)})"


_EVERY_ENCODING: tuple[_Spell, ...] = (_in_percent_encoding, _in_backslash_escapes, _in_entities)


class _Needle:
    """One text to look for, as it is and as the encodings write it."""

    __slots__ = ("_encodings", "_patterns", "packed", "runs", "text")

    def __init__(self, text: str, packed: bool, encodings: Iterable[_Spell]) -> None:
        self.text = text
        # Base64: the characters right next to it hold bits of the secret as well.
        self.packed = packed
        plain = all(char in _PLAIN for char in text)
        self._encodings = () if plain else tuple(encodings)
        self._patterns: tuple[re.Pattern[str], ...] | None = None
        # Its longest runs of plain characters. Where one is missing, it is not there.
        runs = sorted(set(_PLAIN_RUN.findall(text)), key=len, reverse=True)
        self.runs = tuple(runs[:3])

    def _written(self) -> tuple[re.Pattern[str], ...]:
        # Made when first needed: a long secret makes a long pattern, slow to build.
        if self._patterns is None:
            self._patterns = tuple(
                re.compile("".join(re.escape(c) if c in _PLAIN else spell(c) for c in self.text))
                for spell in self._encodings
            )
        return self._patterns

    def places(self, text: str) -> Iterator[tuple[int, int]]:
        """Every place it stands in the text, places that overlap included."""
        if not all(run in text for run in self.runs):
            return
        at = text.find(self.text)
        while at != -1:
            yield at, at + len(self.text)
            at = text.find(self.text, at + 1)
        for pattern in self._written():
            found = pattern.search(text)
            while found is not None:
                yield found.span()
                found = pattern.search(text, found.start() + 1)


def _address_parts(value: str) -> Iterator[str]:
    """The password in a web or database address, and what follows the host."""
    try:
        address = urlsplit(value)
        password = address.password
    except ValueError:
        return
    host_at = value.find("//") + 2
    if not address.netloc or not value.startswith(address.netloc, host_at):
        return
    if password:
        yield password
        yield unquote(password, errors="surrogateescape")
    yield value[host_at + len(address.netloc) :]


def _parts(secret: str) -> set[str]:
    """The secret, and the parts of it that are secrets on their own."""
    whole = secret.strip()
    inside = {line.strip() for line in secret.splitlines()}
    inside.update(_address_parts(whole))
    return {secret, whole} | {part for part in inside if len(part) >= _SHORTEST_PART}


def _base64_cores(part: str) -> Iterator[str]:
    """What base64 of any text holding the part has in it, wherever the part falls."""
    data = _as_bytes(part)
    if len(data) < _SHORTEST_PART:
        return
    for lead in range(3):
        packed = base64.b64encode(bytes(lead) + data).decode("ascii")
        first = -(-lead * 8 // 6)  # the characters before this one hold bits of the lead
        last = (lead + len(data)) * 8 // 6  # the ones from here on hold what follows
        yield packed[first:last]
        yield packed[first:last].translate(_URL_SAFE)


def _forms(secret: str) -> Iterator[tuple[str, bool, tuple[_Spell, ...]]]:
    """Every text to look for because of one secret: the text, whether it is base64, and
    the encodings it may be written in."""
    for part in _parts(secret):
        yield part, False, _EVERY_ENCODING
        # Encoded once here and once more by the pattern: a secret encoded twice.
        yield json.dumps(part)[1:-1], False, (_in_backslash_escapes,)
        yield json.dumps(part, ensure_ascii=False)[1:-1], False, (_in_backslash_escapes,)
        yield quote(_as_bytes(part), safe=""), False, (_in_percent_encoding,)
        for core in _base64_cores(part):
            yield core, True, (_in_percent_encoding, _in_backslash_escapes)


def _widened(text: str, start: int, end: int) -> tuple[int, int]:
    before = _PACKED_BEFORE.search(text, max(0, start - 3), start)
    after = _PACKED_AFTER.match(text, end)
    return (before.start() if before else start, after.end() if after else end)


class Redactor:
    """Replaces every registered secret with a mask, in text and in nested data."""

    __slots__ = ("_count", "_needles")

    def __init__(self, secrets: Iterable[str]) -> None:
        known = {secret for secret in secrets if secret.strip()}
        packed: dict[str, bool] = {}
        encodings: dict[str, dict[_Spell, None]] = {}
        for secret in known:
            for text, is_packed, spells in _forms(secret):
                packed[text] = packed.get(text, False) or is_packed
                encodings.setdefault(text, {}).update(dict.fromkeys(spells))
        self._count = len(known)
        self._needles = tuple(_Needle(text, packed[text], encodings[text]) for text in packed)

    def __repr__(self) -> str:
        return f"Redactor({self._count} secrets)"

    def text(self, text: str) -> str:
        """The text with every secret in it replaced by the mask."""
        places = sorted(
            _widened(text, *place) if needle.packed else place
            for needle in self._needles
            for place in needle.places(text)
        )
        if not places:
            return text
        hidden = [list(places[0])]
        for start, end in places[1:]:
            if start <= hidden[-1][1]:  # places that overlap or touch share one mask
                hidden[-1][1] = max(hidden[-1][1], end)
            else:
                hidden.append([start, end])
        shown: list[str] = []
        done = 0
        for start, end in hidden:
            shown += (text[done:start], MASK)
            done = end
        shown.append(text[done:])
        return "".join(shown)

    def data(self, value: Any) -> Any:
        """A copy of the value with the secrets hidden in every text inside it.

        Mappings, lists, tuples, sets, text and bytes are gone through. A number or any
        other object is kept unless its text holds a secret; then that text is given,
        masked.
        """
        return self._data(value, 0)

    def _data(self, value: Any, depth: int) -> Any:
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, bytes | bytearray):
            shown = value.decode("utf-8", "surrogateescape")
            hidden = self.text(shown)
            return value if hidden == shown else type(value)(_as_bytes(hidden))
        if depth >= _DEEPEST:
            return _TOO_DEEP
        if isinstance(value, Mapping):
            return {
                self._data(key, depth + 1): self._data(item, depth + 1)
                for key, item in value.items()
            }
        if isinstance(value, list | tuple | set | frozenset):
            kind = type(value) if type(value) in (list, tuple, set, frozenset) else list
            return kind(self._data(item, depth + 1) for item in value)
        shown = str(value)
        hidden = self.text(shown)
        return value if hidden == shown else hidden

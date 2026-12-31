"""Hiding registered secrets in text and data before they leave the process.

A secret is hidden where it stands as it is, and where one of these wrote it: percent-
encoding (once, or twice over), the backslash escapes of JSON and repr, XML and HTML
entities, or base64 of any text that holds it. A secret that JSON wrote twice is hidden
when the first writer was one of the common ones.

A piece of a secret that somebody has cut is hidden too, as long as it can be told from
ordinary words: see _Pieces.

A secret is not hidden once it has been changed in another way: hashed, compressed, or
written in hexadecimal. Letters, digits and "-._" are looked for as they are, never in an
escaped form.
"""

import base64
import html
import itertools
import json
import re
import string
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any
from urllib.parse import quote, quote_plus, unquote, urlsplit

MASK = "***"
# A part of a secret (the password in an address, one line of a key, its base64 form) is
# hidden on its own only from this length on; a shorter one would hide ordinary words.
_SHORTEST_PART = 8
# From this oddness on, a piece of that length is taken for one of a key: see _oddness().
_ODD_AS_A_KEY = 2
_SHORTEST_KEY = 20
_NOT_IN_A_KEY = re.compile(r"[^A-Za-z0-9_+.=-]+")
# Next to the mark that something was left out, this much of a secret is enough.
_SHORTEST_AT_A_MARK = 4
# What was left may be in quotes: 'like th'... 20 more characters. The one character is
# also found as JSON and as Python's bytes write it.
_MARK = re.compile(
    r"['\"]? ?[\[(<]?(?:\.{3,}|…|\\u2026|\\xe2\\{1,8}x80\\{1,8}xa6)[\])>]? ?",
)
_DEEPEST = 100
_TOO_DEEP = "(nested too deeply to show)"
_UNSHOWN = "(a value that cannot be shown)"
# None of the encodings changes these characters, so they are looked for as they are.
_PLAIN = frozenset(string.ascii_letters + string.digits + "-._")
_PLAIN_RUN = re.compile(r"[A-Za-z0-9._-]+")
_SHORT_ESCAPES = {"\b": "b", "\t": "t", "\n": "n", "\f": "f", "\r": "r"}
_ENTITIES = {"&": "amp", "<": "lt", ">": "gt", '"': "quot", "'": "apos"}
# What some JSON writers escape besides the quote and the backslash.
_MARKUP = {
    "<": "\\u003c",
    ">": "\\u003e",
    "&": "\\u0026",
    chr(0x2028): "\\u2028",
    chr(0x2029): "\\u2029",
}
# "Token 9944b0...": what a header holds where a key goes with the name of its scheme. A
# second one of nothing but letters is taken for a word.
_WITH_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,19}\s+(?![A-Za-z]+\Z)(\S+)")
_ARMOR = "-----"
_URL_SAFE = str.maketrans("+/", "-_")
# One base64 character, and the padding, however they are written.
_PACKED = r"(?:%(?:25)?2[BbFf]|\\/|[A-Za-z0-9+/_-])"
_PACKED_WIDEST = 5
# No encoding writes one character in more than this many: four bytes, each as "%25XX".
_WIDEST = 20
_PACKED_BEFORE = re.compile(_PACKED + r"\Z")
_PACKED_AFTER = re.compile(_PACKED + r"?(?:=|%(?:25)?3[Dd]){0,2}")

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


def _percent(char: str) -> str:
    """The character percent-encoded, with the percent sign perhaps encoded once more."""
    return _each_byte(char, "%(?:25)?")


# Each of the three functions below gives the pattern for one character of a secret under
# one encoding. The ways to write a character differ within their first few characters,
# so a pattern never tries long readings against each other, whatever the text or the
# secret.
def _in_percent_encoding(char: str) -> str:
    if char == " ":
        # A form writes a space as a plus sign, which a second encoder writes as %2B.
        return rf"(?: |\+|{_percent(' ')}|{_percent('+')})"
    if char in "%\\":
        # An encoder that keeps what looks encoded already leaves these as they are.
        return rf"(?:{_percent(char)}|{re.escape(char)})"
    # The backslash is for JSON that escapes the slashes of an address.
    return rf"(?:\\?{re.escape(char)}|{_percent(char)})"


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
    # Up to eight zeros in front. Without a bound a secret could be written as long as
    # one likes, and head() counts on how far a secret can reach.
    ways.append(f"&#0{{0,8}}{code};")
    ways.append(f"&#[xX]0{{0,8}}{_hex(format(code, 'x'))};")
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
        """Every stretch of the text it stands in.

        Places that overlap or touch are given as one stretch. A secret that is one
        character repeated stands at every place of a long run of that character; given
        one by one, those places would take far more room than the text.
        """
        if not all(run in text for run in self.runs):
            return
        size = len(self.text)
        as_it_is: list[tuple[int, int]] = []
        start = text.find(self.text)
        while start != -1:
            end = start + size
            while True:
                # The last place that starts inside the stretch or right at its end.
                further = text.rfind(self.text, end - size + 1, end + size)
                if further == -1:
                    break
                end = further + size
            as_it_is.append((start, end))
            yield start, end
            start = text.find(self.text, end + 1)
        widest = _WIDEST * size
        for pattern in self._written():
            # A pattern finds the secret as it is as well. Inside a stretch found above,
            # a place that ends before the stretch does adds nothing: those are not
            # looked for one by one, only the ones near enough its end to reach past it.
            stretches = iter(as_it_is)
            stretch = next(stretches, None)
            at = 0
            found = pattern.search(text)
            while found is not None:
                start, end = found.span()
                while found is not None and found.start() <= end:
                    end = max(end, found.end())
                    at = found.start() + 1
                    while stretch is not None and stretch[1] - widest <= at:
                        stretch = next(stretches, None)
                    if stretch is not None and stretch[0] <= at:
                        at = stretch[1] - widest
                    found = pattern.search(text, at)
                yield start, end


def _address_parts(value: str) -> Iterator[str]:
    """The secret part of a web or database address.

    That is its password. An address without one is a secret for the name before its
    host or for what follows the host, as the address of a webhook is.
    """
    try:
        address = urlsplit(value)
        name, password = address.username, address.password
    except ValueError:
        return
    host_at = value.find("//") + 2
    if not address.netloc or not value.startswith(address.netloc, host_at):
        return
    after_host = value[host_at + len(address.netloc) :]
    for part in [password] if password else [name or "", after_host]:
        yield part
        yield unquote(part, errors="surrogateescape")


def _parts(secret: str) -> set[str]:
    """The secret, and the parts of it that are secrets on their own."""
    whole = secret.strip()
    lines = {line.strip() for line in secret.splitlines()}
    # The first and the last line of a key file are the same in every key file.
    inside = {line for line in lines if not (line.startswith(_ARMOR) and line.endswith(_ARMOR))}
    inside.update(_address_parts(whole))
    if with_scheme := _WITH_SCHEME.fullmatch(whole):
        inside.add(with_scheme.group(1))
    return {secret, whole} | {part for part in inside if len(part) >= _SHORTEST_PART}


def _json_forms(part: str) -> set[str]:
    """The part as the common JSON writers write it."""
    forms = set()
    for ascii_only in (True, False):
        written = json.dumps(part, ensure_ascii=ascii_only)[1:-1]
        for form in (written, written.replace("/", "\\/")):
            forms.add(form)
            forms.add("".join(_MARKUP.get(char, char) for char in form))
    return forms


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
        # Written in JSON once here and once more by the pattern: JSON inside JSON.
        for form in _json_forms(part):
            yield form, False, (_in_backslash_escapes,)
        for core in _base64_cores(part):
            yield core, True, (_in_percent_encoding, _in_backslash_escapes)


def _widened(text: str, start: int, end: int) -> tuple[int, int]:
    before = _PACKED_BEFORE.search(text, max(0, start - _PACKED_WIDEST), start)
    after = _PACKED_AFTER.match(text, end)
    return (before.start() if before else start, after.end() if after else end)


def _masked(text: str, places: list[tuple[int, int]]) -> str:
    """The text with each of the places, given in order, replaced by the mask."""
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


def _oddness(before: str, after: str) -> int:
    """How much two characters in a row look like those of a key, not of ordinary words.

    There a digit follows a letter now and then ("worker1"), and a capital follows a small
    letter ("myPage"), but hardly ever a letter follows a digit.
    """
    if before.isdigit():
        return 2 if after.isalpha() else 0
    if before.isalpha() and (after.isdigit() or (before.islower() and after.isupper())):
        return 1
    return 0


def _like_a_key(text: str) -> Iterator[str]:
    """Every eight characters of the text that look like those of a key."""
    so_far = [0, *itertools.accumulate(map(_oddness, text, text[1:], strict=False))]
    for at in range(len(text) - _SHORTEST_PART + 1):
        if so_far[at + _SHORTEST_PART - 1] - so_far[at] >= _ODD_AS_A_KEY:
            yield text[at : at + _SHORTEST_PART]


def looks_like_a_key(text: str) -> bool:
    """Whether the text holds something that looks like a key or a token."""
    return any(
        len(word) >= _SHORTEST_KEY and 2 * len(list(_like_a_key(word))) > len(word) - _SHORTEST_PART
        for word in _NOT_IN_A_KEY.split(text)
    )


def _cut_forms(part: str) -> set[str]:
    """The part as those write it who show a value shortened: as Python does, as JSON, or as
    it stands in a page or in an address.

    The backslashes are left out, and are not looked at in the text either: each writer
    that puts one inside the other adds some, and not always the same ones.
    """
    data = _as_bytes(part)
    forms = {part, repr(part)[1:-1], repr(data)[2:-1], html.escape(part), *_json_forms(part)}
    forms |= {quote(data), quote(data, safe=""), quote_plus(data)}
    return {form.replace("\\", "") for form in forms}


class _Pieces:
    """Finds pieces of the secrets: what is left of one where somebody has cut it.

    An error shows a long value with its middle left out, a console wraps a line in the
    middle of a key, a log is shortened. Whoever does it, before the text gets here, the
    secret does not stand in the text any more, and most of it can still be read.

    A piece of eight characters or more is found wherever it stands, unless it looks like
    ordinary words: a secret can have a path, the name of a host or a word in it, and
    those stay readable. Next to the mark of a cut ("..."), where a secret begins or ends
    there, four characters are enough, whatever they look like.
    """

    __slots__ = ("_begin", "_eights", "_end", "_escaped", "_fours", "_hints", "longest")

    def __init__(self, secrets: Iterable[str]) -> None:
        self._eights: set[str] = set()  # every eight characters that look like a key's
        self._fours: set[str] = set()  # every four characters of a secret, in any form
        self._begin: set[str] = set()  # the first four of one
        self._end: set[str] = set()  # and the last four
        self._escaped: set[str] = set()  # secrets that are escaped, without backslashes
        self.longest = 0  # how far from the mark of a cut a piece is followed
        size = _SHORTEST_AT_A_MARK
        for part in {part for secret in secrets for part in _parts(secret)}:
            packed = set(_base64_cores(part))
            # Base64 of one address begins like that of every other.
            for text in part.split() if "://" in part else {*part.split(), *packed}:
                self._eights.update(_like_a_key(text))
            for text in packed | _cut_forms(part):
                if len(text) >= size:
                    # Up to three backslashes for each character of it.
                    self.longest = max(self.longest, 4 * len(text))
                    self._begin.add(text[:size])
                    self._end.add(text[-size:])
                    self._fours.update(text[at : at + size] for at in range(len(text) - size + 1))
            if not _PLAIN.issuperset(part):
                self._escaped |= {form for form in _cut_forms(part) if len(form) >= size}
        # Every four characters of those eight.
        starts = range(_SHORTEST_PART - size + 1)
        self._hints = {eight[at : at + size] for eight in self._eights for at in starts}

    def places(self, text: str) -> Iterator[tuple[int, int]]:
        """Every stretch of the text that is a piece of a secret."""
        yield from self._anywhere(text)
        yield from self._at_marks(text)
        if self._escaped and "\\" in text:
            yield from self._all_of_one(text)

    def _all_of_one(self, text: str) -> Iterator[tuple[int, int]]:
        """Whole secrets that several writers have escaped, one after the other."""
        bare = text.replace("\\", "")
        stands_at: list[int] | None = None  # where each character of that is in the text
        for form in self._escaped:
            start = end = 0
            at = bare.find(form)
            while at != -1:
                if stands_at is None:
                    stands_at = [i for i, char in enumerate(text) if char != "\\"]
                begins, ends = stands_at[at], stands_at[at + len(form) - 1] + 1
                # Not without a backslash in it: that is no form that someone has escaped.
                if len(form) < ends - begins <= self.longest:
                    if begins > end:
                        if end:
                            yield start, end
                        start = begins
                    end = ends
                at = bare.find(form, at + 1)
            if end:
                yield start, end

    def _anywhere(self, text: str) -> Iterator[tuple[int, int]]:
        # Eight characters hold four that start at a multiple of five. Only around those
        # that stand in a secret are the eight characters looked up.
        four, eight = _SHORTEST_AT_A_MARK, _SHORTEST_PART
        apart = eight - four + 1
        start = end = 0
        for hint in range(0, len(text) - four + 1, apart):
            if text[hint : hint + four] not in self._hints:
                continue
            for at in range(max(0, hint - apart + 1), hint + 1):
                if text[at : at + eight] in self._eights:
                    if at > end:
                        if end:
                            yield start, end
                        start = at
                    end = at + eight
        if end:
            yield start, end

    def _at_marks(self, text: str) -> Iterator[tuple[int, int]]:
        for mark in _MARK.finditer(text):
            start, end = mark.span()
            first = last = None
            four = ""
            for at in range(start - 1, max(0, start - self.longest) - 1, -1):
                if text[at] == "\\":
                    continue
                four = text[at] + four[: _SHORTEST_AT_A_MARK - 1]
                if len(four) == _SHORTEST_AT_A_MARK:
                    if four not in self._fours:
                        break
                    if four in self._begin:
                        first = at
            four = ""
            for at in range(end, min(len(text), end + self.longest)):
                if text[at] == "\\":
                    continue
                four = four[1 - _SHORTEST_AT_A_MARK :] + text[at]
                if len(four) == _SHORTEST_AT_A_MARK:
                    if four not in self._fours:
                        break
                    if four in self._end:
                        last = at + 1
            if first is not None:
                yield first, start
            if last is not None:
                yield end, last


def _as_key(key: Any) -> str:
    """A key of a mapping as JSON writes it.

    JSON has its own way with a key that is a number, and refuses one that is neither
    text nor a number; json.dumps is asked, so that it is done as json.dumps does it.
    """
    return json.dumps({key: 0}, ensure_ascii=False)[1:-4]  # without "{" and ": 0}"


class Redactor:
    """Replaces every registered secret with a mask, in text and in nested data."""

    __slots__ = ("_cut", "_known", "_needles", "_reach", "_shortest")

    def __init__(self, secrets: Iterable[str]) -> None:
        self._known = frozenset(secret for secret in secrets if secret.strip())
        packed: dict[str, bool] = {}
        encodings: dict[str, dict[_Spell, None]] = {}
        for secret in self._known:
            for text, is_packed, spells in _forms(secret):
                packed[text] = packed.get(text, False) or is_packed
                encodings.setdefault(text, {}).update(dict.fromkeys(spells))
        self._needles = tuple(_Needle(text, packed[text], encodings[text]) for text in packed)
        self._cut = _Pieces(self._known)
        # The most characters a secret can take up as an encoding writes it: no way of
        # writing one character is longer than 20 (four bytes, each as "%25XX"), and
        # base64 is widened by a few characters on either side.
        widest = max((24 * len(needle.text) for needle in self._needles), default=0)
        self._reach = max(widest, self._cut.longest) + 16
        # And the fewest: every way of writing a character takes one character at least.
        self._shortest = min((len(needle.text) for needle in self._needles), default=0)

    def __repr__(self) -> str:
        return f"Redactor({len(self._known)} secrets)"

    def also(self, other: Redactor) -> Redactor:
        """A redactor that hides what either of the two hides.

        One redactor for all of the secrets, not one after the other: where two secrets
        overlap in a text, the first mask would leave the rest of the second standing.
        """
        return Redactor(self._known | other._known)

    def _places(self, text: str) -> list[tuple[int, int]]:
        """Where secrets stand in the text, in order."""
        places = list(self._cut.places(text))
        if len(text) >= self._shortest:  # most of what a tool gives back is short words
            places += (
                _widened(text, *place) if needle.packed else place
                for needle in self._needles
                for place in needle.places(text)
            )
        return sorted(places)

    def text(self, text: str) -> str:
        """The text with every secret in it replaced by the mask."""
        return _masked(text, self._places(text))

    def head(self, text: str, limit: int) -> str:
        """The first characters of text(text), at most limit of them.

        This is how a long text is shortened: the secrets are hidden first and the cut
        comes after, so that no part of a secret is left at the cut. It does not go
        through all of the text to get there.
        """
        return self._head(lambda size: text[:size], limit)

    def written(self, value: Any, limit: int) -> str:
        """The first characters of the value written as JSON, at most limit of them.

        The secrets are hidden in each text inside the value before it is written, and
        once more in what was written. Before, because writing a text as JSON encodes it
        once more: a secret that came encoded already, as in a page, would then be
        encoded twice over, and is not looked for in that form. No more of the value is
        gone through than its first characters take.

        A mapping, a list and a tuple are written as JSON has them, anything else as
        data() gives it: as json.dumps writes data(value), with str() for what JSON has
        no way to write. Two keys that are the same once hidden are both written.
        """
        return self._head(lambda size: self._first(value, size), limit)

    def _head(self, first: Callable[[int], str], limit: int) -> str:
        """head() of the text that first() gives the beginning of: as many characters of
        it as asked for, or all of it when there are no more."""
        limit = max(limit, 0)
        size = limit + self._reach
        while True:
            stretch = first(size + self._reach)
            if len(stretch) <= size:
                return self.text(stretch)[:limit]  # this is all of the text
            # A secret that starts before size ends inside this stretch, so every place
            # that starts there is found as it would be in the whole text.
            places = [place for place in self._places(stretch) if place[0] < size]
            end = max([size, *(place[1] for place in places)])
            shown = _masked(stretch[:end], places)
            if len(shown) >= limit:
                return shown[:limit]
            size *= 2

    def _first(self, value: Any, size: int) -> str:
        """The first characters of the value as JSON, the secrets in its texts hidden."""
        pieces: list[str] = []
        have = 0
        for piece in self._pieces(value, 0, size):
            pieces.append(piece)
            have += len(piece)
            if have >= size:
                break
        return "".join(pieces)[:size]

    def _pieces(self, value: Any, depth: int, room: int) -> Iterator[str]:
        """The value as JSON, piece by piece, each text hidden before it is written.

        No more than room characters of it are going to be read, so of a text longer
        than that only the beginning is hidden and written.
        """
        if isinstance(value, str):
            hidden = self.head(value, room) if len(value) > room else self.text(value)
            yield json.dumps(hidden, ensure_ascii=False)
        elif depth < _DEEPEST and isinstance(value, Mapping):
            yield "{"
            between = ""
            for key, item in value.items():
                yield f"{between}{_as_key(self._data(key, depth + 1))}: "
                yield from self._pieces(item, depth + 1, room)
                between = ", "
            yield "}"
        elif depth < _DEEPEST and isinstance(value, list | tuple):
            yield "["
            between = ""
            for item in value:
                yield between
                yield from self._pieces(item, depth + 1, room)
                between = ", "
            yield "]"
        else:
            yield json.dumps(self._data(value, depth), ensure_ascii=False, default=str)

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
        for kind in (list, tuple, set, frozenset):
            if isinstance(value, kind):
                return kind(self._data(item, depth + 1) for item in value)
        try:
            shown = str(value)
        except Exception:
            return _UNSHOWN  # a number too long to print, or an object that fails to
        hidden = self.text(shown)
        return value if hidden == shown else hidden

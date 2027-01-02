"""Looking at a file that was just made, as whoever gets it will."""

import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

_MOST_TOLD = 5
_LONGEST_TOLD = 60
_MOST_COUNTED = 5_000_000_000  # characters looked at, which takes a few seconds


@dataclass(frozen=True)
class Seen:
    """What is found in a file when it is opened again."""

    pages: int  # or slides, or sheets
    text: str
    fonts_missing: tuple[str, ...] = ()  # those it uses and does not bring along


@dataclass(frozen=True)
class Problem:
    """One thing that is wrong with a file."""

    kind: Literal[
        "not_made", "not_opened", "no_page", "lost", "box", "missing", "more_missing", "font"
    ]
    what: str = ""

    def __str__(self) -> str:
        return {
            "not_made": f"it cannot be made: {self.what}",
            "not_opened": f"it cannot be opened again: {self.what}",
            "no_page": "it has no page",
            "lost": "characters were lost in it (U+FFFD)",
            "box": "characters are shown as boxes in it",
            "missing": f"this is missing in it: {self.what}",
            "more_missing": f"and {self.what} more texts are missing",
            "font": f"the font {self.what} is not in the file",
        }[self.kind]


def visible(text: str) -> str:
    """Text without the signs that show nothing by themselves."""
    if text.isascii():
        return text
    return "".join(
        char
        for char in text
        if unicodedata.category(char) != "Cf" and not "\ufe00" <= char <= "\ufe0f"
    )


def plain(text: str) -> str:
    """Text without what a file may do to it: where lines are broken, how wide a gap is, and
    signs that show nothing."""
    return "".join(unicodedata.normalize("NFC", visible(text)).split())


def _missing(there: str, wanted: list[str]) -> list[str]:
    """The texts that are not there as often as they should be: one that is part of another
    is not there because the other one is."""
    place = 0
    for one in wanted:  # most files have them all in order, which is seen at once
        place = there.find(one, place)
        if place < 0:
            break
        place += len(one)
    else:
        return []
    each = Counter(wanted)
    if len(each) * len(there) > _MOST_COUNTED:
        return [one for one in each if one not in there]
    together = chr(0).join(wanted)
    return [one for one in each if there.count(one) < together.count(one)]


def amiss(seen: Seen, wanted: Iterable[str]) -> list[Problem]:
    """What is wrong with the file; wanted is every text that has to be in it, in order."""
    problems = []
    if seen.pages < 1:
        problems.append(Problem("no_page"))
    if chr(0xFFFD) in seen.text:
        problems.append(Problem("lost"))
    if chr(0) in seen.text:  # what a sign is read as that the font does not have
        problems.append(Problem("box"))
    said = [(plain(one), " ".join(one.split())) for one in wanted]
    words = dict(said)
    missing = _missing(plain(seen.text), [one for one, _ in said if one])
    problems += [Problem("missing", words[one][:_LONGEST_TOLD]) for one in missing[:_MOST_TOLD]]
    if len(missing) > _MOST_TOLD:
        problems.append(Problem("more_missing", str(len(missing) - _MOST_TOLD)))
    return problems + [Problem("font", name) for name in seen.fonts_missing]

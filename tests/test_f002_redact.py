"""Secret redaction and file permissions."""

import base64
import html
import io
import json
import logging
import os
import random
import re
import reprlib
import signal
import stat
import string
import subprocess
import sys
import threading
import time
import traceback
import tracemalloc
import warnings
from collections import deque
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote, quote_plus
from xml.sax.saxutils import escape, quoteattr

import pytest
from pydantic import TypeAdapter, ValidationError

from mindo.config import load_config
from mindo.config.model import Strict
from mindo.files import FileRefused, open_private, private_dir, write_private
from mindo.logs import RedactingFormatter, setup_logging
from mindo.redact import MASK, Redactor

FIRST = "Zq9Kx7Lm2Pw4"
SECOND = "Ab3Cd5Ef7Gh9"
LONG = "ghp_Zq9Kx7Lm2Pw4Rt6Yb8Nc1Vd3Hf5Jg0SaQeUi"
# Every kind of character an encoder treats in its own way.
AWKWARD = 'p@ss/w+rd "1"=\\x&<y>\'z~%41 é키😀\t!'
DATABASE = "postgresql://mindo:db-pass%40word-1@db.internal:5432/mindo?sslmode=require"
WEBHOOK = "https://hooks.example.com/services/T000/B000/Zq9Kx7Lm2Pw4"
PEM_LINES = ["MIIEvQIBADANBgkqhkiG9w0BAQEFAASC", "BKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj"]
PEM = "\n".join(["-----BEGIN PRIVATE KEY-----", *PEM_LINES, "-----END PRIVATE KEY-----", ""])


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_secret_in_text_is_masked() -> None:
    redactor = Redactor([FIRST, SECOND])

    shown = redactor.text(f"first {FIRST}, second {SECOND}, first again {FIRST}.")

    assert shown == "first ***, second ***, first again ***."
    assert MASK == "***"


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("secrets", [[], [""], ["", "  ", "\n"]])
def test_ac_014_1_nothing_registered_leaves_text_alone(secrets: list[str]) -> None:
    redactor = Redactor(secrets)

    assert redactor.text("nothing to hide here") == "nothing to hide here"
    assert redactor.text("") == ""
    assert redactor.data({"a": ["b", 1]}) == {"a": ["b", 1]}


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_secret_in_nested_data_is_masked() -> None:
    redactor = Redactor([FIRST, "12345678"])
    record = {
        "messages": [{"role": "user", "content": f"use {FIRST} now"}, ("tool", [FIRST])],
        f"key {FIRST}": b"raw " + FIRST.encode(),
        "numbers": [12345678, 7, 1.5, True, None],
        "set": {FIRST},
    }

    shown = redactor.data(record)

    assert shown == {
        "messages": [{"role": "user", "content": "use *** now"}, ("tool", ["***"])],
        "key ***": b"raw ***",
        "numbers": ["***", 7, 1.5, True, None],
        "set": {"***"},
    }
    assert record["messages"][0] == {"role": "user", "content": f"use {FIRST} now"}


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_data_nested_without_end_is_cut_not_shown() -> None:
    deep: object = FIRST
    for _ in range(5000):
        deep = [deep]

    shown = Redactor([FIRST]).data(deep)

    levels = 0
    while isinstance(shown, list):
        shown = shown[0]
        levels += 1
    assert levels <= 200
    assert FIRST not in str(shown)


class Pair(NamedTuple):
    name: str
    value: str


class Unprintable:
    def __str__(self) -> str:
        raise RuntimeError(f"cannot print {FIRST}")


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_data_of_unusual_kinds_is_masked_without_failing() -> None:
    redactor = Redactor([FIRST])
    pair = Pair("key", FIRST)

    assert redactor.data({pair: {pair}}) == {("key", "***"): {("key", "***")}}
    assert redactor.data(frozenset({FIRST})) == frozenset({"***"})
    assert redactor.data(bytearray(FIRST.encode())) == bytearray(b"***")
    shown = redactor.data([Unprintable(), 10**5000, 7])
    assert [type(item) for item in shown] == [str, str, int]
    assert FIRST not in "".join(shown[:2])


OVERLAPS = [
    ("one starts the other", ["abcdefgh", "abcdefghijkl"], "see abcdefghijkl end", "see *** end"),
    ("one runs into the other", ["xxabcd", "abcdefgh"], "see xxabcdefgh end", "see *** end"),
    ("one runs into itself", ["abab"], "see ababab end", "see *** end"),
    ("side by side", ["abcd", "efgh"], "see abcdefgh end", "see *** end"),
    ("one inside the other", ["bcd", "abcdefgh"], "see abcdefgh, bcd end", "see ***, *** end"),
]


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize(
    ("secrets", "text", "expected"),
    [case[1:] for case in OVERLAPS],
    ids=[case[0] for case in OVERLAPS],
)
def test_ac_014_1_overlapping_secrets_leave_no_remainder(
    secrets: list[str], text: str, expected: str
) -> None:
    assert Redactor(secrets).text(text) == expected
    assert Redactor(reversed(secrets)).text(text) == expected


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_parts_of_an_address_are_secrets_too() -> None:
    redactor = Redactor([DATABASE, WEBHOOK])

    assert redactor.text(f"cannot connect to {DATABASE} now") == "cannot connect to *** now"
    assert redactor.text("password db-pass%40word-1 refused") == "password *** refused"
    assert redactor.text("password db-pass@word-1 refused") == "password *** refused"
    assert redactor.text("POST /services/T000/B000/Zq9Kx7Lm2Pw4 HTTP/1.1") == "POST *** HTTP/1.1"
    # The host is named like the scheme: what follows the host is still found.
    assert Redactor(["db://db/Zq9Kx7Lm2Pw4"]).text("GET /Zq9Kx7Lm2Pw4 failed") == "GET *** failed"
    # A key that stands where a user name does.
    keyed = Redactor(["https://Zq9Kx7Lm2Pw4@errors.example.com/42"])
    assert keyed.text("key Zq9Kx7Lm2Pw4 refused") == "key *** refused"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_ordinary_parts_of_a_secret_stay_readable() -> None:
    short = "postgresql://mindo:mindo@db/mindo"
    assert Redactor([short]).text(f"user mindo on {short}") == "user mindo on ***"

    # With a password in it, the user name and what follows the host are not secrets.
    database = "postgresql://mindo_service:Zq9Kx7Lm2Pw4@db:5432/postgres?sslmode=require"
    ordinary = (
        "docker.io/library/postgres:16 keeps /var/lib/postgresql/data for mindo_service,"
        " see /postgres?sslmode=require"
    )
    assert Redactor([database]).text(ordinary) == ordinary

    # The first and last line of a key file are the same in every key file.
    assert Redactor([PEM]).text("-----BEGIN PRIVATE KEY-----") == "-----BEGIN PRIVATE KEY-----"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_part_is_masked_on_its_own_from_eight_characters() -> None:
    eight = Redactor(["postgresql://mindo:exactly8@db/mindo"])
    seven = Redactor(["postgresql://mindo:seven77@db/mindo"])

    assert eight.text("password exactly8 refused") == "password *** refused"
    assert seven.text("password seven77 refused") == "password seven77 refused"

    with_eight = "Basic " + base64.b64encode(b"u:exactly8").decode()
    with_seven = "Basic " + base64.b64encode(b"u:seven77").decode()
    assert Redactor(["exactly8"]).text(with_eight) == "Basic dT***"
    assert Redactor(["seven77"]).text(with_seven) == with_seven


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_secret_with_space_around_it_is_masked_without_the_space() -> None:
    assert Redactor(["  padded-value-1 \n"]).text("x padded-value-1 y") == "x *** y"
    assert Redactor([" abc\n"]).text("xabcy") == "x***y"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_encoded_secret_that_runs_into_itself_leaves_no_remainder() -> None:
    assert Redactor(["a@a@"]).text("see a%40a%40a%40 end") == "see *** end"
    assert Redactor(['a"a"']).text('see a\\"a\\"a\\" end') == "see *** end"
    assert Redactor(["a&a&"]).text("see a&amp;a&amp;a&amp; end") == "see *** end"


def packed(data: bytes, style: str) -> str:
    if style.startswith("url-safe"):
        text = base64.urlsafe_b64encode(data).decode()
    else:
        text = base64.b64encode(data).decode()
    return text.rstrip("=") if style.endswith("no padding") else text


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("style", ["standard", "url-safe", "standard, no padding"])
@pytest.mark.parametrize("before", [b"", b"u", b"us", b"mindo:", b"\xfb\xff\xfe"])
@pytest.mark.parametrize("after", [b"", b"x", b"xy", b"@host", b"\xfb\xff"])
def test_ac_014_1_base64_shows_nothing_of_the_secret(
    style: str, before: bytes, after: bytes
) -> None:
    shown = []
    for secret in ("Zq9Kx7?m2Pw4>>", "Ab3Cd5?f7Gh9>>"):
        header = "Authorization: Basic " + packed(before + secret.encode() + after, style)
        shown.append(Redactor([secret]).text(header + " (sent)"))

    # What is left is the same for two different secrets: no bit of either is in it.
    assert shown[0] == shown[1]
    assert shown[0].startswith("Authorization: Basic ")
    assert shown[0].endswith(" (sent)")
    assert MASK in shown[0]


AROUND_BASE64: dict[str, Callable[[str], str]] = {
    "percent": lambda text: quote(text, safe=""),
    "percent of percent": lambda text: quote(quote(text, safe=""), safe=""),
    "json, slashes escaped": lambda text: text.replace("/", "\\/"),
}


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("written", AROUND_BASE64)
def test_ac_014_1_encoded_base64_shows_nothing_of_the_secret(written: str) -> None:
    def shown(before: bytes, secret: bytes, after: bytes) -> str:
        text = AROUND_BASE64[written](base64.b64encode(before + secret + after).decode())
        return Redactor([secret.decode("utf-8", "surrogateescape")]).text(f"x {text} y")

    # What is left is the same for two secrets of one length: no bit of either is in it.
    # Here the character on each side of the secret's own is "/" for one of the two, so it
    # stands in the text as an escape.
    one, two = b"\xc3" + b"A" * 9 + b"\x03", b"\x41" + b"B" * 9 + b"\x00"
    assert shown(b"\x00\x0f", one, b"\xff") == shown(b"\x00\x0f", two, b"\xff")
    assert shown(b"\x00\x0f", one, b"\xff").count(MASK) == 1

    rng = random.Random(written)
    for _ in range(1000):
        size = rng.randint(8, 20)
        before, after = rng.randbytes(rng.randint(0, 5)), rng.randbytes(rng.randint(0, 5))
        left = [shown(before, rng.randbytes(size), after) for _ in range(2)]
        assert left[0] == left[1], (before, after, left)
        assert MASK in left[0]


def lower_hex(text: str) -> str:
    return re.sub("%[0-9A-F]{2}", lambda found: found.group().lower(), text)


def markup_escaped(text: str) -> str:
    # Some JSON writers escape what could end a script element in a web page.
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def numbered(text: str, reference: str) -> str:
    kept = string.ascii_letters + string.digits + "-._"
    return "".join(char if char in kept else reference.format(ord(char)) for char in text)


ENCODERS: dict[str, Callable[[str], str]] = {
    "as it is": lambda text: text,
    "percent, nothing safe": lambda text: quote(text, safe=""),
    "percent, slash safe": quote,
    "percent, plus for space": quote_plus,
    "percent, lower case": lambda text: lower_hex(quote(text, safe="")),
    "percent, as a script's component": lambda text: quote(text, safe="!~*'()"),
    "percent, as a script's address": lambda text: quote(text, safe=";/?:@&=+$,#!~*'()"),
    "percent, as a form": lambda text: quote_plus(text, safe="*").replace("~", "%7E"),
    "json": lambda text: json.dumps(text)[1:-1],
    "json, other scripts kept": lambda text: json.dumps(text, ensure_ascii=False)[1:-1],
    "json, slashes escaped": lambda text: json.dumps(text)[1:-1].replace("/", "\\/"),
    "json, markup escaped": lambda text: markup_escaped(json.dumps(text, ensure_ascii=False)[1:-1]),
    "repr": lambda text: repr(text)[1:-1],
    "ascii": lambda text: ascii(text)[1:-1],
    "repr of bytes": lambda text: repr(text.encode())[2:-1],
    "xml text": escape,
    "xml attribute": lambda text: quoteattr(text)[1:-1],
    "html": html.escape,
    "xml, numbered": lambda text: escape(text).encode("ascii", "xmlcharrefreplace").decode(),
    "base64": lambda text: base64.b64encode(text.encode()).decode(),
    "base64, url-safe": lambda text: base64.urlsafe_b64encode(text.encode()).decode(),
    "xml, numbered in hexadecimal": lambda text: numbered(text, "&#X{:06X};"),
    "xml, numbered with zeros": lambda text: numbered(text, "&#{:07};"),
    "json of json": lambda text: json.dumps(json.dumps(text)[1:-1])[1:-1],
    "json of json, other scripts kept": lambda text: json.dumps(
        json.dumps(text, ensure_ascii=False)[1:-1]
    )[1:-1],
    "json of json, slashes escaped inside": lambda text: json.dumps(
        json.dumps(text)[1:-1].replace("/", "\\/")
    )[1:-1],
    "json of json, markup escaped inside": lambda text: json.dumps(
        markup_escaped(json.dumps(text, ensure_ascii=False)[1:-1]), ensure_ascii=False
    )[1:-1],
    "percent of percent": lambda text: quote(quote(text, safe=""), safe=""),
    "percent of percent, slash safe": lambda text: quote(quote(text)),
    "percent of percent, lower case": lambda text: quote(lower_hex(quote(text, safe="")), safe=""),
    "percent of a form": lambda text: quote(quote_plus(text), safe=""),
    "percent, percent sign kept": lambda text: quote(text, safe="%"),
    "percent, backslash kept": lambda text: quote(text, safe="\\"),
    "json of percent": lambda text: json.dumps(quote(text))[1:-1].replace("/", "\\/"),
    "percent of base64": lambda text: quote(base64.b64encode(text.encode()).decode(), safe=""),
    "percent of percent of base64": lambda text: quote(
        quote(base64.b64encode(text.encode()).decode(), safe=""), safe=""
    ),
}


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("encoder", ENCODERS)
@pytest.mark.parametrize("secret", [AWKWARD, DATABASE, WEBHOOK, PEM, "a/b+c=d e?f&g"])
def test_ac_014_1_encoded_secret_is_masked(encoder: str, secret: str) -> None:
    written = ENCODERS[encoder](secret)

    shown = Redactor([secret]).text(f"begin {written} end")

    assert shown == "begin *** end"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_json_inside_json_with_line_separators_escaped_is_masked() -> None:
    line, paragraph = chr(0x2028), chr(0x2029)
    secret = f"café{line}second{paragraph}third"
    inner = json.dumps(secret, ensure_ascii=False)[1:-1]
    inner = inner.replace(line, "\\u2028").replace(paragraph, "\\u2029")
    outer = json.dumps(inner, ensure_ascii=False)

    assert Redactor([secret]).text(f"begin {outer} end") == 'begin "***" end'


def some_secret(rng: random.Random) -> str:
    plain = string.ascii_letters + string.digits
    alphabet = plain * 2 + string.punctuation * 2 + " é키😀\n\t"
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(8, 24)))


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("encoder", ENCODERS)
def test_ac_014_1_any_secret_is_masked_however_it_is_written(encoder: str) -> None:
    rng = random.Random(encoder)

    for _ in range(150):
        secret = some_secret(rng)
        written = ENCODERS[encoder](secret)
        shown = Redactor([secret, SECOND]).text(f"begin {written} end")
        assert shown == "begin *** end", (secret, written)


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_each_line_of_a_secret_of_several_lines_is_masked() -> None:
    # Only a line that both starts and ends like the frame of a key file is left out.
    framed = Redactor(["-----starts-like-one\nends-like-one-----\nplain-line-3\n"])
    assert framed.text("-----starts-like-one, ends-like-one-----") == "***, ***"

    redactor = Redactor([PEM])

    assert redactor.text(PEM) == MASK
    assert redactor.text(json.dumps({"key": PEM})) == '{"key": "***"}'
    reflowed = f"  {PEM_LINES[0]}\r\n  {PEM_LINES[1]}\r\n"
    assert redactor.text(reflowed) == "  ***\r\n  ***\r\n"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_secret_that_is_not_text_is_masked() -> None:
    raw = b"\xff\xfekey-\x80\x81-material"
    secret = raw.decode("utf-8", "surrogateescape")
    redactor = Redactor([secret])

    assert redactor.text(f"got {secret}!") == "got ***!"
    assert redactor.text("got " + base64.b64encode(raw).decode() + "!") == "got ***!"
    assert redactor.text("got " + quote(raw) + "!") == "got ***!"
    assert redactor.data(b"got " + raw + b"!") == b"got ***!"


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("half", [chr(0xD83D), chr(0xDE00), chr(0xDB47) + chr(0xDCFF)])
def test_ac_014_1_secret_with_half_a_character_pair_is_masked(half: str) -> None:
    secret = f"key-{half}-material"
    redactor = Redactor([secret])

    assert redactor.text(f"got {secret}!") == "got ***!"
    assert redactor.text("got " + json.dumps(secret) + "!") == 'got "***"!'
    assert redactor.data({"k": [secret]}) == {"k": ["***"]}


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_redactor_does_not_show_its_secrets() -> None:
    redactor = Redactor([FIRST, AWKWARD])

    assert FIRST not in repr(redactor)
    assert FIRST not in str(redactor)
    assert "2" in repr(redactor)


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_long_and_hostile_text_takes_little_time() -> None:
    rng = random.Random(7)
    redactor = Redactor([*(some_secret(rng) for _ in range(40)), AWKWARD, DATABASE, PEM, "\\" * 30])
    almost = json.dumps(AWKWARD)[1:-2]
    texts = [
        "the quick brown fox %41 \\n &amp; jumps over " * 50_000,
        "\\" * 300_000 + "p@ss",
        "%25" * 100_000 + "p@ss",
        "&#x26;amp;" * 50_000,
        AWKWARD[:-1] * 20_000,
        almost * 20_000,
        "a" * 1_000_000,
    ]

    started = time.perf_counter()
    for text in texts:
        redactor.text(text)

    assert time.perf_counter() - started < 10
    assert redactor.text(texts[0]) == texts[0]
    assert AWKWARD not in redactor.text(texts[0] + AWKWARD)


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_very_long_secret_is_masked_without_a_long_wait() -> None:
    raw = random.Random(7).randbytes(6_000)
    secret = raw.decode("utf-8", "surrogateescape")

    started = time.perf_counter()
    redactor = Redactor([secret, FIRST])
    assert redactor.text(f"an ordinary line with {FIRST}") == "an ordinary line with ***"
    assert time.perf_counter() - started < 1

    assert redactor.text(f"got {secret}!") == "got ***!"
    assert redactor.text("got " + json.dumps(secret) + "!") == 'got "***"!'
    assert redactor.text("got " + base64.b64encode(b"key=" + raw).decode() + "!") == "got a2V5P***!"
    assert time.perf_counter() - started < 20


@pytest.fixture
def log() -> tuple[logging.Logger, io.StringIO]:
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.setFormatter(
        RedactingFormatter(Redactor([FIRST, LONG]), "%(levelname)s %(name)s %(message)s")
    )
    # A logger of its own, outside the tree: the test runner adds its handlers to every
    # logger in the tree, and those fail the test on a broken log call before ours is read.
    logger = logging.Logger("mindo.test.redact", logging.DEBUG)
    logger.addHandler(handler)
    return logger, out


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_log_lines_hide_secrets(log: tuple[logging.Logger, io.StringIO]) -> None:
    logger, out = log

    logger.info("calling with " + FIRST)
    logger.info("calling with %s and %r", FIRST, {"token": FIRST})
    logger.warning("named %(who)s", {"who": FIRST})
    try:
        raise RuntimeError(f"refused {FIRST}")
    except RuntimeError:
        logger.exception("the call failed")
    logger.error("where it happened", stack_info=True)

    shown = out.getvalue()
    assert FIRST not in shown
    assert shown.count(MASK) == 5
    assert "RuntimeError: refused ***" in shown
    assert "INFO mindo.test.redact calling with *** and {'token': '***'}" in shown


def pieces_in(text: str, secret: str = LONG, size: int = 8) -> list[str]:
    """The stretches of the secret, this long, that can be read in the text."""
    stretches = (secret[at : at + size] for at in range(len(secret) - size + 1))
    return [stretch for stretch in stretches if stretch in text]


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_part_of_a_value_that_an_error_shows_is_not_logged(
    log: tuple[logging.Logger, io.StringIO],
) -> None:
    # A validation error shows the value it is about with its middle left out. What is
    # left of a secret in it is not recognised any more.
    logger, out = log
    numbers = TypeAdapter(list[int])
    said = f"DEBUG connecting to https://wiki.example.com/api, as before, with key {LONG}"
    with pytest.raises(ValidationError) as error:
        numbers.validate_python([said, f"{LONG}, input_type=str, {LONG} and more of the same"])
    assert pieces_in(str(error.value))  # it does show parts of it

    logger.error("it does not fit: %s", error.value)
    logger.error("it does not fit", exc_info=error.value)

    shown = out.getvalue()
    assert pieces_in(shown) == []
    assert "Input should be a valid integer" in shown
    assert "input_type=str" in shown


KEYS = {
    "a key": LONG,
    "a long key": (
        "github_pat_11BQ7ZK3A0vX9dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7nP9rS1uV3xY5zA7cD9fG1iJ3lM5oQ"
    ),
    "capitals and digits": "AKIA3QZT7VXK2MNPRB5CDFGH6JLW4SYE",
    "a signed token": (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IndpaWkifQ"
        ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJVadQssw5c"
    ),
    "hexadecimal": "9944b09199c62bcf9418ad846dd0e4bbdfc6ee4b",
    "with signs": "wJalrXUtnFEMI/K7MDENG+bPxRfiCY3EXAMPLE9KEY==",
    "with quotes": "Zq9K'x7Lm\"2Pw4Rt6Y'b8Nc1Vd3\\Hf5Jg0SaQeUi",
    "a password": "w\"^S+t[[b0-#RR!tr|_q&'x/Vd3\\k",
    "words with a quote": "winter-lantern-o'clock-seven-harbour",
    "in Korean": "겨울-등불-일곱-항구-열쇠-바다",
    "digits": "8413960275531864207795316284",
    "with a scheme": f"Token {LONG}",
    "in an address": f"postgresql://mindo:{LONG}@db.internal:5432/mindo",
    "a pass phrase": "correct-horse-battery-staple-and-seven-more-words",
}


# Pieces of these cannot be told from ordinary text but next to the mark of a cut.
LIKE_WORDS = ("a pass phrase", "a password", "words with a quote", "in Korean", "digits")


def shown_by_an_error(value: Any) -> str:
    with pytest.raises(ValidationError) as error:
        TypeAdapter(int).validate_python(value)
    return str(error.value)


def folded(text: str, width: int) -> str:
    return "\n".join(text[at : at + width] for at in range(0, len(text), width))


# How others shorten a value that they show. The first ones leave a mark where they cut.
CUT_WITH_A_MARK: dict[str, Callable[[str], str]] = {
    "error": lambda key: shown_by_an_error({"api_key": key}),
    "error, long before": lambda key: shown_by_an_error(f"sent to the server with the key {key}"),
    "error, long after": lambda key: shown_by_an_error([key, "and", "more", "of", "the", "same"]),
    "error in JSON": lambda key: json.dumps({"detail": shown_by_an_error({"api_key": key})}),
    "error, wrapped": lambda key: folded(shown_by_an_error({"api_key": key}), 80),
    "error, cut again": lambda key: shown_by_an_error({"api_key": key}).partition(", input_t")[0],
    # A text that is JSON already is written by the error as Python does, and cut then.
    "JSON in an error, more after": lambda key: shown_by_an_error(
        json.dumps({"key": key, "and": "more of the same after it"})
    ),
    "JSON in an error, more before": lambda key: shown_by_an_error(
        json.dumps({"user": "mindo and others before it", "key": key})
    ),
    "JSON for a page in an error": lambda key: shown_by_an_error(
        json.dumps({"key": key, "and": "more"}, ensure_ascii=False)
        .replace("/", "\\/")
        .replace("&", "\\u0026")
    ),
    "JSON in JSON in an error": lambda key: shown_by_an_error(
        json.dumps({"key": json.dumps([key, "and more of the same after it"])})
    ),
    "error on a page": lambda key: html.escape(shown_by_an_error({"api_key": key})),
    "bytes in an error": lambda key: shown_by_an_error(f"sent the bytes {key.encode()!r}"),
    "repr": lambda key: reprlib.repr({"key": key}),
    "by a console": lambda key: f"key {key[:20]!r}... {len(key) - 20} more characters",
    "one character": lambda key: f"key {key[:20]}… refused",
    "in brackets": lambda key: f"key {key[:10]}[...]{key[-10:]} refused",
    "in a query": lambda key: f"GET /pages?key={quote(key, safe='')[:22]}... failed",
    "base64": lambda key: f"Authorization: Basic {base64.b64encode(key.encode()).decode()[:30]}...",
}
CUT_WITHOUT_A_MARK: dict[str, Callable[[str], str]] = {
    "start": lambda key: f"key {key[:-7]}",
    "end": lambda key: f"{key[7:]} refused",
    "middle": lambda key: f"part {key[5:-5]} of it",
    "wrapped": lambda key: folded(f"the server refused the key {key} for this page", 40),
    "counted": lambda key: f"key {key[:20]!r}+{len(key) - 20}",
}


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("cut", CUT_WITH_A_MARK)
@pytest.mark.parametrize("kind", KEYS)
def test_ac_014_1_what_is_left_of_a_secret_that_someone_has_cut_is_masked(
    kind: str, cut: str
) -> None:
    key = KEYS[kind]
    said = CUT_WITH_A_MARK[cut](key)
    redactor = Redactor([key])

    shown = redactor.text(said)

    # Four characters are enough next to the mark of a cut, whatever the secret is like.
    written = [key, json.dumps(key)[1:-1], repr(key.encode())[2:-1]]
    if cut == "in a query":
        written.append(quote(key, safe=""))
    if cut == "base64":
        written.append(base64.b64encode(key.encode()).decode())
    can_be_read = html.unescape(shown)
    for form in written:  # however often it is escaped, it can be read all the same
        assert pieces_in(re.sub(r"[\s\\]", "", can_be_read), re.sub(r"[\s\\]", "", form), 6) == []
    assert redactor.head(said, len(said)) == shown


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("cut", CUT_WITHOUT_A_MARK)
@pytest.mark.parametrize("kind", [kind for kind in KEYS if kind not in LIKE_WORDS])
def test_ac_014_1_piece_of_a_key_is_masked_wherever_it_stands(kind: str, cut: str) -> None:
    key = KEYS[kind]
    # What says of which kind a key is, in front of it, is no part of the secret.
    secret = {"with a scheme": LONG, "in an address": LONG}.get(kind, key)
    secret = secret.removeprefix("github_pat_").removeprefix("ghp_")

    for said in (key, secret):
        shown = Redactor([key]).text(CUT_WITHOUT_A_MARK[cut](said))

        assert pieces_in(shown, secret) == []
    assert MASK in shown


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_line_of_a_key_file_that_was_cut_is_masked() -> None:
    redactor = Redactor([PEM])

    assert redactor.text(f"line {PEM_LINES[1][4:28]} is not valid") == "line *** is not valid"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_piece_of_base64_that_holds_a_key_is_masked() -> None:
    written = base64.b64encode(f"user:{LONG}".encode()).decode()

    shown = Redactor([LONG]).text(f"sent {written[12:40]} to it")

    assert shown == "sent *** to it"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_next_to_the_mark_of_a_cut_four_characters_are_enough() -> None:
    redactor = Redactor(["correct-horse-battery-staple"])

    assert redactor.text("key corr... refused") == "key ***... refused"
    assert redactor.text("key cor... refused") == "key cor... refused"
    assert redactor.text("key ...aple refused") == "key ...*** refused"
    for mark in (" ...", "… ", "\\u2026", "\\xe2\\x80\\xa6", " [...] ", "'... "):
        assert redactor.text(f"key corr{mark}aple refused") == f"key ***{mark}*** refused"
    # Only the beginning before it and the end behind it: the rest are words.
    assert redactor.text("a battery... or a ...horse") == "a battery... or a ...horse"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_secret_that_was_escaped_several_times_over_is_masked() -> None:
    words = 'it\'s-"ok"-don\'t-"stop"'
    redactor = Redactor([words])
    written = words
    for _ in range(3):
        written = json.dumps(written)
        assert redactor.text(f"got {written}!").replace("\\", "").strip('got "!') == "***"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_backslash_far_away_does_not_change_what_is_masked() -> None:
    redactor = Redactor(["DOMAIN\\svc-user"])
    text = "by DOMAINsvc-user" + " and more" * 500 + " in C:\\temp"

    assert redactor.text(text) == text
    assert redactor.head(text, 30) == text[:30]


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_what_a_secret_has_in_common_with_ordinary_text_stays_readable() -> None:
    redactor = Redactor(
        [
            "/home/worker1/notes/work",
            "https://hooks.example.com/services/Zq9Kx7Lm2Pw4",
            "MyCompanyProductionPassword2031",
            "correct-horse-battery-staple",
            DATABASE,
            PEM,
        ]
    )

    for ordinary in (
        "/home/worker1/notes/private/2031-01-31.md",
        "see https://hooks.example.com/services/ and /services/list",
        "a page about MyCompany: Production Password rules",
        "a horse, a battery, and the staple of the house...",
        "postgresql://other:5432 and db.internal:5432/other are up",
        "-----BEGIN CERTIFICATE-----",
        base64.b64encode(b"https://hooks.example.com/another").decode(),
        "wait... done, (...) and so on…",
        "." * 50,
    ):
        assert redactor.text(ordinary) == ordinary


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("scheme", ["Token", "Bearer", "ApiKey", "SSWS", "token"])
def test_ac_014_1_key_written_with_its_scheme_is_a_secret_without_it_too(scheme: str) -> None:
    # Such a header can only be given as one secret: "Token 9944...".
    redactor = Redactor([f"{scheme} {LONG}"])

    assert redactor.text(f"The key {LONG} is not valid.") == "The key *** is not valid."
    assert redactor.text(f"sent {scheme} {LONG} twice") == "sent *** twice"
    assert redactor.text(f"the {scheme} is not valid") == f"the {scheme} is not valid"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_words_of_a_pass_phrase_stay_readable() -> None:
    redactor = Redactor(
        ["correct horsepower battery staple", "Zq9Kx7Lm2Pw4 orders", "Zq9Kx7Lm2Pw4 production"]
    )

    ordinary = "horsepower and a battery for two orders in production"
    assert redactor.text(ordinary) == ordinary
    # But what follows the name of a scheme and is more than a word is a key.
    assert Redactor(["Token horse-battery"]).text("no horse-battery") == "no ***"
    assert Redactor(["Bearer\thorse-battery"]).text("no horse-battery") == "no ***"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_broken_log_call_does_not_show_its_arguments(
    log: tuple[logging.Logger, io.StringIO], capsys: pytest.CaptureFixture[str]
) -> None:
    logger, out = log

    logger.info("count %d", FIRST)
    logger.info("nowhere to put it", FIRST)

    assert FIRST not in out.getvalue()
    assert out.getvalue().count(MASK) == 2
    assert FIRST not in capsys.readouterr().err


@pytest.fixture
def logging_state() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level, last_resort = root.handlers[:], root.level, logging.lastResort
    hooks = sys.excepthook, threading.excepthook, sys.unraisablehook
    streams = sys.stdout, sys.stderr
    yield
    for handler in root.handlers[:]:
        root.removeHandler(handler)
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)
    logging.lastResort = last_resort
    sys.excepthook, threading.excepthook, sys.unraisablehook = hooks
    sys.stdout, sys.stderr = streams
    logging.captureWarnings(False)


@pytest.fixture
def far_from_utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "Asia/Seoul")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def fail_with(text: str) -> None:
    raise RuntimeError(text)


class Loud:
    def __del__(self) -> None:
        raise RuntimeError(f"closing {FIRST}")


@pytest.mark.ac("AC-014-1")
@pytest.mark.usefixtures("logging_state")
def test_ac_014_1_every_log_line_warning_and_uncaught_error_is_masked(
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = io.StringIO()
    setup_logging(Redactor([FIRST]), stream=out)

    logging.getLogger("some.library").warning("retrying with %s", FIRST)
    logging.getLogger("some.library").info("count %d", FIRST)
    warnings.warn(f"deprecated {FIRST}", UserWarning, stacklevel=1)
    try:
        fail_with(f"refused {FIRST}")
    except RuntimeError:
        sys.excepthook(*sys.exc_info())
    for target, said in [(fail_with, f"thread saw {FIRST}"), (sys.exit, f"thread left {FIRST}")]:
        thread = threading.Thread(target=target, args=(said,))
        thread.start()
        thread.join()
    Loud()

    shown = out.getvalue()
    assert FIRST not in shown
    for expected in [
        "WARNING some.library retrying with ***",
        "INFO some.library a log call that does not fit together",
        "deprecated ***",
        "RuntimeError: refused ***",
        "RuntimeError: thread saw ***",
        "RuntimeError: closing ***",
    ]:
        assert expected in shown, shown
    assert "thread left" not in shown  # a thread that exits is not an error
    assert FIRST not in capsys.readouterr().err


@pytest.mark.ac("AC-014-1")
@pytest.mark.usefixtures("logging_state", "far_from_utc")
def test_ac_014_1_log_lines_carry_the_time_in_utc() -> None:
    out = io.StringIO()
    setup_logging(Redactor([FIRST]), stream=out)

    logging.getLogger("some.library").warning("now")

    stamp = datetime.strptime(out.getvalue().split()[0], "%Y-%m-%dT%H:%M:%SZ")
    assert abs(datetime.now(UTC).replace(tzinfo=None) - stamp) < timedelta(minutes=1)
    assert time.localtime().tm_gmtoff == 9 * 3600


@pytest.mark.ac("AC-014-1")
@pytest.mark.usefixtures("logging_state")
def test_ac_014_1_text_written_past_the_log_is_masked(
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = io.StringIO()
    setup_logging(Redactor([FIRST]), stream=out)
    setup_logging(Redactor([FIRST]), stream=out)  # a second time changes nothing
    alone = logging.getLogger("mindo.test.alone")
    alone.propagate = False

    try:
        print(f"cannot connect with {FIRST}", file=sys.stderr)
        print(f"the answer is {FIRST}")
        sys.stderr.writelines([f"one {FIRST}\n", f"two {FIRST}\n"])
        try:
            fail_with(f"refused {FIRST}")
        except RuntimeError:
            traceback.print_exc()
        alone.warning("nobody listens to %s", FIRST)
    finally:
        alone.propagate = True

    written = capsys.readouterr()
    assert FIRST not in written.out + written.err + out.getvalue()
    assert "cannot connect with ***\none ***\ntwo ***\n" in written.err
    assert "RuntimeError: refused ***" in written.err
    assert written.out == "the answer is ***\n"
    assert "nobody listens to ***" in out.getvalue()
    assert sys.stderr.isatty() is False  # the rest of the stream is still there


EXITS_WITH_TEXT = """
import sys
from mindo.logs import setup_logging
from mindo.redact import Redactor
setup_logging(Redactor([sys.argv[1]]))
sys.exit("cannot connect with " + sys.argv[1])
"""


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_text_given_on_exit_is_masked() -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", EXITS_WITH_TEXT, FIRST],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 1
    assert done.stderr == "cannot connect with ***\n"
    assert done.stdout == ""


class Closed(io.StringIO):
    def write(self, text: str) -> int:
        raise OSError("the stream is gone")


@pytest.mark.ac("AC-014-1")
@pytest.mark.usefixtures("logging_state")
def test_ac_014_1_log_line_that_cannot_be_written_is_not_shown_elsewhere(
    capsys: pytest.CaptureFixture[str],
) -> None:
    setup_logging(Redactor([FIRST]), stream=Closed())

    logging.getLogger("some.library").warning("retrying with %s", FIRST)

    assert capsys.readouterr().err == "mindo: a log line could not be written\n"


FULL_FILE = """\
database_url: ${S01}
llm:
  - name: main
    url: https://llm.example.com/v1
    token: ${S02}
    model: my-model
mcp_servers:
  - name: wiki
    url: https://mcp.example.com/mcp
    token: ${S03}
    env:
      EXTRA: ${S04}
      OTHER: ${S05}
apis:
  - name: by-token
    base_url: https://api.example.com
    auth:
      type: bearer
      token: ${S06}
    endpoints:
      - method: GET
        path: /orders
  - name: by-header
    base_url: https://api.example.com
    auth:
      type: header
      header: X-Api-Key
      value: ${S07}
    endpoints:
      - method: GET
        path: /orders
  - name: by-password
    base_url: https://api.example.com
    auth:
      type: basic
      username: mindo
      password: ${S08}
    endpoints:
      - method: GET
        path: /orders
messengers:
  - name: work
    kind: slack
    bot_token: ${S09}
    app_token: ${S10}
resources:
  - name: shop
    repo: example-org/shop
    token: ${S11}
    check: make test
emergency_webhook: ${S12}
executor_hub:
  listen: 0.0.0.0:8443
  tls_cert: ./hub.crt
  tls_key: ./hub.key
executors:
  - name: office-pc
    token: ${S13}
"""
SECRET_SETTINGS = [
    "ApiAuth.password",
    "ApiAuth.token",
    "ApiAuth.value",
    "Config.database_url",
    "Config.emergency_webhook",
    "Executor.token",
    "Llm.token",
    "McpServer.env",
    "McpServer.token",
    "Messenger.app_token",
    "Messenger.bot_token",
    "Resource.token",
]


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_configuration_lists_every_secret_it_holds(tmp_path: Path) -> None:
    path = tmp_path / "mindo.yaml"
    path.write_text(FULL_FILE, encoding="utf-8")
    env = {f"S{number:02}": f"value-of-secret-{number:02}" for number in range(1, 14)}
    env["S01"] = DATABASE

    config = load_config(path, env=env)

    assert config.secret_values() == frozenset(env.values())
    # A secret setting added later has to be added to the file above as well.
    in_the_model = sorted(
        f"{model.__name__}.{name}"
        for model in Strict.__subclasses__()
        for name, info in model.model_fields.items()
        if "Secret" in repr(info.annotation)
    )
    assert in_the_model == SECRET_SETTINGS
    assert len(SECRET_SETTINGS) + 1 == len(env)
    said = " ".join(env.values()) + " db-pass@word-1"
    assert set(Redactor(config.secret_values()).text(said).split()) == {MASK}


def mode_of(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def too_slow(signal_number: int, frame: object) -> None:
    raise TimeoutError("still waiting after ten seconds")


@pytest.fixture
def no_hang() -> Iterator[None]:
    # Opening a pipe that nobody reads waits for ever; fail the test instead.
    before = signal.signal(signal.SIGALRM, too_slow)
    signal.alarm(10)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


@pytest.fixture(params=[0o000, 0o022, 0o077, 0o777], ids=lambda mask: f"umask {mask:03o}")
def umask(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[int]:
    # tmp_path is asked for so that it is made before the umask changes.
    before = os.umask(request.param)
    yield request.param
    os.umask(before)


@pytest.mark.ac("AC-014-6")
@pytest.mark.usefixtures("umask")
def test_ac_014_6_new_files_and_folders_are_for_this_account_only(tmp_path: Path) -> None:
    folder = private_dir(tmp_path / "artifacts" / "2026" / "12")
    write_private(folder / "report.pdf", b"%PDF-1.7")
    with open_private(folder / "large.bin") as out:
        out.write(b"first ")
        out.write(b"second")

    made = [tmp_path / "artifacts", tmp_path / "artifacts" / "2026", folder]
    assert [mode_of(path) for path in made] == [0o700, 0o700, 0o700]
    assert mode_of(folder / "report.pdf") == 0o600
    assert mode_of(folder / "large.bin") == 0o600
    assert (folder / "report.pdf").read_bytes() == b"%PDF-1.7"
    assert (folder / "large.bin").read_bytes() == b"first second"
    assert folder == tmp_path / "artifacts" / "2026" / "12"


@pytest.mark.ac("AC-014-6")
def test_ac_014_6_folders_that_were_there_above_are_left_alone(tmp_path: Path) -> None:
    tmp_path.chmod(0o755)

    private_dir(tmp_path / "profiles" / "work")

    assert mode_of(tmp_path) == 0o755
    assert mode_of(tmp_path / "profiles") == 0o700


@pytest.mark.ac("AC-014-6")
def test_ac_014_6_loose_file_or_folder_is_tightened(tmp_path: Path) -> None:
    folder = tmp_path / "artifacts"
    folder.mkdir()
    folder.chmod(0o755)
    report = folder / "report.pdf"
    report.write_bytes(b"the old report, longer than the new one")
    report.chmod(0o644)

    assert private_dir(folder) == folder
    write_private(report, b"new")

    assert mode_of(folder) == 0o700
    assert mode_of(report) == 0o600
    assert report.read_bytes() == b"new"


@pytest.mark.ac("AC-014-6")
def test_ac_014_6_link_is_not_followed(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_bytes(b"keep")
    elsewhere.chmod(0o644)
    (tmp_path / "report.pdf").symlink_to(elsewhere)
    (tmp_path / "dangling").symlink_to(tmp_path / "not-there")
    other = tmp_path / "other-folder"
    other.mkdir()
    other.chmod(0o755)
    (tmp_path / "profile").symlink_to(other, target_is_directory=True)

    with pytest.raises(FileRefused):
        write_private(tmp_path / "report.pdf", b"new")
    with pytest.raises(FileRefused):
        write_private(tmp_path / "dangling", b"new")
    with pytest.raises(FileRefused):
        private_dir(tmp_path / "profile")

    assert elsewhere.read_bytes() == b"keep"
    assert mode_of(elsewhere) == 0o644
    assert not (tmp_path / "not-there").exists()
    assert mode_of(other) == 0o755


@pytest.mark.ac("AC-014-6")
@pytest.mark.usefixtures("no_hang")
def test_ac_014_6_only_a_regular_file_or_a_folder_is_accepted(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / "folder").mkdir()
    (tmp_path / "plain").write_bytes(b"keep")

    started = time.monotonic()
    with pytest.raises(FileRefused):
        write_private(tmp_path / "pipe", b"new")
    with pytest.raises(FileRefused):
        write_private(tmp_path / "folder", b"new")
    with pytest.raises(FileRefused):
        private_dir(tmp_path / "plain")
    with pytest.raises(FileRefused):
        private_dir(tmp_path / "plain" / "below")
    # A pipe that someone reads opens without trouble; it is still not a file.
    reader = os.open(tmp_path / "pipe", os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(FileRefused):
            write_private(tmp_path / "pipe", b"new")
        assert os.read(reader, 10) == b""
    finally:
        os.close(reader)

    assert time.monotonic() - started < 2
    assert (tmp_path / "plain").read_bytes() == b"keep"


@pytest.mark.ac("AC-014-6")
def test_ac_014_6_nothing_is_made_loose_and_tightened_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With nothing able to change a mode, what is made has to be private from the start.
    monkeypatch.setattr(os, "chmod", lambda *args, **kwargs: None)
    monkeypatch.setattr(os, "fchmod", lambda *args, **kwargs: None)
    before = os.umask(0)
    try:
        folder = private_dir(tmp_path / "artifacts" / "2026")
        write_private(folder / "report.pdf", b"%PDF-1.7")
    finally:
        os.umask(before)

    assert mode_of(tmp_path / "artifacts") == 0o700
    assert mode_of(folder) == 0o700
    assert mode_of(folder / "report.pdf") == 0o600


@pytest.mark.ac("AC-014-6")
def test_ac_014_6_file_or_folder_of_another_account_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    theirs = tmp_path / "report.pdf"
    theirs.write_bytes(b"keep")
    theirs.chmod(0o666)
    folder = tmp_path / "profile"
    folder.mkdir()
    folder.chmod(0o777)
    someone_else = os.getuid() + 1
    monkeypatch.setattr(os, "geteuid", lambda: someone_else)

    with pytest.raises(FileRefused):
        write_private(theirs, b"new")
    with pytest.raises(FileRefused):
        private_dir(folder)

    assert theirs.read_bytes() == b"keep"
    assert mode_of(theirs) == 0o666
    assert mode_of(folder) == 0o777


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_head_of_a_long_text_is_that_of_the_whole_text_masked() -> None:
    rng = random.Random(11)
    for _ in range(300):
        secrets = [some_secret(rng) for _ in range(rng.randint(1, 3))]
        redactor = Redactor(secrets)
        pieces = []
        for _ in range(rng.randint(0, 40)):
            written = ENCODERS[rng.choice(list(ENCODERS))](rng.choice(secrets))
            pieces.append(rng.choice(["", "a", " some text ", "=" * rng.randint(1, 300)]) + written)
        text = "".join(pieces) + "tail" * rng.randint(0, 200)
        whole = redactor.text(text)
        for limit in (0, 1, rng.randint(2, 50), rng.randint(51, 2000), len(whole), len(whole) + 5):
            assert redactor.head(text, limit) == whole[:limit], (secrets, limit)


def seconds(work: Callable[[], object]) -> float:
    started = time.perf_counter()
    work()
    return time.perf_counter() - started


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_head_reads_only_as_far_as_it_has_to() -> None:
    redactor = Redactor([FIRST, AWKWARD, DATABASE])
    long_text = ("an ordinary line of a long text, " * 100 + FIRST + " ") * 5_000
    whole: list[str] = []

    # Measured against going through all of it, on the same machine at the same moment.
    all_of_it = seconds(lambda: whole.append(redactor.text(long_text)))
    as_text = seconds(lambda: redactor.head(long_text, 20_000))
    as_data = seconds(lambda: redactor.written({"body": long_text}, 20_000))

    assert redactor.head(long_text, 20_000) == whole[0][:20_000]
    assert FIRST not in redactor.head(long_text, 20_000)
    assert redactor.written({"body": long_text}, 20_000) == ('{"body": "' + whole[0])[:20_000]
    assert as_text < all_of_it / 10
    assert as_data < all_of_it / 10


class Counted:
    """Counts how often it is asked for its text."""

    def __init__(self) -> None:
        self.asked = 0

    def __str__(self) -> str:
        self.asked += 1
        return "counted"


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_data_is_gone_through_only_as_far_as_its_first_characters_take() -> None:
    rows = [{"id": number, "state": "paid"} for number in range(3_000)]
    far = Counted()

    shown = Redactor([FIRST, AWKWARD]).written({"rows": [*rows, far, *rows]}, 20_000)

    assert shown == json.dumps({"rows": rows})[:20_000]
    assert far.asked == 0


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_head_is_that_of_the_whole_text_wherever_a_secret_falls() -> None:
    # A secret written at its longest, many times as long as it is: every character
    # that is escaped at all as a numbered one, with zeros in front.
    signs = "p@ss w#rd!$%^*()"
    longest = numbered(signs, "&#x{:09x};")
    redactor = Redactor([signs])
    for shorter in range(12):
        for gap in range(0, 60, 5):
            text = f"{signs}," * shorter + "x" * gap + longest + " and the rest" * 30
            whole = redactor.text(text)
            at = 4 * shorter + gap  # where the long one stands once those before are hidden
            for limit in (at + 1, at + 2, at + 5, at + 20):
                assert redactor.head(text, limit) == whole[:limit], (shorter, gap, limit)


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_head_is_that_of_the_whole_text_after_many_masks() -> None:
    # Many long secrets in front, each three characters once hidden: what is shown then
    # comes from far into the text, further than head() reads at first.
    address = "ftp://u:pw-12345@h/"
    twice = quote(quote(address, safe=""), safe="")
    redactor = Redactor([address])
    for count in range(28, 36):
        for gap in range(0, 12, 3):
            text = f"{twice}," * count + "x" * gap + address + " and the rest" * 30
            whole = redactor.text(text)
            at = 4 * count + gap
            for limit in range(at - 3, at + 12, 2):
                assert redactor.head(text, limit) == whole[:limit], (count, gap, limit)


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("limit", [-1, -20_000])
def test_ac_014_1_head_of_no_characters_is_empty(limit: int) -> None:
    redactor = Redactor([FIRST])

    assert redactor.head(f"see {FIRST} here", limit) == ""
    assert redactor.written({"see": FIRST}, limit) == ""


SHAPES: dict[str, Callable[[str], Any]] = {
    "a value": lambda text: {"status": 401, "body": f"bad credentials: {text}"},
    "a key": lambda text: {text: 1},
    "deep inside": lambda text: {"rows": [[{"page": [f"<p>{text}</p>"]}]]},
    "a tuple": lambda text: ("x", text),
}
PASSWORDS = [
    AWKWARD,
    'Zq9"Kx7\\Lm2Pw4-vT8',
    "Tr&de\\Mark-2026x",
    'Lm2<Pw4"vT8-Kx7q',
    "tab\there-Zq9Kx7",
    "CORP\\svc-mindo:Winter2026",
]


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("encoder", ENCODERS)
def test_ac_014_1_secret_that_came_encoded_is_masked_in_data_before_it_is_written(
    encoder: str, shape: str
) -> None:
    # Writing data as JSON encodes every text in it once more. A secret that came encoded
    # already (a page that repeats a password, escaped) is encoded twice over by then.
    rng = random.Random(encoder + shape)
    for secret in [*PASSWORDS, *(some_secret(rng) for _ in range(10))]:
        came = SHAPES[shape](ENCODERS[encoder](secret))

        written = Redactor([secret, SECOND]).written(came, 10_000)

        masked = json.loads(json.dumps(SHAPES[shape](MASK)))
        assert json.loads(written) == masked, (secret, written)


def some_data(rng: random.Random, secrets: list[str], depth: int = 0) -> Any:
    kinds = ["text", "text", "number", "other", "list", "tuple", "mapping", "mapping"]
    kind = rng.choice(kinds if depth < 4 else kinds[:4])
    written = ENCODERS[rng.choice(list(ENCODERS))](rng.choice(secrets))
    if kind == "text":
        return rng.choice(["", "ok", written, f"see {written} here", "=" * rng.randint(1, 300)])
    if kind == "number":
        return rng.choice([0, 7, -1.5, True, None, 10**30])
    if kind == "other":
        return rng.choice(
            [written.encode(), {written}, deque([written]), Path("orders") / "x", Unprintable()]
        )
    items = [some_data(rng, secrets, depth + 1) for _ in range(rng.randint(0, 5))]
    if kind == "mapping":
        return {f"{number} {rng.choice(['', written])}": item for number, item in enumerate(items)}
    return items if kind == "list" else tuple(items)


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_first_characters_of_written_data_are_those_of_all_of_it_masked() -> None:
    rng = random.Random(12)
    for _ in range(300):
        secrets = [some_secret(rng) for _ in range(rng.randint(1, 3))]
        redactor = Redactor(secrets)
        value = [some_data(rng, secrets) for _ in range(rng.randint(1, 6))]
        # Hidden value by value, written by json.dumps, and hidden once more as text.
        as_json = json.dumps(redactor.data(value), ensure_ascii=False, default=str)
        whole = redactor.text(as_json)
        for limit in (0, 1, rng.randint(2, 50), rng.randint(51, 2000), len(whole), len(whole) + 5):
            assert redactor.written(value, limit) == whole[:limit], (secrets, limit)


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_written_data_stays_data_whatever_is_in_it() -> None:
    redactor = Redactor(["4155550134", FIRST])
    nested: Any = "the innermost"
    for _ in range(150):
        nested = [nested]
    came = {
        "phone": 4155550134,
        "longer": [9941555501341],
        4155550134: "a key that is a number",
        "raw": f"x {FIRST} y".encode(),
        "object": Unprintable(),
        "nothing": None,
        "yes": True,
        "not a number": float("nan"),
        "nested": nested,
    }

    written = json.loads(redactor.written(came, 10_000))

    assert written["phone"] == MASK
    assert written["longer"] == [f"99{MASK}1"]
    assert written[MASK] == "a key that is a number"
    assert written["raw"] == "b'x *** y'"
    assert written["object"] == "(a value that cannot be shown)"
    assert (written["nothing"], written["yes"]) == (None, True)
    assert written["not a number"] != written["not a number"]
    assert "(nested too deeply to show)" in json.dumps(written["nested"])
    assert "the innermost" not in json.dumps(written["nested"])
    # JSON has no key that is a tuple: json.dumps refuses one, and so does this.
    with pytest.raises(TypeError):
        redactor.written({("a", "b"): 1}, 10_000)


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_data_nested_too_deeply_in_mappings_is_cut_when_written() -> None:
    nested: Any = {"innermost": FIRST}
    for _ in range(150):
        nested = {"inside": nested}

    written = Redactor([SECOND]).written(nested, 10_000)

    depth = 0
    inside = json.loads(written)
    while isinstance(inside, dict):
        depth += 1
        inside = inside["inside"]
    assert (depth, inside) == (100, "(nested too deeply to show)")
    assert FIRST not in written


def masked_one_place_at_a_time(text: str, secret: str) -> str:
    """The text with the secret masked wherever it stands, worked out the slow way: every
    place looked at in turn, one that overlaps or touches the one before sharing its mask."""
    masked: list[list[int]] = []
    for at in range(len(text)):
        if text.startswith(secret, at):
            if masked and at <= masked[-1][1]:
                masked[-1][1] = at + len(secret)
            else:
                masked.append([at, at + len(secret)])
    shown: list[str] = []
    done = 0
    for start, end in masked:
        shown += [text[done:start], MASK]
        done = end
    return "".join([*shown, text[done:]])


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("secret", ["00000000", "abababab", "aabaabaab", "xyxyxyxyx-1"])
def test_ac_014_1_secret_that_runs_into_itself_is_masked_as_far_as_it_goes(secret: str) -> None:
    redactor = Redactor([secret])
    rng = random.Random(secret)
    units = [secret[0], secret[:2], secret[:3], secret, secret[1:], "-", " "]
    for _ in range(400):
        text = "".join(rng.choice(units) for _ in range(rng.randint(0, 30)))

        assert redactor.text(text) == masked_one_place_at_a_time(text, secret), text


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_long_run_of_one_character_does_not_take_the_memory() -> None:
    # A secret of one character repeated stands at every place of a long run of it.
    redactor = Redactor(["00000000", "abababab", "!!!!!!!!"])
    run = "0" * 2_000_000 + " " + "ab" * 1_000_000 + " " + "!" * 1_000_000

    tracemalloc.start()
    try:
        whole = redactor.text(f"see {run} here")
        head = redactor.head(f"see {run} here", 20_000)
        _, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert whole == head == "see *** *** *** here"
    assert most < 60_000_000  # the text itself is five million characters


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_long_run_of_a_sign_takes_no_longer_than_one_of_a_letter() -> None:
    # A sign can be written in several ways, which are looked for with patterns. A run of
    # it is not gone through place by place for each of them.
    letters, signs = Redactor(["aaaaaaaa"]), Redactor(["!!!!!!!!"])
    shown: list[str] = []

    of_a_letter = seconds(lambda: shown.append(letters.text("see " + "a" * 600_000 + " here")))
    of_a_sign = seconds(lambda: shown.append(signs.text("see " + "!" * 600_000 + " here")))

    assert shown == ["see *** here", "see *** here"]
    assert of_a_sign < 50 * of_a_letter + 0.05


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_secret_that_runs_on_in_another_writing_is_masked_to_its_end() -> None:
    # A long run of the secret as it is, and right after it the secret going on in an
    # encoding: the end of the run and what follows are one more place of the secret.
    redactor = Redactor(["!!!!!!!!"])
    for run in range(8, 400, 7):
        for more in range(1, 8):
            text = "see " + "!" * run + "%21" * more + " here"

            assert redactor.text(text) == "see *** here", (run, more)
            assert redactor.head(text, 12) == "see *** here", (run, more)


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_two_redactors_as_one_hide_the_secrets_of_both() -> None:
    ours, theirs = Redactor([FIRST, "abcdefgh-1"]), Redactor([SECOND, "efgh-1-xyz"])

    both = ours.also(theirs)

    assert both.text(f"{FIRST} and {SECOND}") == "*** and ***"
    # One after the other, the first mask would leave "-xyz" of the second secret.
    assert both.text("see abcdefgh-1-xyz here") == "see *** here"
    assert theirs.text(ours.text("see abcdefgh-1-xyz here")) == "see ***-xyz here"
    assert repr(both) == "Redactor(4 secrets)"
    assert ours.text(SECOND) == SECOND


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_numbered_character_is_found_with_a_few_zeros_in_front() -> None:
    redactor = Redactor(["a&b-secret"])

    assert redactor.text("see a&#00000038;b-secret end") == "see *** end"
    assert redactor.text("see a&#x00000026;b-secret end") == "see *** end"
    # More zeros than anything writes are not looked for: a secret has to end somewhere.
    many = "see a&#" + "0" * 40 + "38;b-secret end"
    assert redactor.text(many) == many

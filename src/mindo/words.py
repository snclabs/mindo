"""Messages that are one of a few agreed phrases, and nothing besides."""

import re
import unicodedata
from collections.abc import Sequence

_MINDO = "@mindo"
# What may stand around a phrase without making it another one.
_AROUND = " .,:;!?~…。、"


def _plain(text: str) -> str:
    # People do not agree on where a space goes: it makes no difference.
    shown = "".join(unicodedata.normalize("NFKC", text).casefold().split())
    return shown.strip(_AROUND)


def is_all(text: str, phrases: Sequence[str], mentions_mindo: bool) -> bool:
    """Whether the whole message is one of the phrases. Where mindo is mentioned, that
    mention before or after it does not count."""
    said = _plain(text)
    if mentions_mindo:
        said = _plain(said.removeprefix(_MINDO).removesuffix(_MINDO))
    return bool(said) and said in {_plain(one) for one in phrases}


GO_ON = ("계속", "계속해", "계속해 줘", "계속 진행", "continue")
NO_MORE = ("그만", "그만해", "그만해 줘")


def is_answer_to_approval(text: str) -> bool:
    """Whether a message could be taken for the answer of an approver."""
    return re.fullmatch(r"(승인|거절)\d*", _plain(text)) is not None

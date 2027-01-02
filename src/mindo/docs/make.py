"""Making a file, and looking at it before it counts as made."""

import logging
from dataclasses import dataclass

from mindo.docs.check import Problem, amiss
from mindo.docs.kinds import MAKERS
from mindo.docs.spec import Broken, Document

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Made:
    """A file, and what is wrong with it: nothing, or it goes nowhere."""

    content: bytes
    amiss: tuple[Problem, ...] = ()


def make(kind: str, document: Document) -> Made:
    """Raises Broken when the document cannot be one of that kind."""
    maker = MAKERS[kind]
    if not maker.notes and any(one.notes for one in document.sections):
        raise Broken(f"a {kind} file has no notes: leave them out, or make them a paragraph")
    try:
        content = maker.make(document)
    except Broken:
        raise
    except Exception as error:
        _LOG.warning("a %s file cannot be made: %s", kind, type(error).__name__)
        return Made(b"", (Problem("not_made", f"{type(error).__name__}: {error}"[:300]),))
    try:
        seen = maker.open(content)
    except Exception as error:
        return Made(content, (Problem("not_opened", f"{type(error).__name__}: {error}"[:300]),))
    return Made(content, tuple(amiss(seen, document.texts())))

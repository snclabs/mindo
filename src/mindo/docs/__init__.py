"""Documents: made from a description of what is in them, and looked at again before anybody
gets them. Nothing the LLM writes is run."""

from mindo.docs.check import Problem
from mindo.docs.kinds import MAKERS, Maker, instead_of, kind_of
from mindo.docs.make import Made, make
from mindo.docs.names import file_name
from mindo.docs.spec import Broken, Document, read

__all__ = [
    "MAKERS",
    "Broken",
    "Document",
    "Made",
    "Maker",
    "Problem",
    "file_name",
    "instead_of",
    "kind_of",
    "make",
    "read",
]

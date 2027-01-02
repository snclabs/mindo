"""The kinds of files that can be made."""

from collections.abc import Callable
from dataclasses import dataclass

from mindo.docs import docx, pdf, pptx, text, xlsx
from mindo.docs.check import Seen
from mindo.docs.spec import Document


@dataclass(frozen=True)
class Maker:
    """One kind of file: how it is made, and how it is opened again."""

    make: Callable[[Document], bytes]
    open: Callable[[bytes], Seen]
    notes: bool = False  # whether it has a place for the notes of whoever presents it
    sheets: bool = False  # whether it works out formulas, and shows numbers as it is told


# By the ending of the file, in the order in which they are named to people.
MAKERS: dict[str, Maker] = {
    "pdf": Maker(pdf.make_pdf, pdf.open_pdf),
    "docx": Maker(docx.make_docx, docx.open_docx),
    "pptx": Maker(pptx.make_pptx, pptx.open_pptx, notes=True),
    "xlsx": Maker(xlsx.make_xlsx, xlsx.open_xlsx, sheets=True),
    "md": Maker(text.make_md, text.open_md),
    "csv": Maker(text.make_csv, text.open_csv),
    "txt": Maker(text.make_txt, text.open_txt),
    "html": Maker(text.make_html, text.open_html),
}
_ALSO = {
    "markdown": "md",
    "마크다운": "md",
    "text": "txt",
    "plain text": "txt",
    "텍스트": "txt",
    "htm": "html",
    "powerpoint": "pptx",
    "파워포인트": "pptx",
    "excel": "xlsx",
    "엑셀": "xlsx",
    "word": "docx",
    "워드": "docx",
    "한글": "hwp",
    "아래한글": "hwp",
    "아래아한글": "hwp",
}
# What does best in place of a kind that cannot be made.
_INSTEAD = {
    "hwp": "docx",
    "hwpx": "docx",
    "doc": "docx",
    "odt": "docx",
    "rtf": "docx",
    "pages": "docx",
    "xls": "xlsx",
    "ods": "xlsx",
    "numbers": "xlsx",
    "tsv": "csv",
    "ppt": "pptx",
    "odp": "pptx",
    "key": "pptx",
}


def kind_of(wanted: str) -> str:
    """The kind that is meant, however it is written; it may be one that cannot be made."""
    name = wanted.strip().lower().lstrip(".").removeprefix("ms ").removeprefix("microsoft ")
    for one in ("파일", "문서", "file", "document"):
        name = name.removesuffix(one).strip() or name
    return _ALSO.get(name, name)


def instead_of(kind: str) -> str:
    """The kind to offer for one that cannot be made."""
    for one in (_INSTEAD.get(kind, "pdf"), "pdf"):
        if one in MAKERS:
            return one
    return "html"

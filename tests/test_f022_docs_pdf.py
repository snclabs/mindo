"""PDF documents."""

import io
import random
import subprocess
import sys
import unicodedata
from importlib.resources import files
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas
from test_f021_docs_common import NASTY, REPORT, SAID, Writing, postgres, world  # noqa: F401

from mindo import docs
from mindo.docs import MAKERS, Broken, Maker, make, pdf, read

FONTS = files("mindo.docs") / "fonts"


def shown(content: bytes) -> str:
    """The text of the pages as another reading of them gives it."""
    return "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(content)).pages)


def squeezed(text: str) -> str:
    return "".join(unicodedata.normalize("NFC", text).split())


@pytest.mark.docker
@pytest.mark.ac("AC-010-1")
async def test_ac_010_1_pdf_comes_into_the_thread(world: Writing) -> None:  # noqa: F811
    thread = await world.asked("@mindo 주문 현황을 PDF 로 줘")
    await world.makes(
        ("doc_create", {"kind": "PDF", "name": "주문 현황", **REPORT}),
        ("send_file", {"file": "주문 현황.pdf", "text": "여기요"}),
    )
    assert ("C1", thread, "여기요", ["주문 현황.pdf"]) in world.played.sent
    (path,) = world.files()
    content = path.read_bytes()
    assert content.startswith(b"%PDF-")
    said = shown(content)
    for words in ("주간 주문 현황", "요약", SAID, "첫째", "연필", "지우개 | 큰 것", "4.5"):
        assert squeezed(words) in squeezed(said)
    about = PdfReader(io.BytesIO(content)).metadata
    assert about is not None and about.title == "주간 주문 현황"


def without_what_the_font_lacks(text: str) -> str:
    return "".join(char for char in text if ord(char) < 0x0300 or "가" <= char <= "힣")


@pytest.mark.ac("AC-010-1")
@pytest.mark.parametrize("words", NASTY)
def test_ac_010_1_words_are_shown_as_they_are(words: str) -> None:
    words = without_what_the_font_lacks(unicodedata.normalize("NFC", words))
    section = {
        "heading": words,
        "paragraphs": [words],
        "bullets": [words],
        "table": {"columns": [words, "b"], "rows": [[words, 1]]},
    }
    made = make("pdf", read({"title": words, "sections": [section]}))
    assert made.amiss == ()
    assert squeezed(shown(made.content)).count(squeezed(words)) >= 6


def fonts_of(content: bytes) -> set[tuple[str, bool]]:
    found = set()
    for page in PdfReader(io.BytesIO(content)).pages:
        resources: Any = page["/Resources"]
        for one in resources["/Font"].values():
            about = one.get_object().get("/FontDescriptor")
            within = about is not None and "/FontFile2" in about.get_object()
            found.add((one.get_object()["/BaseFont"].partition("+")[2], within))
    return found


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_every_font_is_in_the_file() -> None:
    made = make("pdf", read(REPORT))
    assert made.amiss == ()
    assert fonts_of(made.content) == {("NotoSansKR-Regular", True), ("NotoSansKR-Bold", True)}


def spoiled(monkeypatch: pytest.MonkeyPatch, spoil: Any) -> list[str]:
    real = MAKERS["pdf"]
    monkeypatch.setitem(docs.MAKERS, "pdf", Maker(lambda one: spoil(real.make(one)), real.open))
    return [str(one) for one in make("pdf", read(REPORT)).amiss]


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_font_that_is_not_in_the_file_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    def without_font(content: bytes) -> bytes:
        writer = PdfWriter(clone_from=io.BytesIO(content))
        for page in writer.pages:
            resources: Any = page["/Resources"]
            for one in resources["/Font"].values():
                del one.get_object()["/FontDescriptor"].get_object()["/FontFile2"]
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()

    told = spoiled(monkeypatch, without_font)
    assert told and all("NotoSansKR" in one and "not in the file" in one for one in told)


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_font_of_the_reader_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    def with_another(content: bytes) -> bytes:
        out = io.BytesIO()
        canvas = Canvas(out)
        canvas.drawString(100, 100, "plain")
        canvas.save()
        writer = PdfWriter(clone_from=io.BytesIO(content))
        writer.append(io.BytesIO(out.getvalue()))
        whole = io.BytesIO()
        writer.write(whole)
        return whole.getvalue()

    assert spoiled(monkeypatch, with_another) == ["the font Helvetica is not in the file"]


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("how", ["cut", "empty", "no page", "page lost", "not read as text"])
def test_ac_010_5_broken_pdf_is_found(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    def spoil(content: bytes) -> bytes:
        if how == "cut":
            return content[: len(content) // 2]
        if how == "empty":
            return b""
        writer = PdfWriter(clone_from=io.BytesIO(content))
        if how == "not read as text":  # the letters are drawn, and nobody can tell which
            for page in writer.pages:
                resources: Any = page["/Resources"]
                for one in resources["/Font"].values():
                    one.get_object().pop(NameObject("/ToUnicode"), None)
        else:
            writer = PdfWriter()
            if how == "page lost":
                writer.add_blank_page(100, 100)
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()

    assert spoiled(monkeypatch, spoil)


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("words,named", [("좋아요 👍", "U+1F44D"), ("ภาษาไทย", "U+0E20")])
def test_ac_010_5_what_would_be_a_box_is_told_before(words: str, named: str) -> None:
    for given in (
        {"title": words, "sections": []},
        {"sections": [{"table": {"columns": ["a"], "rows": [[words]]}}]},
    ):
        with pytest.raises(Broken) as error:
            make("pdf", read(given))
        assert named in str(error.value)


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_signs_that_show_nothing_are_no_loss() -> None:
    words = f"가{chr(0x200B)}나{chr(0xFE0F)} ☎{chr(0xFE0E)} {chr(0xAD)}다"
    table = {"columns": ["a"], "rows": [[words]]}
    given = {"title": words, "sections": [{"paragraphs": [words], "table": table}]}
    made = make("pdf", read(given))
    assert made.amiss == ()
    assert squeezed(shown(made.content)).count("가나☎다") == 3


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_long_table_goes_on_with_its_head_on_every_page() -> None:
    rows = [[f"상품 {number}", number, "메모"] for number in range(300)]
    table = {"columns": ["상품명", "수량", "비고"], "rows": rows}
    made = make("pdf", read({"sections": [{"table": table}]}))
    assert made.amiss == ()
    pages = [page.extract_text() for page in PdfReader(io.BytesIO(made.content)).pages]
    assert len(pages) > 3
    assert all("상품명" in page for page in pages)


def pieces(content: bytes) -> list[list[tuple[float, float, float, str]]]:
    """Of every page what is drawn there: how high, from where to where, and what."""
    found = []
    for page in PdfReader(io.BytesIO(content)).pages:
        drawn: list[tuple[float, float, float, str]] = []

        def note(text: str, cm: Any, tm: Any, font: Any, size: Any, into: Any = drawn) -> None:
            words = text.strip(" " + chr(10))
            if not words:
                return
            begin = tm[4] * cm[0] + cm[4]
            name = font["/BaseFont"].partition("+")[2]
            lines = [stringWidth(one, name, size) for one in words.split(chr(10))]
            into.append((round(tm[5] * cm[3] + cm[5]), begin, begin + max(lines), words))

        page.extract_text(visitor_text=note)
        found.append(drawn)
    return found


@pytest.mark.ac("AC-010-1")
@pytest.mark.parametrize("columns", [2, 4, 7, 18])
@pytest.mark.parametrize(
    "cell",
    ["설명이 꽤 깁니다 https://x.kr/" + "a" * 120, "1,234,567", "가 나", "조금 긴 설명 " * 4],
)
def test_ac_010_1_nothing_sticks_out_or_covers_another(columns: int, cell: str) -> None:
    table = {"columns": [f"열 {n}" for n in range(columns)], "rows": [[cell] * columns] * 2}
    made = make("pdf", read({"sections": [{"table": table, "paragraphs": ["긴" * 500]}]}))
    assert made.amiss == ()
    reader = PdfReader(io.BytesIO(made.content))
    for page, drawn in zip(reader.pages, pieces(made.content), strict=True):
        assert drawn and min(begin for _, begin, _, _ in drawn) >= 50
        assert max(end for _, _, end, _ in drawn) <= float(page.mediabox.width) - 50
        for (high, _, end, one), (other, begin, _, next_one) in pairwise(sorted(drawn)):
            assert high != other or end <= begin + 0.5, (one, next_one)
        assert (page.mediabox.width > page.mediabox.height) == (columns > 6)


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("gap", [*range(0x2000, 0x200B), 0x202F, 0x205F, 0x1680, 0x3000, 0xA0])
def test_ac_010_5_every_gap_is_a_gap_and_no_box(gap: int) -> None:
    for words in (f"12.5{chr(gap)}%", f"1,000{chr(gap)}", f"{chr(gap)}원", chr(gap)):
        table = {"columns": ["가", "나"], "rows": [[words, 1]]}
        given = {"title": f"제목{words}", "sections": [{"paragraphs": [words], "table": table}]}
        made = make("pdf", read(given))
        assert made.amiss == ()
        assert chr(0) not in shown(made.content)


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_box_in_the_file_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    def with_box(content: bytes) -> bytes:
        out = io.BytesIO()
        canvas = Canvas(out, initialFontName="NotoSansKR-Regular")
        canvas.setFont("NotoSansKR-Regular", 10)
        canvas.drawString(100, 100, chr(0x2009))
        canvas.save()
        writer = PdfWriter(clone_from=io.BytesIO(content))
        writer.append(io.BytesIO(out.getvalue()))
        whole = io.BytesIO()
        writer.write(whole)
        return whole.getvalue()

    assert spoiled(monkeypatch, with_box) == ["characters are shown as boxes in it"]


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_columns_are_as_wide_as_their_longest_words_want() -> None:
    """Wherever in the table these are."""
    rows = [[number, ""] for number in range(400)]
    rows[350][1] = "한참 뒤에 나오는 긴 비고입니다. " * 15
    made = make("pdf", read({"sections": [{"table": {"columns": ["번호", "비고"], "rows": rows}}]}))
    assert made.amiss == ()
    notes = [one for page in pieces(made.content) for one in page if "한참 뒤에" in one[3]]
    assert max(end - begin for _, begin, end, _ in notes) > 300


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_gaps_between_words_are_kept() -> None:
    words = "이름    값" + chr(10) + "가       1"
    table = {"columns": ["a"], "rows": [[words], ["이름    값"]]}
    made = make("pdf", read({"sections": [{"paragraphs": [words], "table": table}]}))
    assert made.amiss == ()
    text = shown(made.content).replace(chr(0xA0), " ")
    assert text.count("이름    값") == 3 and text.count("가       1") == 2


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("words", [chr(0x1F195), "ᄒᆞᆫ글", "x" + chr(0x301)])
def test_ac_010_5_what_would_fall_apart_is_told_before(words: str) -> None:
    with pytest.raises(Broken, match="cannot show these characters"):
        make("pdf", read({"title": words, "sections": []}))


@pytest.mark.ac("AC-010-1")
@pytest.mark.parametrize(
    "table,says",
    [
        ({"columns": ["a"] * 30, "rows": []}, "columns at most"),
        ({"columns": ["a"], "rows": [[1]] * 10_001}, "rows at most"),
        ({"columns": ["a"], "rows": [["긴 글 " * 4_000]]}, "higher than a page"),
    ],
)
def test_ac_010_1_table_that_fits_no_page_is_told(table: Any, says: str) -> None:
    with pytest.raises(Broken, match=says):
        make("pdf", read({"sections": [{"table": table}]}))


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_number_of_the_page_is_no_part_of_the_words() -> None:
    document = read({"sections": [{"paragraphs": ["끝없이 이어지는 글 " * 1_500]}]})
    made = make("pdf", document)
    assert made.amiss == ()
    pages = PdfReader(io.BytesIO(made.content)).pages
    assert len(pages) > 2
    assert all(str(number) in page.extract_text().split() for number, page in enumerate(pages, 1))


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_fonts_come_with_their_licence() -> None:
    names = {one.name for one in FONTS.iterdir()}
    assert {"NotoSansKR-Regular.ttf", "NotoSansKR-Bold.ttf", "OFL.txt"} <= names
    assert "SIL OPEN FONT LICENSE Version 1.1" in (FONTS / "OFL.txt").read_text("utf-8")


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("words", ["가\t나", "\t가", "가\t", "a\tb " * 60])
def test_ac_010_5_tab_is_a_gap_and_no_box(words: str) -> None:
    section = {
        "heading": words,
        "paragraphs": [words],
        "bullets": [words],
        "table": {"columns": [words, "b"], "rows": [[words, 1]]},
    }
    made = make("pdf", read({"title": words, "sections": [section]}))
    assert made.amiss == ()
    assert "\x00" not in shown(made.content)


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_random_documents_pass_their_check() -> None:
    """What is well made is not to be refused."""
    rng = random.Random(3)
    letters = (
        "가나다라마바사 아자차카타파하 abc XYZ 0123 .,;:!?()[]{}<>&'\"/\\*_-+=~%#@ …·①㎡₩→\n\t"
    )

    def words(most: int) -> str:
        return "".join(rng.choices(letters, k=rng.randrange(1, most)))

    for _ in range(40):
        columns = rng.randrange(1, 6)
        cells = [words(60), words(300), rng.random(), rng.randrange(9_999), None, True]
        rows = [[rng.choice(cells) for _ in range(columns)] for _ in range(rng.randrange(25))]
        section = {
            "heading": words(80),
            "paragraphs": [words(900) for _ in range(3)],
            "bullets": [words(200) for _ in range(3)],
            "table": {"columns": [words(12) for _ in range(columns)], "rows": rows},
        }
        made = make("pdf", read({"title": words(90), "sections": [section] * 2}))
        assert made.amiss == ()


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_lines_keep_their_indentation() -> None:
    words = "def f():\n    return 1"
    section = {"paragraphs": [words], "table": {"columns": ["a"], "rows": [[words]]}}
    content = make("pdf", read({"sections": [section]})).content
    places: dict[str, list[float]] = {}

    def note(text: str, cm: Any, tm: Any, font: Any, size: Any) -> None:
        for one in ("def", "return"):
            if one in text:
                lead = len(text) - len(text.lstrip())
                places.setdefault(one, []).append(lead)

    PdfReader(io.BytesIO(content)).pages[0].extract_text(visitor_text=note)
    assert len(places["return"]) == 2
    assert all(here > there for here, there in zip(places["return"], places["def"], strict=True))


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_part_of_pillow_that_can_crash_is_not_used() -> None:
    """CVE-2026-137940 is passed over when the packages are audited, as there is no release
    without it yet, and nothing here uses ImageMath. Should that change, this has to."""
    given = {"title": "가", "sections": [{"table": {"columns": ["a"], "rows": [["b"]]}}]}
    program = (
        "import sys, pkgutil, importlib, mindo\n"
        "for one in pkgutil.walk_packages(mindo.__path__, 'mindo.'):\n"
        "    if not one.name.endswith('__main__'): importlib.import_module(one.name)\n"
        "from mindo.docs import MAKERS, make, read\n"
        f"for kind in MAKERS:\n    assert make(kind, read({given!r} if kind != 'csv' else"
        " {'sections': " + repr(given["sections"]) + "})).amiss == ()\n"
        "assert 'PIL.ImageMath' not in sys.modules\n"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", program], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr[-2_000:]
    source = Path(str(files("mindo")))
    assert not [one for one in source.rglob("*.py") if "ImageMath" in one.read_text("utf-8")]


def broken_in_two(content: bytes, words: set[str]) -> set[str]:
    """The words that stand on no line as a whole."""
    lines = shown(content).replace(chr(0xA0), " ").splitlines()
    there = {word for line in lines for word in line.split()}
    return {word for word in words if word not in there}


@pytest.mark.ac("AC-010-1")
@pytest.mark.parametrize("others", [19, 25, 400])
@pytest.mark.parametrize("note", ["해당없음", "미확정 상태라서 다음 달에 다시 확인함", "가" * 70])
def test_ac_010_1_no_number_is_broken_in_two(others: int, note: str) -> None:
    """It would be read as another one. Numbers look short beside Korean, and are not."""
    numbers = ["12,345,678", "8,765,432원", "SKU-1002W", "2027-01-02", "1234567"]
    rows = [["해당없음", "해당없음", note] for _ in range(others)]
    rows += [[one, one, one] for one in numbers]
    table = {"columns": ["거래처", "미수금", "비고"], "rows": rows}
    made = make("pdf", read({"sections": [{"table": table}]}))
    assert made.amiss == ()
    assert broken_in_two(made.content, {*numbers, "해당없음"}) == set()


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_number_is_whole_or_it_is_told_that_there_is_no_room() -> None:
    rng = random.Random(11)
    refused = 0
    for _ in range(60):
        columns = rng.randrange(2, 20)
        words = [
            "해당없음",
            "긴 설명이 들어가는 칸입니다 여러 낱말로",
            "승인",
            "",
            "Approved by finance",
        ]
        numbers = {
            rng.choice(["{:,}", "총{:,}원", "약{:,}만원", "김({})", "제2027-{}호"]).format(
                rng.randrange(10 ** rng.randrange(1, 10))
            )
            for _ in range(40)
        }
        pool = [*words, *sorted(numbers)]
        rows = [[rng.choice(pool) for _ in range(columns)] for _ in range(rng.randrange(1, 40))]
        table = {"columns": [f"항목 {n}" for n in range(columns)], "rows": rows}
        try:
            made = make("pdf", read({"sections": [{"table": table}]}))
        except Broken as error:
            assert "broken in two" in str(error) and columns > 10
            refused += 1
            continue
        assert made.amiss == ()
        used = {cell for row in rows for cell in row} & numbers
        assert broken_in_two(made.content, used) == set()
    assert refused < 30


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("sign", [0x20DD, 0x20DE, 0x20E3])
def test_ac_010_5_sign_around_another_is_told_before(sign: int) -> None:
    with pytest.raises(Broken, match="cannot show these characters"):
        make("pdf", read({"title": "1" + chr(sign), "sections": []}))


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_code_is_whole_beside_columns_that_want_all_the_room() -> None:
    code = "ABCD-2027-0102-XYZ-99"
    long = "긴 설명이 들어가는 칸입니다 여러 낱말로 이어집니다 " * 8
    table = {"columns": ["코드", *"가나다라마"], "rows": [[code, *[long] * 5]] * 3}
    made = make("pdf", read({"sections": [{"table": table}]}))
    assert made.amiss == ()
    assert broken_in_two(made.content, {code}) == set()


@pytest.mark.ac("AC-010-1")
@pytest.mark.parametrize(
    "name,cell,broad",
    [
        ("열", "ABCDEF-20270102-99", True),
        ("아주 긴 이름의 열 제목 하나", 1, True),
        ("열", "ABC-2027", False),
    ],
)
def test_ac_010_1_page_is_turned_where_that_keeps_words_whole(
    name: str, cell: Any, broad: bool
) -> None:
    table = {"columns": [f"{name} {n}" for n in range(6)], "rows": [[cell] * 6]}
    made = make("pdf", read({"sections": [{"table": table}]}))
    (page,) = PdfReader(io.BytesIO(made.content)).pages
    assert (page.mediabox.width > page.mediabox.height) == broad
    assert broken_in_two(made.content, {str(cell)}) == set()


WIDE = "".join(chr(ord(one) + 0xFEE0) for one in "12,345,678")
CONTRACT = ["번호", "계약명", "거래처", "담당", "계약일", "금액", "상태", "비고", "연락처"]


@pytest.mark.ac("AC-010-1")
@pytest.mark.parametrize("columns", [8, 9])
@pytest.mark.parametrize(
    "amount",
    [
        "   411,111,111",
        "계약 후\n   411,111,111",
        "총1,234,567,890원",
        "약12,345,678만원",
        "12,345,678원(예상)",
        "2027년1월15일",
        "-12,345,678",
        "₩12,345,678",
    ],
)
def test_ac_010_1_number_is_whole_whatever_stands_around_it(columns: int, amount: str) -> None:
    person = "홍길동(010-1234-5678)"
    rows = [
        [
            n,
            "사무실 이전 설계 용역 계약",
            "한빛상사",
            person,
            "2027-01-02",
            amount,
            "진행 중",
            "",
            person,
        ]
        for n in range(12)
    ]
    table = {"columns": CONTRACT[:columns], "rows": [row[:columns] for row in rows]}
    made = make("pdf", read({"sections": [{"table": table}]}))
    assert made.amiss == ()
    assert broken_in_two(made.content, {person, "2027-01-02", *amount.split()}) == set()


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_lines_are_looked_at_whatever_was_reckoned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should the widths be wrong, there is no file, and not one with a broken number."""
    monkeypatch.setattr(pdf, "_widths", lambda wide, *_: [40.0] * len(wide))
    numbers = {"columns": ["a", "b"], "rows": [["12,345,678", "1"]]}
    with pytest.raises(Broken, match="broken in two"):
        make("pdf", read({"sections": [{"table": numbers}]}))
    words = {"columns": ["a", "b"], "rows": [["가나다라마바사아자차카타파하", "1"]]}
    assert make("pdf", read({"sections": [{"table": words}]})).amiss == ()


@pytest.mark.ac("AC-010-1")
@pytest.mark.parametrize("gap", ["", "     "])
def test_ac_010_1_numbers_get_their_room_before_words_do(gap: str) -> None:
    """A table that has room for its numbers is made, though its words have to be broken."""
    number = "총1,234,567,890원(예상)"
    row = [*[f"{gap}{number} 지급하기로 함"] * 3, *["가" * 24 + " 설명"] * 9]
    table = {"columns": [f"열{n}" for n in range(12)], "rows": [row] * 2}
    made = make("pdf", read({"sections": [{"table": table}]}))
    assert made.amiss == ()
    assert broken_in_two(made.content, {number}) == set()


@pytest.mark.ac("AC-010-1")
@pytest.mark.parametrize("rows", [5, 35, 100])
def test_ac_010_1_table_begins_right_below_its_heading(rows: int) -> None:
    table = {"columns": ["거래처", "금액"], "rows": [["한빛상사", "12,345,678원"]] * rows}
    sections = [{"paragraphs": ["짧은 요약입니다."]}, {"heading": "거래처별", "table": table}]
    made = make("pdf", read({"title": "보고", "sections": sections}))
    first = PdfReader(io.BytesIO(made.content)).pages[0].extract_text()
    assert "거래처별" in first and first.count("한빛상사") >= min(rows, 25)


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_heading_does_not_stand_alone_at_the_end_of_a_page() -> None:
    for lines in range(20, 32):
        sections = [
            {"paragraphs": ["줄"] * lines},
            {"heading": "새로운 절", "paragraphs": ["그 아래의 글"]},
        ]
        made = make("pdf", read({"sections": sections}))
        for page in PdfReader(io.BytesIO(made.content)).pages:
            text = page.extract_text()
            assert ("새로운 절" in text) == ("그 아래의 글" in text), lines


@pytest.mark.ac("AC-010-1")
@pytest.mark.parametrize("number", [WIDE, "12,345,678", "2027-01-02"])
def test_ac_010_1_gap_that_does_not_part_lines_is_a_gap_like_others(number: str) -> None:
    words = chr(0xA0).join(["사무실", "이전", number, "설계", "용역"] * 12)
    table = {"columns": [f"열{n}" for n in range(6)], "rows": [[words] * 3 + [number] * 3]}
    made = make("pdf", read({"sections": [{"paragraphs": [words], "table": table}]}))
    assert made.amiss == ()
    assert broken_in_two(made.content, {number}) == set()


@pytest.mark.ac("AC-010-1")
def test_ac_010_1_letters_are_made_smaller_before_words_are_broken() -> None:
    word = "가나다라마바사아자차카타파"
    table = {"columns": [f"열{n}" for n in range(7)], "rows": [[f"{word} 그리고 {word}"] * 7]}
    made = make("pdf", read({"sections": [{"table": table}]}))
    assert made.amiss == ()
    assert broken_in_two(made.content, {word}) == set()

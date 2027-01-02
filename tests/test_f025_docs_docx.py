"""Word documents."""

import io
import random
import unicodedata
import zipfile
from typing import Any

import pytest
from docx import Document as open_document
from docx.oxml.ns import qn
from docx.shared import Mm
from lxml import etree
from test_f021_docs_common import NASTY, REPORT, SAID, Writing, postgres, world  # noqa: F401

from mindo import docs
from mindo.docs import MAKERS, Broken, Maker, instead_of, kind_of, make, read
from mindo.docs.measure import BOLD, PLAIN, load_fonts, width_of

LONG = "주문은 모두 7건이며 지난주보다 2건 늘었습니다. "


def table(columns: list[str], rows: list[Any]) -> dict[str, Any]:
    return {"sections": [{"table": {"columns": columns, "rows": rows}}]}


def book(content: bytes) -> Any:
    return open_document(io.BytesIO(content))


def words(content: bytes) -> list[tuple[str, str]]:
    """Every paragraph that says something: its style and its words."""
    return [(one.style.name, one.text) for one in book(content).paragraphs if one.text]


@pytest.mark.docker
@pytest.mark.ac("AC-010-4")
async def test_ac_010_4_document_comes_into_the_thread(world: Writing) -> None:  # noqa: F811
    thread = await world.asked("@mindo 회의록을 Word 로 만들어 줘")
    await world.makes(
        ("doc_create", {"kind": "Word", "name": "회의록", **REPORT}),
        ("send_file", {"file": "회의록.docx", "text": "여기요"}),
    )
    assert ("C1", thread, "여기요", ["회의록.docx"]) in world.played.sent
    (path,) = world.files()
    assert words(path.read_bytes()) == [
        ("Title", "주간 주문 현황"),
        ("Heading 1", "요약"),
        ("Normal", SAID),
        ("Normal", "둘째 줄\n셋째 줄"),
        ("List Bullet", "첫째"),
        ("List Bullet", "둘째"),
    ]
    (found,) = book(path.read_bytes()).tables
    assert [[cell.text for cell in row.cells] for row in found.rows] == [
        ["상품", "수량"],
        ["연필", "3"],
        ["지우개 | 큰 것", "4.5"],
    ]


@pytest.mark.ac("AC-010-4")
@pytest.mark.parametrize("nasty", NASTY)
def test_ac_010_4_words_are_as_they_were_described(nasty: str) -> None:
    section = {
        "heading": "가",
        "paragraphs": [nasty],
        "bullets": [nasty],
        "table": {"columns": [nasty, "b"], "rows": [[nasty, 1]]},
    }
    made = make("docx", read({"title": nasty, "sections": [section]}))
    assert made.amiss == ()
    nasty = unicodedata.normalize("NFC", nasty)
    assert [text for _, text in words(made.content)].count(nasty) >= 2
    assert book(made.content).tables[0].rows[1].cells[0].text == nasty


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_korean_has_one_font_everywhere() -> None:
    """A style of the template has fonts of its theme, and none of them is a Korean one."""
    made = make("docx", read(REPORT))
    with zipfile.ZipFile(io.BytesIO(made.content)) as parts:
        styles = etree.fromstring(parts.read("word/styles.xml"))
        text = parts.read("word/document.xml").decode()
    (fonts,) = styles.iter(qn("w:rFonts"))
    assert fonts.getparent().getparent().tag == qn("w:rPrDefault")
    assert dict(fonts.attrib) == {
        qn(f"w:{one}"): "맑은 고딕" for one in ("ascii", "hAnsi", "eastAsia", "cs")
    }
    assert "rFonts" not in text


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_every_style_that_is_used_is_there() -> None:
    made = make("docx", read(REPORT))
    with zipfile.ZipFile(io.BytesIO(made.content)) as parts:
        styles = etree.fromstring(parts.read("word/styles.xml"))
        text = etree.fromstring(parts.read("word/document.xml"))
    there = {one.get(qn("w:styleId")) for one in styles.iter(qn("w:style"))}
    used = {one.get(qn("w:val")) for one in text.iter(qn("w:pStyle"), qn("w:tblStyle"))}
    assert used <= there
    sizes = {name: book(made.content).styles[name].font.size.pt for name in ("Title", "Normal")}
    assert sizes == {"Title": 20, "Normal": 10.5}


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_tables_do_not_become_one_and_have_their_head_on_every_page() -> None:
    one = {"table": {"columns": ["a", "b"], "rows": [[1, 2]] * 3}}
    made = make("docx", read({"sections": [one, one]}))
    assert made.amiss == ()
    found = book(made.content)
    assert len(found.tables) == 2
    body = [child.tag.partition("}")[2] for child in found.element.body]
    assert body == ["tbl", "p", "tbl", "p", "sectPr"]
    for each in found.tables:
        heads = [row._tr.find(f".//{qn('w:tblHeader')}") is not None for row in each.rows]
        assert heads == [True, False, False, False]


@pytest.mark.ac("AC-010-4")
@pytest.mark.parametrize(
    "count,cell,lying",
    [(3, "1,234,567원", False), (5, "홍길동(010-1234-5678)", True), (9, "123,456원", True)],
)
def test_ac_010_4_tables_are_on_the_page_and_break_no_number(
    count: int, cell: str, lying: bool
) -> None:
    rows = [[cell] * count, [LONG] * count]
    made = make("docx", read(table([f"열 {one}" for one in range(count)], rows)))
    assert made.amiss == ()
    found = book(made.content)
    page = found.sections[0]
    assert (page.page_width > page.page_height) == lying
    room = (page.page_width - page.left_margin - page.right_margin) / 12700
    (drawn,) = found.tables
    widths = [int(one.get(qn("w:w"))) / 20 for one in drawn._tbl.tblGrid]
    assert sum(widths) <= room + 0.5
    load_fonts()
    for row, name in ((drawn.rows[0], BOLD), (drawn.rows[1], PLAIN)):
        for one, width in zip(row.cells, widths, strict=True):
            size = one.paragraphs[0].style.font.size.pt
            assert size == 9.5
            assert width_of(one.text, name) * size <= width - 10


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_tables_of_one_file_have_letters_that_suit_the_widest() -> None:
    small = {"table": {"columns": ["a"], "rows": [["가"]]}}
    wide = {"table": {"columns": ["금액"] * 12, "rows": [["12,345,678원"] * 12]}}
    made = make("docx", read({"sections": [small, wide, small]}))
    found = book(made.content)
    load_fonts()
    for drawn in found.tables:
        widths = [int(one.get(qn("w:w"))) / 20 for one in drawn._tbl.tblGrid]
        for cell, width in zip(drawn.rows[1].cells, widths, strict=True):
            style = cell.paragraphs[0].style
            assert width_of(cell.text, PLAIN) * style.font.size.pt * 1.1 <= width - 10
            assert int(cell._tc.tcPr.find(qn("w:tcW")).get(qn("w:w"))) / 20 == width


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_wide_table_lets_go_of_words_before_numbers() -> None:
    """Words may be broken where that is the only way; numbers never are."""
    columns = ["번호", *["설명"] * 9]
    rows = [["010-1234-5678", *["아주긴한낱말이라서한줄에다들어가지않는말"] * 9]]
    made = make("docx", read(table(columns, rows)))
    assert made.amiss == ()
    (drawn,) = book(made.content).tables
    load_fonts()
    cell = drawn.rows[1].cells[0]
    size = cell.paragraphs[0].style.font.size.pt
    first = int(drawn._tbl.tblGrid[0].get(qn("w:w"))) / 20
    assert width_of(cell.text, PLAIN) * size <= first - 10


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_words_stay_whole_where_there_is_room() -> None:
    name = "주문번호확인서류모음집입니다"
    made = make("docx", read(table(["이름", *["설명"] * 4], [[name, *["가 나 다 " * 50] * 4]])))
    (drawn,) = book(made.content).tables
    load_fonts()
    first = int(drawn._tbl.tblGrid[0].get(qn("w:w"))) / 20
    assert width_of(name, PLAIN) * 9.5 <= first - 10


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_tables_look_like_tables() -> None:
    made = make("docx", read(table(["머리", "b"], [["가", 1], ["긴 글 " * 200, 2]])))
    found = book(made.content)
    (drawn,) = found.tables
    assert drawn.style.name == "Table Grid"  # which has lines
    shades = [
        cell._tc.tcPr.find(qn("w:shd")) is not None for row in drawn.rows for cell in row.cells
    ]
    assert shades == [True, True, False, False, False, False]
    head, text = (found.styles[name] for name in ("TableHead", "TableText"))
    assert (head.font.bold, text.font.bold) == (True, False)
    for style in (head, text):
        # In this order: Word does not open a file in which they stand otherwise.
        names = [one.tag.partition("}")[2] for one in style.element.pPr]
        assert names == ["autoSpaceDE", "autoSpaceDN", "spacing"]
        assert [one.get(qn("w:val")) for one in style.element.pPr[:2]] == ["0", "0"]
    whole = [row._tr.find(f".//{qn('w:cantSplit')}") is not None for row in drawn.rows]
    assert whole == [True, True, False]


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_headings_stay_with_what_follows_and_it_is_korean() -> None:
    styles = book(make("docx", read(REPORT)).content).styles
    assert all(styles[one].paragraph_format.keep_with_next for one in ("Title", "Heading 1"))
    (language,) = styles.element.find(qn("w:docDefaults")).iter(qn("w:lang"))
    assert language.get(qn("w:eastAsia")) == "ko-KR"


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_style_that_is_not_there_is_found() -> None:
    file = book(make("docx", read(REPORT)).content)
    file.paragraphs[0]._p.pPr.find(qn("w:pStyle")).set(qn("w:val"), "Nowhere")
    out = io.BytesIO()
    file.save(out)
    with pytest.raises(ValueError, match="no style Nowhere"):
        MAKERS["docx"].open(out.getvalue())


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_cells_have_room_for_their_words_beside_their_edges() -> None:
    made = make("docx", read(table(["상품", "수량"], [["연필과 지우개", "1,234"], ["  앞", 2]])))
    (drawn,) = book(made.content).tables
    about = drawn._tbl.tblPr
    # Or Word makes the columns as wide as it likes.
    assert about.find(qn("w:tblLayout")).get(qn("w:type")) == "fixed"
    edges = [one.get(qn("w:w")) for one in about.find(qn("w:tblCellMar"))]
    assert edges == ["100", "100"]  # twentieths of a point
    load_fonts()
    width = int(drawn._tbl.tblGrid[0].get(qn("w:w"))) / 20
    assert width_of("연필과 지우개", PLAIN) * 9.5 * 1.1 <= width - 10
    # A space at the beginning is left out otherwise.
    (said,) = drawn.rows[2].cells[0]._tc.iter(qn("w:t"))
    assert said.get("{http://www.w3.org/XML/1998/namespace}space") == "preserve"


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_empty_document_has_no_page() -> None:
    out = io.BytesIO()
    open_document().save(out)
    assert MAKERS["docx"].open(out.getvalue()).pages == 0


@pytest.mark.ac("AC-010-4")
@pytest.mark.parametrize(
    "given,says",
    [
        (table(["a"] * 30, [[1] * 30]), "at most 20 columns"),
        (table(["a"] * 12, [["홍길동(010-1234-5678)"] * 12]), "no number is broken in two"),
        (table(["a"], [[1]] * 10_001), "10000 rows at most"),
        (table(["a"], [[{"formula": "1+1"}]]), "works out no formulas"),
        ({"sections": [{"paragraphs": ["가"], "notes": "나"}]}, "has no notes"),
    ],
)
def test_ac_010_4_what_cannot_be_is_told(given: Any, says: str) -> None:
    with pytest.raises(Broken, match=says):
        make("docx", read(given))


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_pages_are_numbered_and_the_file_says_what_it_is() -> None:
    made = make("docx", read({**REPORT, "title": "제목 " * 150}))
    assert made.amiss == ()
    found = book(made.content)
    (page,) = found.sections
    assert abs(page.left_margin - Mm(20)) < 1_000 and page.left_margin == page.right_margin
    (field,) = page.footer._element.iter(qn("w:fldSimple"))
    assert field.get(qn("w:instr")) == "PAGE"
    with zipfile.ZipFile(io.BytesIO(made.content)) as parts:
        assert not [one for one in parts.namelist() if "thumbnail" in one]
        settings = etree.fromstring(parts.read("word/settings.xml"))
    versions = {
        one.get(qn("w:name")): one.get(qn("w:val")) for one in settings.iter(qn("w:compatSetting"))
    }
    assert versions["compatibilityMode"] == "15"
    assert settings.find(qn("w:zoom")).get(qn("w:percent")) == "100"
    about = found.core_properties
    assert about.title == ("제목 " * 150)[:255]
    assert (about.author, about.last_modified_by, about.comments) == ("mindo", "mindo", "")
    assert about.created.year >= 2027


@pytest.mark.ac("AC-010-4")
def test_ac_010_4_it_is_had_by_all_its_names_and_in_place_of_others() -> None:
    assert [kind_of(one) for one in ("Word", "워드", ".DOCX")] == ["docx"] * 3
    assert [instead_of(one) for one in ("hwp", "doc", "odt")] == ["docx"] * 3


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("how", ["cut", "empty", "nothing in it", "words lost"])
def test_ac_010_5_broken_docx_is_found(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    def spoil(content: bytes) -> bytes:
        if how == "cut":
            return content[: len(content) // 2]
        if how == "empty":
            return b""
        file = book(content)
        if how == "nothing in it":
            file = open_document()
        else:
            file.tables[0].rows[1].cells[0].paragraphs[0].runs[0].text = ""
        out = io.BytesIO()
        file.save(out)
        return out.getvalue()

    real = MAKERS["docx"]
    monkeypatch.setitem(docs.MAKERS, "docx", Maker(lambda one: spoil(real.make(one)), real.open))
    assert make("docx", read(REPORT)).amiss


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_random_documents_pass_their_check() -> None:
    rng = random.Random(6)
    letters = "가나다라마바사 아자차카타파하 abc 0123 .,;:!?()[]{}<>&'\"/*_-+=~%#@ …·①→😀\n\t"

    def some(most: int) -> str:
        return "".join(rng.choices(letters, k=rng.randrange(1, most)))

    for _ in range(60):
        columns = rng.randrange(1, 5)
        cells = [some(50), some(200), rng.random(), rng.randrange(9_999), None, True]
        rows = [[rng.choice(cells) for _ in range(columns)] for _ in range(rng.randrange(25))]
        section = {
            "heading": some(60),
            "paragraphs": [some(300) for _ in range(rng.randrange(4))],
            "bullets": [some(150) for _ in range(rng.randrange(8))],
            "table": {"columns": [some(12) for _ in range(columns)], "rows": rows},
        }
        made = make("docx", read({"title": some(80), "sections": [section] * 2}))
        assert made.amiss == ()

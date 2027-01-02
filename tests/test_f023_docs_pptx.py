"""PowerPoint documents."""

import io
import random
import unicodedata
import zipfile
from typing import Any
from xml.sax.saxutils import escape

import pytest
from pptx import Presentation
from pptx.util import Pt
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Paragraph
from test_f021_docs_common import NASTY, REPORT, SAID, Writing, postgres, world  # noqa: F401

from mindo import docs
from mindo.docs import MAKERS, Broken, Maker, make, read
from mindo.docs.measure import PLAIN, gapped, lines_in, load_fonts

WIDE, HIGH = Pt(960), Pt(540)
LONG = "주문은 모두 7건이며 지난주보다 2건 늘었습니다. "


def slides(content: bytes) -> list[Any]:
    return list(Presentation(io.BytesIO(content)).slides)


def words(slide: Any) -> list[str]:
    """What is on a slide, its notes aside."""
    said = []
    for shape in slide.shapes:
        if shape.has_text_frame:
            said += [one.text.replace("\v", "\n") for one in shape.text_frame.paragraphs]
        if shape.has_table:
            said += [
                cell.text.replace("\v", "\n") for row in shape.table.rows for cell in row.cells
            ]
    return [one for one in said if one]


@pytest.mark.docker
@pytest.mark.ac("AC-010-2")
async def test_ac_010_2_slides_come_into_the_thread(world: Writing) -> None:  # noqa: F811
    thread = await world.asked("@mindo 주문 현황을 발표 자료로 줘")
    await world.makes(
        ("doc_create", {"kind": "PowerPoint", "name": "주문 현황", **REPORT}),
        ("send_file", {"file": "주문 현황.pptx", "text": "여기요"}),
    )
    assert ("C1", thread, "여기요", ["주문 현황.pptx"]) in world.played.sent
    (path,) = world.files()
    cover, text, table = slides(path.read_bytes())
    assert words(cover) == ["주간 주문 현황"]
    assert words(text) == ["요약", SAID, "둘째 줄\n셋째 줄", "첫째", "둘째"]
    assert words(table) == ["상품", "수량", "연필", "3", "지우개 | 큰 것", "4.5"]


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_notes_are_with_their_slide_and_not_on_it() -> None:
    sections = [
        {"heading": "가", "bullets": ["하나"], "notes": "첫 장에서 할 말\n둘째 줄"},
        {"heading": "나", "bullets": ["둘"]},
    ]
    made = make("pptx", read({"sections": sections}))
    assert made.amiss == ()
    first, second = slides(made.content)
    assert first.notes_slide.notes_text_frame.text == "첫 장에서 할 말\n둘째 줄"
    assert not second.has_notes_slide
    assert "할 말" not in "".join(words(first))


@pytest.mark.ac("AC-010-2")
@pytest.mark.parametrize("kind", ["pdf", "md", "html", "txt"])
def test_ac_010_2_notes_are_not_dropped_where_there_is_no_place(kind: str) -> None:
    with pytest.raises(Broken, match="has no notes"):
        make(kind, read({"sections": [{"paragraphs": ["가"], "notes": "할 말"}]}))


@pytest.mark.ac("AC-010-2")
@pytest.mark.parametrize("nasty", NASTY)
def test_ac_010_2_words_are_as_they_were_described(nasty: str) -> None:
    table = {"columns": [nasty, "b"], "rows": [[nasty, 1]]}
    section = {"heading": "가", "paragraphs": [nasty], "bullets": [nasty], "table": table}
    made = make("pptx", read({"title": nasty, "sections": [section]}))
    assert made.amiss == ()
    said = [one for slide in slides(made.content) for one in words(slide)]
    nasty = unicodedata.normalize("NFC", nasty).expandtabs(4)
    assert said.count(nasty) >= 2


def inside(content: bytes) -> None:
    """Nothing is beyond the edge of its slide, or on top of something else there."""
    for slide in slides(content):
        places = []
        for shape in slide.shapes:
            high = shape.height
            if shape.has_table:
                high = sum(row.height for row in shape.table.rows)
                assert shape.width == sum(one.width for one in shape.table.columns)
            assert shape.left >= 0 and shape.left + shape.width <= WIDE
            assert shape.top >= 0 and shape.top + high <= HIGH
            places.append((shape.top, shape.top + high))
        for (_, end), (begin, _) in zip(sorted(places), sorted(places)[1:], strict=False):
            assert end <= begin


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_what_does_not_fit_goes_on_on_the_next_slide() -> None:
    bullets = [f"{number}. {LONG * (number % 4 + 1)}" for number in range(40)]
    made = make("pptx", read({"sections": [{"heading": "긴 절", "bullets": bullets}]}))
    assert made.amiss == ()
    inside(made.content)
    found = slides(made.content)
    assert len(found) > 4
    assert all(words(one)[0] == "긴 절" for one in found)
    assert [one.strip() for slide in found for one in words(slide)[1:]] == [
        one.strip() for one in bullets
    ]
    assert all(len("".join(words(slide))) < 900 for slide in found)


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_long_table_goes_on_with_its_head_on_every_slide() -> None:
    rows = [[f"상품 {number}", number, LONG * (number % 3)] for number in range(60)]
    table = {"columns": ["상품명", "수량", "비고"], "rows": rows}
    made = make("pptx", read({"sections": [{"heading": "표", "table": table}]}))
    assert made.amiss == ()
    inside(made.content)
    found = slides(made.content)
    assert len(found) > 3
    assert all(words(one)[:4] == ["표", "상품명", "수량", "비고"] for one in found)


@pytest.mark.ac("AC-010-2")
@pytest.mark.parametrize("count", [1, 60, 3_000])
def test_ac_010_2_letters_are_as_large_as_there_is_room(count: int) -> None:
    made = make("pptx", read({"sections": [{"bullets": ["가나 " * (count // 10 + 1)] * 10}]}))
    sizes = {
        run.font.size.pt
        for slide in slides(made.content)
        for shape in slide.shapes
        for one in shape.text_frame.paragraphs
        for run in one.runs
    }
    assert len(sizes) == 1
    assert min(sizes) >= 14 and (count != 1 or sizes == {20.0})


@pytest.mark.ac("AC-010-2")
@pytest.mark.parametrize(
    "section,says",
    [
        ({"paragraphs": [LONG * 60]}, "longer than a slide"),
        ({"heading": "가 " * 240}, "heading is too long"),
        ({"table": {"columns": ["a"] * 30, "rows": []}}, "columns at most"),
        ({"table": {"columns": ["a"], "rows": [[1]] * 401}}, "rows at most"),
        ({"table": {"columns": ["a", "b"], "rows": [[LONG * 90, 1]]}}, "higher than a slide"),
        (
            {"table": {"columns": ["a"] * 14, "rows": [["홍길동(010-1234-5678)"] * 14]}},
            "broken in two",
        ),
    ],
)
def test_ac_010_2_what_fits_no_slide_is_told(section: Any, says: str) -> None:
    with pytest.raises(Broken, match=says):
        make("pptx", read({"sections": [section]}))


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_korean_has_a_korean_font_everywhere() -> None:
    made = make("pptx", read(REPORT))
    with zipfile.ZipFile(io.BytesIO(made.content)) as parts:
        pages = [parts.read(one).decode() for one in parts.namelist() if "slides/slide" in one]
        pages = [one for one in pages if "<p:sld" in one]
    assert len(pages) == 3
    for page in pages:
        kinds = ("<a:r>", "<a:br>", "<a:endParaRPr ")
        assert sum(map(page.count, kinds)) == page.count('<a:ea typeface="Malgun Gothic"/>') > 0


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_points_are_points_and_paragraphs_are_none() -> None:
    made = make("pptx", read({"sections": [{"paragraphs": ["글"], "bullets": ["점"]}]}))
    (slide,) = slides(made.content)
    (shape,) = [one for one in slide.shapes if one.has_text_frame]
    text, point = (one._p.pPr for one in shape.text_frame.paragraphs)
    names = [[child.tag.partition("}")[2] for child in one] for one in (text, point)]
    # In this order: PowerPoint does not open a file in which they stand otherwise.
    assert names == [["spcBef", "spcAft", "buNone"], ["spcBef", "spcAft", "buFont", "buChar"]]


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("how", ["cut", "empty", "no slide", "words lost"])
def test_ac_010_5_broken_pptx_is_found(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    def spoil(content: bytes) -> bytes:
        if how == "cut":
            return content[: len(content) // 2]
        if how == "empty":
            return b""
        file = Presentation(io.BytesIO(content))
        if how == "no slide":
            file = Presentation()
        else:
            for shape in file.slides[1].placeholders:
                shape.text_frame.paragraphs[0].runs[0].text = ""
        out = io.BytesIO()
        file.save(out)
        return out.getvalue()

    real = MAKERS["pptx"]
    spoiled = Maker(lambda one: spoil(real.make(one)), real.open, notes=True)
    monkeypatch.setitem(docs.MAKERS, "pptx", spoiled)
    assert make("pptx", read(REPORT)).amiss


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_random_slides_pass_their_check_and_stay_inside() -> None:
    rng = random.Random(4)
    letters = "가나다라마바사 아자차카타파하 abc 0123 .,;:!?()[]{}<>&'\"/*_-+=~%#@ …·①→😀\n\t"

    def some(most: int) -> str:
        return "".join(rng.choices(letters, k=rng.randrange(1, most)))

    for _ in range(40):
        columns = rng.randrange(1, 4)
        cells = [some(50), some(200), rng.random(), rng.randrange(9_999), None, True]
        rows = [[rng.choice(cells) for _ in range(columns)] for _ in range(rng.randrange(25))]
        section = {
            "heading": some(60),
            "paragraphs": [some(300) for _ in range(rng.randrange(4))],
            "bullets": [some(150) for _ in range(rng.randrange(8))],
            "table": {"columns": [some(12) for _ in range(columns)], "rows": rows},
            "notes": some(500),
        }
        made = make("pptx", read({"title": some(80), "sections": [section] * 2}))
        assert made.amiss == ()
        inside(made.content)


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_notes_are_on_the_first_slide_of_their_section_alone() -> None:
    section = {"heading": "가", "bullets": [LONG * 4] * 20, "notes": "할 말"}
    made = make("pptx", read({"sections": [section]}))
    found = [one.has_notes_slide for one in slides(made.content)]
    assert len(found) > 1 and found == [True, *[False] * (len(found) - 1)]


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_slide_with_a_heading_alone_has_no_empty_place() -> None:
    made = make("pptx", read({"sections": [{"heading": "사이 제목"}, {"bullets": ["점"]}]}))
    assert made.amiss == ()
    first, second = slides(made.content)
    assert [one.text_frame.text for one in first.shapes] == ["사이 제목"]
    assert [one.text_frame.text for one in second.shapes] == ["점"]


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_lines_are_reckoned_as_they_are_laid_out() -> None:
    """Never fewer than there are, or words would stick out; and hardly more."""
    load_fonts()
    rng = random.Random(8)
    style = ParagraphStyle("a", fontName=PLAIN, fontSize=10, leading=12)
    words_of = [
        "주문은",
        "모두",
        "7건이며",
        "https://x.kr/" + "a" * 90,
        "긴낱말" * 30,
        "a",
        "Approved",
    ]
    more = there = 0
    for _ in range(400):
        text = "".join(
            rng.choice(words_of) + rng.choice([" ", " ", " ", "  ", "\n"])
            for _ in range(rng.randrange(1, 60))
        ).strip()
        room = rng.randrange(60, 600)
        paragraph = Paragraph(escape(gapped(text)).replace("\n", "<br/>"), style)
        paragraph.wrap(room, 1e6)
        real = len(paragraph.blPara.lines)
        reckoned = lines_in(text, PLAIN, room / 10)
        assert reckoned >= real, (text, room)
        more, there = more + reckoned - real, there + real
    assert more <= there * 0.15


A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def drawn(paragraph: Any, room: float) -> float:
    """How high a paragraph is at least, by the sizes that are written in the file: a line
    for which none is written is as high as the template has it."""
    high, line, size = 0.0, "", 0.0
    lines = []
    for child in paragraph._p:
        name = child.tag.removeprefix(A)
        about = child if name == "endParaRPr" else child.find(f"{A}rPr")
        if name in ("r", "br", "endParaRPr"):
            said = None if about is None else about.get("sz")
            size = 32.0 if said is None else int(said) / 100
        if name == "r":
            line += child.find(f"{A}t").text or ""
        elif name == "br":
            lines.append((line, size))
            line = ""
    assert paragraph._p[-1].tag == f"{A}endParaRPr"
    for words_in_it, points in [*lines, (line, size)]:
        style = ParagraphStyle("a", fontName=PLAIN, fontSize=points, leading=points * 1.33)
        one = Paragraph(escape(gapped(words_in_it)) or chr(0xA0), style)
        high += one.wrap(room, 1e6)[1]
    return high


def fits(content: bytes) -> None:
    """Whether what is written has room where it is, without trusting what the file says of
    its own height."""
    load_fonts()
    for slide in slides(content):
        for shape in slide.shapes:
            if shape.has_text_frame:
                room = shape.width / Pt(1)
                high = sum(
                    drawn(one, room - int(one._p.pPr.get("marL") or 0) / Pt(1)) + 6
                    for one in shape.text_frame.paragraphs
                )
                assert high - 6 <= shape.height / Pt(1), shape.text_frame.text[:80]
            else:
                high = 0.0
                for row in shape.table.rows:
                    needs = max(
                        sum(
                            drawn(one, (column.width - cell.margin_left * 2) / Pt(1))
                            for one in cell.text_frame.paragraphs
                        )
                        + (cell.margin_top * 2) / Pt(1)
                        for cell, column in zip(row.cells, shape.table.columns, strict=True)
                    )
                    high += max(needs, row.height / Pt(1))
                assert shape.top / Pt(1) + high <= 540


@pytest.mark.ac("AC-010-2")
@pytest.mark.parametrize("columns", [3, 10, 12, 14])
def test_ac_010_2_table_with_empty_cells_stays_on_its_slide(columns: int) -> None:
    row = ["사업명", *["12,345"] * (columns - 2), None]
    table = {"columns": [f"열{n}" for n in range(columns)], "rows": [row] * 30}
    made = make("pptx", read({"sections": [{"heading": "현황", "table": table}]}))
    assert made.amiss == ()
    fits(made.content)


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_text_with_empty_lines_stays_on_its_slide() -> None:
    words_of = "\n\n".join(f"{number}. 해야 할 일을 적은 줄" for number in range(10))
    table = {"columns": ["a"], "rows": [["가\n\n나"], [""], ["\t들여 쓴 줄"]]}
    given = {"title": "가\t나", "sections": [{"paragraphs": [words_of], "table": table}]}
    made = make("pptx", read(given))
    assert made.amiss == ()
    fits(made.content)


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_random_slides_have_room_for_what_is_on_them() -> None:
    rng = random.Random(9)
    bits = ["주문은", "7건이며", "Approved", "1,234,567", "", "\n", "\n\n", "긴낱말" * 15, "\t"]

    def some(most: int) -> str:
        return " ".join(rng.choices(bits, k=rng.randrange(1, most)))

    for _ in range(40):
        rows = [[some(8), some(3), some(9), None] for _ in range(rng.randrange(1, 20))]
        section = {
            "heading": "절",
            "paragraphs": [some(12) for _ in range(3)],
            "bullets": [some(12) for _ in range(rng.randrange(12))],
            "table": {"columns": list("가나다라"), "rows": rows},
        }
        made = make("pptx", read({"title": "제목", "sections": [section]}))
        assert made.amiss == ()
        fits(made.content)


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_months_of_a_year_fit() -> None:
    columns = ["구분", *[f"{month}월" for month in range(1, 13)], "합계"]
    rows = [[f"지점{n}", *["1,234,567"] * 12, "14,814,804"] for n in range(8)]
    made = make("pptx", read({"sections": [{"table": {"columns": columns, "rows": rows}}]}))
    assert made.amiss == ()
    fits(made.content)


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_template_is_as_wide_as_the_slides_and_says_nothing_of_others() -> None:
    made = make("pptx", read({"title": "가" * 300, "sections": [{"bullets": ["점"]}]}))
    assert made.amiss == ()
    file = Presentation(io.BytesIO(made.content))
    assert (file.slide_width, file.slide_height) == (WIDE, HIGH)
    for layout in file.slide_layouts:
        for shape in layout.placeholders:
            assert shape.width > 0 and shape.height > 0
            assert shape.left >= 0 and shape.left + shape.width <= WIDE
    assert max(one.left + one.width for one in file.slide_master.placeholders) > WIDE * 0.9
    about = file.core_properties
    assert (about.author, about.last_modified_by, about.comments) == ("mindo", "mindo", "")
    assert about.title == "가" * 255 and about.created.year >= 2026
    with zipfile.ZipFile(io.BytesIO(made.content)) as parts:
        assert "screen4x3" not in parts.read("ppt/presentation.xml").decode()


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_narrow_columns_have_room_for_their_lines() -> None:
    row = ["긴 설명이 들어가는 칸입니다" * 3] * 16
    table = {"columns": [f"열{n}" for n in range(16)], "rows": [row] * 9}
    made = make("pptx", read({"sections": [{"heading": "좁은 표", "table": table}]}))
    assert made.amiss == ()
    fits(made.content)


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_pictures_in_cells_are_wider_than_letters() -> None:
    """They come from another font, in which they are up to one and a half squares wide."""
    table = {"columns": ["가게", "평점"], "rows": [["가", chr(0x2B50) * 5]] * 10}
    made = make("pptx", read({"sections": [{"table": table}]}))
    (slide,) = slides(made.content)
    (drawn_table,) = [one.table for one in slide.shapes if one.has_table]
    size = drawn_table.cell(1, 1).text_frame.paragraphs[0].runs[0].font.size
    assert drawn_table.columns[1].width >= size * 1.4 * 5


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_cells_keep_the_signs_they_were_given() -> None:
    words_of = (
        f"가{chr(0x3000)}나{chr(0xA0)}다 {chr(0x1F468)}{chr(0x200D)}{chr(0x1F469)} ❤{chr(0xFE0F)}"
    )
    table = {"columns": ["칸"], "rows": [[words_of]]}
    made = make("pptx", read({"sections": [{"table": table}]}))
    assert words(slides(made.content)[0])[1] == words_of


@pytest.mark.ac("AC-010-2")
@pytest.mark.parametrize("length", [5, 120, 400])
def test_ac_010_2_cover_has_room_for_its_title(length: int) -> None:
    made = make("pptx", read({"title": "제목이 깁니다 " * (length // 8 + 1), "sections": []}))
    fits(made.content)


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_tables_have_lines_and_small_letters_where_that_helps() -> None:
    columns = ["구분", *[f"{month}월" for month in range(1, 13)], "합계"]
    rows = [[f"지점{n}", *["12,345,678"] * 13] for n in range(4)]
    made = make("pptx", read({"sections": [{"table": {"columns": columns, "rows": rows}}]}))
    fits(made.content)
    with zipfile.ZipFile(io.BytesIO(made.content)) as parts:
        page = parts.read("ppt/slides/slide1.xml").decode()
    assert "{5940675A-B579-460E-94D1-54222C63F5DA}" in page  # the plain grid of PowerPoint
    assert 'sz="900"' in page


@pytest.mark.ac("AC-010-2")
def test_ac_010_2_picture_of_the_template_is_not_shown_for_the_file() -> None:
    with zipfile.ZipFile(io.BytesIO(make("pptx", read(REPORT)).content)) as parts:
        assert not [one for one in parts.namelist() if "thumbnail" in one]

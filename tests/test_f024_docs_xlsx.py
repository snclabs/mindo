"""Excel documents."""

import io
import random
import unicodedata
import zipfile
from datetime import datetime
from typing import Any

import pytest
from openpyxl import Workbook, load_workbook
from test_f021_docs_common import NASTY, SAID, Writing, postgres, world  # noqa: F401

from mindo import docs
from mindo.docs import MAKERS, Broken, Maker, make, read
from mindo.docs.measure import PLAIN, lines_in, load_fonts, width_of

LONG = "주문은 모두 7건이며 지난주보다 2건 늘었습니다. "

ROWS = [["연필", 3, 500], ["지우개", 4, 1200.5], ["합계", {"formula": "SUM(B2:B3)"}, None]]
ORDERS = {
    "title": "주문 현황",
    "sections": [
        {
            "heading": "주문",
            "table": {
                "columns": ["상품", "수량", "금액"],
                "rows": ROWS,
                "formats": ["general", "integer", "won"],
            },
            "paragraphs": [SAID],
            "bullets": ["점 하나"],
        },
        {"heading": "메모", "paragraphs": ["둘째 시트"]},
    ],
}


def book(content: bytes) -> Any:
    return load_workbook(io.BytesIO(content))


def table(columns: list[str], rows: list[list[Any]], **more: Any) -> dict[str, Any]:
    return {"sections": [{"heading": "표", "table": {"columns": columns, "rows": rows, **more}}]}


@pytest.mark.docker
@pytest.mark.ac("AC-010-3")
async def test_ac_010_3_sheets_come_into_the_thread(world: Writing) -> None:  # noqa: F811
    thread = await world.asked("@mindo 이 표를 Excel 로 만들고 합계를 넣어 줘")
    await world.makes(
        ("doc_create", {"kind": "Excel", "name": "주문 현황", **ORDERS}),
        ("send_file", {"file": "주문 현황.xlsx", "text": "여기요"}),
    )
    assert ("C1", thread, "여기요", ["주문 현황.xlsx"]) in world.played.sent
    (path,) = world.files()
    made = book(path.read_bytes())
    assert made.sheetnames == ["주문", "메모"]
    sheet = made["주문"]
    assert [[cell.value for cell in row] for row in sheet["A1:C4"]] == [
        ["상품", "수량", "금액"],
        ["연필", 3, 500],
        ["지우개", 4, 1200.5],
        ["합계", "=SUM(B2:B3)", None],
    ]
    assert (sheet["B4"].data_type, sheet["B2"].data_type, sheet["A2"].data_type) == ("f", "n", "s")
    assert sheet["C2"].number_format == '"₩"#,##0' and sheet["B4"].number_format == "#,##0"
    assert [sheet["A6"].value, sheet["A7"].value] == [SAID, "• 점 하나"]
    assert made["메모"]["A1"].value == "둘째 시트"
    assert made.properties.title == "주문 현황"


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize("words", [*NASTY, "=1+1", "=cmd|'/c calc'!A0", "+82-10", "-", "@a", "'"])
def test_ac_010_3_words_stay_words(words: str) -> None:
    given = table(["a", words.replace("\n", " ")], [[words, 1]])
    given["sections"][0]["paragraphs"] = [words]
    made = make("xlsx", read(given))
    assert made.amiss == ()
    sheet = book(made.content).active
    cell = sheet["A2"]
    assert cell.value == unicodedata.normalize("NFC", words)
    assert {one.data_type for one in (cell, sheet["B1"], sheet["A4"])} == {"s"}
    with zipfile.ZipFile(io.BytesIO(made.content)) as parts:
        assert "<f>" not in parts.read("xl/worksheets/sheet1.xml").decode()


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_values_are_what_they_are() -> None:
    rows = [[True, 0.1 + 0.2, -7, 1e-7], [None, 3.0, 10**14, "007"]]
    made = make("xlsx", read(table(list("abcd"), rows)))
    assert made.amiss == ()
    sheet = book(made.content).active
    rows[0][1] = 0.3  # the rest was an error of reckoning
    assert [[one.value for one in row] for row in sheet["A2:D3"]] == rows


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_number_that_excel_would_round_is_kept_as_words() -> None:
    """A number of a card or an account, of which the last figures would become zeros."""
    made = make("xlsx", read(table(["번호"], [[1234567890123456], ["0012"]])))
    assert made.amiss == ()
    sheet = book(made.content).active
    assert (sheet["A2"].value, sheet["A3"].value) == ("1234567890123456", "0012")


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_numbers_and_days_are_shown_as_asked() -> None:
    kinds = ["general", "integer", "decimal", "percent", "won", "date"]
    rows = [["가", 1234, 1.5, 0.125, 5000, "2027-01-02"], ["나", "없음", None, 1, 2, "미정"]]
    made = make("xlsx", read(table(list("abcdef"), rows, formats=kinds)))
    assert made.amiss == ()
    sheet = book(made.content).active
    assert sheet["F2"].value == datetime(2027, 1, 2)
    found = [cell.number_format for cell in sheet[2]]
    assert found == ["General", "#,##0", "#,##0.00", "0.0%", '"₩"#,##0', "yyyy-mm-dd"]
    assert (sheet["B3"].value, sheet["F3"].value) == ("없음", "미정")


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize(
    "formula",
    [
        "SUM(B2:B3)",
        "=SUM($B$2:$B$3)*1.1",
        'IF(B2>3,"많음","적음")',
        "SUMIF(A2:A3,A2,B2:B3)",
        'ROUND(AVERAGE(B2:B3),1)&"건"',
        "'둘째 표'!A2+1",
        "sum(b2:b3)",
        "if(b2>1,\"yes\",'둘째 표'!a2)",
        "-B2+(B3-1)*2^2",
        "TODAY()",
        'IF(AND(B2>=1,B3<>2),B2&"원",IFERROR(B2/B3,0))',
        "B2*10%",
        "SUM( B2, B3 )",
        "MAX(B3:B2)",
    ],
)
def test_ac_010_3_formulas_are_taken(formula: str) -> None:
    given = table(["a", "b"], [["가", 1], ["나", 2], ["합", {"formula": formula}]])
    given["sections"].append({"heading": "둘째 표", "table": {"columns": ["n"], "rows": [[5]]}})
    made = make("xlsx", read(given))
    assert made.amiss == ()
    cell = book(made.content).worksheets[0]["B4"]
    wanted = {
        "sum(b2:b3)": "SUM(B2:B3)",
        "if(b2>1,\"yes\",'둘째 표'!a2)": "IF(B2>1,\"yes\",'둘째 표'!A2)",
    }
    assert cell.data_type == "f"
    assert cell.value == "=" + wanted.get(formula, formula).lstrip("=")


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize(
    "formula,says",
    [
        (
            'WEBSERVICE("http://x.kr/?"&A2)',
            r"WEBSERVICE is not to be had here, only ABS, AND, .*, YEAR",
        ),
        ('HYPERLINK("http://x.kr")', "HYPERLINK is not to be had"),
        ('INDIRECT("A"&1)', "INDIRECT is not to be had"),
        ("cmd|'/c calc'!A0", "cannot be read"),
        ("[other.xlsx]Sheet1!A1", "cannot be read"),
        ("'http://x.kr/[a.xlsx]b'!A1", "there is no sheet"),
        ("없는시트!A1", "there is no sheet"),
        ("!B2", "in quotes"),
        ("1월!B2", "in quotes"),
        ("SUM(1월!B2)", "in quotes"),
        ("SUM(B:B)", "name the cells"),
        ("SUM (B2:B3)", "right behind its function"),
        ("2 월!B2", "one too many"),
        ("둘째 표!A2", "in quotes"),
        ("TOTAL", "cannot be read"),
        ("B2:B3", "a block of cells stands"),
        ("B2:B3+1", "a block of cells stands"),
        ("SUM(B2:B9)", "outside of the table, which ends at B4"),
        ("SUM(B2:B4)", "needs its own result"),
        ("B4", "needs its own result"),
        ("#REF!+1", "cannot be read"),
        ("SUM(B2:B3", "is not closed"),
        ("SUM(B2:B3))", "one too many"),
        ("SUM(B2 B3)", "has to join"),
        ("1 2", "one too many"),
        ("B2+", "ends in the middle"),
        ("B2+*B3", "missing before"),
        ("()", "missing before"),
        ("(B2,B3)", "is not closed"),
        ("B2;B3", "cannot be read"),
        ("IF(B2>1)", "IF does not go with 1"),
        ("SUM()", "SUM does not go with 0"),
        ("TODAY(1)", "TODAY does not go with 1"),
        ("ROUND(B2,1,2)", "ROUND does not go with 3"),
        ("SUM(B2,)", "missing before"),
        ('"가', "cannot be read"),
        ("{1,2}", "cannot be read"),
        # What Excel does not read, although it looks well.
        ('SUMIFS(B2:B3,A2:A3,"가",B2:B3)', "SUMIFS does not go with 4"),
        ('COUNTIFS(A2:A3,"가",B2:B3)', "COUNTIFS does not go with 3"),
        ("SUMIF(YEAR(A2:A3),2026,B2:B3)", "a block of cells stands"),
        ('COUNTIF(B2:B3*1,">1")', "COUNTIF takes cells there"),
        ("RANK(3,5)", "RANK takes cells there"),
        (f'"{"가" * 256}"', "255 characters"),
        ("(" * 50 + "1" + ")" * 50, "too much within each other"),
        ("1_000", "cannot be read|one too many"),
        ("NAN", "cannot be read"),
        ("1E999", "the error #NUM!"),
        (chr(0xFF11), "cannot be read"),
        # What would have to be worked out cell by cell.
        ("SUM(B2:B3*B2:B3)", "a block of cells stands"),
        ('SUM(IF(A2:A3="가",B2:B3,0))', "a block of cells stands"),
        ('SUMPRODUCT(IF(A2:A3="가",B2:B3,0))', "a block of cells stands"),
        ("SUMPRODUCT(B2:B3*A2:B3)", "of different sizes"),
        ('SUMIF(A2:A3,"가",B2:B2)', "of different sizes"),
        # What would show an error.
        ("B2/0", "the error #DIV/0!"),
        ('"가"+1', "the error #VALUE!"),
        ('VLOOKUP("다",A2:B3,2,0)', "the error #N/A"),
        ("SQRT(-1)", "the error #NUM!"),
        ("VLOOKUP(1,A2:B3,3,0)", "the error #"),
    ],
)
def test_ac_010_3_formula_that_would_not_do_is_told(formula: str, says: str) -> None:
    given = table(["a", "b"], [["가", 1], ["나", 2], ["합", {"formula": formula}]])
    with pytest.raises(Broken, match=says):
        make("xlsx", read(given))


# The cells of a sheet named 표: what somebody sells, when, for how much and how many.
SOLD = [
    ["연필", "2026-12-30", 500, 3, "서울"],
    ["지우개", "2027-01-02", 1200.5, 4, "부산"],
    ["연필", "2027-01-15", 450, 10, "서울"],
    ["공책 A4", "2027-02-28", 3000, None, "대구"],
]


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize(
    "formula,result",
    [
        ("SUM(D2:D5)", 17),
        ("SUM(C2:C5)*1.1", 5665.55),
        ("AVERAGE(D2:D5)", 17 / 3),
        ("COUNT(A2:D5)", 11),  # days are numbers, and an empty cell is none
        ("COUNTA(A2:D5)", 15),
        ("COUNTBLANK(D2:D5)", 1),
        ("MAX(C2:C5)-MIN(C2:C5)", 2550),
        ("MEDIAN(C2:C5)", 850.25),
        ("ROUND(STDEV(C2:C4),4)", 419.613),
        ('SUMIF(A2:A5,"연필",D2:D5)', 13),
        ('SUMIF(C2:C5,">=500")', 4700.5),
        ('SUMIFS(D2:D5,A2:A5,"연필",C2:C5,">450")', 3),
        ('COUNTIF(A2:A5,"연*")', 2),
        ('COUNTIF(A2:A5,"<>연필")', 2),
        ('COUNTIF(A2:A5,"공책 ??")', 1),
        ('COUNTIFS(E2:E5,"서울",D2:D5,">3")', 1),
        ('AVERAGEIF(E2:E5,"서울",C2:C5)', 475),
        ("SUMPRODUCT(C2:C5,D2:D5)", 10802),
        ('SUMPRODUCT((A2:A5="연필")*C2:C5*D2:D5)', 6000),
        ("C2/SUM(C$2:C$5)", 500 / 5150.5),
        ('IF(D2>3,"많음","적음")', "적음"),
        ('IF(AND(C3>1000,OR(D3=4,D3=5)),C3&"원","-")', "1200.5원"),
        ('IFERROR(C5/D5,"없음")', "없음"),
        ('VLOOKUP("지우개",A2:D5,3,FALSE)', 1200.5),
        ('INDEX(E2:E5,MATCH("공책 A4",A2:A5,0))', "대구"),
        ("RANK(C3,C2:C5)", 2),
        ("RANK(C3,C2:C5,1)", 3),
        ("LARGE(C2:C5,2)+SMALL(C2:C5,1)", 1650.5),
        ("YEAR(B3)*100+MONTH(B3)", 202701),
        ("B3-B2", 3),
        ("DAY(EOMONTH(B3,1))", 28),
        ("EDATE(B2,2)-DATE(2027,2,28)", 0),
        ("ROUND(2.5,0)+ROUND(-2.5,0)+ROUND(1.005,2)", 1.01),
        ("ROUNDUP(1234.1,-2)+ROUNDDOWN(-1.99,1)", 1298.1),
        ("INT(-1.5)", -2),
        ("MOD(-7,3)", 2),
        ("-2^2", 4),
        ("2^3^2", 64),
        ("-(2^2)+10%", -3.9),
        ("1+2*3-4/2", 5),
        ('"1"+1', 2),
        ('1&2="12"', True),
        ('"a"="A"', True),
        ('"가">1', True),
        ("D5=0", True),
        ('D5=""', True),
        ("ISBLANK(D5)", True),
        ("LEFT(A5,2)&RIGHT(A5,1)&MID(A5,4,1)&LEN(A5)", "공책4A5"),
        ('SUBSTITUTE(TRIM("  가  나 ")," ","-")', "가-나"),
        ('SUBSTITUTE("가  나","  "," ")', "가 나"),
        ('UPPER("ab")&LOWER("CD")', "ABcd"),
        ("D5", 0),
        ("'다른 시트'!A2*2", 14),
        ("다른표!A2+1", 9),
    ],
)
def test_ac_010_3_results_are_those_of_excel(formula: str, result: Any) -> None:
    columns = ["상품", "날짜", "값", "수량", "곳", "셈"]
    kinds = ["general", "date", "won", "integer", "general", "general"]
    rows = [
        [*row, {"formula": formula} if number == 0 else None] for number, row in enumerate(SOLD)
    ]
    given = table(columns, rows, formats=kinds)
    for name, number in (("다른 시트", 7), ("다른표", 8)):
        one = {"columns": ["n"], "rows": [[number]]}
        given["sections"].append({"heading": name, "table": one})
    made = make("xlsx", read(given))
    assert made.amiss == ()
    found = load_workbook(io.BytesIO(made.content), data_only=True).worksheets[0]["F2"].value
    assert type(found) is type(result) or not isinstance(found, bool | str)
    assert found == (pytest.approx(result, rel=1e-12) if not isinstance(result, str) else result)
    assert book(made.content).worksheets[0]["F2"].value == f"={formula}"


# Codes that are words, days and numbers among words, a cell with nothing in it.
MIXED = [
    ["101", "2026-12-30", 5, "2027-01-02", None],
    ["102", "2027-01-02", 7, "가", ""],
    ["나*", "2027-02-01", "5", True, "1,234"],
]


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize(
    "formula,result",
    [
        ('COUNTIF(B2:B4,">=2027-01-01")', 2),
        ('COUNTIF(D2:D4,"2027-01-02")', 1),
        ('VLOOKUP("102",A2:C4,3,0)', 7),
        ('MATCH("102",A2:A4,0)', 2),
        ("COUNTIF(C2:C4,5)", 2),
        ('COUNTIF(C2:C4,"<>5")', 1),
        ('COUNTIF(C2:C4,">4")', 2),
        ("COUNTIF(D2:D4,TRUE)", 1),
        ('COUNTIF(D2:D4,"TRUE")', 1),
        ("COUNTIF(C2:C4,E2)", 0),
        ('COUNTIF(A2:A4,"나~*")', 1),
        ('COUNTIF(A2:A4,"*0?")', 2),
        ('COUNTIF(A2:A4,"1*0*2")', 1),
        ('COUNTIF(A2:A4,"' + "*a" * 100 + 'b")', 0),
        ('SUMIF(E2:E4,"",C2:C4)', 12),
        ("COUNTA(E2:E4)", 1),
        ("0.1+0.2=0.3", True),
        ("0.1+0.2-0.3", 0),
        ("0.1+0.2-0.3=0", True),
        ("VLOOKUP(46400,B2:C4,2)", 7),
        ("MATCH(46400,B2:B4)", 2),
        ("YEAR(D2)", 2027),
        ("E4+1", 1235),
        ("E3+1", 1),
        ('"10%"+0', 0.1),
        ("+A4", "나*"),
        ('COUNT("가",1,"2")', 2),
        ('COUNTIF(E2:E4,"<>")', 1),
        ('COUNTIF(E2:E4,"=")', 2),
        ("COUNTBLANK(E2:E4)", 2),
        ('VALUE("2027/1/2")', 46389),
        ('-E2&""', "0"),
        ('LEN("😀가")', 3),
        ('1E20&""', "1E+20"),
        ("SUM(" + ",".join(["1"] * 255) + ")", 255),
        ('SUMPRODUCT(--(A2:A4="102"),C2:C4)', 7),
        ("IFERROR(ROUND(1,999),7)", 7),
        ("IFERROR(SUM(1E308,1E308),7)", 7),
        ('IF(C2=5,"",1)', ""),
    ],
)
def test_ac_010_3_results_where_kinds_are_mixed(formula: str, result: Any) -> None:
    kinds = ["general", "date", *["general"] * 4]
    rows = [[*row, {"formula": formula} if at == 0 else None] for at, row in enumerate(MIXED)]
    made = make("xlsx", read(table(list("abcdef"), rows, formats=kinds)))
    assert made.amiss == ()
    found = load_workbook(io.BytesIO(made.content), data_only=True).active["F2"].value
    if isinstance(result, str | bool):
        assert (found or "") == result and isinstance(found, type(result) | None)
    else:
        assert found == pytest.approx(result, rel=1e-12, abs=1e-15)


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize(
    "formula,says",
    [
        ("SUM(1E308,1E308)", "the error #NUM!"),
        ("1E308+1E308", "the error #NUM!"),
        ("ROUND(1,999)", "the error #NUM!"),
        ("EDATE(B2,999999)", "the error #NUM!"),
        ("EDATE(B2,-99999)", "the error #NUM!"),
        ("STDEV(1E200,2)", "the error #NUM!"),
        ("IF(TRUE,1,B2:B3)", "a block of cells stands"),
        ("IF(TRUE,1,-B2:B3%)", "a block of cells stands"),
        ("IFERROR(1,ABS(B2:B3))", "a block of cells stands"),
        ("SUM(" + ",".join(["1"] * 256) + ")", "255 arguments at most"),
        ('MATCH(">5",A2:A4,0)', "the error #N/A"),
        ('MATCH("<>101",A2:A4,0)', "the error #N/A"),
        ("MATCH(6,C2:C3,-1)", "its list is not in order"),
        ('SUBSTITUTE(D3,"가",D3)&A9', "outside of the table"),
    ],
)
def test_ac_010_3_errors_are_told_and_never_end_the_work(formula: str, says: str) -> None:
    rows = [[*row, {"formula": formula} if at == 0 else None] for at, row in enumerate(MIXED)]
    with pytest.raises(Broken, match=says):
        make("xlsx", read(table(list("abcdef"), rows)))


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_results_come_in_the_order_in_which_they_are_needed() -> None:
    """Whatever stands first: a formula may look at those below it, and at other sheets."""
    rows = [
        [1, {"formula": "B3+1"}],
        [2, {"formula": "B4*10"}],
        [3, {"formula": "SUM(A2:A4)+'둘'!A3"}],
        [None, {"formula": 'IF(B2>0,"","없음")'}],
        [None, {"formula": 'COUNTIF(B2:B5,"<>")+COUNTBLANK(B5:B5)'}],
    ]
    given = table(["a", "b"], rows)
    given["sections"][0]["heading"] = "하나"
    other = {"columns": ["n"], "rows": [[{"formula": "A3*2"}], [{"formula": "2+3"}]]}
    given["sections"].append({"heading": "둘", "table": other})
    made = make("xlsx", read(given))
    assert made.amiss == ()
    found = load_workbook(io.BytesIO(made.content), data_only=True)
    assert [found["하나"][f"B{row}"].value or "" for row in range(2, 7)] == [111, 110, 11, "", 5]
    assert [found["둘"][f"A{row}"].value for row in (2, 3)] == [10, 5]


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_what_is_looked_up_may_stand_beside_a_long_number() -> None:
    rows = [[1234567890123456, "이", 2], ["나", "박", {"formula": "VLOOKUP(A3,A2:B3,2,0)"}]]
    rows.append([None, None, {"formula": 'VLOOKUP("1234567890123456",A2:C2,3,0)'}])
    made = make("xlsx", read(table(["번호", "이름", "값"], rows)))
    assert made.amiss == ()
    found = load_workbook(io.BytesIO(made.content), data_only=True).active
    assert (found["C3"].value, found["C4"].value) == ("박", 2)


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_numbers_at_the_edge_pass_their_check() -> None:
    rows = [[-0.0], [82238700000000000000000], [10**20], [12345678901234.56], [-5e-300], [1e300]]
    for kind in ("general", "won"):
        made = make("xlsx", read(table(["a"], rows, formats=[kind])))
        assert made.amiss == ()
        sheet = book(made.content).active
        assert sheet["A3"].value == "82238700000000000000000"
        assert sheet["A5"].value == 12345678901234.56
        assert sheet.column_dimensions["A"].width <= 255


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_words_that_are_gone_through_count_as_well() -> None:
    rows = [["가나" * 10_000, {"formula": 'COUNTIF(A$2:A$101,"*a*b*c*")'}]] * 100
    with pytest.raises(Broken, match="too many cells"):
        make("xlsx", read(table(["a", "b"], rows * 2)))


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize("text", [LONG * 300, "가" * 9_000, "줄\n" * 200])
def test_ac_010_3_long_paragraph_is_seen_to_its_end(text: str) -> None:
    """A row is 409 points high at most, and what does not fit into it is cut off."""
    made = make("xlsx", read({"sections": [{"paragraphs": [text, "끝"]}]}))
    assert made.amiss == ()
    sheet = book(made.content).active
    cells = [sheet.cell(row, 1) for row in range(1, sheet.max_row + 1)]
    assert len(cells) > 2 and cells[-1].value == "끝"
    assert "".join(one.value for one in cells[:-1]) == text.rstrip(chr(10))
    load_fonts()
    for one in cells:
        high = sheet.row_dimensions[one.row].height
        assert high <= 409
        assert lines_in(one.value, PLAIN, 80 * width_of("0", PLAIN)) * 16 <= high


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("kind", ["xlsx", "csv", "md", "html", "txt", "pdf", "pptx"])
def test_ac_010_5_amounts_keep_their_last_figure(kind: str) -> None:
    rows = [[12345678901234.56, -0.0, 0.7 + 0.1]]
    made = make(kind, read({"sections": [{"table": {"columns": list("abc"), "rows": rows}}]}))
    assert made.amiss == ()
    said = MAKERS[kind].open(made.content).text
    assert "12345678901234.56" in said and "0.8" in said and "-0" not in said


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_sheets_are_ready_to_be_used() -> None:
    """They can be filtered, are printed across, and Excel works them out once more."""
    given = table(["a", "b"], [["=1+1", 2], ["나", {"formula": "B2*2"}]])
    given["sections"].append({"heading": "머리만", "table": {"columns": ["a"], "rows": []}})
    made = make("xlsx", read(given))
    assert made.amiss == ()
    found = book(made.content)
    first, second = found.worksheets
    assert first.auto_filter.ref == "A1:B3"
    assert second.auto_filter.ref is None
    for sheet in (first, second):
        assert sheet.page_setup.orientation == "landscape"
        assert (sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight) == (1, 0)
        assert sheet.sheet_properties.pageSetUpPr.fitToPage
    assert found.calculation.fullCalcOnLoad
    # Without it Excel makes a formula of the words as soon as somebody goes into the cell.
    assert [first[at].quotePrefix for at in ("A2", "A3")] == [True, False]
    assert MAKERS["xlsx"].open(made.content).pages == 2


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_file_without_results_does_not_pass() -> None:
    bare = Workbook()
    bare.active["A1"] = "=1+1"
    out = io.BytesIO()
    bare.save(out)
    with pytest.raises(ValueError, match="no result in A1"):
        MAKERS["xlsx"].open(out.getvalue())


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_as_many_formats_as_columns_and_not_too_many_formulas() -> None:
    with pytest.raises(Broken, match="format"):
        read(table(["a", "b"], [[1, 2]], formats=["integer"]))
    with pytest.raises(Broken, match="5000 formulas at most"):
        make("xlsx", read(table(["a"], [[{"formula": "1+1"}]] * 5_001)))


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_formulas_cannot_take_all_there_is() -> None:
    doubled = [["가나다라"], *([{"formula": f"A{row}&A{row}"}] for row in range(2, 40))]
    with pytest.raises(Broken, match=r"A15 of .*#VALUE!"):
        make("xlsx", read(table(["a"], doubled)))
    grown = [["a" * 30_000, {"formula": 'SUBSTITUTE(A2,"a",A2)'}]]
    with pytest.raises(Broken, match="#VALUE!"):
        make("xlsx", read(table(["a", "b"], grown)))
    many = [[row, {"formula": "SUM(A$2:A$4001)"}] for row in range(4_000)]
    with pytest.raises(Broken, match="too many cells"):
        make("xlsx", read(table(["a", "b"], many)))


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize("formula", ["A2-99999", "A2*99", "A2-A2+3", "COUNTA(A2:A2)"])
def test_ac_010_3_result_that_is_no_day_is_told(formula: str) -> None:
    rows = [["2027-01-02", {"formula": formula}]]
    with pytest.raises(Broken, match=r"B2 of .*is no date"):
        make("xlsx", read(table(["a", "b"], rows, formats=["date", "date"])))


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize(
    "kind,rows,shown",
    [
        ("won", [[100_000_000_000] * 12], "₩1,200,000,000,000"),
        ("won", [[9_999_999_999_999] * 12], "₩119,999,999,999,988"),
        ("percent", [[15.5] * 12], "18600.0%"),
        ("decimal", [[1234567.891] * 12], "14,814,814.69"),
        ("general", [[880123456789] * 12], "10561481481468"),
        ("date", [["2027-01-02"] * 12], "2027-01-02"),
    ],
)
def test_ac_010_3_results_have_room(kind: str, rows: Any, shown: str) -> None:
    """Excel shows a number for which there is no room as a row of hash signs."""
    formula = "MAX(A2:L2)" if kind == "date" else "SUM(A2:L2)"
    columns = [*[f"{month}월" for month in range(1, 13)], "합계"]
    full = [[*row, {"formula": formula}] for row in rows]
    made = make("xlsx", read(table(columns, full, formats=[kind] * 13)))
    assert made.amiss == ()
    sheet = book(made.content).active
    assert sheet.column_dimensions["M"].width >= len(shown) + 1


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_long_numbers_are_shown_with_all_their_figures() -> None:
    """Excel has 8.80123E+12 for a bar code, unless it is told otherwise."""
    rows = [[8801234567890], [123456789012.5], [12345], [2401189400000000], [1.5e16]]
    made = make("xlsx", read(table(["번호"], rows)))
    assert made.amiss == ()
    sheet = book(made.content).active
    assert [sheet[f"A{row}"].number_format for row in range(2, 7)] == [
        "0",
        "0.00",
        "General",
        "0",
        "0",
    ]
    assert [sheet[f"A{row}"].data_type for row in range(2, 7)] == ["n"] * 5
    assert sheet.column_dimensions["A"].width >= 17


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_nothing_is_left_out_of_a_sum_without_a_word() -> None:
    """A number kept as words would be: so nothing is worked out with one."""
    large = table(["금액"], [[2401189400000000], [100], [{"formula": "SUM(A2:A3)"}]])
    made = make("xlsx", read(large))
    results = load_workbook(io.BytesIO(made.content), data_only=True).active
    assert results["A4"].value == 2401189400000100
    with pytest.raises(Broken, match="1234567890123456 has too many figures"):
        make("xlsx", read(table(["번호"], [[1234567890123456], [{"formula": "SUM(A2:A2)"}]])))


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize(
    "day", ["1897-09-25", "1899-12-31", "1900-02-28", "2027-02-30", "20270102"]
)
def test_ac_010_3_day_that_excel_does_not_have_stays_words(day: str) -> None:
    made = make("xlsx", read(table(["날"], [[day], ["1900-03-01"]], formats=["date"])))
    assert made.amiss == ()
    sheet = book(made.content).active
    assert (sheet["A2"].value, sheet["A2"].data_type) == (day, "s")
    assert sheet["A3"].value == datetime(1900, 3, 1)


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_number_in_a_column_of_days_is_told() -> None:
    with pytest.raises(Broken, match="a day is given as 2027-01-02"):
        make("xlsx", read(table(["날"], [[5]], formats=["date"])))


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_length_is_counted_as_excel_does() -> None:
    picture = chr(0x1F600)
    with pytest.raises(Broken, match="31 characters at most"):
        make("xlsx", read({"sections": [{"heading": picture * 16, "paragraphs": ["가"]}]}))
    with pytest.raises(Broken, match="32767 characters at most"):
        make("xlsx", read(table(["a"], [[picture * 17_000]])))
    # A paragraph goes on in the next row.
    assert make("xlsx", read({"sections": [{"paragraphs": [picture * 17_000]}]})).amiss == ()


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_words_like_the_number_of_a_character_stay_as_they_are() -> None:
    """Excel reads _x0041_ as A."""
    words = "_x0041_ 그리고 _x005F_ _x1_"
    made = make("xlsx", read(table(["a"], [[words]])))
    assert made.amiss == ()
    assert book(made.content).active["A2"].value == "_x005F_x0041_ 그리고 _x005F_x005F_ _x1_"


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_paragraphs_have_the_width_of_the_sheet() -> None:
    words = "둘째 줄까지 이어지는 꽤 긴 설명입니다. " * 6
    given = table(["a", "b"], [[1, 2]])
    given["sections"][0]["paragraphs"] = [words]
    given["sections"].append({"heading": "메모", "paragraphs": [words]})
    made = make("xlsx", read(given))
    assert made.amiss == ()
    first, second = book(made.content).worksheets
    (joined,) = first.merged_cells.ranges
    assert (joined.min_row, joined.min_col) == (4, 1) and joined.max_col > 5
    assert second.column_dimensions["A"].width == 80
    for cell in (first["A4"], second["A1"]):
        assert cell.alignment.wrap_text
        assert cell.parent.row_dimensions[cell.row].height >= 30


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_numbers_keep_their_figures_in_every_kind() -> None:
    rows = [[1234567.89, 0.1 + 0.2, 2401189400000000.0, 123456789.123456]]
    for kind in ("xlsx", "csv", "md", "html", "txt", "pdf"):
        made = make(kind, read({"sections": [{"table": {"columns": list("abcd"), "rows": rows}}]}))
        assert made.amiss == ()
        said = MAKERS[kind].open(made.content).text
        for number in ("1234567.89", "0.3", "2401189400000000", "123456789.123456"):
            assert number in said


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_formulas_that_go_round_in_a_circle_are_told() -> None:
    def chain(last: str) -> dict[str, Any]:
        rows = [[{"formula": f"A{number + 1}+1"}] for number in range(2, 400)]
        return table(["a"], [*rows, [{"formula": last}]])

    assert make("xlsx", read(chain("1+1"))).amiss == ()
    with pytest.raises(Broken, match="needs its own result"):
        make("xlsx", read(chain("A200")))


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize(
    "heading", ["가" * 32, "가/나", "a:b", "[1]", "'가'", "왜?", "History", "주문"]
)
def test_ac_010_3_name_that_no_sheet_can_have_is_told(heading: str) -> None:
    sections = [
        {"heading": "주문", "paragraphs": ["가"]},
        {"heading": heading, "paragraphs": ["나"]},
    ]
    with pytest.raises(Broken, match="section 2"):
        make("xlsx", read({"sections": sections}))


@pytest.mark.ac("AC-010-3")
@pytest.mark.parametrize("kind", ["pdf", "pptx", "csv", "md", "txt", "html"])
def test_ac_010_3_formulas_and_formats_are_not_dropped_elsewhere(kind: str) -> None:
    formula = {"sections": [{"table": {"columns": ["a"], "rows": [[{"formula": "1+1"}]]}}]}
    with pytest.raises(Broken, match="no formulas"):
        make(kind, read(formula))
    shown = {"sections": [{"table": {"columns": ["a"], "rows": [[0.1]], "formats": ["percent"]}}]}
    with pytest.raises(Broken, match="no formats"):
        make(kind, read(shown))


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_columns_are_wide_enough_for_numbers() -> None:
    """Excel shows a number for which there is no room as a row of hash signs."""
    rows = [[123456789012, "짧음", "긴 설명입니다 " * 40]]
    made = make("xlsx", read(table(["a", "b", "c"], rows, formats=["won", "general", "general"])))
    sheet = book(made.content).active
    widths = [sheet.column_dimensions[one].width for one in "ABC"]
    assert widths[0] >= len("₩123,456,789,012") + 1
    assert widths[1] < 15 and widths[2] == 60
    assert sheet["C2"].alignment.wrap_text and not sheet["B2"].alignment.wrap_text
    assert sheet.freeze_panes == "A2"


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("how", ["cut", "empty", "words lost", "sheet lost"])
def test_ac_010_5_broken_xlsx_is_found(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    def spoil(content: bytes) -> bytes:
        if how == "cut":
            return content[: len(content) // 2]
        if how == "empty":
            return b""
        file = book(content)
        if how == "words lost":
            file["주문"]["A3"].value = None
        else:
            del file["메모"]
        out = io.BytesIO()
        file.save(out)
        return out.getvalue()

    real = MAKERS["xlsx"]
    spoiled = Maker(lambda one: spoil(real.make(one)), real.open, sheets=True)
    monkeypatch.setitem(docs.MAKERS, "xlsx", spoiled)
    assert make("xlsx", read(ORDERS)).amiss


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_random_sheets_pass_their_check() -> None:
    rng = random.Random(6)
    letters = "가나다라마바사 abc 0123 .,;:!?()[]{}<>&'\"/*_-+=~%#@ …·①→😀\n\t"

    def some(most: int) -> str:
        return "".join(rng.choices(letters, k=rng.randrange(1, most)))

    for _ in range(40):
        columns = rng.randrange(1, 9)
        cells = [
            some(50),
            some(200),
            rng.random(),
            rng.random() * 1e20,
            -rng.randrange(10**18),
            None,
        ]
        rows = [[rng.choice(cells) for _ in range(columns)] for _ in range(rng.randrange(25))]
        section = {
            "paragraphs": [some(300) for _ in range(rng.randrange(4))],
            "bullets": [some(150) for _ in range(rng.randrange(4))],
            "table": {"columns": [some(12) for _ in range(columns)], "rows": rows},
        }
        assert make("xlsx", read({"title": some(80), "sections": [section] * 2})).amiss == ()


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_sums_have_more_room_than_what_they_are_of() -> None:
    rows = [[99_999_999]] * 50 + [[{"formula": "SUM(A2:A51)"}]]
    made = make("xlsx", read(table(["금액"], rows, formats=["won"])))
    assert book(made.content).active.column_dimensions["A"].width >= len("₩4,999,999,950") + 1


@pytest.mark.ac("AC-010-3")
def test_ac_010_3_formulas_are_worked_out_when_the_file_is_opened() -> None:
    """Their results are not in the file: without this a sum would be shown as empty."""
    assert book(make("xlsx", read(ORDERS)).content).calculation.fullCalcOnLoad

"""Document checks, retries, text files and unsupported formats."""

import csv
import html
import io
import json
import random
import re
import unicodedata
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fakes.postgres import Server, server
from markdown_it import MarkdownIt
from test_f013_triage import HIDING, KEY, WORK
from test_f018_loop import PLAN, Work

from mindo import docs
from mindo.docs import MAKERS, Broken, Maker, file_name, instead_of, kind_of, make, read
from mindo.docs.check import Seen, amiss
from mindo.docs.text import make_csv
from mindo.messengers import outbox
from mindo.messengers.sender import Sender
from mindo.redact import Redactor
from mindo.store import Store, migrate
from mindo.tools.docs import document_tools

GIVE_UP = ("give_up", {"done": "a", "why": "b", "needed": "c"})
TEXT_KINDS = ["md", "txt", "html"]
SAID = "주문은 모두 7건이며, 지난주보다 2건 늘었습니다."
REPORT = {
    "title": "주간 주문 현황",
    "sections": [
        {"heading": "요약", "paragraphs": [SAID, "둘째 줄\n셋째 줄"], "bullets": ["첫째", "둘째"]},
        {"table": {"columns": ["상품", "수량"], "rows": [["연필", 3], ["지우개 | 큰 것", 4.5]]}},
    ],
}
ORDERS = {"sections": [{"table": {"columns": ["상품", "수량"], "rows": [["연필", 3]]}}]}
# What could be taken for something else in one of the kinds of files.
NASTY = [
    "<script>alert(1)</script> & <b>굵게</b>",
    "**굵게** _기울임_ `코드` [이름](http://x) # 제목",
    "# 제목 아님",
    "- 목록 아님\n+ 이것도\n1. 이것도\n2) 이것도",
    "끝에 역슬래시 \\",
    "\\*이미 적힘\\*",
    "a | b || c, \"따옴표\" '하나'",
    "&lt;이미 바뀐 것&gt; &amp;",
    "<br>",
    "===\n---\n~~~",
    "    네 칸 들여쓰기",
    "😀 한글 日本語 ภาษาไทย עברית",
    "기간은 3~5일, 비용은 7~9만원입니다. ~~1만원~~ ~~~",
    "&copy; &amp;lt; &#35;",
    "1.\t주문 확인\n2) 배송",
    "http://x.kr/a_b_c?d=1&e=~f 와 https://y.kr/_z_. 그리고 www.a_b_c.kr, me_a@b_c.kr",
    "값은 $5 이고 $6 입니다",
    "가́ é",
]


@pytest.mark.ac("AC-010-8")
@pytest.mark.parametrize("kind", TEXT_KINDS)
@pytest.mark.parametrize("words", NASTY)
def test_ac_010_8_everything_described_is_in_the_file_as_it_is(kind: str, words: str) -> None:
    section = {
        "heading": words,
        "paragraphs": [words, SAID],
        "bullets": [words],
        "table": {"columns": [words, "b"], "rows": [[words, 1]]},
    }
    made = make(kind, read({"title": words, "sections": [section]}))
    assert made.amiss == ()
    assert squeezed(shown_by(kind, made.content)).count(squeezed(words)) >= 6


def squeezed(text: str) -> str:
    return "".join(unicodedata.normalize("NFC", text).split())


def shown_by(kind: str, content: bytes) -> str:
    """What somebody sees who opens the file, by another way than that of the check."""
    text = content.decode()
    if kind == "md":
        rules = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])
        text = rules.render(text)
        assert not re.search("<(s|em|strong|code|a|img|script|b|ol)[ >]", text), text
    if kind in ("md", "html"):
        text = text.partition("<body>")[2] or text
        text = html.unescape(re.sub("<[^<>]*>", "", text))
    return text


@pytest.mark.ac("AC-010-8")
def test_ac_010_8_markdown_is_safe_in_other_dialects_too() -> None:
    """Some strike out between single tildes, take dollars for formulas, or call people."""
    words = "3~5일 $5 @팀 a_b#1 www.x_y.kr <b>굵게</b> [이름](주소)"
    content = make("md", read({"sections": [{"paragraphs": [words]}]})).content.decode().strip()
    for mark in "~$@_#<[":
        assert content.count(chr(92) + mark) == content.count(mark)
    assert "www" + chr(92) + "." in content


@pytest.mark.ac("AC-010-8")
def test_ac_010_8_html_shows_words_and_runs_nothing() -> None:
    content = make("html", read({"title": NASTY[0], "sections": [{"paragraphs": NASTY}]})).content
    text = content.decode()
    assert "<script" not in text and '<meta charset="utf-8">' in text
    assert text.count("&lt;script&gt;") == 3


@pytest.mark.ac("AC-010-8")
def test_ac_010_8_markdown_is_laid_out() -> None:
    lines = make("md", read(REPORT)).content.decode().splitlines()
    assert lines[0] == "# 주간 주문 현황"
    assert "## 요약" in lines and "- 첫째" in lines
    assert lines[-4:-1] == ["| 상품 | 수량 |", "| --- | --- |", "| 연필 | 3 |"]
    assert "| 지우개 \\| 큰 것 | 4.5 |" in lines


@pytest.mark.ac("AC-010-8")
def test_ac_010_8_csv_is_read_as_it_was_described() -> None:
    rows = [["연필, 빨강", 3], ['"큰" 것\n두 줄', -4.5], [None, True], ["-3", 0]]
    document = read({"sections": [{"table": {"columns": ["상품", "수량"], "rows": rows}}]})
    made = make("csv", document)
    assert made.amiss == ()
    assert made.content.startswith(b"\xef\xbb\xbf")  # or Korean is not read as that
    there = list(csv.reader(io.StringIO(made.content.decode("utf-8-sig"), newline="")))
    assert there == [
        ["상품", "수량"],
        ["연필, 빨강", "3"],
        ['"큰" 것\n두 줄', "-4.5"],
        ["", "TRUE"],
        ["'-3", "0"],
    ]


@pytest.mark.ac("AC-010-8")
@pytest.mark.parametrize(
    "cell",
    [
        '=HYPERLINK("http://x")',
        "+1+1",
        "-1+cmd|'/c'!A0",
        "@SUM(A1)",
        " =1+1",
        chr(10) + "=1",
        chr(0xFF1D) + "1+1",
        chr(0xA0) + "+1",
    ],
)
def test_ac_010_8_csv_runs_nothing_when_it_is_opened(cell: str) -> None:
    table = {"columns": [cell, "b"], "rows": [[cell, 1]]}
    made = make("csv", read({"sections": [{"table": table}]}))
    assert made.amiss == ()
    rows = csv.reader(io.StringIO(made.content.decode("utf-8-sig"), newline=""))
    head, first = rows
    assert first[0] == f"'{cell}"
    assert head[0][:1] == "'"


@pytest.mark.ac("AC-010-8")
@pytest.mark.parametrize(
    "given",
    [
        REPORT,
        {"sections": [{"paragraphs": ["글만"]}]},
        {"title": "제목", **ORDERS},
        {"sections": [*ORDERS["sections"], *ORDERS["sections"]]},
    ],
)
def test_ac_010_8_csv_is_one_table_and_says_so(given: Any) -> None:
    with pytest.raises(Broken, match="one table"):
        make_csv(read(given))


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize("kind", ["md", "csv", "txt", "html"])
def test_ac_010_5_format_error_is_found(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """(a): it has to open."""
    real = MAKERS[kind]
    given = read(ORDERS)
    for spoil in (lambda whole: b"\xff\xfe\x00" + whole, lambda whole: b""):
        broken = Maker(lambda one, spoil=spoil: spoil(real.make(one)), real.open)
        monkeypatch.setitem(docs.MAKERS, kind, broken)
        assert make(kind, given).amiss
    monkeypatch.setitem(docs.MAKERS, kind, Maker(lambda one: 1 / 0, real.open))  # type: ignore[arg-type,return-value]
    assert "ZeroDivisionError" in str(make(kind, given).amiss[0])


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_html_that_breaks_off_is_found() -> None:
    content = make("html", read(REPORT)).content
    with pytest.raises(ValueError, match="breaks off"):
        MAKERS["html"].open(content[:-20])


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_each_thing_that_is_checked_is_told() -> None:
    def told(seen: Seen) -> list[str]:
        return [str(one) for one in amiss(seen, [SAID])]

    assert told(Seen(1, SAID)) == []
    assert told(Seen(0, SAID)) == ["it has no page"]  # (b)
    assert told(Seen(1, SAID + chr(0xFFFD))) == ["characters were lost in it (U+FFFD)"]  # (c)
    assert told(Seen(1, SAID[:-3])) == [f"this is missing in it: {SAID}"]
    assert told(Seen(1, SAID, ("Noto",))) == ["the font Noto is not in the file"]  # (d)


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize(
    "there,missing",
    [
        ("연도 2026 / 20 / 26 / 2 / 20", []),
        ("20 / 2 / 20 / 26 연도 2026", []),  # in another order
        ("연도 2026 / 26 / 2 / 20", ["20"]),
        ("연도 2026 / 20 / 20", ["26", "2"]),
        ("연도 2026", ["20", "26", "2"]),
    ],
)
def test_ac_010_5_part_of_another_text_does_not_stand_for_one(
    there: str, missing: list[str]
) -> None:
    found = amiss(Seen(1, there), ["연도 2026", "20", "26", "2", "20"])
    assert bool(found) == bool(missing)
    assert {one.what for one in found} >= set(missing)


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_broken_lines_and_other_writing_are_no_loss() -> None:
    wrapped = SAID.replace(" ", "\n")
    assert amiss(Seen(1, wrapped), [SAID]) == []
    assert amiss(Seen(1, unicodedata.normalize("NFD", SAID)), [SAID]) == []


@pytest.mark.ac("AC-010-5")
@pytest.mark.parametrize(
    "given,says",
    [
        ({"title": "깨진 � 글", "sections": []}, "U+FFFD"),
        ({"sections": []}, "nothing in it"),
        ({"sections": [{"paragraphs": ["  ", "\u0000"]}]}, "nothing in it"),
        ({"sections": [{"table": {"columns": ["a"], "rows": [["1", "2"]]}}]}, "row 1 has 2"),
        ({"sections": [{"text": "a"}]}, "sections.0.text"),
        ({"sections": [{"table": {"columns": ["a"], "rows": [[float("inf")]]}}]}, "table"),
    ],
)
def test_ac_010_5_description_that_cannot_work_is_refused_at_once(given: Any, says: str) -> None:
    with pytest.raises(Broken) as error:
        read(given)
    assert says in str(error.value)


@pytest.mark.ac("AC-010-8")
@pytest.mark.parametrize(
    "wanted,name",
    [
        ("주문 현황", "주문 현황.md"),
        ("주문 현황.md", "주문 현황.md"),
        ("보고.MD", "보고.md"),
        ("../../etc/passwd", "etc passwd.md"),
        ("a\\b:c*d?.md", "a b c d.md"),
        ("줄\n바꿈‮\u0000​", "줄 바꿈.md"),
        ("", "document.md"),
        ("...", "document.md"),
        (".md", "document.md"),
        ("CON", "document CON.md"),
        ("nul.txt", "document nul.txt.md"),
        (".bashrc", "bashrc.md"),
        (unicodedata.normalize("NFD", "한글"), "한글.md"),
    ],
)
def test_ac_010_8_name_of_a_file_is_safe_anywhere(wanted: str, name: str) -> None:
    assert file_name(wanted, "md") == name


@pytest.mark.ac("AC-010-8")
def test_ac_010_8_any_name_at_all_becomes_one_file() -> None:
    rng = random.Random(1)
    signs = "가é./\\:‮\u0000\n *한" + chr(0x1F600)
    for _ in range(3_000):
        name = file_name("".join(rng.choices(signs, k=rng.randrange(200))), "md")
        assert Path(name).name == name and name.endswith(".md")
        assert len(name.encode()) <= 200 and name.isprintable()


@pytest.mark.ac("AC-010-7")
@pytest.mark.parametrize(
    "wanted,kind",
    [
        ("PDF", "pdf"),
        (".md", "md"),
        (" Markdown ", "md"),
        ("Word", "docx"),
        ("HWP", "hwp"),
        ("엑셀 파일", "xlsx"),
        ("한글", "hwp"),
        ("한글 문서", "hwp"),
        ("아래한글", "hwp"),
        ("Word 문서", "docx"),
        ("워드문서 파일", "docx"),
        ("MS Word", "docx"),
        ("Microsoft Excel", "xlsx"),
        ("PDF document", "pdf"),
        ("문서", "문서"),
        ("md파일", "md"),
        ("Plain Text", "txt"),
    ],
)
def test_ac_010_7_kind_is_known_however_it_is_written(wanted: str, kind: str) -> None:
    assert kind_of(wanted) == kind


@pytest.mark.ac("AC-010-7")
def test_ac_010_7_what_is_offered_can_be_made(monkeypatch: pytest.MonkeyPatch) -> None:
    for wanted in ("hwp", "doc", "xls", "ppt", "zip", ""):
        assert instead_of(wanted) in MAKERS
    for one in ("pdf", "docx", "xlsx", "pptx"):
        monkeypatch.setitem(docs.MAKERS, one, MAKERS["txt"])
    offered = [instead_of(one) for one in ("hwp", "doc", "xls", "ppt", "zip")]
    assert offered == ["docx", "docx", "xlsx", "pptx", "pdf"]


# With a task


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        migrate(started.url("template1"), HIDING)
        yield started


class Writing(Work):
    def __init__(self, store: Store, folder: Path) -> None:
        super().__init__(store)
        self.folder = folder
        for tool in document_tools(HIDING, folder):
            self.registry.add(tool)

    async def makes(self, *calls: tuple[str, Any]) -> None:
        """The LLM makes each of these calls in a reply of its own, and gives up then."""
        self.calls(("plan", PLAN))
        for one in calls:
            self.calls(one)
        self.calls(GIVE_UP)
        await self.work()
        sender = Sender(self.store, HIDING, lambda name: self.adapter)
        while await sender.send_due():
            pass

    def files(self) -> list[Path]:
        return [one for one in self.folder.rglob("*") if one.is_file()]


@pytest.fixture
async def world(postgres: Server, tmp_path: Path) -> AsyncIterator[Writing]:
    opened = Store(postgres.url(postgres.new_database()), HIDING, most_connections=6)
    await opened.open()
    async with opened.transaction() as connection:
        await outbox.register(connection, [WORK])
    yield Writing(opened, tmp_path / "files")
    await opened.close()


def document(kind: str, name: str = "주문 현황", **more: Any) -> tuple[str, Any]:
    given = ORDERS if kind == "csv" else REPORT
    return "doc_create", {"kind": kind, "name": name, **given, **more}


@pytest.mark.docker
@pytest.mark.ac("AC-010-8")
@pytest.mark.parametrize("kind", ["md", "csv", "txt", "html"])
async def test_ac_010_8_file_comes_into_the_thread(world: Writing, kind: str) -> None:
    thread = await world.asked("@mindo 주문 현황을 파일로 줘")
    await world.makes(
        document(kind), ("send_file", {"file": f"주문 현황.{kind}", "text": "여기요"})
    )

    assert ("C1", thread, "여기요", [f"주문 현황.{kind}"]) in world.played.sent
    (path,) = world.files()
    assert "연필" in path.read_text("utf-8-sig")
    assert path.stat().st_mode & 0o077 == 0
    ((name, version, stored, title),) = await world.rows(
        "SELECT name, version, path, spec->'sections'->0 IS NOT NULL FROM artifacts"
    )
    assert (name, version, stored, title) == (f"주문 현황.{kind}", 1, str(path), True)


@pytest.mark.docker
@pytest.mark.ac("AC-010-7")
async def test_ac_010_7_requester_is_told_what_can_be_made(world: Writing) -> None:
    thread = await world.asked("@mindo 한글 파일로 줘")
    await world.makes(document("hwp"))
    told = next(body for under, body in await world.said() if "HWP" in body)
    assert (thread, told) in await world.said()
    assert "만들 수 없습니다" in told and "CSV" in told and "대신" in told
    assert world.files() == []
    assert await world.rows("SELECT 1 FROM artifacts") == []


def spoils(monkeypatch: pytest.MonkeyPatch, kind: str, times: int) -> list[int]:
    """The first so many files lack something."""
    made: list[int] = []
    real = MAKERS[kind]

    def lacking(given: Any) -> bytes:
        made.append(1)
        content = real.make(given)
        return content if len(made) > times else content.replace("주문은".encode(), b"")

    monkeypatch.setitem(docs.MAKERS, kind, Maker(lacking, real.open))
    return made


@pytest.mark.docker
@pytest.mark.ac("AC-010-5")
async def test_ac_010_5_file_that_lacks_something_is_made_again(
    world: Writing, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = spoils(monkeypatch, "md", 2)
    await world.asked()
    send = ("send_file", {"file": "주문 현황.md"})
    await world.makes(document("md"), send, document("md"), document("md"), send)
    assert len(made) == 3
    results = [told for _, told in await world.results()]
    assert sum("this is missing in it: 주문은 모두 7건이며" in told for told in results) == 2
    assert sum("there is no such file" in told for told in results) == 1
    assert [files for *_, files in world.played.sent if files] == [["주문 현황.md"]]
    assert await world.rows("SELECT 1 FROM failed_documents") == []


@pytest.mark.docker
@pytest.mark.ac("AC-010-9")
async def test_ac_010_9_after_three_times_it_is_told_and_nothing_is_sent(
    world: Writing, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = spoils(monkeypatch, "md", 99)
    thread = await world.asked()
    names = ["하나", "둘", "셋", "넷"]  # another name is no new beginning
    await world.makes(*(document("md", name) for name in names))
    assert len(made) == 3
    told = [body for under, body in await world.said() if under == thread and "3번" in body]
    assert len(told) == 1
    assert "'셋.md'" in told[0] and "이 글이 빠졌습니다: 주문은 모두 7건이며" in told[0]
    assert world.files() == []
    assert not any(files for *_, files in world.played.sent)


@pytest.mark.docker
@pytest.mark.ac("AC-010-5")
async def test_ac_010_5_secret_goes_into_no_file(world: Writing) -> None:
    await world.asked()
    tool, _ = document_tools(HIDING, world.folder)

    class Context:
        task = 1
        transaction = world.store.transaction

    table = {"columns": ["a", "b"], "rows": [["1", "2"], ["3", KEY]]}
    given = {"kind": "md", "name": "a", "title": "t"}
    sections = [{"paragraphs": ["글", f"열쇠는 {KEY}"]}, {"table": table}]
    came = await tool.run({**given, "sections": sections}, Context())
    assert came["where"] == [
        "section 1, paragraph 2",
        "section 2, row 2, column 2 of the table",
    ]
    named = {**given, "name": KEY, "title": KEY, "sections": [{"paragraphs": ["a"]}]}
    assert (await tool.run(named, Context()))["where"] == ["the name", "the title"]
    assert world.files() == []


@pytest.mark.docker
@pytest.mark.ac("AC-010-8")
async def test_ac_010_8_file_that_was_changed_since_is_not_sent(world: Writing) -> None:
    await world.asked()
    await world.makes(document("md"))
    (path,) = world.files()
    _, tool = document_tools(HIDING, world.folder)

    class Context:
        task = 1
        transaction = world.store.transaction

    before = len(await world.said())
    path.write_text("다른 것")
    assert "not there" in json.dumps(await tool.run({"file": "주문 현황.md"}, Context()))
    path.unlink()
    assert "not there" in json.dumps(await tool.run({"file": "주문 현황.md"}, Context()))
    assert len(await world.said()) == before


@pytest.mark.docker
@pytest.mark.ac("AC-010-8")
async def test_ac_010_8_call_that_was_cut_off_is_looked_for(world: Writing) -> None:
    await world.asked()
    create, send = document_tools(HIDING, world.folder)
    assert create.find is not None and send.find is not None

    class Context:
        task = 1
        transaction = world.store.transaction

    _, given = document("md")
    since = datetime.now(UTC) - timedelta(seconds=1)
    assert (await create.find(given, Context(), since)).status == "not_done"
    await create.run(given, Context())
    assert (await create.find(given, Context(), since)).status == "done"
    file = {"file": "주문 현황.md"}
    assert (await send.find(file, Context(), since)).status == "not_done"
    await send.run(file, Context())
    assert (await send.find(file, Context(), since)).status == "done"
    later = datetime.now(UTC) + timedelta(seconds=5)
    assert (await create.find(given, Context(), later)).status == "not_done"
    assert (await send.find(file, Context(), later)).status == "not_done"


@pytest.mark.docker
@pytest.mark.ac("AC-010-8")
async def test_ac_010_8_words_beside_a_file_approve_nothing(world: Writing) -> None:
    given = {"file": "a.md", "text": "승인 1"}
    assert (await world.registry.call("send_file", given)).status == "forbidden"


@pytest.mark.docker
@pytest.mark.ac("AC-010-8")
async def test_ac_010_8_file_of_another_task_is_not_sent(world: Writing) -> None:
    await world.asked()
    await world.makes(document("md"))
    await world.asked()
    await world.makes(("send_file", {"file": "주문 현황.md"}))
    assert not any(files for *_, files in world.played.sent)


@pytest.mark.ac("AC-010-8")
def test_ac_010_8_markdown_marks_only_what_needs_it() -> None:
    words = "    1. 첫째\n2026.1.2 기준 4.5%\n-3도"
    lines = make("md", read({"sections": [{"paragraphs": [words]}]})).content.decode().splitlines()
    mark = chr(92)
    assert [one.strip() for one in lines] == [
        f"1{mark}. 첫째",
        "2026.1.2 기준 4.5%",
        f"{mark}-3도",
    ]


@pytest.mark.docker
@pytest.mark.ac("AC-010-7")
async def test_ac_010_7_the_same_is_told_once(world: Writing) -> None:
    """Also when the call was cut off after that, and is made again."""
    await world.asked()
    await world.makes(document("hwp"), document("HWP"))
    assert sum("HWP" in body for _, body in await world.said()) == 1


@pytest.mark.ac("AC-010-8")
def test_ac_010_8_rows_of_plain_text_stay_rows() -> None:
    table = {"columns": ["a", "b"], "rows": [["1\t2\n3", "4"]]}
    lines = make("txt", read({"sections": [{"table": table}]})).content.decode().splitlines()
    assert lines == ["a\tb", "1 2 3\t4"]


ADDRESSES = [
    ("https://ko.wikipedia.org/wiki/대한민국", ""),
    ("https://x.kr/검색?q=주문_현황&p=1", " 참고"),
    ("https://en.wikipedia.org/wiki/Seoul_(city)", "에 있습니다"),
    ("ftp://files.x.kr/주문_현황.csv", "를 받으세요"),
    ("HTTP://x.kr/a_b", ", 그리고"),
    ("Https://x.kr/a_b?c=1&d=2", ")"),
    ("https://예시.kr/a_b", "."),
    ("https://x.kr/a|b", " 막대"),
    ("https://x.kr/a", "를 보세요"),
    ("https://x.kr/~a*b*/[c]#d", "입니다."),
    ("http://x.kr", "에서"),
    ("https://x.kr/wiki/가", " 와"),
    ("https://ko.wikipedia.org/wiki/%EB%8C%80%ED%95%9C", " 참고"),
    ("https://x.kr/a%20b.pdf?q=%EA%5B0%5D&lt;", "에서는"),
    ("https://xn--vv4b11d.kr/%7Euser", "(공식)"),
    ("http://[서버주소]:8080/login", ""),
    ("https://x.kr/a,https://www.y_z.kr/b", "」처럼"),
]


@pytest.mark.ac("AC-010-8")
@pytest.mark.parametrize("kind", TEXT_KINDS)
@pytest.mark.parametrize("address,behind", ADDRESSES)
def test_ac_010_8_address_reads_as_it_was_written(kind: str, address: str, behind: str) -> None:
    """And it is no link: nobody can tell for certain where it ends."""
    words = f"자료: {address}{behind}"
    table = {"columns": [words], "rows": [[words]]}
    section = {"heading": words, "paragraphs": [words], "bullets": [words], "table": table}
    made = make(kind, read({"title": words, "sections": [section]}))
    assert made.amiss == ()
    assert squeezed(shown_by(kind, made.content)).count(squeezed(words)) >= 6
    if kind == "md":
        text = made.content.decode()
        assert text.count("://") == text.count(chr(92) + "://")
        assert "<http" not in text.lower()


@pytest.mark.ac("AC-010-8")
@pytest.mark.parametrize("kind", ["md", "html"])
def test_ac_010_8_lines_keep_their_indentation(kind: str) -> None:
    words = "def f():\n    return 1\n\tg()"
    made = make(kind, read({"sections": [{"paragraphs": [words], "bullets": [words]}]}))
    assert made.amiss == ()
    seen = MAKERS[kind].open(made.content).text.replace(chr(0xA0), " ").expandtabs(4)
    assert seen.count("    return 1") == 2 and seen.count("    g()") == 2
    if kind == "html":
        assert "white-space:pre-wrap" in made.content.decode()


@pytest.mark.ac("AC-010-8")
def test_ac_010_8_words_make_no_table_and_leave_no_list() -> None:
    sections = [{"paragraphs": ["a | b\n:- | -:", "a | b\n:-"], "bullets": ["\n\n첫째\n\n"]}]
    made = make("md", read({"sections": sections}))
    assert made.amiss == ()
    shown = MarkdownIt("commonmark").enable("table").render(made.content.decode())
    assert "<table>" not in shown and "<li>첫째</li>" in shown


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_what_parted_two_lines_still_parts_them() -> None:
    document = read({"sections": [{"paragraphs": ["가\x0b나\r\n다\u2028라\x00마"]}]})
    assert document.sections[0].paragraphs == ["가\n나\n다\n라마"]


@pytest.mark.docker
@pytest.mark.ac("AC-010-5")
async def test_ac_010_5_secret_is_looked_for_as_it_was_given(world: Writing) -> None:
    await world.asked()
    hiding = Redactor(["p@ss  word-1"])
    tool, send = document_tools(hiding, world.folder)

    class Context:
        task = 1
        transaction = world.store.transaction

    given = {"kind": "md", "name": "a", "title": "p@ss  word-1", "sections": [{"bullets": ["a"]}]}
    assert (await tool.run(given, Context()))["where"] == ["the texts as they were given"]
    for name in ("\x00", "\ud800"):
        assert "no such file" in (await send.run({"file": name}, Context()))["error"]


@pytest.mark.ac("AC-010-8")
def test_ac_010_8_lines_and_points_stay_apart() -> None:
    words = "첫 줄\n둘째 줄"
    table = {"columns": ["칸"], "rows": [[words]]}
    section = {"paragraphs": [words], "bullets": [words, "점"], "table": table}
    document = read({"sections": [section]})
    rules = MarkdownIt("commonmark", {"html": True}).enable("table")
    for shown in (
        rules.render(make("md", document).content.decode()),
        make("html", document).content.decode(),
    ):
        assert len(re.findall("첫 줄<br ?/?>\\s*둘째 줄", shown)) == 3
        assert shown.count("<li>") == 2
    lines = make("txt", document).content.decode().splitlines()
    assert lines == [
        "첫 줄",
        "둘째 줄",
        "",
        "- 첫 줄",
        "둘째 줄",
        "- 점",
        "",
        "칸",
        "첫 줄 둘째 줄",
    ]


@pytest.mark.ac("AC-010-8")
@pytest.mark.parametrize("kind", ["md", "txt", "html", "csv"])
def test_ac_010_8_mark_at_the_beginning_of_a_text_is_no_loss(kind: str) -> None:
    table = {"columns": ["﻿칸"], "rows": [["﻿글"]]}
    sections = [{"table": table}]
    if kind != "csv":
        sections.insert(0, {"paragraphs": ["﻿첫 글"]})  # type: ignore[dict-item]
    assert make(kind, read({"sections": sections})).amiss == ()


@pytest.mark.ac("AC-010-8")
@pytest.mark.parametrize(
    "before", [chr(9), chr(10), chr(0x200B), chr(0x200B) + chr(0xA0)], ids=["tab", "line", "a", "b"]
)
def test_ac_010_8_csv_runs_nothing_behind_what_cannot_be_seen(before: str) -> None:
    table = {"columns": ["a", "b"], "rows": [[f"{before}=1+1", "1\t=2"]]}
    content = make("csv", read({"sections": [{"table": table}]})).content.decode("utf-8-sig")
    ((cell, other),) = list(csv.reader(io.StringIO(content, newline="")))[1:]
    assert cell.startswith("'") and not other.startswith("'")


@pytest.mark.docker
@pytest.mark.ac("AC-010-8")
async def test_ac_010_8_newest_file_of_that_name_is_sent(world: Writing) -> None:
    await world.asked()
    newer = document("md", title="고친 것")
    await world.makes(document("md"), newer, ("send_file", {"file": "주문 현황.md"}))
    ((files,),) = await world.rows("SELECT files FROM outbox WHERE files <> '[]'")
    ((path,),) = await world.rows("SELECT path FROM artifacts ORDER BY id DESC LIMIT 1")
    assert files == [path]


@pytest.mark.docker
@pytest.mark.ac("AC-010-5")
async def test_ac_010_5_secret_that_is_spread_over_texts_is_found(world: Writing) -> None:
    await world.asked()
    tool, send = document_tools(Redactor(["red fox\nblue ox"]), world.folder)

    class Context:
        task = 1
        transaction = world.store.transaction

    given = {"kind": "md", "name": "a", "sections": [{"paragraphs": ["red fox", "blue ox"]}]}
    assert (await tool.run(given, Context()))["where"] == ["the texts taken together"]
    assert send.find is not None
    for name in ("\x00", "\ud800"):
        found = await send.find({"file": name}, Context(), datetime.now(UTC))
        assert found.status == "not_done"


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_csv_with_uneven_rows_is_no_table() -> None:
    with pytest.raises(ValueError, match="same length"):
        MAKERS["csv"].open(b"a,b\r\n1\r\n")


@pytest.mark.ac("AC-010-5")
def test_ac_010_5_marks_that_strike_out_are_seen_by_the_check() -> None:
    assert "~~" not in MAKERS["md"].open("~~가~~ 나".encode()).text


@pytest.mark.ac("AC-010-8")
def test_ac_010_8_dash_alone_is_nothing_to_work_out() -> None:
    content = make("csv", read({"sections": [{"table": {"columns": ["a"], "rows": [["-"]]}}]}))
    assert content.content.decode("utf-8-sig").splitlines() == ["a", "-"]


@pytest.mark.docker
@pytest.mark.ac("AC-010-5")
async def test_ac_010_5_secret_that_the_file_puts_together_is_found(world: Writing) -> None:
    await world.asked()
    tool, _ = document_tools(Redactor(["red fox blue ox"]), world.folder)

    class Context:
        task = 1
        transaction = world.store.transaction

    table = {"columns": ["a"], "rows": [["red fox\nblue ox"]]}
    given = {"kind": "txt", "name": "a", "sections": [{"table": table}]}
    assert "secrets" in (await tool.run(given, Context()))["error"]
    assert world.files() == []

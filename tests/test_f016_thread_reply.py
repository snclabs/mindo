"""Routing thread replies and status questions."""

import asyncio
import json
import random
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fakes.postgres import Server, server
from test_f013_triage import CONFIG, HIDING, KEY, WORK, World

from mindo.messengers import outbox
from mindo.queue import Queue
from mindo.store import Store, StoreError, migrate
from mindo.tasks import TaskStatus
from mindo.words import is_all

pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        migrate(started.url("template1"), HIDING)
        yield started


@pytest.fixture
async def world(postgres: Server) -> AsyncIterator[World]:
    opened = Store(postgres.url(postgres.new_database()), HIDING, most_connections=8)
    await opened.open()
    async with opened.transaction() as connection:
        await outbox.register(connection, [WORK])
    yield World(opened)
    await opened.close()


async def a_task(world: World, body: str = "주문을 정리해 줘", **more: Any) -> tuple[int, str]:
    """A request that was taken on; gives the number of its task and its thread."""
    number = await world.comes(body, **({"mentions_mindo": True} | more))
    await world.triage.accept_due()
    ((task,),) = await world.rows("SELECT max(id) FROM tasks")
    return int(task), number


async def set_to(world: World, task: int, status: str, plan: Any = None) -> None:
    async with world.store.transaction() as connection:
        await connection.execute(
            "UPDATE tasks SET status = %s, plan = %s::jsonb WHERE id = %s",
            (status, None if plan is None else json.dumps(plan), task),
        )


async def status_of(world: World, task: int) -> str:
    ((status,),) = await world.rows(f"SELECT status FROM tasks WHERE id = {task}")  # noqa: S608
    return str(status)


async def heard(world: World, task: int) -> list[tuple[str, str]]:
    return [(one.kind, one.payload["text"]) for one in await world.store.events(task)][1:]


async def told(world: World) -> str:
    """What mindo said last."""
    return (await world.said())[-1][1]


@pytest.mark.ac("AC-008-8")
@pytest.mark.parametrize("sender", ["U1", "U3", "U2"], ids=["who asked", "another", "approver"])
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("queued", "queued"),
        ("running", "running"),
        ("waiting_answer", "queued"),
        ("waiting_approval", "waiting_approval"),
        ("at_limit", "at_limit"),
    ],
)
async def test_ac_008_8_reply_goes_to_the_task_and_an_answer_wakes_it(
    world: World, sender: str, before: str, after: str
) -> None:
    task, thread = await a_task(world)
    await set_to(world, task, before)
    await world.comes("이번 달 것만", thread=thread, sender=sender)
    await world.triage.accept_due()

    assert len(await world.tasks()) == 1
    entries = await heard(world, task)
    assert entries[0] == ("reply", "이번 달 것만")
    # Only at a limit mindo has something to ask once more.
    assert [kind for kind, _ in entries[1:]] == (["limit"] if before == "at_limit" else [])
    assert await status_of(world, task) == after
    assert world.llm.received == 0


@pytest.mark.ac("AC-008-8")
async def test_ac_008_8_word_of_a_stranger_wakes_nothing(world: World) -> None:
    task, thread = await a_task(world)
    await set_to(world, task, "waiting_answer")
    await world.comes("네", thread=thread, sender="U9")
    await world.comes("네", thread=thread, sender="U9", mentions_mindo=True)
    await world.triage.accept_due()
    assert await heard(world, task) == []
    assert await status_of(world, task) == "waiting_answer"


@pytest.mark.ac("AC-008-8")
async def test_ac_008_8_answer_that_comes_as_the_task_begins_to_wait_is_not_lost(
    world: World,
) -> None:
    """The worker is just about to put the task down to wait when the answer is there."""
    task, thread = await a_task(world)
    lease = await Queue(world.store, HIDING, "w", 3).take()
    assert lease is not None
    await world.comes("이번 달", thread=thread)
    async with lease.transaction() as connection:
        await lease.record_in(connection, "question", "mindo", {"text": "어느 달이요?"})
        await lease.move_in(connection, TaskStatus.WAITING_ANSWER)
        sorting = asyncio.create_task(world.triage.accept_due())
        await asyncio.sleep(0.3)
        assert not sorting.done()
    await sorting
    assert await status_of(world, task) == "queued"
    assert [kind for kind, _ in await heard(world, task)] == ["question", "reply"]


@pytest.mark.ac("AC-008-8")
async def test_ac_008_8_word_that_comes_as_the_task_ends_is_no_word_to_it(world: World) -> None:
    task, thread = await a_task(world)
    lease = await Queue(world.store, HIDING, "w", 3).take()
    assert lease is not None
    await world.comes("하나 더", thread=thread, mentions_mindo=True)
    async with lease.transaction() as connection:
        await lease.move_in(connection, TaskStatus.DONE)
        sorting = asyncio.create_task(world.triage.accept_due())
        await asyncio.sleep(0.3)
    await sorting
    assert await heard(world, task) == []
    assert [body for _, body, _, _ in await world.tasks()] == ["주문을 정리해 줘", "하나 더"]


@pytest.mark.ac("AC-008-8")
async def test_ac_008_8_two_answers_wake_it_once_and_both_are_kept(world: World) -> None:
    task, thread = await a_task(world)
    await set_to(world, task, "waiting_answer")
    await world.comes("이번 달", thread=thread)
    await world.comes("아니 지난달", thread=thread, sender="U3")
    await world.triage.accept_due()
    assert await status_of(world, task) == "queued"
    assert await heard(world, task) == [("reply", "이번 달"), ("reply", "아니 지난달")]


@pytest.mark.ac("AC-008-8")
@pytest.mark.parametrize("seed", range(4))
async def test_ac_008_8_storm_loses_no_answer_and_nobody_waits_for_ever(
    world: World, seed: int
) -> None:
    """Workers ask and wait while people answer. Every word gets to the task, and it never
    waits for an answer that is there already."""
    rng = random.Random(seed)
    task, thread = await a_task(world)
    asked = 0

    async def work() -> None:
        nonlocal asked
        queue = Queue(world.store, HIDING, "w", 3)
        while True:
            lease = await queue.take()
            if lease is None:
                await asyncio.sleep(0.005)
                continue
            await asyncio.sleep(rng.random() * 0.02)
            async with lease.transaction() as connection:
                await lease.record_in(connection, "question", "mindo", {"text": "?"})
                await asyncio.sleep(rng.random() * 0.01)
                await lease.move_in(connection, TaskStatus.WAITING_ANSWER)
            asked += 1

    async def sorts() -> None:
        while True:
            await world.triage.accept_due()
            await asyncio.sleep(0.002)

    running = [asyncio.create_task(one()) for one in (work, sorts, sorts)]
    for number in range(40):
        await world.comes(f"답 {number}", thread=thread)
        await asyncio.sleep(rng.random() * 0.03)
    await asyncio.sleep(0.5)
    for one in running:
        assert not one.done(), one
        one.cancel()
    await asyncio.wait(running)
    entries = await heard(world, task)
    assert sorted(text for kind, text in entries if kind == "reply") == sorted(
        f"답 {number}" for number in range(40)
    )
    assert entries[-1][0] == "question"  # whatever was said last, it has gone on since
    assert await status_of(world, task) == "waiting_answer"
    assert asked > 3


@pytest.mark.ac("AC-013-3")
@pytest.mark.parametrize("words", ["상태", " @mindo  진행 상황? ", "STATUS", "ｓｔａｔｕｓ."])  # noqa: RUF001
async def test_ac_013_3_status_in_the_thread_of_a_task_is_answered_without_the_llm(
    world: World, words: str
) -> None:
    task, thread = await a_task(world)
    steps = [
        {"text": "주문 목록 받기", "state": "done"},
        {"text": f"표로 정리하기 {KEY}", "state": "doing"},
        {"text": "파일로 보내기", "state": "left"},
    ]
    await set_to(world, task, "running", {"steps": steps})
    await world.triage._note_llm("down", "gone")
    mentions = "@mindo" in words
    number = await world.comes(words, thread=thread, mentions_mindo=mentions)
    await world.triage.accept_due()

    where, text = (await world.said())[-1]
    assert where == thread != number
    assert f"작업 {task}" in text
    assert "진행 중" in text
    assert "지금: 표로 정리하기 ***" in text
    assert "파일로 보내기" in text
    assert "주문 목록 받기" not in text
    assert await heard(world, task) == []  # that is nothing the LLM needs to know
    assert await status_of(world, task) == "running"
    assert len(await world.tasks()) == 1


@pytest.mark.ac("AC-013-3")
async def test_ac_013_3_every_status_is_told_in_words(world: World) -> None:
    first, _ = await a_task(world)
    task, thread = await a_task(world)
    seen = []
    for status in ("queued", "running", "waiting_answer", "waiting_approval", "at_limit"):
        await set_to(world, task, status)
        await world.comes("상태", thread=thread)
        await world.triage.accept_due()
        seen.append(await told(world))
        assert await status_of(world, task) == status  # it is no answer to anything
    assert first < task
    assert "대기 순서는 2번째" in seen[0]
    assert "계획을 세우는 중" in seen[1]
    assert "답을 기다리고" in seen[2]
    assert "승인을 기다리고" in seen[3]
    assert "한도" in seen[4]


@pytest.mark.ac("AC-013-3")
@pytest.mark.parametrize("where", ["channel", "direct"])
async def test_ac_013_3_only_tasks_of_this_conversation_and_of_who_asks_are_shown(
    world: World, where: str
) -> None:
    await world.rows(
        "INSERT INTO conversations (messenger, external_id, kind, watch)"
        " VALUES ('work', 'C2', 'channel', true) RETURNING 1"
    )
    await a_task(world, "이 채널의 남의 일", sender="U3")
    await a_task(world, "다른 채널의 남의 일", sender="U3", conversation="C2")
    await a_task(world, "다른 채널의 내 일", conversation="C2")
    await a_task(world, "둘이서 말한 내 일", conversation="D1", direct=True)
    await a_task(world, "끝난 내 일")
    await set_to(world, 5, "done")

    if where == "channel":
        number = await world.comes("@mindo 상태", mentions_mindo=True)
    else:
        number = await world.comes("상태", conversation="D1", direct=True)
    await world.triage.accept_due()

    thread, text = (await world.said())[-1]
    assert thread == number
    assert len(await world.tasks()) == 5
    assert "작업 2" not in text
    assert "다른 채널의 남의 일" not in text
    assert "끝난 내 일" not in text
    if where == "channel":
        assert "작업 1" in text
        assert "이 채널의 남의 일" in text
        # What somebody asked for elsewhere is not read out here.
        assert "작업 3" in text
        assert "작업 4" in text
        assert "내 일" not in text
        assert "다른 대화" in text
    else:
        assert "작업 1" not in text
        assert "다른 채널의 내 일" in text
        assert "둘이서 말한 내 일" in text


@pytest.mark.ac("AC-013-3")
async def test_ac_013_3_nothing_and_very_much_to_tell(world: World) -> None:
    await world.comes("@mindo 상태", mentions_mindo=True)
    await world.triage.accept_due()
    assert "진행 중인 작업이 없습니다" in await told(world)
    assert await world.tasks() == []

    for _ in range(13):
        await a_task(world, f"긴 글 {KEY} " + "가" * 500 + "\n둘째 줄")
    await world.comes("@mindo 상태", mentions_mindo=True)
    await world.triage.accept_due()
    text = await told(world)
    assert text.count("- 작업") == 10
    assert "3개 더" in text
    assert len(text) < 2_500
    assert KEY not in text


@pytest.mark.ac("AC-013-3")
async def test_ac_013_3_who_may_not_ask_for_work_is_not_told_how_it_stands(world: World) -> None:
    await a_task(world, "비밀스러운 일")
    for sender in ("U2", "U9"):
        await world.comes("상태", sender=sender, conversation=f"D{sender}", direct=True)
        await world.triage.accept_due()
        assert "권한이 없" in await told(world)
    assert all("비밀스러운" not in text for _, text in await world.said())


@pytest.mark.ac("AC-013-3")
async def test_ac_013_3_word_that_only_has_it_in_it_is_a_request(world: World) -> None:
    await world.comes("@mindo 주문 상태 정리해 줘", mentions_mindo=True)
    await world.triage.accept_due()
    assert len(await world.tasks()) == 1


@pytest.mark.ac("AC-013-3")
async def test_ac_013_3_odd_plan_does_not_keep_the_answer_from_being_given(world: World) -> None:
    task, thread = await a_task(world)
    for plan in ([], "x", {"steps": None}, {"steps": [1, {"text": 5}]}, {"steps": []}):
        await set_to(world, task, "running", plan)
        await world.comes("상태", thread=thread)
        await world.triage.accept_due()
        assert f"작업 {task}" in await told(world)


@pytest.mark.parametrize(
    ("text", "mentions", "same"),
    [
        ("상태", False, True),
        ("  상태\n", False, True),
        ("상태!!", False, True),
        ("진행  상황", False, True),
        ("@mindo 상태", True, True),
        ("상태 @mindo", True, True),
        ("@mindo, 상태", True, True),
        ("@kim 상태", True, False),
        ("@mindo 상태", False, False),
        ("상태 알려줘", False, False),
        ("상태상태", False, False),
        ("", False, False),
        ("@mindo", True, False),
        ("?", False, False),
    ],
)
def test_phrase_is_the_whole_message_or_none(text: str, mentions: bool, same: bool) -> None:
    assert is_all(text, CONFIG_PHRASES, mentions) is same


CONFIG_PHRASES = ["상태", "진행 상황", "status"]


def test_empty_phrase_in_the_configuration_matches_nothing() -> None:
    assert not is_all("", ["", " "], False)
    assert not is_all("!", ["!"], False)


async def test_error_of_the_database_loses_no_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, thread = await a_task(world)
    await set_to(world, task, "waiting_answer")
    await world.comes("네", thread=thread)

    async def breaks(*given: Any) -> Any:
        raise StoreError("gone")

    with monkeypatch.context() as patched:
        patched.setattr(world.store, "record_in", breaks)
        await world.triage.accept_due()
    assert await status_of(world, task) == "waiting_answer"  # neither of the two was done
    await asyncio.sleep(0.02)
    await world.triage.accept_due()
    assert await status_of(world, task) == "queued"
    assert await heard(world, task) == [("reply", "네")]
    assert CONFIG.phrases.status


@pytest.mark.ac("AC-013-3")
async def test_ac_013_3_word_among_people_is_not_taken_for_a_question_to_mindo(
    world: World,
) -> None:
    await a_task(world)
    await world.comes("상태?")  # in the channel, to nobody in particular
    world.judges("not_request")
    await world.sort()
    assert world.llm.received == 1
    assert await world.said() == []


@pytest.mark.ac("AC-013-3")
async def test_ac_013_3_place_in_line_counts_only_those_that_wait(world: World) -> None:
    running, _ = await a_task(world)
    await set_to(world, running, "running")
    _, thread = await a_task(world)
    await world.comes("상태", thread=thread)
    await world.triage.accept_due()
    assert "대기 순서는 1번째" in await told(world)


@pytest.mark.ac("AC-013-3")
async def test_ac_013_3_question_is_answered_once(world: World) -> None:
    _, thread = await a_task(world)
    await world.comes("상태", thread=thread)
    await world.comes("@mindo 상태", mentions_mindo=True)
    for _ in range(3):
        await world.triage.accept_due()
    assert len(await world.said()) == 2


@pytest.mark.ac("AC-008-8")
async def test_ac_008_8_task_that_is_held_on_to_holds_up_no_other_message(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mindo.triage._LOCK_MILLISECONDS", 100)
    task, thread = await a_task(world)
    await world.comes("표로", thread=thread)
    await world.comes("다른 일", mentions_mindo=True)
    async with world.store.transaction() as connection:
        await connection.execute("SELECT 1 FROM tasks FOR UPDATE")
        async with asyncio.timeout(2):
            await world.triage.accept_due()
        assert len(await world.tasks()) == 2
    await asyncio.sleep(0.05)
    await world.triage.accept_due()
    assert await heard(world, task) == [("reply", "표로")]


@pytest.mark.ac("AC-008-8")
async def test_ac_008_8_what_was_written_before_the_request_is_no_answer(world: World) -> None:
    task, thread = await a_task(world)
    await set_to(world, task, "waiting_answer")
    sooner = datetime.now(UTC) - timedelta(minutes=5)
    await world.comes("8월 걸로", thread=thread, sent_at=sooner)
    await world.triage.accept_due()
    assert await heard(world, task) == [("earlier", "8월 걸로")]
    assert await status_of(world, task) == "waiting_answer"


@pytest.mark.ac("AC-013-3")
async def test_ac_013_3_long_plan_says_that_there_is_more(world: World) -> None:
    task, thread = await a_task(world)
    steps = [{"text": f"단계 {number}", "state": "left"} for number in range(14)]
    await set_to(world, task, "running", {"steps": steps})
    await world.comes("진행상황", thread=thread)
    await world.triage.accept_due()
    text = await told(world)
    assert "단계 9" in text
    assert "단계 10" not in text
    assert "4단계 더" in text


@pytest.mark.ac("AC-013-3")
async def test_ac_013_3_registered_conversation_of_two_is_one_where_they_are_alone(
    world: World,
) -> None:
    await world.rows(
        "INSERT INTO conversations (messenger, external_id, kind, watch)"
        " VALUES ('work', 'G1', 'one_to_one', true) RETURNING 1"
    )
    await a_task(world, "채널에서 부탁한 일")
    await world.comes("@mindo 상태", conversation="G1", mentions_mindo=True)
    await world.triage.accept_due()
    assert "채널에서 부탁한 일" in await told(world)

"""Task limits, question expiry and stopping."""

import asyncio
import json
import random
from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest
from fakes.postgres import Server, server
from test_f013_triage import HIDING, WORK
from test_f018_loop import ANYTHING, PLAN, Work, finish

from mindo.config.model import Api, Limits
from mindo.journal import Journal
from mindo.llm import LlmUnavailable, Message, Reply, ToolCall, ToolSpec
from mindo.messengers import outbox
from mindo.queue import Lease, Queue, Stopped
from mindo.stopping import expire_questions
from mindo.store import Store, migrate
from mindo.tools import Found, MaybeDone, Registry, Tool, Unsuccessful
from mindo.tools.api import api_tools
from mindo.tools.mcp import _Link

pytestmark = pytest.mark.docker
GIVE_UP = ("give_up", {"done": "a", "why": "b", "needed": "c"})


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        migrate(started.url("template1"), HIDING)
        yield started


@pytest.fixture
async def world(postgres: Server) -> AsyncIterator[Work]:
    opened = Store(postgres.url(postgres.new_database()), HIDING, most_connections=8)
    await opened.open()
    async with opened.transaction() as connection:
        await outbox.register(connection, [WORK])
    yield Work(opened)
    await opened.close()


async def says(world: Work, thread: str, words: str, sender: str = "U1") -> None:
    await world.comes(words, thread=thread, sender=sender)
    await world.triage.accept_due()


async def last(world: Work) -> str:
    return (await world.said())[-1][1]


def when_asked(world: Work, turn: int, do: Any) -> None:
    """Something happens while the LLM is at work on its reply of that turn."""
    real, count = world.client.chat, 0

    async def chat(*given: Any) -> Reply:
        nonlocal count
        count += 1
        reply = await real(*given)
        if count == turn:
            await do()
        return reply

    world.client.chat = chat  # type: ignore[method-assign]


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("sender", ["U1", "U2", "U3"], ids=["who asked", "approver", "both"])
@pytest.mark.parametrize("words", ["멈춰", "취소!", " STOP ", "중지."])
async def test_ac_009_7_nothing_more_is_begun_once_somebody_says_stop(
    world: Work, sender: str, words: str
) -> None:
    thread = await world.asked()
    world.calls(("plan", PLAN), ("step", {"number": 1, "state": "done"}), ("order", {"n": 1}))
    world.calls(("order", {"n": 2}), ("look", {"n": 3}))
    when_asked(world, 2, lambda: says(world, thread, words, sender))
    await world.work()

    assert (world.done, world.looked) == ([1], [])
    assert await world.status() == "cancelled"
    said = [text for _, text in await world.said()][1:]
    assert said == [
        "멈추겠습니다. 이미 시작한 것만 마치고, 그때까지 한 일을 알리겠습니다.",
        "멈췄습니다. 한 일: 조회 이미 실행한 것: order 1번.",
    ]
    assert len(await world.tasks()) == 1
    assert not await world.work()


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_others_have_no_say_in_it(world: Work) -> None:
    thread = await world.asked(sender="U3")
    await says(world, thread, "멈춰", "U1")
    assert "권한이 없습니다" in await last(world)
    assert await world.status() == "queued"
    assert [one.kind for one in await world.store.audited()] == ["no_right"]
    await says(world, thread, "멈춰", "U9")
    world.calls(("plan", PLAN), ("look", {}), finish("R2"))
    await world.work()
    assert await world.status() == "done"
    assert "멈춰" not in json.dumps(world.llm.requests, ensure_ascii=False)


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("status", ["queued", "waiting_answer", "waiting_approval", "at_limit"])
async def test_ac_009_7_task_nobody_works_on_is_stopped_at_once(world: Work, status: str) -> None:
    thread = await world.asked()
    await world.rows(f"UPDATE tasks SET status = '{status}' RETURNING 1")  # noqa: S608
    await says(world, thread, "멈춰")
    assert await world.status() == "cancelled"
    assert (await last(world)).startswith("멈췄습니다.")
    assert not await world.work()
    await says(world, thread, "@mindo 다시 해 줘")
    assert [kind for kind in await world.rows("SELECT kind FROM task_events")] != []


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_word_that_only_has_stop_in_it_stops_nothing(world: Work) -> None:
    thread = await world.asked()
    for words in ("멈추지 마", "취소하면 안 돼", "중지 말고 계속"):
        await says(world, thread, words)
    assert await world.status() == "queued"
    assert [one.kind for one in await world.store.events(1)][1:] == ["reply"] * 3


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("sender", ["U1", "U2"])
async def test_ac_009_7_stop_where_there_is_no_task_makes_none(world: Work, sender: str) -> None:
    await world.comes("멈춰", sender=sender, conversation=f"D{sender}", direct=True)
    await world.triage.accept_due()
    assert "어느 작업인지" in await last(world)
    assert await world.tasks() == []


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("what", ["the LLM", "a command", "the LLM is away"])
async def test_ac_009_7_what_can_be_left_is_left_at_once(world: Work, what: str) -> None:
    thread = await world.asked()
    at_work, ended = asyncio.Event(), asyncio.Event()

    async def slow(*given: Any) -> Any:
        at_work.set()
        try:
            await asyncio.sleep(30)
        finally:
            ended.set()

    async def away(*given: Any) -> Any:
        at_work.set()
        raise LlmUnavailable("server", "busy", 300.0)

    if what == "a command":
        tool = Tool(ToolSpec("slow", "", ANYTHING), "write", slow, interruptible=True)
        world.registry.add(tool)
        world.calls(("plan", PLAN), ("slow", {}))
    else:
        world.client.chat = slow if what == "the LLM" else away  # type: ignore[method-assign]
    working = asyncio.create_task(world.work())
    await at_work.wait()
    await says(world, thread, "멈춰")
    async with asyncio.timeout(3):
        await working
    assert ended.is_set() or what == "the LLM is away"
    assert await world.status() == "cancelled"
    if what == "a command":
        assert "됐는지 확인하지 못한 것: slow" in await last(world)


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_change_that_was_begun_is_brought_to_its_end(world: Work) -> None:
    thread = await world.asked()

    async def order(arguments: Mapping[str, Any], context: Any) -> Any:
        await says(world, thread, "멈춰")
        await asyncio.sleep(0.3)
        world.done.append(7)
        return "ok"

    world.registry.add(Tool(ToolSpec("slowly", "", ANYTHING), "write", order))
    world.calls(("plan", PLAN), ("slowly", {}), ("order", {"n": 8}))
    await world.work()
    assert world.done == [7]
    assert await world.status() == "cancelled"
    assert "이미 실행한 것: slowly 1번" in await last(world)


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("call", [finish("R1"), ("ask", {"question": "?"}), GIVE_UP])
async def test_ac_009_7_stop_wins_over_an_end_that_comes_after(world: Work, call: Any) -> None:
    thread = await world.asked()
    world.calls(("plan", PLAN))
    world.calls(call)
    when_asked(world, 2, lambda: says(world, thread, "멈춰"))
    await world.work()
    assert await world.status() == "cancelled"
    assert (await last(world)).startswith("멈췄습니다.")


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_worker_that_died_is_followed_by_one_that_stops(world: Work) -> None:
    thread = await world.asked()
    assert await Queue(world.store, HIDING, "dead", 3).take() is not None
    await says(world, thread, "멈춰")
    await world.rows("UPDATE tasks SET lease_until = now() RETURNING 1")
    await world.work()
    assert await world.status() == "cancelled"
    assert world.llm.received == 0


@pytest.mark.ac("AC-009-3")
@pytest.mark.parametrize("what", ["steps", "time", "tokens"])
async def test_ac_009_3_task_at_its_limit_stops_and_asks_whether_to_go_on(
    world: Work, what: str
) -> None:
    given = {
        "steps": {"task_steps": 2},
        "time": {"task_minutes": 120},
        "tokens": {"task_tokens": 38},
    }
    world.agent.limits = Limits(**given[what])
    thread = await world.asked()
    if what == "time":
        await world.rows("UPDATE tasks SET active_seconds = 7199.9 RETURNING 1")
        await asyncio.sleep(0)
    world.calls(("plan", PLAN), ("step", {"number": 1, "state": "done"}))
    world.calls(("order", {"n": 1}))
    world.calls(finish("R3"))
    if what == "time":
        when_asked(world, 2, lambda: asyncio.sleep(0.2))
    await world.work()

    assert await world.status() == "at_limit"
    assert world.done == [1]  # what a reply has asked for is done
    assert world.llm.received == 2
    text = await last(world)
    assert {"steps": "단계 2개", "time": "120분", "tokens": "LLM 토큰 38개"}[what] in text
    assert "한 일: 조회 이미 실행한 것: order 1번." in text
    assert "이어서 할까요?" in text

    await says(world, thread, "계속")
    assert await last(world) == "이어서 하겠습니다."
    assert await world.status() == "queued"
    await world.work()
    assert await world.status() == "done"


@pytest.mark.ac("AC-009-3")
async def test_ac_009_3_it_goes_on_for_as_much_again_and_then_asks_again(world: Work) -> None:
    world.agent.limits = Limits(task_steps=2)
    thread = await world.asked()
    for number in range(9):
        world.calls(("look", {"n": number}))
    for rounds in (2, 4, 6):
        await world.work()
        assert await world.status() == "at_limit"
        assert world.llm.received == rounds
        await says(world, thread, "계속해 줘")
    assert len({text for _, text in await world.said() if "이어서 할까요?" in text}) == 3


@pytest.mark.ac("AC-009-3")
@pytest.mark.parametrize("words", ["그만", "멈춰"])
async def test_ac_009_3_it_ends_when_it_is_not_to_go_on(world: Work, words: str) -> None:
    world.agent.limits = Limits(task_steps=1)
    thread = await world.asked()
    world.calls(("plan", PLAN))
    await world.work()
    await says(world, thread, words)
    assert await world.status() == "cancelled"


@pytest.mark.ac("AC-009-3")
async def test_ac_009_3_other_words_at_the_limit_are_kept_and_it_is_asked_again(
    world: Work,
) -> None:
    world.agent.limits = Limits(task_steps=1)
    thread = await world.asked()
    world.calls(("plan", PLAN))
    await world.work()
    await says(world, thread, "이번 달 것만 해 줘")
    assert await world.status() == "at_limit"
    assert (await last(world)).startswith("'계속' 또는 '그만'")
    await says(world, thread, "계속", "U9")
    assert await world.status() == "at_limit"
    await says(world, thread, "계속", "U2")
    world.calls(GIVE_UP)
    await world.work()
    assert "이번 달 것만 해 줘" in json.dumps(world.llm.requests[-1], ensure_ascii=False)


@pytest.mark.ac("AC-009-3")
async def test_ac_009_3_go_on_says_nothing_where_there_is_no_limit(world: Work) -> None:
    thread = await world.asked()
    await says(world, thread, "계속")
    assert [one.kind for one in await world.store.events(1)][1:] == ["reply"]


async def passes(world: Work, hours: float) -> None:
    """So much time goes by; the record itself is never changed, so its clock is."""
    async with world.store.transaction() as connection:
        await connection.execute("ALTER TABLE task_events DISABLE TRIGGER USER")
        await connection.execute(
            "UPDATE task_events SET at = at - make_interval(secs => %s)", (hours * 3600,)
        )
        await connection.execute(
            "UPDATE outbox SET sent_at = sent_at - make_interval(secs => %s)", (hours * 3600,)
        )
        await connection.execute("ALTER TABLE task_events ENABLE TRIGGER USER")


async def is_sent(world: Work) -> None:
    await world.rows(
        "UPDATE outbox SET status = 'sent', sent_at = now() WHERE status = 'pending' RETURNING 1"
    )


async def expire(world: Work, *messengers: str) -> int:
    return await expire_questions(world.store, HIDING, messengers or ("work",), 24)


@pytest.mark.ac("AC-009-11")
@pytest.mark.parametrize("how", ["ask", "limit"])
async def test_ac_009_11_question_nobody_answers_ends_the_task(world: Work, how: str) -> None:
    await world.asked()
    if how == "limit":
        world.agent.limits = Limits(task_steps=1)
        world.calls(("plan", PLAN))
    else:
        world.calls(("plan", PLAN), ("ask", {"question": "어느 달이요?"}))
    await world.work()
    assert "24시간 안에 답이 없으면 취소" in await last(world)
    await is_sent(world)
    await passes(world, 23.9)
    assert await expire(world) == 0
    await passes(world, 0.2)
    counts = await asyncio.gather(*(expire(world) for _ in range(4)))
    assert sum(counts) == 1
    assert await world.status() == "cancelled"
    assert (await last(world)).startswith("24시간 동안 답이 없어 작업을 취소했습니다.")
    assert sum("답이 없어" in text for _, text in await world.said()) == 1
    assert await expire(world) == 0


@pytest.mark.ac("AC-009-11")
async def test_ac_009_11_question_is_not_called_off_while_an_answer_may_be_there(
    world: Work,
) -> None:
    thread = await world.asked()
    world.calls(("ask", {"question": "어느 달이요?"}))
    await world.work()
    await passes(world, 30)
    assert await expire(world) == 0  # it has not been sent yet
    await is_sent(world)
    assert await expire(world) == 0  # and has just been sent now
    await passes(world, 30)
    assert await expire(world, "another") == 0  # that messenger is cut off at the moment
    await world.comes("이번 달", thread=thread)
    assert await expire(world) == 0  # an answer waits to be dealt with
    await world.triage.accept_due()
    assert await expire(world) == 0
    assert await world.status() == "queued"


@pytest.mark.ac("AC-009-11")
async def test_ac_009_11_approval_and_work_have_nothing_to_do_with_it(world: Work) -> None:
    await world.asked()
    world.calls(("ask", {"question": "어느 달이요?"}))
    await world.work()
    await is_sent(world)
    await passes(world, 30)
    for status in ("waiting_approval", "running", "queued", "done"):
        await world.rows(f"UPDATE tasks SET status = '{status}' RETURNING 1")  # noqa: S608
        assert await expire(world) == 0


@pytest.mark.ac("AC-009-11")
async def test_ac_009_11_answer_that_comes_at_that_moment_counts(world: Work) -> None:
    thread = await world.asked()
    world.calls(("ask", {"question": "어느 달이요?"}))
    await world.work()
    await is_sent(world)
    await passes(world, 30)
    async with world.store.transaction() as connection:
        await connection.execute("SELECT 1 FROM tasks FOR NO KEY UPDATE")
        assert await expire(world) == 0  # somebody is just dealing with it
    await says(world, thread, "이번 달")
    assert await expire(world) == 0
    assert await world.status() == "queued"


@pytest.mark.ac("AC-009-3", "AC-009-7", "AC-009-11")
@pytest.mark.parametrize("seed", range(6))
async def test_ac_009_7_storm_ends_each_task_once_and_begins_nothing_after_a_stop(
    world: Work, seed: int
) -> None:
    rng = random.Random(seed)
    world.agent.limits = Limits(task_steps=4)
    threads = [await world.asked(f"@mindo 일 {n}") for n in range(3)]
    begun: list[tuple[int, bool]] = []

    async def order(arguments: Mapping[str, Any], context: Any) -> Any:
        ((stop,),) = await world.rows(
            f"SELECT stop_requested_at IS NOT NULL AND stop_requested_at <"  # noqa: S608
            f" (SELECT max(intent_at) FROM actions WHERE task_id = {context.task})"
            f" FROM tasks WHERE id = {context.task}"
        )
        begun.append((context.task, bool(stop)))
        await asyncio.sleep(rng.random() * 0.02)
        return "ok"

    world.registry.add(Tool(ToolSpec("buy", "", ANYTHING), "write", order))

    async def chat(said: Any, tools: Any = ()) -> Reply:
        await asyncio.sleep(rng.random() * 0.03)
        options = [("plan", PLAN), ("buy", {}), ("buy", {}), ("look", {}), finish("R2")]
        options.append(("ask", {"question": "무엇을요?"}))
        made = tuple(
            ToolCall(f"c{rng.random()}", name, json.dumps(given))
            for name, given in rng.choices(options, k=rng.randint(1, 3))
        )
        return Reply(Message("assistant", "", made), "tool_calls")

    world.client.chat = chat  # type: ignore[method-assign]

    async def worker() -> None:
        while True:
            if not await world.work():
                await asyncio.sleep(0.01)

    workers = [asyncio.create_task(worker()) for _ in range(2)]
    open_ones: Any = (
        "SELECT thread_ref, status FROM tasks WHERE status NOT IN ('done', 'failed', 'cancelled')"
    )
    try:
        async with asyncio.timeout(60):
            while left := await world.rows(open_ones):
                await asyncio.sleep(rng.random() * 0.05)
                thread, status = rng.choice(left)
                words = {"at_limit": "계속", "waiting_answer": "이거요"}.get(status, "빨리요")
                words = "멈춰" if rng.random() < 0.08 else words
                await says(world, thread, words, rng.choice(["U1", "U2"]))
                if rng.random() < 0.1:
                    place = rng.randrange(2)
                    workers[place].cancel()
                    await asyncio.wait([workers[place]])
                    workers[place] = asyncio.create_task(worker())
    finally:
        for one in workers:
            one.cancel()
        await asyncio.wait(workers)
    assert not any(late for _, late in begun)
    said = await world.said()
    for task, thread in enumerate(threads, 1):
        ((status,),) = await world.rows(f"SELECT status FROM tasks WHERE id = {task}")  # noqa: S608
        texts = [text for where, text in said if where == thread]
        ends = {
            "done": sum("확인한 것:" in text for text in texts),
            "failed": sum(text.startswith("작업을 끝내지") for text in texts),
            "cancelled": sum(text.startswith("멈췄습니다") for text in texts),
        }
        assert ends == {one: int(one == status) for one in ends}
    assert len(await world.tasks()) == 3


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_stop_that_was_written_before_the_request_is_none(world: Work) -> None:
    thread = await world.asked()
    sooner = datetime.now(UTC) - timedelta(minutes=5)
    await world.comes("취소", thread=thread, sent_at=sooner)
    await world.triage.accept_due()
    assert await world.status() == "queued"
    assert [one.kind for one in await world.store.events(1)][1:] == ["earlier"]


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("call", [("ask", {"question": "?"}), ("reply", {"text": "!"}), GIVE_UP])
async def test_ac_009_7_stop_during_a_call_is_seen_before_the_next_one(
    world: Work, call: Any
) -> None:
    thread = await world.asked()

    async def order(arguments: Mapping[str, Any], context: Any) -> Any:
        ((asked,),) = await world.rows(
            "UPDATE tasks SET stop_requested_at = now(), stop_requested_by = 'r1'"
            " RETURNING stop_requested_at IS NOT NULL"
        )
        return asked

    world.registry.add(Tool(ToolSpec("slowly", "", ANYTHING), "write", order))
    world.calls(("plan", PLAN), ("slowly", {}), call)
    await world.work()
    assert thread
    assert await world.status() == "cancelled"
    assert (await last(world)).startswith("멈췄습니다.")
    assert len(await world.said()) == 2


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_stop_while_it_is_found_out_what_became_of_a_call(world: Work) -> None:
    async def cut_off(arguments: Mapping[str, Any], context: Any) -> Any:
        raise asyncio.CancelledError

    async def find(arguments: Mapping[str, Any], context: Any, since: Any) -> Found:
        await world.rows("UPDATE tasks SET stop_requested_at = now() RETURNING 1")
        return Found("unknown")

    world.registry.add(Tool(ToolSpec("cut", "", ANYTHING), "write", cut_off, find=find))
    await world.asked()
    world.calls(("plan", PLAN), ("cut", {}))
    with pytest.raises(asyncio.CancelledError):
        await world.work()
    await world.work()
    assert await world.status() == "cancelled"
    assert "됐는지 확인하지 못한 것: cut" in await last(world)


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("end", ["limit", "trouble", "idle"])
async def test_ac_009_7_stop_wins_over_whatever_else_would_end_it(world: Work, end: str) -> None:
    """Somebody says stop during the last thing that is done before that."""
    thread = await world.asked()

    async def order(arguments: Mapping[str, Any], context: Any) -> Any:
        await says(world, thread, "멈춰")
        return "ok"

    world.registry.add(Tool(ToolSpec("slowly", "", ANYTHING), "write", order))
    if end == "limit":
        world.agent.limits = Limits(task_steps=1)
        world.calls(("plan", PLAN), ("slowly", {}))
    elif end == "idle":
        for _ in range(3):
            world.llm.say("음")
        when_asked(world, 3, lambda: says(world, thread, "멈춰"))
    else:
        count = 0

        async def breaks(*given: Any) -> Any:
            nonlocal count
            count += 1
            if count == 3:
                await says(world, thread, "멈춰")
            raise ZeroDivisionError("oh")

        world.client.chat = breaks  # type: ignore[method-assign]
        for _ in range(2):
            await world.work()
    await world.work()
    assert await world.status() == "cancelled"
    texts = [text for _, text in await world.said()]
    assert texts[-2].startswith("멈추겠습니다")
    assert texts[-1].startswith("멈췄습니다.")


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_request_that_comes_after_a_stop_is_a_new_one(world: Work) -> None:
    """All three were written while mindo was not there."""
    thread = await world.comes("@mindo 주문을 세어 줘", mentions_mindo=True)
    await world.comes("표로", thread=thread)
    await world.comes("멈춰", thread=thread)
    await world.comes("@mindo 대신 재고를 세어 줘", thread=thread, mentions_mindo=True)
    for _ in range(3):
        await world.triage.accept_due()
    statuses = await world.rows("SELECT status FROM tasks ORDER BY id")
    assert statuses == [("cancelled",), ("queued",)]
    assert [body for _, body, _, _ in await world.tasks()][1] == "@mindo 대신 재고를 세어 줘"
    assert [one.kind for one in await world.store.events(1)] == ["request", "reply", "stopped"]


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_stop_is_answered_after_the_request_it_is_about(world: Work) -> None:
    thread = await world.comes("주문 좀 세어 주면")
    await world.comes("멈춰", thread=thread)
    world.judges("request", "주문 세기")
    await world.triage.sort_due()
    first, second = [text for _, text in await world.said()]
    assert first.startswith("요청으로 이해하고")
    assert second.startswith("멈췄습니다.")


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("where", ["channel", "thread of a task that is over"])
async def test_ac_009_7_stop_to_nobody_in_particular_is_no_request(world: Work, where: str) -> None:
    thread = None
    if where != "channel":
        thread = await world.asked()
        await world.rows("UPDATE tasks SET status = 'done' RETURNING 1")
    await world.comes("멈춰", thread=thread)
    world.judges("request", "멈추기")
    await world.sort()
    assert world.llm.received == 0
    assert len(await world.tasks()) == (thread is not None)
    assert await world.said() == []


@pytest.mark.ac("AC-009-3")
async def test_ac_009_3_going_on_gives_as_much_again_however_much_was_used(world: Work) -> None:
    world.agent.limits = Limits(task_minutes=120, task_steps=1)
    thread = await world.asked()
    world.calls(("plan", PLAN))
    await world.work()
    await world.rows("UPDATE tasks SET active_seconds = 299 * 60, steps_used = 7 RETURNING 1")
    await says(world, thread, "계속")
    world.calls(("look", {}))
    await world.work()
    assert world.llm.received == 2
    assert await world.status() == "at_limit"
    assert "지금까지 단계 8개" in await last(world)


@pytest.mark.ac("AC-009-11")
async def test_ac_009_11_question_that_is_asked_again_is_waited_for_again(world: Work) -> None:
    world.agent.limits = Limits(task_steps=1)
    thread = await world.asked()
    world.calls(("plan", PLAN))
    await world.work()
    await is_sent(world)
    await passes(world, 23.95)
    await says(world, thread, "이번 달 것만 해 줘")
    await is_sent(world)
    await passes(world, 1)
    assert await expire(world) == 0
    await passes(world, 24)
    assert await expire(world) == 1


@pytest.mark.ac("AC-009-11")
@pytest.mark.parametrize("why", ["it could not be sent", "there is nobody"])
async def test_ac_009_11_question_nobody_ever_saw_expires_too(world: Work, why: str) -> None:
    await world.asked()
    world.calls(("ask", {"question": "어느 달이요?"}))
    await world.work()
    await world.rows("UPDATE outbox SET status = 'failed' RETURNING 1")
    if why == "there is nobody":
        await world.rows("UPDATE tasks SET conversation_id = NULL RETURNING 1")
    await passes(world, 23.9)
    assert await expire(world) == 0
    await passes(world, 0.2)
    assert await expire(world) == 1


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_call_that_turns_out_to_change_something_is_not_cut_off(world: Work) -> None:
    """A tool that only reads as a rule, but not with these arguments."""
    thread = await world.asked()

    async def order(arguments: Mapping[str, Any], context: Any) -> Any:
        await says(world, thread, "멈춰")
        await asyncio.sleep(0.3)
        world.done.append(1)
        return "ok"

    spec = ToolSpec("odd", "", ANYTHING)
    world.registry.add(Tool(spec, "read", order, rule=lambda arguments, context: "write"))
    world.calls(("plan", PLAN), ("odd", {}))
    await world.work()
    assert world.done == [1]
    assert await world.status() == "cancelled"


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("mention", [True, False])
@pytest.mark.parametrize("how", ["while the LLM is asked", "while something is changed"])
async def test_ac_009_7_what_is_written_before_the_task_has_stopped_is_a_new_request(
    world: Work, how: str, mention: bool
) -> None:
    thread = await world.asked()
    at_work, goes_on = asyncio.Event(), asyncio.Event()

    async def slow(*given: Any) -> Any:
        at_work.set()
        await goes_on.wait()
        return Reply(Message("assistant", "음"), "stop")

    if how == "while the LLM is asked":
        real = world.client.chat
        world.client.chat = slow  # type: ignore[method-assign]
    else:
        world.registry.add(Tool(ToolSpec("slowly", "", ANYTHING), "write", slow))
        world.calls(("plan", PLAN), ("slowly", {}))
    world.agent.look_out = 30
    working = asyncio.create_task(world.work())
    await at_work.wait()
    await world.comes("멈춰", thread=thread)
    words = "@mindo 대신 재고를 세어 줘"
    await world.comes(words, thread=thread, mentions_mindo=mention)
    assert await world.triage.accept_due() == 1
    assert await world.triage.accept_due() == 0  # it is left, and not gone for at once again
    await says(world, thread, "상태")
    assert "진행 중" in await last(world)
    goes_on.set()
    await working
    if how == "while the LLM is asked":
        world.client.chat = real  # type: ignore[method-assign]
    if not mention:
        world.judges("request", "재고 세기")
    await world.sort()

    statuses = await world.rows("SELECT status FROM tasks ORDER BY id")
    assert statuses == [("cancelled",), ("queued",)]
    assert (await world.tasks())[1][1] == words
    assert "reply" not in [one.kind for one in await world.store.events(1)]


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("sender", ["U1", "U2", "U3"])
async def test_ac_009_7_request_that_waits_to_be_judged_is_called_off(
    world: Work, sender: str
) -> None:
    thread = await world.comes("주문 좀 세어 주면")
    other = await world.comes("재고 좀 세어 주면")
    await world.comes("@mindo 멈춰", thread=thread, sender=sender, mentions_mindo=True)
    await world.triage.accept_due()
    assert "시작하지 않겠습니다" in await last(world)
    world.judges("request", "재고")
    await world.sort()
    assert [(body, where) for _, body, where, _ in await world.tasks()] == [
        ("재고 좀 세어 주면", other)
    ]


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_others_do_not_call_off_what_waits(world: Work) -> None:
    thread = await world.comes("주문 좀 세어 주면", sender="U3")
    await world.comes("@mindo 멈춰", thread=thread, mentions_mindo=True)
    await world.triage.accept_due()
    assert "어느 작업인지" in await last(world)
    assert (await world.sorted_as())[0][0] == "pending"


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_report_tells_what_was_done_from_what_was_not(world: Work) -> None:
    thread = await world.asked()
    orders = [("order", {"n": n}) for n in range(5)]
    world.calls(("plan", PLAN), *orders, ("ask", {"question": "?"}))
    await world.work()
    for number, result in enumerate(
        [
            '{"status": "done", "worked": true}',
            '{"status": "done", "worked": false}',
            '{"status": "not_done"}',
            '{"status": "unknown"}',
            "null",
        ],
        1,
    ):
        kept = "NULL" if result == "null" else f"'{result}'"
        await world.rows(
            f"UPDATE actions SET target = 'a{number}', result = {kept}"  # noqa: S608
            f" WHERE id = {number} RETURNING 1"
        )
    await world.rows("UPDATE tasks SET status = 'queued', stop_requested_at = NULL RETURNING 1")
    await says(world, thread, "멈춰")
    text = await last(world)
    assert "이미 실행한 것: a1 1번." in text
    assert "해 보았으나 안 된 것: a2." in text
    assert "됐는지 확인하지 못한 것: a4, a5." in text
    assert "a3" not in text


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_change_that_begins_as_it_is_looked_for_a_stop_is_not_cut_off(
    world: Work,
) -> None:
    await world.asked()
    lease = await Queue(world.store, HIDING, "w", 3).take()
    assert lease is not None
    journal = Journal(lease, world.registry, HIDING, look_out=0.01)
    may = True

    async def looks(connection: Any) -> None:
        nonlocal may
        may = False  # it begins at this very moment
        raise Stopped

    lease.look_for_stop_in = looks  # type: ignore[method-assign]

    async def work() -> str:
        await asyncio.sleep(0.2)
        return "done"

    assert await journal.unless_stopped(work(), lambda: may) == "done"
    may = True
    lease.look_for_stop_in = Lease.look_for_stop_in.__get__(lease)  # type: ignore[method-assign]
    await world.rows("UPDATE tasks SET stop_requested_at = now() RETURNING 1")
    with pytest.raises(Stopped):
        await journal.unless_stopped(work())


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("sender", ["U1", "U2"])
@pytest.mark.parametrize("has_stopped", [True, False])
async def test_ac_009_7_second_stop_calls_off_what_was_written_since_the_first(
    world: Work, has_stopped: bool, sender: str
) -> None:
    thread = await world.asked()
    lease = await Queue(world.store, HIDING, "w", 3).take()
    assert lease is not None
    await says(world, thread, "멈춰")
    await world.comes("@mindo 대신 재고를 지워 줘", thread=thread, mentions_mindo=True)
    await world.comes("@mindo 이것도", thread=thread, mentions_mindo=True, sender="U3")
    if not has_stopped:
        await world.triage.accept_due()
        await world.comes("@mindo 멈춰", thread=thread, mentions_mindo=True, sender=sender)
        await world.triage.accept_due()
    await world.agent.work(lease)
    if has_stopped:
        await world.comes("@mindo 멈춰", thread=thread, mentions_mindo=True, sender=sender)
        # That one is dealt with first; what is before it in the thread was not begun yet.
        rows = [one for one in await world.triage._waiting("true") if "멈춰" in one.body]
        await world.triage._accept_or_leave(rows[0])
    await world.sort()
    bodies = [body for _, body, _, _ in await world.tasks()][1:]
    # An approver calls off all of it; anybody else only what they have written.
    assert bodies == ([] if sender == "U2" else ["@mindo 이것도"])
    assert any("시작하지 않겠습니다" in text for _, text in await world.said())


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_word_before_the_stop_that_was_put_off_makes_no_task(world: Work) -> None:
    thread = await world.asked()
    lease = await Queue(world.store, HIDING, "w", 3).take()
    assert lease is not None
    await world.comes("@mindo 표로", thread=thread, mentions_mindo=True)
    (row,) = await world.triage._waiting("true")
    world.triage._put_off(row, RuntimeError("it is locked"), 0.05)
    await says(world, thread, "멈춰")
    await world.agent.work(lease)
    await asyncio.sleep(0.06)
    await world.sort()
    assert len(await world.tasks()) == 1


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_what_is_left_does_not_keep_others_from_being_taken_on(world: Work) -> None:
    thread = await world.asked()
    assert await Queue(world.store, HIDING, "w", 3).take() is not None
    await says(world, thread, "멈춰")
    for number in range(60):
        await world.comes(f"@mindo {number}", thread=thread, mentions_mindo=True)
    await world.comes("@mindo 다른 일", mentions_mindo=True)
    assert await world.triage.accept_due() == 1
    assert (await world.tasks())[-1][1] == "@mindo 다른 일"


def an_api(answer: Any) -> Tool:
    def answers(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, headers={"location": "https://x.example.com/"}, json={})

    api = Api.model_validate(
        {
            "name": "shop",
            "base_url": "https://shop.example.com",
            "endpoints": [{"method": "POST", "path": "/orders", "description": "orders"}],
            "default_class": "write",
        }
    )
    (tool,) = api_tools(api, transport=httpx.MockTransport(answers))
    return tool


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize(
    ("answer", "told"),
    [
        (201, "이미 실행한 것"),
        (400, "해 보았으나 안 된 것"),
        (403, "해 보았으나 안 된 것"),
        (408, "확인하지 못한 것"),
        (302, "확인하지 못한 것"),
        (500, "확인하지 못한 것"),
        (503, "확인하지 못한 것"),
        (httpx.ReadTimeout("no answer"), "확인하지 못한 것"),
        (httpx.ReadError("cut off"), "확인하지 못한 것"),
    ],
)
async def test_ac_009_7_change_that_may_have_been_made_is_not_told_as_not_made(
    world: Work, answer: Any, told: str
) -> None:
    thread = await world.asked()
    tool = an_api(answer)
    world.registry.add(tool)
    world.calls(("plan", PLAN), (tool.spec.name, {}))
    world.calls(("ask", {"question": "?"}))
    await world.work()
    await says(world, thread, "멈춰")
    text = await last(world)
    for one in ("이미 실행한 것", "해 보았으나 안 된 것", "확인하지 못한 것"):
        assert (one in text) is (one == told), text
    shown = world.llm.requests[-1]["messages"][-1]["content"].splitlines()[0]
    assert ("may have been carried out" in shown) is (told == "확인하지 못한 것")


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_tool_that_breaks_off_may_have_changed_something(world: Work) -> None:
    thread = await world.asked()

    async def breaks(arguments: Mapping[str, Any], context: Any) -> Any:
        raise ConnectionError("gone")

    spec = ToolSpec("here", "", ANYTHING)
    world.registry.add(Tool(spec, "write", breaks, interruptible=True))
    world.calls(("plan", PLAN), ("breaks", {}), ("here", {}), ("look", {}))
    world.calls(("ask", {"question": "?"}))
    await world.work()
    await says(world, thread, "멈춰")
    text = await last(world)
    assert "확인하지 못한 것: breaks." in text
    assert "안 된 것: here." in text  # what it changes lies here, and can be looked at


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_mcp_tells_what_may_have_been_done() -> None:
    async def late(*given: Any, **more: Any) -> Any:
        raise TimeoutError

    link: Any = SimpleNamespace(
        _owner=SimpleNamespace(call_seconds=1),
        _client=SimpleNamespace(call_tool=late),
        _calls=0,
        _doubt=asyncio.Event(),
        server=SimpleNamespace(name="wiki"),
    )
    assert isinstance(await _Link.call(link, "t", {}, True), MaybeDone)
    link._client = None
    came = await _Link.call(link, "t", {}, True)
    assert isinstance(came, Unsuccessful)
    assert not isinstance(came, MaybeDone)


def moves(status: int, then: int, method: str = "POST") -> Tool:
    """An API that answers with another address of its own, and there with that status."""

    def answers(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/orders":
            return httpx.Response(status, headers={"location": "/orders/7"})
        return httpx.Response(then, json={})

    api = Api.model_validate(
        {
            "name": "shop",
            "base_url": "https://shop.example.com",
            "endpoints": [{"method": method, "path": "/orders", "description": "orders"}],
            "default_class": "write",
        }
    )
    (tool,) = api_tools(api, transport=httpx.MockTransport(answers))
    return tool


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "GET"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("then", [200, 401, 404, 429, 500])
async def test_ac_009_7_order_that_was_taken_is_not_told_as_not_made_for_what_comes_after(
    status: int, then: int, method: str
) -> None:
    registry = Registry(HIDING)
    tool = moves(status, then, method)
    registry.add(tool)
    came = await registry.call(tool.spec.name, {})
    assert came.worked is (then == 200)
    # Only what was turned down where the whole call was sent once more was not done.
    assert came.maybe_done is (then == 500 or (then != 200 and status in (301, 302, 303)))


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("has_stopped", [True, False])
@pytest.mark.parametrize("sender", ["U1", "U3"])
async def test_ac_009_7_word_from_before_a_stop_is_called_off_whenever_it_comes_in(
    world: Work, has_stopped: bool, sender: str
) -> None:
    """The messenger hands it over late, when the stop was dealt with already."""
    sooner = datetime.now(UTC)
    thread = await world.asked(sent_at=sooner - timedelta(minutes=9))
    lease = await Queue(world.store, HIDING, "w", 3).take()
    assert lease is not None
    await says(world, thread, "멈춰")
    if has_stopped:
        await world.agent.work(lease)
    late = {"thread": thread, "mentions_mindo": True, "sender": sender}
    await world.comes("@mindo 재고를 지워 줘", sent_at=sooner - timedelta(minutes=1), **late)
    await world.sort()
    if not has_stopped:
        await world.agent.work(lease)
        await world.sort()
    # What somebody else has asked for is not for the first one to call off.
    assert len(await world.tasks()) == (1 if sender == "U1" else 2)
    if sender == "U1":
        await world.comes("@mindo 새 일", sent_at=sooner + timedelta(minutes=1), **late)
        await world.sort()
        assert (await world.tasks())[-1][1] == "@mindo 새 일"


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_no_more_is_a_stop_everywhere(world: Work) -> None:
    thread = await world.asked()
    for _ in range(2):
        await world.comes("@mindo 그만", thread=thread, mentions_mindo=True)
        await world.triage.accept_due()
    assert [status for (status,) in await world.rows("SELECT status FROM tasks")] == ["cancelled"]


@pytest.mark.ac("AC-009-2")
@pytest.mark.parametrize("answered", [True, False])
async def test_ac_009_2_order_that_somebody_has_seen_is_shown_to_be_made(
    world: Work, answered: bool
) -> None:
    thread = await world.asked()
    tool = an_api(httpx.ReadTimeout("no answer"))
    world.registry.add(tool)
    world.calls(("plan", PLAN), (tool.spec.name, {}))
    world.calls(("ask", {"question": "주문이 들어갔나요?"}))
    await world.work()
    if answered:
        await says(world, thread, "네, 들어갔어요")
    else:
        await world.rows("UPDATE tasks SET status = 'queued' RETURNING 1")
    world.calls(finish("R2"))
    world.calls(GIVE_UP)
    await world.work()
    assert await world.status() == ("done" if answered else "failed")


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("how", ["it is cut off", "something else", "it says it has failed"])
async def test_ac_009_7_mcp_that_breaks_off_or_fails_may_have_done_it(how: str) -> None:
    async def calls(*given: Any, **more: Any) -> Any:
        if how == "it is cut off":
            raise anyio.ClosedResourceError
        if how == "something else":
            raise ZeroDivisionError("oh")
        return SimpleNamespace(content=[], structured_content=None, is_error=True)

    link: Any = SimpleNamespace(
        _owner=SimpleNamespace(call_seconds=1),
        _client=SimpleNamespace(call_tool=calls),
        _calls=0,
        _doubt=asyncio.Event(),
        _ended=None,
        server=SimpleNamespace(name="wiki"),
        heard=lambda: None,
        _why=lambda error, since: "why",
        _was_refused=lambda since: False,
        _in_a_line=lambda text: text,
    )
    assert isinstance(await _Link.call(link, "t", {}, True), MaybeDone)


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_work_that_was_ended_is_told_as_not_known(world: Work) -> None:
    thread = await world.asked()
    world.calls(("plan", PLAN), ("order", {}), ("ask", {"question": "?"}))
    await world.work()
    await world.rows("""UPDATE actions SET result = '{"status": "ended"}' RETURNING 1""")
    await says(world, thread, "멈춰")
    assert "확인하지 못한 것: order." in await last(world)


@pytest.mark.ac("AC-009-2")
@pytest.mark.parametrize("when", ["before the order", "without being asked", "asked before it"])
async def test_ac_009_2_word_that_answers_nothing_shows_nothing(world: Work, when: str) -> None:
    thread = await world.asked()
    tool = an_api(httpx.ReadTimeout("no answer"))
    world.registry.add(tool)
    order: tuple[str, Any] = (tool.spec.name, {})
    if when == "before the order":
        world.calls(("plan", PLAN), ("ask", {"question": "주문할까요?"}))
        await world.work()
        await says(world, thread, "네")
        world.calls(order)
        named = "R3"
    elif when == "asked before it":
        world.calls(("plan", PLAN), ("ask", {"question": "주문할까요?"}))
        await world.work()
        await says(world, thread, "네")
        world.calls(order)
        world.calls(("look", {}))
        when_asked(world, 2, lambda: says(world, thread, "빨리 좀요"))
        named = "R3"
    else:
        world.calls(("plan", PLAN), order)
        world.calls(("look", {}))
        when_asked(world, 2, lambda: says(world, thread, "빨리 좀요"))
        named = "R2"
    world.calls(finish(named))
    world.calls(GIVE_UP)
    await world.work()
    assert await world.status() == "failed"
    assert any("does not show" in told for _, told in await world.results())


@pytest.mark.ac("AC-009-7")
@pytest.mark.parametrize("chain", [(303, 307, 404), (307, 303, 404), (308, 302, 403)])
async def test_ac_009_7_order_that_was_taken_stays_taken_however_it_is_sent_on(chain: Any) -> None:
    steps = iter(chain)

    def answers(request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(steps), headers={"location": "/on"}, json={})

    api = Api.model_validate(
        {
            "name": "shop",
            "base_url": "https://shop.example.com",
            "endpoints": [{"method": "POST", "path": "/orders", "description": "orders"}],
            "default_class": "write",
        }
    )
    registry = Registry(HIDING)
    (tool,) = api_tools(api, transport=httpx.MockTransport(answers))
    registry.add(tool)
    assert (await registry.call(tool.spec.name, {})).maybe_done


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_stop_of_an_approver_is_about_what_all_have_written(world: Work) -> None:
    now = datetime.now(UTC)
    thread = await world.asked(sent_at=now - timedelta(minutes=9))
    await says(world, thread, "멈춰", "U2")
    late = now - timedelta(minutes=1)
    await world.comes(
        "@mindo 재고도", thread=thread, mentions_mindo=True, sender="U3", sent_at=late
    )
    await world.sort()
    assert len(await world.tasks()) == 1


@pytest.mark.ac("AC-009-7")
async def test_ac_009_7_word_that_was_called_off_goes_to_no_other_task(world: Work) -> None:
    """It comes in late, along with the request of somebody else in the same thread."""
    now = datetime.now(UTC)
    thread = await world.comes("주문 좀 세어 주면", sender="U3", sent_at=now - timedelta(minutes=9))
    await world.comes("@mindo 멈춰", thread=thread, mentions_mindo=True, sent_at=now)
    await world.triage.accept_due()
    await world.comes("재고도 지워 줘", thread=thread, sent_at=now - timedelta(minutes=5))
    world.judges("request", "주문 세기")
    await world.triage.sort_due()
    assert len(await world.tasks()) == 1
    assert [one.kind for one in await world.store.events(1)] == ["request"]

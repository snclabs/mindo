"""Words of people against tasks that go on, in any order: what comes of them is compared with
rules that are written down here once more, and know nothing of how mindo goes about it."""

import json
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_f018_loop import PLAN
from test_f020_approvals import GIVE_UP, Approving, ages, expire, postgres, world  # noqa: F401

from mindo.llm import Message, Reply, ToolCall

pytestmark = pytest.mark.docker
_DAY = timedelta(hours=24)
_STEPS = 45


@dataclass(frozen=True)
class _Request:
    """An approval as it stands, and when it could first be read."""

    number: int
    status: str
    thread: str
    in_thread: datetime | None
    anywhere: datetime | None


def _expected(
    requests: list[_Request],
    tasks: dict[str, str],
    words: str,
    place: str | None,
    approver: bool,
    written: datetime,
) -> dict[int, str]:
    """The requests whose status changes by these words, and what it is then. tasks are the
    threads in which something is under way, and how it stands there; place is the thread the
    words were written in, or None for a conversation with mindo alone."""
    here = [one for one in requests if one.thread == place]
    if words == "멈춰":
        return {one.number: "withdrawn" for one in here if one.status == "pending"}
    if not approver or tasks.get(place or "") in ("waiting_answer", "at_limit"):
        return {}
    word, _, number = words.partition(" ")
    if number:
        meant = [one for one in requests if str(one.number) == number]
        if place is not None:
            meant = [one for one in meant if one.thread == place]
        seen = [one for one in meant if one.anywhere and one.anywhere <= written]
    else:
        meant = here if len(here) == 1 else []  # never for a second one
        seen = [one for one in meant if one.in_thread and one.in_thread <= written]
    for one in seen:
        if one.status == "pending":
            assert one.anywhere is not None
            if written > one.anywhere + _DAY:
                return {one.number: "expired"}
            return {one.number: "approved" if word == "승인" else "denied"}
    return {}


async def _stand(world: Approving) -> tuple[list[_Request], dict[str, str]]:  # noqa: F811
    requests = await world.rows(
        "SELECT a.number, a.status, t.thread_ref, (SELECT min(o.sent_there) FROM outbox o"
        " WHERE o.approval_id = a.id AND o.thread_ref IS NOT NULL), (SELECT min(o.sent_there)"
        " FROM outbox o WHERE o.approval_id = a.id)"
        " FROM approvals a JOIN tasks t ON t.id = a.task_id ORDER BY a.id"
    )
    tasks = await world.rows(
        "SELECT thread_ref, status FROM tasks"
        " WHERE status NOT IN ('done', 'failed', 'cancelled') ORDER BY id"
    )
    return [_Request(*row) for row in requests], dict(tasks)


@pytest.mark.ac("AC-012-1")
@pytest.mark.ac("AC-012-3")
@pytest.mark.ac("AC-012-6")
@pytest.mark.parametrize("seed", range(20))
async def test_ac_012_1_words_do_what_the_rules_say_and_nothing_else(
    world: Approving,  # noqa: F811
    seed: int,
) -> None:
    rng = random.Random(seed)
    world.agent.limits = world.agent.limits.model_copy(update={"task_steps": 3})
    await world.meets("U2", "D2")
    await world.meets("U3", "D3")
    count = 0

    async def chat(*given: Any) -> Reply:
        nonlocal count
        count += 1
        wanted = [("pay", {"n": count})] * rng.choice([1, 1, 2])
        if rng.random() < 0.25:
            wanted = [("ask", {"question": "1안과 2안 중 무엇을 승인할까요?"})]
        elif rng.random() < 0.1:
            wanted = [GIVE_UP]
        calls = [
            ToolCall(f"c{place}", name, json.dumps(arguments))
            for place, (name, arguments) in enumerate([("plan", PLAN), *wanted])
        ]
        return Reply(Message("assistant", "", tuple(calls)), "tool_calls")

    world.client.chat = chat  # type: ignore[method-assign]
    threads = [await world.asked(f"@mindo 주문 {place}") for place in range(2)]
    decided = 0
    for _ in range(_STEPS):
        step = rng.choice(["say"] * 6 + ["work"] * 3 + ["send"] * 3 + ["day", "expire", "more"])
        if step == "work":
            await world.work()
        elif step == "send":
            await world.send()
        elif step == "day":
            await ages(world, rng.choice([1, 23, 25]))
        elif step == "expire":
            await expire(world)
        elif step == "more":
            await world.asked("@mindo 하나 더", thread=rng.choice(threads))
        if step != "say":
            continue
        written = datetime.now(UTC)
        if rng.random() < 0.4:  # much happens before it is dealt with
            await world.work()
            await world.send()
        requests, tasks = await _stand(world)
        waiting = [one for one in requests if one.status == "pending"] or requests
        aim = rng.choice(waiting) if waiting else None
        sender = rng.choice(["U2", "U2", "U3", "U3", "U1"])
        place = rng.choice([aim.thread, aim.thread, None]) if aim else rng.choice(threads)
        words = rng.choice(["승인", "승인", "거절"])
        if place is None or rng.random() < 0.6:
            words += f" {aim.number if aim else 1}"
        if place is not None and rng.random() < 0.05:
            words, sender = "멈춰", "U2"
        more: dict[str, Any] = {"sent_at": written}
        if place is None:
            more |= {"conversation": f"D{sender[1:]}", "direct": True}
        should = _expected(requests, tasks, words, place, sender != "U1", written)

        await world.says(place, words, sender, **more)

        now, _ = await _stand(world)
        changed = {
            one.number: one.status
            for one, before in zip(now, requests, strict=True)
            if one.status != before.status
        }
        assert changed == should, (words, sender, place, requests, tasks)
        decided += len(changed)
        if tasks.get(place or "") == "waiting_answer" and words != "멈춰":
            assert (await _stand(world))[1][place or ""] == "queued", words
        if tasks.get(place or "") == "at_limit" and words != "멈춰":
            assert "'계속' 또는 '그만'" in await world.last(), words

    begun = await world.rows(
        "SELECT a.what, a.status FROM approvals a WHERE a.used_at IS NOT NULL ORDER BY a.what"
    )
    assert sorted(json.loads(what.partition(" ")[2])["n"] for what, _ in begun) == sorted(
        world.done
    )
    assert {status for _, status in begun} <= {"approved"}
    assert decided or seed  # the first one at least has decided something

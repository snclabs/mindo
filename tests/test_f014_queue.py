"""Task queue, leases and the concurrency limit."""

import asyncio
import random
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fakes.postgres import Server, server

from mindo.queue import Lease, LeaseLost, Queue, back_in_line
from mindo.redact import Redactor
from mindo.store import Store, StoreError, migrate
from mindo.tasks import WAITING, TaskStatus

HIDING = Redactor([])
pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        migrate(started.url("template1"), HIDING)
        yield started


class World:
    def __init__(self, store: Store, postgres: Server, database: str) -> None:
        self.store = store
        self.postgres = postgres
        self.database = database

    def queue(self, worker: str = "w", places: int = 3, seconds: float = 60.0) -> Queue:
        return Queue(self.store, HIDING, worker, places, lease_seconds=seconds)

    async def rows(self, statement: str) -> list[tuple[Any, ...]]:
        async with self.store.transaction() as connection:
            found = await connection.execute(statement.encode())
            return await found.fetchall()

    async def asked(self, count: int) -> None:
        await self.rows(
            "INSERT INTO tasks (kind, requester_key, conversation_id, thread_ref, status)"  # noqa: S608
            f" SELECT 'request', 'r1', 1, 't' || n, 'queued' FROM generate_series(1, {count}) n"
            " RETURNING id"
        )

    async def statuses(self) -> list[str]:
        return [status for (status,) in await self.rows("SELECT status FROM tasks ORDER BY id")]

    async def worked(self, task: int) -> float:
        ((seconds,),) = await self.rows(f"SELECT active_seconds FROM tasks WHERE id = {task}")  # noqa: S608
        return float(seconds)

    async def passes(self, seconds: float) -> None:
        """So much time goes by for the tasks."""
        await self.rows(
            f"UPDATE tasks SET lease_until = lease_until - interval '{seconds} seconds',"  # noqa: S608
            f" counted_at = counted_at - interval '{seconds} seconds' RETURNING 1"
        )

    async def said(self) -> list[tuple[int, str, str]]:
        return [
            (int(task), str(thread), str(body))
            for task, thread, body in await self.rows(
                "SELECT task_id, thread_ref, body FROM outbox ORDER BY id"
            )
        ]


@pytest.fixture
async def world(postgres: Server) -> AsyncIterator[World]:
    database = postgres.new_database()
    store = Store(
        postgres.url(database), HIDING, most_connections=8, wait_seconds=5, answer_seconds=5
    )
    await store.open()
    made = World(store, postgres, database)
    await made.rows(
        "INSERT INTO conversations (messenger, external_id, kind) VALUES ('work', 'C1', 'channel')"
        " RETURNING id"
    )
    yield made
    await store.close()


async def taken(queue: Queue) -> Lease:
    lease = await queue.take()
    assert lease is not None
    return lease


@pytest.mark.ac("AC-009-8")
async def test_ac_009_8_no_more_are_worked_on_than_there_are_places(world: World) -> None:
    for _ in range(8):
        await world.rows("DELETE FROM tasks RETURNING 1")
        await world.asked(5)
        queues = [world.queue(f"w{number}") for number in range(7)]
        leases = [one for one in await asyncio.gather(*(q.take() for q in queues)) if one]
        assert len({lease.task for lease in leases}) == len(leases) == 3
        assert await world.statuses() == ["running"] * 3 + ["queued"] * 2


@pytest.mark.ac("AC-009-8")
async def test_ac_009_8_tasks_are_begun_in_the_order_they_were_asked_for(world: World) -> None:
    await world.asked(3)
    queue = world.queue(places=1)
    order = []
    while lease := await queue.take():
        order.append(lease.task)
        assert await queue.take() is None
        await lease.move(TaskStatus.DONE)
    assert order == [1, 2, 3]
    assert await world.statuses() == ["done"] * 3


@pytest.mark.ac("AC-009-8")
async def test_ac_009_8_who_has_to_wait_is_told_the_place_in_line_once(world: World) -> None:
    await world.asked(2)
    queue = world.queue(places=2)
    assert await queue.tell_waiting() == 0  # there is a place for both
    await world.asked(2)
    for _ in range(2):
        await taken(queue)

    assert await queue.tell_waiting() == 2
    assert await world.queue("another").tell_waiting() == 0

    first, second = await world.said()
    assert first[:2] == (3, "t1")
    assert "1번째" in first[2]
    assert second[:2] == (4, "t2")
    assert "2번째" in second[2]


@pytest.mark.ac("AC-009-8")
async def test_ac_009_8_place_that_is_free_is_not_waited_for(world: World) -> None:
    await world.asked(3)
    queue = world.queue(places=2)
    await taken(queue)
    assert await queue.tell_waiting() == 1
    ((task, _, text),) = await world.said()
    assert task == 3
    assert "1번째" in text


@pytest.mark.ac("AC-009-8")
async def test_ac_009_8_word_that_is_added_to_a_task_does_not_cost_it_its_turn(
    world: World,
) -> None:
    await world.asked(2)
    async with world.store.transaction() as connection:
        await world.store.record_in(connection, 1, "reply", "r1", {"text": "표로"})
        assert (await taken(world.queue())).task == 1


@pytest.mark.ac("AC-009-8")
async def test_ac_009_8_worker_writes_to_the_record_of_its_own_task(world: World) -> None:
    await world.asked(2)
    first, second = await taken(world.queue()), await taken(world.queue())
    await first.record("step", "mindo", {"n": 1})
    await second.record("step", "mindo", {"n": 2})
    assert [one.payload for one in await first.events()] == [{"n": 1}]
    assert [one.payload for one in await second.events()] == [{"n": 2}]


@pytest.mark.ac("AC-009-10")
@pytest.mark.parametrize("status", WAITING)
async def test_ac_009_10_task_that_waits_gives_its_place_to_the_next(
    world: World, status: TaskStatus
) -> None:
    await world.asked(3)
    queue = world.queue(places=1)
    lease = await taken(queue)
    assert await queue.take() is None

    await lease.move(status)
    other = await taken(queue)
    assert other.task == 2
    assert await world.statuses() == [str(status), "running", "queued"]
    with pytest.raises(LeaseLost):
        await lease.record("step", "mindo", {})

    # The answer is there: it goes on before those that were asked for later.
    async with world.store.transaction() as connection:
        assert await back_in_line(connection, 1, status)
        assert not await back_in_line(connection, 1, status)
    assert await queue.take() is None
    await queue.tell_waiting()
    assert [task for task, _, _ in await world.said()] == [1, 3]
    await other.move(TaskStatus.DONE)
    assert (await taken(queue)).task == 1


@pytest.mark.ac("AC-009-10")
async def test_ac_009_10_time_of_waiting_is_not_counted(world: World) -> None:
    await world.asked(1)
    queue = world.queue(seconds=1000)
    lease = await taken(queue)
    await world.passes(100)
    await lease.renew()
    await world.passes(20)
    await lease.move(TaskStatus.WAITING_ANSWER)
    assert await world.worked(1) == pytest.approx(120, abs=5)

    await world.passes(5000)
    async with world.store.transaction() as connection:
        await back_in_line(connection, 1, TaskStatus.WAITING_ANSWER)
    await world.passes(5000)
    lease = await taken(queue)
    await world.passes(7)
    await lease.move(TaskStatus.DONE)
    assert await world.worked(1) == pytest.approx(127, abs=5)


@pytest.mark.ac("AC-009-10")
async def test_ac_009_10_answer_brings_back_only_what_waits_for_it(world: World) -> None:
    await world.asked(2)
    queue = world.queue()
    await (await taken(queue)).move(TaskStatus.WAITING_APPROVAL)
    await (await taken(queue)).move(TaskStatus.DONE)
    async with world.store.transaction() as connection:
        assert not await back_in_line(connection, 1, TaskStatus.WAITING_ANSWER)
        for status in WAITING:
            assert not await back_in_line(connection, 2, status)
        with pytest.raises(ValueError, match="not waiting"):
            await back_in_line(connection, 2, TaskStatus.DONE)
    assert await world.statuses() == ["waiting_approval", "done"]


async def test_task_of_a_worker_that_died_is_taken_over_before_new_ones(world: World) -> None:
    await world.asked(5)
    queue = world.queue("w1")
    await taken(queue)
    dead = await taken(queue)
    await taken(queue)
    await world.rows(
        "UPDATE tasks SET lease_until = now() - interval '1 second' WHERE id = 2 RETURNING 1"
    )

    # While nobody has taken it over it keeps its place.
    other = world.queue("w2")
    over = await taken(other)
    assert over.task == 2
    assert await other.take() is None

    for late in (
        dead.renew(),
        dead.let_go(),
        dead.move(TaskStatus.DONE),
        dead.record("step", "mindo", {}),
    ):
        with pytest.raises(LeaseLost):
            await late
    await over.renew()
    assert await over.events() == []
    assert (await world.statuses())[1] == "running"


async def test_lease_that_has_run_out_is_lost_though_nobody_took_it(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue())
    await world.passes(61)
    with pytest.raises(LeaseLost):
        await lease.move(TaskStatus.DONE)
    assert await world.statuses() == ["running"]


async def test_task_that_is_let_go_is_gone_on_with_at_once(world: World) -> None:
    await world.asked(4)
    queue = world.queue()
    for _ in range(3):
        last = await taken(queue)
    await last.let_go()
    assert (await taken(world.queue("w2"))).task == 3


async def test_lease_is_renewed_while_the_work_goes_on(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue(seconds=1))
    async with lease.hold():
        for _ in range(12):
            await asyncio.sleep(0.2)
            assert await world.queue("w2", seconds=1).take() is None
        await lease.move(TaskStatus.DONE)
    assert await world.worked(1) == pytest.approx(2.4, abs=0.6)


async def test_work_is_cut_off_before_another_one_can_begin(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue(seconds=2))
    other = world.queue("w2", seconds=2)
    loop = asyncio.get_running_loop()
    began = loop.time()

    async def nothing_renewed() -> None:
        raise StoreError("no answer")

    lease.renew = nothing_renewed  # type: ignore[method-assign]
    with pytest.raises(LeaseLost):
        async with lease.hold():
            await asyncio.sleep(30)
    assert loop.time() - began < 2
    assert await other.take() is None  # the lease itself has not run out yet
    await asyncio.sleep(max(0, began + 2.2 - loop.time()))
    assert (await taken(other)).task == 1


async def test_work_is_cut_off_when_another_one_has_the_task(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue(seconds=4))
    with pytest.raises(LeaseLost):
        async with asyncio.timeout(2.5), lease.hold():
            await world.passes(10)
            await taken(world.queue("w2"))
            await asyncio.sleep(30)


async def test_timeout_of_the_work_itself_is_no_lost_lease(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue())
    with pytest.raises(TimeoutError):
        async with lease.hold(), asyncio.timeout(0.01):
            await asyncio.sleep(1)
    await lease.renew()


async def test_database_that_starts_again_does_not_end_the_work(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue(seconds=5))  # the pool takes a second to connect again
    async with lease.hold():
        for _ in range(2):
            await asyncio.sleep(1)
            world.postgres.break_connections(world.database)
            await asyncio.sleep(3)
    await lease.move(TaskStatus.DONE)
    assert await world.worked(1) == pytest.approx(8, abs=1.5)


async def test_database_that_is_silent_for_long_ends_the_work_in_time(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue(seconds=2))
    loop = asyncio.get_running_loop()
    began = loop.time()
    stopped = 0.0
    with world.postgres.silent(), pytest.raises(LeaseLost):
        async with lease.hold():
            try:
                await asyncio.sleep(30)
            finally:
                stopped = loop.time() - began
    assert 0 < stopped < 2
    await asyncio.sleep(0.5)
    assert (await taken(world.queue("w2"))).task == 1


async def test_running_is_no_status_to_move_to(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue())
    with pytest.raises(ValueError, match="keeps its lease"):
        await lease.move(TaskStatus.RUNNING)


@pytest.mark.ac("AC-009-8", "AC-009-10")
@pytest.mark.parametrize("seed", range(6))
async def test_ac_009_8_storm_keeps_to_the_places_and_ends_every_task(
    world: World, seed: int
) -> None:
    """Workers die anywhere, connections break, tasks wait and are answered. Nobody is ever
    at work on a task that somebody else works on, nor more than there are places for."""
    rng = random.Random(seed)
    await world.asked(10)
    at_work: list[int] = []
    wrong: list[str] = []

    async def worker(name: str) -> None:
        queue = world.queue(name, seconds=1)
        while True:
            try:
                lease = await queue.take()
                if lease is None:
                    await asyncio.sleep(0.03)
                    continue
                async with lease.hold():
                    at_work.append(lease.task)
                    if len(at_work) > 3 or len(set(at_work)) < len(at_work):
                        wrong.append(f"{name}: {at_work}")
                    try:
                        await asyncio.sleep(rng.random() * 0.2)
                        await lease.record("step", name, {})
                    finally:
                        at_work.remove(lease.task)
                    await lease.move(
                        rng.choice([TaskStatus.DONE, TaskStatus.DONE, TaskStatus.WAITING_ANSWER])
                    )
            except LeaseLost, StoreError:
                continue

    workers = {n: asyncio.create_task(worker(f"w{n}")) for n in range(5)}
    try:
        async with asyncio.timeout(40):
            while set(await statuses_or_none(world)) != {"done"}:
                await asyncio.sleep(0.05)
                chance = rng.random()
                if chance < 0.15:
                    number = rng.randrange(5)
                    workers[number].cancel()
                    await asyncio.wait([workers[number]])
                    workers[number] = asyncio.create_task(worker(f"w{number}"))
                elif chance < 0.2:
                    world.postgres.break_connections(world.database)
                elif chance < 0.6:
                    try:
                        async with world.store.transaction() as connection:
                            number = rng.randint(1, 10)
                            await back_in_line(connection, number, TaskStatus.WAITING_ANSWER)
                    except StoreError:
                        pass
    finally:
        for one in workers.values():
            one.cancel()
        await asyncio.wait(workers.values())
    assert wrong == []


async def statuses_or_none(world: World) -> list[str]:
    try:
        return await world.statuses()
    except StoreError:
        return [""]


async def test_worker_that_takes_its_own_task_again_has_only_the_new_lease(world: World) -> None:
    await world.asked(1)
    queue = world.queue("w1")
    before = await taken(queue)
    await before.let_go()
    after = await taken(queue)
    with pytest.raises(LeaseLost):
        await before.move(TaskStatus.DONE)
    await after.renew()


@pytest.mark.ac("AC-009-8", "AC-009-10")
async def test_ac_009_8_who_answered_and_has_to_wait_again_is_told_again(world: World) -> None:
    await world.asked(2)
    queue = world.queue(places=1)
    first = await taken(queue)
    assert await queue.tell_waiting() == 1
    await first.move(TaskStatus.DONE)
    await (await taken(queue)).move(TaskStatus.WAITING_ANSWER)
    await world.asked(1)
    await taken(queue)
    async with world.store.transaction() as connection:
        await back_in_line(connection, 2, TaskStatus.WAITING_ANSWER)

    assert await queue.tell_waiting() == 1
    assert await queue.tell_waiting() == 0
    assert [task for task, _, _ in await world.said()] == [2, 2]


async def test_task_is_not_taken_over_in_the_middle_of_a_transaction(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue("w1", seconds=0.5))
    async with lease.transaction() as connection:
        await asyncio.sleep(0.7)
        assert await world.queue("w2").take() is None
        await lease.record_in(connection, "step", "mindo", {})
    assert (await taken(world.queue("w2"))).task == 1


@pytest.mark.ac("AC-009-8")
async def test_ac_009_8_nobody_is_told_twice_when_several_tell(world: World) -> None:
    for _ in range(15):
        await world.rows("WITH gone AS (DELETE FROM outbox) DELETE FROM tasks RETURNING 1")
        await world.asked(6)
        await asyncio.gather(*(world.queue().tell_waiting() for _ in range(5)))
        assert len(await world.said()) == 3


@pytest.mark.ac("AC-009-8")
async def test_ac_009_8_task_that_is_being_called_off_is_not_told_that_it_waits(
    world: World,
) -> None:
    await world.asked(2)
    queue = world.queue(places=1)
    await taken(queue)
    async with world.store.transaction() as connection:
        await connection.execute("UPDATE tasks SET status = 'cancelled' WHERE id = 2")
        async with asyncio.timeout(2):  # it does not wait for that either
            assert await queue.tell_waiting() == 0
    assert await queue.tell_waiting() == 0
    assert await world.said() == []


async def test_worker_that_freezes_in_a_transaction_does_not_hold_it_for_ever(
    world: World,
) -> None:
    """The database ends a transaction in which nothing happens; also one whose worker is
    gone without a word."""
    frozen = Store(world.postgres.url(world.database), HIDING, answer_seconds=1)
    await frozen.open()
    try:
        async with frozen.transaction() as connection:
            kept = await connection.execute(
                "SELECT current_setting('idle_in_transaction_session_timeout'),"
                " current_setting('tcp_keepalives_idle')"
            )
            ((idle, alive),) = await kept.fetchall()
    finally:
        await frozen.close()
    assert idle == "2s"
    assert int(alive) == 15


async def test_renewal_that_hangs_is_given_up_and_tried_again(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue(seconds=3))
    real, calls = lease.renew, 0

    async def hangs_once() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(30)
        await real()

    lease.renew = hangs_once  # type: ignore[method-assign]
    async with lease.hold():
        await asyncio.sleep(4)
    assert calls > 1


@pytest.mark.parametrize("how", ["move", "let_go"])
async def test_what_comes_after_the_task_was_given_up_is_not_cut_off(
    world: World, how: str
) -> None:
    await world.asked(1)
    lease = await taken(world.queue(seconds=1))
    async with lease.hold():
        await (lease.move(TaskStatus.DONE) if how == "move" else lease.let_go())
        await asyncio.sleep(1.5)


async def test_move_that_was_undone_does_not_end_the_watch_over_the_lease(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue(seconds=1))
    with pytest.raises(LeaseLost):
        async with asyncio.timeout(5), lease.hold():
            with pytest.raises(RuntimeError):
                async with lease.transaction() as connection:
                    await lease.move_in(connection, TaskStatus.DONE)
                    raise RuntimeError("it broke")
            await world.passes(10)
            await asyncio.sleep(30)


async def test_nothing_is_begun_on_a_lease_that_has_run_out(world: World) -> None:
    await world.asked(1)
    lease = await taken(world.queue(seconds=0.2))
    await asyncio.sleep(0.3)
    begun = False
    with pytest.raises(LeaseLost):
        async with lease.hold():
            begun = True
    assert not begun


async def test_renewal_during_the_last_transaction_does_not_cut_off_what_comes_after(
    world: World,
) -> None:
    await world.asked(1)
    lease = await taken(world.queue(seconds=2))
    async with lease.hold():
        async with lease.transaction() as connection:
            await lease.move_in(connection, TaskStatus.DONE)
            await asyncio.sleep(0.8)  # a renewal begins meanwhile, and waits
        await asyncio.sleep(2)

"""The queue of tasks: whose turn it is, and who works on what.

A worker takes a task on a lease and renews it while it works. When the worker dies, the
lease runs out and another one takes the task over. Whatever a worker writes about its task
goes through the lease, which is looked at in the same transaction: one that was thought
dead and comes back can change nothing any more.

All times are those of the database, as the clocks of the workers may differ.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import psycopg

from mindo import messages
from mindo.messengers import outbox
from mindo.redact import Redactor
from mindo.store import Event, Store, StoreError
from mindo.tasks import WAITING, TaskStatus

_LOG = logging.getLogger(__name__)
# Of its time a worker uses only this much without news, so that it has long stopped when
# another one may begin.
_SAFE = 0.8
# Taken by whoever counts the places. To be held only for a moment.
_PLACES = "SELECT pg_advisory_xact_lock(hashtextextended('places of tasks', 0))"
_COUNT_TIME = (
    "active_seconds = active_seconds"
    " + greatest(0, extract(epoch FROM clock_timestamp() - counted_at)),"
    " counted_at = clock_timestamp()"
)


class LeaseLost(Exception):
    """The task is not this worker's any more: another one may be at work on it."""


class Stopped(Exception):
    """Somebody wants the task to stop: nothing more is begun, and it ends with that."""


class Lease:
    """A task, for as long as one worker has it."""

    def __init__(
        self, store: Store, task: int, owner: str, seconds: float, good_until: float
    ) -> None:
        self.task = task
        self._store = store
        self._owner = owner
        self._seconds = seconds
        self._good_until = good_until  # by the clock of the event loop
        # The transactions in which it is given up; each may still be undone.
        self._giving_up: set[psycopg.AsyncConnection] = set()
        self._given_up = False

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[psycopg.AsyncConnection]:
        """A transaction in which the task is this worker's until its end. Raises LeaseLost
        when it is not. Inside it only what ends in _in may be called: anything else would
        begin a transaction of its own, and wait for this one."""
        async with self._store.transaction() as connection:
            found = await connection.execute(
                "SELECT 1 FROM tasks WHERE id = %s AND lease_owner = %s AND status = %s"
                " AND lease_until > clock_timestamp() FOR NO KEY UPDATE",
                (self.task, self._owner, str(TaskStatus.RUNNING)),
            )
            if await found.fetchone() is None:
                raise LeaseLost(f"task {self.task} is not worked on here any more")
            try:
                yield connection
                gives_up = connection in self._giving_up
            except BaseException:
                self._giving_up.discard(connection)
                raise
        if gives_up:
            self._given_up = True

    @property
    def good(self) -> bool:
        """Whether nobody else can have the task yet, as far as can be told from here."""
        return asyncio.get_running_loop().time() < self._good_until

    async def renew(self) -> None:
        began = asyncio.get_running_loop().time()
        async with self.transaction() as connection:
            await connection.execute(
                f"UPDATE tasks SET {_COUNT_TIME}, lease_until = clock_timestamp()"  # noqa: S608
                " + make_interval(secs => %s) WHERE id = %s",
                (self._seconds, self.task),
            )
        self._good_until = began + self._seconds * _SAFE

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        """Renews the lease for as long as the work inside goes on. When that does not
        succeed in time the work is cancelled, and LeaseLost raised."""
        loop = asyncio.get_running_loop()
        if loop.time() >= self._good_until:
            raise LeaseLost(f"the lease of task {self.task} has run out")
        limit = asyncio.timeout_at(self._good_until)

        async def keep() -> None:
            wait = self._seconds / 4
            while True:
                await asyncio.sleep(wait)
                try:
                    if not self._given_up:
                        # On one connection that is dead it would wait for far too long.
                        async with asyncio.timeout(self._seconds / 4):
                            await self.renew()
                    wait = self._seconds / 4
                except LeaseLost:
                    if not self._giving_up and not limit.expired():
                        limit.reschedule(loop.time())
                        return
                except (StoreError, TimeoutError) as error:
                    _LOG.warning("the lease of task %s is not renewed: %s", self.task, error)
                    wait = self._seconds / 20
                if limit.expired():
                    return
                if self._given_up:  # what is left to do needs no lease
                    limit.reschedule(None)
                    return
                limit.reschedule(self._good_until)

        try:
            async with limit:
                keeper = asyncio.create_task(keep())
                try:
                    yield
                finally:
                    keeper.cancel()
                    await asyncio.wait([keeper])
        except TimeoutError:
            if not limit.expired():
                raise
            raise LeaseLost(f"the lease of task {self.task} could not be renewed") from None

    async def move_in(self, connection: psycopg.AsyncConnection, status: TaskStatus) -> None:
        """The task waits for somebody, or is at its end: its place is free. To be called in
        a transaction of this lease, along with what is said about it. Raises Stopped when
        somebody wants the task to stop: it can only be called off then."""
        if status is TaskStatus.RUNNING:
            raise ValueError("a task that is worked on keeps its lease")
        if status is not TaskStatus.CANCELLED:
            await self.look_for_stop_in(connection)
        await connection.execute(
            f"UPDATE tasks SET {_COUNT_TIME}, status = %s, lease_owner = NULL,"  # noqa: S608
            " lease_until = NULL, updated_at = clock_timestamp() WHERE id = %s",
            (str(status), self.task),
        )
        self._giving_up.add(connection)

    async def look_for_stop_in(self, connection: psycopg.AsyncConnection) -> None:
        """Raises Stopped when somebody wants the task to stop. Whoever says so locks the
        row of the task, as a transaction of the lease does: what is done in this one was
        done before, or not at all."""
        found = await connection.execute(
            "SELECT stop_requested_at IS NOT NULL FROM tasks WHERE id = %s", (self.task,)
        )
        if (await found.fetchone() or (False,))[0]:
            raise Stopped

    async def move(self, status: TaskStatus) -> None:
        async with self.transaction() as connection:
            await self.move_in(connection, status)

    async def let_go(self) -> None:
        """This worker stops, and the task is not done: the next one goes on with it, before
        anything new is begun."""
        async with self.transaction() as connection:
            await connection.execute(
                f"UPDATE tasks SET {_COUNT_TIME}, lease_until = clock_timestamp()"  # noqa: S608
                " WHERE id = %s",
                (self.task,),
            )
            self._giving_up.add(connection)

    async def record(self, kind: str, actor: str, payload: Any) -> int:
        async with self.transaction() as connection:
            return await self.record_in(connection, kind, actor, payload)

    async def record_in(
        self, connection: psycopg.AsyncConnection, kind: str, actor: str, payload: Any
    ) -> int:
        """The same in a transaction of this lease that does more."""
        return await self._store.record_in(connection, self.task, kind, actor, payload)

    async def lock_events_in(self, connection: psycopg.AsyncConnection) -> None:
        await self._store.lock_events_in(connection, self.task)

    async def begin_action_in(
        self, connection: psycopg.AsyncConnection, target: str, fingerprint: str
    ) -> int:
        return await self._store.begin_action_in(connection, self.task, target, fingerprint)

    async def end_action_in(
        self, connection: psycopg.AsyncConnection, number: int, result: Any
    ) -> None:
        await self._store.end_action_in(connection, number, result)

    async def events(self, *, after: int = 0) -> list[Event]:
        return await self._store.events(self.task, after=after)


class Queue:
    """Gives out the tasks, never more at a time than there are places.

    A task that is worked on has a place until it waits for somebody or is at its end; also
    while its worker is dead and no other one has taken it over.
    """

    def __init__(
        self,
        store: Store,
        redactor: Redactor,
        worker: str,
        places: int,
        *,
        lease_seconds: float = 60.0,
    ) -> None:
        self._store = store
        self._redactor = redactor
        self._worker = worker
        self._places = places
        self._seconds = lease_seconds

    async def take(self) -> Lease | None:
        """The next task, if there is one and a place for it: first those that a worker has
        left in the middle, then the others in the order in which they were asked for."""
        began = asyncio.get_running_loop().time()
        # A name for this lease alone: the same worker may come by the same task again.
        owner = f"{self._worker}/{uuid.uuid4().hex}"
        async with self._store.transaction() as connection:
            await connection.execute(_PLACES)
            found = await connection.execute(
                "SELECT id FROM tasks WHERE status = %s"
                " AND (lease_until IS NULL OR lease_until <= clock_timestamp())"
                " ORDER BY id LIMIT 1 FOR NO KEY UPDATE SKIP LOCKED",
                (str(TaskStatus.RUNNING),),
            )
            row = await found.fetchone()
            if row is None and await self._free(connection) > 0:
                found = await connection.execute(
                    "SELECT id FROM tasks WHERE status = %s"
                    " ORDER BY id LIMIT 1 FOR NO KEY UPDATE SKIP LOCKED",
                    (str(TaskStatus.QUEUED),),
                )
                row = await found.fetchone()
            if row is None:
                return None
            await connection.execute(
                "UPDATE tasks SET status = %s, lease_owner = %s, counted_at = clock_timestamp(),"
                " lease_until = clock_timestamp() + make_interval(secs => %s),"
                " updated_at = clock_timestamp() WHERE id = %s",
                (str(TaskStatus.RUNNING), owner, self._seconds, row[0]),
            )
        good_until = began + self._seconds * _SAFE
        return Lease(self._store, int(row[0]), owner, self._seconds, good_until)

    async def _free(self, connection: psycopg.AsyncConnection) -> int:
        found = await connection.execute(
            "SELECT count(*) FROM tasks WHERE status = %s", (str(TaskStatus.RUNNING),)
        )
        (running,) = await found.fetchone() or (0,)
        return self._places - int(running)

    async def tell_waiting(self) -> int:
        """Whoever asked for a task that there is no place for is told so, and how many are
        before it. Gives how many were told."""
        async with self._store.transaction() as connection:
            await connection.execute(_PLACES)
            free = max(0, await self._free(connection))
            found = await connection.execute(
                "SELECT id, conversation_id, thread_ref, place FROM (SELECT *,"
                " row_number() OVER (ORDER BY id) AS place FROM tasks WHERE status = %s) AS q"
                " WHERE place > %s AND told_waiting_at IS NULL AND conversation_id IS NOT NULL"
                " ORDER BY id",
                (str(TaskStatus.QUEUED), free),
            )
            rows = await found.fetchall()
            # Of one that somebody is changing right now nobody knows whether it will wait.
            found = await connection.execute(
                "SELECT id FROM tasks WHERE id = ANY(%s) AND status = %s"
                " ORDER BY id FOR NO KEY UPDATE SKIP LOCKED",
                ([row[0] for row in rows], str(TaskStatus.QUEUED)),
            )
            still = {task for (task,) in await found.fetchall()}
            rows = [row for row in rows if row[0] in still]
            for task, conversation, thread, place in rows:
                words = messages.in_line(int(place) - free)
                await outbox.put(
                    connection, self._redactor, conversation, words, thread=thread, task=task
                )
            await connection.execute(
                "UPDATE tasks SET told_waiting_at = clock_timestamp() WHERE id = ANY(%s)",
                ([row[0] for row in rows],),
            )
        return len(rows)


async def back_in_line(
    connection: psycopg.AsyncConnection, task: int, waited_for: TaskStatus
) -> bool:
    """What a task waited for is there: it goes on when its turn comes, which is that of
    when it was asked for. Gives whether the task did wait for that.

    To be called before anything is added to the record of the task in the same transaction:
    a worker takes the task first and its record then, and two that do it the other way
    round would wait for each other."""
    if waited_for not in WAITING:
        raise ValueError(f"{waited_for} is not waiting for anybody")
    found = await connection.execute(
        "UPDATE tasks SET status = %s, told_waiting_at = NULL, updated_at = clock_timestamp()"
        " WHERE id = %s AND status = %s RETURNING id",
        (str(TaskStatus.QUEUED), task, str(waited_for)),
    )
    return await found.fetchone() is not None

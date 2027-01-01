"""The connections to the database, and the record of what was done.

Nothing gets into the record but through here: this is where the secrets are hidden in it.
"""

import asyncio
import json
import math
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from mindo.redact import Redactor
from mindo.store.problems import StoreError, Unsure, said

_LONGEST_PAYLOAD = 1_000_000
_LONGEST_WORD = 1_000
_LONGEST_MESSAGE = 40_000
_CONNECT_SECONDS = 10
_MAY_BE = "may have been kept or not"

Row = AsyncIterator[psycopg.AsyncConnection]


@dataclass(frozen=True)
class Event:
    """One entry in the record of a task. The order is that of the id."""

    id: int
    task_id: int
    kind: str
    actor: str
    payload: Any
    at: datetime


@dataclass(frozen=True)
class Audited:
    """One entry that belongs to no task."""

    id: int
    kind: str
    actor: str
    subject: str | None
    detail: Any
    at: datetime


def storable(text: str) -> str:
    """The text as PostgreSQL can keep it: a zero character is shown as a sign for one, and
    half a character pair as a question mark."""
    return text.replace("\0", "␀").encode("utf-8", "replace").decode()


def _plain(value: Any) -> Any:
    """The value as JSON can hold it, whatever it is."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return storable(value)
    if isinstance(value, bytes | bytearray):
        return storable(value.decode("utf-8", "replace"))
    if isinstance(value, Mapping):
        return {storable(str(key)): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_plain(item) for item in value]
    return storable(str(value))


class Store:
    """The database of mindo. open() it first; close() it at the end."""

    def __init__(
        self,
        database_url: str,
        redactor: Redactor,
        *,
        most_connections: int = 10,
        wait_seconds: float = 30.0,
        answer_seconds: float = 60.0,
    ) -> None:
        self._url = database_url
        self._redactor = redactor
        self._wait = wait_seconds
        self._answer = answer_seconds
        self._pool = AsyncConnectionPool(
            database_url,
            min_size=1,
            max_size=most_connections,
            timeout=wait_seconds,
            open=False,
            configure=self._configure,
            # One that was lost while it lay here is replaced before it is handed out.
            check=self._alive,
            kwargs={"connect_timeout": _CONNECT_SECONDS},
        )

    async def _configure(self, connection: psycopg.AsyncConnection) -> None:
        await connection.execute("SET TIME ZONE 'UTC'")
        # A transaction whose process is frozen, or gone without a word, would keep its locks
        # for ever. Nobody here takes longer than answer_seconds.
        idle = f"{int((self._answer + 1) * 1000)}ms"
        for name, value in (
            ("idle_in_transaction_session_timeout", idle),
            ("tcp_keepalives_idle", "15"),
            ("tcp_keepalives_interval", "5"),
            ("tcp_keepalives_count", "3"),
        ):
            await connection.execute("SELECT set_config(%s, %s, false)", (name, value))
        await connection.commit()

    @staticmethod
    async def _alive(connection: psycopg.AsyncConnection) -> None:
        """Raises when the connection is lost.

        The check that comes with the pool switches the connection to autocommit for this,
        and leaves it so when it is cancelled at that moment: from then on every statement
        would be kept on its own, and no lock would last.
        """
        await connection.execute("SELECT 1")
        await connection.rollback()

    async def open(self) -> None:
        """Connect. Raises StoreError when the database cannot be reached in time."""
        try:
            # Once by hand: the pool keeps trying, and says only that it took too long.
            async with await psycopg.AsyncConnection.connect(
                self._url, connect_timeout=_CONNECT_SECONDS
            ):
                pass
            await self._pool.open()
            return
        except psycopg.Error as error:
            problem = StoreError(
                f"the database cannot be used: {self._said(error, connecting=True)}"
            )
        raise problem from None

    def _said(self, error: psycopg.Error, *, connecting: bool = False) -> str:
        return said(error, self._redactor, connecting=connecting)

    async def close(self) -> None:
        await self._pool.close()

    @asynccontextmanager
    async def transaction(self) -> Row:
        """A connection, in a transaction that is kept at the end and undone on an error.

        All of it has answer_seconds. Raises StoreError for whatever is wrong with the
        database, and Unsure when nobody can tell whether the end was reached.
        """
        problem: StoreError
        ending = False
        limit = asyncio.timeout(None)
        try:
            async with limit, self._pool.connection() as connection:
                limit.reschedule(asyncio.get_running_loop().time() + self._answer)
                if connection.autocommit:
                    raise StoreError("the connection does not keep a transaction together")
                yield connection
                if connection.info.transaction_status == TransactionStatus.INERROR:
                    # Someone has passed over an error. The database would undo all of it
                    # now, and call that the end.
                    raise StoreError("undone, because of an error in it that was passed over")
                ending = True
                await connection.commit()
                return
        except TimeoutError:
            if not limit.expired():
                raise  # of whoever uses the connection
            words = f"the database did not answer within {self._answer:g} seconds"
            problem = Unsure(f"{words}; it {_MAY_BE}") if ending else StoreError(words)
        except PoolTimeout:
            problem = StoreError(
                f"no connection to the database was to be had within {self._wait:g} seconds"
            )
        except psycopg.Error as error:
            # A refusal of the database has a number; those of 08 and 57 are about the
            # connection and the server, and say nothing of what became of the transaction.
            lost = isinstance(error, psycopg.OperationalError) and (
                error.sqlstate is None or error.sqlstate[:2] in ("08", "57")
            )
            if ending and lost:
                problem = Unsure(f"the connection was lost; this {_MAY_BE}: {self._said(error)}")
            else:
                problem = StoreError(f"the database refused: {self._said(error)}")
                problem.refused = not lost
        raise problem from None

    def _word(self, text: str) -> str:
        """A name or a kind: short, and without secrets."""
        return storable(self._redactor.head(text, _LONGEST_WORD))

    def _kept(self, value: Any) -> Jsonb:
        """The value as it goes into the record: its secrets hidden, and then shortened if
        there is far too much of it."""
        try:
            shown = self._redactor.written(value, _LONGEST_PAYLOAD + 1)
        except TypeError:  # JSON has no such keys; they are made text below
            shown = ""
        if len(shown) > _LONGEST_PAYLOAD:
            kept: Any = {"cut": storable(shown[:_LONGEST_PAYLOAD])}
        else:
            kept = _plain(self._redactor.data(value))
        return Jsonb(kept, dumps=partial(json.dumps, allow_nan=False, ensure_ascii=False))

    async def record(self, task_id: int, kind: str, actor: str, payload: Any) -> int:
        """Add to the record of a task: what was asked, called, done, approved or reported,
        and by whom. The time is that of the database. Gives the id of the entry."""
        async with self.transaction() as connection:
            return await self.record_in(connection, task_id, kind, actor, payload)

    async def record_in(
        self,
        connection: psycopg.AsyncConnection,
        task_id: int,
        kind: str,
        actor: str,
        payload: Any,
    ) -> int:
        """The same in a transaction that does more, so that both are kept or neither."""
        kept = await asyncio.to_thread(self._kept, payload)
        await self.lock_events_in(connection, task_id)
        found = await connection.execute(
            "INSERT INTO task_events (task_id, kind, actor, payload) VALUES (%s, %s, %s, %s)"
            " RETURNING id",
            (task_id, self._word(kind), self._word(actor), kept),
        )
        (number,) = await found.fetchone() or (0,)
        return int(number)

    async def plan_in(
        self,
        connection: psycopg.AsyncConnection,
        task_id: int,
        plan: Mapping[str, Any],
        criteria: list[str] | None = None,
    ) -> None:
        """Note how a task is gone about, and, if given, what it is for it to be done."""
        kept = await asyncio.to_thread(self._kept, plan)
        of_done = None if criteria is None else await asyncio.to_thread(self._kept, criteria)
        await connection.execute(
            "UPDATE tasks SET plan = %s, done_criteria = coalesce(%s, done_criteria),"
            " updated_at = clock_timestamp() WHERE id = %s",
            (kept, of_done, task_id),
        )

    async def begin_action_in(
        self, connection: psycopg.AsyncConnection, task_id: int, target: str, fingerprint: str
    ) -> int:
        """Note that something is about to be changed. Gives the number of the entry."""
        found = await connection.execute(
            "INSERT INTO actions (task_id, kind, target, args_fingerprint, intent_at)"
            " VALUES (%s, 'tool', %s, %s, clock_timestamp()) RETURNING id",
            (task_id, self._word(target), fingerprint),
        )
        (number,) = await found.fetchone() or (0,)
        return int(number)

    async def end_action_in(
        self, connection: psycopg.AsyncConnection, number: int, result: Any
    ) -> None:
        """Note what came of it. What was noted once stays."""
        kept = await asyncio.to_thread(self._kept, result)
        await connection.execute(
            "UPDATE actions SET result = %s, result_at = clock_timestamp()"
            " WHERE id = %s AND result_at IS NULL",
            (kept, number),
        )

    async def lock_events_in(self, connection: psycopg.AsyncConnection, task_id: int) -> None:
        """Nobody else adds to the record of this task until the end of the transaction.

        One after the other until each is kept, so that an entry is never seen before one
        with a smaller id: whoever reads on from the last id would miss that one.
        """
        await connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('task_events', %s))", (task_id,)
        )

    async def events(self, task_id: int, *, after: int = 0, most: int = 10_000) -> list[Event]:
        """The record of a task from an entry on, in order."""
        async with self.transaction() as connection:
            found = await connection.execute(
                "SELECT id, task_id, kind, actor, payload, at FROM task_events"
                " WHERE task_id = %s AND id > %s ORDER BY id LIMIT %s",
                (task_id, after, most),
            )
            return [Event(*row) for row in await found.fetchall()]

    async def audit(
        self, kind: str, actor: str, subject: str | None = None, detail: Any = None
    ) -> int:
        """Add an entry that belongs to no task."""
        async with self.transaction() as connection:
            return await self.audit_in(connection, kind, actor, subject, detail)

    async def audit_in(
        self,
        connection: psycopg.AsyncConnection,
        kind: str,
        actor: str,
        subject: str | None = None,
        detail: Any = None,
    ) -> int:
        """The same in a transaction that does more."""
        kept = await asyncio.to_thread(self._kept, detail)
        about = None if subject is None else self._word(subject)
        found = await connection.execute(
            "INSERT INTO audit_log (kind, actor, subject, detail) VALUES (%s, %s, %s, %s)"
            " RETURNING id",
            (self._word(kind), self._word(actor), about, kept),
        )
        (number,) = await found.fetchone() or (0,)
        return int(number)

    async def message_in(
        self,
        connection: psycopg.AsyncConnection,
        conversation: int,
        external_id: str,
        *,
        sender: str,
        sender_name: str,
        sent_at: datetime,
        body: str,
        quoted: str = "",
        thread: str | None = None,
        mentions_mindo: bool = False,
    ) -> int:
        """Keep a message that somebody wrote, whose key was noted as seen in this same
        transaction. What it asks for is found out later. Gives its number."""
        found = await connection.execute(
            "INSERT INTO messages (conversation_id, direction, external_id, ident_key,"
            " ident_ordinal, read_via, sender_key, sender_name, sent_at, body, quoted,"
            " thread_ref, mentions_mindo, triage)"
            " SELECT conversation_id, 'in', external_id, ident_key, ident_ordinal, 'api',"
            " %(sender)s, %(name)s, %(at)s, %(body)s, %(quoted)s, %(thread)s, %(mentions)s,"
            " 'pending' FROM seen_keys WHERE conversation_id = %(number)s AND external_id = %(id)s"
            " RETURNING id",
            {
                "number": conversation,
                "id": external_id,
                "sender": self._word(sender),
                "name": self._word(sender_name),
                "at": sent_at,
                "body": storable(self._redactor.head(body, _LONGEST_MESSAGE)),
                "quoted": storable(self._redactor.head(quoted, _LONGEST_MESSAGE)) or None,
                "thread": thread,
                "mentions": mentions_mindo,
            },
        )
        (number,) = await found.fetchone() or (0,)
        return int(number)

    async def sort_message_in(
        self,
        connection: psycopg.AsyncConnection,
        number: int,
        triage: str,
        *,
        task: int | None = None,
    ) -> None:
        """Note what a message turned out to be. The words of one that is no request are
        not kept."""
        await connection.execute(
            "UPDATE messages SET triage = %(triage)s, task_id = %(task)s,"
            " body = CASE WHEN %(triage)s <> 'not_request' THEN body END,"
            " quoted = CASE WHEN %(triage)s <> 'not_request' THEN quoted END"
            " WHERE id = %(number)s",
            {"number": number, "triage": triage, "task": task},
        )

    async def leave_waiting_in(
        self, connection: psycopg.AsyncConnection, number: int, senders: list[str]
    ) -> bool:
        """What these people have written in the thread of a message before it, and what was
        not judged yet, asks for nothing any more. Gives whether there was any of that."""
        found = await connection.execute(
            "UPDATE messages m SET triage = 'n/a' FROM messages last WHERE last.id = %s"
            " AND m.conversation_id = last.conversation_id AND m.direction = 'in'"
            " AND coalesce(m.thread_ref, m.external_id)"
            " = coalesce(last.thread_ref, last.external_id) AND m.triage = 'pending'"
            " AND (m.sent_at, m.id) < (last.sent_at, last.id) AND m.sender_key = ANY(%s)"
            " RETURNING m.id",
            (number, senders),
        )
        return bool(await found.fetchall())

    async def acknowledge_message_in(
        self, connection: psycopg.AsyncConnection, number: int
    ) -> None:
        """Note that the sender has been shown that a message was taken in."""
        await connection.execute(
            "UPDATE messages SET acknowledged_at = now() WHERE id = %s", (number,)
        )

    async def audited(self, *, after: int = 0, most: int = 10_000) -> list[Audited]:
        async with self.transaction() as connection:
            found = await connection.execute(
                "SELECT id, kind, actor, subject, detail, at FROM audit_log WHERE id > %s"
                " ORDER BY id LIMIT %s",
                (after, most),
            )
            return [Audited(*row) for row in await found.fetchall()]

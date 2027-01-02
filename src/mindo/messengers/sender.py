"""Sending what waits in the outbox."""

import asyncio
import contextlib
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from mindo.messengers.base import Adapter, Busy, NotConnected, Outgoing, Progress, Refused
from mindo.redact import Redactor
from mindo.store import Store, StoreError, storable

_LOG = logging.getLogger(__name__)
# With twice the wait after every one, that is about an hour.
_MOST_ATTEMPTS = 8
_LONGEST_ERROR = 500


class Sender:
    """Sends the messages of the outbox: those of one conversation in the order they were
    put there, and each once, also when mindo was stopped in the middle of it.

    While the messenger cannot be reached a message waits, however long that takes.

    How far a message has come is written down before and after every step. Only of the last
    step nobody may know whether it was done; that one is looked for in the messenger.
    """

    def __init__(
        self,
        store: Store,
        redactor: Redactor,
        adapter: Callable[[str], Adapter | None],
        *,
        every_seconds: float = 1.0,
        again_seconds: float = 30.0,
    ) -> None:
        self._store = store
        self._redactor = redactor
        self._adapter = adapter
        self._every = every_seconds
        self._again = again_seconds
        self._wake = asyncio.Event()

    def wake(self) -> None:
        """There may be something to send."""
        self._wake.set()

    async def run(self) -> None:
        """Send until this is cancelled."""
        while True:
            try:
                sent = await self.send_due()
            except StoreError as error:
                _LOG.error("the messages to send cannot be read: %s", error)
                sent = 0
            if not sent:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(self._every):
                        await self._wake.wait()
                self._wake.clear()

    async def send_due(self) -> int:
        """Send the first message of every conversation that waits; gives how many went out."""
        async with self._store.transaction() as connection:
            found = await connection.execute(
                "SELECT * FROM (SELECT DISTINCT ON (o.conversation_id) o.id, c.messenger,"
                " coalesce(c.external_id, c.screen_name), o.thread_ref, o.body, o.files,"
                " o.client_tag, o.progress, o.attempts,"
                " (SELECT number FROM approvals a WHERE a.id = o.approval_id"
                " AND a.status = 'pending') AS approval,"
                " coalesce(o.not_before <= now(), true) AS due"
                " FROM outbox o JOIN conversations c ON c.id = o.conversation_id"
                " WHERE o.status = 'pending' ORDER BY o.conversation_id, o.id) AS first"
                " WHERE due ORDER BY id"
            )
            rows = await found.fetchall()
        # The messengers do not wait for each other.
        by_messenger: dict[str, list[Any]] = {}
        for row in rows:
            by_messenger.setdefault(row[1], []).append(row)
        # All of them come to their end before anything is sent again, also when one fails.
        ended = await asyncio.gather(
            *(self._send_all(name, rows) for name, rows in by_messenger.items()),
            return_exceptions=True,
        )
        for one in ended:
            if isinstance(one, BaseException):
                raise one
        return sum(one for one in ended if isinstance(one, int))

    async def _send_all(self, name: str, rows: list[Any]) -> int:
        sent = 0
        for row in rows:
            adapter = self._adapter(name)
            if adapter is None:
                break
            sent += await self._send(adapter, *row[:1], *row[2:10])
        return sent

    async def _send(
        self,
        adapter: Adapter,
        number: int,
        conversation: str,
        thread: str | None,
        body: str,
        files: list[str],
        tag: str,
        done: dict[str, Any],
        attempts: int,
        approval: int | None,
    ) -> int:
        async def write(what: str, *values: Any) -> None:
            async with self._store.transaction() as connection:
                await connection.execute(
                    f"UPDATE outbox SET {what} WHERE id = %s".encode(),  # noqa: S608
                    (*values, number),
                )

        async def save(now: dict[str, Any]) -> None:
            await write("intent_at = coalesce(intent_at, now()), progress = %s", Jsonb(now))

        later = "not_before = now() + make_interval(secs => %s)"
        progress = Progress(done, save)
        try:
            outgoing = [Outgoing(Path(one), self._redactor.text(Path(one).name)) for one in files]
            if approval is None:
                sent = await adapter.send(conversation, thread, body, outgoing, tag, progress)
            else:
                sent = await adapter.request_approval(
                    conversation, thread, body, approval, tag, progress
                )
        except Busy as error:
            _LOG.info("message %s waits: %s", number, error)
            await write(f"{later}, error = %s", error.seconds, str(error))
            return 0
        except StoreError:
            raise
        except Exception as error:
            words = self._words(error)
            if isinstance(error, NotConnected):
                _LOG.warning("message %s waits: %s", number, words)
                await write(f"{later}, error = %s", self._again, words)
                return 0
            _LOG.error("message %s cannot be sent: %s", number, words)
            last = isinstance(error, Refused) or attempts + 1 >= _MOST_ATTEMPTS
            if not last:
                wait = self._again * 2**attempts
                await write(f"{later}, attempts = attempts + 1, error = %s", wait, words)
                return 0
            await self._store.audit(
                "send_failed", "mindo", conversation, {"reason": words, "outbox": number}
            )
            # After the record of it: were mindo stopped in between, that would be missing.
            await write("status = 'failed', attempts = attempts + 1, error = %s", words)
            return 1  # the next one of this conversation can go
        await write(
            "status = 'sent', sent_at = now(), sent_there = %s, attempts = attempts + 1,"
            " external_id = %s, error = NULL",
            adapter.written_at(str(progress.done.get("last") or sent)),
            sent,
        )
        return 1

    def _words(self, error: Exception) -> str:
        said = f"{type(error).__name__}: {error}" if not isinstance(error, Refused) else str(error)
        return storable(self._redactor.head(said, _LONGEST_ERROR))

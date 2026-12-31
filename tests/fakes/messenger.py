"""A messenger that a test plays, and the adapter that connects to it."""

import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any

from mindo.messengers import Incoming, NotConnected, Outgoing, Progress


def message(body: str, number: str = "1", **more: Any) -> Incoming:
    given: dict[str, Any] = {
        "conversation": "C1",
        "message": number,
        "thread": None,
        "sender": "U1",
        "sender_name": "요청자",
        "body": body,
        "sent_at": datetime.now(UTC),
    }
    return Incoming(**(given | more))


class Played:
    """One messenger. While refuses is set, nobody gets a connection to it."""

    def __init__(self, refuses: str | None = None) -> None:
        self.refuses: Exception | None = NotConnected(refuses) if refuses else None
        self.hangs = False
        self.breaks_off = False  # when it is closed
        self.made: list[FakeAdapter] = []
        self.sent: list[tuple[str, str | None, str, list[str]]] = []
        self.asked: list[tuple[str, str, bool]] = []  # with whether it was begun before
        self.answers: list[Exception] = []  # to the next ones that are to be sent

    @property
    def now(self) -> FakeAdapter:
        return self.made[-1]

    def cut(self, reason: str, for_good: bool = True) -> None:
        if for_good:
            self.refuses = NotConnected(reason)
        self.now.queue.put_nowait(NotConnected(reason))


class FakeAdapter:
    def __init__(self, played: Played, mode: str) -> None:
        self.played = played
        self.mode = mode
        self.queue: asyncio.Queue[Incoming | Exception] = asyncio.Queue()
        self.closed = False
        played.made.append(self)

    async def check(self, conversations: Sequence[str] = ()) -> list[str]:
        return []

    async def connect(self) -> None:
        if self.played.hangs:
            await asyncio.Event().wait()
        if self.played.refuses is not None:
            raise self.played.refuses

    async def close(self) -> None:
        if self.played.breaks_off:
            raise asyncio.CancelledError
        self.closed = True

    async def events(self) -> AsyncIterator[Incoming]:
        while True:
            one = await self.queue.get()
            if isinstance(one, BaseException):
                raise one
            yield one

    async def fetch_since(
        self, conversation: str, thread: str | None, after: str
    ) -> Sequence[Incoming]:
        return []

    async def send(
        self,
        conversation: str,
        thread: str | None,
        body: str,
        files: Sequence[Outgoing],
        client_tag: str,
        progress: Progress,
    ) -> str:
        self.played.asked.append((conversation, body, bool(progress.done)))
        if self.played.answers:
            raise self.played.answers.pop(0)
        self.played.sent.append((conversation, thread, body, [file.name for file in files]))
        return f"{len(self.played.sent)}.0"

    async def ack(self, message: Incoming) -> None:
        return None

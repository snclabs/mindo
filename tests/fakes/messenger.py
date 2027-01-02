"""A messenger that a test plays, and the adapter that connects to it."""

import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from mindo.messengers import Incoming, NotConnected, Outgoing, Progress, Refused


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
        self.written: list[Incoming] = []  # what can be fetched
        self.direct: dict[str, str] = {}
        self.can_open: dict[str, str] = {}  # the conversations that can be begun with users
        self.buttons: list[int] = []  # the approvals that were asked for with buttons
        self.acknowledged: list[Incoming] = []
        self.ack_answers: list[Exception] = []
        self.closed: set[str | None] = set()  # conversations and threads that cannot be read
        self.ahead = timedelta(0)  # of the clock here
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

    def now(self) -> datetime:
        return datetime.now(UTC) + self.played.ahead

    async def fetch_since(
        self, conversation: str, thread: str | None, since: datetime
    ) -> Sequence[Incoming]:
        if {conversation, thread} & self.played.closed:
            raise Refused("not_in_channel")
        return [
            one
            for one in self.played.written
            if (one.conversation, one.thread) == (conversation, thread) and one.sent_at >= since
        ]

    async def threads_with_replies(
        self, conversation: str, since: datetime, begun_after: datetime
    ) -> Sequence[str]:
        began = {one.message: one.sent_at for one in self.played.written if one.thread is None}
        return sorted(
            {
                one.thread
                for one in self.played.written
                if one.conversation == conversation
                and one.thread is not None
                and one.sent_at >= since
                and began.get(one.thread, begun_after) > begun_after
            }
        )

    async def direct_conversations(self, users: Sequence[str]) -> dict[str, str]:
        if "direct" in self.played.closed:
            raise Refused("missing_scope", "missing_scope (im:read)")
        return {user: one for user, one in self.played.direct.items() if user in users}

    def written_at(self, message: str) -> datetime:
        return self.now()

    async def open_direct(self, user: str) -> str:
        if user not in self.played.can_open:
            raise Refused("missing_scope", "missing_scope (im:write)")
        self.played.direct[user] = self.played.can_open[user]
        return self.played.can_open[user]

    async def request_approval(
        self,
        conversation: str,
        thread: str | None,
        body: str,
        number: int,
        client_tag: str,
        progress: Progress,
    ) -> str:
        self.played.buttons.append(number)
        return await self.send(conversation, thread, body, (), client_tag, progress)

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
        if self.played.ack_answers:
            raise self.played.ack_answers.pop(0)
        self.played.acknowledged.append(message)

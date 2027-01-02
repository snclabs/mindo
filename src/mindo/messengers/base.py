"""What every way to reach a messenger has in common."""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol


class NotConnected(Exception):
    """The messenger cannot be reached. The words say why, for an operator to read."""


class Busy(Exception):
    """The messenger takes nothing more for now."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"the messenger asks to wait {seconds:g} seconds")
        self.seconds = seconds


class NotDone(Exception):
    """The messenger could not do this now, though it can be reached. It may the next time."""


class Refused(Exception):
    """The messenger does not do this, and would not do it the next time either."""

    def __init__(self, code: str, words: str | None = None) -> None:
        super().__init__(words or code)
        self.code = code


@dataclass(frozen=True)
class Attached:
    """A file that came with a message."""

    name: str
    size: int | None
    reference: str  # by which the adapter can fetch it


@dataclass(frozen=True)
class Incoming:
    """One message somebody wrote."""

    conversation: str  # the ID of the conversation in the messenger, or its name on screen
    message: str | None  # the ID of the message, where the messenger gives one
    thread: str | None  # the ID of the message the thread began with, for a reply in one
    sender: str  # the user ID, or the name on screen
    sender_name: str
    body: str
    sent_at: datetime
    direct: bool = False  # in a conversation of mindo and this person alone
    mentions_mindo: bool = False
    by_machine: bool = False  # written by mindo itself or by another bot
    files: tuple[Attached, ...] = ()
    # What others wrote and came along: a message that was passed on, the preview of a link.
    # It is not what the sender says.
    quoted: str = ""


@dataclass(frozen=True)
class Outgoing:
    """A file to send, and the name it gets there."""

    path: Path
    name: str


class Progress:
    """How far the sending of one message has come. It is kept before and after every step,
    so that one that was cut off goes on where it stopped."""

    def __init__(self, done: Mapping[str, Any], save: Callable[[dict[str, Any]], Awaitable[None]]):
        self.done = dict(done)
        self._save = save

    async def note(self, **what: Any) -> None:
        """Note these; None takes one away."""
        for key, one in what.items():
            if one is None:
                self.done.pop(key, None)
            else:
                self.done[key] = one
        await self._save(self.done)


class Adapter(Protocol):
    """A connection to one messenger, in one way.

    Whatever goes wrong with the connection is raised as NotConnected. After connect(),
    messages are kept for events() from that moment on, so that none is lost while those
    of before are fetched.
    """

    async def check(self, conversations: Sequence[str] = ()) -> list[str]:
        """What is amiss with the access that was given, in words; empty when all is well."""
        ...

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    def events(self) -> AsyncIterator[Incoming]:
        """The messages as they come, until the connection is lost."""
        ...

    def now(self) -> datetime:
        """The time as the messenger has it, by which its messages are dated."""
        ...

    async def fetch_since(
        self, conversation: str, thread: str | None, since: datetime
    ) -> Sequence[Incoming]:
        """The messages written since then, the oldest first: those of a conversation, without
        the replies in its threads, or those of one thread."""
        ...

    async def threads_with_replies(
        self, conversation: str, since: datetime, begun_after: datetime
    ) -> Sequence[str]:
        """The threads that began after a time and in which somebody has replied since."""
        ...

    async def direct_conversations(self, users: Sequence[str]) -> dict[str, str]:
        """The conversation that mindo has with each of these users alone, by the user ID;
        without those there is none with."""
        ...

    def written_at(self, message: str) -> datetime:
        """When a message that was just sent got there, by the clock that dates those of
        people."""
        ...

    async def open_direct(self, user: str) -> str:
        """Begin the conversation of mindo and this user alone, where there is none yet; gives
        its ID. Raises Busy, NotDone or Refused."""
        ...

    async def request_approval(
        self,
        conversation: str,
        thread: str | None,
        body: str,
        number: int,
        client_tag: str,
        progress: Progress,
    ) -> str:
        """Send a message that asks for an approval, with something to press for yes and for
        no where the messenger has that. Pressing it comes as a message of whoever did, which
        says in the agreed words what was chosen. Otherwise the same as send()."""
        ...

    async def send(
        self,
        conversation: str,
        thread: str | None,
        body: str,
        files: Sequence[Outgoing],
        client_tag: str,
        progress: Progress,
    ) -> str:
        """Send a message, or what is still missing of it; gives its ID. Raises Busy, NotDone
        or Refused."""
        ...

    async def ack(self, message: Incoming) -> None:
        """Leave a sign at the message that it has been taken in."""
        ...

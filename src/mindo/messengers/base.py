"""What every way to reach a messenger has in common."""

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol


class NotConnected(Exception):
    """The messenger cannot be reached. The words say why, for an operator to read."""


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


class Adapter(Protocol):
    """A connection to one messenger, in one way.

    Whatever goes wrong with the connection is raised as NotConnected. After connect(),
    messages are kept for events() from that moment on, so that none is lost while those
    of before are fetched.
    """

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    def events(self) -> AsyncIterator[Incoming]:
        """The messages as they come, until the connection is lost."""
        ...

    async def fetch_since(
        self, conversation: str, thread: str | None, after: str | None
    ) -> Sequence[Incoming]:
        """The messages after one that is known, the oldest first."""
        ...

    async def send(
        self,
        conversation: str,
        thread: str | None,
        body: str,
        files: Sequence[Path],
        client_tag: str,
    ) -> str:
        """Send a message; gives its ID."""
        ...

    async def find_sent(self, conversation: str, client_tag: str) -> str | None:
        """The ID of a message that was sent with this tag; None when there is none."""
        ...

    async def ack(self, message: Incoming) -> None:
        """Leave a sign at the message that it has been taken in."""
        ...

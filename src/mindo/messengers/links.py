"""Keeping the registered messengers connected, and telling when one is not.

Each messenger is kept by a task of its own: it connects, takes the messages in, and when
the connection is lost it tries again, ever less often but at least every five minutes.
Another task watches over them all. When one stays away it is told where another is
connected; when all do, in the log and at the emergency address.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

import httpx

from mindo import messages
from mindo.config.model import Messenger
from mindo.messengers import outbox
from mindo.messengers.base import Adapter, Incoming, NotConnected
from mindo.redact import Redactor
from mindo.store import Store, StoreError, storable

_LOG = logging.getLogger(__name__)
_FIRST_WAIT = 1.0
_LONGEST_GAP = 300.0
_CLOSE_SECONDS = 10.0
_LONGEST_REASON = 300
MODES = ("api", "web", "desktop")

Connect = Callable[[Messenger, str], Adapter]
Receive = Callable[[str, Adapter, Incoming], Awaitable[None]]
CatchUp = Callable[[str, Adapter], Awaitable[None]]
Sleep = Callable[[float], Awaitable[None]]


def modes_of(messenger: Messenger) -> tuple[str, ...]:
    """The ways this messenger can be reached: the one that is written for it and no other,
    or those it has what they need for, in the order they are tried."""
    if messenger.mode is not None:
        return (messenger.mode,)
    usable = {
        "api": messenger.uses_api(),
        "web": messenger.web is not None,
        "desktop": messenger.desktop is not None,
    }
    return tuple(mode for mode in MODES if usable[mode])


def _is_being_stopped() -> bool:
    """Whether a CancelledError is meant for this task, and not for something inside it."""
    task = asyncio.current_task()
    return task is None or task.cancelling() > 0


@dataclass
class _Link:
    messenger: Messenger
    mode: str
    status: str = "connecting"
    reason: str = ""
    failures: int = 0
    down_since: float | None = None  # since when it is away, until it has held for a while
    # Since when it is connected and what was missed has been fetched.
    up_at: float | None = None
    told: bool = False  # whether that it is away was worth a word
    announced: bool = False  # whether people have read that it is away, and not that it is back
    minutes: int = 0  # how long it was away
    adapter: Adapter | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _Report:
    text: str
    away: bool  # it tells that a messenger is away, and not that it is back


class Messengers:
    """The connections to the registered messengers.

    receive is given every message that comes; catch_up is called whenever a messenger is
    connected, before those, to fetch what was written meanwhile. If either fails, the
    connection is made anew, so that catch_up finds what was not dealt with.
    """

    def __init__(
        self,
        messengers: Sequence[Messenger],
        store: Store,
        redactor: Redactor,
        connect: Connect,
        *,
        receive: Receive,
        catch_up: CatchUp,
        emergency: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
        connect_seconds: float = 30.0,
        steady_seconds: float = 60.0,
        grace_seconds: float = 30.0,
        again_seconds: float = 60.0,
        alarm_seconds: float = 10.0,
    ) -> None:
        self._links = {one.name: _Link(one, modes_of(one)[0]) for one in messengers}
        self._store = store
        self._redactor = redactor
        self._connect = connect
        self._receive = receive
        self._catch_up = catch_up
        self._emergency = emergency
        self._transport = transport
        self._sleep = sleep
        self._connect_seconds = connect_seconds
        self._steady = steady_seconds
        # A connection that is away for less than this is not worth a word, and one that
        # has held for less is not back yet.
        self._grace = grace_seconds
        self._again = again_seconds
        self._alarm_seconds = alarm_seconds
        self._alarm_from = 0.0  # not tried again before this moment
        self._longest_wait = max(_FIRST_WAIT, _LONGEST_GAP - connect_seconds - _CLOSE_SECONDS)
        self._changed = asyncio.Event()
        self._to_tell = asyncio.Event()
        self._to_write = asyncio.Event()
        self._to_write.set()  # what an earlier run wrote is not how it is now
        self._reports: dict[str, _Report] = {}  # by the messenger they are about
        self._notes: list[tuple[str, dict[str, str]]] = []  # for the record
        self._alarmed = False
        self._alarm: dict[str, str] | None = None  # what the emergency address has to hear
        self._numbers: dict[tuple[str, str], int] = {}

    def adapter(self, name: str) -> Adapter | None:
        """The connection to a messenger, while there is one."""
        link = self._links.get(name)
        return link.adapter if link is not None else None

    async def run(self) -> None:
        """Keep them connected until this is cancelled."""
        async with self._store.transaction() as connection:
            self._numbers = await outbox.register(
                connection, [link.messenger for link in self._links.values()]
            )
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._write())
            for link in self._links.values():
                tasks.create_task(self._keep(link))
            tasks.create_task(self._watch())
            tasks.create_task(self._tell())

    async def _keep(self, link: _Link) -> None:
        wait = _FIRST_WAIT
        while True:
            lasted = await self._once(link)
            if lasted >= self._steady:
                # One that is lost as soon as it is made does not count as made.
                wait = _FIRST_WAIT
            await self._sleep(wait)
            wait = min(wait * 2, self._longest_wait)

    async def _once(self, link: _Link) -> float:
        """One connection, from connecting to its end. Gives the seconds it was of use."""
        name = link.messenger.name
        adapter: Adapter | None = None
        try:
            adapter = self._connect(link.messenger, link.mode)
            async with asyncio.timeout(self._connect_seconds):
                await adapter.connect()
            link.adapter = adapter
            self._is_up(link)
            await self._catch_up(name, adapter)
            # Only from here on it does what it is for. One whose messages cannot be
            # fetched is lost over and over, however long that takes each time.
            link.up_at = time.monotonic()
            self._changed.set()
            async for message in adapter.events():
                await self._receive(name, adapter, message)
            reason = "the connection was closed"
        except asyncio.CancelledError:
            if _is_being_stopped():
                raise
            reason = "it was broken off inside"
        except TimeoutError:
            reason = "it did not answer in time"
            if link.adapter is None:
                reason = f"no answer within {self._connect_seconds:g} seconds"
        except NotConnected as error:
            reason = str(error)
        except Exception as error:
            reason = f"{type(error).__name__}: {error}"
        finally:
            link.adapter = None
            if adapter is not None:
                await self._close(name, adapter)
        lasted = 0.0 if link.up_at is None else time.monotonic() - link.up_at
        self._is_down(link, reason)
        return lasted

    async def _close(self, name: str, adapter: Adapter) -> None:
        try:
            async with asyncio.timeout(_CLOSE_SECONDS):
                await adapter.close()
        except asyncio.CancelledError:
            # An adapter that ends a task of its own and waits for it lets this through.
            if _is_being_stopped():
                raise
        except Exception as error:
            _LOG.info("closing %s: %s", name, type(error).__name__)

    def _is_up(self, link: _Link) -> None:
        link.status, link.reason, link.up_at = "connected", "", None
        _LOG.info("messenger %s is connected by %s", link.messenger.name, link.mode)
        self._changed.set()
        self._to_write.set()

    def _is_down(self, link: _Link, reason: str) -> None:
        shown = storable(self._redactor.head(reason, 10 * _LONGEST_REASON))
        shown = " ".join(shown.split())[:_LONGEST_REASON]
        link.status, link.reason, link.up_at = "down", shown or "no reason was given", None
        link.failures += 1
        if link.down_since is None:
            link.down_since = time.monotonic()
        _LOG.warning(
            "messenger %s is not connected by %s: %s", link.messenger.name, link.mode, link.reason
        )
        self._changed.set()
        self._to_write.set()

    async def _write(self) -> None:
        """Write every change down; apart from the connections, which do not wait for it."""
        while True:
            await self._to_write.wait()
            self._to_write.clear()
            await self.write_down()

    async def write_down(self) -> None:
        """Write how it stands with each into the database, for "mindo status". Called for
        every change and by whoever shows that the gateway is alive: a time without the
        database is made up for."""
        try:
            async with self._store.transaction() as connection:
                for name, link in self._links.items():
                    await connection.execute(
                        "INSERT INTO connections AS c (messenger, mode, status,"
                        " consecutive_failures, switched_at, reason)"
                        " VALUES (%s, %s, %s, %s, now(), %s) ON CONFLICT (messenger) DO UPDATE"
                        " SET mode = EXCLUDED.mode, status = EXCLUDED.status,"
                        " consecutive_failures = EXCLUDED.consecutive_failures,"
                        " reason = EXCLUDED.reason, switched_at = CASE WHEN"
                        " c.mode IS DISTINCT FROM EXCLUDED.mode THEN now() ELSE c.switched_at END",
                        (name, link.mode, link.status, link.failures, link.reason or None),
                    )
        except StoreError as error:
            _LOG.error("how the messengers are connected could not be written down: %s", error)

    async def _watch(self) -> None:
        """Tell of messengers that stay away, and of those that are back.

        What there is to tell is decided first, all at one moment; then it is told. What
        cannot be told now is kept and told later.
        """
        while True:
            due = [self._decide()]
            self._to_tell.set()
            due.append(await self._raise_alarm())
            await self._wait_for(self._changed, due)

    async def _tell(self) -> None:
        """Put the reports into the database; apart from the emergency address, which is
        needed most when the database is out of reach as well."""
        while True:
            await self._wait_for(self._to_tell, [await self._report()])

    @staticmethod
    async def _wait_for(event: asyncio.Event, due: Sequence[float | None]) -> None:
        """Wait until something happens, or until the first of these times is over."""
        times = [one for one in due if one is not None]
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(min(times) if times else None):
                await event.wait()
        event.clear()

    def _decide(self) -> float | None:
        """What there is to tell now; gives the seconds until there may be more."""
        now = time.monotonic()
        left: list[float] = []
        overdue: list[_Link] = []
        for name, link in self._links.items():
            if link.down_since is None:
                continue
            if link.status == "connected":
                if link.up_at is None:
                    continue  # what was missed is still being fetched
                if now - link.up_at < self._grace:
                    left.append(self._grace - (now - link.up_at))
                    continue
                link.minutes = round((link.up_at - link.down_since) / 60)
                self._reports.pop(name, None)
                if link.announced or (link.told and self._alarmed):
                    self._tell_back(link)
                link.told, link.down_since, link.failures = False, None, 0
                self._to_write.set()
            elif now - link.down_since < self._grace:
                left.append(self._grace - (now - link.down_since))
            else:
                overdue.append(link)
                if not link.told:
                    link.told = True
                    text = messages.cut_off(name, link.mode, link.reason)
                    self._reports[name] = _Report(text, away=True)
                    self._notes.append((name, {"reason": link.reason, "mode": link.mode}))
        if any(link.down_since is None for link in self._links.values()):
            self._alarmed, self._alarm, self._alarm_from = False, None, 0.0
        elif self._links and len(overdue) == len(self._links) and not self._alarmed:
            self._alarmed = True
            self._alarm = {link.messenger.name: link.reason for link in overdue}
            _LOG.error("no messenger is connected: %s", self._alarm)
        return max(0.01, min(left)) if left else None

    def _tell_back(self, link: _Link) -> None:
        name = link.messenger.name
        text = messages.back_again(name, link.mode, link.minutes)
        self._reports[name] = _Report(text, away=False)
        self._to_tell.set()

    async def _report(self) -> float | None:
        """Put what there is to tell where the connected messengers have a conversation for
        reports. Where there is none, it waits until there is. Gives the seconds until it is
        to be tried again."""
        where = [
            self._numbers[name, one.id or one.screen_name or ""]
            for name, link in self._links.items()
            if link.status == "connected"
            for one in link.messenger.conversations
            if one.report
        ]
        ready = {
            name: report
            for name, report in self._reports.items()
            if not (report.away and self._links[name].status == "connected")
        }
        try:
            while self._notes:
                name, detail = self._notes[0]
                await self._store.audit("unreachable", "mindo", name, detail)
                self._notes.pop(0)
            if where and ready:
                async with self._store.transaction() as connection:
                    for report in ready.values():
                        for number in where:
                            await outbox.put(connection, self._redactor, number, report.text)
        except StoreError as error:
            _LOG.error("that a messenger is not connected could not be told: %s", error)
            return self._again
        if where:
            for name, report in ready.items():
                if self._reports.get(name) is report:
                    del self._reports[name]
                link = self._links[name]
                link.announced = report.away
                if report.away and link.down_since is None:
                    self._tell_back(link)  # it came back while this was being written
        return None

    async def _raise_alarm(self) -> float | None:
        """Tell the emergency address, if there is one and something to tell. Gives the
        seconds until it is to be tried again."""
        if self._alarm is None or self._emergency is None:
            return None
        if (early := self._alarm_from - time.monotonic()) > 0:
            return early
        self._alarm_from = time.monotonic() + self._again
        text = self._redactor.text(messages.all_cut_off(self._alarm))
        try:
            async with (
                asyncio.timeout(self._alarm_seconds),
                httpx.AsyncClient(transport=self._transport) as http,
            ):
                answer = await http.post(self._emergency, json={"text": text})
        except Exception as error:
            _LOG.error("the emergency address cannot be reached: %s", type(error).__name__)
            return self._again
        if not answer.is_success:
            _LOG.error("the emergency address answered HTTP %s", answer.status_code)
            return self._again
        self._alarm = None
        return None

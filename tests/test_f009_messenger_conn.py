"""Messenger connection management."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from fakes.messenger import FakeAdapter, Played, message
from fakes.postgres import Server, server

from mindo.config.model import Config, Messenger
from mindo.messengers import Adapter, Incoming, Messengers
from mindo.messengers.links import modes_of
from mindo.redact import Redactor
from mindo.status import overview
from mindo.store import Store, migrate

KEY = "xoxb-Zq9Kx7Lm2Pw4Rt6Yb8Nc1Vd3"
HOOK = "https://hooks.example.com/services/T1/Zq9Kx7Lm2Pw4Rt6Y"
REDACTOR = Redactor([KEY, HOOK])
pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        migrate(started.url("template1"), REDACTOR)
        yield started


@pytest.fixture
async def store(postgres: Server) -> AsyncIterator[Store]:
    opened = Store(postgres.url(postgres.new_database()), REDACTOR, most_connections=3)
    await opened.open()
    yield opened
    await opened.close()


def registered(name: str, *, report: bool = True, **more: Any) -> Messenger:
    written: dict[str, Any] = {
        "name": name,
        "kind": "slack",
        "bot_token": "${K}",
        "app_token": "${K}",
        "conversations": [
            {"id": f"{name}-reports", "report": report},
            {"id": f"{name}-talk"},
        ],
        **more,
    }
    return Messenger.model_validate(written, context={"env": {"K": KEY}})


class World:
    """The messengers of a test, and what came of them."""

    def __init__(self, store: Store, **played: Played) -> None:
        self.store = store
        self.played = played
        self.received: list[tuple[str, str]] = []
        self.caught_up: list[str] = []
        self.waits: list[float] = []
        self.alarms: list[dict[str, Any]] = []
        self.alarm_answers: list[int] = []

    def connect(self, one: Messenger, mode: str) -> Adapter:
        return FakeAdapter(self.played[one.name], mode)

    async def receive(self, name: str, adapter: Adapter, one: Incoming) -> None:
        if one.body == "fails":
            raise RuntimeError(f"cannot deal with it {KEY}")
        self.received.append((name, one.body))

    async def catch_up(self, name: str, adapter: Adapter) -> None:
        self.caught_up.append(name)

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        await asyncio.sleep(0.01)

    def alarm(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == HOOK
        self.alarms.append(json.loads(request.content))
        return httpx.Response(self.alarm_answers.pop(0) if self.alarm_answers else 200)

    async def reports(self) -> list[tuple[str, str]]:
        """What waits to be sent: where to, and the first line of it."""
        async with self.store.transaction() as connection:
            found = await connection.execute(
                "SELECT c.external_id, split_part(o.body, E'\\n', 1) FROM outbox o"
                " JOIN conversations c ON c.id = o.conversation_id ORDER BY o.id"
            )
            return [(str(where), str(body)) for where, body in await found.fetchall()]

    async def written(self) -> dict[str, tuple[Any, ...]]:
        async with self.store.transaction() as connection:
            found = await connection.execute(
                "SELECT messenger, mode, status, reason FROM connections"
            )
            return {name: tuple(rest) for name, *rest in await found.fetchall()}


@asynccontextmanager
async def running(world: World, *messengers: Messenger, **more: Any) -> AsyncIterator[Messengers]:
    given: dict[str, Any] = {
        "sleep": world.sleep,
        "grace_seconds": 0.15,
        "again_seconds": 0.1,
        "transport": httpx.MockTransport(world.alarm),
        **more,
    }
    kept = Messengers(
        messengers,
        world.store,
        REDACTOR,
        world.connect,
        receive=world.receive,
        catch_up=world.catch_up,
        **given,
    )
    task = asyncio.create_task(kept.run())
    try:
        yield kept
        assert not task.done(), task.exception()
    finally:
        task.cancel()
        await asyncio.wait([task], timeout=10)
        assert task.done()


async def until(condition: Callable[[], Any], seconds: float = 8.0) -> None:
    for _ in range(int(seconds / 0.02)):
        found = condition()
        if await found if asyncio.iscoroutine(found) else found:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("it did not come about in time")


WEB = {"executor": "pc", "url": "https://chat.example.com", "profile": "./chat.yaml"}


@pytest.mark.ac("AC-005-1")
def test_ac_005_1_only_the_way_that_is_written_is_used() -> None:
    conversations = [{"id": "C1", "screen_name": "reports"}]

    both = registered("work", web=WEB, conversations=conversations)
    assert modes_of(both) == ("api", "web")
    for mode in ("api", "web"):
        assert modes_of(registered("work", web=WEB, mode=mode, conversations=conversations)) == (
            mode,
        )


@pytest.mark.ac("AC-005-1")
async def test_ac_005_1_connected_that_way_and_shown_in_log_and_status(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    world = World(store, work=Played(), chat=Played(f"invalid_auth {KEY}"))
    web = registered(
        "chat", web=WEB, mode="web", conversations=[{"screen_name": "r"}], kind="other"
    )

    async with running(world, registered("work", mode="api"), web):
        await until(lambda: len(world.played["chat"].made) > 2)
        assert {one.mode for one in world.played["work"].made} == {"api"}
        assert {one.mode for one in world.played["chat"].made} == {"web"}
        assert all(one.closed for one in world.played["chat"].made[:-1])
        written = await world.written()
        assert written["work"] == ("api", "connected", None)
        assert written["chat"] == ("web", "down", "invalid_auth ***")

    assert "messenger work is connected by api" in caplog.text
    assert "messenger chat is not connected by web: invalid_auth ***" in caplog.text
    assert KEY not in caplog.text


@pytest.mark.ac("AC-005-2")
async def test_ac_005_2_lost_connection_is_made_again_and_what_was_missed_is_fetched(
    store: Store,
) -> None:
    world = World(store, work=Played())

    async with running(world, registered("work")) as kept:
        await until(lambda: world.caught_up == ["work"])
        world.played["work"].now.queue.put_nowait(message("before"))
        await until(lambda: world.received == [("work", "before")])
        assert kept.adapter("work") is world.played["work"].now
        world.played["work"].cut("socket closed")
        await until(lambda: len(world.played["work"].made) > 3)
        assert kept.adapter("work") is None
        world.played["work"].refuses = None
        await until(lambda: world.caught_up == ["work", "work"])
        world.played["work"].now.queue.put_nowait(message("after"))
        await until(lambda: world.received[-1] == ("work", "after"))


@pytest.mark.ac("AC-005-2")
async def test_ac_005_2_tried_ever_less_often_but_every_five_minutes(store: Store) -> None:
    world = World(store, work=Played("refused"))

    async with running(world, registered("work"), connect_seconds=30.0):
        await until(lambda: len(world.waits) >= 11)

    assert world.waits[:11] == [1, 2, 4, 8, 16, 32, 64, 128, 256, 260, 260]
    assert 260 + 30 + 10 <= 300  # with what an attempt takes, and closing the last one


@pytest.mark.ac("AC-005-2")
@pytest.mark.parametrize(("steady", "waited"), [(60.0, [1, 2, 4, 8]), (0.0, [1, 1, 1, 1])])
async def test_ac_005_2_connection_that_does_not_hold_is_not_a_new_beginning(
    store: Store, steady: float, waited: list[float]
) -> None:
    world = World(store, work=Played())

    async with running(world, registered("work"), steady_seconds=steady):
        for number in range(1, 5):
            await until(lambda number=number: len(world.caught_up) == number)  # type: ignore[misc]
            world.played["work"].cut("at once", for_good=False)
        await until(lambda: len(world.waits) >= 4)

    assert world.waits[:4] == waited


@pytest.mark.ac("AC-005-2")
async def test_ac_005_2_message_that_could_not_be_dealt_with_is_fetched_again(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    world = World(store, work=Played())

    async with running(world, registered("work")):
        await until(lambda: len(world.caught_up) == 1)
        world.played["work"].now.queue.put_nowait(message("fails"))
        await until(lambda: len(world.caught_up) == 2)

    assert world.received == []
    assert "cannot deal with it ***" in caplog.text


@pytest.mark.ac("AC-005-2")
async def test_ac_005_2_messenger_that_does_not_answer_holds_up_no_other(store: Store) -> None:
    world = World(store, work=Played(), silent=Played())
    world.played["silent"].hangs = True

    async with running(world, registered("work"), registered("silent"), connect_seconds=0.2):
        await until(lambda: world.caught_up == ["work"])
        await until(lambda: len(world.played["silent"].made) > 1)
        assert (await world.written())["silent"][2] == "no answer within 0.2 seconds"


@pytest.mark.ac("AC-005-3")
async def test_ac_005_3_messenger_that_is_away_is_told_of_where_another_is_connected(
    store: Store,
) -> None:
    world = World(store, work=Played(), chat=Played(), quiet=Played())

    async with running(
        world,
        registered("work"),
        registered("chat"),
        registered("quiet", report=False),
        emergency=HOOK,
    ):
        await until(lambda: len(world.caught_up) == 3)
        assert await world.reports() == []
        world.played["chat"].cut(f"token_revoked {KEY}")
        await until(world.reports)
        await asyncio.sleep(0.5)  # it goes on trying, and that is not told again
        assert await world.reports() == [
            ("work-reports", "[연결 끊김] 메신저 'chat'에 연결할 수 없습니다(API).")
        ]
        async with store.transaction() as connection:
            found = await connection.execute("SELECT body FROM outbox")
            ((body,),) = await found.fetchall()
        assert "token_revoked ***" in body
        (noted,) = await store.audited()
        assert (noted.kind, noted.subject) == ("unreachable", "chat")
        assert noted.detail == {"mode": "api", "reason": "token_revoked ***"}

        world.played["chat"].refuses = None

        async def told_back() -> bool:
            return len(await world.reports()) == 3

        await until(told_back)
        assert sorted((await world.reports())[1:]) == [
            ("chat-reports", "[다시 연결됨] 메신저 'chat'에 다시 연결했습니다(API)."),
            ("work-reports", "[다시 연결됨] 메신저 'chat'에 다시 연결했습니다(API)."),
        ]
    assert world.alarms == []


@pytest.mark.ac("AC-005-3")
async def test_ac_005_3_short_break_is_not_told(store: Store) -> None:
    world = World(store, work=Played(), chat=Played())

    async with running(world, registered("work"), registered("chat"), grace_seconds=0.6):
        await until(lambda: len(world.caught_up) == 2)
        world.played["chat"].cut("closed", for_good=False)
        await until(lambda: len(world.caught_up) == 3)
        await asyncio.sleep(1.0)
        assert await world.reports() == []


@pytest.mark.ac("AC-005-3")
async def test_ac_005_3_connection_that_comes_and_goes_is_told_of_once(store: Store) -> None:
    world = World(store, work=Played(), chat=Played())

    async with running(world, registered("work"), registered("chat"), grace_seconds=0.3):
        for number in range(2, 40):
            await until(lambda number=number: len(world.caught_up) == number)  # type: ignore[misc]
            world.played["chat"].cut("it does not hold", for_good=False)
            await asyncio.sleep(0.02)
        reports = await world.reports()

    assert [body[:7] for _, body in reports] == ["[연결 끊김]"]


@pytest.mark.ac("AC-005-4")
async def test_ac_005_4_all_away_is_told_in_the_log_and_at_the_emergency_address(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    world = World(store, work=Played(f"invalid_auth {KEY}"), chat=Played("no route"))
    world.alarm_answers = [500, 200]

    async with running(world, registered("work"), registered("chat"), emergency=HOOK):
        await until(lambda: len(world.alarms) == 2)  # the first one was not taken
        await asyncio.sleep(0.5)
        assert len(world.alarms) == 2
        text = world.alarms[-1]["text"]
        assert "work: invalid_auth ***" in text
        assert "chat: no route" in text
        assert await world.reports() == []  # there is nowhere to send them

        world.played["work"].refuses = None

        async def told() -> bool:
            return len(await world.reports()) >= 2

        await until(told)
        assert sorted(await world.reports()) == [
            ("work-reports", "[다시 연결됨] 메신저 'work'에 다시 연결했습니다(API)."),
            ("work-reports", "[연결 끊김] 메신저 'chat'에 연결할 수 없습니다(API)."),
        ]

    errors = [one.getMessage() for one in caplog.records if one.levelno == logging.ERROR]
    assert any("no messenger is connected" in one and "invalid_auth ***" in one for one in errors)
    assert "Zq9Kx7Lm" not in caplog.text


@pytest.mark.ac("AC-005-4")
async def test_ac_005_4_all_away_again_is_told_again(store: Store) -> None:
    world = World(store, work=Played("first"))

    async with running(world, registered("work"), emergency=HOOK):
        await until(lambda: len(world.alarms) == 1)
        world.played["work"].refuses = None
        await until(world.reports)
        world.played["work"].cut("second")
        await until(lambda: len(world.alarms) == 2)
        assert "second" in world.alarms[1]["text"]


async def test_conversations_follow_the_configuration(store: Store) -> None:
    async def known() -> dict[str, tuple[bool, bool]]:
        async with store.transaction() as connection:
            found = await connection.execute("SELECT external_id, watch, report FROM conversations")
            return {name: (watch, report) for name, watch, report in await found.fetchall()}

    world = World(store, work=Played())
    async with running(world, registered("work")):
        await until(lambda: world.caught_up)
    assert await known() == {"work-reports": (True, True), "work-talk": (True, False)}

    changed = registered("work", conversations=[{"id": "work-talk", "report": True}])
    async with running(world, changed):
        await until(lambda: len(world.caught_up) == 2)
    assert await known() == {"work-reports": (False, False), "work-talk": (True, True)}


async def test_time_without_the_database_costs_no_connection(
    store: Store, postgres: Server
) -> None:
    world = World(store, work=Played(), chat=Played())
    async with running(world, registered("work"), registered("chat")) as kept:
        await until(lambda: len(world.caught_up) == 2)
        async with store.transaction() as connection:
            await connection.execute("ALTER TABLE outbox RENAME TO gone")
        world.played["chat"].cut("closed")
        await asyncio.sleep(0.5)
        assert kept.adapter("work") is not None
        async with store.transaction() as connection:
            await connection.execute("ALTER TABLE gone RENAME TO outbox")
        await until(world.reports)


async def ends_with_one(world: World, *messengers: Messenger) -> bool:
    """Whether "mindo status" ends with 1 now, while the gateway is alive."""
    async with world.store.transaction() as connection:
        await connection.execute(
            "INSERT INTO heartbeats VALUES ('gateway', 'g', now())"
            " ON CONFLICT (role, instance) DO UPDATE SET at = now()"
        )
    nothing: dict[str, Any] = {"llm": [], "mcp_servers": [], "apis": [], "resources": []}
    config = Config.model_construct(messengers=list(messengers), executors=[], **nothing)
    return (await overview(world.store, config)).cut_off


@pytest.mark.ac("AC-005-4")
async def test_ac_005_4_status_ends_with_one_while_all_are_away(store: Store) -> None:
    world = World(store, work=Played(), chat=Played("no route"))
    both = registered("work"), registered("chat")

    async with running(world, *both):
        await until(lambda: world.caught_up)

        async def fine() -> bool:
            return not await ends_with_one(world, *both)

        await until(fine)
        world.played["work"].cut("closed")
        await until(lambda: ends_with_one(world, *both))
        world.played["chat"].refuses = None
        await until(fine)


@pytest.mark.ac("AC-005-4")
async def test_ac_005_4_emergency_address_is_told_without_the_database(
    postgres: Server, caplog: pytest.LogCaptureFixture
) -> None:
    name = postgres.new_database()
    store = Store(postgres.url(name), REDACTOR, wait_seconds=3, answer_seconds=3)
    await store.open()
    world = World(store, work=Played(), chat=Played())
    try:
        async with running(world, registered("work"), registered("chat"), emergency=HOOK):
            await until(lambda: len(world.caught_up) == 2)
            with postgres.silent():
                for one in world.played.values():
                    one.cut("no route")
                await until(lambda: world.alarms, 2.5)
            assert "no messenger is connected" in caplog.text
            world.played["work"].refuses = None
            await until(world.reports, 20)
    finally:
        await store.close()


@pytest.mark.ac("AC-005-4")
async def test_ac_005_4_emergency_address_that_cannot_be_reached_is_tried_again(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    world = World(store, work=Played("closed"))
    tried = 0

    def fails_once(request: httpx.Request) -> httpx.Response:
        nonlocal tried
        tried += 1
        if tried == 1:
            raise httpx.ConnectError(f"no route to {HOOK}")
        return httpx.Response(204)

    more = {"emergency": HOOK, "transport": httpx.MockTransport(fails_once)}
    async with running(world, registered("work"), **more):
        await until(lambda: tried == 2)
        await asyncio.sleep(0.4)
    assert tried == 2
    assert "the emergency address cannot be reached: ConnectError" in caplog.text


@pytest.mark.ac("AC-005-3")
async def test_ac_005_3_report_waits_until_there_is_somewhere_to_send_it(store: Store) -> None:
    world = World(store, main=Played("closed"), third=Played("closed"), mute=Played())

    async with running(
        world, registered("main"), registered("third"), registered("mute", report=False)
    ):
        await asyncio.sleep(0.5)
        assert await world.reports() == []
        world.played["main"].refuses = None

        async def told() -> bool:
            return len(await world.reports()) >= 1

        await until(told)
        await asyncio.sleep(0.4)
        # That main was away was told to nobody, so it is not told either that it is back.
        assert await world.reports() == [
            ("main-reports", "[연결 끊김] 메신저 'third'에 연결할 수 없습니다(API).")
        ]


@pytest.mark.ac("AC-005-2")
@pytest.mark.parametrize("bad", ["bad \udcff\udcfe", "a\0b", ""])
async def test_ac_005_2_whatever_the_reason_says_the_others_stay_connected(
    store: Store, bad: str
) -> None:
    world = World(store, work=Played(), chat=Played())

    async with running(world, registered("work"), registered("chat")) as kept:
        await until(lambda: len(world.caught_up) == 2)
        world.played["chat"].cut(bad)
        await until(world.reports)
        assert kept.adapter("work") is not None
        assert (await world.written())["chat"][1] == "down"
        assert (await world.written())["chat"][2]


@pytest.mark.ac("AC-005-3")
async def test_ac_005_3_messenger_whose_messages_cannot_be_fetched_is_told_of(
    store: Store,
) -> None:
    class Fails(World):
        async def catch_up(self, name: str, adapter: Adapter) -> None:
            await super().catch_up(name, adapter)
            if name == "chat":
                await asyncio.sleep(0.4)  # longer than a break that is not worth a word
                raise RuntimeError("the history is not to be had")

    world = Fails(store, work=Played(), chat=Played())
    async with running(world, registered("work"), registered("chat"), steady_seconds=0.3):
        await until(world.reports)
        await until(lambda: world.caught_up.count("chat") >= 4)
        assert len(await world.reports()) == 1
    assert world.waits[:3] == [1, 2, 4]


@pytest.mark.ac("AC-005-2")
async def test_ac_005_2_break_inside_the_connection_is_a_lost_connection(store: Store) -> None:
    world = World(store, work=Played())

    async with running(world, registered("work")):
        await until(lambda: len(world.caught_up) == 1)
        world.played["work"].now.queue.put_nowait(asyncio.CancelledError())  # type: ignore[arg-type]
        await until(lambda: len(world.caught_up) == 2)
        world.played["work"].now.queue.put_nowait(TimeoutError())
        await until(lambda: len(world.caught_up) == 3)


async def test_start_does_not_leave_what_was_so_before(store: Store) -> None:
    async with store.transaction() as connection:
        await connection.execute(
            "INSERT INTO connections (messenger, mode, status) VALUES ('work', 'api', 'connected')"
        )
    world = World(store, work=Played())
    world.played["work"].hangs = True

    async with running(world, registered("work")):

        async def written() -> bool:
            return (await world.written())["work"][1] == "connecting"

        await until(written)


async def test_report_goes_to_the_conversation_with_that_id(store: Store) -> None:
    world = World(store, work=Played(), chat=Played())
    alike = [
        {"id": "C1", "screen_name": "one", "report": True},
        {"id": "C2", "screen_name": "C1"},
    ]

    async with running(world, registered("work", conversations=alike), registered("chat")):
        await until(lambda: len(world.caught_up) == 2)
        world.played["chat"].cut("closed")
        await until(world.reports)
        assert [where for where, _ in await world.reports()] == ["C1"]


@pytest.mark.ac("AC-005-1")
async def test_ac_005_1_without_a_way_written_the_first_one_that_is_set_up_is_used(
    store: Store,
) -> None:
    world = World(store, work=Played())
    server = registered("work", web=WEB, conversations=[{"id": "C1", "screen_name": "r"}])

    async with running(world, server):
        await until(lambda: world.caught_up)
    assert {one.mode for one in world.played["work"].made} == {"api"}


@pytest.mark.ac("AC-005-2")
async def test_ac_005_2_adapter_that_breaks_off_when_closed_is_connected_again(
    store: Store,
) -> None:
    world = World(store, work=Played())
    world.played["work"].breaks_off = True

    async with running(world, registered("work")):
        await until(lambda: len(world.caught_up) == 1)
        world.played["work"].cut("closed", for_good=False)
        await until(lambda: len(world.caught_up) == 2)


@pytest.mark.ac("AC-005-3")
async def test_ac_005_3_that_it_is_back_is_told_however_late(store: Store) -> None:
    # It was told that chat is away. Then nothing can be told, and chat comes and goes.
    world = World(store, work=Played(), chat=Played())

    async def count(number: int) -> None:
        async def there() -> bool:
            return len(await world.reports()) >= number

        await until(there)

    async def rename(old: str, new: str) -> None:
        async with store.transaction() as connection:
            await connection.execute(f"ALTER TABLE {old} RENAME TO {new}".encode())

    async def settled(name: str, up: bool) -> None:
        async def so() -> bool:
            status = (await world.written())[name]
            return bool(status[1] == ("connected" if up else "down"))

        await until(so)
        await asyncio.sleep(0.4)

    async with running(world, registered("work"), registered("chat")):
        await until(lambda: len(world.caught_up) == 2)
        world.played["chat"].cut("first")
        await count(1)
        await rename("outbox", "gone")
        for reason in ("second", "third"):
            world.played["chat"].refuses = None
            await settled("chat", True)
            world.played["chat"].cut(reason)
            await settled("chat", False)
        world.played["chat"].refuses = None
        await settled("chat", True)
        await rename("gone", "outbox")
        await count(3)

        assert [body[:8] for _, body in (await world.reports())[1:]] == ["[다시 연결됨]"] * 2
        async with store.transaction() as connection:
            found = await connection.execute("SELECT consecutive_failures FROM connections")
            assert await found.fetchall() == [(0,), (0,)]


@pytest.mark.ac("AC-005-4")
async def test_ac_005_4_slow_emergency_address_holds_nothing_up_and_is_not_pressed(
    store: Store,
) -> None:
    world = World(store, work=Played("closed"), chat=Played("closed"))
    tried = 0

    async def trickles(request: httpx.Request) -> httpx.Response:
        nonlocal tried
        tried += 1
        await asyncio.sleep(30)
        return httpx.Response(200)

    more = {"emergency": HOOK, "transport": httpx.MockTransport(trickles), "alarm_seconds": 0.2}
    async with running(world, registered("work"), registered("chat"), again_seconds=60, **more):
        await until(lambda: tried == 1)
        await until(lambda: len(world.played["chat"].made) > 20)  # much happens meanwhile
        assert tried == 1
        world.played["work"].refuses = None
        await until(world.reports)

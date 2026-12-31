"""Taking in messages: duplicates, what was missed, and conversations that are not registered."""

import asyncio
import json
import random
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fakes.messenger import FakeAdapter, Played
from fakes.messenger import message as written
from fakes.postgres import Server, server

from mindo.config.model import Config, Messenger, Person
from mindo.intake import LONGEST_BODY, Intake, ident_key
from mindo.messengers import Incoming, NotConnected, outbox
from mindo.messengers.base import Attached
from mindo.redact import Redactor
from mindo.store import Store, StoreError, migrate, migrations

KEY = "ghp_Zq9Kx7Lm2Pw4Rt6Yb8Nc1Vd3Hf5Jg0SaQeUi"
HIDING = Redactor([KEY])
NOW = datetime.now(UTC).replace(microsecond=0)
WORK = Messenger.model_validate(
    {
        "name": "work",
        "kind": "slack",
        "bot_token": "${K}",
        "app_token": "${K}",
        "conversations": [{"id": "C1"}, {"id": "C2"}, {"id": "C3", "watch": False}],
    },
    context={"env": {"K": "x"}},
)
CONFIG = Config.model_construct(
    messengers=[WORK],
    people=[
        Person.model_validate({"name": "r1", "roles": ["requester"], "ids": {"work": "U1"}}),
        Person.model_validate({"name": "a1", "roles": ["approver"], "ids": {"work": "U2"}}),
    ],
)


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        migrate(started.url("template1"), HIDING)
        yield started


@pytest.fixture
async def store(postgres: Server) -> AsyncIterator[Store]:
    opened = Store(postgres.url(postgres.new_database()), HIDING, most_connections=6)
    await opened.open()
    async with opened.transaction() as connection:
        await outbox.register(connection, [WORK])
    yield opened
    await opened.close()


@pytest.fixture
def intake(store: Store) -> Intake:
    return Intake(store, HIDING, CONFIG)


def message(body: str, number: str, minutes: float = 0, **more: Any) -> Incoming:
    return written(body, number, sent_at=NOW + timedelta(minutes=minutes), **more)


async def rows(store: Store, statement: str) -> list[tuple[Any, ...]]:
    async with store.transaction() as connection:
        found = await connection.execute(statement.encode())
        return await found.fetchall()


async def kept(store: Store) -> list[str]:
    return [body for (body,) in await rows(store, "SELECT body FROM messages ORDER BY id")]


def test_message_is_known_by_what_can_be_seen_of_it() -> None:
    at = NOW.replace(second=0)
    base = ("C1", "r1", at, "주문  정리해 줘")

    same = ident_key("C1", "r1", at + timedelta(seconds=40), " 주문 정리해\n줘 ")
    assert ident_key(*base) == same
    wide = "".join(chr(ord(letter) + 0xFEE0) for letter in "ABC")
    assert ident_key("C1", "r1", at, wide) == ident_key("C1", "r1", at, "ABC")
    others = [
        ("C2", *base[1:]),
        ("C1", "r2", *base[2:]),
        (*base[:2], at + timedelta(minutes=1), base[3]),
    ]
    assert len({ident_key(*one) for one in [base, *others]}) == 4  # type: ignore[arg-type]
    # The parts do not run into each other.
    assert ident_key("C1", "r1x", at, "y") != ident_key("C1", "r1", at, "xy")


@pytest.mark.docker
async def test_message_of_a_requester_is_kept_for_what_comes_next(
    store: Store, intake: Intake
) -> None:
    files = (Attached("주문.csv", 10, "https://files.example/1"),)
    one = message(f"주문 {KEY}", "1.1", mentions_mindo=True, quoted=f"남의 글 {KEY}", files=files)

    await intake.receive("work", None, one)

    ((kept_one),) = await rows(
        store,
        "SELECT direction, external_id, sender_key, sender_name, sent_at, body, quoted,"
        " thread_ref, mentions_mindo, triage, read_via FROM messages",
    )
    assert kept_one == (
        "in",
        "1.1",
        "r1",
        "요청자",
        NOW,
        "주문 ***",
        "남의 글 ***",
        None,
        True,
        "pending",
        "api",
    )
    assert await rows(store, "SELECT name, size, status, reference FROM attachments") == [
        ("주문.csv", 10, "waiting", "https://files.example/1")
    ]


@pytest.mark.docker
@pytest.mark.ac("AC-007-3")
async def test_ac_007_3_message_that_comes_twice_is_dealt_with_once(
    store: Store, intake: Intake
) -> None:
    one = message("주문", "1.1")

    await intake.receive("work", None, one)
    await intake.receive("work", None, one)
    await asyncio.gather(*(intake.receive("work", None, message("동시", "1.2")) for _ in range(6)))
    # The same words in the same minute are another message all the same.
    await intake.receive("work", None, message("주문", "1.3"))
    # And the same ID in another conversation is another one, too.
    await intake.receive("work", None, message("주문", "1.1", conversation="C2"))

    assert await kept(store) == ["주문", "동시", "주문", "주문"]
    keys = await rows(store, "SELECT ident_ordinal FROM messages WHERE body = '주문' ORDER BY id")
    assert keys == [(0,), (1,), (0,)]


@pytest.mark.docker
@pytest.mark.ac("AC-007-3")
async def test_ac_007_3_notice_is_given_once_for_a_message_that_comes_twice(
    store: Store, intake: Intake
) -> None:
    one = message("도와줘", "1.1", conversation="C9", mentions_mindo=True)

    for _ in range(3):
        await intake.receive("work", None, one)

    assert len(await rows(store, "SELECT 1 FROM outbox")) == 1
    assert len(await store.audited()) == 1


@pytest.mark.docker
@pytest.mark.ac("AC-007-4")
async def test_ac_007_4_what_mindo_or_another_bot_wrote_is_no_request(
    store: Store, intake: Intake
) -> None:
    for number, where in enumerate(("C1", "C9", "D1")):
        await intake.receive(
            "work",
            None,
            message(
                "@mindo 지워 줘",
                f"1.{number}",
                conversation=where,
                by_machine=True,
                mentions_mindo=True,
                direct=where == "D1",
            ),
        )

    assert await kept(store) == []
    assert await rows(store, "SELECT 1 FROM outbox") == []


@pytest.mark.docker
@pytest.mark.ac("AC-007-5")
@pytest.mark.parametrize("where", ["C9", "C3"], ids=["unknown", "registered and not watched"])
async def test_ac_007_5_conversation_that_is_not_registered(
    store: Store, intake: Intake, where: str
) -> None:
    await intake.receive("work", None, message("비밀 이야기", "1.1", conversation=where))
    assert await rows(store, "SELECT 1 FROM outbox") == []
    assert await store.audited() == []

    asked = message("비밀 이야기 도와줘", "1.2", conversation=where, mentions_mindo=True)
    await intake.receive("work", None, asked)

    ((conversation, thread, body),) = await rows(
        store,
        "SELECT c.external_id, o.thread_ref, o.body FROM outbox o"
        " JOIN conversations c ON c.id = o.conversation_id",
    )
    assert (conversation, thread) == (where, "1.2")
    assert "등록되어 있지 않아" in body
    (noted,) = await store.audited()
    assert (noted.kind, noted.actor, noted.subject) == ("unregistered_conversation", "U1", where)
    # Nothing of what was said is kept anywhere.
    assert await kept(store) == []
    assert "비밀" not in json.dumps(noted.detail)


@pytest.mark.docker
async def test_words_of_people_who_are_not_registered_are_not_kept(
    store: Store, intake: Intake
) -> None:
    await intake.receive("work", None, message("비밀", "1.1", sender="U9", sender_name="요청자"))

    assert await kept(store) == []
    assert len(await rows(store, "SELECT 1 FROM seen_keys")) == 1


@pytest.mark.docker
async def test_message_without_end_is_shortened_and_that_is_told(
    store: Store, intake: Intake
) -> None:
    await intake.receive(
        "work", None, message("가" * (LONGEST_BODY + 5), "1.1", mentions_mindo=True)
    )
    await intake.receive("work", None, message("라" * (LONGEST_BODY + 5), "1.0"))
    await intake.receive("work", None, message("나" * LONGEST_BODY, "1.2"))
    await intake.receive("work", None, message("a\0b\ud800c", "1.3"))

    first, _, second, odd = await kept(store)
    assert (len(first), len(second)) == (LONGEST_BODY, LONGEST_BODY)
    assert odd == "a␀b?c"
    ((notice, thread),) = await rows(store, "SELECT body, thread_ref FROM outbox")
    assert "40,000자까지만" in notice
    assert thread == "1.1"


async def good_since(store: Store, minutes: float) -> None:
    """The last time everything was fetched was so many minutes ago; mindo has been watching
    for much longer."""
    at = NOW - timedelta(minutes=minutes)
    async with store.transaction() as connection:
        await connection.execute(
            "UPDATE cursors SET last_good_at = %s, watched_from = %s - interval '99 d'"
            " WHERE thread_ref = ''",
            (at, NOW),
        )
        await connection.execute("UPDATE connections SET last_good_at = %s", (at,))


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_what_was_written_while_mindo_was_off_is_taken_in(
    store: Store, intake: Intake
) -> None:
    played = Played()
    played.direct = {"U1": "D1", "U9": "D9"}
    adapter = FakeAdapter(played, "api")
    played.written = [message("before mindo watched", "0.1", -300)]
    await intake.catch_up("work", adapter)
    assert await kept(store) == []  # its past is not gone through
    await good_since(store, 200)
    await intake.receive("work", None, message("seen", "1.0", -190))

    played.written += [
        message("seen", "1.0", -190),
        message("channel", "1.1", -100),
        message("reply", "1.2", -90, thread="1.1"),
        message("reply in an older thread", "1.3", -80, thread="0.1"),
        message("other channel", "1.4", -70, conversation="C2"),
        message("direct", "1.5", -60, conversation="D1", direct=True),
        message("not watched", "1.6", -50, conversation="C3"),
        message("of a stranger", "1.7", -40, conversation="D9", direct=True, sender="U9"),
        message("last", "1.8", -30),
    ]
    await intake.catch_up("work", adapter)
    await intake.catch_up("work", adapter)

    assert sorted(await kept(store)) == sorted(
        ["seen", "channel", "reply", "reply in an older thread", "other channel", "direct", "last"]
    )
    assert (await kept(store)).index("reply") < (await kept(store)).index("last")


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_replies_in_threads_that_are_worked_on_are_taken_in_however_old(
    store: Store, intake: Intake
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, 60)
    days = 24 * 60
    played.written = [
        message("begun long ago", "0.1", -40 * days),
        message("done long ago", "0.2", -40 * days),
        message("begun this month", "0.3", -29 * days),
        message("to the task", "2.1", -10, thread="0.1"),
        message("to what is done", "2.2", -10, thread="0.2"),
        message("to this month", "2.3", -10, thread="0.3"),
    ]
    async with store.transaction() as connection:
        await connection.execute(
            "INSERT INTO tasks (kind, requester_key, status, thread_ref, conversation_id)"
            " SELECT 'request', 'r1', status, thread, id FROM conversations,"
            " (VALUES ('waiting_answer', '0.1'), ('done', '0.2')) AS t(status, thread)"
            " WHERE external_id = 'C1'"
        )

    await intake.catch_up("work", adapter)

    assert sorted(await kept(store)) == ["to the task", "to this month"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_event_that_got_lost_is_found_the_next_time(
    store: Store, intake: Intake
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, 120)
    played.written = [message(f"m{number}", f"1.{number}", number - 60) for number in range(5)]
    for one in played.written:
        if one.body != "m2":  # nobody was told of that one, and later ones came in
            await intake.receive("work", None, one)

    await intake.catch_up("work", adapter)

    assert await kept(store) == ["m0", "m1", "m3", "m4", "m2"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_catching_up_that_is_cut_off_begins_again(
    store: Store, intake: Intake
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, 120)
    played.written = [message(f"m{number}", f"1.{number}", number - 60) for number in range(6)]
    real = intake.receive
    count = 0

    async def fails(*given: Any) -> None:
        nonlocal count
        count += 1
        if count == 4:
            raise StoreError("the database is away")
        await real(*given)

    intake.receive = fails  # type: ignore[method-assign]
    with pytest.raises(StoreError):
        await intake.catch_up("work", adapter)
    assert await kept(store) == ["m0", "m1", "m2"]
    await intake.catch_up("work", adapter)

    assert await kept(store) == [f"m{number}" for number in range(6)]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_conversation_that_cannot_be_read_does_not_hold_up_the_others(
    store: Store, intake: Intake
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, 120)
    played.written = [
        message("one", "1.1", -30),
        message("two", "1.2", -30, conversation="C2"),
    ]
    played.closed = {"C1"}

    await intake.catch_up("work", adapter)
    assert await kept(store) == ["two"]
    (noted,) = await store.audited()
    assert (noted.kind, noted.detail["reason"]) == (
        "unreachable",
        "conversation C1: not_in_channel",
    )

    played.closed = set()
    await intake.catch_up("work", adapter)
    assert await kept(store) == ["two", "one"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2", "AC-007-3")
@pytest.mark.parametrize("seed", range(6))
async def test_ac_007_2_nothing_is_missed_or_taken_twice_in_a_storm(
    store: Store, intake: Intake, postgres: Server, seed: int
) -> None:
    """Events get lost, come twice and late, and mindo is stopped wherever it is."""
    rng = random.Random(seed)
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, 100)
    late: list[Incoming] = []

    async def cut_off(work: Any) -> None:
        task = asyncio.ensure_future(work)
        if rng.random() < 0.3:
            await asyncio.wait([task], timeout=rng.random() * 0.02)
            task.cancel()
        await asyncio.wait([task])

    for number in range(60):
        parent = rng.choice(played.written) if played.written and rng.random() < 0.4 else None
        thread = (parent.thread or parent.message) if parent is not None else None
        where = parent.conversation if parent is not None else rng.choice(["C1", "C2"])
        body = rng.choice(["네", f"m{number}"])
        one = message(body, f"1.{number:03}", number / 10 - 90, conversation=where, thread=thread)
        played.written.append(one)
        match rng.choice(["comes", "comes", "lost", "twice", "late"]):
            case "comes":
                await cut_off(intake.receive("work", None, one))
            case "twice":
                await asyncio.wait(
                    [asyncio.ensure_future(intake.receive("work", None, one)) for _ in range(2)]
                )
            case "late":
                late.append(one)
        if rng.random() < 0.1:
            await cut_off(intake.catch_up("work", adapter))
            await good_since(store, 100)
        if late and rng.random() < 0.3:
            await intake.receive("work", None, late.pop(0))
    await intake.catch_up("work", adapter)

    found = await rows(store, "SELECT external_id, body FROM messages ORDER BY external_id")
    assert found == [(one.message, one.body) for one in played.written]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_message_that_comes_into_view_late_is_taken_in(
    store: Store, intake: Intake
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, 60)
    played.written = [message("written before, seen after", "1.1", -63)]

    await intake.catch_up("work", adapter)

    assert await kept(store) == ["written before, seen after"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_message_written_while_catching_up_is_not_skipped(
    store: Store, intake: Intake, monkeypatch: pytest.MonkeyPatch
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    real = adapter.fetch_since

    async def slow(*given: Any) -> Any:
        found = await real(*given)
        await asyncio.sleep(0.3)
        if not played.written:  # after the list was made, and nobody is told of it
            played.written.append(
                written("meanwhile", "1.1", sent_at=datetime.now(UTC) - timedelta(seconds=0.2))
            )
        return found

    monkeypatch.setattr(adapter, "fetch_since", slow)
    monkeypatch.setattr("mindo.intake._OVERLAP", timedelta(0))
    await intake.catch_up("work", adapter)
    assert await kept(store) == []
    await intake.catch_up("work", adapter)

    assert await kept(store) == ["meanwhile"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
@pytest.mark.parametrize("known", [True, False], ids=["seen live before", "never seen"])
async def test_ac_007_2_direct_message_that_is_new_is_taken_in_from_the_last_look(
    store: Store, intake: Intake, known: bool
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)  # nobody has written to mindo alone yet
    await good_since(store, 60)
    if known:
        live = message("live", "2.0", -50, conversation="D1", direct=True)
        await intake.receive("work", None, live)
        played.written.append(live)
    played.direct = {"U1": "D1"}
    played.written += [
        message("long ago", "1.9", -600, conversation="D1", direct=True),
        message("while off", "2.1", -40, conversation="D1", direct=True),
    ]

    await intake.catch_up("work", adapter)

    assert await kept(store) == [*(["live"] if known else []), "while off"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_thread_that_is_gone_holds_up_nothing(store: Store, intake: Intake) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, 60)
    async with store.transaction() as connection:
        await connection.execute(
            "INSERT INTO tasks (kind, requester_key, status, thread_ref, conversation_id)"
            " SELECT 'request', 'r1', 'running', '0.1', id FROM conversations"
            " WHERE external_id = 'C1'"
        )
    played.closed = {"0.1"}
    played.written = [
        message("channel", "1.1", -30),
        message("reply", "1.2", -20, thread="1.1"),
    ]

    await intake.catch_up("work", adapter)

    assert await kept(store) == ["channel", "reply"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
@pytest.mark.parametrize(("days", "found"), [(60, ["reply"]), (30, [])])
async def test_ac_007_2_how_old_a_thread_may_be_is_a_setting(
    store: Store, days: int, found: list[str]
) -> None:
    limits = CONFIG.limits.model_copy(update={"thread_catchup_days": days})
    intake = Intake(store, HIDING, CONFIG.model_copy(update={"limits": limits}))
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, 60)
    played.written = [
        message("old", "0.1", -45 * 24 * 60),
        message("reply", "1.1", -30, thread="0.1"),
    ]

    await intake.catch_up("work", adapter)

    assert await kept(store) == found


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_channels_are_read_also_without_the_right_to_find_direct_messages(
    store: Store, intake: Intake
) -> None:
    played = Played()
    played.closed = {"direct"}
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, 60)
    played.written = [message("channel", "1.1", -30)]

    await intake.catch_up("work", adapter)

    assert await kept(store) == ["channel"]
    assert "im:read" in (await store.audited())[-1].detail["reason"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_wrong_clock_skips_nothing(store: Store, intake: Intake) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, -300)  # noted while the clock was hours ahead
    played.written = [message("m", "1.1", -1)]

    await intake.catch_up("work", adapter)
    assert await kept(store) == ["m"]
    ((ahead,),) = await rows(
        store, "SELECT max(last_good_at) > now() + interval '1 min' FROM cursors"
    )
    assert ahead is False


@pytest.mark.docker
@pytest.mark.ac("AC-007-3")
async def test_ac_007_3_same_words_at_the_same_moment_are_as_many_messages(
    store: Store, intake: Intake
) -> None:
    await asyncio.gather(*(intake.receive("work", None, message("네", f"1.{n}")) for n in range(8)))

    found = await rows(store, "SELECT ident_ordinal FROM messages ORDER BY ident_ordinal")
    assert found == [(number,) for number in range(8)]


@pytest.mark.docker
async def test_place_in_a_conversation_does_not_go_back(store: Store, intake: Intake) -> None:
    await intake.receive("work", None, message("new", "1.9", 5))
    await intake.receive("work", None, message("old", "1.1", 1))

    assert await rows(store, "SELECT last_external_id FROM cursors") == [("1.9",)]


@pytest.mark.docker
async def test_what_the_configuration_says_anew_leaves_direct_messages_watched(
    store: Store, intake: Intake
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await intake.receive("work", None, message("live", "1.0", conversation="D1", direct=True))
    await good_since(store, 60)
    only = WORK.model_copy(update={"conversations": WORK.conversations[1:2]})
    async with store.transaction() as connection:
        await outbox.register(connection, [only])  # without C1
    async with store.transaction() as connection:
        await outbox.register(connection, [WORK])  # and with it again
    played.direct = {"U1": "D1"}
    played.written = [
        message("while it was not registered", "1.1", -30),
        message("other", "1.2", -30, conversation="C2"),
        message("direct", "1.3", -30, conversation="D1", direct=True),
    ]

    await intake.catch_up("work", adapter)

    assert sorted(await kept(store)) == ["direct", "live", "other"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2", "AC-007-3")
async def test_ac_007_2_with_slack_and_connections_that_break(store: Store) -> None:
    from fakes.slack import APP, BOT, slack

    from mindo.messengers import Messengers
    from mindo.messengers.slack import Slack

    async with slack() as there:
        there.page, there.messages["C2"], there.direct = 3, [], {}
        now = int(datetime.now(UTC).timestamp())
        there._clock = now - 3_000
        old = there.write("before mindo watched")
        intake = Intake(store, HIDING, CONFIG)

        async def shortly(seconds: float) -> None:
            await asyncio.sleep(0.05)

        def begin() -> asyncio.Task[None]:
            kept_up = Messengers(
                [WORK],
                store,
                HIDING,
                lambda one, mode: Slack(BOT, APP, api=there.api),
                receive=intake.receive,
                catch_up=intake.catch_up,
                sleep=shortly,
            )
            return asyncio.create_task(kept_up.run())

        async def until(count: int) -> None:
            for _ in range(300):
                if len(await kept(store)) >= count:
                    return
                await asyncio.sleep(0.03)
            raise AssertionError(await kept(store))

        running = begin()
        while not there.sockets:  # noqa: ASYNC110
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.3)
        there._clock = now
        there.tell(there.write("live"))
        lost = there.write("lost")  # nobody is told of it
        there.tell(there.write("live reply", thread_ts=lost["ts"]))
        await until(2)
        there.push(None)  # the socket breaks
        await until(3)
        running.cancel()
        await asyncio.wait([running])

        for number in range(7):
            there.write(f"off {number}")
        there.write("off reply", thread_ts=old["ts"])
        there.direct = {"U1": "D1"}
        there.write("first direct message", "D1")
        running = begin()
        await until(12)
        await asyncio.sleep(0.3)
        running.cancel()
        await asyncio.wait([running])

    assert sorted(await kept(store)) == sorted(
        ["live", "lost", "live reply", "off reply", "first direct message"]
        + [f"off {number}" for number in range(7)]
    )


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
@pytest.mark.parametrize("closed", ["direct", "D1"])
async def test_ac_007_2_what_could_not_be_read_once_is_read_later_from_where_it_began(
    store: Store, intake: Intake, closed: str
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    await good_since(store, 60)
    played.direct = {"U1": "D1"}
    played.written = [message("direct", "1.1", -30, conversation="D1", direct=True)]
    played.closed = {closed}
    await intake.catch_up("work", adapter)
    assert await kept(store) == []

    played.closed = set()
    await intake.catch_up("work", adapter)

    assert await kept(store) == ["direct"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_direct_message_is_watched_also_after_it_was_taken_from_the_configuration(
    store: Store, intake: Intake
) -> None:
    listed = Messenger.model_validate(
        {**WORK.model_dump(exclude={"bot_token", "app_token", "conversations"}), "name": "work"}
        | {"bot_token": "${K}", "app_token": "${K}", "conversations": [{"id": "D1"}]},
        context={"env": {"K": "x"}},
    )
    for one in (listed, WORK):
        async with store.transaction() as connection:
            await outbox.register(connection, [one])

    await intake.receive("work", None, message("direct", "1.1", conversation="D1", direct=True))

    assert await kept(store) == ["direct"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_first_look_that_fails_misses_nothing_from_then_on(
    store: Store, intake: Intake
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")

    async def breaks(*given: Any) -> Any:
        raise NotConnected("gone")

    adapter.direct_conversations = breaks  # type: ignore[method-assign]
    with pytest.raises(NotConnected):
        await intake.catch_up("work", adapter)
    async with store.transaction() as connection:  # and all that was an hour ago
        await connection.execute(
            "UPDATE cursors SET last_good_at = last_good_at - interval '1 h',"
            " watched_from = watched_from - interval '1 h'"
        )
    played.written = [message("before that", "1.0", -70), message("since then", "1.1", -30)]

    await intake.catch_up("work", FakeAdapter(played, "api"))

    assert await kept(store) == ["since then"]


@pytest.mark.docker
async def test_past_of_a_conversation_that_is_new_stays_unread(
    store: Store, intake: Intake
) -> None:
    played = Played()
    adapter = FakeAdapter(played, "api")
    played.written = [message("just before", "1.0", -5)]

    for _ in range(3):
        await intake.catch_up("work", adapter)

    assert await kept(store) == []


@pytest.mark.docker
@pytest.mark.ac("AC-007-2")
async def test_ac_007_2_time_is_that_of_the_messenger(store: Store, intake: Intake) -> None:
    played = Played()
    played.ahead = timedelta(hours=-2)  # its clock, behind that of this machine
    adapter = FakeAdapter(played, "api")
    await intake.catch_up("work", adapter)
    there = datetime.now(UTC) + played.ahead + timedelta(seconds=1)
    played.written = [written("m", "1.1", sent_at=there)]

    await intake.catch_up("work", adapter)

    assert await kept(store) == ["m"]


@pytest.mark.docker
@pytest.mark.ac("AC-007-3")
async def test_ac_007_3_message_kept_by_an_earlier_version_is_known(postgres: Server) -> None:
    url = postgres.url(postgres.new_database("template0"))
    migrate(url, HIDING, files=migrations()[:2])
    opened = Store(url, HIDING)
    await opened.open()
    try:
        async with opened.transaction() as connection:
            await connection.execute(
                "INSERT INTO conversations (messenger, external_id, kind, watch)"
                " VALUES ('work', 'C1', 'channel', true)"
            )
            await connection.execute(
                "INSERT INTO messages (conversation_id, direction, external_id, ident_key,"
                " sent_at, body) VALUES (1, 'in', '1.1', 'k', now(), 'kept')"
            )
        migrate(url, HIDING)
        await Intake(opened, HIDING, CONFIG).receive("work", None, message("again", "1.1"))
        assert await kept(opened) == ["kept"]
    finally:
        await opened.close()


async def test_direct_conversations_are_listed_to_their_end() -> None:
    from fakes.slack import APP, BOT, slack

    from mindo.messengers.slack import Slack

    async with slack() as there:
        there.page = 2
        there.direct = {f"U{number}": f"D{number}" for number in range(7)}
        adapter = Slack(BOT, APP, api=there.api)
        found = await adapter.direct_conversations(["U0", "U6", "U9"])
        await adapter.close()

    assert found == {"U0": "D0", "U6": "D6"}

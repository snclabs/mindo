"""Database schema, migrations and the work record."""

import asyncio
import contextlib
import json
import random
import re
import threading
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import psycopg
import pytest
from fakes.postgres import PASSWORD, Server, server

from mindo.redact import MASK, Redactor
from mindo.store import Migration, Store, StoreError, Unsure, migrate, migrations

SOURCE = Path(__file__).parent.parent / "src" / "mindo"
DATA = Path(__file__).parent / "data"
KEY = "ghp_Zq9Kx7Lm2Pw4Rt6Yb8Nc1Vd3Hf5Jg0SaQeUi"
AWKWARD = 'p@ss/w+rd "1"=\\x&<y>'
REDACTOR = Redactor([KEY, AWKWARD, PASSWORD])


def test_ac_013_8_files_are_numbered_from_one_without_a_gap() -> None:
    assert [one.version for one in migrations()] == list(range(1, len(migrations()) + 1))


# A file that has been released is not changed: databases out there were made with it.
# A new file gets a new line here.
RELEASED = {
    1: "efc33f38ada87df7fe694d4419ef1abec89ed334305024dfd477a2899a07ff0b",
    2: "d76fca241261b569d066b3747be42576e79ba3e26548179a1b05a85ebe2fee80",
    3: "9e263a79c48bbaa8c7c2e2a57a9db06134cf728e4729849189688d73d4a28266",
    4: "14ee872e0909c980fcd7e922e63776df5c77d762772f2b86080acac61c1254c4",
    5: "a0defa0577371a49c7df3adac10a8619569efa8632a2d728ee35266d1fe3a6e9",
    6: "f9df502cce6a4f89034ac4595479a643c8eab99ad1c10afc24146398be5ddb43",
    7: "4a40025bfec2d5ebde11e898bcf6c3ae1f293a9ab72e54e22f45669343b0722a",
    8: "3edaea8b80ef21621d73e54d1293762aed3407c573bc91596087b78dbf721d32",
    9: "07577d9e21452ca2f3a33deff2226fb870704494ac8b7fc294412785a750b140",
    10: "383577da16a7b217f738768ec53de6ca30a5406cd092d74d0674df77681a8384",
}


@pytest.mark.ac("AC-013-8")
def test_ac_013_8_released_files_are_as_they_were() -> None:
    assert {one.version: one.sha256 for one in migrations()} == RELEASED


@pytest.mark.ac("AC-014-1")
def test_ac_014_1_nothing_writes_to_the_record_past_the_store() -> None:
    writes = re.compile(
        r"(?i)\b(insert\s+into|copy|update)\s+(task_events|audit_log|messages|actions)\b"
    )

    outside = [
        str(file)
        for file in SOURCE.rglob("*.py")
        if "store" not in file.relative_to(SOURCE).parts and writes.search(file.read_text("utf-8"))
    ]

    assert outside == []


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        migrate(started.url("template1"), REDACTOR)
        yield started


@pytest.fixture
def database(postgres: Server) -> str:
    """The name of a new database with the schema in it."""
    return postgres.new_database()


@pytest.fixture
def empty(postgres: Server) -> str:
    return postgres.new_database("template0")


@pytest.fixture
async def store(postgres: Server, database: str) -> AsyncIterator[Store]:
    opened = Store(postgres.url(database), REDACTOR, most_connections=4, wait_seconds=5)
    await opened.open()
    yield opened
    await opened.close()


async def new_task(store: Store) -> int:
    async with store.transaction() as connection:
        found = await connection.execute(
            "INSERT INTO tasks (kind, requester_key, status) VALUES ('request', 'r', 'running')"
            " RETURNING id"
        )
        (number,) = await found.fetchone() or (0,)
        return int(number)


def everything(url: str) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table, by column name, so that a new column does not matter."""
    with psycopg.connect(url) as connection:
        tables = connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        ).fetchall()
        return {
            name: sorted(
                connection.execute(f"SELECT to_jsonb(t)::text FROM {name} t").fetchall()  # noqa: S608
            )
            for (name,) in tables
            if name != "schema_migrations"
        }


def versions(url: str) -> list[int]:
    with psycopg.connect(url) as connection:
        found = connection.execute("SELECT version FROM schema_migrations ORDER BY version")
        return [version for (version,) in found.fetchall()]


KINDS = {
    "request": ("requester-1", {"text": "주문 현황을 정리해 줘", "conversation": "C1"}),
    "tool_call": ("mindo", {"tool": "api.orders.GET /orders", "arguments": {"query": {"p": 1}}}),
    "action": ("mindo", {"tool": "api.orders.DELETE /orders/{id}", "path": {"id": 7}}),
    "approval": ("approver-1", {"number": 12, "decision": "approved"}),
    "report": ("mindo", {"text": "끝났습니다", "files": ["주문.xlsx"], "took": 1.5, "all": True}),
}


@pytest.mark.docker
@pytest.mark.ac("AC-013-1")
@pytest.mark.parametrize("kind", KINDS)
async def test_ac_013_1_what_was_done_is_recorded_with_time_and_actor(
    store: Store, kind: str
) -> None:
    actor, payload = KINDS[kind]
    task = await new_task(store)
    before = datetime.now(UTC) - timedelta(seconds=5)

    number = await store.record(task, kind, actor, payload)

    (event,) = await store.events(task)
    assert (event.id, event.task_id, event.kind, event.actor) == (number, task, kind, actor)
    assert event.payload == payload
    assert before < event.at < datetime.now(UTC) + timedelta(seconds=5)
    assert event.at.utcoffset() == timedelta(0)


@pytest.mark.docker
@pytest.mark.ac("AC-013-1")
async def test_ac_013_1_what_belongs_to_no_task_is_recorded_too(store: Store) -> None:
    await store.audit("no_right", "모르는 사람", "C9", {"tried": "approve"})
    await store.audit("started", "mindo")

    first, second = await store.audited()
    assert (first.kind, first.actor, first.subject) == ("no_right", "모르는 사람", "C9")
    assert first.detail == {"tried": "approve"}
    assert (second.subject, second.detail) == (None, None)
    assert first.at <= second.at


@pytest.mark.docker
@pytest.mark.ac("AC-013-1")
async def test_ac_013_1_record_is_read_in_the_order_it_was_written(store: Store) -> None:
    task, other = await new_task(store), await new_task(store)

    async def writes(name: str) -> None:
        for number in range(20):
            await store.record(task, "tool_call", name, number)
            await store.record(other, "tool_call", name, number)

    await asyncio.gather(*(writes(name) for name in "abc"))

    events = await store.events(task)
    assert len(events) == 60
    assert [event.id for event in events] == sorted(event.id for event in events)
    for name in "abc":
        assert [event.payload for event in events if event.actor == name] == list(range(20))
    later = await store.events(task, after=events[9].id, most=5)
    assert later == events[10:15]


@pytest.mark.docker
@pytest.mark.ac("AC-013-1")
async def test_ac_013_1_record_and_what_it_tells_of_are_kept_together(store: Store) -> None:
    task = await new_task(store)

    with pytest.raises(ValueError, match="changed my mind"):
        async with store.transaction() as connection:
            await connection.execute("UPDATE tasks SET status = 'done' WHERE id = %s", (task,))
            await store.record_in(connection, task, "report", "mindo", "done")
            raise ValueError("changed my mind")

    assert await store.events(task) == []
    async with store.transaction() as connection:
        found = await connection.execute("SELECT status FROM tasks WHERE id = %s", (task,))
        assert await found.fetchone() == ("running",)


@pytest.mark.docker
@pytest.mark.ac("AC-013-1")
@pytest.mark.parametrize("table", ["task_events", "audit_log"])
async def test_ac_013_1_what_was_recorded_is_not_changed(store: Store, table: str) -> None:
    task = await new_task(store)
    await store.record(task, "report", "mindo", "done")
    await store.audit("started", "mindo")

    changes = (f"UPDATE {table} SET actor = 'x'", f"DELETE FROM {table}", f"TRUNCATE {table}")  # noqa: S608
    for change in changes:
        with pytest.raises(StoreError, match="only added"):
            async with store.transaction() as connection:
                await connection.execute(change.encode())

    # The clean-up of what is old enough says so, for its own transaction only.
    async with store.transaction() as connection:
        await connection.execute("SET LOCAL mindo.expiring = 'on'")
        with pytest.raises(StoreError, match="only added"):
            async with store.transaction() as other:
                await other.execute(f"DELETE FROM {table}".encode())  # noqa: S608
        await connection.execute(f"DELETE FROM {table}".encode())  # noqa: S608
    assert [*await store.events(task), *await store.audited()] == (
        await store.audited() if table == "task_events" else await store.events(task)
    )


@pytest.mark.docker
@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_no_secret_gets_into_the_record(
    store: Store, postgres: Server, database: str
) -> None:
    task = await new_task(store)
    said = {
        f"key {KEY}": [KEY, {"in": f"sent with {AWKWARD}"}, (AWKWARD,)],
        "json": json.dumps({"password": AWKWARD}),
        "address": f"https://x/?key={quote(AWKWARD, safe='')}",
        "cut": f"{KEY[:18]}...{KEY[-12:]}",
        "bytes": KEY.encode(),
    }

    await store.record(task, f"call {KEY}", f"by {KEY}", said)
    await store.audit(f"kind {KEY}", f"by {AWKWARD}", f"about {KEY}", said)
    await store.audit("long", "x" * 995 + KEY, "x" * 995 + KEY, ["y" * 999_950, KEY])

    for lead in range(999_960, 1_000_000, 6):  # shortened right in the middle of the key
        await store.record(task, "tool_result", "mindo", "y" * lead + KEY + "z" * 50)

    kept = json.dumps(everything(postgres.url(database)), ensure_ascii=False)
    assert MASK in kept
    for part in (KEY[:8], KEY[8:16], KEY[-8:], "p@ss", "p%40ss", 'rd \\"1'):
        assert part not in kept
    event = (await store.events(task))[0]
    assert event.payload["json"] == '{"password": "***"}'


@pytest.mark.docker
@pytest.mark.ac("AC-013-1")
async def test_ac_013_1_whatever_a_tool_gives_can_be_recorded(store: Store) -> None:
    class Strange:
        def __str__(self) -> str:
            raise RuntimeError("no words")

    task = await new_task(store)
    deep: Any = "end"
    for _ in range(5_000):
        deep = [deep]
    given = {
        "zero": "a\0b",
        "half a pair": "a\ud800b",
        "no number": [float("nan"), float("inf"), 1.5],
        "binary": b"\x89PNG\0\xff",
        "set": {1},
        3: datetime(2031, 1, 31, tzinfo=UTC),
        "large": 10**5_000,
        (1, 2): "a pair",
        datetime(2031, 2, 1, tzinfo=UTC): "a day",
        "strange": Strange(),
        "deep": deep,
        "none": None,
    }

    await store.record(task, "tool\0result", "min\ud800do", given)
    await store.record(task, "tool_result", "mindo", "x" * 5_000_000)
    await store.record(task, "tool_result", "mindo", {"a\0": 1})

    first, second, third = await store.events(task)
    assert (first.kind, first.actor) == ("tool␀result", "min?do")
    assert first.payload["zero"] == "a␀b"
    assert first.payload["half a pair"] == "a?b"
    assert first.payload["no number"] == ["nan", "inf", 1.5]
    assert first.payload["binary"].endswith("PNG␀�")
    assert first.payload["set"] == [1]
    assert first.payload["3"].startswith("2031-01-31")
    assert first.payload["none"] is None
    assert "a pair" in first.payload.values()
    assert "a day" in first.payload.values()
    assert set(second.payload) == {"cut"}
    assert 900_000 < len(second.payload["cut"]) <= 1_000_000
    assert third.payload == {"a␀": 1}


@pytest.mark.docker
async def test_time_is_utc_whatever_the_database_is_set_to(postgres: Server, database: str) -> None:
    postgres.run(f"ALTER DATABASE {database} SET timezone TO 'Asia/Seoul'")
    store = Store(postgres.url(database), REDACTOR)
    await store.open()
    try:
        await store.audit("started", "mindo")
        (entry,) = await store.audited()
    finally:
        await store.close()

    assert entry.at.utcoffset() == timedelta(0)
    assert abs(entry.at - datetime.now(UTC)) < timedelta(seconds=10)


@pytest.mark.docker
@pytest.mark.ac("AC-013-8")
@pytest.mark.parametrize("version", [one.version for one in migrations()])
def test_ac_013_8_nothing_of_an_earlier_version_is_lost(
    postgres: Server, empty: str, version: int
) -> None:
    url = postgres.url(empty)
    migrate(url, REDACTOR, files=migrations()[:version])
    with psycopg.connect(url) as connection:
        connection.execute((DATA / f"version_{version:04}.sql").read_bytes())
    before = everything(url)
    assert all(before.values()), [name for name, rows in before.items() if not rows]

    migrate(url, REDACTOR)
    # And with a change that has yet to come.
    coming = Migration(len(migrations()) + 1, "ALTER TABLE tasks ADD COLUMN note text;")
    migrate(url, REDACTOR, files=[*migrations(), coming])

    after = everything(url)
    for name, rows in before.items():
        # 0003 notes the messages that are there already as seen.
        more = name == "seen_keys" and version < 3
        assert len(after[name]) == len(rows) or (more and len(after[name]) > len(rows)), name
        kept = [json.loads(row) for (row,) in after[name]]
        for (row,) in rows:
            assert any(json.loads(row).items() <= now.items() for now in kept), (name, row)


@pytest.mark.docker
@pytest.mark.ac("AC-013-8")
async def test_ac_013_8_record_of_an_earlier_version_is_read(postgres: Server, empty: str) -> None:
    url = postgres.url(empty)
    migrate(url, REDACTOR, files=migrations()[:1])
    with psycopg.connect(url) as connection:
        connection.execute((DATA / "version_0001.sql").read_bytes())
    migrate(url, REDACTOR)

    store = Store(url, REDACTOR)
    await store.open()
    try:
        events = await store.events(1)
        audited = await store.audited()
    finally:
        await store.close()

    assert [(event.kind, event.actor) for event in events] == [
        ("request", "requester-1"),
        ("tool_call", "mindo"),
        ("report", "mindo"),
    ]
    assert events[0].payload == {"text": "주문 현황을 정리해 줘"}
    assert events[0].at == datetime(2026, 12, 31, 15, 0, 2, tzinfo=UTC)
    assert events[2].payload == ["끝났습니다", None, 1.5, True]
    assert [entry.kind for entry in audited] == ["no_right", "switched"]


@pytest.mark.docker
@pytest.mark.ac("AC-013-8")
def test_ac_013_8_change_that_fails_leaves_everything_as_it_was(
    postgres: Server, database: str
) -> None:
    url = postgres.url(database)
    with psycopg.connect(url) as connection:
        connection.execute((DATA / "version_0001.sql").read_bytes())
    before, last = everything(url), len(migrations())
    good = Migration(last + 1, "CREATE TABLE more (id integer);")
    bad = Migration(last + 2, "DROP TABLE egress_log; CREATE TABLE more (id integer);")

    with pytest.raises(StoreError, match=f"{last + 2:04} failed and was undone.*already exists"):
        migrate(url, REDACTOR, files=[*migrations(), good, bad])
    assert everything(url) == before | {"more": []}
    assert versions(url) == list(range(1, last + 2))

    # Also where all of the file went well and only the version could not be written down.
    taken = f"INSERT INTO schema_migrations (version, sha256) VALUES ({last + 2}, 'x');"  # noqa: S608
    almost = Migration(last + 2, "CREATE TABLE even_more (id integer);" + taken)
    with pytest.raises(StoreError, match="failed and was undone"):
        migrate(url, REDACTOR, files=[*migrations(), good, almost])
    assert everything(url) == before | {"more": []}
    assert versions(url) == list(range(1, last + 2))

    right = Migration(last + 2, "CREATE TABLE even_more (id integer);")
    assert migrate(url, REDACTOR, files=[*migrations(), good, right]) == [last + 2]
    assert everything(url) == before | {"more": [], "even_more": []}


@pytest.mark.docker
@pytest.mark.ac("AC-013-8")
def test_ac_013_8_services_that_start_together_change_the_schema_once(
    postgres: Server, empty: str
) -> None:
    done: list[Any] = []
    # Slow enough that the others arrive while it is being applied.
    slow = Migration(len(migrations()) + 1, "SELECT pg_sleep(0.5); CREATE TABLE more (id int);")

    def start() -> None:
        try:
            done.append(migrate(postgres.url(empty), REDACTOR, files=[*migrations(), slow]))
        except StoreError as error:
            done.append(error)

    services = [threading.Thread(target=start) for _ in range(4)]
    for one in services:
        one.start()
    for one in services:
        one.join(30)

    every = [one.version for one in [*migrations(), slow]]
    assert sorted(done, key=str) == [[], [], [], every] or sorted(map(len, done)) == [
        0,
        0,
        0,
        len(every),
    ]
    assert versions(postgres.url(empty)) == every


@pytest.mark.docker
@pytest.mark.ac("AC-013-8")
def test_ac_013_8_database_that_does_not_fit_is_left_alone(postgres: Server, database: str) -> None:
    url, known = postgres.url(database), migrations()
    more = Migration(len(known) + 1, "CREATE TABLE more (id integer);")
    before = everything(url)

    changed = [Migration(1, known[0].sql + " "), *known[1:], more]
    with pytest.raises(StoreError, match="another migration 0001"):
        migrate(url, REDACTOR, files=changed)
    assert everything(url) == before

    migrate(url, REDACTOR, files=[*known, more])
    before = everything(url)
    with pytest.raises(StoreError, match=f"version {more.version} .* knows {len(known)}"):
        migrate(url, REDACTOR)
    assert everything(url) == before
    with pytest.raises(StoreError, match="left out"):
        migrate(url, REDACTOR, files=[*known[1:], Migration(0, "SELECT 1"), more])


@pytest.mark.docker
async def test_database_keeps_what_the_rest_counts_on(store: Store) -> None:
    async def refused(*statements: str) -> str:
        with pytest.raises(StoreError) as error:
            async with store.transaction() as connection:
                for statement in statements:
                    await connection.execute(statement.encode())
        return str(error.value)

    async with store.transaction() as connection:
        await connection.execute((DATA / "version_0001.sql").read_bytes())
    message = (
        "INSERT INTO messages (conversation_id, direction, external_id, ident_key, ident_ordinal,"
        " sent_at) VALUES (1, 'in', {}, {}, {}, now())"
    )

    assert "unique" in await refused(message.format("'171.0001'", "'other'", 0))
    assert "unique" in await refused(message.format("'other'", "'k1'", 0))
    async with store.transaction() as connection:
        await connection.execute(message.format("NULL", "'k1'", 1).encode())
        await connection.execute(message.format("NULL", "'k1'", 2).encode())
    decided = "UPDATE approvals SET {} WHERE id = 1"
    for late in (
        "status = 'denied'",
        "status = 'approved', decided_by = 'x'",
        "decided_at = now()",
    ):
        assert "decided already" in await refused(decided.format(late))
    for other in ("what = 'x'", "args_fingerprint = 'x'", "why = NULL", "reversible = 'yes'"):
        assert "does not change" in await refused(decided.format(other))
    async with store.transaction() as connection:
        await connection.execute(decided.format("message_ref = '171.9'").encode())
    assert "unique" in await refused(
        "INSERT INTO outbox (conversation_id, body, client_tag) VALUES (1, 'x', 'tag-1')"
    )
    async with store.transaction() as connection:
        await connection.execute("UPDATE approvals SET status = 'denied' WHERE id = 2")
    assert "decided already" in await refused("UPDATE approvals SET status = 'pending'")
    assert "unique" in await refused("INSERT INTO incidents (watch_name) VALUES ('shop-health')")
    assert "check" in await refused("UPDATE outbox SET status = 'lost'")


@pytest.mark.docker
async def test_lost_connection_is_told_and_the_next_write_works(
    store: Store, postgres: Server, database: str
) -> None:
    task = await new_task(store)

    with pytest.raises(StoreError) as lost:
        async with store.transaction() as connection:
            await store.record_in(connection, task, "report", "mindo", "lost")
            postgres.break_connections(database)
            await connection.execute("SELECT 1")
    assert not isinstance(lost.value, Unsure)  # it never came to the end
    assert await store.events(task) == []

    postgres.break_connections(database)  # while nobody uses them
    await store.record(task, "report", "mindo", "kept")
    assert [event.payload for event in await store.events(task)] == ["kept"]


@pytest.mark.docker
async def test_write_whose_end_was_not_heard_of_is_told_as_unsure(
    store: Store, postgres: Server, database: str
) -> None:
    task = await new_task(store)

    with pytest.raises(Unsure, match="may have been kept or not"):
        async with store.transaction() as connection:
            await store.record_in(connection, task, "report", "mindo", "who knows")
            postgres.break_connections(database)


@pytest.mark.docker
async def test_no_free_connection_is_told_in_time(postgres: Server, database: str) -> None:
    store = Store(postgres.url(database), REDACTOR, most_connections=1, wait_seconds=0.3)
    await store.open()
    try:
        async with store.transaction():
            with pytest.raises(StoreError, match=r"within 0\.3 seconds"):
                await store.audit("started", "mindo")
        await store.audit("started", "mindo")
    finally:
        await store.close()


@pytest.mark.docker
@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize(
    "wrong", ["password", "database", "port", "no address", "bad escape", "bad port"]
)
async def test_ac_014_1_password_is_not_told_when_the_database_cannot_be_used(
    postgres: Server, database: str, wrong: str, capfd: pytest.CaptureFixture[str]
) -> None:
    other = "Wr0ng-Zq9Kx7Lm2Pw4"
    url = {
        "password": postgres.url(database, other),
        "database": postgres.url("none", PASSWORD),
        "port": f"postgresql://mindo:{other}@127.0.0.1:9/mindo",
        "no address": f"mindo {other}",
        "bad escape": f"postgresql://mindo:{other}%zz@127.0.0.1:5432/mindo",
        "bad port": f"postgresql://mindo:{other}@127.0.0.1:54x2/mindo",
    }[wrong]
    # Even through a redactor that was told of nothing.
    for redactor in (Redactor([url]), Redactor([])):
        told = []
        with pytest.raises(StoreError) as error:
            migrate(url, redactor)
        told.append(error)
        with pytest.raises(StoreError) as error:
            await Store(url, redactor, wait_seconds=1).open()
        told.append(error)
        for one in told:
            assert one.value.__cause__ is None
            assert one.value.__context__ is None
            assert not any(part in str(one.value) for part in (other, PASSWORD, "Zq9K"))
            assert "database" in str(one.value)
    assert "Zq9K" not in "".join(capfd.readouterr())


@pytest.mark.docker
@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_secret_that_the_database_repeats_is_not_told(store: Store) -> None:
    with pytest.raises(StoreError) as error:
        async with store.transaction() as connection:
            await connection.execute("SELECT %s::text::integer", (KEY,))

    assert "integer" in str(error.value)
    assert MASK in str(error.value)
    assert KEY[:8] not in str(error.value)


@pytest.mark.docker
async def test_transaction_in_which_an_error_was_passed_over_is_told_as_undone(
    store: Store,
) -> None:
    task = await new_task(store)

    with pytest.raises(StoreError, match="passed over") as error:
        async with store.transaction() as connection:
            await store.record_in(connection, task, "report", "mindo", "lost")
            with contextlib.suppress(psycopg.errors.DivisionByZero):
                await connection.execute("SELECT 1 / 0")

    assert not isinstance(error.value, Unsure)
    assert await store.events(task) == []


@pytest.mark.docker
@pytest.mark.ac("AC-013-1")
async def test_ac_013_1_entry_is_not_seen_before_an_earlier_one(store: Store) -> None:
    # Whoever reads on from the last entry it has seen would never see the earlier one.
    task, other = await new_task(store), await new_task(store)
    async with store.transaction() as slow:
        await store.record_in(slow, task, "request", "requester-1", "first")
        fast = asyncio.create_task(store.record(task, "report", "mindo", "second"))
        await store.record(other, "report", "mindo", "another task does not wait")
        await asyncio.sleep(0.3)
        assert await store.events(task) == []
    await fast

    assert [event.payload for event in await store.events(task)] == ["first", "second"]


@pytest.mark.docker
async def test_database_that_says_nothing_is_told_in_time(postgres: Server, database: str) -> None:
    store = Store(postgres.url(database), REDACTOR, answer_seconds=0.5)
    await store.open()
    clock = asyncio.get_running_loop().time
    try:
        task = await new_task(store)
        with pytest.raises(StoreError) as before:
            async with store.transaction() as connection:
                with postgres.silent():
                    started = clock()
                    await connection.execute("SELECT 1")
        assert "did not answer within 0.5 seconds" in str(before.value)
        assert not isinstance(before.value, Unsure)
        assert clock() - started < 15

        with pytest.raises(TimeoutError, match="of my own"):
            async with store.transaction():
                raise TimeoutError("of my own")
        await store.record(task, "report", "mindo", "it is back")
    finally:
        await store.close()


@pytest.mark.docker
async def test_refusal_at_the_end_is_not_told_as_unsure(store: Store) -> None:
    async with store.transaction() as connection:
        await connection.execute("CREATE TABLE one (id int UNIQUE DEFERRABLE INITIALLY DEFERRED)")

    with pytest.raises(StoreError, match=r"refused.*unique") as error:
        async with store.transaction() as connection:
            await connection.execute("INSERT INTO one VALUES (1), (1)")

    assert not isinstance(error.value, Unsure)


@pytest.mark.docker
async def test_mistake_in_a_statement_is_not_told_as_a_wrong_address(store: Store) -> None:
    with pytest.raises(StoreError, match="placeholder"):
        async with store.transaction() as connection:
            await connection.execute("SELECT %s, %s", (1,))


@pytest.mark.docker
def test_service_does_not_wait_for_ever_to_change_the_schema(
    postgres: Server, database: str
) -> None:
    with psycopg.connect(postgres.url(database)) as other:
        other.execute("SELECT pg_advisory_lock(%s)", (0x6D696E646F,))
        with pytest.raises(StoreError, match="lock timeout"):
            migrate(postgres.url(database), REDACTOR, lock_seconds=0.2)


@pytest.mark.docker
async def test_old_task_can_be_removed_with_its_sandbox(store: Store) -> None:
    task = await new_task(store)
    async with store.transaction() as connection:
        await connection.execute(
            "INSERT INTO sandboxes (task_id, proxy_user, proxy_secret_hash) VALUES (%s, 'u', 'h')",
            (task,),
        )
        await connection.execute("DELETE FROM tasks WHERE id = %s", (task,))
        found = await connection.execute("SELECT count(*) FROM sandboxes")
        assert await found.fetchone() == (0,)


@pytest.mark.docker
async def test_transaction_holds_together_also_after_one_was_cancelled(
    postgres: Server, database: str
) -> None:
    # A connection that is left in autocommit keeps every statement on its own.
    store = Store(postgres.url(database), REDACTOR, most_connections=2)
    await store.open()
    task = await new_task(store)
    rng = random.Random(1)

    async def half(number: int) -> None:
        async with store.transaction() as connection:
            await store.record_in(connection, task, "report", "mindo", number)
            await store.record_in(connection, task, "report", "mindo", number)
            if number % 3 == 0:
                raise ValueError("undone")

    try:
        for number in range(400):
            work = asyncio.create_task(half(number))
            await asyncio.sleep(rng.random() * 0.004)
            if rng.random() < 0.5:
                work.cancel()
            await asyncio.wait([work])
        kept = [event.payload for event in await store.events(task)]
    finally:
        await store.close()

    assert kept
    assert all(kept.count(number) == 2 and number % 3 for number in set(kept))


@pytest.mark.docker
async def test_no_connection_is_ever_switched_to_autocommit(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(self: Any, value: bool) -> None:
        raise AssertionError("switched to autocommit")

    monkeypatch.setattr(psycopg.AsyncConnection, "set_autocommit", refused)

    for _ in range(3):
        await store.audit("started", "mindo")

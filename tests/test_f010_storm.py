"""Sending through a storm: faults at random, and nothing lost, doubled or out of order."""

import asyncio
import random
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fakes.postgres import Server, server
from fakes.slack import APP, BOT, Slack, slack

from mindo.config.model import Messenger
from mindo.messengers import outbox
from mindo.messengers.sender import Sender
from mindo.messengers.slack import Slack as Adapter
from mindo.redact import Redactor
from mindo.store import Store, migrate

NOTHING = Redactor([])
WORK = Messenger.model_validate(
    {
        "name": "work",
        "kind": "slack",
        "bot_token": "${K}",
        "app_token": "${K}",
        "conversations": [{"id": "C1"}],
    },
    context={"env": {"K": "x"}},
)
HARMLESS = ("auth.test", "apps.connections.open")


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        migrate(started.url("template1"), NOTHING)
        yield started


def stormy(there: Slack, rng: random.Random) -> None:
    """From now on two calls in five goes wrong in one way or another."""
    real = there._http

    def answer(scope: Any, raw: bytes) -> Any:
        method = scope["path"].rpartition("/")[2]
        if method in HARMLESS or rng.random() > 0.4:
            return real(scope, raw)
        if method == "files.completeUploadExternal" and rng.random() < 0.4:
            there.drops_files = True
            return real(scope, raw)
        match rng.choice(["wait", "gone", "error", "lost", "lost"]):
            case "wait":
                return 429, {"retry-after": "1"}, {}
            case "gone":
                return 503, {}, {}
            case "error" if "/upload/" not in scope["path"]:
                return 200, {}, {"ok": False, "error": "internal_error"}
        real(scope, raw)  # it is done, and nobody is told
        return 503, {}, {}

    there._http = answer  # type: ignore[method-assign]


@pytest.mark.docker
@pytest.mark.parametrize("seed", range(20))
async def test_messages_and_files_come_through_a_storm_once_and_in_order(
    postgres: Server, tmp_path: Path, seed: int
) -> None:
    rng = random.Random(seed)
    store = Store(postgres.url(postgres.new_database()), NOTHING)
    await store.open()
    try:
        async with slack() as there:
            there._clock = int(datetime.now(UTC).timestamp())
            there.page = rng.choice([3, 200])
            root = there.write("root")["ts"]
            expected: list[str] = []
            async with store.transaction() as connection:
                number = (await outbox.register(connection, [WORK]))["work", "C1"]
                for turn in range(5):
                    pieces = [f"{turn}{letter}" * 1_700 for letter in "abc"[: rng.randint(1, 3)]]
                    files = []
                    if rng.random() < 0.6:
                        file = tmp_path / str(turn) / "result.xlsx"  # always the same name
                        file.parent.mkdir()
                        file.write_text(f"file {turn}")
                        files = [str(file)]
                    body = "\n".join(pieces)
                    await outbox.put(connection, NOTHING, number, body, thread=root, files=files)
                    expected += [*pieces, *(f"file {turn}" for _ in files)]
            stormy(there, rng)

            waiting = 1
            for _ in range(400):
                adapter = Adapter(BOT, APP, api=there.api)
                await adapter.connect()
                sender = Sender(store, NOTHING, lambda name, adapter=adapter: adapter)  # type: ignore[misc]
                sending = asyncio.create_task(sender.send_due())
                if rng.random() < 0.3:  # mindo is stopped, wherever it is
                    await asyncio.wait([sending], timeout=rng.random() * 0.05)
                    sending.cancel()
                await asyncio.wait([sending])
                await adapter.close()
                async with store.transaction() as connection:
                    await connection.execute(
                        "UPDATE outbox SET not_before = NULL, attempts = 0 WHERE status = 'pending'"
                    )
                    found = await connection.execute(
                        "SELECT count(*) FROM outbox WHERE status <> 'sent'"
                    )
                    (waiting,) = await found.fetchone() or (0,)
                if not waiting:
                    break

            came: list[str] = []
            for one in there.messages["C1"][1:]:
                files = [
                    there.uploads[file["id"]]["content"].decode() for file in one.get("files", [])
                ]
                came += files or [one["text"]]
    finally:
        await store.close()

    assert waiting == 0
    assert [one[:8] for one in came] == [one[:8] for one in expected]
    assert came == expected

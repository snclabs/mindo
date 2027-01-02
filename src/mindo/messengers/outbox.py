"""Conversations as the database knows them, and messages that wait to be sent."""

import json
import uuid
from collections.abc import Sequence

import psycopg

from mindo.config.model import Messenger
from mindo.redact import Redactor
from mindo.store import storable

LONGEST_BODY = 40_000


async def register(
    connection: psycopg.AsyncConnection, messengers: Sequence[Messenger]
) -> dict[tuple[str, str], int]:
    """Bring the conversations up to date with the configuration.

    Gives the number of each by the messenger and its ID there (or its name on screen).
    One that is not registered any more keeps its history and is not watched.
    """
    await connection.execute(
        "UPDATE conversations SET watch = false, report = false WHERE kind <> 'dm'"
    )
    numbers: dict[tuple[str, str], int] = {}
    on_screen: dict[tuple[str, str], int] = {}
    for messenger in messengers:
        for one in messenger.conversations:
            key = "(messenger, external_id)"
            if one.id is None:
                key = "(messenger, screen_name) WHERE external_id IS NULL"
            found = await connection.execute(
                (  # The key is one of the two above.
                    "INSERT INTO conversations AS c (messenger, external_id, screen_name, kind,"  # noqa: S608
                    " watch, report, trust_by_conversation, approver)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
                    f" ON CONFLICT {key} DO UPDATE SET screen_name = EXCLUDED.screen_name,"
                    " kind = EXCLUDED.kind, watch = EXCLUDED.watch, report = EXCLUDED.report,"
                    " trust_by_conversation = EXCLUDED.trust_by_conversation,"
                    " approver = EXCLUDED.approver RETURNING c.id"
                ).encode(),
                (
                    messenger.name,
                    one.id,
                    one.screen_name,
                    one.kind,
                    one.watch,
                    one.report,
                    one.trust_by_conversation,
                    one.approver,
                ),
            )
            (number,) = await found.fetchone() or (0,)
            if one.id is not None:
                numbers[messenger.name, one.id] = int(number)
            if one.screen_name is not None:
                on_screen[messenger.name, one.screen_name] = int(number)
    # Of one that is registered again later, what was written in between is not read.
    await connection.execute(
        "UPDATE cursors SET last_good_at = NULL, watched_from = NULL FROM conversations c"
        " WHERE c.id = conversation_id AND NOT c.watch"
    )
    # An ID is what it is; a name on the screen may be the same as the ID of another.
    return on_screen | numbers


async def put(
    connection: psycopg.AsyncConnection,
    redactor: Redactor,
    conversation: int,
    body: str,
    *,
    thread: str | None = None,
    task: int | None = None,
    files: Sequence[str] = (),
    approval: int | None = None,
) -> int:
    """Add a message to those that wait to be sent; gives its number. approval is the one it
    asks for."""
    shown = storable(redactor.head(body, LONGEST_BODY))
    found = await connection.execute(
        "INSERT INTO outbox (task_id, conversation_id, thread_ref, body, files, client_tag,"
        " approval_id) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s) RETURNING id",
        (task, conversation, thread, shown, json.dumps(list(files)), uuid.uuid4().hex, approval),
    )
    (number,) = await found.fetchone() or (0,)
    return int(number)

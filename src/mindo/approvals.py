"""Approvals: asking for one, telling what is an answer to it, and letting it run out.

An approval is for one call and nothing else. It is decided once, by the first approver who
answers in the agreed words, and is used up when the call begins. What an approver reads of
the call was written by the execution layer; the LLM only gives its reasons, which are shown
as that.
"""

import logging
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg

from mindo import messages
from mindo.messengers import outbox
from mindo.queue import back_in_line
from mindo.redact import Redactor
from mindo.store import Store, storable
from mindo.tasks import UNFINISHED, TaskStatus
from mindo.tools import Outcome, plainly
from mindo.words import approval_answer, may_be_meant_to_approve

_LOG = logging.getLogger(__name__)
# More than this nobody reads to its end, and it has to be seen whole to be approved.
LONGEST_WHAT = 6_000
_LONGEST_WHY = 500
# Letters that are written from right to left move what stands beside them.
_MOVES_OTHERS = ("R", "AL", "AN")


# When it was over that an approval a could be answered. Empty while nobody can have seen it
# yet; where it will never get anywhere, it counts from when it was asked for.
_ENDS = """(CASE
    WHEN EXISTS (SELECT 1 FROM outbox o WHERE o.approval_id = a.id AND o.status = 'sent')
        THEN (SELECT min(o.sent_at) FROM outbox o
            WHERE o.approval_id = a.id AND o.status = 'sent')
    WHEN NOT EXISTS (SELECT 1 FROM outbox o
            WHERE o.approval_id = a.id AND o.status = 'pending') THEN a.requested_at
    END + make_interval(hours => a.hours))"""


# The same by the clock of the messenger, for what was written there.
_ENDS_THERE = _ENDS.replace("o.sent_at", "o.sent_there")


@dataclass(frozen=True)
class Standing:
    """How it stands with the approval of a call."""

    id: int
    number: int
    reply: int
    call: str
    fingerprint: str
    status: str
    used: bool


def what_is_read(outcome: Outcome) -> str:
    """What an approver is shown of the call, to the letter: it is this that has to be short
    enough to be read."""
    return storable(as_read(outcome.what or ""))


def as_read(text: str) -> str:
    """The text so that an approver reads what is there, in the order in which it is there."""
    shown = []
    for char in text:
        if unicodedata.bidirectional(char) in _MOVES_OTHERS:
            code = ord(char)
            shown.append(f"{chr(92)}u{code:04x}" if code <= 0xFFFF else f"{chr(92)}U{code:08x}")
        else:
            shown.append(char)
    return "".join(shown)


async def last_of(connection: psycopg.AsyncConnection, task: int) -> Standing | None:
    """The approval that was asked for last in a task."""
    found = await connection.execute(
        "SELECT id, number, reply_event, call_id, args_fingerprint, status, used_at IS NOT NULL"
        " FROM approvals WHERE task_id = %s AND reply_event IS NOT NULL ORDER BY id DESC LIMIT 1",
        (task,),
    )
    row = await found.fetchone()
    return None if row is None else Standing(*row)


async def was_refused(connection: psycopg.AsyncConnection, task: int, fingerprint: str) -> bool:
    """Whether nobody wanted this very call in this task before, and nobody has written
    anything since that could change that."""
    found = await connection.execute(
        "SELECT 1 FROM approvals a WHERE a.task_id = %s AND a.args_fingerprint = %s"
        " AND a.status IN ('denied', 'expired') AND NOT EXISTS (SELECT 1 FROM task_events e"
        " WHERE e.task_id = a.task_id AND e.kind = 'reply' AND e.at > a.decided_at)",
        (task, fingerprint),
    )
    return await found.fetchone() is not None


async def _direct_with(
    connection: psycopg.AsyncConnection, approvers: Collection[str], near: int | None
) -> list[int]:
    """The conversations that mindo has with each of these alone: in the messenger of the
    conversation near where there is one, or else wherever there is one."""
    found = await connection.execute(
        "SELECT c.id, c.person, c.messenger = (SELECT messenger FROM conversations WHERE id = %s)"
        " FROM conversations c WHERE c.kind = 'dm' AND c.watch AND c.person = ANY(%s)"
        " ORDER BY c.id",
        (near, list(approvers)),
    )
    rows = await found.fetchall()
    with_one_near = {person for _, person, is_near in rows if is_near}
    return [int(one) for one, person, is_near in rows if is_near or person not in with_one_near]


async def ask_in(
    connection: psycopg.AsyncConnection,
    redactor: Redactor,
    task: int,
    reply: int,
    call: str,
    tool: str,
    outcome: Outcome,
    why: str,
    *,
    approvers: Collection[str],
    hours: int,
    external: bool = False,
) -> int | None:
    """Ask the approvers whether this call may run: in the thread of the task, and each of
    them alone. Gives the number of the approval; None when there is nowhere to ask."""
    found = await connection.execute(
        "SELECT conversation_id, thread_ref, requester_key FROM tasks WHERE id = %s", (task,)
    )
    where, thread, requester = await found.fetchone() or (None, None, "")
    direct = [one for one in await _direct_with(connection, approvers, where) if one != where]
    found = await connection.execute(
        "SELECT 1 FROM conversations WHERE id = %s"
        " AND (kind = 'channel' OR person = ANY(%s) OR approver = ANY(%s))",
        (where, list(approvers), list(approvers)),
    )
    if await found.fetchone() is None and not direct:
        return None  # whoever asked would be the only one to see it
    found = await connection.execute(
        "SELECT 1 FROM approvals a JOIN tasks t ON t.id = a.task_id"
        " WHERE t.conversation_id = %s AND t.thread_ref = %s LIMIT 1",
        (where, thread),
    )
    first = await found.fetchone() is None
    what = what_is_read(outcome)
    reasons = storable(as_read(plainly(" ".join(redactor.head(why, _LONGEST_WHY).split()))))
    found = await connection.execute(
        "INSERT INTO approvals (kind, task_id, what, why, reversible, args_fingerprint,"
        " reply_event, call_id, tool, hours, requested_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())"
        " RETURNING id, number",
        (
            "external_access" if external else "action",
            task,
            what,
            reasons,
            outcome.reversible or "unknown",
            outcome.fingerprint,
            reply,
            call,
            tool,
            hours,
        ),
    )
    approval, number = await found.fetchone() or (0, 0)
    places = [] if where is None else [(int(where), thread)]
    for conversation, under in [*places, *((one, None) for one in direct)]:
        text = messages.approval_wanted(
            number,
            task,
            requester,
            what,
            reasons,
            outcome.reversible or "unknown",
            hours,
            without_number=first and conversation == where,
        )
        await outbox.put(
            connection,
            redactor,
            conversation,
            text,
            thread=under,
            task=task,
            approval=int(approval),
        )
    return int(number)


async def use_in(
    connection: psycopg.AsyncConnection, approval: int, task: int, fingerprint: str
) -> bool:
    """The call begins that was approved. Gives False when it was not, or has begun before."""
    found = await connection.execute(
        "UPDATE approvals SET used_at = clock_timestamp() WHERE id = %s AND task_id = %s"
        " AND args_fingerprint = %s AND status = 'approved' AND used_at IS NULL RETURNING id",
        (approval, task, fingerprint),
    )
    return await found.fetchone() is not None


async def _close_in(
    connection: psycopg.AsyncConnection, approval: int, status: str, by: str
) -> None:
    await connection.execute(
        "UPDATE approvals SET status = %s, decided_at = clock_timestamp(), decided_by = %s"
        " WHERE id = %s AND status = 'pending'",
        (status, by, approval),
    )
    # Nobody needs to be asked any more.
    await connection.execute(
        "UPDATE outbox SET status = 'dropped' WHERE approval_id = %s AND status = 'pending'"
        " AND intent_at IS NULL",
        (approval,),
    )


async def withdraw_in(connection: psycopg.AsyncConnection, task: int, by: str) -> None:
    """The task is at its end: what it asked for is not done any more, whoever answers."""
    found = await connection.execute(
        "SELECT id FROM approvals WHERE task_id = %s AND status = 'pending' FOR UPDATE", (task,)
    )
    for (approval,) in await found.fetchall():
        await _close_in(connection, int(approval), "withdrawn", by)


async def waiting_in(connection: psycopg.AsyncConnection, task: int) -> tuple[int | None] | None:
    """The number of the approval that a task waits for: without it, as long as it was not
    sent to anybody. None where it waits for none."""
    found = await connection.execute(
        "SELECT CASE WHEN EXISTS (SELECT 1 FROM outbox o WHERE o.approval_id = a.id"
        " AND o.status = 'sent') THEN a.number END FROM approvals a"
        " WHERE a.task_id = %s AND a.status = 'pending' ORDER BY a.id DESC LIMIT 1",
        (task,),
    )
    row = await found.fetchone()
    return None if row is None else (row[0],)


@dataclass(frozen=True)
class _Meant:
    """What an answer is about: an approval, or what to say when it is not clear which."""

    approval: int | None = None
    say: str = ""


async def _meant(
    connection: psycopg.AsyncConnection,
    conversation: int,
    thread: str,
    sent_at: datetime,
    number: int | None,
    may_approve: bool,
) -> _Meant | None:
    """Which approval is meant by an answer that was written here; None when it is no answer
    to any.

    Where mindo has asked something in this thread, a word that settles no approval is an
    answer to that."""
    found = await connection.execute(
        "SELECT id, status FROM tasks WHERE conversation_id = %s AND thread_ref = %s"
        " AND status = ANY(%s) ORDER BY id DESC LIMIT 1",
        (conversation, thread, [str(one) for one in UNFINISHED]),
    )
    now = await found.fetchone()
    asked = now is not None and now[1] == TaskStatus.WAITING_ANSWER
    found = await connection.execute(
        "SELECT kind, messenger FROM conversations WHERE id = %s", (conversation,)
    )
    kind, messenger = await found.fetchone() or ("", "")
    alone = kind == "dm"
    # Every approval that was ever asked for in this thread, and whether that was to be read
    # here before this was written.
    found = await connection.execute(
        "SELECT a.id, a.number, a.status, a.task_id, EXISTS (SELECT 1 FROM outbox o"
        " WHERE o.approval_id = a.id AND o.conversation_id = t.conversation_id"
        " AND o.sent_there <= %s) FROM approvals a JOIN tasks t ON t.id = a.task_id"
        " WHERE t.conversation_id = %s AND t.thread_ref = %s ORDER BY a.id",
        (sent_at, conversation, thread),
    )
    here = await found.fetchall()
    waiting = [row for row in here if row[2] == "pending"]
    if number is not None:
        found = await connection.execute(
            "SELECT a.id, a.status, EXISTS (SELECT 1 FROM outbox o"
            " JOIN conversations c ON c.id = o.conversation_id"
            " WHERE o.approval_id = a.id AND c.messenger = %s AND o.sent_there <= %s)"
            " FROM approvals a WHERE a.number = %s AND a.task_id IS NOT NULL",
            (messenger, sent_at, number),
        )
        row = await found.fetchone()
        if asked and not (alone and may_approve and row and row[1] == "pending"):
            return None
        if row is None:
            return _Meant(say=messages.no_such_approval(number)) if alone or waiting else None
        if not alone and number not in {one[1] for one in here}:
            return _Meant(say=messages.not_approved_here(number))
        if row[1] == "pending" and not row[2]:
            return _Meant(say=messages.not_asked_yet())
        return _Meant(int(row[0]))
    if waiting:
        # Without a number it is clear which is meant only where there never was another one:
        # the word may have been written for that, however soon this one came after it.
        if not any(row[4] for row in waiting):
            return _Meant(say=messages.not_asked_yet())
        if len(here) == 1:
            return _Meant(int(here[0][0]))
        return _Meant(say=messages.approve_by_number([int(row[1]) for row in waiting if row[4]]))
    if asked:
        return None
    # What is worked on here now may be another task than that which was approved.
    if here and (now is None or now[0] == here[-1][3]):
        return _Meant(int(here[-1][0]))  # said once more
    if here or not alone:
        return None
    numbers = await _asked_alone(connection, conversation, sent_at)
    if numbers:
        return _Meant(say=messages.approve_by_number(numbers))
    return None if now is not None else _Meant(say=messages.nothing_to_approve())


async def _asked_alone(
    connection: psycopg.AsyncConnection, conversation: int, sent_at: datetime
) -> list[int]:
    """The numbers of the approvals that somebody was asked for here, and that still wait."""
    found = await connection.execute(
        "SELECT DISTINCT a.number FROM approvals a JOIN outbox o ON o.approval_id = a.id"
        " JOIN conversations c ON c.id = o.conversation_id WHERE c.kind = 'dm' AND c.id = %s"
        " AND a.status = 'pending' AND o.sent_there <= %s ORDER BY a.number",
        (conversation, sent_at),
    )
    return [int(row[0]) for row in await found.fetchall()]


async def is_about_one(
    connection: psycopg.AsyncConnection,
    conversation: int,
    thread: str,
    sent_at: datetime,
    body: str,
) -> bool:
    """Whether a message answers an approval that was asked for."""
    answer = approval_answer(body)
    if answer is None:
        return False
    meant = await _meant(connection, conversation, thread, sent_at, answer[1], False)
    return meant is not None


async def answer_in(
    connection: psycopg.AsyncConnection,
    store: Store,
    redactor: Redactor,
    *,
    conversation: int,
    thread: str,
    sender: str,
    may_approve: bool,
    sent_at: datetime,
    body: str,
) -> str | None:
    """See to a message that answers an approval. Gives what to say to it, which may be
    nothing; None when it is no such answer."""
    answer = approval_answer(body)
    if answer is None:
        return await _not_to_the_letter(
            connection, conversation, thread, may_approve, sent_at, body
        )
    approve, number = answer
    meant = await _meant(connection, conversation, thread, sent_at, number, may_approve)
    if meant is None:
        return None
    if not may_approve:
        await store.audit_in(connection, "no_right", sender, "approval", {"said": body.strip()})
        return messages.no_right_to_approve()
    if meant.approval is None:
        return meant.say
    place = (conversation, thread)
    return await _decide(
        connection, store, redactor, meant.approval, approve, sender, place, sent_at
    )


async def _not_to_the_letter(
    connection: psycopg.AsyncConnection,
    conversation: int,
    thread: str,
    may_approve: bool,
    sent_at: datetime,
    body: str,
) -> str | None:
    """Of an approver who is alone with mindo, and who seems to believe that this approves
    something: it does not, and it is no request for work either."""
    if not may_approve or not may_be_meant_to_approve(body):
        return None
    found = await connection.execute(
        "SELECT 1 FROM tasks t WHERE t.status = ANY(%s) AND (t.conversation_id = %s"
        " AND t.thread_ref = %s OR t.id IN (SELECT o.task_id FROM outbox o"
        " WHERE o.approval_id IS NOT NULL AND o.conversation_id = %s AND o.external_id = %s))",
        ([str(one) for one in UNFINISHED], conversation, thread, conversation, thread),
    )
    if await found.fetchone() is not None:
        return None  # it is a word to that task, which is told what it waits for
    numbers = await _asked_alone(connection, conversation, sent_at)
    return messages.not_to_the_letter(numbers) if numbers else None


async def _decide(
    connection: psycopg.AsyncConnection,
    store: Store,
    redactor: Redactor,
    approval: int,
    approve: bool,
    by: str,
    place: tuple[int, str],
    sent_at: datetime,
) -> str:
    # The task first and what belongs to it then, as its worker does.
    found = await connection.execute(
        "SELECT t.id, t.conversation_id, t.thread_ref, t.status FROM tasks t"
        " JOIN approvals a ON a.task_id = t.id WHERE a.id = %s FOR NO KEY UPDATE OF t",
        (approval,),
    )
    task, where, thread, status = await found.fetchone() or (0, None, None, "")
    found = await connection.execute(
        f"SELECT a.number, a.status, a.decided_by, a.hours, coalesce(%s > {_ENDS_THERE}, false)"  # noqa: S608
        " FROM approvals a WHERE a.id = %s FOR UPDATE".encode(),
        (sent_at, approval),
    )
    number, before, decided_by, hours, too_late = await found.fetchone() or (0, "", None, 0, True)
    if before != "pending" or status != TaskStatus.WAITING_APPROVAL:
        return messages.decided_already(number, before, decided_by)
    if too_late:  # also when nobody has come round yet to let it run out
        await _expire_in(
            connection, store, redactor, (approval, number, hours, task, where, thread)
        )
        over = messages.decided_already(number, "expired", None)
        return "" if (where, thread) == place else over
    decision = "approved" if approve else "denied"
    await _close_in(connection, approval, decision, by)
    await back_in_line(connection, task, TaskStatus.WAITING_APPROVAL)
    noted = {"number": number, "decision": decision}
    await store.record_in(connection, task, "approval", by, noted)
    said = messages.decided(number, approve, by)
    if where is not None:
        await outbox.put(connection, redactor, where, said, thread=thread, task=task)
    return "" if (where, thread) == place else said


async def _expire_in(
    connection: psycopg.AsyncConnection, store: Store, redactor: Redactor, row: Sequence[Any]
) -> None:
    approval, number, hours, task, where, thread = row
    await _close_in(connection, approval, "expired", "mindo")
    await back_in_line(connection, task, TaskStatus.WAITING_APPROVAL)
    noted = {"number": number, "decision": "expired"}
    await store.record_in(connection, task, "approval", "mindo", noted)
    text = messages.nobody_approved(number, hours)
    if where is None:
        _LOG.error("task %s has nowhere to say: %s", task, text)
    else:
        await outbox.put(connection, redactor, where, text, thread=thread, task=task)


_ASKED_BEFORE = f"""
SELECT a.id, a.number, a.hours, t.id, t.conversation_id, t.thread_ref
FROM approvals a JOIN tasks t ON t.id = a.task_id
WHERE a.status = 'pending' AND t.status = 'waiting_approval'
    AND {_ENDS} < clock_timestamp()
    AND NOT EXISTS (SELECT 1 FROM outbox o JOIN conversations c ON c.id = o.conversation_id
        WHERE o.approval_id = a.id AND NOT c.messenger = ANY(%(messengers)s))
    AND NOT EXISTS (SELECT 1 FROM outbox o JOIN messages m
        ON m.conversation_id = o.conversation_id AND m.triage = 'pending'
        AND (o.thread_ref IS NULL OR m.thread_ref = o.thread_ref) WHERE o.approval_id = a.id)
"""  # noqa: S608


async def expire(store: Store, redactor: Redactor, messengers: Collection[str]) -> int:
    """What nobody has approved for so long is not done any more: the task goes on without
    it. Gives how many there were.

    messengers are those that are connected and where everything was read that was written
    while they were not: an answer may be among that.
    """
    given: dict[str, Any] = {"messengers": list(messengers)}
    async with store.transaction() as connection:
        found = await connection.execute(_ASKED_BEFORE.encode(), given)
        waiting = [int(row[0]) for row in await found.fetchall()]
    expired = 0
    for approval in waiting:
        async with store.transaction() as connection:
            # An answer may just have come: then it is that which counts.
            found = await connection.execute(
                f"{_ASKED_BEFORE} AND a.id = %(id)s FOR NO KEY UPDATE OF t SKIP LOCKED".encode(),
                given | {"id": approval},
            )
            row = await found.fetchone()
            if row is None:
                continue
            await _expire_in(connection, store, redactor, row)
        expired += 1
    return expired

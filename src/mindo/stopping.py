"""Ending a task before it is done: because somebody says so, or because nobody answers."""

import logging
from collections.abc import Collection

import psycopg

from mindo import approvals, messages, progress
from mindo.messengers import outbox
from mindo.redact import Redactor
from mindo.store import Store
from mindo.tasks import TaskStatus

_LOG = logging.getLogger(__name__)


async def stop_in(
    connection: psycopg.AsyncConnection, store: Store, task: int, by: str
) -> str | None:
    """Somebody who may do so wants a task to stop. Gives what to say to that; None when the
    task is over already. The row of the task has to be locked.

    One that a worker is at work on is stopped by that worker before it begins anything
    more. Any other one is at its end with this.
    """
    found = await connection.execute("SELECT status FROM tasks WHERE id = %s", (task,))
    row = await found.fetchone()
    status = None if row is None else TaskStatus(row[0])
    if status is TaskStatus.RUNNING:
        await connection.execute(
            "UPDATE tasks SET stop_requested_at = coalesce(stop_requested_at, clock_timestamp()),"
            " stop_requested_by = coalesce(stop_requested_by, %s) WHERE id = %s",
            (by, task),
        )
        return messages.will_stop()
    if status in (None, TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED):
        return None
    await connection.execute(
        "UPDATE tasks SET status = %s, stop_requested_at = clock_timestamp(),"
        " stop_requested_by = %s, updated_at = clock_timestamp() WHERE id = %s",
        (str(TaskStatus.CANCELLED), by, task),
    )
    await approvals.withdraw_in(connection, task, by)
    await store.record_in(connection, task, "stopped", by, {"was": str(status)})
    return messages.stopped(await progress.so_far(connection, task))


async def let_go_on_in(connection: psycopg.AsyncConnection, task: int) -> bool:
    """A task that has reached a limit may use as much again. Gives whether it waited for
    that. The row of the task has to be locked."""
    found = await connection.execute(
        "UPDATE tasks SET status = %s, steps_before = steps_used, seconds_before = active_seconds,"
        " tokens_before = tokens_used, told_waiting_at = NULL,"
        " updated_at = clock_timestamp() WHERE id = %s AND status = %s RETURNING id",
        (str(TaskStatus.QUEUED), task, str(TaskStatus.AT_LIMIT)),
    )
    return await found.fetchone() is not None


# What mindo has asked last, and when it got there. What was not sent yet nobody can answer;
# what will never be sent is as old as the question.
_ASKED_BEFORE = """
SELECT t.id, t.conversation_id, t.thread_ref
FROM tasks t LEFT JOIN conversations c ON c.id = t.conversation_id
WHERE t.status = ANY(%(waiting)s)
    AND (t.conversation_id IS NULL OR c.messenger = ANY(%(messengers)s))
    AND (SELECT max(e.at) FROM task_events e WHERE e.task_id = t.id
            AND e.kind IN ('moved', 'question', 'limit'))
        < clock_timestamp() - make_interval(hours => %(hours)s)
    AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.task_id = t.id AND (o.status = 'pending'
        OR o.sent_at >= clock_timestamp() - make_interval(hours => %(hours)s)))
    AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = t.conversation_id
        AND m.thread_ref = t.thread_ref AND m.triage = 'pending')
"""


async def expire_questions(
    store: Store, redactor: Redactor, messengers: Collection[str], hours: int
) -> int:
    """Call off the tasks whose question nobody has answered for so long. Gives how many
    there were.

    messengers are those that are connected and where everything was read that was written
    while they were not: an answer may be among that.
    """
    given = {
        "waiting": [str(TaskStatus.WAITING_ANSWER), str(TaskStatus.AT_LIMIT)],
        "messengers": list(messengers),
        "hours": hours,
    }
    async with store.transaction() as connection:
        found = await connection.execute(_ASKED_BEFORE.encode(), given)
        tasks = [int(row[0]) for row in await found.fetchall()]
    expired = 0
    for task in tasks:
        async with store.transaction() as connection:
            # An answer may just have come: then it is that which counts.
            found = await connection.execute(
                f"{_ASKED_BEFORE} AND t.id = %(task)s FOR NO KEY UPDATE OF t SKIP LOCKED".encode(),
                given | {"task": task},
            )
            row = await found.fetchone()
            if row is None:
                continue
            await connection.execute(
                "UPDATE tasks SET status = %s, updated_at = clock_timestamp() WHERE id = %s",
                (str(TaskStatus.CANCELLED), task),
            )
            await store.record_in(connection, task, "expired", "mindo", {"hours": hours})
            text = messages.nobody_answered(hours, await progress.so_far(connection, task))
            if row[1] is None:
                _LOG.error("task %s has nowhere to say: %s", task, text)
            else:
                await outbox.put(connection, redactor, row[1], text, thread=row[2], task=task)
        expired += 1
    return expired

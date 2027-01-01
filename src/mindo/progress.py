"""How it stands with tasks, for whoever asks in a messenger. No LLM is needed for that."""

from typing import Any

import psycopg

from mindo import messages
from mindo.tasks import UNFINISHED, TaskStatus

_MOST = 10
_LONGEST_TITLE = 100
_MOST_STEPS = 10

# Of every task its place among those that wait for their turn.
_TASKS = """
SELECT * FROM (
    SELECT t.id, t.status, t.plan, m.body, t.conversation_id, t.requester_key,
        CASE WHEN t.status = 'queued' THEN
            row_number() OVER (PARTITION BY t.status ORDER BY t.id) END AS place
    FROM tasks t LEFT JOIN messages m ON m.id = t.request_message_id
    WHERE t.status = ANY(%(unfinished)s)
) AS w
"""


def _line(text: Any) -> str:
    said = " ".join(str(text or "").split())
    return said if len(said) <= _LONGEST_TITLE else said[: _LONGEST_TITLE - 1] + "…"


def _steps(plan: Any, state: str) -> list[str]:
    """The steps of a plan that are in that state: {"steps": [{"text", "state"}]}, with the
    states done, doing and left."""
    steps = plan.get("steps") if isinstance(plan, dict) else None
    return [
        _line(one.get("text"))
        for one in (steps if isinstance(steps, list) else [])
        if isinstance(one, dict) and one.get("state") == state
    ]


async def of_task(connection: psycopg.AsyncConnection, task: int) -> str:
    """The step a task is at, and what is left of its plan."""
    found = await connection.execute(
        f"{_TASKS} WHERE id = %(task)s".encode(),
        {"task": task, "unfinished": [str(one) for one in UNFINISHED]},
    )
    row = await found.fetchone()
    if row is None:
        return messages.nothing_under_way()
    _, status, plan, _, _, _, place = row
    return messages.how_it_stands(
        task,
        messages.state_of(TaskStatus(status), place),
        _steps(plan, "doing"),
        _steps(plan, "left")[:_MOST_STEPS],
        planned=bool(plan),
    )


async def for_person(
    connection: psycopg.AsyncConnection, conversation: int, person: str, alone: bool
) -> str:
    """The tasks that were asked for in this conversation, and those this person has asked
    for. What the latter are about is told only where the person is alone with mindo: it
    was not said here."""
    found = await connection.execute(
        f"{_TASKS} WHERE conversation_id = %(here)s OR requester_key = %(person)s"
        " ORDER BY id".encode(),
        {
            "here": conversation,
            "person": person,
            "unfinished": [str(one) for one in UNFINISHED],
        },
    )
    rows = await found.fetchall()
    if not rows:
        return messages.nothing_under_way()
    lines = [
        messages.task_line(
            number,
            messages.state_of(TaskStatus(status), place),
            _line(body) if alone or where == conversation else None,
        )
        for number, status, _, body, where, _, place in rows[:_MOST]
    ]
    return messages.under_way(lines, len(rows) - len(lines))

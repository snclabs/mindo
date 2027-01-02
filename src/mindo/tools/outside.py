"""The tools with which the LLM reaches out of its task: a message to another conversation,
and a command that may reach one host that is closed to all others."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, Protocol

import psycopg

from mindo.config.model import ActionClass, Conversation, Messenger
from mindo.egress import close_grant, open_grant, plain_host
from mindo.llm.base import ToolSpec
from mindo.messengers import outbox
from mindo.redact import Redactor
from mindo.sandbox import Workspace
from mindo.store import storable
from mindo.tools.base import Found, MaybeDone, Tool, Unsuccessful
from mindo.tools.policy import as_written, fingerprint
from mindo.words import is_answer_to_approval

ACCESS = "request_external_access"
_SECONDS = 1800
_LONGEST_TEXT = 20_000


class Context(Protocol):
    """What these tools need to know of the task a call belongs to."""

    @property
    def task(self) -> int: ...

    @property
    def transaction(self) -> Callable[[], AbstractAsyncContextManager[psycopg.AsyncConnection]]:
        """One in which the task is this worker's until its end."""
        ...

    async def workspace(self) -> Workspace: ...


def _schema(required: list[str], **properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def send_to(redactor: Redactor, messengers: Sequence[Messenger]) -> Tool:
    """The tool that writes to another conversation. To one that is registered it does so by
    itself; to any other when an approver has approved it."""
    registered: dict[tuple[str, str], Conversation] = {}
    for messenger in messengers:
        names = Counter(one.screen_name for one in messenger.conversations)
        for one in messenger.conversations:
            if one.screen_name is not None and names[one.screen_name] == 1:
                registered[messenger.name, one.screen_name] = one
        for one in messenger.conversations:  # an ID is what it is, whatever else is called so
            if one.id is not None:
                registered[messenger.name, one.id] = one

    def rule(arguments: Mapping[str, Any], context: Any) -> ActionClass:
        if is_answer_to_approval(arguments["text"]):
            return "forbidden"  # mindo does not write what an approver would answer
        if (arguments["messenger"], arguments["conversation"]) in registered:
            return "write"
        return "approval"

    async def place(
        connection: psycopg.AsyncConnection, arguments: Mapping[str, Any]
    ) -> int | None:
        """The number of the conversation that is meant."""
        messenger, name = arguments["messenger"], arguments["conversation"]
        one = registered.get((messenger, name))
        key, value = "external_id", name
        if one is not None:
            key, value = ("external_id", one.id) if one.id else ("screen_name", one.screen_name)
        found = await connection.execute(
            f"SELECT id FROM conversations WHERE messenger = %s AND {key} = %s"  # noqa: S608
            f"{'' if key == 'external_id' else ' AND external_id IS NULL'}".encode(),
            (messenger, value),
        )
        row = await found.fetchone()
        return None if row is None else int(row[0])

    def shown(arguments: Mapping[str, Any]) -> str:
        return storable(redactor.head(arguments["text"], outbox.LONGEST_BODY))

    async def send(arguments: Mapping[str, Any], context: Context) -> Any:
        messenger, name = arguments["messenger"], arguments["conversation"]
        if messenger not in {one.name for one in messengers}:
            return Unsuccessful({"error": "there is no such messenger"})
        async with context.transaction() as connection:
            if (messenger, name) not in registered:
                await connection.execute(
                    "INSERT INTO conversations (messenger, external_id, kind, watch)"
                    " VALUES (%s, %s, 'channel', false)"
                    " ON CONFLICT (messenger, external_id) DO NOTHING",
                    (messenger, name),
                )
            number = await place(connection, arguments)
            if number is None:
                return Unsuccessful({"error": "there is no such conversation"})
            await outbox.put(connection, redactor, number, arguments["text"], task=context.task)
        return "It is written down, and sent as soon as the messenger takes it."

    async def what_became(arguments: Mapping[str, Any], context: Any, since: datetime) -> Found:
        # It is written down in one transaction of whoever has the task: what is not there
        # now does not come any more.
        async with context.transaction() as connection:
            found = await connection.execute(
                "SELECT 1 FROM outbox WHERE task_id = %s AND conversation_id = %s"
                " AND body = %s AND put_at >= %s",
                (context.task, await place(connection, arguments), shown(arguments), since),
            )
            there = await found.fetchone() is not None
        return Found("done", "It was written down.") if there else Found("not_done")

    known = ", ".join(f"{messenger}: {name}" for messenger, name in sorted(registered))
    return Tool(
        ToolSpec(
            "send_to",
            "Write a message to another conversation than that of the task. One that is not"
            f" registered needs an approval. Registered are: {known or 'none'}.",
            _schema(
                ["messenger", "conversation", "text"],
                messenger={"type": "string", "minLength": 1, "maxLength": 100},
                conversation={"type": "string", "minLength": 1, "maxLength": 200},
                text={"type": "string", "minLength": 1, "maxLength": _LONGEST_TEXT},
            ),
        ),
        "approval",
        send,
        reversible="no",
        rule=rule,
        find=what_became,
    )


def external_access(registered: Iterable[str]) -> Tool:
    """The tool that runs one command for which one more host is open, when an approver has
    approved the two. registered are the hosts that are reached by tool calls alone."""
    closed = {plain_host(one) for one in registered}

    def rule(arguments: Mapping[str, Any], context: Any) -> ActionClass:
        # A name in other letters may look like one it is not.
        host = arguments["host"]
        if not host.isascii() or plain_host(host) in {*closed, ""}:
            return "forbidden"
        return "approval"

    async def approved(connection: psycopg.AsyncConnection, task: int, mark: str) -> int | None:
        """The approval this call was begun with, which has opened nothing yet."""
        found = await connection.execute(
            "SELECT a.id FROM approvals a WHERE a.task_id = %s AND a.kind = 'external_access'"
            " AND a.args_fingerprint = %s AND a.status = 'approved' AND a.used_at IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM egress_grants g WHERE g.approval_id = a.id)"
            " ORDER BY a.id DESC LIMIT 1",
            (task, mark),
        )
        row = await found.fetchone()
        return None if row is None else int(row[0])

    async def run(arguments: Mapping[str, Any], context: Context) -> Any:
        does = {key: one for key, one in arguments.items() if key != "reason"}
        mark = fingerprint(ACCESS, as_written(does))
        workspace = await context.workspace()
        async with context.transaction() as connection:
            approval = await approved(connection, context.task, mark)
            if approval is None:
                return Unsuccessful({"error": "this transfer is not approved"})
            await connection.execute(
                "INSERT INTO egress_grants (task_id, host, command_fingerprint, approval_id)"
                " VALUES (%s, %s, %s, %s)",
                (context.task, plain_host(arguments["host"]), mark, approval),
            )
            # It ends with the command; the time is for when nobody is left to end it.
            _, access = await open_grant(connection, approval, closed, _SECONDS + 60)
        try:
            ran = await workspace.run(arguments["command"], seconds=_SECONDS, access=access)
        finally:
            async with context.transaction() as connection:
                await close_grant(connection, approval)
        if ran.ended is not None:
            return MaybeDone({"ended": ran.ended, "output": ran.output})
        said = {"exit_code": ran.exit, "output": ran.output}
        return said if ran.exit == 0 else MaybeDone(said)

    async def what_became(arguments: Mapping[str, Any], context: Any, since: datetime) -> Found:
        # Nothing of it goes on once this has returned; what has got out nobody can tell.
        await (await context.workspace()).end_everything()
        return Found("unknown")

    return Tool(
        ToolSpec(
            ACCESS,
            "Run one shell command in the workspace that has to reach a host which is closed."
            " An approver has to approve the host and the command. Hosts of registered tools"
            " cannot be opened: call the tools.",
            _schema(
                ["host", "command", "reason"],
                host={
                    "type": "string",
                    "pattern": r"^[A-Za-z0-9.:\[\]-]{1,300}$",
                    "description": "Its name alone. One in other letters in its xn-- form.",
                },
                command={"type": "string", "minLength": 1},
                reason={"type": "string", "pattern": "[^ ]", "maxLength": 300},
            ),
        ),
        "approval",
        run,
        rule=rule,
        reversible="no",
        find=what_became,
        reason="reason",
    )

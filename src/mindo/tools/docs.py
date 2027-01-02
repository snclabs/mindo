"""The tools with which the LLM makes documents and sends them."""

import asyncio
import hashlib
import json
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import psycopg

from mindo import messages
from mindo.config.model import ActionClass
from mindo.docs import MAKERS, Broken, Document, Problem, file_name, instead_of, kind_of, make, read
from mindo.files import private_dir, write_private
from mindo.llm.base import ToolSpec
from mindo.messengers import outbox
from mindo.redact import Redactor
from mindo.store import storable
from mindo.tools.base import Found, Tool, Unsuccessful
from mindo.words import is_answer_to_approval

MOST_TRIES = 3
_TEXT_KINDS = ("csv", "html", "md", "txt")
_TEXT = {"type": "string"}
_TABLE = {
    "type": "object",
    "properties": {
        "columns": {"type": "array", "items": _TEXT, "minItems": 1},
        "rows": {
            "type": "array",
            "items": {
                "type": "array",
                "items": {
                    "anyOf": [
                        {"type": ["string", "number", "boolean", "null"]},
                        {
                            "type": "object",
                            "properties": {"formula": _TEXT},
                            "required": ["formula"],
                            "additionalProperties": False,
                        },
                    ]
                },
            },
        },
        "formats": {
            "type": "array",
            "items": {"enum": ["general", "integer", "decimal", "percent", "won", "date"]},
            "description": "For xlsx alone: how the numbers of each column are shown. With percent"
            " 0.125 is 12.5%; a date is given as 2027-01-02. A formula that comes to a date"
            " stands in a column of dates, one that comes to a count of days does not.",
        },
    },
    "required": ["columns", "rows"],
    "additionalProperties": False,
}
_SECTION = {
    "type": "object",
    "properties": {
        "heading": _TEXT,
        "paragraphs": {"type": "array", "items": _TEXT},
        "bullets": {"type": "array", "items": _TEXT},
        "table": _TABLE,
        "notes": {"type": "string", "description": "For pptx alone: notes of the presenter."},
    },
    "additionalProperties": False,
}


class Context(Protocol):
    """What these tools need to know of the task a call belongs to."""

    @property
    def task(self) -> int: ...

    @property
    def transaction(
        self,
    ) -> Callable[[], AbstractAsyncContextManager[psycopg.AsyncConnection]]: ...


def _schema(required: list[str], **properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _storable(name: str) -> str:
    return storable(name.encode("utf-8", "replace").decode())


async def _tell(
    connection: psycopg.AsyncConnection, redactor: Redactor, task: int, text: str
) -> None:
    """Say it in the thread of the task, where there is one, and where it was not said yet."""
    said = await connection.execute(
        "SELECT 1 FROM outbox WHERE task_id = %s AND body = %s",
        (task, storable(redactor.text(text))),
    )
    if await said.fetchone() is not None:
        return
    found = await connection.execute(
        "SELECT conversation_id, thread_ref FROM tasks WHERE id = %s", (task,)
    )
    where, thread = await found.fetchone() or (None, None)
    if where is not None:
        await outbox.put(connection, redactor, where, text, thread=thread, task=task)


def document_tools(redactor: Redactor, folder: Path) -> list[Tool]:
    """The tools. folder is where the files are kept."""

    def secrets_in(name: str, document: Document) -> list[str]:
        """Where a secret would leave along with the file, also one that is spread over it."""
        places = [("the name", name), *document.places()]
        found = [where for where, text in places if redactor.text(text) != text]
        whole = chr(10).join(text for _, text in places)
        if not found and redactor.text(whole) != whole:
            found = ["the texts taken together"]
        return found

    async def failed(connection: psycopg.AsyncConnection, task: int, kind: str) -> int:
        found = await connection.execute(
            "SELECT times FROM failed_documents WHERE task_id = %s AND kind = %s", (task, kind)
        )
        return int((await found.fetchone() or (0,))[0])

    async def create(arguments: Mapping[str, Any], context: Context) -> Any:
        kind = kind_of(arguments["kind"])
        if kind not in MAKERS:
            offer = instead_of(kind)
            told = messages.cannot_make(kind, list(MAKERS), offer)
            async with context.transaction() as connection:
                await _tell(connection, redactor, context.task, told)
            return Unsuccessful(
                {
                    "error": "files of this kind cannot be made",
                    "can_be_made": list(MAKERS),
                    "told_the_requester": f"this, and that {offer} can be made instead",
                    "next": "call ask to hear whether that will do",
                }
            )
        name = file_name(arguments["name"], kind)
        try:
            document = read(
                {key: arguments[key] for key in ("title", "sections") if key in arguments}
            )
            async with context.transaction() as connection:
                if await failed(connection, context.task, kind) >= MOST_TRIES:
                    return Unsuccessful(
                        {"error": f"{MOST_TRIES} {kind} files in a row did not pass"}
                    )
            secrets = await asyncio.to_thread(secrets_in, name, document)
            if not secrets and redactor.data(arguments) != arguments:
                secrets = ["the texts as they were given"]
            if secrets:
                return Unsuccessful(
                    {"error": "secrets stand in it: take them out", "where": secrets[:20]}
                )
            made = await asyncio.to_thread(make, kind, document)
        except Broken as error:
            return Unsuccessful({"error": f"the description does not fit: {error}"})
        # Some files join lines, and with them what was written in two.
        as_text = made.content.decode("utf-8", "replace")
        if kind in _TEXT_KINDS and redactor.text(as_text) != as_text:
            return Unsuccessful({"error": "secrets stand in the file: take them out"})
        if made.amiss:
            return await not_passed(context, kind, name, made.amiss)
        path = folder / f"task-{context.task}" / uuid.uuid4().hex / name

        def keep() -> None:
            private_dir(path.parent)
            write_private(path, made.content)

        await asyncio.to_thread(keep)
        async with context.transaction() as connection:
            await connection.execute(
                "INSERT INTO artifacts (task_id, doc_key, kind, name, version, spec, path, sha256)"
                " VALUES (%s, %s, %s, %s, 1, %s::jsonb, %s, %s)",
                (
                    context.task,
                    uuid.uuid4().hex,
                    kind,
                    name,
                    json.dumps(document.model_dump(), ensure_ascii=False),
                    str(path),
                    hashlib.sha256(made.content).hexdigest(),
                ),
            )
            await connection.execute(
                "DELETE FROM failed_documents WHERE task_id = %s AND kind = %s",
                (context.task, kind),
            )
        return {
            "file": name,
            "bytes": len(made.content),
            "checked": "it opens, and everything that was described is in it",
            "next": "nobody has it yet: call send_file",
        }

    async def not_passed(context: Context, kind: str, name: str, amiss: tuple[Problem, ...]) -> Any:
        """Nobody gets the file. The LLM is told why, and may describe it anew; after the
        last time the requester is told."""
        async with context.transaction() as connection:
            found = await connection.execute(
                "INSERT INTO failed_documents AS f (task_id, kind, times) VALUES (%s, %s, 1)"
                " ON CONFLICT (task_id, kind) DO UPDATE SET times = f.times + 1 RETURNING times",
                (context.task, kind),
            )
            (times,) = await found.fetchone() or (MOST_TRIES,)
            over = times >= MOST_TRIES
            if times == MOST_TRIES:
                told = messages.document_failed(
                    name, MOST_TRIES, [(one.kind, one.what) for one in amiss]
                )
                await _tell(connection, redactor, context.task, told)
        then = (
            "it is not made again; the requester was told why"
            if over
            else "put it right and call this again"
        )
        return Unsuccessful(
            {
                "error": "the file did not pass its check",
                "amiss": [str(one) for one in amiss],
                "next": then,
            }
        )

    async def was_created(arguments: Mapping[str, Any], context: Any, since: datetime) -> Found:
        # The row is written last, by whoever has the task: without it there is no file.
        name = file_name(arguments["name"], kind_of(arguments["kind"]))
        async with context.transaction() as connection:
            found = await connection.execute(
                "SELECT 1 FROM artifacts WHERE task_id = %s AND name = %s AND created_at >= %s",
                (context.task, storable(name), since),
            )
            there = await found.fetchone() is not None
        return Found("done", {"file": name}) if there else Found("not_done")

    async def send(arguments: Mapping[str, Any], context: Context) -> Any:
        async with context.transaction() as connection:
            found = await connection.execute(
                "SELECT a.path, a.sha256, t.conversation_id, t.thread_ref FROM artifacts a"
                " JOIN tasks t ON t.id = a.task_id WHERE a.task_id = %s AND a.name = %s"
                " ORDER BY a.id DESC LIMIT 1",
                (context.task, _storable(arguments["file"])),
            )
            row = await found.fetchone()
            if row is None:
                found = await connection.execute(
                    "SELECT DISTINCT name FROM artifacts WHERE task_id = %s ORDER BY name",
                    (context.task,),
                )
                names = [str(one) for (one,) in await found.fetchall()]
                return Unsuccessful({"error": "there is no such file", "files": names})
            path, sha256, where, thread = row
            try:
                content = await asyncio.to_thread(Path(path).read_bytes)
                same = hashlib.sha256(content).hexdigest() == sha256
            except OSError:
                same = False
            if not same:
                return Unsuccessful({"error": "the file is not there any more: make it again"})
            if where is None:
                return Unsuccessful({"error": "there is nobody to send it to"})
            await outbox.put(
                connection,
                redactor,
                where,
                arguments.get("text") or messages.here_is(arguments["file"]),
                thread=thread,
                task=context.task,
                files=[path],
            )
        return "It is written down, and sent as soon as the messenger takes it."

    def sends(arguments: Mapping[str, Any], context: Any) -> ActionClass:
        # mindo does not write what an approver would answer.
        return "forbidden" if is_answer_to_approval(arguments.get("text", "")) else "write"

    async def was_sent(arguments: Mapping[str, Any], context: Any, since: datetime) -> Found:
        async with context.transaction() as connection:
            found = await connection.execute(
                "SELECT 1 FROM outbox o JOIN artifacts a ON o.files ? a.path"
                " WHERE o.task_id = %s AND a.task_id = o.task_id AND a.name = %s"
                " AND o.put_at >= %s",
                (context.task, _storable(arguments["file"]), since),
            )
            there = await found.fetchone() is not None
        return Found("done", "It was written down.") if there else Found("not_done")

    return [
        Tool(
            ToolSpec(
                "doc_create",
                f"Make a document file. Kinds: {', '.join(MAKERS)}. For any other kind call it"
                " all the same: the requester is told what can be made instead. Describe what"
                " is in it, in plain words without any marks; a section shows its paragraphs,"
                " then its bullets, then its table. A csv file is one section with a table and"
                " nothing else. In a pptx file the title is the first slide, and every section"
                " is a slide: keep to a few short bullets. In an xlsx file every section is a"
                " sheet, its heading the name, and its table begins in A1: the columns are row 1."
                ' There a cell may be {"formula": "SUM(B2:B8)"}.'
                " The file is checked; send it with"
                " send_file.",
                _schema(
                    ["kind", "name", "sections"],
                    kind={"type": "string", "minLength": 1, "maxLength": 30},
                    name={
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 300,
                        "description": "The name of the file, as people will see it.",
                    },
                    title=_TEXT,
                    sections={"type": "array", "items": _SECTION, "minItems": 1},
                ),
            ),
            "write",
            create,
            find=was_created,
        ),
        Tool(
            ToolSpec(
                "send_file",
                "Send a file that was made in this task to the thread of the task.",
                _schema(
                    ["file"],
                    file={"type": "string", "description": "Its name, as doc_create gave it."},
                    text={"type": "string", "maxLength": 20_000},
                ),
            ),
            "write",
            send,
            rule=sends,
            find=was_sent,
        ),
    ]

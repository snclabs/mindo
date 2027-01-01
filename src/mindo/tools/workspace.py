"""The tools with which the LLM works in the workspace of a task."""

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any

from mindo.llm.base import ToolSpec
from mindo.sandbox import Workspace
from mindo.tools.base import Found, Tool, Unsuccessful

_MOST_SECONDS = 3600
_PATH = {
    "type": "string",
    "description": "The path from the top of the workspace, such as src/main.py",
}
_STOPPED = (
    "mindo was stopped while this was at work, and it was ended with it. Some of it may have"
    " been done: look at the files in the workspace before you go on."
)


def _schema(required: list[str], **properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def workspace_tools(workspace_of: Callable[[Any], Awaitable[Workspace]]) -> list[Tool]:
    """The tools. workspace_of gives the workspace that belongs to the context of a call."""

    async def run(arguments: Mapping[str, Any], context: Any) -> Any:
        workspace = await workspace_of(context)
        seconds = arguments.get("timeout_seconds", 600)
        ran = await workspace.run(arguments["command"], seconds=seconds)
        if ran.ended is not None:
            return Unsuccessful({"ended": ran.ended, "output": ran.output})
        said = {"exit_code": ran.exit, "output": ran.output}
        return said if ran.exit == 0 else Unsuccessful(said)

    async def read(arguments: Mapping[str, Any], context: Any) -> Any:
        content = await (await workspace_of(context)).read(arguments["path"])
        if b"\0" in content[:8_000]:
            return f"(a file of {len(content)} bytes that is not text)"
        return content.decode("utf-8", "replace")

    async def write(arguments: Mapping[str, Any], context: Any) -> Any:
        content = arguments["content"].encode("utf-8", "replace")
        await (await workspace_of(context)).write(arguments["path"], content)
        return f"written: {len(content)} bytes"

    async def listing(arguments: Mapping[str, Any], context: Any) -> Any:
        return await (await workspace_of(context)).listing(arguments.get("path", ""))

    async def what_became(arguments: Mapping[str, Any], context: Any, since: datetime) -> Found:
        # Nothing of it goes on once this has returned, and nothing of it has left the
        # workspace but to hosts that are open to every command.
        await (await workspace_of(context)).end_everything()
        return Found("ended", _STOPPED)

    return [
        Tool(
            ToolSpec(
                "workspace_run",
                "Run a shell command in the workspace of this task, and give its exit code and"
                " what it says. git, python and node are there. It reaches only the hosts that"
                " are allowed. Files stay from one command to the next.",
                _schema(
                    ["command"],
                    command={"type": "string", "minLength": 1},
                    timeout_seconds={"type": "integer", "minimum": 1, "maximum": _MOST_SECONDS},
                ),
            ),
            "write",
            run,
            find=what_became,
            interruptible=True,
        ),
        Tool(
            ToolSpec(
                "workspace_read",
                "Read a text file in the workspace.",
                _schema(["path"], path=_PATH),
            ),
            "read",
            read,
        ),
        Tool(
            ToolSpec(
                "workspace_write",
                "Write a text file in the workspace, in place of what is there.",
                _schema(["path", "content"], path=_PATH, content={"type": "string"}),
            ),
            "write",
            write,
            find=what_became,
            interruptible=True,
        ),
        Tool(
            ToolSpec(
                "workspace_list",
                "List the files in a folder of the workspace.",
                _schema([], path=_PATH),
            ),
            "read",
            listing,
        ),
    ]

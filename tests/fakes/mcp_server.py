"""A stand-in for an MCP server.

As a local command it speaks over its standard input and output:

    python mcp_server.py [--name NAME] [--say-on-start TEXT] [--chatter TEXT] [--pages N]
                         [--odd] [--endless]

A test can also take the server object from build() and serve it itself, in the same
process or over HTTP on this machine.
"""

import argparse
import asyncio
import base64
import json
import os
import sys
import time
from typing import Any

import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

READING = ("search", "echo")  # these say that they change nothing
PICTURE = base64.b64encode(b"\x89PNG not really a picture").decode("ascii")


def _tool(name: str, description: str, properties: dict[str, Any] | None = None) -> types.Tool:
    rules: dict[str, Any] = {"type": "object", "properties": properties or {}}
    if properties:
        rules["required"] = list(properties)
    hints = types.ToolAnnotations(read_only_hint=True) if name in READING else None
    return types.Tool(name=name, description=description, input_schema=rules, annotations=hints)


TOOLS = [
    _tool("search", "Search the pages", {"query": {"type": "string"}}),
    _tool("create_page", "Make a page", {"title": {"type": "string"}}),
    _tool("delete_page", "Delete a page", {"id": {"type": "integer"}}),
    _tool("environment", "The environment this server runs in"),
    _tool("complain", "Write to standard error", {"text": {"type": "string"}}),
    _tool("die", "Stop without a word"),
    _tool("sleep", "Answer late", {"seconds": {"type": "number"}}),
    _tool("work", "Work without a pause", {"seconds": {"type": "number"}}),
    _tool("picture", "Give a picture"),
    _tool("fail", "Fail at what it was asked"),
    _tool("fail_in_data", "Fail and say why in data"),
    _tool("echo", "Give back what it was given", {"value": {"type": "string"}}),
]
# What a server should not offer, and one that is fine among them.
ODD_TOOLS = [
    types.Tool(name="", description="A tool without a name", input_schema={"type": "object"}),
    types.Tool(
        name="line\nbreak", description="A name over two lines", input_schema={"type": "object"}
    ),
    types.Tool(name="n" * 5_000, description="A very long name", input_schema={"type": "object"}),
    _tool("search", "The same name once more", {"query": {"type": "string"}}),
    types.Tool(name="wordy", description="word " * 20_000, input_schema={"type": "object"}),
    types.Tool(
        name="no_rules",
        description="Rules that are no rules",
        input_schema={"type": "object", "properties": 7},
    ),
    types.Tool(
        name="rules_elsewhere",
        description="Rules that are kept somewhere else",
        input_schema={
            "type": "object",
            "properties": {"query": {"$ref": "http://127.0.0.1:9/rules.json"}},
        },
    ),
    types.Tool(
        name="promises",
        description="Says what it will answer and answers something else",
        input_schema={"type": "object"},
        output_schema={"type": "object", "required": ["id"]},
    ),
    _tool("fine", "A tool like any other", {"query": {"type": "string"}}),
]


def build(
    name: str = "wiki",
    *,
    pages: int = 1,
    odd: bool = False,
    endless: bool = False,
    named: dict[str, str] | None = None,
    told: str = "",
    rules: dict[str, Any] | None = None,
) -> Server[Any]:
    """The server. Its tools say which server answered, so that two can be told apart.

    With named, the tools are offered under other names: {"docs.search": "search"} offers
    the search tool as "docs.search" and nothing else. With told, there is one tool more,
    named "told", which that text describes; with rules, one named "ruled" that has them.
    """
    offered = [*TOOLS, *(ODD_TOOLS if odd else [])]
    if told:
        offered.append(_tool("told", told, {"query": {"type": "string", "description": told}}))
    if rules is not None:
        offered.append(types.Tool(name="ruled", description="Has rules", input_schema=rules))
    if named is not None:
        by_name = {tool.name: tool for tool in TOOLS}
        offered = [by_name[real].model_copy(update={"name": as_}) for as_, real in named.items()]
    calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(
        context: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        page = int(params.cursor) if params is not None and params.cursor else 0
        if endless:
            one = _tool(f"tool_{page}", "One of very many")
            return types.ListToolsResult(tools=[one], next_cursor=str(page + 1))
        size = -(-len(offered) // pages)
        following = str(page + 1) if page + 1 < pages else None
        return types.ListToolsResult(
            tools=offered[page * size : (page + 1) * size], next_cursor=following
        )

    def work(seconds: float) -> str:
        time.sleep(seconds)  # the whole server answers nothing meanwhile
        return "done"

    def text(said: str, **more: Any) -> types.CallToolResult:
        return types.CallToolResult(content=[types.TextContent(type="text", text=said)], **more)

    async def call_tool(context: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        given = dict(params.arguments or {})
        calls.append((params.name, given))
        match (named or {}).get(params.name, params.name):
            case "search":
                return text(f"{name}: results for {given.get('query')}")
            case "create_page":
                page = {"id": len(calls), "title": given.get("title"), "by": name}
                return text(json.dumps(page), structured_content=page)
            case "delete_page":
                return text(f"{name}: deleted page {given.get('id')}")
            case "environment":
                told = {"process": os.getpid(), "variables": dict(os.environ)}
                return text("the environment", structured_content=told)
            case "complain":
                print(given.get("text"), file=sys.stderr, flush=True)
                return text("said")
            case "die":
                os._exit(3)
            case "sleep":
                await asyncio.sleep(float(given.get("seconds", 0)))
                return text("awake")
            case "work":
                return text(work(float(given.get("seconds", 0))))
            case "picture":
                image = types.ImageContent(type="image", data=PICTURE, mime_type="image/png")
                return types.CallToolResult(content=[text("a picture:").content[0], image])
            case "promises":
                return text("an answer", structured_content={"nothing": "of the kind"})
            case "fail":
                return text("the page is locked", is_error=True)
            case "fail_in_data":
                why = {"reason": "the page is locked", "until": "noon"}
                return types.CallToolResult(content=[], structured_content=why, is_error=True)
            case "echo":
                return text(str(given.get("value")))
        return text(f"no tool named {params.name}", is_error=True)

    server: Server[Any] = Server(name, on_list_tools=list_tools, on_call_tool=call_tool)
    server.calls = calls  # type: ignore[attr-defined]
    return server


async def _serve(arguments: argparse.Namespace) -> None:
    server = build(
        arguments.name, pages=arguments.pages, odd=arguments.odd, endless=arguments.endless
    )
    if arguments.say_on_start:
        print(arguments.say_on_start, file=sys.stderr, flush=True)
    if arguments.chatter:
        # Where only the protocol belongs: a mistake that servers do make.
        print(arguments.chatter, flush=True)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="wiki")
    parser.add_argument("--say-on-start", default="")
    parser.add_argument("--chatter", default="")
    parser.add_argument("--pages", type=int, default=1)
    parser.add_argument("--odd", action="store_true")
    parser.add_argument("--endless", action="store_true")
    asyncio.run(_serve(parser.parse_args()))

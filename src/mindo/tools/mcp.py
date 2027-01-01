"""Registered MCP servers: the tools they offer as tools of mindo.

Each server is kept by a task of its own. It connects, reads the list of tools and adds
them to the registry as "mcp.<server>.<tool>", and when the connection is lost it tries
again, ever less often but at least every five minutes. A server that cannot be reached
does not stand in the way of the others.
"""

import asyncio
import inspect
import json
import logging
import math
import os
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import anyio
import httpx2
from jsonschema.validators import validator_for
from mcp import Client, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import (
    ConnectionClosedError,
    RequestTimeoutError,
    SessionNotFoundError,
)
from referencing import Registry as SchemaRegistry
from referencing.jsonschema import DRAFT202012

from mindo import __version__
from mindo.config import Secret
from mindo.config.model import ActionClass, McpServer
from mindo.llm.base import ToolSpec
from mindo.redact import Redactor
from mindo.tools.base import MaybeDone, Tool, Unsuccessful
from mindo.tools.policy import registered_class
from mindo.tools.registry import Registry

_LOG = logging.getLogger(__name__)
_FIRST_WAIT = 1.0
_LONGEST_GAP = 300.0
_LONGEST_CLOSING = 15.0
_LONGEST_TELLING = 10.0
_POINTERS = ("$ref", "$dynamicRef", "$recursiveRef")
_RULES_BY_NAME = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
_NO_RULES = ("default", "examples", "example", "const", "enum")  # what stands here is data
# Rules for the very value that the rule they stand in is for, not for a part of it.
_FOR_THE_SAME = ("not", "if", "then", "else")
_LISTS_FOR_THE_SAME = ("allOf", "anyOf", "oneOf")
_MOST_STEPS = 10_000
_MOST_PAGES = 50
_MOST_TOOLS = 1_000
_LONGEST_NAME = 128
_LONGEST_DESCRIPTION = 1_000
_LONGEST_RULES = 100_000
_LONGEST_DETAIL = 300
_LONGEST_LINE = 2_000
_MOST_OF_A_LINE = 1_000_000
# After these there is nothing more to be had from a connection. A server that was
# started again does not know the session any more, though it is there.
_GONE = (
    ConnectionClosedError,
    SessionNotFoundError,
    OSError,
    httpx2.TransportError,
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
    anyio.EndOfStream,
)

# Gives what a server is reached through: used as "async with", it gives the connection.
Connect = Callable[[McpServer], Any]
# Told when a server goes away and when it is back: its name, "down" or "connected", why.
OnChange = Callable[[str, str, str], Any]
Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class ServerState:
    """How it stands with one server: "starting", "connected" or "down", why it is down,
    and what is amiss with what it offers or with what is written for it."""

    state: str
    detail: str = ""
    problems: tuple[str, ...] = ()


def _say(name: str, line: bytes, redactor: Redactor, heard: Callable[[str], None]) -> None:
    text = line.decode("utf-8", "replace").strip()
    if text:
        # Shortened only after its own secrets are hidden: a cut through one leaves half.
        shown = redactor.head(text, _LONGEST_LINE)
        heard(shown)
        _LOG.info("MCP server %s: %s", name, shown)


async def _log_lines(
    read_end: int, name: str, redactor: Redactor, heard: Callable[[str], None]
) -> None:
    """Log what a local server writes to its standard error, line by line.

    Left to itself that would go to the standard error of mindo as it is. Through the
    log, the secrets in it are hidden like in every other line.
    """
    pipe = os.fdopen(read_end, "rb", 0)
    reader = asyncio.StreamReader()
    loop = asyncio.get_running_loop()
    transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), pipe)
    try:
        rest, skipping = b"", False
        while chunk := await reader.read(65536):
            *lines, rest = (rest + chunk).split(b"\n")
            for line in lines:
                if not skipping:
                    _say(name, line, redactor, heard)
                skipping = False
            if len(rest) > _MOST_OF_A_LINE and not skipping:
                # A line without end: its beginning is logged and the rest of it is not,
                # so that it is not cut a second time somewhere inside.
                _say(name, rest, redactor, heard)
                skipping = True
            if skipping:
                rest = b""
        if not skipping:
            _say(name, rest, redactor, heard)
    finally:
        transport.close()


@asynccontextmanager
async def _local(
    server: McpServer, redactor: Redactor, heard: Callable[[str], None]
) -> AsyncIterator[Any]:
    """A server that is a command on this machine, run as a process of its own.

    It gets the environment that is written for it and a handful of plain variables
    (PATH, HOME and the like). Nothing else of the environment of mindo, where the
    secrets of everything else are.
    """
    command = server.command or [""]
    environment = {
        name: value.reveal() if isinstance(value, Secret) else value
        for name, value in server.env.items()
    }
    run = StdioServerParameters(command=command[0], args=command[1:], env=environment)
    read_end, write_end = os.pipe()
    errors = os.fdopen(write_end, "w")
    logged = asyncio.create_task(_log_lines(read_end, server.name, redactor, heard))
    try:
        async with stdio_client(run, errlog=errors) as streams:
            errors.close()  # the process has an end of its own now
            yield streams
    finally:
        errors.close()
        with anyio.CancelScope(shield=True):
            # The lines end when the process has gone, which the block above saw to; but a
            # process that it started may still hold their other end.
            await asyncio.wait([logged], timeout=2)
        logged.cancel()


@asynccontextmanager
async def _remote(server: McpServer, refused: Callable[[int], None]) -> AsyncIterator[Any]:
    """A server at a web address. Its token goes with every request to that address and,
    as the library has it, nowhere a redirect leads but within the same origin.

    refused is told the status of an answer that refuses a request without a word of the
    protocol: the errors of the library do not say it, and an operator needs to know a
    401 from a 503.
    """

    async def look(response: httpx2.Response) -> None:
        status = response.status_code
        if status < 300 or response.request.method != "POST":
            return
        # A server may send an error of the protocol with a status that fits it.
        if status not in (401, 403) and status < 500:
            try:
                if "jsonrpc" in json.loads(await response.aread()):
                    return
            except ValueError, TypeError:
                pass
        refused(status)

    headers = {}
    if server.token is not None:
        headers["Authorization"] = f"Bearer {server.token.reveal().strip()}"
    timeout = httpx2.Timeout(30.0, read=300.0)
    hooks = {"response": [look]}
    async with httpx2.AsyncClient(headers=headers, timeout=timeout, event_hooks=hooks) as http:
        async with streamable_http_client(str(server.url), http_client=http) as streams:
            yield streams


class _Heard:
    """What a server sends, passed on as it is; tells whenever something comes."""

    def __init__(self, stream: Any, tell: Callable[[], None]) -> None:
        self._stream = stream
        self._tell = tell

    async def receive(self) -> Any:
        message = await self._stream.receive()
        self._tell()
        return message

    def __aiter__(self) -> _Heard:
        return self

    async def __anext__(self) -> Any:
        message = await anext(self._stream)
        self._tell()
        return message

    async def __aenter__(self) -> _Heard:
        await self._stream.__aenter__()
        return self

    async def __aexit__(self, *error: Any) -> Any:
        return await self._stream.__aexit__(*error)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


@asynccontextmanager
async def _hearing(through: Any, tell: Callable[[], None]) -> AsyncIterator[Any]:
    """The connection, with someone told whenever the server says anything at all. The
    library drops an answer that comes too late without a word."""
    async with through as (read, write):
        yield _Heard(read, tell), write


def _usable(name: Any) -> bool:
    """Whether a tool can go by this name."""
    if not isinstance(name, str) or not 0 < len(name) <= _LONGEST_NAME:
        return False
    return not any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in name)


def _schemas(rules: Any, names: bool = False) -> Iterator[dict[str, Any]]:
    """The rules and every rule inside them. With names, the keys here are the names of
    properties, whatever they are called, and no words of a schema."""
    if isinstance(rules, dict):
        if not names:
            yield rules
        for key, value in rules.items():
            if names or key not in _NO_RULES:
                yield from _schemas(value, not names and key in _RULES_BY_NAME)
    elif isinstance(rules, list):
        for value in rules:
            yield from _schemas(value)


def _steps(
    schema: Any, lookup: Callable[[str], Any], known: dict[int, float], left: int = 200
) -> float:
    """How many rules one value is held against because of this one. Without end where a
    rule leads back to itself; and where each leads to the next one twice, no fewer than
    a check could ever go through."""
    if not isinstance(schema, dict):
        return 1
    if id(schema) not in known:
        known[id(schema)] = math.inf  # what anyone finds who comes here again on the way
        for_the_same = [schema[key] for key in _FOR_THE_SAME if key in schema]
        for key in _LISTS_FOR_THE_SAME:
            for_the_same += schema.get(key, [])
        for_the_same += schema.get("dependentSchemas", {}).values()
        for_the_same += [lookup(schema[key]) for key in _POINTERS if key in schema]
        if for_the_same and not left:
            return math.inf
        steps = (_steps(one, lookup, known, left - 1) for one in for_the_same)
        known[id(schema)] = 1 + sum(steps)
    return known[id(schema)]


def _rules(tool: Any) -> dict[str, Any] | None:
    """The rules for the arguments of a tool; None when they cannot be used as they are.

    They have to stand on their own: what is kept elsewhere is not fetched, and with a
    pointer that leads nowhere no call could ever be checked. Nor could it with rules that
    take without end to go through, and everything else in mindo would wait for that.
    """
    rules = tool.input_schema
    try:
        if not isinstance(rules, dict) or len(json.dumps(rules)) > _LONGEST_RULES:
            return None
        validator_for(rules).check_schema(rules)
        inside = SchemaRegistry().resolver_with_root(DRAFT202012.create_resource(rules))
        every = list(_schemas(rules))
        for schema in every:
            leads_to = [schema[key] for key in _POINTERS if key in schema]
            if schema is not rules and "$id" in schema:  # changes where a pointer leads
                return None
            if not all(pointer.startswith("#") for pointer in leads_to):
                return None

        def lookup(pointer: str) -> Any:
            return inside.lookup(pointer).contents  # raises when there is nothing

        known: dict[int, float] = {}
        if max(_steps(schema, lookup, known) for schema in every) > _MOST_STEPS:
            return None
    except Exception:
        return None
    return rules


def _line(block: Any) -> str:
    """One part of what a tool answered, as a line to read."""
    if isinstance(block, types.TextContent):
        return block.text
    if isinstance(block, types.ImageContent | types.AudioContent):
        size = len(block.data) * 3 // 4 - block.data[-2:].count("=")
        return f"({block.mime_type}, {size} bytes)"
    if isinstance(block, types.ResourceLink):
        return f"(a resource: {block.uri})"
    if isinstance(block, types.EmbeddedResource):
        inside = block.resource
        return inside.text if isinstance(inside, types.TextResourceContents) else "(a resource)"
    return "(something that cannot be shown)"


def _read(result: Any) -> Any:
    """What a tool answered, as something to read. It is not shortened here and nothing
    is hidden in it: see Registry.call."""
    said: Any = "\n".join(_line(block) for block in result.content)
    data = result.structured_content
    if data is not None:
        try:
            said_twice = json.loads(said) == data
        except ValueError:
            said_twice = False
        said = data if said_twice or not said else {"text": said, "structured": data}
    if result.is_error:
        detail = said or "the tool failed and did not say why."
        return Unsuccessful({"error": "tool", "detail": detail})
    return said


def _said(error: BaseException) -> str:
    """An error in words: its kind, and what it says if it says anything. Secrets are not
    hidden in it, but nothing in it was cut in a way that keeps them from being found."""
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    words = str(error).strip().rstrip(".")
    return f"{type(error).__name__}: {words}" if words else type(error).__name__


class _Link:
    """One server: its connection, kept by a task, and the tools it has given."""

    def __init__(self, server: McpServer, owner: McpServers) -> None:
        self.server = server
        self.state = ServerState("starting")
        self.tried = asyncio.Event()  # the first attempt to connect is over
        self._owner = owner
        self._running: anyio.CancelScope | None = None
        self._client: Any = None
        self._doubt = asyncio.Event()  # a call has gone wrong: is the server still there?
        self._calls = 0  # how many are under way
        self._ended = ""  # why the last connection was given up in a call
        self._up_at: float | None = None  # since when it is connected
        self._asked_at = -math.inf  # when it was last asked for its tools
        self._heard_at = -math.inf  # when it last said anything
        self._last_words = ""  # the last line a local server wrote to its standard error
        self._refusal = (0, -math.inf)  # the last status over HTTP that refused, and when
        # The tools of this server that are in the registry, and what is amiss with each.
        self._amiss: dict[str, str | None] = {}
        # What this server was given to know is hidden in what its tools give back, also
        # where the registry does not know of it. And what the registry knows is hidden in
        # what is shortened here: past a cut, a secret may not be recognised any more.
        known = [server.token, *server.env.values()]
        own = Redactor([value.reveal() for value in known if isinstance(value, Secret)])
        self.redactor = owner.registry.redactor.also(own)

    def begin(self) -> asyncio.Task[None]:
        self._running = anyio.CancelScope()
        return asyncio.create_task(self._keep(self._running))

    def stop(self) -> None:
        if self._running is not None:
            self._running.cancel()

    async def _keep(self, running: anyio.CancelScope) -> None:
        """Connect, stay connected, and connect again, until stop() is called."""
        wait = _FIRST_WAIT
        with running:
            while True:
                why = await self._once()
                if running.cancel_called:
                    break  # it went away because mindo stops: nothing to tell
                lasted = anyio.current_time() - self._up_at if self._up_at is not None else 0.0
                if lasted >= self._owner.check_seconds:
                    # It was up for a while; the next attempt is made soon again. One that
                    # is lost as soon as it is made does not count: that would go on, with
                    # a report each time, every second.
                    wait = _FIRST_WAIT
                await self._now(ServerState("down", why, self.state.problems))
                await self._owner.sleep(wait)
                wait = min(wait * 2, self._owner.longest_wait)
        self.tried.set()  # nobody is left waiting for it

    async def _once(self) -> str:
        """One connection, from connecting to the moment it is lost. Says why it ended.

        Limits of time, here and everywhere a connection is open, are cancel scopes of
        anyio and never asyncio.timeout() or Task.cancel(). When a connection is closed,
        the library shields the end of a local server from the former only: one of the
        latter in that moment leaves the process running and the task waiting for good.
        """
        self._up_at = None
        self._last_words = why = ""
        self._asked_at, seconds = anyio.current_time(), self._owner.connect_seconds
        limit = anyio.CancelScope(deadline=self._asked_at + seconds)
        try:
            with limit:
                async with self._owner.connect(self.server) as client:
                    try:
                        offered, more = await self._offered(client)
                        limit.deadline = math.inf
                        await self._owner.turn_of(self)
                        why = await self._stay(client, offered, more)
                    except Exception as error:
                        why = self._in_a_line(self._why(error, self._asked_at))
                    # Closed in a scope that is cancelled, a connection is given a few
                    # seconds to end in good order; in any other, as many as it takes.
                    limit.cancel()
        except Exception as error:
            if not limit.cancel_called:
                why = self._in_a_line(self._why(error, self._asked_at))
        finally:
            self._client = None
        why = why or f"no answer within {seconds:g} seconds"
        if self._up_at is None and self._last_words:
            # It never came to an answer; what it wrote before it ended tells most.
            why = self._in_a_line(f"{why}. It wrote: {self._last_words}")
        return why

    async def _stay(self, client: Any, offered: list[Any], more: bool) -> str:
        """Hand calls to the connection for as long as it lasts. Says why it is given up."""
        self._client = client
        self._up_at = anyio.current_time()
        self._doubt.clear()
        while True:
            await self._now(ServerState("connected", "", self._taken(offered, more)))
            await self._time_for_a_look()
            if self._client is None:
                # Said before the connection is closed, which can take a while.
                await self._now(ServerState("down", self._ended, self.state.problems))
                return self._ended
            # Asking for its tools shows whether it is still there, and takes up what it
            # offers since.
            self._asked_at, seconds = anyio.current_time(), self._owner.connect_seconds
            with anyio.move_on_after(seconds) as look:
                offered, more = await self._offered(client)
            if look.cancelled_caught and self._heard_at < self._asked_at:
                return f"no answer within {seconds:g} seconds"
            # Where it said anything meanwhile the server is there, and has much to do.

    async def _time_for_a_look(self) -> None:
        """Wait until a call went wrong or was not answered in time, or until nothing was
        asked of the server for a while. While calls are under way and go well it is left
        alone: a server that does one thing at a time answers nothing else meanwhile, and
        is not gone for that."""
        while not self._doubt.is_set():
            with anyio.move_on_after(self._owner.check_seconds) as quiet:
                await self._doubt.wait()
            if quiet.cancelled_caught and not self._calls:
                return
        self._doubt.clear()

    def heard(self) -> None:
        self._heard_at = anyio.current_time()

    def complains(self, line: str) -> None:
        self._last_words = line

    def refused(self, status: int) -> None:
        self._refusal = (status, anyio.current_time())

    def _was_refused(self, since: float) -> bool:
        return self._refusal[1] >= since

    def _why(self, error: BaseException, since: float) -> str:
        """What went wrong, with the HTTP status if the server has refused with one since."""
        said = _said(error)
        return f"HTTP {self._refusal[0]} ({said})" if self._was_refused(since) else said

    def _in_a_line(self, text: str, longest: int = _LONGEST_DETAIL) -> str:
        """The text in one line that is not too long. The secrets of the server are hidden
        first: one with two spaces in it is not found any more once they are one."""
        return " ".join(self.redactor.head(text, 10 * longest).split())[:longest]

    async def _now(self, state: ServerState) -> None:
        before, self.state = self.state, state
        self.tried.set()  # before anyone is told, which can take a while
        if state.state == before.state:
            return
        if state.state == "down":
            _LOG.warning("MCP server %s is not connected: %s", self.server.name, state.detail)
        elif before.state == "down":
            _LOG.info("MCP server %s is connected again", self.server.name)
        else:
            return  # connected at the start: nothing to tell
        await self._owner.tell(self.server.name, state.state, state.detail)

    async def _offered(self, client: Any) -> tuple[list[Any], bool]:
        """The tools the server offers, and whether there are more than are taken."""
        offered: list[Any] = []
        cursor = None
        for _ in range(_MOST_PAGES):
            page = await client.list_tools(cursor=cursor)
            offered += page.tools
            cursor = page.next_cursor
            if not cursor or len(offered) >= _MOST_TOOLS:
                break
        return offered[:_MOST_TOOLS], bool(cursor) or len(offered) > _MOST_TOOLS

    def _taken(self, offered: list[Any], more: bool) -> tuple[str, ...]:
        """Add the tools to the registry, those that are not there yet. Gives what is
        amiss with what the server offers or with what is written for it."""
        server = self.server
        problems = []
        if more:
            problems.append(f"it offers more tools than mindo takes; {len(offered)} are taken")
        usable: dict[str, Any] = {}
        unusable = 0
        for tool in offered:
            if not _usable(tool.name) or self.redactor.text(tool.name) != tool.name:
                unusable += 1
            elif tool.name in usable:
                problems.append(f'it offers "{tool.name}" more than once; the first one is taken')
            else:
                usable[tool.name] = tool
        if unusable:
            problems.append(f"it offers {unusable} tools without a usable name; they are left out")
        # A class written for a tool that is not there was meant for another one, which
        # would be left with the class of the whole server. Until that is set right,
        # nothing here runs freely that has no class of its own.
        default: ActionClass = server.default_class
        unknown = [key for key in server.tools if key not in usable]
        if unknown:
            default = default if default == "forbidden" else "approval"
            names = ", ".join(f'"{key}"' for key in unknown)
            problems.append(
                f"tools: {names} is not offered by this server; until that is set right, its"
                " tools that have no class of their own need approval"
            )
        for name, tool in usable.items():
            problem = self._add(name, tool, default)
            if problem:
                problems.append(problem)
        return tuple(problems)

    def _add(self, name: str, tool: Any, default: ActionClass) -> str | None:
        """Add one tool to the registry; says what is amiss with it, if anything is."""
        full = f"mcp.{self.server.name}.{name}"
        if full in self._amiss:
            return self._amiss[full]  # added when the list was read before
        another = f'its tool "{name}" would be "{full}", which is another tool; it is left out'
        if full in self._owner.added:
            return another
        rules = _rules(tool)
        # What the server says of the tool goes to the LLM too, and past the registry.
        told = self._in_a_line(tool.description or tool.title or name, _LONGEST_DESCRIPTION)
        spec = ToolSpec(full, told, self.redactor.data(rules or {"type": "object"}))
        action_class, reversible = registered_class(default, self.server.tools, name)
        changes = action_class != "read"

        async def run(arguments: Mapping[str, Any], context: Any) -> Any:
            return await self.call(name, arguments, changes)

        try:
            added = Tool(spec, action_class, run, reversible, redactor=self.redactor)
            self._owner.registry.add(added)
        except ValueError:
            return another
        self._owner.added.add(full)
        if tool.annotations is not None and tool.annotations.read_only_hint:
            self._owner.read_only.add(full)
        self._amiss[full] = None
        if rules is None:
            self._amiss[full] = (
                f'the rules for the arguments of "{name}" cannot be used; anything is accepted'
            )
        return self._amiss[full]

    async def call(self, tool: str, arguments: Mapping[str, Any], changes: bool) -> Any:
        """Call a tool of the server. Whatever comes of it is given back, not raised."""
        seconds = self._owner.call_seconds
        client = self._client
        if client is None:
            detail = f"the MCP server {self.server.name} is not connected. mindo keeps trying."
            return Unsuccessful({"error": "unavailable", "detail": detail})
        # Said of every call that did not get the answer of the tool itself. The errors of
        # the library do not tell a server that refused a call from one that carried it
        # out and then answered something that cannot be read.
        unsure = " The call may have been carried out all the same." if changes else ""
        began = anyio.current_time()
        self._calls += 1
        try:
            # The limit of the library runs from the moment the call has been sent; where
            # the server takes nothing in, that moment never comes.
            with anyio.fail_after(seconds):
                result = await client.call_tool(tool, dict(arguments), read_timeout_seconds=seconds)
            self.heard()
            read = _read(result)
            # A tool that says it has failed may have done a part of it.
            return MaybeDone(read) if isinstance(read, Unsuccessful) else read
        except RequestTimeoutError, TimeoutError:
            self._doubt.set()
            detail = f"no answer within {seconds:g} seconds.{unsure}"
            return MaybeDone({"error": "timeout", "detail": detail})
        except _GONE as error:
            why = self._why(error, began)
            if self._client is client:  # and not one that was made since
                self._client, self._ended = None, self._in_a_line(why)
                self._doubt.set()
            return MaybeDone({"error": "connection", "detail": f"{why}.{unsure}"})
        except Exception as error:
            # That may be this call or the whole server. A look at it will tell.
            self._doubt.set()
            kind = "connection" if self._was_refused(began) else "tool"
            detail = f"{self._why(error, began)}.{unsure}"
            return MaybeDone({"error": kind, "detail": detail})
        finally:
            self._calls -= 1


class McpServers:
    """The connections to the registered MCP servers.

    start() connects to each and adds its tools to the registry; a server that cannot be
    reached within connect_seconds is left out and tried again in the background. on_change
    is told when a server goes away and when it is back.
    """

    def __init__(
        self,
        servers: Sequence[McpServer],
        registry: Registry,
        *,
        on_change: OnChange | None = None,
        connect: Connect | None = None,
        sleep: Sleep = asyncio.sleep,
        connect_seconds: float = 30.0,
        call_seconds: float = 60.0,
        check_seconds: float = 60.0,
    ) -> None:
        self.registry = registry
        self.sleep = sleep
        self.connect_seconds = connect_seconds
        self.call_seconds = call_seconds
        self.check_seconds = check_seconds
        # So that no more than five minutes pass from one attempt to the next, with what
        # an attempt itself may take and what it may take to close the last connection.
        self.longest_wait = max(_FIRST_WAIT, _LONGEST_GAP - connect_seconds - _LONGEST_CLOSING)
        self.connect: Connect = connect or self._connect
        self.read_only: set[str] = set()  # those that their server says change nothing
        self.added: set[str] = set()  # every tool of an MCP server that is in the registry
        self._on_change = on_change
        self._links = [_Link(server, self) for server in servers]
        self._tasks: list[asyncio.Task[None]] = []

    def _connect(self, server: McpServer) -> Any:
        link = next(link for link in self._links if link.server is server)
        if server.command is None:
            through = _remote(server, link.refused)
        else:
            through = _local(server, link.redactor, link.complains)
        return Client(
            _hearing(through, link.heard),
            read_timeout_seconds=None,  # whoever asks has a limit of its own
            client_info=types.Implementation(name="mindo", version=__version__),
            # What a tool gives back is data to be read, whatever the server said of it.
            validate_tool_results=False,
            cache=None,
        )

    async def turn_of(self, link: _Link) -> None:
        """Wait until the servers written before this one have had their first attempt.

        Where two servers come to the same name for a tool, the one written first has
        it, whichever of them answers sooner.
        """
        for earlier in self._links[: self._links.index(link)]:
            await earlier.tried.wait()

    async def tell(self, name: str, state: str, detail: str) -> None:
        """Tell on_change. In a task of its own: whatever becomes of it, the connections
        are kept, and it holds them up for a few seconds at most."""
        on_change = self._on_change
        if on_change is None:
            return

        async def telling() -> None:
            told = on_change(name, state, detail)
            if inspect.isawaitable(told):
                await told

        task = asyncio.create_task(telling())
        try:
            await asyncio.wait([task], timeout=_LONGEST_TELLING)
        finally:
            late = task.cancel()  # does nothing to one that is done
        error = None if late or task.cancelled() else task.exception()
        if late or task.cancelled() or error is not None:
            _LOG.error("could not tell that MCP server %s is %s", name, state, exc_info=error)

    async def start(self) -> None:
        """Connect to every server and come back when each has answered or been given up
        on for now."""
        for library in ("mcp", "httpx2"):
            # They tell of every request, with its whole address, and of session IDs.
            logging.getLogger(library).setLevel(logging.WARNING)
        self._tasks = [link.begin() for link in self._links]
        await asyncio.gather(*(link.tried.wait() for link in self._links))

    async def stop(self) -> None:
        """Close every connection. A server that is a local command is stopped."""
        for link in self._links:
            link.stop()
        if self._tasks:
            _, stuck = await asyncio.wait(self._tasks, timeout=_LONGEST_CLOSING)
            for task in stuck:  # mindo stops all the same
                _LOG.error("a connection to an MCP server could not be closed")
                task.cancel()
        self._tasks = []

    def status(self) -> dict[str, ServerState]:
        """How it stands with each server, by its name."""
        return {link.server.name: link.state for link in self._links}

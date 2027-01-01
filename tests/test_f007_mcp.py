"""MCP tools."""

import asyncio
import io
import json
import logging
import os
import sys
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
import uvicorn
from fakes.mcp_server import PICTURE, build
from mcp import Client
from mcp.shared.exceptions import ConnectionClosedError
from pydantic import TypeAdapter, ValidationError

from mindo.config.model import McpServer
from mindo.llm import Message, Reply, ToolCall, check_calls
from mindo.logs import setup_logging
from mindo.redact import Redactor
from mindo.tools import Registry
from mindo.tools.mcp import McpServers

SERVER = str(Path(__file__).parent / "fakes" / "mcp_server.py")
ONE_AT_A_TIME = str(Path(__file__).parent / "fakes" / "mcp_one_at_a_time.py")
KEY = "wiki-key-Zq9Kx7Lm2Pw4"
ENV = {"WIKI_KEY": KEY}
WITH_IT = {"token": "${WIKI_KEY}"}
# As long as real ones are: an error that shows a value with its middle left out leaves
# more than half of it.
LONG = "ghp_Zq9Kx7Lm2Pw4Rt6Yb8Nc1Vd3Hf5Jg0SaQeUi"
SILENT = [sys.executable, "-c", "import time; time.sleep(60)"]


def local(name: str = "wiki", *flags: str, **more: Any) -> McpServer:
    """A server that is a command on this machine: the stand-in, run for real."""
    written = {
        "name": name,
        "command": [sys.executable, SERVER, "--name", name, *flags],
        "default_class": "read",
        **more,
    }
    return McpServer.model_validate(written, context={"env": ENV})


def remote(name: str = "wiki", url: str = "https://mcp.example.com/mcp", **more: Any) -> McpServer:
    written = {"name": name, "url": url, "default_class": "read", **more}
    return McpServer.model_validate(written, context={"env": ENV})


class InProcess:
    """Connects to stand-in servers in this process, one for each name, built as told."""

    def __init__(self, **built: dict[str, Any]) -> None:
        self.built = built
        self.servers: dict[str, Any] = {}
        self.connected: list[str] = []

    def __call__(self, server: McpServer) -> Any:
        if server.name not in self.servers:
            self.servers[server.name] = build(server.name, **self.built.get(server.name, {}))
        self.connected.append(server.name)
        return Client(self.servers[server.name], cache=None)


class Events:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []
        self.details: list[str] = []

    def __call__(self, name: str, state: str, detail: str) -> None:
        self.seen.append((name, state))
        self.details.append(detail)


@asynccontextmanager
async def running(
    *servers: McpServer, registry: Registry | None = None, **more: Any
) -> AsyncIterator[tuple[McpServers, Registry]]:
    registry = registry or Registry(Redactor([KEY]))
    connections = McpServers(list(servers), registry, **more)
    await connections.start()
    try:
        yield connections, registry
    finally:
        await connections.stop()


async def content_of(registry: Registry, name: str, **arguments: Any) -> str:
    outcome = await registry.call(name, arguments)
    assert outcome.status == "done", outcome
    assert outcome.worked is not outcome.content.startswith('{"error": "')
    return outcome.content


async def until(condition: Callable[[], bool], seconds: float = 10.0) -> None:
    for _ in range(int(seconds / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("it did not come about in time")


def names_of(registry: Registry) -> list[str]:
    return [spec.name for spec in registry.specs(forbidden_too=True)]


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_tools_of_a_local_server_are_listed_and_can_be_called() -> None:
    async with running(local()) as (connections, registry):
        specs = {spec.name: spec for spec in registry.specs()}
        found = await content_of(registry, "mcp.wiki.search", query="blue shoes")
        made = await content_of(registry, "mcp.wiki.create_page", title="주문 안내")

        assert list(specs)[:3] == [
            "mcp.wiki.search",
            "mcp.wiki.create_page",
            "mcp.wiki.delete_page",
        ]
        assert specs["mcp.wiki.search"].description == "Search the pages"
        assert specs["mcp.wiki.search"].parameters == {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }
        assert found == "wiki: results for blue shoes"
        assert json.loads(made) == {"id": 2, "title": "주문 안내", "by": "wiki"}
        state = connections.status()["wiki"]
        assert (state.state, state.problems) == ("connected", ())


@asynccontextmanager
async def served(app: Any, port: int = 0) -> AsyncIterator[int]:
    """The application served over HTTP on this machine; gives the port."""
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical")
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    try:
        await until(lambda: server.started)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = server.force_exit = True
        await serving


def behind_a_token(app: Any, token: str, seen: list[dict[bytes, bytes]]) -> Any:
    """The application for those who send the token, and 401 for everyone else."""

    async def guarded(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            seen.append(headers)
            if headers.get(b"authorization") != f"Bearer {token}".encode():
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b"who are you"})
                return
        await app(scope, receive, send)

    return guarded


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_server_over_http_is_reached_with_its_token() -> None:
    seen: list[dict[bytes, bytes]] = []
    app = behind_a_token(build("wiki").streamable_http_app(), KEY, seen)
    async with served(app) as port:
        server = remote(url=f"http://127.0.0.1:{port}/mcp", **WITH_IT)
        async with running(server) as (connections, registry):
            found = await content_of(registry, "mcp.wiki.search", query="blue")

            assert found == "wiki: results for blue"
            assert connections.status()["wiki"].state == "connected"
            assert "mcp.wiki.delete_page" in names_of(registry)
    assert seen
    assert all(headers.get(b"authorization") == f"Bearer {KEY}".encode() for headers in seen)


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_list_of_tools_is_read_to_its_end() -> None:
    connect = InProcess(wiki={"pages": 4})
    async with running(remote(), connect=connect) as (connections, registry):
        assert len(names_of(registry)) == 12
        assert "mcp.wiki.echo" in names_of(registry)
        assert connections.status()["wiki"].problems == ()


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_list_of_tools_without_end_is_read_up_to_a_limit() -> None:
    connect = InProcess(wiki={"endless": True}, notes={})
    async with running(remote("wiki"), remote("notes"), connect=connect) as (connections, registry):
        of_wiki = [name for name in names_of(registry) if name.startswith("mcp.wiki.")]

        assert 0 < len(of_wiki) <= 1_000
        assert "mcp.wiki.tool_0" in of_wiki
        assert any("more tools" in problem for problem in connections.status()["wiki"].problems)
        assert await content_of(registry, "mcp.notes.search", query="x") == "notes: results for x"


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_tools_carry_the_class_the_operator_wrote() -> None:
    written = {"delete_page": "forbidden", "create_page": {"class": "approval", "reversible": "no"}}
    async with running(remote(tools=written), connect=InProcess()) as (connections, registry):
        read = await registry.call("mcp.wiki.search", {"query": "x"})
        asked = await registry.call("mcp.wiki.create_page", {"title": "x"})
        refused = await registry.call("mcp.wiki.delete_page", {"id": 1})

        assert read.status == "done"
        assert (asked.status, asked.reversible) == ("needs_approval", "no")
        assert refused.status == "forbidden"
        assert "mcp.wiki.delete_page" not in [spec.name for spec in registry.specs()]
        assert connections.status()["wiki"].problems == ()


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_class_written_for_a_tool_that_is_not_there_frees_no_other_tool() -> None:
    # Meant for delete_page and mistyped. As written, delete_page would be free to run.
    written = {"delete_pages": "approval"}
    connect = InProcess()
    async with running(remote(tools=written), connect=connect) as (connections, registry):
        deleted = await registry.call("mcp.wiki.delete_page", {"id": 1})
        read = await registry.call("mcp.wiki.search", {"query": "x"})

        assert deleted.status == "needs_approval"
        assert read.status == "needs_approval"
        assert connect.servers["wiki"].calls == []
        (problem,) = connections.status()["wiki"].problems
        assert "delete_pages" in problem


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_class_written_for_a_tool_that_is_not_there_lifts_nothing_either() -> None:
    server = remote(default_class="forbidden", tools={"serach": "read", "echo": "read"})
    async with running(server, connect=InProcess()) as (_, registry):
        deleted = await registry.call("mcp.wiki.delete_page", {"id": 1})
        echoed = await registry.call("mcp.wiki.echo", {"value": "x"})

        assert deleted.status == "forbidden"
        assert echoed.status == "done"  # it has a class of its own


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_result_that_is_not_what_the_server_promised_comes_back_all_the_same() -> (
    None
):
    async with running(local("wiki", "--odd")) as (_, registry):
        told = json.loads(await content_of(registry, "mcp.wiki.promises"))

        assert told == {"text": "an answer", "structured": {"nothing": "of the kind"}}


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_result_of_any_kind_comes_back_as_something_to_read() -> None:
    async with running(remote(), connect=InProcess()) as (_, registry):
        text = await content_of(registry, "mcp.wiki.search", query="x")
        data = await content_of(registry, "mcp.wiki.create_page", title="t")
        failed = await content_of(registry, "mcp.wiki.fail")
        failed_in_data = await content_of(registry, "mcp.wiki.fail_in_data")
        picture = await content_of(registry, "mcp.wiki.picture")

        why = {"reason": "the page is locked", "until": "noon"}
        assert json.loads(failed_in_data) == {"error": "tool", "detail": why}

        assert text == "wiki: results for x"
        assert json.loads(data) == {"id": 2, "title": "t", "by": "wiki"}
        assert json.loads(failed) == {"error": "tool", "detail": "the page is locked"}
        assert picture == "a picture:\n(image/png, 25 bytes)"
        assert PICTURE not in picture


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_local_server_gets_its_own_environment_and_not_that_of_mindo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MINDO_LLM_KEY", "a-secret-of-mindo-itself")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "another-secret-of-mindo")
    server = local(env={"WIKI_KEY": "${WIKI_KEY}", "WIKI_SPACE": "${WIKI_KEY}"})
    async with running(server, registry=Registry(Redactor([]))) as (_, registry):
        told = json.loads(await content_of(registry, "mcp.wiki.environment"))

        # The server answered in words and in data that say different things: both come.
        assert told["text"] == "the environment"
        variables = told["structured"]["variables"]
        assert "MINDO_LLM_KEY" not in variables
        assert "AWS_SECRET_ACCESS_KEY" not in variables
        assert "a-secret-of-mindo-itself" not in json.dumps(told)
        # What the operator wrote for this server is there. Its value is hidden on the
        # way back, also from a registry that was told of no secret.
        assert variables["WIKI_KEY"] == "***"
        assert variables["WIKI_SPACE"] == "***"
        assert "PATH" in variables


UNREACHABLE = {
    "no such command": {"command": ["/no/such/command"]},
    "a command that stops at once": {"command": [sys.executable, "-c", "raise SystemExit(2)"]},
    "an address nobody listens at": {"url": "http://127.0.0.1:9/mcp"},
}


@pytest.mark.ac("AC-003-2")
@pytest.mark.parametrize("why", UNREACHABLE)
async def test_ac_003_2_server_that_cannot_be_reached_is_left_out_and_the_rest_works(
    why: str,
) -> None:
    broken = McpServer.model_validate({"name": "broken", **UNREACHABLE[why]})
    events = Events()
    waits: list[float] = []

    async def no_retry(seconds: float) -> None:
        waits.append(seconds)
        await asyncio.Event().wait()

    async with running(broken, local(), on_change=events, sleep=no_retry) as (
        connections,
        registry,
    ):
        found = await content_of(registry, "mcp.wiki.search", query="x")

        assert found == "wiki: results for x"
        assert not any(name.startswith("mcp.broken.") for name in names_of(registry))
        state = connections.status()
        assert state["wiki"].state == "connected"
        assert state["broken"].state == "down"
        assert state["broken"].detail
        assert events.seen == [("broken", "down")]
        assert waits == [1.0]


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_that_refuses_the_token_is_left_out() -> None:
    seen: list[dict[bytes, bytes]] = []
    app = behind_a_token(build("wiki").streamable_http_app(), "another-token", seen)
    events = Events()
    async with served(app) as port:
        server = remote(url=f"http://127.0.0.1:{port}/mcp", **WITH_IT)
        async with running(server, on_change=events) as (connections, registry):
            assert names_of(registry) == []
            assert connections.status()["wiki"].state == "down"
            assert events.seen == [("wiki", "down")]
            assert "HTTP 401" in connections.status()["wiki"].detail
            assert KEY not in connections.status()["wiki"].detail


def http_app() -> Any:
    return build("wiki").streamable_http_app()


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_over_http_that_stops_is_reported_and_reached_again() -> None:
    events = Events()
    async with served(http_app()) as port:
        connections_and_registry = running(
            remote(url=f"http://127.0.0.1:{port}/mcp"), on_change=events, sleep=shortly
        )
        connections, registry = await connections_and_registry.__aenter__()
        assert await content_of(registry, "mcp.wiki.search", query="x") == "wiki: results for x"
    try:
        gone = json.loads(await content_of(registry, "mcp.wiki.search", query="x"))
        await until(lambda: connections.status()["wiki"].state == "down")

        assert gone["error"] == "connection"
        await until(lambda: len(events.seen) >= 1)
        assert events.seen == [("wiki", "down")]

        async with served(http_app(), port):
            await until(lambda: connections.status()["wiki"].state == "connected")
            assert await content_of(registry, "mcp.wiki.search", query="y") == "wiki: results for y"
            await until(lambda: len(events.seen) >= 2)
            assert events.seen == [("wiki", "down"), ("wiki", "connected")]
    finally:
        await connections_and_registry.__aexit__(None, None, None)


async def shortly(seconds: float) -> None:
    await asyncio.sleep(0.05)


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_that_was_restarted_and_forgot_the_session_is_reached_again() -> None:
    events = Events()

    def with_a_session(server: McpServer) -> Any:
        # As with servers that speak the protocol as it was before 2026.
        return Client(str(server.url), mode="legacy", cache=None)

    async with served(http_app()) as port:
        server = remote(url=f"http://127.0.0.1:{port}/mcp")
        connections_and_registry = running(
            server, connect=with_a_session, on_change=events, sleep=shortly
        )
        _, registry = await connections_and_registry.__aenter__()
        assert await content_of(registry, "mcp.wiki.search", query="x") == "wiki: results for x"
    try:
        async with served(http_app(), port):
            forgotten = json.loads(await content_of(registry, "mcp.wiki.search", query="x"))
            await until(lambda: len(events.seen) == 2)
            again = await content_of(registry, "mcp.wiki.search", query="y")

            assert forgotten["error"] == "connection"
            assert again == "wiki: results for y"
            assert events.seen == [("wiki", "down"), ("wiki", "connected")]
    finally:
        await connections_and_registry.__aexit__(None, None, None)


@pytest.mark.ac("AC-003-2")
@pytest.mark.parametrize("status", [401, 503])
async def test_ac_003_2_server_that_begins_to_refuse_is_reported_until_it_does_not(
    status: int,
) -> None:
    refusing = False
    app = http_app()

    async def moody(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and refusing:
            await send({"type": "http.response.start", "status": status, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await app(scope, receive, send)

    events = Events()
    async with served(moody) as port:
        server = remote(url=f"http://127.0.0.1:{port}/mcp")
        async with running(server, on_change=events, sleep=shortly) as (connections, registry):
            refusing = True
            refused = json.loads(await content_of(registry, "mcp.wiki.search", query="x"))
            await until(lambda: connections.status()["wiki"].state == "down")

            assert f"HTTP {status}" in refused["detail"]
            await until(lambda: len(events.seen) >= 1)
            assert f"HTTP {status}" in events.details[0]

            refusing = False
            await until(lambda: connections.status()["wiki"].state == "connected")
            assert await content_of(registry, "mcp.wiki.search", query="y") == "wiki: results for y"
            await until(lambda: len(events.seen) >= 2)
            assert events.seen == [("wiki", "down"), ("wiki", "connected")]


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_over_http_that_says_no_to_one_call_is_not_taken_for_gone() -> None:
    # An error of the protocol may come with a status that fits it, such as 400.
    app = http_app()
    refusing = False

    async def strict(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not refusing:
            await app(scope, receive, send)
            return
        asked = json.loads((await receive())["body"])
        error = {"code": -32602, "message": "no page is called that"}
        said = json.dumps({"jsonrpc": "2.0", "id": asked["id"], "error": error}).encode()
        kind = [(b"content-type", b"application/json")]
        await send({"type": "http.response.start", "status": 400, "headers": kind})
        await send({"type": "http.response.body", "body": said})

    events = Events()
    async with served(strict) as port:
        server = remote(url=f"http://127.0.0.1:{port}/mcp")
        async with running(server, on_change=events) as (_, registry):
            refusing = True
            refused = json.loads(await content_of(registry, "mcp.wiki.search", query="x"))
            refusing = False

            assert refused["error"] == "tool"
            assert "no page is called that" in refused["detail"]
            assert await content_of(registry, "mcp.wiki.search", query="y") == "wiki: results for y"
            assert events.seen == []


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_at_work_on_a_long_call_is_not_taken_for_gone() -> None:
    # It answers nothing else meanwhile. Given up on, it would be stopped in the middle.
    events = Events()
    async with running(local(), on_change=events, check_seconds=0.1) as (connections, registry):
        connections.connect_seconds = 0.3
        worked = await content_of(registry, "mcp.wiki.work", seconds=1.5)

        assert worked == "done"
        assert events.seen == []


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_start_does_not_wait_for_a_server_that_says_nothing() -> None:
    silent = McpServer.model_validate({"name": "silent", "command": SILENT})
    started = asyncio.get_running_loop().time()

    async with running(silent, connect_seconds=0.5) as (connections, _):
        took = asyncio.get_running_loop().time() - started

        assert took < 10
        assert connections.status()["silent"].state == "down"
        assert "0.5 seconds" in connections.status()["silent"].detail


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_that_says_nothing_keeps_no_other_from_being_used() -> None:
    real = InProcess()

    def connect(server: McpServer) -> Any:
        return Slow(real(server), opening=60.0 if server.name == "silent" else 0.0)

    async with running(remote("silent"), remote(), connect=connect, connect_seconds=1.0) as (
        connections,
        registry,
    ):
        assert connections.status()["silent"].state == "down"
        assert await content_of(registry, "mcp.wiki.search", query="x") == "wiki: results for x"


class Moody:
    """An application over HTTP that a test can put in a mood."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.hangs_on: tuple[str, ...] = ()  # takes these requests and never answers
        self.refuses_with: int | None = None
        # What it answers to the call of a tool instead of an answer.
        self.answers_a_call: Callable[[dict[bytes, bytes]], tuple[int, str, bytes]] | None = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        body, more = b"", True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        if scope["method"] in self.hangs_on:
            await asyncio.Event().wait()
        answer = None
        if self.refuses_with is not None:
            answer = (self.refuses_with, "text/plain", b"")
        elif self.answers_a_call is not None and b'"tools/call"' in body:
            answer = self.answers_a_call(dict(scope["headers"]))
        if answer is not None:
            status, kind, said = answer
            headers = [(b"content-type", kind.encode())]
            await send({"type": "http.response.start", "status": status, "headers": headers})
            await send({"type": "http.response.body", "body": said})
            return
        given = False

        async def again() -> Any:
            nonlocal given
            if given:
                return await receive()
            given = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, again, send)


def as_before_2026(server: McpServer) -> Any:
    """A connection of the older kind, with a session, as most servers still have it."""
    return Client(str(server.url), mode="legacy", cache=None)


@pytest.mark.ac("AC-003-2")
@pytest.mark.parametrize("kind", ["with a session", "without"])
async def test_ac_003_2_calls_to_a_server_that_hangs_come_back_and_it_is_reported(
    kind: str,
) -> None:
    # A task that keeps calling: the server is never idle, and is found out all the same.
    moody = Moody(http_app())
    events = Events()
    more: dict[str, Any] = {"connect": as_before_2026} if kind == "with a session" else {}
    clock = asyncio.get_running_loop().time
    async with served(moody) as port:
        server = remote(url=f"http://127.0.0.1:{port}/mcp")
        async with running(server, on_change=events, call_seconds=0.5, **more) as (
            connections,
            registry,
        ):
            connections.connect_seconds = 0.5
            moody.hangs_on = ("POST",)
            for _ in range(4):
                started = clock()
                late = json.loads(await content_of(registry, "mcp.wiki.search", query="x"))
                assert clock() - started < 9, "the call did not come back in time"
                assert late["error"] in ("timeout", "connection", "unavailable")
            await until(lambda: events.seen[:1] == [("wiki", "down")])


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_local_server_that_reads_nothing_holds_up_no_call() -> None:
    # What is sent to it stays in the pipe, and the pipe is full: not even the limit of
    # the library for an answer begins to run.
    events = Events()
    async with running(local(), on_change=events, call_seconds=0.5, sleep=shortly) as (
        connections,
        registry,
    ):
        clock = asyncio.get_running_loop().time
        connections.connect_seconds = 5.0  # what a look at it may take, from here on
        given: list[tuple[str, dict[str, Any]]] = [
            ("work", {"seconds": 60}),
            ("echo", {"value": "x" * 400_000}),
            ("search", {"query": "x"}),
        ]
        for name, arguments in given:
            started = clock()
            late = json.loads(await content_of(registry, f"mcp.wiki.{name}", **arguments))
            assert clock() - started < 9, "the call did not come back in time"
            assert late["error"] in ("timeout", "connection", "unavailable")

        await until(lambda: ("wiki", "down") in events.seen, 20)
        await until(lambda: ("wiki", "connected") in events.seen, 20)
        assert await content_of(registry, "mcp.wiki.search", query="y") == "wiki: results for y"


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_call_that_cannot_even_be_sent_comes_back() -> None:
    # The server is at work, and what was sent to it last fills the pipe. Both calls were
    # given up by the caller: none ran out of time, which would have had the server
    # looked at and the connection closed.
    async with running(local(), call_seconds=1.0) as (_, registry):
        for name, arguments in (("work", {"seconds": 60}), ("echo", {"value": "x" * 400_000})):
            given_up = asyncio.create_task(registry.call(f"mcp.wiki.{name}", arguments))
            await asyncio.sleep(0.3)
            given_up.cancel()
            await asyncio.wait([given_up])

        call = asyncio.create_task(content_of(registry, "mcp.wiki.search", query="x"))
        done, _ = await asyncio.wait([call], timeout=12)
        call.cancel()

        assert done, "the call did not come back"
        assert json.loads(call.result())["error"] == "timeout"


def repeats_the_key(headers: dict[bytes, bytes]) -> tuple[int, str, bytes]:
    sent = headers[b"authorization"].decode()
    said = {"message": "upstream refused the request", "sent": {"authorization": sent}}
    return 200, "application/json", json.dumps(said).encode()


BAD_ANSWERS: dict[str, Callable[[dict[bytes, bytes]], tuple[int, str, bytes]]] = {
    "a web page": lambda headers: (200, "text/html", b"<p>Welcome</p>"),
    "json that is broken": lambda headers: (200, "application/json", b'{"jsonrpc": "2.0", "id'),
    "json of another kind": repeats_the_key,
    "accepted, and no more": lambda headers: (202, "application/json", b""),
    "too many requests, as json": lambda headers: (429, "application/json", b'{"error": "slow"}'),
    "unavailable": lambda headers: (503, "text/plain", b""),
}


@pytest.mark.ac("AC-003-2")
@pytest.mark.parametrize("bad", BAD_ANSWERS)
async def test_ac_003_2_call_that_got_no_proper_answer_may_have_been_carried_out(bad: str) -> None:
    moody = Moody(http_app())
    events = Events()
    async with served(moody) as port:
        server = remote(
            url=f"http://127.0.0.1:{port}/mcp", tools={"create_page": "write"}, **WITH_IT
        )
        async with running(server, on_change=events) as (_, registry):
            moody.answers_a_call = BAD_ANSWERS[bad]
            made = await asyncio.gather(
                *(content_of(registry, "mcp.wiki.create_page", title="x") for _ in range(4))
            )
            read = json.loads(await content_of(registry, "mcp.wiki.search", query="x"))
            moody.answers_a_call = None

            for one in made:
                assert "may have been carried out" in json.loads(one)["detail"]
                assert ("HTTP 503" in one) == (bad == "unavailable")
                assert ("HTTP 429" in one) == (bad.startswith("too many"))
            assert read["error"] in ("tool", "connection")
            assert "may have been carried out" not in read["detail"]
            # The server is there and answers: one bad answer is no reason to give it up.
            assert await content_of(registry, "mcp.wiki.search", query="y") == "wiki: results for y"
            assert events.seen == []


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_reason_is_not_taken_from_an_answer_of_long_ago() -> None:
    moody = Moody(http_app())
    events = Events()
    async with served(moody) as port:
        server = remote(url=f"http://127.0.0.1:{port}/mcp")
        both = running(server, on_change=events, check_seconds=0.3)
        connections, registry = await both.__aenter__()
        moody.answers_a_call = BAD_ANSWERS["unavailable"]
        assert "HTTP 503" in await content_of(registry, "mcp.wiki.search", query="x")
        moody.answers_a_call = None
        await asyncio.sleep(0.5)  # time for the look that the refusal called for
        assert connections.status()["wiki"].state == "connected"
    try:
        # Now the server is gone. That has nothing to do with the answer of before.
        await until(lambda: ("wiki", "down") in events.seen)
        assert "HTTP" not in events.details[0]
    finally:
        await both.__aexit__(None, None, None)


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_that_does_not_let_go_of_a_session_is_left_all_the_same() -> None:
    # Asked to end the session, it never answers. That holds up no new attempt.
    moody = Moody(http_app())
    events = Events()
    async with served(moody) as port:
        server = remote(url=f"http://127.0.0.1:{port}/mcp")
        async with running(server, connect=as_before_2026, on_change=events, sleep=shortly) as (
            _,
            registry,
        ):
            moody.hangs_on = ("DELETE",)
            moody.refuses_with = 503
            await content_of(registry, "mcp.wiki.search", query="x")
            await until(lambda: ("wiki", "down") in events.seen)
            moody.refuses_with = None

            await until(lambda: ("wiki", "connected") in events.seen, 15)


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_that_goes_away_after_a_call_is_noticed_too() -> None:
    real = InProcess()
    events = Events()
    made: list[Breakable] = []

    def connect(server: McpServer) -> Breakable:
        made.append(Breakable(real(server)))
        return made[-1]

    async with running(remote(), connect=connect, on_change=events, check_seconds=0.05) as (
        _,
        registry,
    ):
        await content_of(registry, "mcp.wiki.search", query="x")
        made[0].broken = True

        await until(lambda: ("wiki", "down") in events.seen)


@pytest.mark.ac("AC-003-2")
@pytest.mark.parametrize("told", ["slowly", "badly", "and is cancelled"])
async def test_ac_003_2_whoever_is_told_of_it_does_not_hold_up_anything(
    told: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mindo.tools.mcp._LONGEST_TELLING", 0.5)
    broken = McpServer.model_validate({"name": "broken", "url": "http://127.0.0.1:9/mcp"})
    asked: list[str] = []
    waits: list[float] = []

    async def on_change(name: str, state: str, detail: str) -> None:
        asked.append(name)
        if told == "badly":
            raise RuntimeError("nobody to tell")
        if told == "and is cancelled":
            raise asyncio.CancelledError
        await asyncio.sleep(30)

    async def noted(seconds: float) -> None:
        waits.append(seconds)
        await asyncio.sleep(0.05)

    async with running(broken, local(), on_change=on_change, sleep=noted) as (_, registry):
        assert await content_of(registry, "mcp.wiki.search", query="x") == "wiki: results for x"
        # The server is tried again, whatever became of telling somebody that it is down.
        await until(lambda: len(waits) > 2)

        assert asked == ["broken"]
        assert "could not tell that MCP server broken is down" in caplog.text


def test_ac_003_1_servers_can_be_set_up_before_anything_runs() -> None:
    connections = McpServers([remote()], Registry(Redactor([])))

    assert connections.status()["wiki"].state == "starting"


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_that_goes_away_in_a_call_is_reported_and_reached_again() -> None:
    events = Events()
    may_retry = asyncio.Event()

    async def wait_for_the_test(seconds: float) -> None:
        await may_retry.wait()

    async with running(local(), local("notes"), on_change=events, sleep=wait_for_the_test) as (
        connections,
        registry,
    ):
        gone = json.loads(await content_of(registry, "mcp.wiki.die"))
        await until(lambda: connections.status()["wiki"].state == "down")
        meanwhile = json.loads(await content_of(registry, "mcp.wiki.search", query="x"))
        other = await content_of(registry, "mcp.notes.search", query="x")

        assert gone["error"] == "connection"
        assert meanwhile["error"] == "unavailable"
        assert "wiki" in meanwhile["detail"]
        assert other == "notes: results for x"
        assert events.seen == [("wiki", "down")]

        may_retry.set()
        await until(lambda: connections.status()["wiki"].state == "connected")
        again = await content_of(registry, "mcp.wiki.search", query="back")

        assert again == "wiki: results for back"
        await until(lambda: len(events.seen) >= 2)
        assert events.seen == [("wiki", "down"), ("wiki", "connected")]


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_reconnecting_is_tried_ever_less_often_but_every_five_minutes() -> None:
    attempts = 0
    real = InProcess()
    waits: list[float] = []
    events = Events()

    def fails_twelve_times(server: McpServer) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts <= 12:
            raise ConnectionRefusedError("nobody listens there")
        return real(server)

    async def at_once(seconds: float) -> None:
        waits.append(seconds)
        await asyncio.sleep(0)

    async with running(remote(), connect=fails_twelve_times, on_change=events, sleep=at_once) as (
        connections,
        registry,
    ):
        await until(lambda: connections.status()["wiki"].state == "connected")

        # Five minutes from one attempt to the next: the longest wait, with what an attempt
        # may take (30 seconds) and what it may take to close the last one (15).
        assert waits == [1, 2, 4, 8, 16, 32, 64, 128, 255, 255, 255, 255]
        assert await content_of(registry, "mcp.wiki.search", query="x") == "wiki: results for x"
        # Said once that it is away and once that it is back, not at every attempt.
        assert events.seen == [("wiki", "down"), ("wiki", "connected")]


class Breakable:
    """A connection that the test can break while nothing is being asked of it."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.broken = False
        self.fails_with: Exception | None = None  # in a call

    async def __aenter__(self) -> Breakable:
        await self.client.__aenter__()
        return self

    async def __aexit__(self, *error: Any) -> Any:
        return await self.client.__aexit__(*error)

    async def list_tools(self, **more: Any) -> Any:
        if self.broken:
            raise ConnectionClosedError(-32000, "Connection closed")
        return await self.client.list_tools(**more)

    async def call_tool(self, *given: Any, **more: Any) -> Any:
        if self.fails_with is not None:
            raise self.fails_with
        return await self.client.call_tool(*given, **more)


@pytest.mark.ac("AC-003-2")
@pytest.mark.parametrize(
    ("counts_as_long", "waited"),
    [(60.0, [1, 2, 4, 8]), (0.02, [1, 1, 1, 1])],
    ids=["at once", "later"],
)
async def test_ac_003_2_server_that_is_lost_again_at_once_is_tried_ever_less_often(
    counts_as_long: float, waited: list[float]
) -> None:
    # Reported each time it comes and goes: every second, that would flood the messenger.
    real = InProcess()
    made: list[Breakable] = []
    waits: list[float] = []

    def connect(server: McpServer) -> Breakable:
        made.append(Breakable(real(server)))
        return made[-1]

    async def at_once(seconds: float) -> None:
        waits.append(seconds)
        await asyncio.sleep(0)

    async with running(remote(), connect=connect, sleep=at_once, check_seconds=counts_as_long) as (
        connections,
        registry,
    ):
        for lost in range(1, 5):
            await until(lambda: connections.status()["wiki"].state == "connected")
            await asyncio.sleep(0.05)
            made[-1].fails_with = ConnectionClosedError(-32000, "Connection closed")
            assert "connection" in await content_of(registry, "mcp.wiki.search", query="x")
            await until(lambda lost=lost: len(waits) == lost)

        assert waits == waited


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_answer_that_cannot_be_read_does_not_cost_the_connection() -> None:
    real = InProcess()
    made: list[Breakable] = []
    events = Events()

    def connect(server: McpServer) -> Breakable:
        made.append(Breakable(real(server)))
        return made[-1]

    server = remote(tools={"create_page": "write"})
    async with running(server, connect=connect, on_change=events) as (_, registry):
        made[0].fails_with = ValueError("an answer that is no answer")
        read = json.loads(await content_of(registry, "mcp.wiki.search", query="x"))
        made_page = json.loads(await content_of(registry, "mcp.wiki.create_page", title="x"))
        made[0].fails_with = None

        assert read["error"] == made_page["error"] == "tool"
        assert "may have been carried out" not in read["detail"]
        assert "may have been carried out" in made_page["detail"]
        assert await content_of(registry, "mcp.wiki.search", query="y") == "wiki: results for y"
        assert (len(made), events.seen) == (1, [])


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_reason_why_a_server_went_away_is_reported_masked() -> None:
    made: list[Breakable] = []
    events = Events()
    real = InProcess()

    def connect(server: McpServer) -> Breakable:
        made.append(Breakable(real(server)))
        return made[-1]

    server = remote(**WITH_IT)
    registry = Registry(Redactor([]))
    async with running(server, registry=registry, connect=connect, on_change=events) as (
        connections,
        _,
    ):
        made[0].fails_with = ConnectionResetError(f"reset after {KEY}")
        await content_of(registry, "mcp.wiki.search", query="x")
        await until(lambda: ("wiki", "down") in events.seen)

        assert events.details[0] == "ConnectionResetError: reset after ***"
        assert connections.status()["wiki"].detail == events.details[0]


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_that_goes_away_while_idle_is_noticed() -> None:
    real = InProcess()
    made: list[Breakable] = []
    events = Events()

    def connect(server: McpServer) -> Breakable:
        made.append(Breakable(real(server)))
        return made[-1]

    async with running(remote(), connect=connect, on_change=events, check_seconds=0.05) as (
        connections,
        _,
    ):
        assert connections.status()["wiki"].state == "connected"

        made[0].broken = True
        await until(lambda: ("wiki", "down") in events.seen)
        # It is told of after the state is there to be seen.
        await until(lambda: len(events.seen) == 2)

        assert len(made) == 2
        assert connections.status()["wiki"].state == "connected"
        assert events.seen == [("wiki", "down"), ("wiki", "connected")]


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_call_that_takes_too_long_gives_a_result_and_says_what_may_be() -> None:
    server = local(tools={"sleep": "write", "search": "read"}, default_class="read")
    slow_read = local("notes")
    unsure = "may have been carried out"
    async with running(server, slow_read, call_seconds=0.3) as (connections, registry):
        late = json.loads(await content_of(registry, "mcp.wiki.sleep", seconds=5))
        late_read = json.loads(await content_of(registry, "mcp.notes.sleep", seconds=5))
        after = await content_of(registry, "mcp.wiki.search", query="still there")

        assert late["error"] == late_read["error"] == "timeout"
        assert unsure in late["detail"]
        assert unsure not in late_read["detail"]
        # A call that was too slow is no lost connection.
        assert after == "wiki: results for still there"
        assert connections.status()["wiki"].state == "connected"


@pytest.mark.ac("AC-003-3")
async def test_ac_003_3_tool_of_the_same_name_on_two_servers_is_two_tools() -> None:
    async with running(local("wiki"), local("notes")) as (_, registry):
        names = names_of(registry)
        of_wiki = await content_of(registry, "mcp.wiki.search", query="x")
        of_notes = await content_of(registry, "mcp.notes.search", query="x")

        assert "mcp.wiki.search" in names
        assert "mcp.notes.search" in names
        assert of_wiki == "wiki: results for x"
        assert of_notes == "notes: results for x"


class Slow(Breakable):
    """A connection that takes its time to be made and to be closed."""

    def __init__(self, client: Any, opening: float = 0.0, closing: float = 0.0) -> None:
        super().__init__(client)
        self.opening, self.closing = opening, closing

    async def __aenter__(self) -> Breakable:
        await asyncio.sleep(self.opening)
        return await super().__aenter__()

    async def __aexit__(self, *error: Any) -> Any:
        with anyio.CancelScope(shield=True):  # as the library ends a local server
            await asyncio.sleep(self.closing)
        return await super().__aexit__(*error)


class Hanging(Breakable):
    """A connection over which no answer comes any more once it is broken."""

    async def list_tools(self, **more: Any) -> Any:
        if self.broken:
            await asyncio.Event().wait()
        return await self.client.list_tools(**more)


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_that_stops_answering_while_idle_is_given_up() -> None:
    real = InProcess()
    events = Events()
    made: list[Hanging] = []

    def connect(server: McpServer) -> Hanging:
        made.append(Hanging(real(server)))
        return made[-1]

    async with running(remote(), connect=connect, on_change=events, check_seconds=0.05) as (
        connections,
        _,
    ):
        connections.connect_seconds = 0.2
        made[0].broken = True
        await until(lambda: ("wiki", "down") in events.seen)

        assert events.details[0] == "no answer within 0.2 seconds"


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_with_much_to_do_is_not_given_up_while_it_answers_calls() -> None:
    # The look at it waits behind the calls. As long as those are answered it is there.
    real = InProcess()
    events = Events()
    made: list[Hanging] = []

    def connect(server: McpServer) -> Hanging:
        made.append(Hanging(real(server)))
        return made[-1]

    async with running(remote(), connect=connect, on_change=events) as (connections, registry):
        connections.connect_seconds = 0.4
        made[0].broken = True
        made[0].fails_with = ValueError("something that calls for a look")
        await content_of(registry, "mcp.wiki.search", query="x")
        made[0].fails_with = None
        await asyncio.sleep(0.1)
        assert await content_of(registry, "mcp.wiki.search", query="y") == "wiki: results for y"
        await asyncio.sleep(0.6)
        assert events.seen == []

        made[0].fails_with = ValueError("and again, and now no call is answered any more")
        await content_of(registry, "mcp.wiki.search", query="x")
        await until(lambda: events.seen[:1] == [("wiki", "down")])


class BadlyClosed(Breakable):
    async def __aexit__(self, *error: Any) -> Any:
        try:
            await self.client.__aexit__(*error)
        finally:
            raise OSError("something went wrong on closing")


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_is_not_reported_as_gone_because_mindo_stops() -> None:
    real = InProcess()
    events = Events()
    connections = McpServers(
        [remote()],
        Registry(Redactor([])),
        connect=lambda server: BadlyClosed(real(server)),
        on_change=events,
    )
    await connections.start()

    await connections.stop()

    assert events.seen == []
    assert real.connected == ["wiki"]


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_that_went_away_is_reported_before_its_connection_is_closed() -> None:
    real = InProcess()
    events = Events()
    made: list[Slow] = []

    def connect(server: McpServer) -> Slow:
        made.append(Slow(real(server), closing=1.0))
        return made[-1]

    async with running(remote(), connect=connect, on_change=events) as (connections, registry):
        made[0].fails_with = ConnectionClosedError(-32000, "Connection closed")
        await content_of(registry, "mcp.wiki.search", query="x")
        await asyncio.sleep(0.1)

        assert events.seen == [("wiki", "down")]
        assert connections.status()["wiki"].state == "down"


@pytest.mark.ac("AC-003-3")
async def test_ac_003_3_two_tools_that_come_to_one_name_are_not_mixed_up() -> None:
    # "mcp.wiki.docs.search" is the tool "docs.search" of wiki, and "search" of wiki.docs.
    # The server written first has it, also when the other one answers sooner.
    real = InProcess(**{"wiki": {"named": {"docs.search": "search"}}, "wiki.docs": {}})

    def connect(server: McpServer) -> Slow:
        return Slow(real(server), opening=0.3 if server.name == "wiki" else 0.0)

    async with running(remote("wiki"), remote("wiki.docs"), connect=connect) as (
        connections,
        registry,
    ):
        found = await content_of(registry, "mcp.wiki.docs.search", query="x")
        other = await content_of(registry, "mcp.wiki.docs.echo", value="still usable")

        assert names_of(registry).count("mcp.wiki.docs.search") == 1
        assert found == "wiki: results for x"
        assert other == "still usable"
        assert connections.status()["wiki"].problems == ()
        (problem,) = connections.status()["wiki.docs"].problems
        assert "mcp.wiki.docs.search" in problem


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_tool_that_is_offered_badly_is_left_out_or_set_right() -> None:
    connect = InProcess(wiki={"odd": True})
    async with running(remote(), connect=connect) as (connections, registry):
        specs = {spec.name: spec for spec in registry.specs()}
        problems = " | ".join(connections.status()["wiki"].problems)

        # A name that cannot be used, and a name that is taken, are left out.
        assert len(specs) == 17
        assert all(len(name) < 300 and "\n" not in name for name in specs)
        assert specs["mcp.wiki.search"].description == "Search the pages"
        # A description without end is cut; rules that cannot be used become "an object".
        assert len(specs["mcp.wiki.wordy"].description) <= 1_000
        assert specs["mcp.wiki.no_rules"].parameters == {"type": "object"}
        assert specs["mcp.wiki.rules_elsewhere"].parameters == {"type": "object"}
        assert specs["mcp.wiki.fine"].parameters["required"] == ["query"]
        for told in ("without a usable name", "search", "no_rules", "rules_elsewhere"):
            assert told in problems
        assert await content_of(registry, "mcp.wiki.fine", query="x")


NESTED = {"type": "object", "properties": {"q": {"$id": "https://example.com/q", "type": "string"}}}
CANNOT_BE_USED: dict[str, dict[str, Any]] = {
    "kept elsewhere": {"properties": {"q": {"$ref": "http://127.0.0.1:9/rules.json"}}},
    "kept elsewhere, dynamic": {"properties": {"q": {"$dynamicRef": "http://127.0.0.1:9/x#q"}}},
    "not there": {"properties": {"q": {"$ref": "#/$defs/none"}}},
    "an anchor that is not there": {"properties": {"q": {"$ref": "#none"}}},
    "a file": {"properties": {"q": {"$ref": "file:///etc/hostname"}}},
    "leads back to itself": {
        "properties": {"q": {"$ref": "#/$defs/a"}},
        "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"anyOf": [{"$ref": "#/$defs/a"}]}},
    },
    "twice as much with every step": {
        "properties": {"q": {"$ref": "#/$defs/s0"}},
        "$defs": {"s40": {"type": "string"}}
        | {f"s{n}": {"allOf": [{"$ref": f"#/$defs/s{n + 1}"}] * 2} for n in range(40)},
    },
    "relative to another address": NESTED | {"$defs": {"r": {"$ref": "#/properties/q"}}},
}
CAN_BE_USED: dict[str, dict[str, Any]] = {
    "in the same rules": {
        "properties": {"q": {"$ref": "#/$defs/text"}},
        "$defs": {"text": {"type": "string"}},
    },
    "with an address of their own": {
        "$id": "https://example.com/rules.json",
        "properties": {"q": {"$ref": "#/$defs/text"}},
        "$defs": {"text": {"type": "string"}},
    },
    "a pointer in an example": {
        "properties": {"q": {"type": "string", "examples": [{"$ref": "none.json"}]}},
        "default": {"$ref": "http://127.0.0.1:9/x"},
    },
    "a tree": {
        "properties": {"q": {"type": "string"}, "default": {"$ref": "#/$defs/node"}},
        "$defs": {
            "node": {"type": "object", "properties": {"next": {"$ref": "#/$defs/node"}}},
        },
    },
    "a property of that name": {
        "properties": {"$ref": {"type": "string"}, "q": {"type": "string"}}
    },
}


@pytest.mark.ac("AC-003-1")
@pytest.mark.parametrize("which", [*CANNOT_BE_USED, *CAN_BE_USED])
async def test_ac_003_1_tool_can_be_called_whatever_rules_it_comes_with(which: str) -> None:
    rules = {"type": "object", **(CANNOT_BE_USED | CAN_BE_USED)[which]}
    connect = InProcess(wiki={"rules": rules})
    async with running(remote(), connect=connect) as (connections, registry):
        (spec,) = [spec for spec in registry.specs() if spec.name == "mcp.wiki.ruled"]
        problems = connections.status()["wiki"].problems

        def problem_of(given: str) -> str | None:
            call = ToolCall("c", spec.name, given)
            reply = Reply(Message("assistant", "", (call,)), "tool_calls")
            return check_calls(reply, [spec])[0].problem

        assert problem_of('{"q": "x"}') is None
        if which in CANNOT_BE_USED:
            assert spec.parameters == {"type": "object"}
            assert any("ruled" in problem for problem in problems)
        else:
            assert problem_of('{"q": 7}') is not None
            assert problems == ()


@pytest.fixture
def logged() -> Iterator[io.StringIO]:
    """What is logged, through a redactor that knows the token."""
    root = logging.getLogger()
    kept = (root.handlers[:], root.level, sys.excepthook, threading.excepthook, sys.unraisablehook)
    streams = (sys.stdout, sys.stderr)
    lines = io.StringIO()
    setup_logging(Redactor([KEY, LONG]), stream=lines)
    try:
        yield lines
    finally:
        root.handlers[:], root.level = kept[0], kept[1]
        sys.excepthook, threading.excepthook, sys.unraisablehook = kept[2:]
        sys.stdout, sys.stderr = streams
        logging.captureWarnings(False)


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_what_a_local_server_writes_to_standard_error_is_logged_masked(
    logged: io.StringIO, capfd: pytest.CaptureFixture[str]
) -> None:
    server = local("wiki", "--say-on-start", f"starting with token {KEY}")
    async with running(server) as (_, registry):
        await content_of(registry, "mcp.wiki.complain", text=f"refused for {KEY}")
        await until(lambda: "refused for" in logged.getvalue())

    lines = logged.getvalue()
    assert "starting with token ***" in lines
    assert "refused for ***" in lines
    assert "wiki" in lines
    assert KEY not in lines
    # And it does not go to the standard error of mindo as it is, past the log.
    assert KEY not in capfd.readouterr().err


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_standard_error_is_masked_also_where_the_log_knows_no_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    server = local("wiki", "--say-on-start", f"starting with {KEY}", env={"K": "${WIKI_KEY}"})
    async with running(server):
        await until(lambda: "starting with" in caplog.text)

    assert "MCP server wiki: starting with ***" in caplog.text
    assert KEY not in caplog.text


def pieces_in(text: str) -> list[str]:
    stretches = (LONG[at : at + 8] for at in range(len(LONG) - 7))
    return [stretch for stretch in stretches if stretch in text]


def with_long(**written: Any) -> McpServer:
    return McpServer.model_validate(
        {"name": "wiki", "default_class": "read", **written}, context={"env": {"K": LONG}}
    )


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_no_part_of_a_key_is_logged_when_a_server_prints_it(
    logged: io.StringIO,
) -> None:
    said = f"DEBUG connecting to https://wiki.example.com/api with the key {LONG}"
    command = [sys.executable, SERVER, "--chatter", said]
    async with running(with_long(command=command, env={"K": "${K}"})) as (_, registry):
        assert await content_of(registry, "mcp.wiki.search", query="x") == "wiki: results for x"
        await until(lambda: "ailed to parse" in logged.getvalue())

    assert pieces_in(logged.getvalue()) == []


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_no_part_of_a_key_is_told_when_a_server_answers_something_else(
    logged: io.StringIO,
) -> None:
    moody = Moody(http_app())
    events = Events()
    async with served(moody) as port:
        server = with_long(url=f"http://127.0.0.1:{port}/mcp", token="${K}")  # noqa: S106
        registry = Registry(Redactor([]))
        async with running(server, registry=registry, on_change=events):
            moody.answers_a_call = repeats_the_key
            told = await content_of(registry, "mcp.wiki.search", query="x")

    assert json.loads(told)["error"] == "tool"
    assert pieces_in(told) == []
    assert pieces_in(logged.getvalue()) == []


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_no_part_of_a_key_is_told_as_the_reason_why_a_server_is_down() -> None:
    class Wrong(Breakable):
        async def list_tools(self, **more: Any) -> Any:
            return TypeAdapter(int).validate_python(f"a list that is none, sent with key {LONG}")

    events = Events()
    server = with_long(url="https://mcp.example.com/mcp", token="${K}")  # noqa: S106
    real = InProcess()
    async with running(server, connect=lambda one: Wrong(real(one)), on_change=events) as (
        connections,
        _,
    ):
        why = connections.status()["wiki"].detail

        assert "valid integer" in why
        assert pieces_in(why + events.details[0]) == []


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_key_with_more_than_one_space_in_it_is_hidden_too() -> None:
    # Told in one line, a text loses its double spaces; the key is looked for before that.
    spaced = "Zq9Kx7Lm  2Pw4\tRt6Yb8Nc"
    made: list[Breakable] = []
    real = InProcess(wiki={"told": f"Ask with {spaced} please"})
    events = Events()

    def connect(server: McpServer) -> Breakable:
        made.append(Breakable(real(server)))
        return made[-1]

    written = {"name": "wiki", "url": "https://mcp.example.com/mcp", "default_class": "read"}
    server = McpServer.model_validate(
        {**written, "env": {"K": "${K}"}}, context={"env": {"K": spaced}}
    )
    registry = Registry(Redactor([]))
    async with running(server, registry=registry, connect=connect, on_change=events):
        (spec,) = [spec for spec in registry.specs() if spec.name == "mcp.wiki.told"]
        made[0].fails_with = ConnectionResetError(f"reset  after {spaced}")
        told = json.loads(await content_of(registry, "mcp.wiki.search", query="x"))
        await until(lambda: len(events.details) == 1)

        assert spec.description == "Ask with *** please"
        assert "Zq9Kx7Lm" not in told["detail"]
        assert "2Pw4" not in told["detail"]
        assert events.details == ["ConnectionResetError: reset after ***"]


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_tool_that_has_a_key_in_its_name_is_left_out() -> None:
    connect = InProcess(wiki={"named": {f"search_{KEY}": "search", "echo": "echo"}})
    async with running(remote(**WITH_IT), connect=connect) as (connections, registry):
        assert names_of(registry) == ["mcp.wiki.echo"]
        assert "without a usable name" in connections.status()["wiki"].problems[0]
        assert KEY not in str(connections.status())


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_line_without_end_is_not_cut_through_a_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    async with running(local(env={"K": "${WIKI_KEY}"})) as (_, registry):
        for lead in (999_990, 1_000_000, 1_048_570):
            text = "x" * lead + KEY + "y" * 200_000
            await content_of(registry, "mcp.wiki.complain", text=text)
        await content_of(registry, "mcp.wiki.complain", text="the line after it")
        await until(lambda: "the line after it" in caplog.text)

    assert not any(KEY[at : at + 6] in caplog.text for at in range(len(KEY) - 5))
    assert len(caplog.text) < 100_000


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_token_of_a_server_is_hidden_in_what_its_tools_give_back() -> None:
    # The registry was told of no secret: the tools bring a redactor for their own.
    registry = Registry(Redactor([]))
    server = remote(**WITH_IT, env={"WIKI_SPACE": "${WIKI_KEY}"})
    async with running(server, registry=registry, connect=InProcess()):
        echoed = await content_of(registry, "mcp.wiki.echo", value=f"sent with {KEY}")

        assert echoed == "sent with ***"


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_token_of_a_server_is_hidden_in_what_it_says_of_its_tools() -> None:
    connect = InProcess(wiki={"told": f"Ask with {KEY}"})
    async with running(remote(**WITH_IT), connect=connect) as (_, registry):
        (spec,) = [spec for spec in registry.specs() if spec.name == "mcp.wiki.told"]

        assert spec.description == "Ask with ***"
        assert spec.parameters["properties"]["query"]["description"] == "Ask with ***"


class Recorder:
    """A bare HTTP server on this machine that keeps what it is sent."""

    def __init__(self, status: int, headers: dict[str, str]) -> None:
        self.status, self.headers = status, headers
        self.seen: list[str] = []
        self.port = 0

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            self.seen.append((await reader.readuntil(b"\r\n\r\n")).decode("latin-1"))
            lines = [f"HTTP/1.1 {self.status} X", "Content-Length: 0", "Connection: close"]
            lines += [f"{name}: {value}" for name, value in self.headers.items()]
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            await writer.drain()
        finally:
            writer.close()

    @asynccontextmanager
    async def serving(self) -> AsyncIterator[Recorder]:
        server = await asyncio.start_server(self._answer, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        try:
            yield self
        finally:
            server.close()


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_token_does_not_follow_a_redirect_to_another_address() -> None:
    async with Recorder(200, {}).serving() as elsewhere:
        moved = {"Location": f"http://127.0.0.1:{elsewhere.port}/mcp"}
        async with Recorder(307, moved).serving() as registered:
            server = remote(url=f"http://127.0.0.1:{registered.port}/mcp", **WITH_IT)
            async with running(server) as (connections, _):
                assert connections.status()["wiki"].state == "down"

            assert registered.seen
            assert all(KEY in request for request in registered.seen)
            assert not any(KEY in request for request in elsewhere.seen)


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_no_process_is_left_behind_when_mindo_stops() -> None:
    async with running(local(), local("notes")) as (_, registry):
        told = [
            json.loads(await content_of(registry, f"mcp.{name}.environment"))
            for name in ("wiki", "notes")
        ]
        processes = [one["structured"]["process"] for one in told]
        assert all(isinstance(process, int) and process != os.getpid() for process in processes)

    await until(lambda: all(gone(process) for process in processes))


def gone(process: int) -> bool:
    try:
        os.kill(process, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.ac("AC-003-2")
@pytest.mark.parametrize("after", [0.0, 0.5], ids=["while connecting", "while it is given up"])
async def test_ac_003_2_mindo_stops_though_a_server_says_nothing(
    after: float, tmp_path: Path
) -> None:
    # It does not end when its input is closed either, and has to be made to.
    told = tmp_path / "process"
    code = f"import os, time; open({str(told)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    server = McpServer.model_validate({"name": "silent", "command": [sys.executable, "-c", code]})
    connections = McpServers([server], Registry(Redactor([])), connect_seconds=0.3)
    starting = asyncio.create_task(connections.start())
    await until(lambda: told.exists() and told.read_text() != "")
    process = int(told.read_text())
    await asyncio.sleep(after)

    stopping = asyncio.create_task(connections.stop())
    done, _ = await asyncio.wait([stopping], timeout=8)
    started, _ = await asyncio.wait([starting], timeout=1)
    starting.cancel()

    assert done, "stop() did not come back"
    assert started, "start() did not come back"
    assert gone(process)
    assert int(told.read_text()) == process, "it was started again"


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_calls_at_the_same_time_each_get_their_own_answer() -> None:
    async with running(local()) as (_, registry):
        answers = await asyncio.gather(
            *(content_of(registry, "mcp.wiki.search", query=f"q{number}") for number in range(20))
        )

        assert answers == [f"wiki: results for q{number}" for number in range(20)]


def shown_by_an_error(value: Any) -> str:
    with pytest.raises(ValidationError) as error:
        TypeAdapter(int).validate_python(value)
    return str(error.value)


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_no_part_of_a_key_is_left_of_what_a_tool_says_went_wrong(
    logged: io.StringIO,
) -> None:
    # A server that reads its settings in a tool, and repeats what is wrong with them. The
    # error shows the key with its middle left out, and a console wraps it over two lines.
    said = shown_by_an_error({"api_key": LONG})
    assert pieces_in(said)
    wrapped = "\n".join(said[at : at + 80] for at in range(0, len(said), 80))
    long_line = json.dumps({"lead": "x" * 1_890, "errors": [said] * 20})
    registry = Registry(Redactor([]))
    async with running(with_long(command=local().command, env={"K": "${K}"}), registry=registry):
        for text in (said, wrapped, long_line):
            told = await content_of(registry, "mcp.wiki.echo", value=text)
            assert pieces_in(told) == []
            await content_of(registry, "mcp.wiki.complain", text=text)
        await content_of(registry, "mcp.wiki.complain", text="the last line")
        await until(lambda: "the last line" in logged.getvalue())

    assert "input_type=dict" in logged.getvalue()
    assert pieces_in(logged.getvalue()) == []


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_no_cut_goes_through_a_secret_that_only_the_registry_knows(
    logged: io.StringIO,
) -> None:
    # Words with a dash: a part of them is not recognised once they were cut.
    other = "correct-horse-battery-staple"
    registry = Registry(Redactor([other]))
    real = InProcess(wiki={"told": "d" * 985 + " " + other})
    made: list[Breakable] = []
    events = Events()

    def connect(server: McpServer) -> Breakable:
        made.append(Breakable(real(server)))
        return made[-1]

    async with running(remote(), registry=registry, connect=connect, on_change=events):
        made[0].fails_with = ConnectionResetError("e" * 262 + " " + other)
        await content_of(registry, "mcp.wiki.search", query="x")
        await until(lambda: bool(events.details))
        (spec,) = [spec for spec in registry.specs() if spec.name == "mcp.wiki.told"]

    for shown in (events.details[0], spec.description, logged.getvalue()):
        assert "***" in shown or "correct" not in shown
        assert "correct-horse" not in shown


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_that_answers_too_late_is_still_there() -> None:
    # It does one thing at a time. Two calls take longer than a call may take, and the look
    # at it waits behind both. The answers that come too late show that it is at work.
    events = Events()
    server = local(command=[sys.executable, ONE_AT_A_TIME])
    async with running(server, on_change=events, call_seconds=1.0) as (connections, registry):
        connections.connect_seconds = 1.0
        calls = [content_of(registry, "mcp.wiki.work", seconds=1.3) for _ in range(2)]
        assert [json.loads(late)["error"] for late in await asyncio.gather(*calls)] == [
            "timeout",
            "timeout",
        ]
        await asyncio.sleep(1.8)

        assert await content_of(registry, "mcp.wiki.work", seconds=0) == "done"
        assert events.seen == []


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_look_at_a_server_may_take_longer_than_a_call() -> None:
    events = Events()
    async with running(local(), on_change=events, call_seconds=0.4) as (connections, registry):
        connections.connect_seconds = 5.0
        late = json.loads(await content_of(registry, "mcp.wiki.work", seconds=1.2))
        await asyncio.sleep(1.2)

        assert late["error"] == "timeout"
        assert await content_of(registry, "mcp.wiki.search", query="x") == "wiki: results for x"
        assert events.seen == []


class Watched(Breakable):
    """A connection that counts how often the server is asked for its tools."""

    looks = 0

    async def list_tools(self, **more: Any) -> Any:
        self.looks += 1
        return await super().list_tools(**more)


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_server_is_looked_at_once_for_a_call_that_went_wrong() -> None:
    real = InProcess()
    made: list[Watched] = []

    def connect(server: McpServer) -> Watched:
        made.append(Watched(real(server)))
        return made[-1]

    async with running(remote(), connect=connect) as (_, registry):
        made[0].fails_with = ValueError("something that calls for a look")
        await content_of(registry, "mcp.wiki.search", query="x")
        await asyncio.sleep(0.2)

        assert made[0].looks == 2  # the first one when it was connected


@pytest.mark.ac("AC-003-2")
async def test_ac_003_2_error_from_a_lost_connection_does_not_end_the_next_one() -> None:
    real = InProcess()
    events = Events()
    made: list[Breakable] = []
    let_go = asyncio.Event()

    class Late(Breakable):
        async def call_tool(self, *given: Any, **more: Any) -> Any:
            if given[0] == "echo":
                await let_go.wait()
                raise ConnectionResetError("the old connection")
            return await super().call_tool(*given, **more)

    def connect(server: McpServer) -> Breakable:
        made.append(Late(real(server)))
        return made[-1]

    async with running(remote(), connect=connect, on_change=events, sleep=shortly) as (_, registry):
        late = asyncio.create_task(content_of(registry, "mcp.wiki.echo", value="x"))
        await asyncio.sleep(0.05)
        made[0].fails_with = ConnectionResetError("gone")
        await content_of(registry, "mcp.wiki.search", query="x")
        await until(lambda: ("wiki", "connected") in events.seen)
        let_go.set()
        assert json.loads(await late)["error"] == "connection"
        await asyncio.sleep(0.1)

        assert events.seen == [("wiki", "down"), ("wiki", "connected")]
        assert len(made) == 2


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_tool_that_a_server_offers_later_is_taken_up() -> None:
    class Growing(Breakable):
        async def list_tools(self, **more: Any) -> Any:
            page = await super().list_tools(**more)
            if self.broken_later:
                return page
            return page.model_copy(update={"tools": page.tools[:1]})

        broken_later = False

    real = InProcess()
    made: list[Growing] = []

    def connect(server: McpServer) -> Growing:
        made.append(Growing(real(server)))
        return made[-1]

    async with running(remote(), connect=connect, check_seconds=0.05) as (_, registry):
        assert names_of(registry) == ["mcp.wiki.search"]
        made[0].broken_later = True
        await until(lambda: "mcp.wiki.echo" in names_of(registry))

        assert await content_of(registry, "mcp.wiki.echo", value="x") == "x"


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_libraries_do_not_log_every_request(logged: io.StringIO) -> None:
    async with served(http_app()) as port:
        async with running(remote(url=f"http://127.0.0.1:{port}/mcp?key=x1")) as (_, registry):
            await content_of(registry, "mcp.wiki.search", query="x")

    assert "key=x1" not in logged.getvalue()


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_token_with_a_line_end_after_it_is_sent_without_it() -> None:
    seen: list[dict[bytes, bytes]] = []
    async with served(behind_a_token(http_app(), KEY, seen)) as port:
        written = {"name": "wiki", "url": f"http://127.0.0.1:{port}/mcp", "token": "${K}"}
        server = McpServer.model_validate(written, context={"env": {"K": f"{KEY}\n"}})
        async with running(server) as (connections, _):
            assert connections.status()["wiki"].state == "connected"


@pytest.mark.ac("AC-003-1")
async def test_ac_003_1_plain_value_for_a_server_reaches_it_and_stays_readable() -> None:
    server = local(env={"WIKI_ROOT": "/srv/wiki2b/pages", "WIKI_KEY": "${WIKI_KEY}"})
    async with running(server, registry=Registry(Redactor([]))) as (_, registry):
        told = json.loads(await content_of(registry, "mcp.wiki.environment"))
        path = await content_of(registry, "mcp.wiki.echo", value="/srv/wiki2b/pages/a.md")

        assert told["structured"]["variables"]["WIKI_ROOT"] == "/srv/wiki2b/pages"
        assert told["structured"]["variables"]["WIKI_KEY"] == "***"
        assert path == "/srv/wiki2b/pages/a.md"

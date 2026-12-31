"""Testing what is registered in the configuration, before anything is started with it."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from mindo.config import Config
from mindo.config.model import Api, Llm, McpServer, Messenger
from mindo.llm import LlmError, Message, OpenAiClient
from mindo.messengers import Adapter, NotConnected
from mindo.messengers.adapters import make
from mindo.messengers.links import modes_of
from mindo.redact import Redactor
from mindo.store import Store, StoreError
from mindo.tools import Registry
from mindo.tools.api import ApiSetupError, api_tools, api_trouble
from mindo.tools.mcp import McpServers

_SECONDS = 90.0
_CONNECT_SECONDS = 30.0
_LONGEST = 500

Result = Literal["ok", "failed", "note"]
MakeAdapter = Callable[[Messenger, str], Adapter]


@dataclass(frozen=True)
class Finding:
    """What came of testing one entry, or something the operator should know."""

    result: Result
    kind: str
    name: str
    words: str = ""


@dataclass(frozen=True)
class _Tool:
    name: str
    looks_like_reading: bool


async def check(
    config: Config, redactor: Redactor, folder: Path, *, adapter: MakeAdapter = make
) -> list[Finding]:
    """Try every entry. None of them is changed by it, and no tool is called."""
    unclassified: list[_Tool] = []

    async def tried(kind: str, name: str, trying: Awaitable[list[Finding]]) -> list[Finding]:
        try:
            async with asyncio.timeout(_SECONDS):
                found = await trying
        except TimeoutError:
            found = [Finding("failed", kind, name, f"no answer within {_SECONDS:g} seconds")]
        except Exception as error:
            found = [Finding("failed", kind, name, f"{type(error).__name__}: {error}")]
        # Hidden before it is made to fit a line: past a cut a secret may not be known.
        found = [replace(one, words=redactor.text(one.words)) for one in found]
        if all(one.result == "note" for one in found):
            found.append(Finding("ok", kind, name))
        return found

    tests = [tried("database", "database_url", _database(config, redactor))]
    tests += [tried("llm", one.name, _llm(one, redactor)) for one in config.llm]
    tests += [
        tried("mcp", one.name, _mcp(one, redactor, unclassified)) for one in config.mcp_servers
    ]
    tests += [tried("api", one.name, _api(one, folder, unclassified)) for one in config.apis]
    tests += [tried("messenger", one.name, _messenger(one, adapter)) for one in config.messengers]
    findings = [finding for found in await asyncio.gather(*tests) for finding in found]
    return [*findings, *_notes(config), *_without_a_class(unclassified)]


async def _database(config: Config, redactor: Redactor) -> list[Finding]:
    store = Store(config.database_url.reveal(), redactor, most_connections=1, wait_seconds=15)
    try:
        await store.open()
    except StoreError as error:
        return [Finding("failed", "database", "database_url", str(error))]
    finally:
        await store.close()
    return []


async def _llm(llm: Llm, redactor: Redactor) -> list[Finding]:
    if llm.format != "openai":
        words = f'format "{llm.format}" cannot be used in this version of mindo'
        return [Finding("failed", "llm", llm.name, words)]
    client = OpenAiClient(llm, redactor, timeout=60.0)
    try:
        await client.chat([Message("user", "Reply with the word ok.")])
    except LlmError as error:
        return [Finding("failed", "llm", llm.name, str(error))]
    finally:
        await client.aclose()
    return []


async def _mcp(server: McpServer, redactor: Redactor, unclassified: list[_Tool]) -> list[Finding]:
    registry = Registry(redactor)
    servers = McpServers([server], registry, connect_seconds=_CONNECT_SECONDS)
    try:
        await servers.start()
        state = servers.status()[server.name]
    finally:
        await servers.stop()
    if state.state != "connected":
        return [Finding("failed", "mcp", server.name, state.detail)]
    if "default_class" not in server.model_fields_set:
        prefix = f"mcp.{server.name}."
        unclassified += [
            _Tool(name, name in servers.read_only)
            for name in sorted(servers.added)
            if name.removeprefix(prefix) not in server.tools
        ]
    # What the server offers badly the operator cannot set right; what they wrote they can.
    return [
        Finding("failed" if one.startswith("tools: ") else "note", "mcp", server.name, one)
        for one in state.problems
    ]


async def _api(api: Api, folder: Path, unclassified: list[_Tool]) -> list[Finding]:
    try:
        tools = await asyncio.to_thread(api_tools, api, base_dir=folder)
    except ApiSetupError as error:
        return [Finding("failed", "api", api.name, problem) for problem in error.problems]
    if "default_class" not in api.model_fields_set:
        prefix = f"api.{api.name}."
        for tool in tools:
            key = tool.spec.name.removeprefix(prefix)
            if key not in api.operations:
                reads = key.split(" ")[0] in ("GET", "HEAD")
                unclassified.append(_Tool(tool.spec.name, reads))
    trouble = await api_trouble(api)
    if trouble is None:
        return []
    return [Finding("failed" if trouble[0] else "note", "api", api.name, trouble[1])]


async def _messenger(messenger: Messenger, adapter: MakeAdapter) -> list[Finding]:
    name = messenger.name
    findings = []
    if not any(one.report for one in messenger.conversations):
        words = "no conversation has report: true, so nothing is reported there on its own"
        findings.append(Finding("note", "messenger", name, words))
    try:
        reached = adapter(messenger, modes_of(messenger)[0])
        try:
            talks = [one.id for one in messenger.conversations if one.id is not None]
            amiss = await reached.check(talks)
        finally:
            await reached.close()
    except NotConnected as error:
        amiss = [str(error)]
    if others := modes_of(messenger)[1:]:
        words = f"was tested by {modes_of(messenger)[0]} only, and not by {' or '.join(others)}"
        findings.append(Finding("note", "messenger", name, words))
    return [*findings, *(Finding("failed", "messenger", name, one) for one in amiss)]


def _notes(config: Config) -> Iterable[Finding]:
    for messenger in config.messengers:
        if messenger.uses_screen():
            words = (
                "is read and written on the screen: use an account of its own for mindo, sign in"
                " to it yourself, and see whether the terms of the messenger allow that"
            )
            yield Finding("note", "messenger", messenger.name, words)
    for resource in config.resources:
        words = (
            f"was not tested. A branch that mindo pushes to {resource.repo} can start what the"
            " repository runs on a push; changes to its workflow files wait for approval"
        )
        yield Finding("note", "resource", resource.name, words)
    for watch in config.watches:
        words = "was not tested: what it watches is asked once mindo runs"
        yield Finding("note", "watch", watch.name, words)
    if config.emergency_webhook is not None:
        name = "emergency_webhook"
        address = urlsplit(config.emergency_webhook.reveal().strip())
        if address.scheme in ("http", "https") and address.netloc:
            words = "was not tested, as that would raise an alarm"
            yield Finding("note", "alarm", name, words)
        else:
            yield Finding("failed", "alarm", name, "is not a web address (http or https)")
    for executor in config.executors:
        words = "was not tested: it connects to mindo, once that runs"
        yield Finding("note", "executor", executor.name, words)


def _without_a_class(tools: Sequence[_Tool]) -> Iterable[Finding]:
    for tool in tools:
        words = "has no class and needs approval for every call"
        if tool.looks_like_reading:
            words += '; it seems to read only: write "read" for it if that is so'
        yield Finding("note", "tool", tool.name, words)


def _line(finding: Finding) -> str:
    words = " ".join(finding.words.split())
    words = words if len(words) <= _LONGEST else words[: _LONGEST - 1] + "…"
    shown = f"{finding.kind} {finding.name}" + (f": {words}" if words else "")
    return "".join(char if char.isprintable() else "?" for char in shown)


def findings_shown(findings: Sequence[Finding]) -> str:
    """The findings as text for a terminal, those that have to be set right at the end."""
    titles = {"ok": "ok    ", "note": "note  ", "failed": "FAILED"}
    order = {"ok": 0, "note": 1, "failed": 2}
    lines = [
        f"{titles[one.result]}  {_line(one)}"
        for one in sorted(findings, key=lambda one: order[one.result])
    ]
    failed = {(one.kind, one.name) for one in findings if one.result == "failed"}
    count = "1 entry" if len(failed) == 1 else f"{len(failed)} entries"
    lines.append(f"{count} failed" if failed else "everything that was tested works")
    return "\n".join(lines) + "\n"

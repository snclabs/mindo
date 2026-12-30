"""LLM client for OpenAI-compatible endpoints."""

import json
import re
import socket
import threading
import time
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes.llm import ScriptedLlm, call

from mindo.config.model import Llm
from mindo.llm import (
    LlmRejected,
    LlmUnavailable,
    Message,
    OpenAiClient,
    Reply,
    ToolCall,
    ToolSpec,
    check_calls,
    refusals,
    reply_problem,
)
from mindo.llm.names import wire_name, wire_names
from mindo.redact import Redactor

ACCEPTED = re.compile(r"[A-Za-z0-9_-]{1,64}")
HIDDEN = "Ab3Cd5Ef7Gh9"
SEARCH = ToolSpec(
    "mcp.wiki.search",
    "Search the wiki",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
)
DELETE = ToolSpec(
    "delete_page",
    "Delete a page",
    {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
)
HELLO = [Message("system", "be brief"), Message("user", "hi")]


def registered(key: str, url: str = "https://llm.example.com/v1") -> Llm:
    return Llm.model_validate(
        {"name": "main", "url": url, "token": "${LLM_KEY}", "model": "my-model"},
        context={"env": {"LLM_KEY": key}},
    )


def client_of(fake: ScriptedLlm, url: str = "https://llm.example.com/v1") -> OpenAiClient:
    return OpenAiClient(
        registered(fake.key, url), Redactor([fake.key, HIDDEN]), transport=fake.transport()
    )


def sent_names(request: dict[str, Any]) -> list[str]:
    return [tool["function"]["name"] for tool in request["tools"]]


@pytest.mark.ac("AC-002-1")
@pytest.mark.parametrize("url", ["https://llm.example.com/v1", "https://llm.example.com/v1/"])
async def test_ac_002_1_chat_gets_the_reply_of_the_registered_llm(url: str) -> None:
    fake = ScriptedLlm()
    fake.say("hello there")

    reply = await client_of(fake, url).chat(HELLO)

    assert reply == Reply(Message("assistant", "hello there"), "stop", 12, 7)
    assert fake.requests == [
        {
            "model": "my-model",
            "messages": [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "hi"},
            ],
        }
    ]


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_tool_call_goes_out_and_its_result_comes_back() -> None:
    fake = ScriptedLlm()
    fake.say(calls=[call(0, {"query": "deploy", "limit": 3}, "call_a")])
    fake.say("found 2 pages")
    client = client_of(fake)
    asked = [Message("user", "what do we know about deploys?")]

    first = await client.chat(asked, [SEARCH, DELETE])

    wanted = ToolCall("call_a", "mcp.wiki.search", '{"query": "deploy", "limit": 3}')
    assert first == Reply(Message("assistant", "", (wanted,)), "tool_calls", 12, 7)

    result = Message("tool", '{"pages": 2}', tool_call_id="call_a")
    second = await client.chat([*asked, first.message, result], [SEARCH, DELETE])

    assert second.message == Message("assistant", "found 2 pages")
    sent = sent_names(fake.requests[0])
    assert fake.requests[0]["tools"] == [
        {
            "type": "function",
            "function": {
                "name": sent[0],
                "description": "Search the wiki",
                "parameters": SEARCH.parameters,
            },
        },
        {
            "type": "function",
            "function": {
                "name": "delete_page",
                "description": "Delete a page",
                "parameters": DELETE.parameters,
            },
        },
    ]
    assert fake.requests[1]["messages"][1:] == [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_a",
                    "type": "function",
                    "function": {
                        "name": sent[0],
                        "arguments": '{"query": "deploy", "limit": 3}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_a", "content": '{"pages": 2}'},
    ]


AWKWARD_NAMES = [
    "plain_name",
    "mcp.wiki.search",
    "mcp_wiki.search",
    "mcp.wiki search",
    "mcp/wiki?search",
    "문서 만들기",
    "문서 지우기",
    "x" * 80,
    "x" * 80 + "y",
    "mcp_wiki_search",
]


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_tool_names_go_out_in_a_form_the_api_accepts() -> None:
    fake = ScriptedLlm()
    tools = [ToolSpec(name, "does something", {"type": "object"}) for name in AWKWARD_NAMES]
    fake.say(calls=[call(index, {}, f"call_{index}") for index in range(len(tools))])
    fake.say("done")
    client = client_of(fake)

    reply = await client.chat([Message("user", "call them all")], tools)

    sent = sent_names(fake.requests[0])
    assert all(ACCEPTED.fullmatch(name) for name in sent), sent
    assert len(set(sent)) == len(sent)
    assert sent[0] == "plain_name"
    assert sent[-1] == "mcp_wiki_search"
    # The reply names them as they were sent; the client gives the tools' own names back.
    assert [made.name for made in reply.message.tool_calls] == AWKWARD_NAMES

    # The names are the same when the tools are offered in another order, or fewer of them.
    results = [Message("tool", "ok", tool_call_id=made.id) for made in reply.message.tool_calls]
    turns = [Message("user", "call them all"), reply.message, *results]
    await client.chat(turns, tools[::-1][:5])
    again = dict(zip(AWKWARD_NAMES[::-1][:5], sent_names(fake.requests[1]), strict=True))
    assert again == {name: sent[AWKWARD_NAMES.index(name)] for name in again}
    echoed = fake.requests[1]["messages"][1]["tool_calls"]
    assert [made["function"]["name"] for made in echoed] == sent


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_replies_of_servers_that_differ_are_read() -> None:
    fake = ScriptedLlm()
    as_object = {"type": "function", "function": {"name": 0, "arguments": {"query": "a"}}}
    fake.answer(
        200,
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            as_object,
                            call(0, '{"query": "b"}', None),
                            call(0, {"query": "c"}, "same"),
                            call(0, {"query": "d"}, "same"),
                        ],
                    }
                }
            ]
        },
    )
    parts = [{"type": "text", "text": "two "}, {"type": "text", "text": "parts"}]
    fake.answer(200, {"choices": [{"message": {"content": parts}, "finish_reason": "stop"}]})
    client = client_of(fake)

    reply = await client.chat([Message("user", "search")], [SEARCH])

    calls = reply.message.tool_calls
    assert [json.loads(made.arguments) for made in calls] == [
        {"query": "a"},
        {"query": "b"},
        {"query": "c"},
        {"query": "d"},
    ]
    assert [made.name for made in calls] == ["mcp.wiki.search"] * 4
    assert len({made.id for made in calls}) == 4
    assert all(made.id for made in calls)
    assert (reply.message.content, reply.finish) == ("", "")
    assert (reply.input_tokens, reply.output_tokens) == (None, None)

    results = [Message("tool", "ok", tool_call_id=made.id) for made in calls]
    second = await client.chat([Message("user", "search"), reply.message, *results], [SEARCH])

    assert second.message == Message("assistant", "two parts")


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_llm_is_reached_over_a_real_connection() -> None:
    fake = ScriptedLlm()
    fake.say("over the wire")
    fake.answer(200, {"choices": []}, delay=2.0)
    # Every byte comes in time, but the whole reply would take six seconds.
    fake.answer(200, raw=b" " * 60, drip=0.1)
    redactor = Redactor([fake.key])

    with fake.served() as url:
        client = OpenAiClient(registered(fake.key, url), redactor, timeout=0.5)
        reply = await client.chat(HELLO)
        with pytest.raises(LlmUnavailable) as slow:
            await client.chat(HELLO)
        started = time.monotonic()
        with pytest.raises(LlmUnavailable) as dripping:
            await client.chat(HELLO)
        waited = time.monotonic() - started
        await client.aclose()

    assert reply.message.content == "over the wire"
    assert slow.value.kind == "timeout"
    assert dripping.value.kind == "timeout"
    assert waited < 2

    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        nobody_listens = f"http://127.0.0.1:{unused.getsockname()[1]}/v1"
    with pytest.raises(LlmUnavailable) as refused:
        await OpenAiClient(registered(fake.key, nobody_listens), redactor).chat(HELLO)
    assert refused.value.kind == "network"


FAILURES: list[tuple[str, int, Any, str]] = [
    ("the key is wrong", 401, {"error": {"message": "bad key"}}, "auth"),
    ("the key may not do this", 403, {"error": {"message": "forbidden"}}, "auth"),
    ("the server fails", 500, {"error": {"message": "boom"}}, "server"),
    ("a gateway fails", 502, b"<html>Bad Gateway</html>", "server"),
    ("the server is busy", 503, {"error": "overloaded"}, "server"),
    ("too many requests", 429, {"error": {"message": "slow down"}}, "rate"),
    ("the server gave up waiting", 408, {"error": {"message": "request timeout"}}, "timeout"),
    ("the reply is not JSON", 200, b"<html>login</html>", "bad_reply"),
    ("the reply is cut", 200, b'{"choices": [{"message": {"role": "assis', "bad_reply"),
    ("the reply has no choice", 200, {"choices": []}, "bad_reply"),
    ("the reply is not an object", 200, ["choices"], "bad_reply"),
    ("the reply is nested without end", 200, b"[" * 100_000, "bad_reply"),
    ("the refusal is nested without end", 500, b"[" * 100_000, "server"),
    ("the choice has no message", 200, {"choices": [{"message": "text"}]}, "bad_reply"),
    ("a call is not a call", 200, {"choices": [{"message": {"tool_calls": ["x"]}}]}, "bad_reply"),
]


@pytest.mark.ac("AC-002-1")
@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [case[1:] for case in FAILURES],
    ids=[case[0] for case in FAILURES],
)
async def test_ac_002_1_failures_are_told_apart(status: int, body: Any, kind: str) -> None:
    fake = ScriptedLlm()
    if isinstance(body, bytes):
        fake.answer(status, raw=body, headers={"Retry-After": "7"})
    else:
        fake.answer(status, body, headers={"Retry-After": "7"})

    with pytest.raises(LlmUnavailable) as failure:
        await client_of(fake).chat(HELLO)

    assert failure.value.kind == kind
    # How long to wait is passed on where the server is the one that says so.
    assert failure.value.retry_after == (7.0 if kind in ("rate", "server") else None)


@pytest.mark.ac("AC-002-1")
@pytest.mark.parametrize("wait", ["soon", "-1", "nan", "inf", "1e400", "86400", ""])
async def test_ac_002_1_wait_that_makes_no_sense_is_left_out(wait: str) -> None:
    fake = ScriptedLlm()
    fake.answer(429, {"error": {"message": "slow down"}}, headers={"Retry-After": wait})

    with pytest.raises(LlmUnavailable) as failure:
        await client_of(fake).chat(HELLO)

    assert (failure.value.kind, failure.value.retry_after) == ("rate", None)


@pytest.mark.ac("AC-002-1")
@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (httpx.ReadTimeout(f"no answer from {HIDDEN}"), "timeout"),
        (httpx.ConnectTimeout(f"no connection to {HIDDEN}"), "timeout"),
        (httpx.ConnectError(f"{HIDDEN} refused"), "network"),
        (httpx.RemoteProtocolError(f"{HIDDEN} closed early"), "network"),
        (httpx.InvalidURL(f"bad address {HIDDEN}"), "network"),
        (OSError(f"no route to {HIDDEN}"), "network"),
        (ValueError(f"cannot send to {HIDDEN}"), "network"),
    ],
)
async def test_ac_002_1_connection_failures_are_told_apart(error: Exception, kind: str) -> None:
    def fails(request: httpx.Request) -> httpx.Response:
        raise error

    fake = ScriptedLlm()
    client = OpenAiClient(
        registered(fake.key), Redactor([fake.key, HIDDEN]), transport=httpx.MockTransport(fails)
    )

    with pytest.raises(LlmUnavailable) as failure:
        await client.chat(HELLO)

    assert failure.value.kind == kind
    assert type(error).__name__ in failure.value.detail
    assert "***" in failure.value.detail
    assert HIDDEN not in str(failure.value)
    # The error of the HTTP library holds the request, key and all; it is not passed on.
    assert failure.value.__cause__ is None
    assert failure.value.__context__ is None


@pytest.mark.ac("AC-002-1")
@pytest.mark.parametrize("address", ["http://llm.example.com:abc/v1", "http://xn--/v1"])
async def test_ac_002_1_address_that_cannot_be_used_is_a_failure_of_the_llm(address: str) -> None:
    fake = ScriptedLlm()
    client = OpenAiClient(
        registered(fake.key, address), Redactor([fake.key]), transport=fake.transport()
    )

    with pytest.raises(LlmUnavailable) as failure:
        await client.chat(HELLO)

    assert failure.value.kind == "network"
    assert fake.received == 0


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_address_with_a_query_keeps_it() -> None:
    fake = ScriptedLlm(path="/openai/v1/chat/completions")
    fake.say("hello there")

    reply = await client_of(fake, "https://llm.example.com/openai/v1/?api-version=2026").chat(HELLO)

    assert reply.message.content == "hello there"
    assert fake.queries == ["api-version=2026"]


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_reply_longer_than_a_reply_can_be_is_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("mindo.llm.openai._MOST_BYTES", 2000)
    fake = ScriptedLlm()
    fake.say("x" * 1500)
    fake.say("x" * 2500)
    fake.answer(400, {"error": {"message": "y" * 2500}})
    client = client_of(fake)

    assert len((await client.chat(HELLO)).message.content) == 1500
    for _ in range(2):
        with pytest.raises(LlmUnavailable) as failure:
            await client.chat(HELLO)
        assert failure.value.kind == "bad_reply"

    # The limit is on the whole reply, also when it comes in pieces that are each small.
    class Pieces(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(5):
                yield b" " * 600

    in_pieces = OpenAiClient(
        registered(fake.key),
        Redactor([]),
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Pieces())),
    )
    with pytest.raises(LlmUnavailable) as failure:
        await in_pieces.chat(HELLO)
    assert failure.value.kind == "bad_reply"


@pytest.mark.ac("AC-002-1")
@pytest.mark.parametrize(("limit", "to_connect"), [(300.0, 10.0), (0.5, 0.5)])
async def test_ac_002_1_connection_is_given_ten_seconds_at_most(
    limit: float, to_connect: float
) -> None:
    allowed: list[dict[str, float]] = []

    def answers(request: httpx.Request) -> httpx.Response:
        allowed.append(request.extensions["timeout"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    fake = ScriptedLlm()
    client = OpenAiClient(
        registered(fake.key), Redactor([]), transport=httpx.MockTransport(answers), timeout=limit
    )

    await client.chat(HELLO)

    assert (allowed[0]["connect"], allowed[0]["read"]) == (to_connect, limit)


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_what_the_server_says_instead_of_a_reply_is_kept() -> None:
    fake = ScriptedLlm()
    fake.answer(200, {"error": {"message": f"the model is still loading for {HIDDEN}"}})

    with pytest.raises(LlmUnavailable) as failure:
        await client_of(fake).chat(HELLO)

    assert failure.value.kind == "bad_reply"
    assert "the model is still loading for ***" in str(failure.value)


@pytest.mark.ac("AC-002-1")
@pytest.mark.parametrize("status", [400, 404, 413, 422])
async def test_ac_002_1_request_the_llm_refuses_is_not_one_to_try_again(status: int) -> None:
    fake = ScriptedLlm()
    fake.answer(status, {"error": {"message": "this model's context length is 8192 tokens"}})

    with pytest.raises(LlmRejected) as refusal:
        await client_of(fake).chat(HELLO)

    assert refusal.value.status == status
    assert "context length is 8192 tokens" in str(refusal.value)


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_text_sent_to_the_llm_has_secrets_masked() -> None:
    fake = ScriptedLlm()
    fake.say("noted")
    earlier = ToolCall("call_a", "mcp.wiki.search", json.dumps({"query": f"key {HIDDEN}"}))
    turns = [
        Message("system", f"never print {HIDDEN}"),
        Message("user", f"is {HIDDEN} still valid?"),
        Message("assistant", "", (earlier,)),
        Message("tool", f'{{"found": "{HIDDEN}"}}', tool_call_id="call_a"),
    ]
    rules = {
        "type": "object",
        "title": HIDDEN,
        "properties": {
            "mode": {"enum": ["fast", f"with {HIDDEN}"], "description": f"default {HIDDEN}"}
        },
    }
    described = ToolSpec("lookup", f"Looks up {HIDDEN}", rules)

    await client_of(fake).chat(turns, [SEARCH, described])

    sent = json.dumps(fake.requests[0])
    assert HIDDEN not in sent
    assert sent.count("***") == 8
    assert fake.requests[0]["messages"][1] == {"role": "user", "content": "is *** still valid?"}
    assert fake.requests[0]["tools"][1]["function"]["parameters"]["properties"]["mode"] == {
        "enum": ["fast", "with ***"],
        "description": "default ***",
    }


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_error_text_does_not_show_secrets() -> None:
    fake = ScriptedLlm()
    # The endpoint repeats the key it was sent; the redactor given was not told this key.
    unknown_to_the_redactor = OpenAiClient(
        registered("another-key-Zz8Yy7Xx6"), Redactor([]), transport=fake.transport()
    )
    with pytest.raises(LlmUnavailable) as failure:
        await unknown_to_the_redactor.chat(HELLO)
    assert failure.value.kind == "auth"
    assert "Incorrect API key provided: Bearer ***" in str(failure.value)
    assert "another-key" not in str(failure.value) + failure.value.detail

    # A secret that lies across the place where a long error text is cut.
    for lead in range(480, 520):
        fake.answer(400, {"error": {"message": "x" * lead + HIDDEN + "y" * 600}})
        with pytest.raises(LlmRejected) as refusal:
            await client_of(fake).chat(HELLO)
        assert not any(HIDDEN[:size] in str(refusal.value) for size in range(4, len(HIDDEN) + 1))
        assert len(refusal.value.detail) < 600


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("word", ["function", "messages", "tool_calls", "content", "role", "tools"])
async def test_ac_014_1_secret_that_is_a_word_of_the_api_does_not_break_the_request(
    word: str,
) -> None:
    fake = ScriptedLlm()
    fake.say("noted")
    earlier = ToolCall("call_a", "delete_page", '{"id": "1"}')
    turns = [
        Message("user", f"what does {word} mean?"),
        Message("assistant", "", (earlier,)),
        Message("tool", "done", tool_call_id="call_a"),
    ]
    client = OpenAiClient(
        registered(fake.key), Redactor([fake.key, word]), transport=fake.transport()
    )

    reply = await client.chat(turns, [DELETE])

    assert reply.message.content == "noted"
    assert fake.requests[0]["messages"][0]["content"] == "what does *** mean?"


def said(*calls: ToolCall, finish: str = "tool_calls", text: str = "") -> Reply:
    return Reply(Message("assistant", text, calls), finish)


@pytest.mark.ac("AC-002-4")
def test_ac_002_4_call_of_a_tool_that_does_not_exist_is_not_run() -> None:
    reply = said(ToolCall("call_a", "delete_everything", "{}"))

    (checked,) = check_calls(reply, [SEARCH, DELETE])

    assert checked.arguments is None
    assert checked.problem is not None
    assert "delete_everything" in checked.problem
    # The names are the ones the LLM was given, which is how it has to write them.
    assert "delete_page" in checked.problem
    assert "mcp.wiki.search" not in checked.problem
    assert refusals([checked]) == [Message("tool", checked.problem, tool_call_id="call_a")]


BAD_ARGUMENTS = [
    ("cut off", '{"query": "dep', "not valid JSON"),
    ("not a number", '{"query": "deploy", "limit": NaN}', "not valid JSON"),
    ("without end", '{"query": "deploy", "limit": Infinity}', "not valid JSON"),
    ("a number too large", '{"query": "deploy", "limit": 1e400}', "not valid JSON"),
    ("none, where one is required", "", "query"),
    ("a list", '["deploy"]', "must be a JSON object"),
    ("a text", '"deploy"', "must be a JSON object"),
    ("nothing", "null", "must be a JSON object"),
    ("a required one missing", '{"limit": 3}', "query"),
    ("of the wrong type", '{"query": "deploy", "limit": "three"}', "limit"),
    ("below the least", '{"query": "deploy", "limit": 0}', "limit"),
    ("one too many", '{"query": "deploy", "force": true}', "force"),
]


@pytest.mark.ac("AC-002-4")
@pytest.mark.parametrize(
    ("arguments", "named"),
    [case[1:] for case in BAD_ARGUMENTS],
    ids=[case[0] for case in BAD_ARGUMENTS],
)
def test_ac_002_4_call_with_wrong_arguments_is_not_run(arguments: str, named: str) -> None:
    reply = said(ToolCall("call_a", "mcp.wiki.search", arguments))

    (checked,) = check_calls(reply, [SEARCH, DELETE])

    assert checked.arguments is None
    assert checked.problem is not None
    assert named in checked.problem
    assert refusals([checked]) == [Message("tool", checked.problem, tool_call_id="call_a")]


@pytest.mark.ac("AC-002-4")
def test_ac_002_4_call_that_fits_its_tool_may_run() -> None:
    reply = said(
        ToolCall("call_a", "mcp.wiki.search", '{"query": "deploy", "limit": 3}'),
        ToolCall("call_b", "delete_page", '{"id": "42", "note": "extra is fine here"}'),
    )

    checked = check_calls(reply, [SEARCH, DELETE])

    assert [found.problem for found in checked] == [None, None]
    assert checked[0].arguments == {"query": "deploy", "limit": 3}
    assert checked[1].arguments == {"id": "42", "note": "extra is fine here"}
    assert refusals(checked) == []

    # A tool that takes nothing may be called with no arguments written at all.
    lists = ToolSpec("list_pages", "Lists the pages", {"type": "object", "properties": {}})
    for nothing in ("", "  ", "{}"):
        (found,) = check_calls(said(ToolCall("call_a", "list_pages", nothing)), [lists])
        assert (found.arguments, found.problem) == ({}, None)


@pytest.mark.ac("AC-002-4")
async def test_ac_002_4_each_call_of_a_mixed_reply_gets_exactly_one_answer() -> None:
    fake = ScriptedLlm()
    fake.say(
        calls=[
            call(0, {"query": "deploy"}, "call_a"),
            call("delete_everything", {}, "call_b"),
            call(0, '{"query": "dep', "call_c"),
            call(1, {"page": "42"}, "call_d"),
        ],
        finish="length",
    )
    fake.say("I will correct the calls")
    client = client_of(fake)
    asked = [Message("user", "clean up")]

    reply = await client.chat(asked, [SEARCH, DELETE])
    checked = check_calls(reply, [SEARCH, DELETE])

    assert [found.arguments for found in checked] == [{"query": "deploy"}, None, None, None]
    assert "cut off" in (checked[2].problem or "")
    assert "id" in (checked[3].problem or "")
    # Only the first may run; the others are answered with what was wrong.
    ran = [Message("tool", '{"pages": 2}', tool_call_id="call_a")]
    answers = [*ran, *refusals(checked)]
    assert sorted(answer.tool_call_id or "" for answer in answers) == [
        "call_a",
        "call_b",
        "call_c",
        "call_d",
    ]
    # The endpoint takes the conversation: every call answered, every echoed call well formed.
    after = await client.chat([*asked, reply.message, *answers], [SEARCH, DELETE])
    assert after.message.content == "I will correct the calls"


@pytest.mark.ac("AC-002-4")
def test_ac_002_4_tool_whose_rules_cannot_be_applied_is_not_run(tmp_path: Path) -> None:
    asked_for: list[str] = []

    class Rules(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked_for.append(self.path)
            body = b'{"type": "object"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    on_disk = tmp_path / "rules.json"
    on_disk.write_text('{"enum": ["what-the-file-holds"]}', encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Rules)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        elsewhere = f"http://127.0.0.1:{server.server_address[1]}/rules.json"
        tools = [
            ToolSpec("broken", "has rules that are not a schema", {"type": 5}),
            # Wrong in a place that these arguments would never come to.
            ToolSpec("flawed", "", {"properties": {"limit": {"minimum": "one"}}}),
            ToolSpec("remote", "rules kept at an address", {"$ref": elsewhere}),
            ToolSpec(
                "local", "rules kept in a file", {"properties": {"a": {"$ref": on_disk.as_uri()}}}
            ),
        ]
        calls = [ToolCall(f"call_{tool.name}", tool.name, '{"a": "guess"}') for tool in tools]

        checked = check_calls(said(*calls), tools)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert [found.arguments for found in checked] == [None, None, None, None]
    assert all("cannot be applied" in (found.problem or "") for found in checked)
    # Rules kept elsewhere are not fetched: nothing was asked of the address or the file.
    assert asked_for == []
    assert "what-the-file-holds" not in "".join(found.problem or "" for found in checked)

    # Rules that point to a part of themselves are applied as usual.
    inside = {
        "$defs": {"count": {"type": "integer"}},
        "properties": {"a": {"$ref": "#/$defs/count"}},
    }
    (found,) = check_calls(
        said(ToolCall("call_a", "inside", '{"a": "guess"}')), [ToolSpec("inside", "", inside)]
    )
    assert "a: 'guess' is not of type 'integer'" in (found.problem or "")


@pytest.mark.ac("AC-002-4")
def test_ac_002_4_empty_or_cut_off_reply_is_told_to_the_llm() -> None:
    fine = [
        said(finish="stop", text="all done"),
        said(ToolCall("call_a", "delete_page", '{"id": "1"}')),
        said(ToolCall("call_a", "delete_page", '{"id": "1"}'), finish="stop", text="calling"),
    ]
    assert [reply_problem(reply) for reply in fine] == [None, None, None]

    unseen = chr(0x200B) + chr(0xFEFF) + " "  # characters that take no room
    for empty in (
        said(finish="stop"),
        said(finish="stop", text=" \n\t"),
        said(finish="stop", text=unseen),
        said(finish=""),
    ):
        assert "empty" in (reply_problem(empty) or "")
    assert "cut off" in (reply_problem(said(finish="length", text="The plan is to")) or "")
    assert "cut off" in (reply_problem(said(finish="LENGTH", text="The plan is to")) or "")
    assert "cut off" in (reply_problem(said(finish="length")) or "")


@pytest.mark.ac("AC-002-4")
@pytest.mark.parametrize("finish", ["length", "LENGTH"])
@pytest.mark.parametrize("arguments", ["", " ", "\n", '{"filter": "ol'])
def test_ac_002_4_call_of_a_reply_that_was_cut_off_is_not_run(finish: str, arguments: str) -> None:
    # Every argument is optional, so no arguments at all would fit the tool. In a reply
    # that ended early they may be what was lost: delete everything, or only what is old?
    deletes = ToolSpec(
        "delete_pages", "", {"type": "object", "properties": {"filter": {"type": "string"}}}
    )
    reply = said(ToolCall("call_a", "delete_pages", arguments), finish=finish)

    (checked,) = check_calls(reply, [deletes])

    assert checked.arguments is None
    assert "cut off" in (checked.problem or "")


@pytest.mark.ac("AC-002-4")
async def test_ac_002_4_call_without_arguments_goes_back_as_an_empty_object() -> None:
    fake = ScriptedLlm()
    fake.say("done")
    earlier = ToolCall("call_a", "delete_page", "")
    turns = [
        Message("user", "go on"),
        Message("assistant", "", (earlier,)),
        Message("tool", "the id is missing", tool_call_id="call_a"),
    ]

    await client_of(fake).chat(turns, [DELETE])

    echoed = fake.requests[0]["messages"][1]["tool_calls"][0]["function"]
    assert echoed == {"name": "delete_page", "arguments": "{}"}


@pytest.mark.ac("AC-002-4")
def test_ac_002_4_refusal_of_an_unknown_tool_says_when_it_names_only_some() -> None:
    many = [ToolSpec(f"tool_{number:02}", "", {"type": "object"}) for number in range(45)]

    (checked,) = check_calls(said(ToolCall("call_a", "tool_99", "{}")), many)

    assert "tool_39" in (checked.problem or "")
    assert "tool_40" not in (checked.problem or "")
    assert "and 5 more" in (checked.problem or "")


@pytest.mark.ac("AC-002-1")
@pytest.mark.parametrize("given", [None, "call_0"])
async def test_ac_002_1_calls_of_several_turns_never_share_an_id(given: str | None) -> None:
    # A server that gives its calls no id, or the same one in every reply.
    fake = ScriptedLlm()
    fake.say(calls=[call(0, {"query": "a"}, given)])
    fake.say(calls=[call(0, {"query": "b"}, given), call(0, {"query": "c"}, given)])
    fake.say("done")
    client = client_of(fake)
    turns = [Message("user", "search twice")]

    for _ in range(2):
        reply = await client.chat(turns, [SEARCH])
        answers = [Message("tool", "ok", tool_call_id=made.id) for made in reply.message.tool_calls]
        turns = [*turns, reply.message, *answers]
    last = await client.chat(turns, [SEARCH])

    ids = [made.id for turn in turns for made in turn.tool_calls]
    assert len(ids) == len(set(ids)) == 3
    assert last.message.content == "done"


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_tools_named_to_collide_still_go_out_under_different_names() -> None:
    # Each new tool is named what the first one is sent as by then.
    names = ["mcp.wiki.search"]
    for _ in range(20):
        names.append(wire_names(names)["mcp.wiki.search"])
    fake = ScriptedLlm()
    fake.say(calls=[call(index, {}, f"call_{index}") for index in range(len(names))])
    tools = [ToolSpec(name, "does something", {"type": "object"}) for name in names]

    reply = await client_of(fake).chat([Message("user", "call them all")], tools)

    sent = sent_names(fake.requests[0])
    assert len(set(names)) == len(names) == 21
    assert len(set(sent)) == 21
    assert all(ACCEPTED.fullmatch(name) for name in sent)
    assert [made.name for made in reply.message.tool_calls] == names


@pytest.mark.ac("AC-002-4")
async def test_ac_002_4_conversation_with_an_empty_reply_in_it_is_still_taken() -> None:
    fake = ScriptedLlm()
    fake.say("")
    fake.say("here is the answer")
    client = client_of(fake)

    empty = await client.chat(HELLO)
    problem = reply_problem(empty)
    assert problem is not None
    # The endpoint refuses an assistant turn with nothing in it; the turn is left out.
    after = await client.chat([*HELLO, empty.message, Message("user", problem)])

    assert after.message.content == "here is the answer"
    assert [turn["role"] for turn in fake.requests[1]["messages"]] == ["system", "user", "user"]


@pytest.mark.ac("AC-002-4")
def test_ac_002_4_faults_deep_inside_the_arguments_are_named_by_their_place() -> None:
    nested = ToolSpec(
        "make_table",
        "Makes a table",
        {
            "type": "object",
            "properties": {
                "rows": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
                "title": {"type": "string"},
            },
        },
    )
    reply = said(ToolCall("call_a", "make_table", '{"rows": [[1, 2], [3, "four"]], "title": 5}'))

    (checked,) = check_calls(reply, [nested])

    assert checked.arguments is None
    assert "rows/1/1: 'four' is not of type 'number'" in (checked.problem or "")
    assert "title: 5 is not of type 'string'" in (checked.problem or "")


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_two_tools_never_go_out_under_one_name() -> None:
    # The second tool is named exactly what the first would be sent as.
    first = "mcp.wiki.search"
    second = wire_name(first)
    assert second != first
    assert ACCEPTED.fullmatch(second)
    fake = ScriptedLlm()
    fake.say(calls=[call(0, {}, "call_a"), call(1, {}, "call_b")])
    tools = [ToolSpec(name, "does something", {"type": "object"}) for name in (first, second)]

    reply = await client_of(fake).chat([Message("user", "call both")], tools)

    sent = sent_names(fake.requests[0])
    assert sent[1] == second
    assert sent[0] != second
    assert [made.name for made in reply.message.tool_calls] == [first, second]


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_key_is_sent_without_the_space_around_it() -> None:
    fake = ScriptedLlm()
    fake.say("hello there")
    padded = OpenAiClient(
        registered(f"  {fake.key}\n"), Redactor([fake.key]), transport=fake.transport()
    )

    assert (await padded.chat(HELLO)).message.content == "hello there"


@pytest.mark.ac("AC-002-1")
@pytest.mark.parametrize("key", ["kéy-Zq9Kx7Lm2Pw4", "two\nlines-Zq9Kx7Lm2Pw4", "키-Zq9Kx7Lm2Pw4"])
async def test_ac_002_1_key_that_cannot_be_sent_is_a_failure_of_the_key(key: str) -> None:
    fake = ScriptedLlm(key)
    client = OpenAiClient(registered(key), Redactor([]), transport=fake.transport())

    with pytest.raises(LlmUnavailable) as failure:
        await client.chat(HELLO)

    assert failure.value.kind == "auth"
    assert "Zq9Kx7" not in str(failure.value)
    assert fake.received == 0


@pytest.mark.ac("AC-002-1")
async def test_ac_002_1_counts_that_are_not_numbers_are_left_out() -> None:
    fake = ScriptedLlm()
    usage = {"prompt_tokens": "12", "completion_tokens": True}
    fake.answer(200, {"choices": [{"message": {"content": "hi"}}], "usage": usage})
    usage = {"prompt_tokens": -5, "completion_tokens": 1.5}
    fake.answer(200, {"choices": [{"message": {"content": "hi"}}], "usage": usage})
    fake.answer(200, {"choices": [{"message": {"content": "hi"}}], "usage": "unknown"})
    fake.answer(201, {"choices": [{"message": {"content": "hi"}}]})
    fake.answer(307, {}, headers={"Location": "https://elsewhere.example.com/v1"})
    client = client_of(fake)

    for _ in range(3):
        reply = await client.chat(HELLO)
        assert (reply.input_tokens, reply.output_tokens) == (None, None)
    with pytest.raises(LlmUnavailable) as odd:
        await client.chat(HELLO)
    assert odd.value.kind == "bad_reply"
    # A redirect is not followed: the key would go to another host.
    with pytest.raises(LlmRejected) as moved:
        await client.chat(HELLO)
    assert moved.value.status == 307
    assert len(fake.requests) == 5

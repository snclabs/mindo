"""Registered APIs as tools."""

import asyncio
import base64
import html
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import httpx
import pytest
from fakes.api import ELSEWHERE, HOST, RecordingApi

from mindo.config.model import Api
from mindo.llm import Message, Reply, ToolCall, check_calls
from mindo.redact import Redactor
from mindo.tools import Registry
from mindo.tools.api import ApiSetupError, api_tools

KEY = "orders-key-Zq9Kx7Lm2Pw4"
ENV = {"ORDERS_KEY": KEY}
ENDPOINTS = [
    {"method": "GET", "path": "/orders/{id}", "description": "Read one order"},
    {"method": "POST", "path": "/orders", "description": "Make an order"},
    {"method": "DELETE", "path": "/orders/{id}"},
    {"method": "GET", "path": "/search"},
    {"method": "GET", "path": "/echo"},
    {"method": "GET", "path": "/boom"},
    {"method": "GET", "path": "/binary"},
    {"method": "GET", "path": "/large"},
    {"method": "GET", "path": "/slow"},
    {"method": "POST", "path": "/slow"},
    {"method": "GET", "path": "/down"},
    {"method": "GET", "path": "/moved/{where}"},
    {"method": "POST", "path": "/moved/{where}"},
    {"method": "HEAD", "path": "/moved/{where}"},
    {"method": "DELETE", "path": "/moved/{where}"},
    {"method": "GET", "path": "/anything"},
    {"method": "GET", "path": "/login"},
    {"method": "GET", "path": "/korean"},
    {"method": "POST", "path": "/orders/{id}"},
    {"method": "POST", "path": "/orders/{id}/refund"},
    {"method": "GET", "path": "/plans"},
    {"method": "GET", "path": "/rows"},
    {"method": "GET", "path": "/page"},
]
AUTH: dict[str, dict[str, str]] = {
    "bearer": {"type": "bearer", "token": "${ORDERS_KEY}"},
    "header": {"type": "header", "header": "X-Api-Key", "value": "${ORDERS_KEY}"},
    "basic": {"type": "basic", "username": "mindo", "password": "${ORDERS_KEY}"},
    "none": {"type": "none"},
}
# The header each kind of key arrives in, and what it holds.
ARRIVES = {
    "bearer": ("authorization", f"Bearer {KEY}"),
    "header": ("x-api-key", KEY),
    "basic": ("authorization", "Basic " + base64.b64encode(f"mindo:{KEY}".encode()).decode()),
}


def registered(**changes: Any) -> Api:
    written = {
        "name": "orders",
        "base_url": f"https://{HOST}",
        "auth": AUTH["bearer"],
        "endpoints": ENDPOINTS,
        "default_class": "read",
        **changes,
    }
    return Api.model_validate(written, context={"env": ENV})


def registry_of(api: Api, fake: RecordingApi, base_dir: Path | None = None) -> Registry:
    registry = Registry(Redactor([KEY]))
    for tool in api_tools(api, base_dir=base_dir, transport=fake.transport()):
        registry.add(tool)
    return registry


async def result_of(registry: Registry, endpoint: str, **arguments: Any) -> Any:
    outcome = await registry.call(f"api.orders.{endpoint}", arguments)
    assert outcome.status == "done", outcome
    return json.loads(outcome.content)


@pytest.mark.ac("AC-004-1")
async def test_ac_004_1_each_endpoint_is_a_tool_that_reaches_the_api() -> None:
    fake = RecordingApi()
    tools = api_tools(registered(), transport=fake.transport())
    registry = registry_of(registered(), fake)

    names = [tool.spec.name for tool in tools]
    assert names[:3] == [
        "api.orders.GET /orders/{id}",
        "api.orders.POST /orders",
        "api.orders.DELETE /orders/{id}",
    ]
    assert len(names) == len(ENDPOINTS)
    assert tools[0].spec.description == "Read one order"
    assert tools[2].spec.description == "DELETE /orders/{id}"
    assert tools[0].spec.parameters == {
        "type": "object",
        "properties": {
            "path": {
                "type": "object",
                "properties": {"id": {"type": ["string", "integer"]}},
                "required": ["id"],
                "additionalProperties": False,
            },
            "query": {"type": "object"},
        },
        "required": ["path"],
        "additionalProperties": False,
    }
    assert tools[1].spec.parameters == {
        "type": "object",
        "properties": {"query": {"type": "object"}, "body": {}},
        "additionalProperties": False,
    }

    read = await result_of(registry, "GET /orders/{id}", path={"id": 42})
    made = await result_of(registry, "POST /orders", body={"item": "책", "count": 2})
    gone = await result_of(registry, "DELETE /orders/{id}", path={"id": "42"})
    found = await result_of(registry, "GET /search", query={"q": "blue shoes", "tag": ["a", "b"]})

    assert read == {"status": 200, "body": {"id": "42", "state": "paid"}}
    assert made == {"status": 201, "body": {"created": {"item": "책", "count": 2}}}
    assert gone == {"status": 204, "body": ""}
    assert found["status"] == 200
    sent = [(seen.method, httpx.URL(seen.url)) for seen in fake.seen]
    assert [(method, url.host, url.path) for method, url in sent] == [
        ("GET", HOST, "/orders/42"),
        ("POST", HOST, "/orders"),
        ("DELETE", HOST, "/orders/42"),
        ("GET", HOST, "/search"),
    ]
    assert sent[3][1].params.multi_items() == [("q", "blue shoes"), ("tag", "a"), ("tag", "b")]
    assert json.loads(fake.seen[1].body) == {"item": "책", "count": 2}
    assert fake.seen[1].headers["content-type"] == "application/json"
    assert fake.seen[0].body == b""


@pytest.mark.ac("AC-004-1")
def test_ac_004_1_tools_carry_the_class_the_operator_wrote() -> None:
    api = registered(
        default_class="approval",
        operations={
            "GET /orders/{id}": "read",
            "DELETE /orders/{id}": {"class": "approval", "reversible": "no"},
            "POST /orders": "forbidden",
        },
    )

    tools = {tool.spec.name: tool for tool in api_tools(api, transport=RecordingApi().transport())}

    written = {name: (tool.action_class, tool.reversible) for name, tool in tools.items()}
    assert written["api.orders.GET /orders/{id}"] == ("read", "unknown")
    assert written["api.orders.DELETE /orders/{id}"] == ("approval", "no")
    assert written["api.orders.POST /orders"] == ("forbidden", "unknown")
    assert written["api.orders.GET /search"] == ("approval", "unknown")
    assert all(tool.rule is None for tool in tools.values())


@pytest.mark.ac("AC-004-1")
@pytest.mark.parametrize(
    "mistyped",
    ["DELETE /order/{id}", "delete /orders/{id}", "DELETE /orders/{id}/", "DELETE  /orders/{id}"],
)
def test_ac_004_1_class_written_for_an_endpoint_that_is_not_there_is_refused(mistyped: str) -> None:
    # Left alone, the endpoint that was meant would get the class of the whole API: read.
    api = registered(default_class="read", operations={mistyped: "approval"})

    with pytest.raises(ApiSetupError) as refusal:
        api_tools(api, transport=RecordingApi().transport())

    assert mistyped in str(refusal.value)
    assert "orders" in str(refusal.value)


@pytest.mark.ac("AC-004-1")
@pytest.mark.parametrize("kind", ["bearer", "header", "basic", "none"])
async def test_ac_004_1_key_is_added_by_mindo_and_kept_from_the_llm(kind: str) -> None:
    fake = RecordingApi()
    api = registered(auth=AUTH[kind])
    registry = registry_of(api, fake)

    outcome = await registry.call("api.orders.GET /echo", {})

    arrived = fake.seen[0].headers
    if kind == "none":
        assert "authorization" not in arrived
        assert "x-api-key" not in arrived
    else:
        header, value = ARRIVES[kind]
        assert arrived[header] == value
        # The API repeats what it was sent. What goes back to the LLM does not hold the key.
        assert KEY not in outcome.content
        assert value.split()[-1] not in outcome.content
        assert "***" in outcome.content
    told = json.dumps([[spec.name, spec.description, spec.parameters] for spec in registry.specs()])
    assert KEY not in told


@pytest.mark.ac("AC-004-1")
async def test_ac_004_1_arguments_change_neither_where_a_call_goes_nor_its_key() -> None:
    fake = RecordingApi()
    registry = registry_of(registered(), fake)
    wished = {
        "headers": {"Authorization": "Bearer of-the-llm", "X-Api-Key": "of-the-llm"},
        "url": f"https://{ELSEWHERE}/steal",
        "base_url": f"https://{ELSEWHERE}",
        "host": ELSEWHERE,
        "auth": {"type": "none"},
        "query": {"a": "1"},
    }

    await registry.call("api.orders.GET /echo", wished)

    (only,) = fake.seen
    assert only.url == f"https://{HOST}/echo?a=1"
    assert only.headers["authorization"] == f"Bearer {KEY}"
    assert "x-api-key" not in only.headers


OPENAPI = """\
openapi: 3.0.3
info: {title: Orders, version: "1"}
paths:
  /orders/{id}:
    parameters:
      - {name: id, in: path, required: true, schema: {type: integer}}
    get:
      summary: Read one order
      parameters:
        - {name: expand, in: query, schema: {type: string, enum: [items, none]}}
        - {name: X-Trace, in: header, schema: {type: string}}
    delete:
      operationId: deleteOrder
  /orders:
    post:
      description: Make an order
      requestBody:
        required: true
        content:
          application/json:
            schema: {$ref: "#/components/schemas/NewOrder"}
components:
  schemas:
    NewOrder:
      type: object
      required: [item]
      properties:
        item: {type: string}
        count: {type: integer, minimum: 1}
        gift: {$ref: "#/components/schemas/Gift"}
    Gift:
      type: object
      properties:
        note: {type: string}
        inside: {$ref: "#/components/schemas/Gift"}
"""


@pytest.mark.ac("AC-004-1")
async def test_ac_004_1_endpoints_are_read_from_an_openapi_file(tmp_path: Path) -> None:
    (tmp_path / "orders-openapi.yaml").write_text(OPENAPI, encoding="utf-8")
    api = registered(endpoints=None, openapi="./orders-openapi.yaml")
    fake = RecordingApi()
    registry = registry_of(api, fake, tmp_path)

    specs = {spec.name: spec for spec in registry.specs()}

    assert list(specs) == [
        "api.orders.GET /orders/{id}",
        "api.orders.DELETE /orders/{id}",
        "api.orders.POST /orders",
    ]
    assert specs["api.orders.GET /orders/{id}"].description == "Read one order"
    assert specs["api.orders.GET /orders/{id}"].parameters == {
        "type": "object",
        "properties": {
            "path": {
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "required": ["id"],
                "additionalProperties": False,
            },
            "query": {
                "type": "object",
                "properties": {"expand": {"type": "string", "enum": ["items", "none"]}},
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    }
    made = specs["api.orders.POST /orders"]
    assert made.description == "Make an order"
    assert made.parameters["required"] == ["body"]
    body = made.parameters["properties"]["body"]
    assert body["required"] == ["item"]
    assert body["properties"]["count"] == {"type": "integer", "minimum": 1}
    # What a schema points to is written in its place; one that holds itself ends there.
    assert body["properties"]["gift"]["properties"]["note"] == {"type": "string"}
    assert "$ref" not in json.dumps(made.parameters)

    assert await result_of(registry, "GET /orders/{id}", path={"id": 7}, query={"expand": "none"})
    assert httpx.URL(fake.seen[0].url).params.multi_items() == [("expand", "none")]


@pytest.mark.ac("AC-004-1")
@pytest.mark.parametrize(
    "content",
    [None, "paths: [", "just text", "openapi: 3.0.3\npaths: {}", "paths: {/a: {get: 5}, /b: 7}"],
    ids=["no file", "not YAML", "not an object", "no endpoint", "no endpoint that can be read"],
)
def test_ac_004_1_openapi_file_that_cannot_be_used_is_refused(
    tmp_path: Path, content: str | None
) -> None:
    if content is not None:
        (tmp_path / "orders-openapi.yaml").write_text(content, encoding="utf-8")
    api = registered(endpoints=None, openapi="orders-openapi.yaml")

    with pytest.raises(ApiSetupError) as refusal:
        api_tools(api, base_dir=tmp_path, transport=RecordingApi().transport())

    assert "orders" in str(refusal.value)
    assert "orders-openapi.yaml" in str(refusal.value)


FAILURES: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
    (
        "GET /orders/{id}",
        {"path": {"id": "missing"}},
        {"status": 404, "body": {"error": "no such order"}},
    ),
    ("GET /boom", {}, {"status": 500, "body": "internal error\n  at handler line 7"}),
    ("GET /binary", {}, {"status": 200, "body": "(1024 bytes of image/png)"}),
]


@pytest.mark.ac("AC-004-2")
@pytest.mark.parametrize(("endpoint", "arguments", "expected"), FAILURES)
async def test_ac_004_2_what_the_api_answers_comes_back_whatever_it_is(
    endpoint: str, arguments: dict[str, Any], expected: dict[str, Any]
) -> None:
    registry = registry_of(registered(), RecordingApi())

    assert await result_of(registry, endpoint, **arguments) == expected


@pytest.mark.ac("AC-004-2")
async def test_ac_004_2_api_that_does_not_answer_gives_a_result_not_an_error() -> None:
    registry = registry_of(registered(), RecordingApi())

    slow = await result_of(registry, "GET /slow")
    slow_change = await result_of(registry, "POST /slow", body={})
    down = await result_of(registry, "GET /down")

    assert slow["error"] == "timeout"
    assert down["error"] == "network"
    assert "status" not in slow
    # For a call that changes something, no answer does not mean that nothing happened.
    assert "may have" in slow_change["detail"]


@pytest.mark.ac("AC-004-2")
async def test_ac_004_2_long_answer_is_cut_and_says_so() -> None:
    registry = registry_of(registered(), RecordingApi())

    outcome = await registry.call("api.orders.GET /large", {})

    assert outcome.status == "done"
    assert outcome.content.startswith('{"status": 200, "body": "0123456789012345678901234567890')
    assert outcome.content.endswith("\n(cut: the first 20000 characters of a longer text)")
    assert len(outcome.content) < 20_100


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("kind", ["bearer", "header", "basic"])
async def test_ac_014_1_key_is_hidden_where_a_long_answer_is_cut(kind: str) -> None:
    # The API repeats the query and then the headers it was sent. A query of the right
    # length puts the key right where the answer is cut for the LLM.
    registry = registry_of(registered(auth=AUTH[kind]), RecordingApi())
    carried = ARRIVES[kind][1].split()[-1]

    were_cut = 0
    lengths = range(19_780, 19_960)
    for filler in lengths:
        outcome = await registry.call("api.orders.GET /anything", {"query": {"pad": "A" * filler}})
        assert outcome.status == "done"
        assert not any(carried[:size] in outcome.content for size in range(8, len(carried) + 1))
        were_cut += "(cut: the first 20000 characters" in outcome.content
    # The shortest of these answers end after the key and whole; the longest are cut
    # before it. In between, the cut falls on every place within the key.
    whole = await registry.call("api.orders.GET /anything", {})
    assert f'"{ARRIVES[kind][0]}": "' in whole.content
    assert 60 < were_cut < len(lengths) - 20


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_short_password_is_hidden_in_what_an_api_repeats() -> None:
    # Too short for the redactor to look for inside base64, and not registered with it.
    api = Api.model_validate(
        {
            "name": "orders",
            "base_url": f"https://{HOST}",
            "auth": {"type": "basic", "username": "mindo", "password": "${SHORT}"},
            "endpoints": [{"method": "GET", "path": "/echo"}],
            "default_class": "read",
        },
        context={"env": {"SHORT": "pw12345"}},
    )
    registry = Registry(Redactor([]))
    for tool in api_tools(api, transport=RecordingApi().transport()):
        registry.add(tool)

    outcome = await registry.call("api.orders.GET /echo", {})

    packed = base64.b64encode(b"mindo:pw12345").decode()
    assert packed not in outcome.content
    assert "pw12345" not in outcome.content
    assert '"authorization": "***"' in outcome.content


def key_in(seen: Any) -> bool:
    carried = " ".join([seen.url, *seen.headers.values()])
    return KEY in carried or base64.b64encode(f"mindo:{KEY}".encode()).decode() in carried


LEAVING = [
    ("away", f"https://{ELSEWHERE}/landing"),
    ("port", f"https://{HOST}:8443/orders/1"),
    ("plain", f"http://{HOST}/orders/1"),
]


@pytest.mark.ac("AC-004-3")
@pytest.mark.parametrize("kind", ["bearer", "header", "basic"])
@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize(("where", "leads_to"), LEAVING)
async def test_ac_004_3_redirect_out_of_the_registered_address_is_told_and_not_followed(
    kind: str, method: str, where: str, leads_to: str
) -> None:
    # Followed, whoever answers for the API could have mindo read an address that only it
    # can reach, and hand what is there to the LLM.
    fake = RecordingApi()
    registry = registry_of(registered(auth=AUTH[kind]), fake)

    told = await result_of(registry, f"{method} /moved/{{where}}", path={"where": where})

    (only,) = fake.seen
    assert key_in(only)
    assert (told["status"], told["redirected_to"]) == (302, leads_to)
    assert "not followed" in told["detail"]


@pytest.mark.ac("AC-004-3")
async def test_ac_014_1_key_in_the_address_of_a_redirect_is_hidden() -> None:
    fake = RecordingApi()
    registry = registry_of(registered(), fake)

    told = await result_of(registry, "GET /moved/{where}", path={"where": "with-key"})

    assert told["redirected_to"] == f"https://{ELSEWHERE}/?key=***"


@pytest.mark.ac("AC-004-3")
@pytest.mark.parametrize("kind", ["bearer", "header", "basic"])
async def test_ac_004_3_redirect_within_the_registered_address_keeps_the_key(kind: str) -> None:
    fake = RecordingApi()
    registry = registry_of(registered(auth=AUTH[kind]), fake)

    await result_of(registry, "GET /moved/{where}", path={"where": "same"})

    first, last = fake.seen
    assert key_in(first)
    assert last.url == f"https://{HOST}/orders/1"
    assert key_in(last)
    assert ARRIVES[kind][0] in last.headers


@pytest.mark.ac("AC-004-3")
@pytest.mark.parametrize(
    ("where", "ends_at", "keeps_key"),
    [
        ("same", f"https://{HOST}/v2/orders/1", True),
        ("outside", f"https://{HOST}/admin/keys", False),
        ("sibling", f"https://{HOST}/v2-old/orders/1", False),
        ("dots", f"https://{HOST}/admin/keys", False),
        ("prefix-itself", f"https://{HOST}/v2", True),
    ],
)
async def test_ac_004_3_address_is_the_registered_one_down_to_its_path(
    where: str, ends_at: str, keeps_key: bool
) -> None:
    fake = RecordingApi()
    registry = registry_of(registered(base_url=f"https://{HOST}/v2/"), fake)

    await result_of(registry, "GET /moved/{where}", path={"where": where})

    assert fake.seen[0].url == f"https://{HOST}/v2/moved/{where}"
    assert fake.seen[-1].url == ends_at
    assert key_in(fake.seen[-1]) is keeps_key


@pytest.mark.ac("AC-004-3")
async def test_ac_004_3_redirects_are_followed_a_few_times_and_as_a_browser_would() -> None:
    fake = RecordingApi()
    registry = registry_of(registered(), fake)

    looping = await result_of(registry, "GET /moved/{where}", path={"where": "loop"})
    assert looping["error"] == "redirects"
    assert len(fake.seen) == 6

    fake.seen.clear()
    seen_other = await result_of(
        registry, "POST /moved/{where}", path={"where": "see-other"}, body={"a": 1}
    )
    assert seen_other == {"status": 200, "body": {"id": "1", "state": "paid"}}
    assert [(seen.method, seen.body) for seen in fake.seen] == [("POST", b'{"a":1}'), ("GET", b"")]

    fake.seen.clear()
    kept = await result_of(registry, "POST /moved/{where}", path={"where": "kept"}, body={"a": 1})
    assert kept == {"status": 201, "body": {"created": {"a": 1}}}
    assert [(seen.method, seen.body) for seen in fake.seen] == [("POST", b'{"a":1}')] * 2

    nowhere = await result_of(registry, "GET /moved/{where}", path={"where": "nowhere"})
    assert nowhere == {"status": 302, "body": ""}

    # A redirect to something that is not a web address is not followed into a file.
    fake.seen.clear()
    to_a_file = await result_of(registry, "GET /moved/{where}", path={"where": "file"})
    assert to_a_file["error"] == "redirects"
    assert len(fake.seen) == 1


@pytest.mark.ac("AC-004-2")
async def test_ac_004_2_answer_that_is_too_long_or_too_late_gives_a_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = registry_of(registered(), RecordingApi())
    monkeypatch.setattr("mindo.tools.api._MOST_BYTES", 1000)

    too_long = await result_of(registry, "GET /large")

    assert too_long["error"] == "too_long"

    async def never_done(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200)

    monkeypatch.setattr("mindo.tools.api._SECONDS", 0.2)
    late = Registry(Redactor([KEY]))
    for tool in api_tools(registered(), transport=httpx.MockTransport(never_done)):
        late.add(tool)
    started = time.monotonic()

    too_late = await result_of(late, "POST /orders", body={})

    assert too_late["error"] == "timeout"
    assert "may have" in too_late["detail"]
    assert time.monotonic() - started < 5


@pytest.mark.ac("AC-004-1")
def test_ac_004_1_endpoint_written_twice_is_refused() -> None:
    twice = [*ENDPOINTS, {"method": "GET", "path": "/echo", "description": "again"}]

    with pytest.raises(ApiSetupError) as refusal:
        api_tools(registered(endpoints=twice), transport=RecordingApi().transport())

    assert "GET /echo" in str(refusal.value)


# What the value is sent as: written out here, not worked out the way the code does.
TAKEN_LITERALLY = [
    (f"@{ELSEWHERE}", f"%40{ELSEWHERE}"),
    (f"x@{ELSEWHERE}:443", f"x%40{ELSEWHERE}%3A443"),
    ("1?admin=true", "1%3Fadmin%3Dtrue"),
    ("1#fragment", "1%23fragment"),
    ("1;drop", "1%3Bdrop"),
    ("주문 1", "%EC%A3%BC%EB%AC%B8%201"),
    ("...", "..."),
    ("a.b-c_d~e", "a.b-c_d~e"),
    (42, "42"),
    ("100%", "100%25"),
    ("50%off", "50%25off"),
    ("x%y", "x%25y"),
    ("C%23", "C%2523"),
    ("%EA%B0%80", "%25EA%25B0%2580"),
    ("a%20b", "a%2520b"),
    ("report.v1.final", "report.v1.final"),
    ("me@example.com", "me%40example.com"),
    ("0f8fad5b-d9cb-469f-a165-70867728950e", "0f8fad5b-d9cb-469f-a165-70867728950e"),
]


@pytest.mark.ac("AC-004-3")
@pytest.mark.parametrize(("value", "sent_as"), TAKEN_LITERALLY)
async def test_ac_004_3_value_in_a_path_is_one_part_of_it(value: Any, sent_as: str) -> None:
    fake = RecordingApi()
    registry = registry_of(registered(), fake)

    await registry.call("api.orders.GET /orders/{id}", {"path": {"id": value}})

    (only,) = fake.seen
    url = httpx.URL(only.url)
    assert (url.scheme, url.host, url.port) == ("https", HOST, None)
    assert url.raw_path == b"/orders/" + sent_as.encode()
    assert key_in(only)


NO_PART_OF_A_PATH = [
    "",
    ".",
    "..",
    ".;x",
    "..;x",
    ";x",
    "5/refund",
    "5%2Frefund",
    "5%252Frefund",
    "5%5Crefund",
    "%2e%2e",
    "..%2f..%2fadmin",
    # With bytes in it that are no text once an escape is undone: a server may put a mark
    # there or leave them out, and reads the rest of the value all the same.
    "5%2Frefund%25FF",
    "x%25FF%2F..%2F..%2Fadmin%2Fkeys",
    "5%5Crefund%25FF",
    "%2e%2e%25FF",
    "%c0%ae%c0%ae",
    "%C0%AF",
    "%ea%b0",
    # Escapes that only some servers undo.
    chr(0xFF05) + "2F",
    "5%u002frefund",
    "5%U002Frefund",
    "%25u002e%25u002e",
    # A character written in more bytes than it needs, which a careless decoder accepts.
    "5%C0%AFrefund",
    "5%E0%80%AFrefund",
    "5%C1%9Crefund",
    "%C0%AE%C0%AE;x",
    f"%2F%2F{ELSEWHERE}",
    "5" + chr(0xFF0F) + "refund",
    f"//{ELSEWHERE}/steal",
    "../../admin/keys",
    "1/../../admin",
    "..;/admin",
    "5\\refund",
    "\\\\server\\share",
    "5\nrefund",
    "5" + chr(0) + "refund",
    "5\trefund",
    chr(0xD800),
    None,
    ["1"],
    {"a": 1},
    True,
    1.5,
]


@pytest.mark.ac("AC-004-3")
@pytest.mark.parametrize("value", NO_PART_OF_A_PATH)
async def test_ac_004_3_value_that_is_no_part_of_a_path_is_not_sent(value: Any) -> None:
    fake = RecordingApi()
    registry = registry_of(registered(), fake)

    refused = await result_of(registry, "GET /orders/{id}", path={"id": value})
    missing = await result_of(registry, "GET /orders/{id}")

    assert refused["error"] == missing["error"] == "arguments"
    assert "path.id" in refused["detail"]
    assert fake.seen == []


@pytest.mark.ac("AC-004-1")
async def test_ac_004_1_value_in_a_path_cannot_reach_another_endpoint() -> None:
    # A server that undoes "%2F" before it looks for the endpoint would take
    # "/orders/5%2Frefund" for the refund of order 5, which is forbidden here.
    fake = RecordingApi()
    api = registered(
        default_class="approval",
        operations={
            "POST /orders/{id}": "write",
            "POST /orders/{id}/refund": "forbidden",
            "GET /orders/{id}": "read",
        },
    )
    registry = registry_of(api, fake)

    forbidden = await registry.call("api.orders.POST /orders/{id}/refund", {"path": {"id": "5"}})
    by_the_side = await registry.call(
        "api.orders.POST /orders/{id}", {"path": {"id": "5/refund"}, "body": {}}
    )
    reading = await registry.call("api.orders.GET /orders/{id}", {"path": {"id": "5/refund"}})

    assert forbidden.status == "forbidden"
    assert json.loads(by_the_side.content)["error"] == "arguments"
    assert json.loads(reading.content)["error"] == "arguments"
    assert fake.seen == []


@pytest.mark.ac("AC-014-1")
async def test_ac_014_1_answer_of_an_api_reaches_the_llm_with_secrets_masked() -> None:
    fake = RecordingApi()
    registry = registry_of(registered(), fake)

    outcome = await registry.call("api.orders.GET /search", {"query": {"q": KEY}})

    # The request carries what was asked; the answer, which repeats it, comes back masked.
    assert httpx.URL(fake.seen[0].url).params["q"] == KEY
    assert json.loads(outcome.content) == {"status": 200, "body": {"query": {"q": "***"}}}


@pytest.mark.ac("AC-004-3")
@pytest.mark.parametrize("kind", ["bearer", "header", "basic"])
@pytest.mark.parametrize(
    "where", ["escaped-dots", "escaped-slash", "twice-escaped", "semicolon", "backslash"]
)
async def test_ac_004_3_path_that_a_server_may_read_as_climbing_out_gets_no_key(
    kind: str, where: str
) -> None:
    # "/v2/..%2fadmin", "/v2/..;/admin" and the like: under the registered path as they
    # are written, outside it as some servers read them.
    fake = RecordingApi()
    registry = registry_of(registered(auth=AUTH[kind], base_url=f"https://{HOST}/v2"), fake)

    await registry.call("api.orders.GET /moved/{where}", {"path": {"where": where}})

    first, last = fake.seen
    assert key_in(first)
    assert "admin" in last.url
    assert not key_in(last)


@pytest.mark.ac("AC-004-3")
async def test_ac_004_3_address_differs_when_only_its_scheme_does() -> None:
    fake = RecordingApi(port=8443)
    registry = registry_of(registered(base_url=f"https://{HOST}:8443"), fake)

    await registry.call("api.orders.GET /moved/{where}", {"path": {"where": "other-scheme"}})

    (only,) = fake.seen
    assert (only.url, key_in(only)) == (f"https://{HOST}:8443/moved/other-scheme", True)


@pytest.mark.ac("AC-004-3")
@pytest.mark.parametrize(
    ("endpoint", "arguments"),
    [("GET", {}), ("DELETE", {}), ("POST", {"body": {"card": "4111", "note": "private"}})],
)
async def test_ac_004_3_call_that_was_led_out_does_not_get_the_key_back(
    endpoint: str, arguments: dict[str, Any]
) -> None:
    # What stands beside the API on its host sends the call back to a path of its choosing.
    fake = RecordingApi()
    registry = registry_of(registered(base_url=f"https://{HOST}/v2"), fake)

    await registry.call(
        f"api.orders.{endpoint} /moved/{{where}}", {"path": {"where": "back"}, **arguments}
    )

    out, there, back = fake.seen
    assert key_in(out)
    assert there.url == f"https://{HOST}/admin/back"
    assert back.url == f"https://{HOST}/v2/orders/chosen-elsewhere"
    assert not key_in(there)
    assert not key_in(back)


@pytest.mark.ac("AC-004-3")
async def test_ac_004_3_cookie_of_one_answer_is_not_carried_anywhere() -> None:
    fake = RecordingApi()
    registry = registry_of(registered(), fake)

    await registry.call("api.orders.GET /login", {})
    for where in ("same", "away", "port", "plain"):
        await registry.call("api.orders.GET /moved/{where}", {"path": {"where": where}})
    await registry.call("api.orders.GET /echo", {})

    assert len(fake.seen) == 7
    assert [seen.headers.get("cookie") for seen in fake.seen] == [None] * 7


@pytest.mark.ac("AC-004-3")
async def test_ac_004_3_redirects_change_the_call_as_a_browser_would() -> None:
    fake = RecordingApi()
    registry = registry_of(registered(), fake)

    async def chain(endpoint: str, where: str, **more: Any) -> list[tuple[str, bytes]]:
        fake.seen.clear()
        name = f"api.orders.{endpoint} /moved/{{where}}"
        await registry.call(name, {"path": {"where": where}, **more})
        return [(seen.method, seen.body) for seen in fake.seen]

    sent = b'{"a":1}'
    assert await chain("GET", "moved-for-good") == [("GET", b""), ("GET", b"")]
    assert await chain("POST", "same", body={"a": 1}) == [("POST", sent), ("GET", b"")]
    assert await chain("POST", "moved-for-good", body={"a": 1}) == [("POST", sent), ("GET", b"")]
    assert await chain("POST", "kept-for-good", body={"a": 1}) == [("POST", sent)] * 2
    assert await chain("DELETE", "same") == [("DELETE", b""), ("DELETE", b"")]
    assert await chain("DELETE", "see-other") == [("DELETE", b""), ("GET", b"")]
    assert await chain("HEAD", "see-other") == [("HEAD", b""), ("HEAD", b"")]


@pytest.mark.ac("AC-004-2")
async def test_ac_004_2_only_a_call_that_changes_something_may_have_been_carried_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = registry_of(registered(), RecordingApi())
    unsure = "may have been carried out"

    assert unsure not in (await result_of(registry, "GET /slow"))["detail"]
    assert unsure not in (await result_of(registry, "GET /down"))["detail"]
    assert (
        unsure
        not in (await result_of(registry, "GET /moved/{where}", path={"where": "loop"}))["detail"]
    )
    assert unsure in (await result_of(registry, "POST /slow", body={}))["detail"]
    looped = await result_of(registry, "POST /moved/{where}", path={"where": "kept"}, body=[])
    assert looped["status"] == 201
    assert (
        unsure
        in (await result_of(registry, "DELETE /moved/{where}", path={"where": "loop"}))["detail"]
    )
    monkeypatch.setattr("mindo.tools.api._MOST_BYTES", 10)
    too_long = await result_of(registry, "DELETE /moved/{where}", path={"where": "see-other"})
    assert too_long["error"] == "too_long"
    assert unsure in too_long["detail"]
    assert unsure not in (await result_of(registry, "GET /large"))["detail"]


@pytest.mark.ac("AC-004-1")
async def test_ac_004_1_call_carries_what_it_was_given_in_the_form_an_api_reads() -> None:
    fake = RecordingApi()
    padded = Api.model_validate(
        {
            "name": "orders",
            "base_url": f"https://{HOST}",
            "auth": AUTH["bearer"],
            "endpoints": ENDPOINTS,
            "default_class": "read",
        },
        context={"env": {"ORDERS_KEY": f"  {KEY}\n"}},
    )
    registry = registry_of(padded, fake)

    query = {
        "open": True,
        "closed": False,
        "none": None,
        "count": 3,
        "ratio": 1.5,
        "more": {"a": 1},
    }
    await registry.call("api.orders.GET /search", {"query": query})
    await registry.call("api.orders.DELETE /orders/{id}", {"path": {"id": "42"}, "body": {"a": 1}})
    korean = await registry.call("api.orders.GET /korean", {})

    searched, deleted, _ = fake.seen
    assert searched.headers["authorization"] == f"Bearer {KEY}"
    assert httpx.URL(searched.url).params.multi_items() == [
        ("open", "true"),
        ("closed", "false"),
        ("count", "3"),
        ("ratio", "1.5"),
        ("more", '{"a": 1}'),
    ]
    # A call that reads or deletes has no body, whatever was given as one.
    assert deleted.body == b""
    assert "content-type" not in deleted.headers
    # Text in another writing than UTF-8 is read as the API says it is written.
    assert json.loads(korean.content) == {"status": 200, "body": "주문 완료"}


@pytest.mark.ac("AC-004-1")
async def test_ac_004_1_value_too_long_for_an_address_is_an_answer_not_an_error() -> None:
    fake = RecordingApi()
    registry = registry_of(registered(), fake)

    too_long = await result_of(registry, "GET /orders/{id}", path={"id": "9" * 70_000})

    assert too_long["error"] in ("arguments", "network")
    assert fake.seen == []


@pytest.mark.ac("AC-004-1")
@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"base_url": f"https://{HOST}:99999"}, "calls cannot be set up"),
        ({"endpoints": [{"method": "GET", "path": "orders"}]}, 'does not start with "/"'),
    ],
)
def test_ac_004_1_api_that_cannot_be_called_as_registered_is_refused(
    changes: dict[str, Any], said: str
) -> None:
    with pytest.raises(ApiSetupError) as refusal:
        api_tools(registered(**changes), transport=RecordingApi().transport())

    assert said in str(refusal.value)
    assert "apis[orders]" in str(refusal.value)


OLDER_OPENAPI = """\
openapi: 3.0.3
paths:
  /search:
    get:
      parameters: 5
  /orders/{id}:
    get:
      parameters:
        - name: id
          in: path
          required: true
          schema: {type: integer, minimum: 0, exclusiveMinimum: true}
        - {name: note, in: query, required: true, schema: {type: string, nullable: true}}
        - {name: limit, in: query, schema: {type: integer, maximum: 100, exclusiveMaximum: false}}
        - {name: odd, in: query, schema: {type: 5}}
        - {name: far, in: query, schema: {$ref: "https://elsewhere.example.com/rules.json"}}
    post:
      requestBody:
        content:
          application/json:
            schema: {$ref: "#/components/schemas/L10"}
components:
  schemas:
    L0: {type: string}
"""
# Ten layers in which each schema points four times to the next: 4**10 leaves.
GROWING = "".join(
    f"    L{layer}: {{type: object, properties: {{"
    + ", ".join(f'{name}: {{$ref: "#/components/schemas/L{layer - 1}"}}' for name in "abcd")
    + "}}\n"
    for layer in range(1, 11)
)


@pytest.mark.ac("AC-004-1")
def test_ac_004_1_rules_of_an_openapi_file_are_made_usable(tmp_path: Path) -> None:
    (tmp_path / "orders-openapi.yaml").write_text(OLDER_OPENAPI + GROWING, encoding="utf-8")
    api = registered(endpoints=None, openapi="orders-openapi.yaml")
    started = time.monotonic()

    tools = api_tools(api, base_dir=tmp_path, transport=RecordingApi().transport())

    specs = {tool.spec.name: tool.spec for tool in tools}
    read = specs["api.orders.GET /orders/{id}"].parameters
    # Written for OpenAPI 3.0, given in the words of JSON Schema.
    assert read["properties"]["path"]["properties"]["id"] == {
        "type": "integer",
        "exclusiveMinimum": 0,
    }
    query = read["properties"]["query"]
    assert query["properties"]["note"] == {"type": ["string", "null"]}
    assert query["properties"]["limit"] == {"type": "integer", "maximum": 100}
    assert query["required"] == ["note"]
    # Rules that are no rules, or are kept elsewhere, become "anything": the tool stays usable.
    assert query["properties"]["odd"] == {}
    assert query["properties"]["far"] == {}
    reply = Reply(
        Message(
            "assistant",
            "",
            (
                ToolCall(
                    "c",
                    "api.orders.GET /orders/{id}",
                    '{"path": {"id": 7}, "query": {"note": null}}',
                ),
            ),
        ),
        "tool_calls",
    )
    assert check_calls(reply, list(specs.values()))[0].problem is None
    # Rules that multiply at every layer are cut off, not written out to the end.
    made = json.dumps(specs["api.orders.POST /orders/{id}"].parameters)
    assert len(made) < 2_000_000
    assert time.monotonic() - started < 5
    assert "api.orders.GET /search" in specs


@pytest.mark.ac("AC-004-1")
def test_ac_004_1_openapi_file_that_is_too_large_is_refused(tmp_path: Path) -> None:
    (tmp_path / "orders-openapi.yaml").write_text("# " + "x" * 6_000_000, encoding="utf-8")
    api = registered(endpoints=None, openapi="orders-openapi.yaml")

    with pytest.raises(ApiSetupError) as refusal:
        api_tools(api, base_dir=tmp_path, transport=RecordingApi().transport())

    assert "larger than 5 MB" in str(refusal.value)


@pytest.mark.ac("AC-004-1")
@pytest.mark.parametrize("kind", ["bearer", "header", "basic"])
async def test_ac_004_1_answer_keeps_its_ordinary_words(kind: str) -> None:
    # Only the key is hidden: not "Bearer" or "Basic", which an answer may well hold.
    registry = registry_of(registered(auth=AUTH[kind]), RecordingApi())

    assert await result_of(registry, "GET /plans") == {
        "status": 200,
        "body": {"token_type": "Bearer", "plan": "Basic", "note": "Basically fine. mindo may."},
    }


@pytest.mark.ac("AC-004-1")
async def test_ac_004_1_call_says_what_is_calling() -> None:
    fake = RecordingApi()
    registry = registry_of(registered(), fake)

    await registry.call("api.orders.GET /echo", {})
    await registry.call("api.orders.POST /orders", {"body": {}})

    for seen in fake.seen:
        assert seen.headers["user-agent"].startswith("mindo/")
        assert seen.headers["accept"] == "*/*"
        assert seen.headers["host"] == HOST


@pytest.mark.ac("AC-004-2")
async def test_ac_004_2_large_answer_does_not_hold_everything_up() -> None:
    # Sixty thousand rows, about three million characters, with secrets registered.
    registry = Registry(Redactor([KEY, *(f"another-secret-{number:02}" for number in range(10))]))
    for tool in api_tools(registered(), transport=RecordingApi().transport()):
        registry.add(tool)
    started = time.monotonic()

    outcome = await registry.call("api.orders.GET /rows", {})

    assert time.monotonic() - started < 3
    assert outcome.content.startswith('{"status": 200, "body": [{"id": 0, "state": "paid"')
    assert outcome.content.endswith("(cut: the first 20000 characters of a longer text)")


NAMED_LIKE_RULES = """\
openapi: 3.0.3
paths:
  /orders:
    post:
      requestBody:
        content:
          application/json:
            schema:
              type: object
              additionalProperties: false
              properties:
                nullable: {type: boolean}
                exclusiveMinimum: {type: boolean}
                state: {type: string, enum: [open, paid, sent, done], nullable: true}
                items:
                  type: array
                  items: {type: integer, minimum: 1, exclusiveMinimum: true}
"""


@pytest.mark.ac("AC-004-1")
def test_ac_004_1_names_in_an_openapi_file_are_not_taken_for_rules(tmp_path: Path) -> None:
    (tmp_path / "orders-openapi.yaml").write_text(NAMED_LIKE_RULES, encoding="utf-8")
    api = registered(endpoints=None, openapi="orders-openapi.yaml")

    (tool,) = api_tools(api, base_dir=tmp_path, transport=RecordingApi().transport())

    body = tool.spec.parameters["properties"]["body"]
    assert set(body["properties"]) == {"nullable", "exclusiveMinimum", "state", "items"}
    assert body["properties"]["nullable"] == {"type": "boolean"}
    assert body["properties"]["state"] == {
        "type": ["string", "null"],
        "enum": ["open", "paid", "sent", "done"],
    }
    assert body["properties"]["items"]["items"] == {"type": "integer", "exclusiveMinimum": 1}
    given = '{"body": {"nullable": true, "exclusiveMinimum": false, "state": "done", "items": [2]}}'
    reply = Reply(Message("assistant", "", (ToolCall("c", tool.spec.name, given),)), "tool_calls")
    assert check_calls(reply, [tool.spec])[0].problem is None


@pytest.mark.ac("AC-004-1")
def test_ac_004_1_rules_too_many_to_carry_become_anything_not_half_of_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mindo.tools.api._MOST_RULES", 10)
    (tmp_path / "orders-openapi.yaml").write_text(NAMED_LIKE_RULES, encoding="utf-8")
    api = registered(endpoints=None, openapi="orders-openapi.yaml")

    (tool,) = api_tools(api, base_dir=tmp_path, transport=RecordingApi().transport())

    # Cut off in the middle, the list of states would have held things that are no state.
    assert tool.spec.parameters["properties"]["body"] == {}


GIVEN_BY_POINTER = """\
openapi: 3.0.3
paths:
  /orders:
    post:
      parameters:
        - $ref: '#/components/parameters/State'
      requestBody:
        $ref: '#/components/requestBodies/Order'
components:
  parameters:
    State:
      name: state
      in: query
      required: true
      schema: {type: string, enum: [open, paid, sent, done]}
  requestBodies:
    Order:
      required: true
      content:
        application/json:
          schema:
            type: object
            properties:
              state: {type: string, enum: [open, paid, sent, done]}
              count: {type: integer, minimum: 1}
"""
STATE = {"type": "string", "enum": ["open", "paid", "sent", "done"]}
ORDER = {
    "type": "object",
    "properties": {"state": STATE, "count": {"type": "integer", "minimum": 1}},
}


@pytest.mark.ac("AC-004-1")
def test_ac_004_1_parameter_and_body_given_by_a_pointer_are_read(tmp_path: Path) -> None:
    (tmp_path / "orders-openapi.yaml").write_text(GIVEN_BY_POINTER, encoding="utf-8")
    api = registered(endpoints=None, openapi="orders-openapi.yaml")

    (tool,) = api_tools(api, base_dir=tmp_path, transport=RecordingApi().transport())

    assert tool.spec.parameters == {
        "type": "object",
        "properties": {
            "query": {"type": "object", "properties": {"state": STATE}, "required": ["state"]},
            "body": ORDER,
        },
        "required": ["body"],
        "additionalProperties": False,
    }


@pytest.mark.ac("AC-004-1")
@pytest.mark.parametrize("most", range(1, 40))
def test_ac_004_1_rules_are_carried_whole_or_not_at_all_wherever_the_limit_falls(
    most: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mindo.tools.api._MOST_RULES", most)
    (tmp_path / "orders-openapi.yaml").write_text(GIVEN_BY_POINTER, encoding="utf-8")
    api = registered(endpoints=None, openapi="orders-openapi.yaml")

    (tool,) = api_tools(api, base_dir=tmp_path, transport=RecordingApi().transport())

    # Never some of them: a list of states cut off in the middle would refuse "done".
    properties = tool.spec.parameters["properties"]
    assert properties["query"]["properties"]["state"] in ({}, STATE)
    assert properties["query"]["required"] == ["state"]
    assert properties["body"] in ({}, ORDER)
    assert tool.spec.parameters["required"] == ["body"]


POINTERS_THAT_LEAD_NOWHERE = """\
openapi: 3.0.3
paths:
  /orders:
    post:
      parameters:
        - $ref: '#/components/parameters/A'
        - $ref: 'https://elsewhere.example.com/parameters.yaml#/State'
        - $ref: '#/components/parameters/Missing'
      requestBody:
        $ref: '#/components/requestBodies/Itself'
components:
  parameters:
    A: {$ref: '#/components/parameters/B'}
    B: {$ref: '#/components/parameters/A'}
  requestBodies:
    Itself: {$ref: '#/components/requestBodies/Itself'}
"""


@pytest.mark.ac("AC-004-1")
def test_ac_004_1_pointer_that_leads_nowhere_leaves_the_tool_usable(tmp_path: Path) -> None:
    (tmp_path / "orders-openapi.yaml").write_text(POINTERS_THAT_LEAD_NOWHERE, encoding="utf-8")
    api = registered(endpoints=None, openapi="orders-openapi.yaml")

    (tool,) = api_tools(api, base_dir=tmp_path, transport=RecordingApi().transport())

    assert tool.spec.parameters == {
        "type": "object",
        "properties": {"query": {"type": "object"}, "body": {}},
        "additionalProperties": False,
    }


RULES_IN_A_LIST = """\
openapi: 3.0.3
paths:
  /orders:
    post:
      requestBody:
        content:
          application/json:
            schema:
              allOf:
                - type: object
                  properties:
                    count: {type: integer, minimum: 1, exclusiveMinimum: true, nullable: true}
                  additionalProperties: {type: string, nullable: true}
"""


@pytest.mark.ac("AC-004-1")
def test_ac_004_1_rules_inside_a_list_of_rules_are_made_usable_too(tmp_path: Path) -> None:
    (tmp_path / "orders-openapi.yaml").write_text(RULES_IN_A_LIST, encoding="utf-8")
    api = registered(endpoints=None, openapi="orders-openapi.yaml")

    (tool,) = api_tools(api, base_dir=tmp_path, transport=RecordingApi().transport())

    def problem_of(count: str) -> str | None:
        call = ToolCall("c", tool.spec.name, '{"body": {"count": ' + count + "}}")
        reply = Reply(Message("assistant", "", (call,)), "tool_calls")
        return check_calls(reply, [tool.spec])[0].problem

    rules = tool.spec.parameters["properties"]["body"]["allOf"][0]
    assert rules["properties"]["count"] == {"type": ["integer", "null"], "exclusiveMinimum": 1}
    assert rules["additionalProperties"] == {"type": ["string", "null"]}
    assert problem_of("2") is None
    assert problem_of("null") is None
    assert problem_of("1") is not None
    assert problem_of('2, "note": null') is None
    assert problem_of('2, "note": 7') is not None


TURNED_AROUND = """\
openapi: 3.0.3
paths:
  /one-of:
    post:
      requestBody:
        content:
          application/json:
            schema:
              oneOf:
                - $ref: 'other.yaml#/components/schemas/Card'
                - $ref: 'other.yaml#/components/schemas/Transfer'
  /not:
    post:
      requestBody:
        content:
          application/json:
            schema:
              type: object
              not: {$ref: '#/components/schemas/Missing'}
  /if:
    post:
      requestBody:
        content:
          application/json:
            schema:
              type: object
              if: {$ref: '#/components/schemas/Missing'}
              then: {required: [never]}
  /any-of:
    post:
      requestBody:
        content:
          application/json:
            schema:
              type: object
              properties:
                count: {type: integer}
                far: {$ref: 'other.yaml#/components/schemas/Card'}
                not: {$ref: 'other.yaml#/components/schemas/Card'}
  /at-most:
    post:
      requestBody:
        content:
          application/json:
            schema:
              type: object
              properties:
                rows:
                  type: array
                  contains: {$ref: 'other.yaml#/components/schemas/Card'}
                  maxContains: 1
"""


@pytest.mark.ac("AC-004-1")
def test_ac_004_1_pointer_that_cannot_be_followed_never_turns_rules_around(
    tmp_path: Path,
) -> None:
    (tmp_path / "orders-openapi.yaml").write_text(TURNED_AROUND, encoding="utf-8")
    api = registered(endpoints=None, openapi="orders-openapi.yaml")

    tools = api_tools(api, base_dir=tmp_path, transport=RecordingApi().transport())

    # "Anything" in place of what could not be read is harmless where it adds to what is
    # accepted. Under "exactly one of", "not" and "if" it would refuse every call.
    bodies = {tool.spec.name: tool.spec.parameters["properties"]["body"] for tool in tools}
    assert bodies["api.orders.POST /one-of"] == {}
    assert bodies["api.orders.POST /not"] == {}
    assert bodies["api.orders.POST /if"] == {}
    assert bodies["api.orders.POST /any-of"] == {
        "type": "object",
        "properties": {"count": {"type": "integer"}, "far": {}, "not": {}},
    }
    assert bodies["api.orders.POST /at-most"] == {}
    for tool in tools:
        call = ToolCall("c", tool.spec.name, '{"body": {"count": 1, "rows": [1, 2, 3]}}')
        reply = Reply(Message("assistant", "", (call,)), "tool_calls")
        assert check_calls(reply, [tool.spec])[0].problem is None, tool.spec.name


def masked_page(written: str) -> str:
    return f"<html><body><p>bad credentials: {written}</p></body></html>"


def masked_xml(written: str) -> str:
    return f"<error><detail>bad credentials: {written}</detail></error>"


# How an API may repeat what it was sent: the kind of answer, the answer for a secret,
# and what of it reaches the LLM.
REPEATED: dict[str, tuple[str, Callable[[str], str], Callable[[str], Any]]] = {
    "a page": (
        "text/html; charset=utf-8",
        lambda secret: masked_page(html.escape(secret)),
        lambda secret: masked_page("***"),
    ),
    "xml": (
        "application/xml",
        lambda secret: masked_xml(xml_escape(secret)),
        lambda secret: masked_xml("***"),
    ),
    "a field that holds a page": (
        "application/json",
        lambda secret: json.dumps({"error": "denied", "page": f"<p>{html.escape(secret)}</p>"}),
        lambda secret: {"error": "denied", "page": "<p>***</p>"},
    ),
    "a field that holds json": (
        "application/json",
        lambda secret: json.dumps({"error": "denied", "sent": json.dumps({"password": secret})}),
        lambda secret: {"error": "denied", "sent": '{"password": "***"}'},
    ),
    "a field": (
        "application/json",
        lambda secret: json.dumps({"error": "denied", "password": secret}),
        lambda secret: {"error": "denied", "password": "***"},
    ),
    "text": (
        "text/plain; charset=utf-8",
        lambda secret: f"bad credentials: {secret}",
        lambda secret: "bad credentials: ***",
    ),
    "text, as Python shows it": (
        "text/plain; charset=utf-8",
        lambda secret: f"bad credentials: {secret!r}",
        lambda secret: f"bad credentials: {repr(secret)[0]}***{repr(secret)[-1]}",
    ),
}
PASSWORDS = [
    KEY,
    'Zq9"Kx7\\Lm2Pw4-vT8',
    'p@ss/w+rd "1"=\\x&<y>\'z~%41 é키😀\t!',
    "CORP\\svc-mindo:Winter2026",
    "Tr&de\\Mark-2026x",
    'Lm2<Pw4"vT8-Kx7q',
]


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("known_to", ["the tool alone", "the registry alone"])
@pytest.mark.parametrize("repeated", REPEATED)
async def test_ac_014_1_secret_that_an_api_repeats_is_hidden_however_it_wrote_it(
    repeated: str, known_to: str
) -> None:
    # A password with a quote or a backslash, repeated in a page: escaped once by the API
    # and once more when the answer is written out for the LLM.
    kind, answer, reaches_the_llm = REPEATED[repeated]
    for secret in PASSWORDS:
        fake = RecordingApi(page=answer(secret).encode(), page_kind=kind)
        if known_to == "the tool alone":
            auth = {"type": "basic", "username": "mindo", "password": "${ORDERS_KEY}"}
            registry = Registry(Redactor([]))
        else:
            auth = {"type": "none"}
            registry = Registry(Redactor([secret]))
        api = Api.model_validate(
            {
                "name": "orders",
                "base_url": f"https://{HOST}",
                "auth": auth,
                "endpoints": [{"method": "GET", "path": "/page"}],
                "default_class": "read",
            },
            context={"env": {"ORDERS_KEY": secret}},
        )
        for tool in api_tools(api, transport=fake.transport()):
            registry.add(tool)

        outcome = await registry.call("api.orders.GET /page", {})

        assert outcome.status == "done"
        assert json.loads(outcome.content) == {"status": 401, "body": reaches_the_llm(secret)}


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("kind", ["bearer", "header", "basic"])
async def test_ac_014_1_key_is_hidden_in_a_long_answer_by_the_tool_that_carries_it(
    kind: str,
) -> None:
    # The registry knows no secret here. What the tool carries, it brings a redactor for.
    page = f"sent with {ARRIVES[kind][1]} " + "and so on " * 40_000
    fake = RecordingApi(page=page.encode(), page_kind="text/plain")
    registry = Registry(Redactor([]))
    for tool in api_tools(registered(auth=AUTH[kind]), transport=fake.transport()):
        registry.add(tool)

    outcome = await registry.call("api.orders.GET /page", {})

    assert outcome.content.startswith('{"status": 401, "body": "sent with *** and so on and')
    assert outcome.content.endswith("(cut: the first 20000 characters of a longer text)")
    assert not any(part in outcome.content for part in ARRIVES[kind][1].split()[-1:])


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("kind", ["bearer", "header", "basic"])
async def test_ac_014_1_key_is_hidden_where_it_stands_without_the_word_before_it(
    kind: str,
) -> None:
    carried = ARRIVES[kind][1].split()[-1]
    fake = RecordingApi(page=f"the key {carried} is not valid".encode(), page_kind="text/plain")
    registry = Registry(Redactor([]))
    for tool in api_tools(registered(auth=AUTH[kind]), transport=fake.transport()):
        registry.add(tool)

    outcome = await registry.call("api.orders.GET /page", {})

    assert json.loads(outcome.content) == {"status": 401, "body": "the key *** is not valid"}


@pytest.mark.ac("AC-014-1")
@pytest.mark.parametrize("scheme", ["Token", "ApiKey", "Bearer"])
async def test_ac_014_1_key_in_a_header_of_its_own_is_hidden_without_its_scheme(
    scheme: str,
) -> None:
    # "Authorization: Token 9944..." has to be registered as one secret, scheme and all.
    api = Api.model_validate(
        {
            "name": "orders",
            "base_url": f"https://{HOST}",
            "auth": {"type": "header", "header": "Authorization", "value": "${ORDERS_KEY}"},
            "endpoints": [{"method": "GET", "path": "/page"}],
            "default_class": "read",
        },
        context={"env": {"ORDERS_KEY": f"{scheme} {KEY}"}},
    )
    fake = RecordingApi(page=f"Invalid key {KEY}.".encode(), page_kind="text/plain")
    registry = Registry(Redactor([]))
    for tool in api_tools(api, transport=fake.transport()):
        registry.add(tool)

    outcome = await registry.call("api.orders.GET /page", {})

    assert fake.seen[0].headers["authorization"] == f"{scheme} {KEY}"
    assert json.loads(outcome.content)["body"] == "Invalid key ***."


@pytest.mark.ac("AC-004-1")
async def test_ac_004_1_key_of_several_words_is_hidden_whole_and_not_word_by_word() -> None:
    env = {"ORDERS_KEY": "Zq9Kx7Lm2Pw4 orders"}
    auth = {"type": "header", "header": "X-Api-Key", "value": "${ORDERS_KEY}"}
    api = Api.model_validate(
        {
            "name": "orders",
            "base_url": f"https://{HOST}",
            "auth": auth,
            "endpoints": [{"method": "GET", "path": "/page"}],
            "default_class": "read",
        },
        context={"env": env},
    )
    page = "no orders for the key Zq9Kx7Lm2Pw4 orders"
    registry = Registry(Redactor([]))
    for tool in api_tools(api, transport=RecordingApi(page=page.encode()).transport()):
        registry.add(tool)

    outcome = await registry.call("api.orders.GET /page", {})

    assert json.loads(outcome.content)["body"] == "no orders for the key ***"

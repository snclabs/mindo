"""Registered APIs as tools: one tool for each endpoint.

The key of an API is added here, when a call is made. It is in nothing the LLM is told
and nothing it can ask for, and it is not sent to any address but the registered one.
"""

import asyncio
import base64
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, unquote_to_bytes, urlsplit

import httpx
import yaml
from jsonschema.validators import validator_for

from mindo import __version__
from mindo.config.model import Api, ApiAuth
from mindo.llm.base import ToolSpec
from mindo.redact import Redactor
from mindo.tools.base import MaybeDone, Tool, Unsuccessful
from mindo.tools.policy import registered_class

_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
_WITH_BODY = ("POST", "PUT", "PATCH")
_REDIRECTS = (301, 302, 303, 307, 308)
_VARIABLE = re.compile(r"\{([^{}/]+)\}")
_CHARSET = re.compile(r"charset\s*=\s*\"?([\w.:-]+)", re.IGNORECASE)
# An escape that some older servers undo besides the usual one: "%u002f" for "/".
_OLD_ESCAPE = re.compile("%[uU]([0-9a-fA-F]{4})")
# Under these words of a schema, "anything" in place of rules makes the whole refuse.
_TURNS_AROUND = ("not", "oneOf", "if")
_PORTS = {"http": 80, "https": 443}
_CONNECT_SECONDS = 10.0
_SECONDS = 60.0
_MOST_BYTES = 16 * 1024 * 1024
_MOST_REDIRECTS = 5
_MOST_FILE_BYTES = 5 * 1024 * 1024
_DEEPEST_REFERENCE = 30
_MOST_RULES = 20_000
_ANY_TEXT = {"type": ["string", "integer"]}
_BOUNDS = (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum"))
# The words of a schema under which more rules stand: one schema, schemas by name, or a
# list of schemas.
_RULES = ("items", "additionalProperties", "not", "if", "then", "else", "contains", "propertyNames")
_RULES_BY_NAME = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
_RULES_IN_A_LIST = ("allOf", "anyOf", "oneOf", "prefixItems")
# Sent with every call. Some APIs refuse a call that does not say what is calling.
_ALWAYS = {"User-Agent": f"mindo/{__version__}", "Accept": "*/*"}


class ApiSetupError(Exception):
    """An API cannot be offered as tools as it is registered; says what is wrong."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class _TooLong(Exception):
    """The API sent more than an answer can reasonably be."""


@dataclass(frozen=True)
class _Endpoint:
    method: str
    path: str
    description: str
    parameters: Mapping[str, Any]

    @property
    def key(self) -> str:
        """The endpoint as the operator writes it to give it a class."""
        return f"{self.method} {self.path}"


def _parameters(
    path: Mapping[str, Any], query: Mapping[str, Any], body: Any, body_required: bool
) -> dict[str, Any]:
    """The arguments of an endpoint's tool: what goes in its path, its query and its body."""
    properties: dict[str, Any] = {}
    required: list[str] = []
    if path:
        properties["path"] = {
            "type": "object",
            "properties": dict(path),
            "required": list(path),
            "additionalProperties": False,
        }
        required.append("path")
    properties["query"] = dict(query)
    if body is not None:
        properties["body"] = body
        if body_required:
            required.append("body")
    rules: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        rules["required"] = required
    rules["additionalProperties"] = False
    return rules


def _listed(api: Api) -> list[_Endpoint]:
    """The endpoints written in the configuration."""
    return [
        _Endpoint(
            entry.method,
            entry.path,
            entry.description or f"{entry.method} {entry.path}",
            _parameters(
                {name: _ANY_TEXT for name in _VARIABLE.findall(entry.path)},
                {"type": "object"},
                {} if entry.method in _WITH_BODY else None,
                False,
            ),
        )
        for entry in api.endpoints or ()
    ]


def _resolved(
    schema: Any,
    document: Any,
    left: list[int],
    depth: int = 0,
    inside: tuple[str, ...] = (),
    turned: bool = False,
    names: bool = False,
) -> Any:
    """The schema with what it points to written in its place.

    A tool's rules have to stand on their own. A pointer out of the file, or to a schema
    that holds itself, becomes a schema that accepts anything. So does what is left once
    the rules have grown past a limit: pointers that each lead to several more multiply.

    Where "anything" would not add to what is accepted but turn the rules around (under
    "not", "exactly one of" and "if"), there are no rules left to give: left[0] is put
    below zero, which the caller takes for "none of these rules". names says that the
    keys here are names of properties, whatever they are called, and no words of a schema.
    """
    left[0] -= 1
    if left[0] < 0:
        return {}
    if isinstance(schema, list):
        return [_resolved(item, document, left, depth + 1, inside, turned) for item in schema]
    if not isinstance(schema, dict):
        return schema
    pointer = schema.get("$ref")
    if not isinstance(pointer, str):
        turns: tuple[str, ...] = () if names else _TURNS_AROUND
        if "maxContains" in schema and not names:
            turns += ("contains",)  # "at most so many of these"
        return {
            key: _resolved(
                value,
                document,
                left,
                depth + 1,
                inside,
                turned or key in turns,
                key in _RULES_BY_NAME and not names,
            )
            for key, value in schema.items()
        }
    target = None
    if pointer.startswith("#/") and pointer not in inside and depth <= _DEEPEST_REFERENCE:
        target = _at(pointer, document)
    if target is None:
        if turned:
            left[0] = -1
        return {}
    return _resolved(target, document, left, depth + 1, (*inside, pointer), turned)


def _at(pointer: str, document: Any) -> Any:
    """What a pointer into the file points to; None when nothing is there."""
    target = document
    for step in pointer[2:].split("/"):
        step = step.replace("~1", "/").replace("~0", "~")
        target = target.get(step) if isinstance(target, dict) else None
    return target


def _itself(described: Any, document: Any) -> Any:
    """A parameter or a body where a pointer may stand for it; None when it is not there.

    Only the pointer is followed. The rules inside are left to _rules(), which takes all
    of them or none: followed here as well, they could be cut off part of the way
    without anyone noticing.
    """
    followed: set[str] = set()
    while isinstance(described, dict) and isinstance(described.get("$ref"), str):
        pointer = described["$ref"]
        if not pointer.startswith("#/") or pointer in followed:
            return None
        followed.add(pointer)
        described = _at(pointer, document)
    return described


def _as_json_schema(rules: Any) -> Any:
    """Rules written for OpenAPI 3.0, in the words of JSON Schema.

    Only where rules stand: the names of properties and the values of an enum are what
    they are, whatever they are called.
    """
    if not isinstance(rules, dict):
        return rules
    written = dict(rules)
    for key, value in rules.items():
        if key in _RULES_BY_NAME and isinstance(value, dict):
            written[key] = {name: _as_json_schema(inner) for name, inner in value.items()}
        elif key in _RULES_IN_A_LIST and isinstance(value, list):
            written[key] = [_as_json_schema(inner) for inner in value]
        elif key in _RULES:
            written[key] = _as_json_schema(value)
    for exclusive, bound in _BOUNDS:
        # 3.0 says "exclusive: true" beside the bound; JSON Schema gives the bound itself.
        if isinstance(written.get(exclusive), bool):
            if written.pop(exclusive) and isinstance(written.get(bound), int | float):
                written[exclusive] = written.pop(bound)
    if written.pop("nullable", None) is True and isinstance(written.get("type"), str):
        written["type"] = [written["type"], "null"]
    return written


def _rules(schema: Any, document: Any) -> Any:
    """Rules of an OpenAPI file as a tool can carry them; anything goes where they cannot
    be applied (the API checks what it is sent in any case)."""
    left = [_MOST_RULES]
    rules = _as_json_schema(_resolved(schema, document, left))
    if not isinstance(rules, dict) or left[0] < 0:
        return {}  # rules cut off part of the way would not be the rules any more
    try:
        validator_for(rules).check_schema(rules)
    except Exception:
        return {}
    return rules


def _operation(
    method: str, path: str, shared: Any, operation: dict[str, Any], document: Any
) -> _Endpoint:
    in_path: dict[str, Any] = {name: _ANY_TEXT for name in _VARIABLE.findall(path)}
    in_query: dict[str, Any] = {}
    needed: list[str] = []
    own = operation.get("parameters")
    declared = [
        *(shared if isinstance(shared, list) else []),
        *(own if isinstance(own, list) else []),
    ]
    for parameter in declared:
        parameter = _itself(parameter, document)
        if not isinstance(parameter, dict) or not isinstance(parameter.get("name"), str):
            continue
        rules = _rules(parameter.get("schema"), document)
        if parameter.get("in") == "path" and parameter["name"] in in_path:
            in_path[parameter["name"]] = rules or _ANY_TEXT
        elif parameter.get("in") == "query":
            in_query[parameter["name"]] = rules
            if parameter.get("required") is True:
                needed.append(parameter["name"])
    query: dict[str, Any] = {"type": "object"}
    if in_query:
        query["properties"] = in_query
    if needed:
        query["required"] = needed
    asked = _itself(operation.get("requestBody"), document)
    content = asked.get("content") if isinstance(asked, dict) else None
    as_json = content.get("application/json") if isinstance(content, dict) else None
    body = None
    if method in _WITH_BODY:
        body = _rules(as_json.get("schema"), document) if isinstance(as_json, dict) else {}
    told = operation.get("summary") or operation.get("description") or operation.get("operationId")
    return _Endpoint(
        method,
        path,
        told if isinstance(told, str) and told else f"{method} {path}",
        _parameters(
            in_path, query, body, isinstance(asked, dict) and asked.get("required") is True
        ),
    )


def _described(api: Api, base_dir: Path | None) -> list[_Endpoint]:
    """The endpoints described in the API's OpenAPI file."""
    where = (base_dir or Path.cwd()) / (api.openapi or "")
    place = f"apis[{api.name}]: the openapi file {api.openapi}"
    try:
        with where.open("rb") as file:
            raw = file.read(_MOST_FILE_BYTES + 1)
        if len(raw) > _MOST_FILE_BYTES:
            raise ApiSetupError([f"{place} is larger than {_MOST_FILE_BYTES // 2**20} MB"])
        document = yaml.safe_load(raw)
        paths = document.get("paths") if isinstance(document, dict) else None
        endpoints = [
            _operation(method, path, item.get("parameters"), item[method.lower()], document)
            for path, item in (paths.items() if isinstance(paths, dict) else ())
            if isinstance(path, str) and isinstance(item, dict)
            for method in _METHODS
            if isinstance(item.get(method.lower()), dict)
        ]
    except ApiSetupError:
        raise
    except Exception as error:
        # Whatever the file holds, the answer is that it cannot be used, and why not more.
        raise ApiSetupError([f"{place} cannot be read ({type(error).__name__})"]) from None
    if not endpoints:
        raise ApiSetupError([f"{place} describes no endpoint that can be used"])
    return endpoints


def _key(auth: ApiAuth) -> tuple[dict[str, str], list[str]]:
    """The headers that carry the key of the API, and the key in each form it is carried
    in. The key and nothing else: not the word "Bearer" or "Basic" on its own, and not one
    word of a key that is several."""
    if auth.type == "bearer" and auth.token is not None:
        token = auth.token.reveal().strip()
        return {"Authorization": f"Bearer {token}"}, [f"Bearer {token}", token]
    if auth.type == "header" and auth.header and auth.value is not None:
        value = auth.value.reveal().strip()
        return {auth.header: value}, [value]
    if auth.type == "basic" and auth.password is not None:
        password = auth.password.reveal()
        packed = base64.b64encode(f"{auth.username or ''}:{password}".encode()).decode("ascii")
        return {"Authorization": f"Basic {packed}"}, [f"Basic {packed}", packed, password]
    return {}, []


def _read_loosely(raw: bytes) -> str:
    """The bytes as a careless decoder reads them: one that takes a character written in
    more bytes than it needs, such as "%C0%AF" for "/"."""
    read: list[str] = []
    at = 0
    while at < len(raw):
        lead = raw[at]
        more = 1 if 0xC0 <= lead < 0xE0 else 2 if 0xE0 <= lead < 0xF0 else 3 if lead >= 0xF0 else 0
        tail = raw[at + 1 : at + 1 + more]
        code = lead & (0x3F >> more) if more else lead
        if lead >= 0xF8 or len(tail) != more or any(not 0x80 <= byte < 0xC0 for byte in tail):
            code, tail = (lead if lead < 0x80 else 0xFFFD), b""
        for byte in tail:
            code = (code << 6) | (byte & 0x3F)
        read.append(chr(code) if code < 0x110000 else chr(0xFFFD))
        at += 1 + len(tail)
    return "".join(read)


# Bytes that are no text once an escape is undone: one server puts a mark there, another
# leaves them out, a third makes of them what it can.
_WAYS_TO_READ = (
    lambda raw: raw.decode("utf-8", "replace"),
    lambda raw: raw.decode("utf-8", "ignore"),
    _read_loosely,
)


def _unfit(reading: str) -> bool:
    """Whether a value, read this way, is more or less than one part of a path."""
    apart = any(c in "/\\" or unicodedata.category(c) in ("Cc", "Cs") for c in reading)
    return apart or reading.split(";")[0] in ("", ".", "..")


def _one_part(value: Any) -> str | None:
    """The value written as one part of a path; None when it cannot be one.

    A value with "/" or a backslash is refused, not escaped: a server that undoes the
    escape before it looks for the endpoint would take the call to another endpoint, one
    that may be registered as forbidden. So is one that a server could read as "." or
    "..", and one with characters that end a line. The value is judged as it is and as a
    lenient server may read it: escapes in it undone, characters that only look
    different taken for the usual ones.
    """
    if isinstance(value, bool) or not isinstance(value, str | int):
        return None
    text = str(value)
    if _unfit(text):
        return None
    for read in _WAYS_TO_READ:
        reading = text
        for _ in range(2):
            reading = _OLD_ESCAPE.sub(lambda found: chr(int(found.group(1), 16)), reading)
            if _unfit(reading):
                return None
            reading = unicodedata.normalize("NFKC", read(unquote_to_bytes(reading)))
            if _unfit(reading):
                return None
    return quote(text, safe="")


def _pairs(query: Any) -> list[tuple[str, str]]:
    """The query as names and values; a list gives its name several times."""
    pairs: list[tuple[str, str]] = []
    for name, value in query.items() if isinstance(query, Mapping) else ():
        for item in value if isinstance(value, list) else [value]:
            if item is None:
                continue
            if isinstance(item, bool):
                item = "true" if item else "false"
            pairs.append((str(name), item if isinstance(item, str) else json.dumps(item)))
    return pairs


def _answer(status: int, headers: httpx.Headers, raw: bytes) -> dict[str, Any]:
    """What the API answered. It is not shortened here: see Registry.call."""
    if not raw:
        return {"status": status, "body": ""}
    kind = headers.get("content-type", "")
    named = _CHARSET.search(kind)
    for charset in ([named.group(1)] if named else []) + ["utf-8"]:
        try:
            text = raw.decode(charset)
        except LookupError, ValueError:
            continue
        try:
            return {"status": status, "body": json.loads(text)}
        except ValueError, RecursionError:
            return {"status": status, "body": text}
    said = kind.split(";")[0].strip() or "an unknown kind"
    return {"status": status, "body": f"({len(raw)} bytes of {said})"}


def _judged(status: int, answer: dict[str, Any], sent_on: bool) -> dict[str, Any]:
    """The answer, marked with whether the call got done what it was for. That nothing was
    done is only certain when the call itself was turned down: not when it was taken, and
    what was turned down is the look at what came of it."""
    if 200 <= status < 300:
        return answer
    turned_down = 400 <= status < 500 and status != httpx.codes.REQUEST_TIMEOUT
    return Unsuccessful(answer) if turned_down and not sent_on else MaybeDone(answer)


def _said(error: Exception) -> str:
    """An error in a sentence: its kind, and what it says if it says anything."""
    words = str(error).strip().rstrip(".")
    return f"{type(error).__name__}: {words}." if words else f"{type(error).__name__}."


class _Caller:
    """Makes the calls of one API."""

    def __init__(self, api: Api, transport: httpx.AsyncBaseTransport | None) -> None:
        base = urlsplit(api.base_url)
        self._base = httpx.URL(api.base_url)
        self._origin = (
            base.scheme,
            (base.hostname or "").lower(),
            base.port or _PORTS[base.scheme],
        )
        self._prefix = base.path.rstrip("/")
        self._key, carried = _key(api.auth)
        # The key is hidden in whatever comes back, also where the redactor of the registry
        # would not know it: a short password inside a Basic header.
        self.own = Redactor(carried)
        self._http = httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(_SECONDS, connect=_CONNECT_SECONDS)
        )

    def _same_origin(self, url: httpx.URL) -> bool:
        port = url.port or _PORTS.get(url.scheme, 0)
        return (url.scheme, url.host.lower(), port) == self._origin

    def _registered(self, url: httpx.URL) -> bool:
        """Whether the address is the registered one, down to its path."""
        if not self._same_origin(url):
            return False
        if not self._prefix:
            return True
        # The path as a lenient server may read it: escapes undone, a backslash for a
        # slash, and what follows ";" in a part left out. Read so, it must not climb out.
        raw = url.raw_path.split(b"?")[0].decode("ascii", "replace")
        path = unquote(unquote(raw)).replace("\\", "/")
        if any(part.split(";")[0] in (".", "..") for part in path.split("/")):
            return False
        prefix = unquote(self._prefix)
        return path == prefix or path.startswith(prefix + "/")

    async def _exchange(self, request: httpx.Request) -> tuple[int, httpx.Headers, bytes]:
        response = await self._http.send(request, stream=True)
        try:
            received: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > _MOST_BYTES:
                    raise _TooLong
                received.append(chunk)
            return response.status_code, response.headers, b"".join(received)
        finally:
            await response.aclose()

    async def _follow(self, method: str, url: httpx.URL, content: bytes | None) -> dict[str, Any]:
        inside = True
        sent_on = False  # whether what was to be changed was taken, and only a look is left
        for _ in range(_MOST_REDIRECTS + 1):
            # Once a redirect has led out of the registered address, the key stays off:
            # whoever is out there could send the call back in to a path of their choosing.
            inside = inside and self._registered(url)
            headers = dict(self._key) if inside else {}
            if content is not None:
                headers["Content-Type"] = "application/json"
            # Built here and not by the client, which would add the cookies it has kept:
            # a cookie from one answer is not carried to another call or another address.
            request = httpx.Request(method, url, headers={**_ALWAYS, **headers}, content=content)
            status, answered, raw = await self._exchange(request)
            location = answered.get("location")
            if status not in _REDIRECTS or not location:
                return _judged(status, _answer(status, answered, raw), sent_on)
            url = url.join(location)
            if url.scheme not in _PORTS or not url.host:
                # A file, or anything else that is not a web address, is not gone to.
                detail = "redirected to what is not a web address."
                return MaybeDone({"error": "redirects", "detail": detail})
            if not self._same_origin(url):
                # Whoever answers for the API could have mindo read what only mindo can
                # reach, an address of the network it runs in, and get it to the LLM.
                detail = "redirected to another host, port or scheme. That was not followed."
                return MaybeDone({"status": status, "redirected_to": str(url), "detail": detail})
            # These two have the same call made there, as it was not taken here. Any other
            # may come when what was asked for is done.
            sent_on = sent_on or status not in (307, 308)
            # As a browser does: after "see other", and after a POST that was moved, look.
            if status == 303 or (status in (301, 302) and method == "POST"):
                method, content = ("HEAD" if method == "HEAD" else "GET"), None
        detail = f"redirected more than {_MOST_REDIRECTS} times."
        return MaybeDone({"error": "redirects", "detail": detail})

    async def call(self, endpoint: _Endpoint, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Call the endpoint. Whatever comes of it is given back, not raised.

        As it came: the key is hidden in it by the registry, which has self.own for that.
        """
        given = arguments.get("path")
        parts: dict[str, str] = {}
        for name in _VARIABLE.findall(endpoint.path):
            part = _one_part(given.get(name) if isinstance(given, Mapping) else None)
            if part is None:
                return Unsuccessful(
                    {
                        "error": "arguments",
                        "detail": f"path.{name} must be text or a whole number that is one part"
                        ' of a path: not empty, not "." or "..", and without "/" or a backslash',
                    }
                )
            parts[name] = part
        try:
            path = self._prefix + _VARIABLE.sub(lambda found: parts[found.group(1)], endpoint.path)
            url = self._base.copy_with(raw_path=path.encode("ascii"))
            pairs = _pairs(arguments.get("query"))
            if pairs:
                url = url.copy_merge_params(tuple(pairs))
            content = None
            if endpoint.method in _WITH_BODY and "body" in arguments:
                body = json.dumps(arguments["body"], separators=(",", ":"), ensure_ascii=False)
                content = body.encode("utf-8", "surrogatepass")
        except Exception as error:
            detail = f"the call cannot be put together ({type(error).__name__})"
            return Unsuccessful({"error": "arguments", "detail": detail})
        changes = endpoint.method not in ("GET", "HEAD")
        unsure = " The call may have been carried out all the same." if changes else ""
        result: dict[str, Any]
        try:
            async with asyncio.timeout(_SECONDS):
                result = await self._follow(endpoint.method, url, content)
        except (TimeoutError, httpx.TimeoutException) as error:
            result = MaybeDone({"error": "timeout", "detail": _said(error)})
        except _TooLong:
            detail = "the answer is longer than can be read."
            result = MaybeDone({"error": "too_long", "detail": detail})
        except Exception as error:
            result = MaybeDone({"error": "network", "detail": _said(error)})
        if "error" in result:
            result["detail"] += unsure
        return result


async def api_trouble(
    api: Api, transport: httpx.AsyncBaseTransport | None = None
) -> tuple[bool, str] | None:
    """What is amiss with the API, as far as that can be told without calling any of its
    endpoints: whether its address answers, and does not turn the key away. Gives whether it
    cannot be used, and why; None when all is well."""
    try:
        caller = _Caller(api, transport)
        async with asyncio.timeout(_SECONDS):
            status, _, _ = await caller._exchange(
                httpx.Request("GET", api.base_url, headers={**_ALWAYS, **caller._key})
            )
    except _TooLong:
        return None  # it does answer
    except Exception as error:
        return True, _said(error) if str(error) else f"no answer ({type(error).__name__})"
    if status == 401:
        keyed = api.auth.type != "none"
        return True, "HTTP 401: " + ("the key is refused" if keyed else "it asks for a key")
    if status == 403:
        # That may be meant for this address alone, at which there is nothing.
        return False, "HTTP 403 at its base address: see whether the key has the rights it needs"
    return (True, f"HTTP {status}") if status >= 500 else None


def api_tools(
    api: Api,
    *,
    base_dir: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[Tool]:
    """The tools of one registered API: "api.<name>.<METHOD> <path>" for each endpoint.

    base_dir is where the path of its OpenAPI file starts from. Raises ApiSetupError when
    the API cannot be offered as it is registered.
    """
    endpoints = _described(api, base_dir) if api.openapi is not None else _listed(api)
    keys = [endpoint.key for endpoint in endpoints]
    problems = [
        f'apis[{api.name}]: "{key}" is there more than once'
        for key in set(keys)
        if keys.count(key) > 1
    ]
    problems += [
        f'apis[{api.name}]: the path of "{endpoint.key}" does not start with "/"'
        for endpoint in endpoints
        if not endpoint.path.startswith("/")
    ]
    # A class written for an endpoint that is not there would leave the endpoint that was
    # meant with the class of the whole API.
    problems += [
        f'apis[{api.name}].operations: "{key}" is not an endpoint of this API'
        for key in api.operations
        if key not in keys
    ]
    if problems:
        raise ApiSetupError(sorted(problems))
    try:
        caller = _Caller(api, transport)
    except Exception as error:
        # An address with a port that is no number, a proxy setting that cannot be used.
        problem = f"apis[{api.name}]: calls cannot be set up ({type(error).__name__})"
        raise ApiSetupError([problem]) from None
    tools = []
    for endpoint in endpoints:
        action_class, reversible = registered_class(api.default_class, api.operations, endpoint.key)

        async def run(
            arguments: Mapping[str, Any], context: Any, endpoint: _Endpoint = endpoint
        ) -> Any:
            return await caller.call(endpoint, arguments)

        spec = ToolSpec(f"api.{api.name}.{endpoint.key}", endpoint.description, endpoint.parameters)
        tools.append(Tool(spec, action_class, run, reversible, redactor=caller.own))
    return tools

"""Client for LLMs behind an OpenAI-compatible chat completions API."""

import asyncio
import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from mindo.config.model import Llm
from mindo.llm.base import (
    LlmError,
    LlmRejected,
    LlmUnavailable,
    Message,
    Reply,
    ToolCall,
    ToolSpec,
    read_arguments,
)
from mindo.llm.names import wire_name, wire_names
from mindo.redact import Redactor

_CONNECT_SECONDS = 10.0
_LONGEST_DETAIL = 500
_MOST_BYTES = 16 * 1024 * 1024
_Hide = Callable[[str], str]


class _TooLong(Exception):
    """The server sent more than a reply can reasonably be."""


def _object_text(text: str) -> str:
    """The text if it is a JSON object, as the API demands of a call's arguments."""
    try:
        read = read_arguments(text)
    except ValueError, RecursionError:
        read = None
    return text if isinstance(read, dict) and text.strip() else "{}"


def _values_hidden(value: Any, hide: _Hide) -> Any:
    """A copy with the secrets hidden in its texts. The keys stay: they are the rules."""
    if isinstance(value, str):
        return hide(value)
    if isinstance(value, Mapping):
        return {key: _values_hidden(item, hide) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_values_hidden(item, hide) for item in value]
    return value


def _turn(message: Message, sent: Mapping[str, str], hide: _Hide) -> dict[str, Any]:
    if message.role == "tool":
        return {
            "role": "tool",
            "tool_call_id": message.tool_call_id or "",
            "content": hide(message.content),
        }
    turn: dict[str, Any] = {"role": message.role, "content": hide(message.content)}
    if message.role == "assistant" and message.tool_calls:
        turn["content"] = turn["content"] or None
        turn["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    # A call of a tool that is not on offer keeps a name the API accepts.
                    "name": sent.get(call.name) or wire_name(call.name),
                    "arguments": _object_text(hide(call.arguments)),
                },
            }
            for call in message.tool_calls
        ]
    return turn


def _body(
    model: str,
    messages: Sequence[Message],
    tools: Sequence[ToolSpec],
    sent: Mapping[str, str],
    hide: _Hide,
) -> dict[str, Any]:
    """The request. Secrets are hidden in what was written by people, tools and the LLM,
    not in the words of the API itself."""
    body: dict[str, Any] = {
        "model": model,
        # An assistant turn with nothing in it says nothing, and the API refuses it.
        "messages": [
            _turn(message, sent, hide)
            for message in messages
            if message.role != "assistant" or message.content or message.tool_calls
        ],
    }
    if tools:
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": sent[tool.name],
                    "description": hide(tool.description),
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        **_values_hidden(tool.parameters, hide),
                    },
                },
            }
            for tool in tools
        ]
    return body


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # some servers give the text in parts
        parts = (part.get("text") for part in content if isinstance(part, dict))
        return "".join(part for part in parts if isinstance(part, str))
    return ""


def _count(usage: Any, key: str) -> int | None:
    value = usage.get(key) if isinstance(usage, dict) else None
    counted = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return value if counted else None


def _calls(given: Any, ours: Mapping[str, str], used: set[str]) -> tuple[ToolCall, ...] | None:
    """The tool calls of a reply, or None when they are not tool calls at all.

    Every call is answered by its id, so each gets one that no call of the conversation
    has: some servers give none, or the same one every time.
    """
    if given is None:
        return ()
    if not isinstance(given, list):
        return None
    calls: list[ToolCall] = []
    for made in given:
        function = made.get("function") if isinstance(made, dict) else None
        if not isinstance(function, dict):
            return None
        name, arguments, call_id = function.get("name"), function.get("arguments"), made.get("id")
        if not isinstance(name, str):
            name = ""
        if not isinstance(arguments, str):  # some servers give the object, not its text
            arguments = "" if arguments is None else json.dumps(arguments)
        while not isinstance(call_id, str) or not call_id or call_id in used:
            call_id = f"call_{uuid.uuid4().hex[:24]}"
        used.add(call_id)
        calls.append(ToolCall(call_id, ours.get(name, name), arguments))
    return tuple(calls)


def _read(raw: bytes) -> Any:
    """The JSON of a response; None when it is not JSON, or is nested without end."""
    try:
        return json.loads(raw)
    except ValueError, RecursionError:
        return None


def _seconds(value: str | None) -> float | None:
    try:
        seconds = float(value) if value is not None else None
    except ValueError:
        return None
    return seconds if seconds is not None and 0 <= seconds < 86400 else None


def _said(raw: bytes) -> str:
    """What the server said about its refusal."""
    body = _read(raw)
    error = body.get("error") if isinstance(body, dict) else None
    said = error.get("message") if isinstance(error, dict) else error
    if not isinstance(said, str) or not said:
        said = raw.decode("utf-8", "replace")
    return " ".join(said.split())


class OpenAiClient:
    """Talks to one registered LLM. It does not try again; the caller decides that."""

    def __init__(
        self,
        llm: Llm,
        redactor: Redactor,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 300.0,
    ) -> None:
        key = llm.token.reveal().strip()
        address = urlsplit(llm.url)
        self._model = llm.model
        # The address may end in a query, which stays at its end.
        self._url = urlunsplit(
            address._replace(path=address.path.rstrip("/") + "/chat/completions")
        )
        self._seconds = timeout
        self._redactor = redactor
        # Servers repeat the key in what they say about a refusal. It is hidden even when
        # the redactor was not given this key.
        self._own = Redactor([key])
        # A header takes printable ASCII only; a key with anything else can never be sent.
        self._key_fits = key.isascii() and key.isprintable()
        headers = {"Content-Type": "application/json"}
        if self._key_fits:
            headers["Authorization"] = f"Bearer {key}"
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(timeout, connect=min(timeout, _CONNECT_SECONDS)),
            headers=headers,
        )

    def _hidden(self, text: str) -> str:
        # Hidden first and cut afterwards: a cut through a secret would leave half of it.
        return self._own.text(self._redactor.text(text))[:_LONGEST_DETAIL]

    async def _exchange(self, content: bytes) -> tuple[int, httpx.Headers, bytes]:
        async with self._http.stream("POST", self._url, content=content) as response:
            received: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > _MOST_BYTES:
                    raise _TooLong
                received.append(chunk)
            return response.status_code, response.headers, b"".join(received)

    async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> Reply:
        """Send the conversation and the tools on offer; give the LLM's reply.

        Raises LlmUnavailable when a later try may work, LlmRejected when it will not.
        """
        if not self._key_fits:
            raise LlmUnavailable(
                "auth", "the key of this LLM has characters that cannot be sent in a header"
            )
        sent = wire_names(tool.name for tool in tools)
        body = _body(self._model, messages, tools, sent, self._redactor.text)
        failure: LlmError
        try:
            # The whole exchange has this long, however slowly the bytes come in.
            async with asyncio.timeout(self._seconds):
                status, headers, raw = await self._exchange(json.dumps(body).encode())
        except (TimeoutError, httpx.TimeoutException) as error:
            failure = LlmUnavailable("timeout", self._hidden(f"{type(error).__name__}: {error}"))
        except _TooLong:
            failure = LlmUnavailable("bad_reply", "the reply is longer than a reply can be")
        except Exception as error:
            # Whatever the HTTP library makes of a connection or an address that fails.
            failure = LlmUnavailable("network", self._hidden(f"{type(error).__name__}: {error}"))
        else:
            used = {call.id for message in messages for call in message.tool_calls}
            ours = {wire: name for name, wire in sent.items()}
            return self._reply(status, headers, raw, ours, used)
        # Raised here, outside the handler: the error of the HTTP library holds the request.
        raise failure

    def _reply(
        self,
        status: int,
        headers: httpx.Headers,
        raw: bytes,
        ours: Mapping[str, str],
        used: set[str],
    ) -> Reply:
        if status != httpx.codes.OK:
            detail = self._hidden(f"status {status}: {_said(raw)}")
            wait = _seconds(headers.get("retry-after"))
            if status in (httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN):
                raise LlmUnavailable("auth", detail)
            if status == httpx.codes.TOO_MANY_REQUESTS:
                raise LlmUnavailable("rate", detail, wait)
            if status == httpx.codes.REQUEST_TIMEOUT:
                raise LlmUnavailable("timeout", detail)
            if status >= httpx.codes.INTERNAL_SERVER_ERROR:
                raise LlmUnavailable("server", detail, wait)
            if httpx.codes.is_success(status):
                raise LlmUnavailable("bad_reply", detail)
            raise LlmRejected(status, self._hidden(_said(raw)))
        data = _read(raw)
        choices = data.get("choices") if isinstance(data, dict) else None
        choice = choices[0] if isinstance(choices, list) and choices else None
        message = choice.get("message") if isinstance(choice, dict) else None
        calls = _calls(message.get("tool_calls"), ours, used) if isinstance(message, dict) else None
        if not isinstance(choice, dict) or not isinstance(message, dict) or calls is None:
            said = _said(raw) if isinstance(data, dict) and "error" in data else ""
            raise LlmUnavailable(
                "bad_reply", self._hidden(f"the reply is not a chat completion. {said}".strip())
            )
        finish = choice.get("finish_reason")
        usage = data.get("usage") if isinstance(data, dict) else None
        return Reply(
            Message("assistant", _text(message.get("content")), calls),
            finish if isinstance(finish, str) else "",
            _count(usage, "prompt_tokens"),
            _count(usage, "completion_tokens"),
        )

    async def aclose(self) -> None:
        """Close the connections."""
        await self._http.aclose()

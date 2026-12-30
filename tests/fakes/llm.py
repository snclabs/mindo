"""An OpenAI-compatible chat endpoint that answers from a script.

It refuses a request that a real endpoint would refuse, so a client that sends the wrong
shape fails its tests. Use it in the test process (transport()) or over a real socket
(served()).
"""

import json
import re
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx

ACCEPTED_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass
class Answer:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    delay: float = 0.0
    drip: float = 0.0


def call(name: str | int, arguments: Any, id: str | None = "call_1") -> dict[str, Any]:
    """A tool call for a scripted reply.

    A number for the name stands for the name the request gave its tool of that position.
    Arguments that are not text are written as JSON.
    """
    written = arguments if isinstance(arguments, str) else json.dumps(arguments)
    made: dict[str, Any] = {"type": "function", "function": {"name": name, "arguments": written}}
    if id is not None:
        made["id"] = id
    return made


def _wrong_message(message: Any, waiting: set[str], known: set[str]) -> str | None:
    if not isinstance(message, dict) or message.get("role") not in (
        "system",
        "user",
        "assistant",
        "tool",
    ):
        return "each message needs a role of system, user, assistant or tool"
    role, content = message["role"], message.get("content")
    if role == "tool":
        answered = message.get("tool_call_id")
        if answered not in waiting:
            return f"tool message answers {answered!r}, which no call before it is waiting for"
        waiting.discard(answered)
        return None if isinstance(content, str) else "a tool message needs text content"
    if waiting:
        return f"tool calls {sorted(waiting)} were not answered before the next message"
    if role != "assistant":
        return None if isinstance(content, str) else f"a {role} message needs text content"
    calls = message.get("tool_calls")
    if calls is None:
        return None if isinstance(content, str) and content else "an assistant message is empty"
    if (
        not isinstance(calls, list)
        or not calls
        or not (content is None or isinstance(content, str))
    ):
        return "tool_calls must be a list with at least one call"
    for made in calls:
        function = made.get("function") if isinstance(made, dict) else None
        if not isinstance(function, dict) or made.get("type") != "function":
            return "each tool call needs type function and a function"
        if not isinstance(made.get("id"), str) or made["id"] in known:
            return "each tool call needs an id of its own"
        if not isinstance(function.get("name"), str) or not ACCEPTED_NAME.fullmatch(
            function["name"]
        ):
            return f"tool call name {function.get('name')!r} does not match {ACCEPTED_NAME.pattern}"
        try:
            read = json.loads(function.get("arguments"))
        except TypeError, ValueError:
            read = None
        if not isinstance(read, dict):
            return "the arguments of a tool call must be the text of a JSON object"
        known.add(made["id"])
        waiting.add(made["id"])
    return None


def wrong_body(body: Any) -> str | None:
    """Why a real endpoint would refuse this request body, if it would."""
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"]:
        return "you must provide a model"
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return "messages must be a list with at least one message"
    waiting: set[str] = set()
    known: set[str] = set()
    for message in messages:
        problem = _wrong_message(message, waiting, known)
        if problem:
            return problem
    if waiting:
        return f"tool calls {sorted(waiting)} were not answered"
    tools = body.get("tools", [])
    if "tools" in body and (not isinstance(tools, list) or not tools):
        return "tools must be a list with at least one tool"
    names = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict) or tool.get("type") != "function":
            return "each tool needs type function and a function"
        name = function.get("name")
        if not isinstance(name, str) or not ACCEPTED_NAME.fullmatch(name):
            return f"tool name {name!r} does not match {ACCEPTED_NAME.pattern}"
        parameters = function.get("parameters")
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            return f"the parameters of tool {name} must be a schema of type object"
        if not isinstance(parameters.get("properties"), dict):
            return f"the parameters of tool {name} need properties"
        names.append(name)
    if len(set(names)) != len(names):
        return "two tools have the same name"
    return None


class ScriptedLlm:
    """Answers each request with the next entry of its script and keeps what it was sent."""

    def __init__(
        self, key: str = "llm-key-Zq9Kx7Lm2Pw4", path: str = "/v1/chat/completions"
    ) -> None:
        self.key = key
        self.path = path
        # Every request that arrived, refused ones too; then the accepted ones in full.
        self.received = 0
        self.queries: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self._answers: deque[Answer] = deque()

    def say(
        self,
        text: str | None = None,
        *,
        calls: list[dict[str, Any]] | None = None,
        finish: str | None = None,
        usage: tuple[int, int] | None = (12, 7),
    ) -> None:
        """Script a reply of the LLM: text, tool calls, or both."""
        message: dict[str, Any] = {"role": "assistant", "content": text}
        if calls:
            message["tool_calls"] = calls
        reason = finish or ("tool_calls" if calls else "stop")
        body: dict[str, Any] = {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "choices": [{"index": 0, "message": message, "finish_reason": reason}],
        }
        if usage:
            body["usage"] = {
                "prompt_tokens": usage[0],
                "completion_tokens": usage[1],
                "total_tokens": sum(usage),
            }
        self.answer(200, body)

    def answer(
        self,
        status: int,
        body: Any = None,
        *,
        raw: bytes | None = None,
        headers: dict[str, str] | None = None,
        delay: float = 0.0,
        drip: float = 0.0,
    ) -> None:
        """Script any answer: a status with a JSON body, or with bytes as they are.

        Over a real socket, delay waits before the answer and drip waits after each byte.
        """
        content = raw if raw is not None else json.dumps(body).encode()
        self._answers.append(Answer(status, content, headers or {}, delay, drip))

    def respond(
        self, target: str, authorization: str | None, content_type: str | None, body: bytes
    ) -> Answer:
        self.received += 1
        path, _, query = target.partition("?")
        if path != self.path:
            return _refusal(404, f"unknown path {path}")
        if authorization != f"Bearer {self.key}":
            return _refusal(401, f"Incorrect API key provided: {authorization}")
        if content_type is None or not content_type.startswith("application/json"):
            return _refusal(415, f"cannot read a body of type {content_type}")
        try:
            request = json.loads(body)
        except ValueError:
            return _refusal(400, "the body is not JSON")
        problem = wrong_body(request)
        if problem:
            return _refusal(400, problem)
        self.queries.append(query)
        self.requests.append(request)
        if not self._answers:
            return _refusal(500, "the script has no answer left")
        answer = self._answers.popleft()
        if answer.status == 200:
            answer.body = _with_names(answer.body, request)
        return answer

    def transport(self) -> httpx.MockTransport:
        """The endpoint inside the test process, without a socket. Delays are not kept."""

        def handle(request: httpx.Request) -> httpx.Response:
            answer = self.respond(
                request.url.raw_path.decode(),
                request.headers.get("authorization"),
                request.headers.get("content-type"),
                request.content,
            )
            return httpx.Response(answer.status, content=answer.body, headers=answer.headers)

        return httpx.MockTransport(handle)

    @contextmanager
    def served(self) -> Iterator[str]:
        """The endpoint on a real socket of this machine; gives the address to register."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                answer = fake.respond(
                    self.path,
                    self.headers.get("Authorization"),
                    self.headers.get("Content-Type"),
                    self.rfile.read(length),
                )
                time.sleep(answer.delay)
                self.send_response(answer.status)
                for name, value in answer.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer.body)))
                self.end_headers()
                if not answer.drip:
                    self.wfile.write(answer.body)
                    return
                try:
                    for byte in answer.body:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(answer.drip)
                except OSError:
                    pass  # the client stopped listening

            def log_message(self, format: str, *args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}/v1"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def _refusal(status: int, message: str) -> Answer:
    body = {"error": {"message": message, "type": "invalid_request_error"}}
    return Answer(status, json.dumps(body).encode())


def _with_names(body: bytes, request: dict[str, Any]) -> bytes:
    """Put the names the request gave its tools where the script named a tool by position."""
    try:
        reply = json.loads(body)
        calls = reply["choices"][0]["message"].get("tool_calls") or []
    except ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError:
        return body
    for made in calls:
        function = made.get("function") if isinstance(made, dict) else None
        if isinstance(function, dict) and isinstance(function.get("name"), int):
            function["name"] = request["tools"][function["name"]]["function"]["name"]
    return json.dumps(reply).encode()

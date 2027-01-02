"""A stand-in for Slack on this machine: its Web API over HTTP and its socket."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs

import uvicorn

BOT, APP = "xoxb-Zq9Kx7Lm2Pw4Rt6Yb8Nc1Vd3", "xapp-1-Hf5Jg0SaQeUiZq9Kx7Lm2Pw4"
TICKET = "ticket-Rt6Yb8Nc1Vd3Hf5J"
SCOPES = (
    "app_mentions:read,channels:history,chat:write,files:read,files:write,groups:history,"
    "im:history,im:read,im:write,reactions:write,users:read"
)


class Slack:
    def __init__(self) -> None:
        self.port = 0
        self.scopes = SCOPES
        self.app_scopes = "connections:write"
        self.messages: dict[str, list[dict[str, Any]]] = {"C1": [], "D1": []}
        self.users = {"U1": "요청자", "U2": "요청자", "B0T": "mindo"}
        self.reactions: list[tuple[str, str, str]] = []
        self.uploads: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.answers: dict[str, list[tuple[int, dict[str, str], dict[str, Any]]]] = {}
        self.lose_answer_of: set[str] = set()  # these are done, and nobody is told
        self.sockets: list[asyncio.Queue[Any]] = []
        self.acknowledged: list[str] = []
        self.page = 200
        self.pace = 1  # seconds from one message to the next
        self.direct = {"U1": "D1"}
        self.upload_answers: list[tuple[int, dict[str, str]]] = []
        self.no_metadata = False
        self.drops_files = False  # those that were uploaded and not shared yet
        self.shows_no_files = False  # those that were shared come into the thread much later
        self._clock = 1_798_700_000

    @property
    def api(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/"

    def write(
        self, text: str, channel: str = "C1", user: str = "U1", **more: Any
    ) -> dict[str, Any]:
        """Somebody writes a message. Gives it as it is kept."""
        self._clock += self.pace
        kept = {
            "type": "message",
            "user": user,
            "text": text,
            "ts": f"{self._clock}.000100",
            **more,
        }
        for one in self.messages.setdefault(channel, []):
            if one["ts"] == more.get("thread_ts"):
                one["latest_reply"] = kept["ts"]
        self.messages[channel].append(kept)
        return kept

    def tell(self, message: dict[str, Any], channel: str = "C1", **more: Any) -> None:
        """Send it down the socket as an event."""
        kind = "im" if channel.startswith("D") else "channel"
        event = {**message, "channel": channel, "channel_type": kind, **more}
        self.push({"type": "events_api", "envelope_id": message["ts"], "payload": {"event": event}})

    def push(self, envelope: Any) -> None:
        self.sockets[-1].put_nowait(envelope)

    def texts(self, channel: str = "C1") -> list[str]:
        return [one["text"] for one in self.messages[channel] if one["user"] == "B0T"]

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            await self._socket(scope, receive, send)
        elif scope["type"] == "http":
            body, more = b"", True
            while more:
                part = await receive()
                body += part.get("body", b"")
                more = part.get("more_body", False)
            status, headers, answer = self._http(scope, body)
            raw = [(name.encode(), value.encode()) for name, value in headers.items()]
            await send({"type": "http.response.start", "status": status, "headers": raw})
            await send({"type": "http.response.body", "body": json.dumps(answer).encode()})

    async def _socket(self, scope: Any, receive: Any, send: Any) -> None:
        assert scope["query_string"].decode() == f"ticket={TICKET}"
        await receive()
        await send({"type": "websocket.accept"})
        out: asyncio.Queue[Any] = asyncio.Queue()
        out.put_nowait({"type": "hello", "num_connections": 1})
        self.sockets.append(out)

        async def answers() -> None:
            while (came := await receive())["type"] == "websocket.receive":
                self.acknowledged.append(json.loads(came["text"])["envelope_id"])

        reading = asyncio.create_task(answers())
        while not reading.done():
            getting = asyncio.create_task(out.get())
            await asyncio.wait([reading, getting], return_when=asyncio.FIRST_COMPLETED)
            if not getting.done():
                getting.cancel()
                return
            one = getting.result()
            if one is None:
                await send({"type": "websocket.close", "code": 1011})
                return
            text = one if isinstance(one, str) else json.dumps(one)
            await send({"type": "websocket.send", "text": text})

    def _http(self, scope: Any, body: bytes) -> tuple[int, dict[str, str], Any]:
        path = scope["path"]
        if path.startswith("/upload/"):
            if self.upload_answers:
                status, headers = self.upload_answers.pop(0)
                return status, headers, "no"
            self.uploads[path.rpartition("/")[2]]["content"] = body
            return 200, {}, "OK"
        method = path.removeprefix("/api/")
        given = {key: one[0] for key, one in parse_qs(body.decode()).items()}
        self.calls.append((method, given))
        token = dict(scope["headers"]).get(b"authorization", b"").decode().removeprefix("Bearer ")
        if self.answers.get(method):
            return self.answers[method].pop(0)
        if token != (APP if method == "apps.connections.open" else BOT):
            return 200, {}, {"ok": False, "error": "invalid_auth"}
        answer = getattr(self, "_" + method.replace(".", "_"))(given)
        if method in self.lose_answer_of:
            self.lose_answer_of.discard(method)
            return 503, {}, {}
        scopes = self.app_scopes if token == APP else self.scopes
        return 200, {"x-oauth-scopes": scopes}, {"ok": "error" not in answer, **answer}

    def _auth_test(self, given: dict[str, str]) -> dict[str, Any]:
        return {"user_id": "B0T", "bot_id": "BB"}

    def _apps_connections_open(self, given: dict[str, str]) -> dict[str, Any]:
        if "connections:write" not in self.app_scopes:
            return {"error": "missing_scope", "needed": "connections:write"}
        return {"url": f"ws://127.0.0.1:{self.port}/link?ticket={TICKET}"}

    def _users_info(self, given: dict[str, str]) -> dict[str, Any]:
        if given["user"] not in self.users:
            return {"error": "user_not_found"}
        return {"user": {"profile": {"display_name": self.users[given["user"]]}}}

    def _listed(
        self, given: dict[str, str], found: list[dict[str, Any]], newest_first: bool
    ) -> dict[str, Any]:
        oldest = float(given.get("oldest", 0))
        found = [one for one in found if float(one["ts"]) > oldest]
        if given.get("include_all_metadata") != "true":
            found = [{k: v for k, v in one.items() if k != "metadata"} for one in found]
        found.sort(key=lambda one: float(one["ts"]), reverse=newest_first)
        start, size = int(given.get("cursor", 0)), min(self.page, int(given["limit"]))
        following = str(start + size) if start + size < len(found) else ""
        return {
            "messages": found[start : start + size],
            "response_metadata": {"next_cursor": following},
        }

    def _conversations_open(self, given: dict[str, str]) -> dict[str, Any]:
        if "im:write" not in self.scopes:
            return {"error": "missing_scope", "needed": "im:write"}
        if given["users"] not in self.users:
            return {"error": "user_not_found"}
        channel = self.direct.setdefault(given["users"], f"D{given['users']}")
        self.messages.setdefault(channel, [])
        return {"channel": {"id": channel}}

    def _conversations_list(self, given: dict[str, str]) -> dict[str, Any]:
        assert given["types"] == "im"
        start = int(given.get("cursor") or 0)
        listed = [{"id": one, "user": user} for user, one in self.direct.items()]
        following = str(start + self.page) if start + self.page < len(listed) else ""
        return {
            "channels": listed[start : start + self.page],
            "response_metadata": {"next_cursor": following},
        }

    def _conversations_history(self, given: dict[str, str]) -> dict[str, Any]:
        if given["channel"] not in self.messages:
            return {"error": "channel_not_found"}
        top = [
            one
            for one in self.messages[given["channel"]]
            if one.get("thread_ts", one["ts"]) == one["ts"]
        ]
        return self._listed(given, top, True)

    def _conversations_replies(self, given: dict[str, str]) -> dict[str, Any]:
        every = self.messages[given["channel"]]
        parent = [one for one in every if one["ts"] == given["ts"]]
        replies = [one for one in every if one.get("thread_ts") == given["ts"] != one["ts"]]
        answer = self._listed(given, replies, False)
        return {**answer, "messages": parent + answer["messages"]}

    def _chat_postMessage(self, given: dict[str, str]) -> dict[str, Any]:
        if given["channel"] not in self.messages:
            return {"error": "channel_not_found"}
        assert len(given["text"]) <= 4_000
        if not given["text"].strip():
            return {"error": "no_text"}
        if self.no_metadata and "metadata" in given:
            return {"error": "metadata_must_be_sent_from_app"}
        more: dict[str, Any] = {"bot_id": "BB"}
        if "metadata" in given:
            more["metadata"] = json.loads(given["metadata"])
        if "thread_ts" in given:
            more["thread_ts"] = given["thread_ts"]
        return {"ts": self.write(given["text"], given["channel"], "B0T", **more)["ts"]}

    def _reactions_add(self, given: dict[str, str]) -> dict[str, Any]:
        one = (given["channel"], given["timestamp"], given["name"])
        if one in self.reactions:
            return {"error": "already_reacted"}
        self.reactions.append(one)
        return {}

    def _files_getUploadURLExternal(self, given: dict[str, str]) -> dict[str, Any]:
        number = f"F{len(self.uploads)}"
        self.uploads[number] = {"name": given["filename"], "length": int(given["length"])}
        return {"file_id": number, "upload_url": f"http://127.0.0.1:{self.port}/upload/{number}"}

    def _files_completeUploadExternal(self, given: dict[str, str]) -> dict[str, Any]:
        files = json.loads(given["files"])
        if self.drops_files:
            self.drops_files = False
            self.uploads = {
                name: {**one, "gone": True} if not one.get("shared") else one
                for name, one in self.uploads.items()
            }
        if any(self.uploads[one["id"]].get("gone") for one in files):
            return {"error": "file_not_found"}
        if any(self.uploads[one["id"]].get("shared") for one in files):
            return {"error": "file_already_shared"}
        for one in files:
            kept = self.uploads[one["id"]]
            assert len(kept["content"]) == kept["length"]
            kept["shared"] = True
        if self.shows_no_files:
            return {"files": files}
        self.write("", given["channel_id"], "B0T", files=files, thread_ts=given["thread_ts"])
        return {"files": files}


@asynccontextmanager
async def slack() -> AsyncIterator[Slack]:
    one = Slack()
    config = uvicorn.Config(one, host="127.0.0.1", port=0, log_level="critical", lifespan="off")
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - it has no event for that
        await asyncio.sleep(0.01)
    one.port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield one
    finally:
        server.should_exit = server.force_exit = True
        await serving

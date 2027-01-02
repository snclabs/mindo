"""Slack through its official API.

Messages come in over a WebSocket that is opened from here (Socket Mode), so no address of
mindo has to be reachable from outside. Everything else goes over the Web API.
"""

import asyncio
import contextlib
import html
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from mindo.messengers.base import (
    Attached,
    Busy,
    Incoming,
    NotConnected,
    NotDone,
    Outgoing,
    Progress,
    Refused,
)
from mindo.words import APPROVE, DENY

_LOG = logging.getLogger(__name__)
_API = "https://slack.com/api/"
_SECONDS = 30.0
_LONGEST_WAIT = 120.0
_MOST_TRIES = 5
_PAGE = 200
_MOST_PAGES = 2_000
# Slack splits a longer text at a place of its own choosing.
_LONGEST_TEXT = 3_800
_EVENT = "mindo_message"
_SIGN = "eyes"
_BUTTONS = {"mindo_approve": (APPROVE, "primary"), "mindo_deny": (DENY, "danger")}
_LONGEST_IN_BLOCK = 2_900
# For how long files that were uploaded and not shared are counted on to be there.
_KEPT = 600.0
_ESCAPED = re.compile(r"<([^<>]*)>")
# What somebody wrote, and not that something was changed, removed or joined.
_WRITTEN = (None, "file_share", "thread_broadcast", "me_message", "bot_message")
SCOPES = (
    "app_mentions:read",
    "channels:history",
    "chat:write",
    "files:read",
    "files:write",
    "groups:history",
    "im:history",
    "im:read",
    "im:write",
    "reactions:write",
    "users:read",
)
# Errors that say that the connection as a whole is of no use.
_NO_ACCESS = (
    "account_inactive",
    "app_uninstalled",
    "ekm_access_denied",
    "invalid_auth",
    "not_allowed_token_type",
    "not_authed",
    "org_login_required",
    "team_access_not_granted",
    "token_expired",
    "token_revoked",
)
# Errors that say that nothing can be written there, whatever it is.
_NOWHERE = ("channel_not_found", "is_archived", "not_in_channel", "user_not_found")
_BUSY = ("ratelimited", "rate_limited")
# Errors that pass, sooner or later.
_FOR_NOW = (
    "fatal_error",
    "internal_error",
    "message_limit_exceeded",
    "request_timeout",
    "team_added_to_org",
)


def _asked_to_wait(response: httpx.Response) -> float:
    wait = response.headers.get("retry-after", "")
    return float(wait) if wait.isdigit() else 30.0


def _when(number: str) -> datetime:
    seconds, _, rest = number.partition(".")
    micro = int((rest + "000000")[:6])
    return datetime.fromtimestamp(int(seconds), UTC) + timedelta(microseconds=micro)


def _order(number: str) -> tuple[int, int]:
    seconds, _, rest = number.partition(".")
    return int(seconds), int((rest + "000000")[:6])


def _parts(body: str) -> list[str]:
    """The body in pieces that Slack takes as they are, cut between lines where it can be."""
    parts: list[str] = []
    rest = body
    while rest:
        size = min(len(rest), _LONGEST_TEXT)
        while len(html.escape(rest[:size], quote=False)) > _LONGEST_TEXT:
            size -= max(1, size // 10)
        if size < len(rest):
            at = max(rest.rfind("\n", 0, size), 0) or max(rest.rfind(" ", 0, size), 0)
            size = at if at > size // 2 else size
        parts.append(rest[:size])
        rest = rest[size:].lstrip("\n") if size < len(rest) else ""
    return [html.escape(part, quote=False) for part in parts if part.strip()] or [" "]


def _asking(body: str, number: int) -> list[dict[str, Any]]:
    """The message as blocks: the text as it is, without any of it being made bold or a link,
    and the buttons."""
    blocks: list[dict[str, Any]] = []
    rest = body
    while rest:
        size = min(len(rest), _LONGEST_IN_BLOCK)
        while len(html.escape(rest[:size], quote=False)) > _LONGEST_IN_BLOCK:
            size -= max(1, size // 10)
        words = html.escape(rest[:size], quote=False)
        text = {"type": "plain_text", "text": words, "emoji": False}
        blocks.append({"type": "section", "text": text, "expand": True})
        rest = rest[size:]
    buttons = [
        {
            "type": "button",
            "action_id": name,
            "text": {"type": "plain_text", "text": word},
            "style": style,
            "value": str(number),
        }
        for name, (word, style) in _BUTTONS.items()
    ]
    return [*blocks, {"type": "actions", "elements": buttons}]


def _own_words(event: Mapping[str, Any]) -> str:
    """What somebody wrote themselves. Where the text is empty, it stands in the blocks."""
    text = str(event.get("text") or "")
    return text if text.strip() else " ".join(_texts_in(event.get("blocks")))


def _words_of_others(event: Mapping[str, Any]) -> str:
    """What came along with it: a message that was passed on, the preview of a link."""
    said: list[str] = []
    for one in event.get("attachments") or []:
        if isinstance(one, dict):
            words = [str(one[key]) for key in ("pretext", "title", "text") if one.get(key)]
            said += words or [str(one.get("fallback") or "")]
    return chr(10).join(part for part in said if part.strip())


def _texts_in(block: Any) -> Iterator[str]:
    if isinstance(block, list):
        for one in block:
            yield from _texts_in(one)
    elif isinstance(block, dict):
        if isinstance(block.get("text"), str):
            yield block["text"]
        elif block.get("type") == "user":
            yield f"<@{block.get('user_id')}>"
        elif block.get("type") == "link":
            yield f"<{block.get('url')}>"
        else:
            for key in ("text", "elements", "fields"):
                yield from _texts_in(block.get(key))


@dataclass(frozen=True)
class _Pressed:
    """Buttons that were pressed. It cannot be fetched again what was: Slack is told that it
    has come only when it has been kept."""

    messages: list[Incoming]
    envelope: str


class Slack:
    """The connection to one workspace."""

    def __init__(
        self,
        bot_token: str,
        app_token: str,
        *,
        api: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._bot = bot_token.strip()
        self._app = app_token.strip()
        self._api = api or _API
        self._http = httpx.AsyncClient(transport=transport, timeout=_SECONDS)
        self._socket: ClientConnection | None = None
        self._reading: asyncio.Task[None] | None = None
        self._came: asyncio.Queue[Incoming | _Pressed | NotConnected] = asyncio.Queue()
        self._names: dict[str, str] = {}
        self._user = self._bot_id = ""  # who mindo is there
        self._granted: frozenset[str] | None = None
        # The library tells of every request with its whole address.
        for library in ("httpx", "websockets"):
            logging.getLogger(library).setLevel(logging.WARNING)
        self._ahead = 0.0  # how far the clock of Slack is ahead of the one here
        self._marks = True  # whether messages can carry the mark they are found again by

    async def _call(
        self,
        method: str,
        given: Mapping[str, Any],
        *,
        token: str | None = None,
        patient: bool = True,
    ) -> dict[str, Any]:
        """Call a method of the Web API. Where Slack asks to wait, a patient call does; for
        any other that is Busy."""
        form = {
            key: json.dumps(value) if isinstance(value, dict | list | bool) else str(value)
            for key, value in given.items()
            if value is not None
        }
        headers = {"Authorization": f"Bearer {token or self._bot}"}
        for _ in range(_MOST_TRIES):
            try:
                response = await self._http.post(self._api + method, data=form, headers=headers)
                answer = response.json() if response.status_code < 500 else {}
            except (httpx.HTTPError, RuntimeError) as error:  # the latter once it is closed
                raise NotConnected(f"{method}: {type(error).__name__}") from None
            except ValueError:
                answer = {}
            with contextlib.suppress(TypeError, ValueError):
                there = parsedate_to_datetime(response.headers.get("date", ""))
                self._ahead = there.timestamp() - time.time()
            granted = response.headers.get("x-oauth-scopes")
            if granted is not None and token is None:
                self._granted = frozenset(one.strip() for one in granted.split(","))
            said = str(answer.get("error", "")) if isinstance(answer, dict) else ""
            if isinstance(answer, dict) and answer.get("ok") is True:
                return answer
            if response.status_code == 429 or said in _BUSY:
                seconds = _asked_to_wait(response)
                if not patient or seconds > _LONGEST_WAIT:
                    raise Busy(seconds)
                await asyncio.sleep(seconds)
                continue
            if said in _NO_ACCESS:
                raise NotConnected(f"{method}: {said}")
            if not said and 400 <= response.status_code < 500:
                raise NotDone(f"{method}: HTTP {response.status_code}")
            if not said or said == "service_unavailable":
                raise NotConnected(f"{method}: {said or f'HTTP {response.status_code}'}")
            if said in _FOR_NOW:
                raise NotDone(f"{method}: {said}")
            needed = answer.get("needed")
            raise Refused(said, f"{said} ({needed})" if needed else said)
        raise Busy(_LONGEST_WAIT)

    async def check(self, conversations: Sequence[str] = ()) -> list[str]:
        """What is amiss with the tokens, and with these conversations; empty when all is
        well. Raises NotConnected when Slack cannot be asked."""
        amiss: list[str] = []
        try:
            await self._call("auth.test", {})
        except (Busy, NotDone) as error:
            raise NotConnected(str(error)) from None
        if self._granted is not None:
            missing = [one for one in SCOPES if one not in self._granted]
            if missing:
                amiss.append(f"bot_token: missing permissions: {', '.join(missing)}")
        try:
            await self._call("apps.connections.open", {}, token=self._app)
        except Refused as error:
            wants = "connections:write" if error.code == "missing_scope" else str(error)
            amiss.append(f"app_token: missing permissions: {wants}")
        except (NotConnected, Busy, NotDone) as error:
            amiss.append(f"app_token: {error}")
        for one in conversations:
            try:
                await self._call("conversations.history", {"channel": one, "limit": 1})
            except (Refused, NotConnected, Busy, NotDone) as error:
                amiss.append(f"conversation {one}: {error}")
        return amiss

    async def connect(self) -> None:
        try:
            who = await self._call("auth.test", {})
            self._user, self._bot_id = str(who.get("user_id", "")), str(who.get("bot_id", ""))
            opened = await self._call("apps.connections.open", {}, token=self._app)
            self._socket = await connect(str(opened["url"]), max_size=16 * 1024 * 1024)
            hello = json.loads(await self._socket.recv())
        except (Refused, Busy, NotDone) as error:
            raise NotConnected(str(error)) from None
        except (OSError, WebSocketException, ValueError, KeyError) as error:
            # Not in its own words: they can hold the address, and that is a key.
            raise NotConnected(f"the socket: {type(error).__name__}") from None
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            raise NotConnected("the socket: Slack did not say hello")
        self._reading = asyncio.create_task(self._read(self._socket))

    async def close(self) -> None:
        if self._reading is not None:
            self._reading.cancel()
            await asyncio.wait([self._reading])
        if self._socket is not None:
            with contextlib.suppress(WebSocketException, OSError):
                await self._socket.close()
        await self._http.aclose()

    async def _read(self, socket: ClientConnection) -> None:
        """Take what comes, from the moment of connecting on, until the socket ends."""
        reason = "the socket was closed"
        try:
            async for raw in socket:
                envelope = json.loads(raw)
                if not isinstance(envelope, dict):
                    continue
                if envelope.get("type") == "disconnect":
                    # A connection lives for a few hours; then a new one is asked for.
                    reason = f"Slack ended the connection ({envelope.get('reason')})"
                    break
                if envelope.get("type") == "interactive":
                    said = await self._pressed(envelope.get("payload") or {})
                    if said:
                        self._came.put_nowait(_Pressed(said, str(envelope.get("envelope_id"))))
                        continue
                if envelope.get("envelope_id"):
                    # It may be lost from here on, and is then fetched after connecting anew.
                    await socket.send(json.dumps({"envelope_id": envelope["envelope_id"]}))
                if envelope.get("type") == "events_api":
                    event = (envelope.get("payload") or {}).get("event") or {}
                    message = await self._incoming(event, str(event.get("channel", "")))
                    if message is not None:
                        self._came.put_nowait(message)
        except (WebSocketException, OSError) as error:
            reason = f"the socket: {type(error).__name__}"
        except NotConnected as error:
            reason = str(error)
        except Exception as error:
            reason = f"something came that cannot be read: {type(error).__name__}"
        self._came.put_nowait(NotConnected(reason))

    async def events(self) -> AsyncIterator[Incoming]:
        while True:
            one = await self._came.get()
            if isinstance(one, NotConnected):
                raise one
            if isinstance(one, Incoming):
                yield one
                continue
            for message in one.messages:
                yield message
            # Whoever asks for the next one has dealt with these. Were it lost before, Slack
            # shows a warning at the button, and it can be pressed again.
            if self._socket is not None:
                with contextlib.suppress(WebSocketException, OSError):
                    await self._socket.send(json.dumps({"envelope_id": one.envelope}))

    async def _name(self, user: str) -> str:
        if user not in self._names:
            try:
                found = (await self._call("users.info", {"user": user}, patient=False)).get(
                    "user"
                ) or {}
            except Refused, Busy, NotDone:
                return user
            shown = found.get("profile") or {}
            self._names[user] = str(
                shown.get("display_name") or shown.get("real_name") or found.get("name") or user
            )
        return self._names[user]

    async def _readable(self, text: str) -> str:
        """The text as people see it: names for IDs, and nothing escaped."""
        pieces: list[str] = []
        done = 0
        for found in _ESCAPED.finditer(text):
            pieces.append(html.unescape(text[done : found.start()]))
            done = found.end()
            inside, bar, label = found.group(1).partition("|")
            label = html.unescape(label)
            if inside[:1] == "@":
                name = (
                    "mindo" if inside[1:] == self._user else label or await self._name(inside[1:])
                )
                pieces.append(f"@{name}")
            elif inside[:1] == "#":
                pieces.append(f"#{label or inside[1:]}")
            elif inside[:1] == "!":
                pieces.append(label or f"@{inside[1:].split('^')[0]}")
            else:
                address = html.unescape(inside).removeprefix("mailto:")
                same = not bar or label == address
                pieces.append(address if same else f"{label} ({address})")
        pieces.append(html.unescape(text[done:]))
        return "".join(pieces)

    async def _incoming(self, event: Mapping[str, Any], conversation: str) -> Incoming | None:
        """The event as a message; None for one that tells of something else."""
        number, user = event.get("ts"), str(event.get("user") or "")
        if event.get("type") not in ("message", "app_mention") or not number:
            return None
        if event.get("subtype") not in _WRITTEN:
            return None
        text = _own_words(event)
        bot = str(event.get("bot_id") or "")
        thread = event.get("thread_ts")
        files = [one for one in event.get("files") or [] if isinstance(one, dict)]
        return Incoming(
            conversation=conversation,
            message=str(number),
            thread=str(thread) if thread and thread != number else None,
            sender=user or bot,
            sender_name=await self._name(user) if user and not bot else str(user or bot),
            body=await self._readable(text),
            quoted=await self._readable(_words_of_others(event)),
            sent_at=_when(str(number)),
            direct=event.get("channel_type") == "im" or conversation.startswith("D"),
            mentions_mindo=event.get("type") == "app_mention"
            or any(f"<@{self._user}{end}" in text for end in ">|"),
            by_machine=bool(bot) or user == self._user or event.get("subtype") == "bot_message",
            files=tuple(
                Attached(
                    str(one.get("name") or one.get("id") or "file"),
                    one.get("size") if isinstance(one.get("size"), int) else None,
                    str(one.get("url_private_download") or one.get("url_private") or ""),
                )
                for one in files
            ),
        )

    async def _pressed(self, payload: Mapping[str, Any]) -> list[Incoming]:
        """A button that somebody has pressed, as if they had written what stands for it."""
        if payload.get("type") != "block_actions":
            return []
        user = str((payload.get("user") or {}).get("id") or "")
        container, message = payload.get("container") or {}, payload.get("message") or {}
        where = str((payload.get("channel") or {}).get("id") or container.get("channel_id") or "")
        under = str(
            message.get("thread_ts")
            or container.get("thread_ts")
            or message.get("ts")
            or container.get("message_ts")
            or ""
        )
        said = []
        for one in payload.get("actions") or []:
            word, _ = _BUTTONS.get(str(one.get("action_id")), ("", ""))
            number, at = str(one.get("value") or ""), str(one.get("action_ts") or "")
            if not (word and number.isascii() and number.isdigit() and at and user):
                continue
            if not (where and under):
                continue
            said.append(
                Incoming(
                    conversation=where,
                    message=f"pressed-{at}-{user}",
                    thread=under,
                    sender=user,
                    sender_name=await self._name(user),
                    body=f"{word} {number}",
                    sent_at=_when(at),
                    direct=where.startswith("D"),
                )
            )
        return said

    async def _pages(
        self, method: str, given: Mapping[str, Any], patient: bool = True
    ) -> AsyncIterator[dict[str, Any]]:
        cursor = None
        for _ in range(_MOST_PAGES):
            more = {**given, "limit": _PAGE, "cursor": cursor}
            page = await self._call(method, more, patient=patient)
            for one in page.get("messages") or []:
                yield one
            cursor = (page.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return
        raise NotConnected(f"{method}: there are more pages than are read")

    def now(self) -> datetime:
        return datetime.fromtimestamp(self._now(), UTC)

    async def fetch_since(
        self, conversation: str, thread: str | None, since: datetime
    ) -> Sequence[Incoming]:
        oldest = f"{since.timestamp():.6f}"
        method, given = "conversations.history", {"channel": conversation, "oldest": oldest}
        if thread is not None:
            method, given = "conversations.replies", {**given, "ts": thread}
        found: dict[str, Incoming] = {}
        async for one in self._pages(method, given):
            message = await self._incoming({"type": "message", **one}, conversation)
            # The first message of a thread comes with every page of its replies.
            if message is not None and message.message is not None:
                if message.sent_at >= since:
                    found[message.message] = message
        return [found[number] for number in sorted(found, key=_order)]

    async def threads_with_replies(
        self, conversation: str, since: datetime, begun_after: datetime
    ) -> Sequence[str]:
        given = {"channel": conversation, "oldest": f"{begun_after.timestamp():.6f}"}
        return [
            str(one["ts"])
            async for one in self._pages("conversations.history", given)
            if one.get("latest_reply") and _when(str(one["latest_reply"])) >= since
        ]

    async def direct_conversations(self, users: Sequence[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        cursor = None
        for _ in range(_MOST_PAGES):
            given = {"types": "im", "limit": _PAGE, "cursor": cursor}
            page = await self._call("conversations.list", given)
            for one in page.get("channels") or []:
                if one.get("user") in users:
                    found[str(one["user"])] = str(one["id"])
            cursor = (page.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return found

    def written_at(self, message: str) -> datetime:
        return _when(message)

    async def open_direct(self, user: str) -> str:
        opened = await self._call("conversations.open", {"users": user}, patient=False)
        return str((opened.get("channel") or {})["id"])

    def _now(self) -> float:
        """The time as Slack has it, which is the one that messages are found by."""
        return time.time() + self._ahead

    async def _find(
        self, conversation: str, thread: str | None, since: float, fits: Callable[[Any], bool]
    ) -> str | None:
        """The ID of a message of mindo that is there since then; None when there is none."""
        given: dict[str, Any] = {
            "channel": conversation,
            "oldest": f"{since - 600:.6f}",
            "include_all_metadata": True,
        }
        method = "conversations.history"
        if thread is not None:
            method, given = "conversations.replies", {**given, "ts": thread}
        try:
            async for one in self._pages(method, given, patient=False):
                if one.get("user") == self._user and fits(one):
                    return str(one["ts"])
        except Refused as error:
            _LOG.warning("it cannot be looked up whether a message was sent: %s", error)
        return None

    async def send(
        self,
        conversation: str,
        thread: str | None,
        body: str,
        files: Sequence[Outgoing],
        client_tag: str,
        progress: Progress,
    ) -> str:
        # Slack takes no message without a word.
        words = body if body.strip() else ", ".join(file.name for file in files) or "-"
        parts = [{"text": part} for part in _parts(words)]
        first = await self._put(conversation, thread, parts, client_tag, progress)
        if files and not progress.done.get("shared"):
            await self._attach(conversation, thread or first, files, progress)
            await progress.note(shared=True)
        return first

    async def request_approval(
        self,
        conversation: str,
        thread: str | None,
        body: str,
        number: int,
        client_tag: str,
        progress: Progress,
    ) -> str:
        if not progress.done.get("plain"):
            asked = {"text": _parts(body)[0], "blocks": _asking(body, number)}
            try:
                return await self._put(conversation, thread, [asked], client_tag, progress)
            except Refused as error:
                if error.code in _NOWHERE:
                    raise
                # Without the buttons it can be answered in words.
                _LOG.warning("Slack takes no buttons: %s", error)
                await progress.note(plain=True)
        # What stands in it must not be taken for the marks of bold text and the like.
        plain = [{"text": part, "mrkdwn": False} for part in _parts(body)]
        return await self._put(conversation, thread, plain, client_tag, progress)

    async def _put(
        self,
        conversation: str,
        thread: str | None,
        parts: Sequence[Mapping[str, Any]],
        client_tag: str,
        progress: Progress,
    ) -> str:
        """Post the pieces of one message, or those that are still missing; gives the ID of
        the first."""
        done = progress.done
        for number in range(int(done.get("sent", 0)), len(parts)):
            under = thread or done.get("first")
            there = None
            if done.get("sending") == number:

                def is_it(one: Any, number: int = number) -> bool:
                    metadata = one.get("metadata") or {}
                    payload = metadata.get("event_payload") or {}
                    return bool(
                        metadata.get("event_type") == _EVENT
                        and (payload.get("tag"), payload.get("part")) == (client_tag, number)
                    )

                # It was begun, and nobody knows whether it came there.
                there = await self._find(conversation, under, float(done["at"]), is_it)
            if there is None:
                await progress.note(sending=number, at=self._now())
                mark = {"tag": client_tag, "part": number, "parts": len(parts)}
                given = {
                    "channel": conversation,
                    "thread_ts": under,
                    **parts[number],
                    "unfurl_links": False,
                    "unfurl_media": False,
                    "metadata": {"event_type": _EVENT, "event_payload": mark},
                }
                try:
                    there = str((await self._post(given)).get("ts", ""))
                except Busy, Refused:
                    await progress.note(sending=None)  # that is an answer: it is not there
                    raise
            first = {"first": there} if number == 0 else {}
            await progress.note(sent=number + 1, sending=None, last=there, **first)
        return str(done["first"])

    async def _post(self, given: Mapping[str, Any]) -> dict[str, Any]:
        if self._marks:
            try:
                return await self._call("chat.postMessage", given, patient=False)
            except Refused as error:
                if "metadata" not in error.code:
                    raise
                # Better a message that cannot be found again than none at all.
                self._marks = False
                _LOG.warning(
                    "Slack takes no metadata (%s): a piece that was cut off may come twice",
                    error.code,
                )
        plain = {key: value for key, value in given.items() if key != "metadata"}
        return await self._call("chat.postMessage", plain, patient=False)

    async def _attach(
        self, conversation: str, thread: str, files: Sequence[Outgoing], progress: Progress
    ) -> None:
        """Put the files into the thread, all at once: either they are there or none is."""
        done = progress.done
        again = bool(done.get("sharing"))
        if again:
            # It was begun, and nobody knows whether they came there.
            wanted = {str(one["id"]) for one in done["uploaded"]}

            def is_it(one: Any) -> bool:
                return wanted <= {str(file.get("id")) for file in one.get("files") or []}

            if await self._find(conversation, thread, float(done["at"]), is_it) is not None:
                return
        if self._now() - float(done.get("uploaded_at", 0)) > _KEPT:
            again = False
            uploaded = [await self._upload(file) for file in files]
            await progress.note(uploaded=uploaded, uploaded_at=self._now(), sharing=None)
        if not again:
            await progress.note(sharing=True, at=self._now())
        given = {"files": done["uploaded"], "channel_id": conversation, "thread_ts": thread}
        try:
            await self._call("files.completeUploadExternal", given, patient=False)
        except Busy:
            await progress.note(sharing=again or None)
            raise
        except Refused as error:
            if again and "already" in error.code:
                return  # they can be shared once, and that was done before
            await progress.note(uploaded=None, uploaded_at=None, sharing=None)
            if again or "file" in error.code:
                # Slack does not keep what is not shared. They are uploaded anew, and what
                # the answer is then tells whether they can be put there at all.
                raise NotDone(f"sharing files: {error}") from None
            raise

    async def _upload(self, file: Outgoing) -> dict[str, str]:
        try:
            content = await asyncio.to_thread(file.path.read_bytes)
        except OSError as error:
            raise Refused(
                "no_file", f"{file.name} cannot be read ({type(error).__name__})"
            ) from None
        content = content or b"\n"  # Slack takes no empty file
        wanted = {"filename": file.name, "length": len(content)}
        place = await self._call("files.getUploadURLExternal", wanted, patient=False)
        try:
            sent = await self._http.post(str(place["upload_url"]), content=content)
        except (httpx.HTTPError, RuntimeError) as error:
            raise NotConnected(f"uploading a file: {type(error).__name__}") from None
        if sent.status_code == 429:
            raise Busy(_asked_to_wait(sent))
        if sent.status_code >= 500:
            raise NotConnected(f"uploading a file: HTTP {sent.status_code}")
        if sent.status_code != 200:
            raise NotDone(f"uploading a file: HTTP {sent.status_code}")
        return {"id": str(place["file_id"]), "title": file.name}

    async def ack(self, message: Incoming) -> None:
        given = {"channel": message.conversation, "timestamp": message.message, "name": _SIGN}
        try:
            await self._call("reactions.add", given, patient=False)
        except Refused as error:
            if error.code != "already_reacted":
                raise

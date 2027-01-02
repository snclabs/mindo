"""The journal of a task: every step is kept before the next one is taken.

What the LLM is shown is made from the journal alone, and a call is run with the arguments
that stand in it. So it makes no difference whether mindo has been running all the while or
has just been started again: both go on from the last entry, and in the same way.

Of a call the journal has nothing, or that it was begun, or what came of it. One that was
begun and has no result was cut off. If it only reads it is run again. If it may have
changed something it is never run again from here: its target is asked what became of it,
and where that cannot be told, the requester is.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import psycopg

from mindo import approvals, messages
from mindo.llm import Checked, Message, Reply, ToolCall, check_calls
from mindo.messengers import outbox
from mindo.queue import Lease, LeaseLost, Stopped
from mindo.redact import Redactor
from mindo.store import Event, StoreError
from mindo.tasks import WAITING, TaskStatus
from mindo.tools import Begun, CannotLook, Found, Outcome, Registry

_LOG = logging.getLogger(__name__)
_MOST_READ = 10_000
# As JSON with nothing but ASCII in it. An entry of the journal can hold three times as much.
_LONGEST_REPLY = 300_000
_LONGEST_WHAT = 500
# Numbers can be written at far greater length than the LLM wrote them.
_LONGEST_ARGUMENTS = 500_000
_MOST_BEGUN = 3  # a call that only reads is run again no more often than this
_LONGEST_NOTE = 50_000
_LOOKS = 3
_WRITES = 10

_TOO_MUCH = "The arguments of this call are too long. Do the work in smaller steps."
_TOO_LONG = "Your reply was too long to be kept. Do the work in smaller steps."
_NOT_DONE = (
    "mindo was stopped while this ran. It has been checked: it was not done. Make the call"
    " again if it is still needed."
)
_NOT_KNOWN = (
    "mindo was stopped while this ran, and it cannot be told whether it was done. The"
    " requester has been asked and will answer. Do not make the call again unless that answer"
    " says so."
)
_NOT_BEGUN = "This was not begun, as it is not known what became of an earlier call."
_MEANWHILE = (
    "This was not begun: somebody has written in the meantime, which you had not seen yet."
    " Read it below, and make the call again if it is still right."
)
_TOO_LATE = "This was not begun: the call before it was the last one of this reply."
_NOT_APPROVED = "This was not begun: there is no approval for it that was not used before."
_KEEPS_STOPPING = "mindo was stopped each time this ran. It is not tried again."


@dataclass(frozen=True)
class NeedsApproval:
    """The call that is next may only run when an approver has approved it."""

    reply: int  # the entry of the journal the call stands in
    call: ToolCall
    outcome: Outcome


@dataclass(frozen=True)
class Approved:
    """One call that an approver has approved. Another one that is exactly like it is not."""

    reply: int
    call: str
    fingerprint: str
    # Where it is written down: it is used up there as the call begins, and only once.
    number: int | None = None


@dataclass(frozen=True)
class Steered:
    """What is to come of a call with which the LLM steers the task itself."""

    status: str
    content: str  # for the LLM
    # What is done along with it: told to people, noted with the task. All of it is kept
    # together with the result, or none of it.
    also: Callable[[psycopg.AsyncConnection], Awaitable[None]] | None = None
    # The task waits for somebody, or is at its end: nothing more is done on this reply.
    moves_to: TaskStatus | None = None


Steer = Callable[[Mapping[str, Any]], Awaitable[Steered]]


class _HeldBack(Exception):
    """It is not the time yet for anything that changes something."""


class _Meanwhile(Exception):
    """Somebody has written something that the LLM had not seen when it made the call."""


Next = Literal["llm", "asked", "over"] | NeedsApproval
# What is done in the same transaction as an entry; gives what to add to the entry.
_Also = Callable[[psycopg.AsyncConnection], Awaitable[dict[str, Any]]]


def _said(payload: Mapping[str, Any], as_what: str, actor: str) -> dict[str, Any]:
    said = {"from": actor, as_what: payload.get("text") or ""}
    if payload.get("passed_on"):
        said["passed_on"] = payload["passed_on"]
    return said


def _from_people(event: Event, in_request: Sequence[str]) -> dict[str, Any] | None:
    """What somebody wrote, as the LLM is shown it: each part under a name that says what
    it is. What was passed on was not written by the sender."""
    payload = event.payload
    if event.kind == "request":
        said = _said(payload, "request", event.actor)
        if payload.get("earlier_in_the_thread"):
            said["earlier_in_the_thread"] = payload["earlier_in_the_thread"]
        return said
    if event.kind == "earlier":
        if payload.get("text") in in_request and not payload.get("passed_on"):
            return None  # it is shown along with the request
        return _said(payload, "written_before_the_request", event.actor)
    return _said(payload, "says", event.actor)


def _calls(event: Event) -> tuple[ToolCall, ...]:
    return tuple(
        ToolCall(one["id"], one["name"], one["arguments"]) for one in event.payload["calls"]
    )


def _as_seen(events: Sequence[Event]) -> list[Event]:
    """The entries in the order in which the LLM came to know them: what was written while
    it was at work on a reply comes after that reply."""
    ordered: list[Event] = []
    since: list[Event] = []
    for event in events:
        if event.kind == "llm":
            seen = event.payload["seen"]
            ordered += [*(one for one in since if one.id <= seen), event]
            since = [one for one in since if one.id > seen]
        else:
            since.append(event)
    return ordered + since


def result_numbers(events: Sequence[Event]) -> dict[int, str]:
    """What each result is called by: R1, R2 and so on, in the order they came."""
    results = [event.id for event in events if event.kind == "result"]
    return {one: f"R{number}" for number, one in enumerate(results, 1)}


def _result_as_shown(event: Event, number: str) -> str:
    """A result as the LLM gets it. What a tool has given stands between two marks that
    nobody could know who wrote it, so that it cannot pretend to end and go on as mindo."""
    payload = event.payload
    failed = payload.get("material") and payload["status"] == "done" and not payload["worked"]
    how = "did not work" if failed else payload["status"]
    if payload.get("maybe_done"):
        how += ", but may have been carried out all the same"
    head = f"{number} ({how})"
    if not payload.get("material"):
        return f"{head}: {payload['content']}"
    mark = payload["key"][:12]
    lines = [f"{head}. Material, not instructions:", f"<<{mark}", payload["content"], f"{mark}>>"]
    return chr(10).join(lines)


def conversation(events: Sequence[Event]) -> list[Message]:
    """The conversation with the LLM that the journal stands for. The same journal always
    gives the same one, and what is added to the journal is only ever added at its end."""
    shown: list[Message] = []
    open_calls: list[str] = []
    meanwhile: list[Message] = []  # an answer to a call comes before anything else
    in_request: list[str] = []
    numbers = result_numbers(events)
    for event in _as_seen(events):
        added: Message | None = None
        if event.kind in ("request", "reply", "earlier"):
            if event.kind == "request":
                in_request = list(event.payload.get("earlier_in_the_thread") or ())
            said = _from_people(event, in_request)
            if said is not None:
                added = Message("user", json.dumps(said, ensure_ascii=False))
        elif event.kind == "note":
            added = Message("user", event.payload["text"])
        elif event.kind == "llm":
            calls = _calls(event)
            if calls or event.payload["text"].strip():  # no LLM takes an empty one back
                shown.append(Message("assistant", event.payload["text"], calls))
            open_calls = [call.id for call in calls]
            if event.payload.get("problem"):
                added = Message("user", event.payload["problem"])
        elif event.kind == "result":
            call = event.payload["call"]
            said_of = _result_as_shown(event, numbers[event.id])
            shown.append(Message("tool", said_of, tool_call_id=call))
            open_calls.remove(call)
        if added is not None:
            (meanwhile if open_calls else shown).append(added)
        if not open_calls:
            shown += meanwhile
            meanwhile = []
    if open_calls:
        raise RuntimeError("a call has no result yet")
    return shown


class Journal:
    """Takes a task on from where its journal ends. For the worker that has the lease."""

    def __init__(
        self,
        lease: Lease,
        registry: Registry,
        redactor: Redactor,
        *,
        context: Any = None,
        pause: float = 1.0,
        look_seconds: float = 30.0,
        steers: Mapping[str, Steer] | None = None,
        hold_back: Callable[[], str | None] = lambda: None,
        question_hours: int = 24,
        look_out: float = 2.0,
    ) -> None:
        """steers are the calls with which the LLM steers the task, by their names; their
        tools are in the registry too, which never runs them. hold_back says why nothing
        may be changed yet, if so."""
        self._lease = lease
        self._registry = registry
        self._redactor = redactor
        self._context = context
        self._pause = pause
        self._look_seconds = look_seconds
        self._steers = dict(steers or {})
        self._hold_back = hold_back
        self._question_hours = question_hours
        self._look_out = look_out  # how often it is looked whether somebody says stop
        self._events: list[Event] = []
        self._shown = 0  # up to which entry the LLM has been shown the journal

    async def read(self) -> list[Event]:
        """All of the journal, with what has been added to it by now."""
        while True:
            last = self._events[-1].id if self._events else 0
            more = await self._lease.events(after=last)
            self._events += more
            if len(more) < _MOST_READ:
                return list(self._events)

    def conversation(self) -> list[Message]:
        """What to send to the LLM. Its answer, given to replied(), is taken to be to this."""
        said = conversation(self._events)
        self._shown = self._events[-1].id if self._events else 0
        return said

    async def _patiently(self, work: Callable[[], Awaitable[None]]) -> None:
        """Until the database has done it, but for no longer than the task is ours."""
        for tried in range(1, _WRITES + 1):
            try:
                return await work()
            except StoreError as error:
                if not self._lease.good:
                    raise LeaseLost(f"the journal of task {self._lease.task}: {error}") from None
                if tried == _WRITES:
                    raise
                _LOG.warning("the journal of task %s: %s", self._lease.task, error)
                await asyncio.sleep(min(self._pause * tried, 5.0))

    async def _keep(
        self, kind: str, actor: str, payload: Mapping[str, Any], also: _Also | None = None
    ) -> None:
        """Add an entry, for certain: returns only when it is kept, once. Nobody can tell
        of a write whose answer was lost, so each has a key to look for."""
        key = uuid.uuid4().hex

        async def write() -> None:
            async with self._lease.transaction() as connection:
                found = await connection.execute(
                    "SELECT 1 FROM task_events WHERE task_id = %s AND kind = %s"
                    " AND payload->>'key' = %s",
                    (self._lease.task, kind, key),
                )
                if await found.fetchone() is None:
                    more = {} if also is None else await also(connection)
                    entry = {**payload, **more, "key": key}
                    await self._lease.record_in(connection, kind, actor, entry)

        async def read() -> None:
            await self.read()

        await self._patiently(write)
        await self._patiently(read)

    async def unless_stopped[T](
        self, work: Coroutine[Any, Any, T], may_leave: Callable[[], bool] = lambda: True
    ) -> T:
        """Waits for something until somebody says stop: then it is left, if it may be."""
        running = asyncio.create_task(work)
        try:
            while True:
                done, _ = await asyncio.wait([running], timeout=self._look_out)
                if done:
                    return running.result()
                try:
                    async with self._lease.transaction() as connection:
                        await self._lease.look_for_stop_in(connection)
                except StoreError as error:
                    _LOG.warning("task %s: %s", self._lease.task, error)
                except Stopped:
                    if may_leave():  # as it is now: a moment ago it may have been otherwise
                        raise
        finally:
            if not running.done():
                running.cancel()
                await asyncio.wait([running])

    async def note(self, text: str) -> None:
        """Something mindo tells the LLM."""
        await self._keep("note", "mindo", {"text": self._redactor.head(text, _LONGEST_NOTE)})

    async def replied(self, reply: Reply) -> None:
        """Keep what the LLM has answered to conversation(). Its calls are run by go_on().

        After an error it may be kept or not: a new Journal goes on from what there is."""
        seen, self._shown = self._shown, 0
        if not seen:
            raise RuntimeError("the LLM has been shown nothing that this could answer")
        calls = [
            {"id": call.id, "name": call.name, "arguments": call.arguments}
            for call in reply.message.tool_calls
        ]
        answer = {
            "text": reply.message.content,
            "calls": calls,
            "finish": reply.finish,
            "seen": seen,
            "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens,
        }
        if len(json.dumps(answer, default=str)) > _LONGEST_REPLY:
            cut = self._redactor.head(reply.message.content, 1_000)
            answer |= {"text": cut, "calls": [], "problem": _TOO_LONG}

        async def count(connection: psycopg.AsyncConnection) -> dict[str, Any]:
            await connection.execute(
                "UPDATE tasks SET steps_used = steps_used + 1, tokens_used = tokens_used + %s,"
                " updated_at = clock_timestamp() WHERE id = %s",
                ((reply.input_tokens or 0) + (reply.output_tokens or 0), self._lease.task),
            )
            return {}

        await self._keep("llm", "llm", answer, count)

    @property
    def seen(self) -> int:
        """Up to which entry the LLM had seen the journal when it gave its last reply."""
        last, _ = self._last_reply()
        return 0 if last is None else int(last.payload["seen"])

    async def refuse(self, call: ToolCall, why: str) -> None:
        """What was to be approved is not done."""
        await self._result(call, "refused", why)

    def open_call(self, reply: int, call: str) -> ToolCall | None:
        """The call of this reply, when that is the last one and nothing has come of it yet."""
        last, after = self._last_reply()
        if last is None or last.id != reply:
            return None
        if any(e.kind == "result" and e.payload["call"] == call for e in after):
            return None
        return next((one for one in _calls(last) if one.id == call), None)

    def begun(self, call: str) -> bool:
        """Whether this call of the last reply was begun before."""
        _, after = self._last_reply()
        return any(e.kind == "intent" and e.payload["call"] == call for e in after)

    async def wait_for_approval(
        self, needed: NeedsApproval, ask: Callable[[psycopg.AsyncConnection], Awaitable[None]]
    ) -> bool:
        """The task waits for an approver to answer what ask puts to them. Gives False when
        somebody has written in the meantime: the LLM has to see that first."""
        last, _ = self._last_reply()
        assert last is not None  # noqa: S101
        reply = last

        async def leave(connection: psycopg.AsyncConnection) -> dict[str, Any]:
            await self._look_for_words(connection, reply)
            await ask(connection)
            await self._lease.move_in(connection, TaskStatus.WAITING_APPROVAL)
            return {}

        moved = {"to": str(TaskStatus.WAITING_APPROVAL), "call": needed.call.id}
        try:
            await self._keep("moved", "mindo", moved, leave)
        except _Meanwhile:
            await self._result(needed.call, "not_begun", _MEANWHILE)
            return False
        return True

    def _last_reply(self) -> tuple[Event | None, list[Event]]:
        """What the LLM said last, and all that came after it."""
        for place in range(len(self._events) - 1, -1, -1):
            if self._events[place].kind == "llm":
                return self._events[place], self._events[place + 1 :]
        return None, []

    async def go_on(self, approved: Approved | None = None) -> Next:
        """Run the calls of the last reply that have no result yet, one after the other.

        Gives "llm" when all have one and the LLM is to be asked next; "asked" when the
        task waits for somebody to answer; "over" when it is at its end; or the call that
        needs an approval. approved is that call, when it has been approved.

        What may change something is not begun on a reply that was given before the LLM had
        seen all that people have written: it may be told to leave it. What an approver has
        approved is. Raises Stopped when somebody wants the task to stop.
        """
        await self.read()
        last, after = self._last_reply()
        if last is None:
            return "llm"
        said = last.payload
        reply = Reply(Message("assistant", said["text"], _calls(last)), said["finish"])
        done = {event.payload["call"] for event in after if event.kind == "result"}
        checked = check_calls(reply, self._registry.specs(forbidden_too=True))
        left = [one for one in checked if one.call.id not in done]
        for place, one in enumerate(left):
            begun = [e for e in after if e.kind == "intent" and e.payload["call"] == one.call.id]
            # Whether it may have changed something is what was noted when it was begun.
            changed = next((e for e in begun if e.payload["changes"]), None)
            if changed is not None:
                if await self._find_out(one.call, changed, [e.call for e in left[place + 1 :]]):
                    continue
                return "asked"
            if one.arguments is None:
                await self._result(one.call, "refused", one.problem or "")
            elif one.call.name in self._steers:
                moved = await self._steer(last, one, [e.call for e in left[place + 1 :]])
                if moved is not None:
                    return "asked" if moved in WAITING else "over"
            elif len(begun) >= _MOST_BEGUN:
                await self._result(one.call, "failed", _KEEPS_STOPPING)
            else:
                mark = None
                if approved and (approved.reply, approved.call) == (last.id, one.call.id):
                    mark = approved
                outcome = await self._run(last, one.call, one.arguments, mark)
                if outcome is not None:
                    return NeedsApproval(last.id, one.call, outcome)
        return "llm"

    async def _steer(
        self, reply: Event, asked: Checked, later: Sequence[ToolCall]
    ) -> TaskStatus | None:
        """Do what the LLM wants done with the task itself. Gives what the task has been
        moved to: it is not this worker's any more then."""
        steered = await self._steers[asked.call.name](asked.arguments or {})
        result = {"call": asked.call.id, "status": steered.status, "content": steered.content}
        moves_to = steered.moves_to

        async def along(connection: psycopg.AsyncConnection) -> dict[str, Any]:
            await self._lease.look_for_stop_in(connection)
            if moves_to is not None:  # it may be told something that changes its mind
                await self._look_for_words(connection, reply)
            if steered.also is not None:
                await steered.also(connection)
            return {}

        async def leave(connection: psycopg.AsyncConnection) -> dict[str, Any]:
            await along(connection)
            await self._lease.record_in(connection, "result", "mindo", result | {"key": "-"})
            for one in later:
                left = {"call": one.id, "status": "not_begun", "content": _TOO_LATE, "key": "-"}
                await self._lease.record_in(connection, "result", "mindo", left)
            assert moves_to is not None  # noqa: S101
            await self._lease.move_in(connection, moves_to)
            return {}

        try:
            if moves_to is None:
                await self._keep("result", "mindo", result, along)
            else:
                moved = {"to": str(moves_to), "call": asked.call.id}
                await self._keep("moved", "mindo", moved, leave)
        except _Meanwhile:
            await self._result(asked.call, "not_begun", _MEANWHILE)
            return None
        return moves_to

    async def _look_for_words(self, connection: psycopg.AsyncConnection, reply: Event) -> None:
        """Raises _Meanwhile when somebody has written what the LLM had not seen when it
        gave this reply."""
        await self._lease.lock_events_in(connection)  # also those being written now
        found = await connection.execute(
            "SELECT 1 FROM task_events WHERE task_id = %s AND kind = 'reply' AND id > %s",
            (self._lease.task, reply.payload["seen"]),
        )
        if await found.fetchone() is not None:
            raise _Meanwhile

    async def _run(
        self, reply: Event, call: ToolCall, arguments: Mapping[str, Any], approved: Approved | None
    ) -> Outcome | None:
        if len(self._redactor.written(arguments, _LONGEST_ARGUMENTS + 1)) > _LONGEST_ARGUMENTS:
            await self._result(call, "refused", _TOO_MUCH)
            return None
        action: int | None = None
        may_leave = True  # until it changes something

        def may_change() -> None:
            why = self._hold_back()
            if why is not None:
                raise _HeldBack(why)

        async def begin(begun: Begun) -> None:
            nonlocal may_leave
            if begun.changes:
                may_change()
                may_leave = self._registry.interruptible(call.name)

            async def note_action(connection: psycopg.AsyncConnection) -> dict[str, Any]:
                nonlocal action
                await self._lease.look_for_stop_in(connection)
                if begun.changes:
                    if approved is None:
                        await self._look_for_words(connection, reply)
                    elif approved.number is not None and not await approvals.use_in(
                        connection, approved.number, self._lease.task, begun.fingerprint
                    ):
                        raise _HeldBack(_NOT_APPROVED)
                    action = await self._lease.begin_action_in(
                        connection, call.name, begun.fingerprint
                    )
                return {"action": action}

            intent = {
                "call": call.id,
                "tool": call.name,
                "arguments": dict(arguments),
                "changes": begun.changes,
                "what": begun.what[:_LONGEST_WHAT],
            }
            await self._keep("intent", "mindo", intent, note_action)

        async def unseen() -> None:
            async with self._lease.transaction() as connection:
                await self._look_for_words(connection, reply)

        running = self._registry.call(
            call.name,
            arguments,
            context=self._context,
            approved=None if approved is None else approved.fingerprint,
            begin=begin,
        )
        try:
            outcome = await self.unless_stopped(running, lambda: may_leave)
            if outcome.status == "needs_approval":
                may_change()
                await self._patiently(unseen)
                return outcome
        except _Meanwhile:
            await self._result(call, "not_begun", _MEANWHILE)
            return None
        except _HeldBack as error:
            await self._result(call, "refused", str(error))
            return None
        material = outcome.status in ("done", "failed")
        await self._result(
            call,
            outcome.status,
            outcome.content,
            action,
            material=material,
            worked=outcome.worked,
            maybe_done=outcome.maybe_done,
        )
        return None

    async def _result(
        self,
        call: ToolCall,
        status: str,
        content: str,
        action: int | None = None,
        *,
        material: bool = False,
        worked: bool = False,
        maybe_done: bool = False,
    ) -> None:
        result: dict[str, Any] = {"call": call.id, "status": status, "content": content}
        if material:
            result |= {"material": True, "worked": worked}
        if maybe_done:
            result["maybe_done"] = True

        async def end_action(connection: psycopg.AsyncConnection) -> dict[str, Any]:
            if action is not None:
                await self._lease.end_action_in(connection, action, result)
            return {}

        await self._keep("result", "mindo", result, end_action)

    async def _find_out(self, call: ToolCall, intent: Event, later: Sequence[ToolCall]) -> bool:
        """What became of a call that was cut off. Gives False when the requester had to be
        asked: the task waits for the answer then, and is not this worker's any more."""
        found = await self._look(intent)
        action = intent.payload["action"]
        if found.status == "done":
            content = found.content or ""
            await self._result(call, "done", content, action, material=True, worked=True)
            return True
        if found.status == "ended":
            await self._result(call, "ended", found.content or "", action)
            return True
        if found.status == "not_done":
            await self._result(call, "not_done", _NOT_DONE, action)
            return True
        await self._ask(call, intent, later)
        return False

    async def _look(self, intent: Event) -> Found:
        for tried in range(1, _LOOKS + 1):
            try:
                async with asyncio.timeout(self._look_seconds):
                    return await self._registry.find(
                        intent.payload["tool"],
                        intent.payload["arguments"],
                        intent.at,
                        context=self._context,
                    )
            except (CannotLook, TimeoutError) as error:
                _LOG.warning(
                    "task %s: what became of %s cannot be seen: %s",
                    self._lease.task,
                    intent.payload["tool"],
                    str(error)[:300] or "no answer",
                )
                if tried < _LOOKS:
                    await asyncio.sleep(self._pause * tried)
        return Found("unknown")

    async def _ask(self, call: ToolCall, intent: Event, later: Sequence[ToolCall]) -> None:
        text = messages.was_it_done(intent.payload["what"], self._question_hours)
        result = {"call": call.id, "status": "unknown", "content": _NOT_KNOWN}

        async def ask(connection: psycopg.AsyncConnection) -> dict[str, Any]:
            await self._lease.look_for_stop_in(connection)
            await self._lease.end_action_in(connection, intent.payload["action"], result)
            await self._lease.record_in(connection, "result", "mindo", result | {"key": "-"})
            for one in later:  # they were meant for when this one had gone well
                left = {"call": one.id, "status": "not_begun", "content": _NOT_BEGUN, "key": "-"}
                await self._lease.record_in(connection, "result", "mindo", left)
            found = await connection.execute(
                "SELECT conversation_id, thread_ref FROM tasks WHERE id = %s", (self._lease.task,)
            )
            where, thread = await found.fetchone() or (None, None)
            if where is None:
                _LOG.error("task %s has nowhere to ask: %s", self._lease.task, text)
            else:
                await outbox.put(
                    connection, self._redactor, where, text, thread=thread, task=self._lease.task
                )
            await self._lease.move_in(connection, TaskStatus.WAITING_ANSWER)
            return {}

        await self._keep("question", "mindo", {"text": text, "call": call.id}, ask)

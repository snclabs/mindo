"""The work on a task: plan, carry out, check, report.

The LLM decides what to do next, and mindo does it. Nothing that happens is kept in memory
alone: the work goes on from the journal and the row of the task, whoever does it.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal

import psycopg

from mindo import approvals, messages, progress
from mindo.config.model import Limits
from mindo.journal import Approved, Journal, NeedsApproval, Steered, result_numbers
from mindo.llm import LlmClient, LlmRejected, LlmUnavailable, Message, Reply, ToolSpec
from mindo.llm.calls import reply_problem
from mindo.messengers import outbox
from mindo.prompt import instructions
from mindo.queue import Lease, LeaseLost, Stopped
from mindo.redact import Redactor
from mindo.sandbox import Workspace, Workspaces
from mindo.store import Event, Store, StoreError, storable
from mindo.tasks import TaskStatus
from mindo.tools import Registry, Tool
from mindo.tools.outside import ACCESS
from mindo.words import is_answer_to_approval

_LOG = logging.getLogger(__name__)
_MOST_FAILED_CHECKS = 3
_MOST_IDLE = 3  # replies in a row that do nothing
_MOST_TROUBLE = 3
_LONGEST_CONVERSATION = 400_000  # characters
_SHORTEST_CONVERSATION = 25_000
_LONGEST_WAIT = 300.0
_LEFT_OUT = "left out here, as it was long ago; get it again if it is needed"
_LONG_ARGUMENTS = 1_000
_NO_PLAN = (
    "There is no plan yet. Call plan first, or ask when something is missing. Until then you"
    " can only read."
)
_NOT_SEEN = (
    "This was not checked: you name a result that came of this same reply, and have not seen"
    " it yet. Look at it, and call finish when it does show what you say."
)
_NOBODY_APPROVES = (
    "This needs an approval, and there is nobody here who could give it. Find a way without it,"
    " or call give_up and say what is needed."
)
_TOO_LONG_TO_APPROVE = (
    "This needs an approval, and its arguments are too long for an approver to read. Do it in"
    " smaller steps."
)
_DENIED = (
    "An approver has said no: it was not done. Do not try to get the same done in another way."
    " Go on without it, or call give_up and say so."
)
_EXPIRED = (
    "Nobody has answered whether this is approved: it was not done. Go on without it, or call"
    " give_up and say so."
)
_ASKED_BEFORE = (
    "This very call was not approved before. It is not asked for again unless somebody of the"
    " people writes that it should be."
)
_CHANGED = (
    "This is not what was approved any more: it was not done. Make the call again if it is"
    " still needed, and it is asked for anew."
)
_USE_A_TOOL = "Nobody sees what you write here. Go on with a tool: finish when it is done."
_SHORT = {"type": "string", "pattern": r"\S", "maxLength": 300}  # with something in it
_TEXT = _SHORT | {"maxLength": 20_000}
# Three of these have to fit into one message.
_PART = _SHORT | {"maxLength": 8_000}


def _tool(name: str, description: str, required: Sequence[str], **properties: Any) -> Tool:
    async def never(arguments: Mapping[str, Any], context: Any) -> Any:
        raise RuntimeError("the work on a task does this by itself")

    parameters = {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }
    return Tool(ToolSpec(name, description, parameters), "read", never)


def _some(item: Mapping[str, Any], most: int) -> dict[str, Any]:
    return {"type": "array", "items": item, "minItems": 1, "maxItems": most}


_EVIDENCE = {
    "type": "object",
    "properties": {
        "criterion": {"type": "integer", "minimum": 1},
        "results": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "why": _SHORT,
    },
    "required": ["criterion", "results", "why"],
    "additionalProperties": False,
}
# With these the LLM steers the task itself. They are in the registry so that the LLM is
# offered them and its calls are checked; what they do is done below.
STEERING = (
    _tool(
        "plan",
        "Set down what is to come of the task and how you go about it. It is shown to whoever"
        " asked. Call it again when the plan has to change.",
        ["goal", "done_criteria", "steps"],
        goal=_SHORT,
        done_criteria=_some(_SHORT, 10),
        steps=_some(_SHORT, 20),
    ),
    _tool(
        "step",
        "Say that you begin a step of the plan, or have finished it. Steps count from 1.",
        ["number", "state"],
        number={"type": "integer", "minimum": 1},
        state={"enum": ["doing", "done"]},
    ),
    _tool(
        "ask",
        "Ask whoever asked for the task one question, and wait for the answer.",
        ["question"],
        question=_SHORT | {"maxLength": 2_000},
    ),
    _tool(
        "reply",
        "Write a message to the thread of the task while you work on it.",
        ["text"],
        text=_TEXT,
    ),
    _tool(
        "finish",
        "The task is done. Give the answer or what came of it, and for every criterion the"
        " results that show that it is met. It is checked, and then reported.",
        ["report", "evidence"],
        report=_TEXT,
        evidence=_some(_EVIDENCE, 10),
    ),
    _tool(
        "give_up",
        "The task cannot be done. Say what you have done, why it does not work, and what is"
        " needed. It is reported.",
        ["done", "why", "needed"],
        done=_PART,
        why=_PART,
        needed=_PART,
    ),
)


_STEERED = frozenset(tool.spec.name for tool in STEERING)


@dataclass(frozen=True)
class _Standing:
    """The row of a task, as far as the work on it goes by it."""

    created_at: datetime
    conversation: int | None
    thread: str | None
    plan: dict[str, Any] | None
    criteria: tuple[str, ...]
    failed_checks: int
    stop: bool
    steps: int  # all that it has used
    seconds: float
    tokens: int
    steps_before: int  # of that what was used when it was let go on after a limit
    seconds_before: float
    tokens_before: int


class TaskContext:
    """What a tool gets to know of the task a call belongs to."""

    def __init__(
        self,
        task: int,
        open_workspace: Callable[[], Awaitable[Workspace]],
        transaction: Callable[[], AbstractAsyncContextManager[psycopg.AsyncConnection]],
    ) -> None:
        self.task = task
        self.transaction = transaction
        self._open = open_workspace
        self._workspace: Workspace | None = None
        self._one = asyncio.Lock()

    async def workspace(self) -> Workspace:
        """The workspace, which is opened when it is first needed."""
        async with self._one:
            if self._workspace is None:
                self._workspace = await self._open()
            return self._workspace

    async def close(self) -> None:
        if self._workspace is not None:
            workspace, self._workspace = self._workspace, None
            await workspace.close()


async def workspace_of(context: Any) -> Workspace:
    """For the tools of the workspace: that of the task the call belongs to."""
    if not isinstance(context, TaskContext):
        raise RuntimeError("this call belongs to no task")
    return await context.workspace()


def fitted(said: Sequence[Message], longest: int) -> list[Message]:
    """The conversation with the longest of what is old left out until it is no longer than
    that: first the results, each of which keeps its number, then what was written in calls.
    What people have said stays; and what has come of the last reply, which the LLM has not
    seen yet."""
    left = sum(
        len(one.content) + sum(len(call.arguments) for call in one.tool_calls) for one in said
    )
    shown = list(said)
    last = max((n for n, one in enumerate(said) if one.role == "assistant"), default=len(said))
    for place, one in enumerate(shown[:last]):
        if left <= longest:
            return shown
        short = f"{one.content[:30].partition(')')[0]}): {_LEFT_OUT}"
        if one.role == "tool" and len(one.content) > len(short):
            left -= len(one.content) - len(short)
            shown[place] = Message("tool", short, tool_call_id=one.tool_call_id)
    gone = json.dumps({"arguments": _LEFT_OUT})
    for place, one in enumerate(shown[:last]):
        if left <= longest:
            break
        calls = tuple(
            replace(call, arguments=gone) if len(call.arguments) > _LONG_ARGUMENTS else call
            for call in one.tool_calls
        )
        left -= sum(len(call.arguments) for call in one.tool_calls)
        left += sum(len(call.arguments) for call in calls)
        shown[place] = replace(one, tool_calls=calls)
    return shown


class _NowhereToAsk(Exception):
    """There is no conversation in which an approver could be asked."""


class _Work:
    """The work on one task, for as long as this worker has it."""

    def __init__(self, agent: Agent, lease: Lease) -> None:
        self._agent = agent
        self._lease = lease
        self._standing: _Standing
        self._longest = _LONGEST_CONVERSATION
        self._wait = agent.first_wait
        self.context = TaskContext(lease.task, self._open, lease.transaction)
        self._journal = Journal(
            lease,
            agent.registry,
            agent.redactor,
            context=self.context,
            pause=agent.pause,
            steers={
                "plan": self._plan,
                "step": self._step,
                "ask": self._ask,
                "reply": self._reply,
                "finish": self._finish,
                "give_up": self._give_up,
            },
            hold_back=lambda: _NO_PLAN if self._standing.plan is None else None,
            question_hours=agent.limits.question_hours,
            look_out=agent.look_out,
        )

    async def _open(self) -> Workspace:
        if self._agent.workspaces is None:
            raise RuntimeError("there are no workspaces here")
        return await self._agent.workspaces.open(
            self._lease.task, self._agent.image, self._lease.transaction
        )

    async def _look(self) -> None:
        async with self._agent.store.transaction() as connection:
            found = await connection.execute(
                "SELECT created_at, conversation_id, thread_ref, plan, done_criteria,"
                " verify_failures, stop_requested_at IS NOT NULL, steps_used, active_seconds"
                " + greatest(0, extract(epoch FROM clock_timestamp() - counted_at))::float8,"
                " tokens_used, steps_before, seconds_before, tokens_before"
                " FROM tasks WHERE id = %s",
                (self._lease.task,),
            )
            row = await found.fetchone()
        if row is None:
            raise LeaseLost(f"task {self._lease.task} is gone")
        self._standing = _Standing(row[0], row[1], row[2], row[3], tuple(row[4] or ()), *row[5:])

    async def go(self) -> None:
        """Until the task is over, or waits for somebody."""
        try:
            await self._go()
        except Stopped:
            await self.stop()

    async def _go(self) -> None:
        while True:
            await self._look()
            if self._standing.stop:
                raise Stopped
            await self._journal.read()
            approved = await self._look_at_approval()
            if approved == "waits":
                await self._lease.move(TaskStatus.WAITING_APPROVAL)
                return
            came = await self._journal.go_on(approved)
            if came in ("asked", "over"):
                return
            if isinstance(came, NeedsApproval):
                if approved and (approved.reply, approved.call) == (came.reply, came.call.id):
                    await self._journal.refuse(came.call, _CHANGED)
                elif await self._ask_approval(came):
                    return
            elif await self._is_idle() or await self._is_at_limit():
                return
            else:
                reply = await self._journal.unless_stopped(self._next())
                if reply is not None:
                    await self._journal.replied(reply)

    async def _look_at_approval(self) -> Approved | Literal["waits"] | None:
        """What has become of the approval that was asked for last. One that was not given
        is told to the LLM before anything else: the call does not run any more, whatever
        the rules have come to be since."""
        async with self._agent.store.transaction() as connection:
            last = await approvals.last_of(connection, self._lease.task)
        call = None if last is None else self._journal.open_call(last.reply, last.call)
        if last is None or call is None or self._journal.begun(call.id):
            return None
        if last.status == "pending":
            return "waits"
        if last.status == "approved":
            return Approved(last.reply, last.call, last.fingerprint, last.id)
        await self._journal.refuse(call, _DENIED if last.status == "denied" else _EXPIRED)
        return None

    async def _ask_approval(self, needed: NeedsApproval) -> bool:
        """Ask the approvers whether a call may run. Gives whether the task waits for that."""
        outcome, call = needed.outcome, needed.call
        why = ""
        if not self._agent.approvers:
            why = _NOBODY_APPROVES
        elif len(approvals.what_is_read(outcome)) > approvals.LONGEST_WHAT:
            why = _TOO_LONG_TO_APPROVE
        else:
            async with self._agent.store.transaction() as connection:
                if await approvals.was_refused(
                    connection, self._lease.task, outcome.fingerprint or ""
                ):
                    why = _ASKED_BEFORE
        if why:
            await self._journal.refuse(call, why)
            return False
        reasons = outcome.why or await self._reasons(needed.reply)

        async def ask(connection: psycopg.AsyncConnection) -> None:
            number = await approvals.ask_in(
                connection,
                self._agent.redactor,
                self._lease.task,
                needed.reply,
                call.id,
                call.name,
                outcome,
                reasons,
                approvers=self._agent.approvers,
                hours=self._agent.limits.approval_hours,
                external=call.name == ACCESS,
            )
            if number is None:
                raise _NowhereToAsk

        try:
            return await self._journal.wait_for_approval(needed, ask)
        except _NowhereToAsk:
            await self._journal.refuse(call, _NOBODY_APPROVES)
            return False

    async def _reasons(self, reply: int) -> str:
        """Why the LLM wants what it asks for, in its words: what it wrote beside the call,
        or else what it is at."""
        for event in await self._journal.read():
            if event.id == reply and event.payload["text"].strip():
                return str(event.payload["text"])
        plan = self._standing.plan or {}
        doing = [one["text"] for one in plan.get("steps", []) if one["state"] == "doing"]
        return " / ".join([str(plan.get("goal", "")), *doing])

    async def stop(self) -> None:
        """Somebody wants it to stop: call the task off, and say what was done of it."""
        async with self._lease.transaction() as connection:
            await self._lease.record_in(connection, "stopped", "mindo", {})
            so_far = await progress.so_far(connection, self._lease.task)
            await self._say(connection, messages.stopped(so_far))
            await self._lease.move_in(connection, TaskStatus.CANCELLED)

    async def _is_at_limit(self) -> bool:
        """Whether the task has used up what it may. Then it waits for somebody to say
        whether it is to go on. What a reply has asked for was done before this."""
        limits, now = self._agent.limits, self._standing
        used = [
            (now.steps - now.steps_before, limits.task_steps, messages.steps(now.steps)),
            (
                now.seconds - now.seconds_before,
                limits.task_minutes * 60,
                messages.minutes(now.seconds),
            ),
            (now.tokens - now.tokens_before, limits.task_tokens, messages.tokens(now.tokens)),
        ]
        over = [what for value, most, what in used if value >= most]
        if not over:
            return False
        async with self._lease.transaction() as connection:
            so_far = await progress.so_far(connection, self._lease.task)
            text = messages.at_limit(", ".join(over), so_far, limits.question_hours)
            await self._lease.record_in(connection, "limit", "mindo", {"text": text})
            await self._say(connection, text)
            await self._lease.move_in(connection, TaskStatus.AT_LIMIT)
        return True

    async def _is_idle(self) -> bool:
        """See to replies that do nothing. Gives True when there were too many of them, and
        the task is over."""
        events = await self._journal.read()
        idle = []
        for event in reversed(events):
            if event.kind == "llm" and not event.payload["calls"]:
                idle.append(event)
            elif event.kind != "note":
                break
        if len(idle) >= _MOST_IDLE:
            await self._fail(messages.llm_does_nothing(self._short(idle[0].payload["text"])))
            return True
        if idle and events[-1].kind != "note":
            last = idle[0].payload
            reply = Reply(Message("assistant", last["text"]), last["finish"])
            await self._journal.note(reply_problem(reply) or _USE_A_TOOL)
        return False

    def _short(self, text: str) -> str:
        return " ".join(self._agent.redactor.head(text, 300).split())

    async def _next(self) -> Reply | None:
        """What the LLM wants to be done next; None when it is away and was waited for."""
        while True:
            said = [
                Message("system", instructions(self._lease.task, self._standing.created_at)),
                *fitted(self._journal.conversation(), self._longest),
            ]
            try:
                reply = await self._agent.llm.chat(said, self._agent.registry.specs())
                self._wait = self._agent.first_wait
                return reply
            except LlmUnavailable as error:
                _LOG.warning("task %s waits for the LLM: %s", self._lease.task, error)
                asked = min(error.retry_after or 0.0, _LONGEST_WAIT)
                await asyncio.sleep(max(self._wait, asked))
                self._wait = min(self._wait * 2, _LONGEST_WAIT)
                return None
            except LlmRejected:
                # Most often there is too much of it; with less it may be taken.
                if self._longest <= _SHORTEST_CONVERSATION:
                    raise
                self._longest //= 2

    # What the LLM does with the task itself.

    async def _say(self, connection: psycopg.AsyncConnection, text: str) -> None:
        where = self._standing.conversation
        if where is None:
            _LOG.error("task %s has nowhere to say: %s", self._lease.task, self._short(text))
            return
        await outbox.put(
            connection,
            self._agent.redactor,
            where,
            text,
            thread=self._standing.thread,
            task=self._lease.task,
        )

    def _as_kept(self, text: str) -> str:
        """The text as it comes back from the database, so that the two can be compared."""
        return storable(self._agent.redactor.text(text))

    async def _plan(self, given: Mapping[str, Any]) -> Steered:
        before = self._standing.plan or {}
        goal, *criteria = (self._as_kept(one) for one in (given["goal"], *given["done_criteria"]))
        stood: dict[str, list[str]] = {}  # the same step may be there more than once
        for one in before.get("steps", []):
            stood.setdefault(one["text"], []).append(one["state"])
        steps = []
        for step in map(self._as_kept, given["steps"]):
            states = stood.get(step) or ["left"]
            steps.append({"text": step, "state": states.pop(0)})
        plan = {"goal": goal, "steps": steps}
        new = before.get("goal") != plan["goal"] or list(self._standing.criteria) != criteria

        async def note(connection: psycopg.AsyncConnection) -> None:
            await self._agent.store.plan_in(connection, self._lease.task, plan, criteria)
            if new:
                shown = messages.the_plan(goal, criteria, [one["text"] for one in steps])
                await self._say(connection, shown)
            self._standing = replace(self._standing, plan=plan, criteria=tuple(criteria))

        return Steered("done", "The plan is set down. Go on with the first step.", note)

    async def _step(self, given: Mapping[str, Any]) -> Steered:
        plan = self._standing.plan
        number = int(given["number"])  # 1.0 is a whole number to JSON too
        if plan is None or number > len(plan["steps"]):
            return Steered("refused", "There is no such step in the plan.")

        async def note(connection: psycopg.AsyncConnection) -> None:
            plan["steps"][number - 1]["state"] = given["state"]
            await self._agent.store.plan_in(connection, self._lease.task, plan)

        return Steered("done", f"Step {number} is {given['state']}.", note)

    async def _ask(self, given: Mapping[str, Any]) -> Steered:
        if self._standing.conversation is None:
            why = "There is nobody to ask. Decide it yourself, or call give_up."
            return Steered("refused", why)

        async def ask(connection: psycopg.AsyncConnection) -> None:
            hours = self._agent.limits.question_hours
            await self._say(connection, messages.a_question(given["question"], hours))

        said = "It was asked. The answer comes below."
        return Steered("done", said, ask, TaskStatus.WAITING_ANSWER)

    async def _reply(self, given: Mapping[str, Any]) -> Steered:
        if is_answer_to_approval(given["text"]):
            return Steered("forbidden", "mindo does not write what an approver would answer.")

        async def say(connection: psycopg.AsyncConnection) -> None:
            await self._say(connection, given["text"])

        return Steered("done", "It is sent.", say)

    def _evidence(
        self, given: Mapping[str, Any], events: Sequence[Event]
    ) -> tuple[dict[int, list[str]], bool]:
        """What is amiss with the evidence that the task is done, by the criterion; and
        whether some of it is a result that the LLM has not even seen."""
        numbers = result_numbers(events)
        results = {numbers[event.id]: event for event in events if event.kind == "result"}
        # Whatever became of it: one that was refused or cut off is no reason to go without.
        called = [
            one["name"] for event in events if event.kind == "llm" for one in event.payload["calls"]
        ]
        used_tools = any(name not in _STEERED for name in called)
        answers = [event.id for event in events if event.kind == "reply"]
        asked = [
            event.id
            for event in events
            if event.kind == "question"
            or (event.kind == "moved" and event.payload["to"] == TaskStatus.WAITING_ANSWER)
        ]
        shown: dict[int, list[str]] = {}
        for one in given["evidence"]:
            named = [str(name).strip().upper() for name in one["results"]]
            shown.setdefault(int(one["criterion"]), []).extend(named)
        unseen = False
        problems: dict[int, list[str]] = {}
        for number, criterion in enumerate(self._standing.criteria, 1):
            named = shown.get(number, [])
            amiss = problems.setdefault(number, [])
            if number not in shown:
                amiss.append(f"Criterion {number} ({criterion}) has no evidence.")
            elif not named and used_tools:
                amiss.append(f"Criterion {number} ({criterion}) names no result.")
            for name in named:
                result = results.get(name)
                if result is None:
                    amiss.append(f"There is no result {name[:20]}.")
                    continue
                unseen = unseen or result.id > self._journal.seen
                # What nobody could tell, somebody was asked about, and has answered. What
                # the answer says is for the LLM to read.
                unsure = result.payload["status"] == "unknown" or result.payload.get("maybe_done")
                told = unsure and any(
                    result.id < question < answer <= self._journal.seen
                    for question in asked
                    for answer in answers
                )
                if not result.payload.get("worked") and not told:
                    amiss.append(f"{name} does not show that anything went well.")
        return {number: amiss for number, amiss in problems.items() if amiss}, unseen

    async def _finish(self, given: Mapping[str, Any]) -> Steered:
        if self._standing.plan is None:
            return Steered("refused", _NO_PLAN)
        lacking, unseen = self._evidence(given, await self._journal.read())
        if unseen:
            return Steered("not_begun", _NOT_SEEN)
        if not lacking:
            why = {int(one["criterion"]): one["why"] for one in given["evidence"]}
            checked = [(one, why[n]) for n, one in enumerate(self._standing.criteria, 1)]

            async def report(connection: psycopg.AsyncConnection) -> None:
                await self._say(connection, messages.finished(given["report"], checked))

            return Steered("done", "It is reported.", report, TaskStatus.DONE)
        failed = self._standing.failed_checks + 1
        problems = " ".join(one for amiss in lacking.values() for one in amiss)
        said = f"It is not shown to be done. {problems}"

        async def count(connection: psycopg.AsyncConnection) -> None:
            await connection.execute(
                "UPDATE tasks SET verify_failures = %s, updated_at = clock_timestamp()"
                " WHERE id = %s",
                (failed, self._lease.task),
            )
            self._standing = replace(self._standing, failed_checks=failed)

        if failed < _MOST_FAILED_CHECKS:
            return Steered("refused", f"{said} Put it right and call finish again.", count)

        async def fail(connection: psycopg.AsyncConnection) -> None:
            await count(connection)
            of_these = [self._standing.criteria[number - 1] for number in lacking]
            await self._say(connection, messages.not_shown_to_be_done(given["report"], of_these))

        return Steered("refused", said, fail, TaskStatus.FAILED)

    async def _give_up(self, given: Mapping[str, Any]) -> Steered:
        async def report(connection: psycopg.AsyncConnection) -> None:
            text = messages.failed(given["done"], given["why"], given["needed"])
            await self._say(connection, text)

        return Steered("done", "It is reported.", report, TaskStatus.FAILED)

    async def _fail(self, why: str) -> None:
        """End the task, as mindo itself cannot go on with it."""
        async with self._lease.transaction() as connection:
            await self._lease.record_in(connection, "failed", "mindo", {"text": why})
            so_far = await progress.so_far(connection, self._lease.task)
            await self._say(connection, messages.failed(so_far, why, None))
            await self._lease.move_in(connection, TaskStatus.FAILED)

    async def trouble(self, error: Exception) -> None:
        """Something went wrong that nobody has thought of. The work is taken up again, but
        not for ever."""
        said = self._short(f"{type(error).__name__}: {error}")
        _LOG.error("the work on task %s was broken off: %s", self._lease.task, said)
        await self._look()
        if isinstance(error, StoreError) and not error.refused:
            await self._lease.let_go()  # the database was away, and is there again
            return
        before = 0
        for event in reversed(await self._journal.read()):
            if event.kind != "trouble":
                break
            before += 1
        if before + 1 >= _MOST_TROUBLE or isinstance(error, LlmRejected):
            await self._fail(messages.mindo_is_in_trouble(said))
            return
        await self._lease.record("trouble", "mindo", {"text": said})
        await self._lease.let_go()


class Agent:
    """Works on tasks. One for a whole worker."""

    def __init__(
        self,
        store: Store,
        registry: Registry,
        redactor: Redactor,
        llm: LlmClient,
        workspaces: Workspaces | None = None,
        *,
        limits: Limits | None = None,
        image: str = "mindo-sandbox",
        pause: float = 1.0,
        first_wait: float = 5.0,
        look_out: float = 2.0,
        approvers: Collection[str] = (),
    ) -> None:
        """The tools in STEERING have to be in the registry. approvers are the names of the
        people who may approve."""
        self.approvers = tuple(approvers)
        self.store = store
        self.registry = registry
        self.redactor = redactor
        self.llm = llm
        self.workspaces = workspaces
        self.limits = limits or Limits()
        self.image = image
        self.pause = pause
        self.first_wait = first_wait
        self.look_out = look_out

    async def work(self, lease: Lease) -> None:
        """Take a task on, until it is over, waits for somebody, or is not ours any more."""
        work = _Work(self, lease)
        try:
            async with lease.hold():
                try:
                    await work.go()
                except LeaseLost:
                    raise
                except Exception as error:
                    try:
                        await work.trouble(error)
                    except Stopped:
                        await work.stop()
        except LeaseLost as error:
            _LOG.warning("%s", error)
        except StoreError as error:
            # Not even that could be noted: the database is away. Once it is there again the
            # task is taken up from its journal.
            _LOG.error("the work on task %s was broken off: %s", lease.task, error)
        except asyncio.CancelledError:
            await asyncio.shield(self._let_go(lease))
            raise
        finally:
            await asyncio.shield(self._close(work))

    async def _let_go(self, lease: Lease) -> None:
        try:
            await lease.let_go()
        except (LeaseLost, StoreError) as error:
            _LOG.warning("task %s is not let go: %s", lease.task, error)

    async def _close(self, work: _Work) -> None:
        try:
            await work.context.close()
        except Exception as error:  # the next one to open it clears it away
            _LOG.warning("a workspace is not closed: %s", error)

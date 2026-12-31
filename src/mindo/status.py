"""How it stands with mindo: what is connected, what is worked on, what waits, what is wrong."""

import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import groupby
from typing import Any

from mindo.config import Config
from mindo.store import Store, StoreError
from mindo.tasks import UNFINISHED, WAITING, TaskStatus

# A service that has not been heard of for this long is taken for stopped.
SILENT_AFTER = timedelta(seconds=60)
# What was last checked longer ago is not known to be so now.
STALE_AFTER = timedelta(minutes=15)
RECENT = timedelta(days=7)
# The entries of the audit log that tell of something that went wrong.
PROBLEM_KINDS = (
    "unreachable",
    "llm_switched",
    "mode_switched",
    "record_failed",
    "send_failed",
    "executor_refused",
)
CONNECTED = "connected"
_NOT_CHECKED = "not checked yet"
_UNKNOWN = "unknown"
_MOST = 20
_LONGEST = 100


@dataclass(frozen=True)
class Item:
    """One thing that is registered in the configuration."""

    kind: str
    name: str
    status: str = _NOT_CHECKED
    detail: str | None = None
    mode: str | None = None  # of a messenger: how it is reached


@dataclass(frozen=True)
class TaskLine:
    number: int
    kind: str
    status: str
    requester: str
    title: str | None
    since: datetime


@dataclass(frozen=True)
class ApprovalLine:
    number: int
    what: str
    task: int | None
    since: datetime


@dataclass(frozen=True)
class Trouble:
    at: datetime
    text: str


@dataclass(frozen=True)
class Overview:
    now: datetime
    items: list[Item]
    services: dict[str, datetime] = field(default_factory=dict)  # when each was last heard of
    # Of each, the first ones; how many there are in all is in totals.
    tasks: dict[str, list[TaskLine]] = field(default_factory=dict)
    approvals: list[ApprovalLine] = field(default_factory=list)
    troubles: list[Trouble] = field(default_factory=list)
    totals: dict[str, int] = field(default_factory=dict)

    @property
    def cut_off(self) -> bool:
        """Whether there are messengers and none of them is connected."""
        messengers = [item for item in self.items if item.kind == "messenger"]
        return bool(messengers) and all(item.status != CONNECTED for item in messengers)


def _group(status: str) -> str:
    if status == TaskStatus.RUNNING:
        return "In progress"
    return "Waiting" if status in WAITING else "Queued"


def _registered(config: Config) -> Iterator[tuple[str, Any]]:
    kinds: dict[str, list[Any]] = {
        "messenger": config.messengers,
        "llm": config.llm,
        "mcp": config.mcp_servers,
        "api": config.apis,
        "resource": config.resources,
        "executor": config.executors,
    }
    for kind, entries in kinds.items():
        for entry in entries:
            yield kind, entry


async def overview(store: Store, config: Config) -> Overview:
    """How it stands, as the services have written it down."""
    async with store.transaction() as connection:

        async def rows(statement: str, *values: Any) -> list[Any]:
            found = await connection.execute(statement.encode(), values)
            return await found.fetchall()

        if (await rows("SELECT to_regclass('heartbeats')"))[0][0] is None:
            raise StoreError("the database is empty: mindo has not been started with it yet")
        now = (await rows("SELECT now()"))[0][0]
        services = dict(await rows("SELECT role, max(at) FROM heartbeats GROUP BY role"))
        known = {
            (kind, name): (status, detail, checked)
            for kind, name, status, detail, checked in await rows(
                "SELECT kind, name, status, left(detail, 1000), checked_at FROM registry_status"
            )
        }
        reached = {
            name: (mode, status, reason)
            for name, mode, status, reason in await rows(
                "SELECT messenger, mode, status, reason FROM connections"
            )
        }
        tasks: dict[str, list[TaskLine]] = {}
        totals: dict[str, int] = {}
        for title, statuses in groupby(UNFINISHED, _group):
            found = await rows(
                "SELECT t.id, t.kind, t.status, t.requester_key, left(m.body, 1000),"
                " t.created_at, count(*) OVER () FROM tasks t"
                " LEFT JOIN messages m ON m.id = t.request_message_id"
                " WHERE t.status = ANY(%s) ORDER BY t.id LIMIT %s",
                [str(one) for one in statuses],
                _MOST,
            )
            tasks[title] = [TaskLine(*row[:-1]) for row in found]
            totals[title] = found[0][-1] if found else 0
        approvals = await rows(
            "SELECT number, left(what, 1000), task_id, requested_at, count(*) OVER ()"
            " FROM approvals WHERE status = 'pending' ORDER BY number LIMIT %s",
            _MOST,
        )
        totals["approvals"] = approvals[0][-1] if approvals else 0
        since = now - RECENT
        # What is still open comes first and is not pushed out by what happens often.
        still_open = await rows(
            "SELECT opened_at, CASE status WHEN 'open' THEN 'open incident: '"
            " ELSE 'incident handed over: ' END || watch_name, count(*) OVER ()"
            " FROM incidents WHERE status <> 'resolved' ORDER BY opened_at DESC LIMIT %s",
            _MOST,
        )
        failed = await rows(
            "SELECT updated_at, 'task ' || id || ' failed', count(*) OVER () FROM tasks"
            " WHERE status = %s AND updated_at > %s ORDER BY updated_at DESC LIMIT %s",
            str(TaskStatus.FAILED),
            since,
            _MOST,
        )
        noted = await rows(
            "SELECT max(at), concat_ws(': ', replace(kind, '_', ' '), subject, why)"
            " || CASE WHEN count(*) > 1 THEN ' (' || count(*) || ' times)' ELSE '' END,"
            " count(*) OVER () FROM (SELECT *, left(detail ->> 'reason', 1000) AS why"
            " FROM audit_log WHERE kind = ANY(%s) AND at > %s) AS one"
            " GROUP BY kind, subject, why ORDER BY max(at) DESC LIMIT %s",
            list(PROBLEM_KINDS),
            since,
            _MOST,
        )
        totals["troubles"] = sum(one[0][-1] for one in (still_open, failed, noted) if one)
        passed = sorted([*failed, *noted], key=lambda row: row[0], reverse=True)
        troubles = [Trouble(*row[:-1]) for row in [*still_open, *passed]][:_MOST]
    # What a gateway that has stopped wrote last is not how it is now.
    gateway = services.get("gateway")
    silent = gateway is None or now - gateway > SILENT_AFTER
    items = []
    for kind, entry in _registered(config):
        name = entry.name
        if kind == "messenger" and name in reached:
            mode, status, reason = reached[name]
            if silent:
                before = f"{status}: {reason}" if reason else status
                status, reason = _UNKNOWN, f"the gateway is not running; it was {before}"
            items.append(Item(kind, name, status, reason, mode or entry.mode))
        elif kind != "messenger" and (kind, name) in known:
            status, reason, checked = known[kind, name]
            if now - checked > STALE_AFTER:
                before = f"{status}: {reason}" if reason else status
                status = _UNKNOWN
                reason = f"{_ago(checked, now)} ago it was {before}"
            items.append(Item(kind, name, status, reason))
        else:
            items.append(Item(kind, name, mode=getattr(entry, "mode", None)))
    return Overview(
        now,
        items,
        services,
        tasks,
        [ApprovalLine(*row[:-1]) for row in approvals],
        troubles,
        totals,
    )


def _line(text: str | None) -> str:
    """The text on one line that is not too long, without what would steer a terminal."""
    seen = (text or "")[: 20 * _LONGEST]
    shown = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c for c in seen)
    shown = "".join(c for c in shown if unicodedata.category(c) not in ("Cf", "Cs"))
    shown = " ".join(shown.split())
    return shown if len(shown) <= _LONGEST else shown[: _LONGEST - 1] + "…"


def _ago(then: datetime, now: datetime) -> str:
    seconds = max(0, int((now - then).total_seconds()))
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def render(seen: Overview) -> str:
    """The overview as text for a terminal."""
    lines = ["Services"]
    for role in ("gateway", "worker", "scheduler", "egress-proxy"):
        at = seen.services.get(role)
        if at is None:
            lines.append(f"  {role:<12} not started")
        elif seen.now - at > SILENT_AFTER:
            lines.append(f"  {role:<12} not running (last heard of {_ago(at, seen.now)} ago)")
        else:
            lines.append(f"  {role:<12} running")
    lines += ["", "Registered"]
    for item in seen.items:
        mode = f" by {item.mode}" if item.mode else ""
        detail = f" ({_line(item.detail)})" if item.detail else ""
        lines.append(f"  {item.kind:<12} {_line(item.name)}: {_line(item.status)}{mode}{detail}")
    waiting = [str(one) for one in WAITING]

    def more(of: str, shown: Sequence[Any]) -> list[str]:
        left = seen.totals.get(of, 0) - len(shown)
        return [f"  and {left} more"] if left > 0 else []

    for title, tasks in seen.tasks.items():
        lines += ["", f"{title}: {seen.totals[title]}"]
        for task in tasks:
            why = f" [{task.status.replace('_', ' ')}]" if task.status in waiting else ""
            what = _line(task.title) or task.kind
            lines.append(
                f"  #{task.number}{why} {what} — {_line(task.requester)},"
                f" {_ago(task.since, seen.now)} ago"
            )
        lines += more(title, tasks)
    lines += ["", f"Waiting for approval: {seen.totals.get('approvals', 0)}"]
    for approval in seen.approvals:
        of = f" (task #{approval.task})" if approval.task is not None else ""
        lines.append(
            f"  {approval.number}: {_line(approval.what)}{of}, {_ago(approval.since, seen.now)} ago"
        )
    lines += more("approvals", seen.approvals)
    lines += ["", f"Recent problems: {seen.totals.get('troubles') or 'none'}"]
    lines += [f"  {_ago(one.at, seen.now)} ago: {_line(one.text)}" for one in seen.troubles]
    lines += more("troubles", seen.troubles)
    return "\n".join(lines) + "\n"

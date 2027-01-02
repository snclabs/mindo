"""What a tool is to the execution layer, and what calling one gives back."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from mindo.config.model import ActionClass
from mindo.llm.base import ToolSpec
from mindo.redact import Redactor

Reversible = Literal["yes", "no", "unknown"]
Decision = Literal["allow", "approval", "forbidden"]
Status = Literal["done", "failed", "needs_approval", "forbidden", "unknown_tool"]
# A tool's work: it is given the arguments and whatever the caller passes along about the
# task the call belongs to.
Run = Callable[[Mapping[str, Any], Any], Awaitable[Any]]
# For a tool whose class depends on what it is asked to do (a message to a registered
# conversation, or to any other).
Rule = Callable[[Mapping[str, Any], Any], ActionClass]


class Unsuccessful(dict[str, Any]):
    """What a tool gives back when it did not get done what it was called for, though it has
    something to tell: a command that failed, an address that answered with an error. Only
    the tool knows that for certain; nobody is to guess it from the words."""


class MaybeDone(Unsuccessful):
    """The same, where the tool cannot tell: what it was to change may have been changed all
    the same. No answer came, or one that says nothing of it."""


@dataclass(frozen=True)
class Found:
    """What became of a call that was cut off in the middle, as its target tells. One that
    was ended has done some of its work at most, and does no more."""

    status: Literal["done", "not_done", "ended", "unknown"]
    content: Any = None


# For a tool that changes something: looks at the target for what became of a call with
# these arguments that was begun at that time. It changes nothing itself. "not_done" says
# that it will not come to pass any more either: a call that may still be under way there
# is "unknown".
Find = Callable[[Mapping[str, Any], Any, datetime], Awaitable[Found]]


@dataclass(frozen=True)
class Begun:
    """A call that is allowed and is about to run."""

    changes: bool  # whether it may change anything; only what is registered as read does not
    fingerprint: str
    what: str


Begin = Callable[[Begun], Awaitable[None]]


@dataclass(frozen=True)
class Tool:
    """A tool as registered: what the LLM is told of it, its action class, and its work.

    The work gives back what it has, as it is. Hiding the secrets in it and shortening it
    is done by the registry, in one place for every tool. A tool that knows of a secret
    the registry may not know (a key in the form it is sent in) brings a redactor for it.
    """

    spec: ToolSpec
    action_class: ActionClass
    run: Run
    reversible: Reversible = "unknown"
    rule: Rule | None = None
    redactor: Redactor | None = None
    find: Find | None = None
    # Whether it may be cut off when somebody wants the task to stop, though it changes
    # something: what that is stays with mindo, where it can be looked at. A call that only
    # reads may always be.
    interruptible: bool = False
    # The argument in which the LLM says why. It is no part of what is approved, and is shown
    # as the words of the LLM.
    reason: str | None = None


@dataclass(frozen=True)
class Outcome:
    """What a call came to. The content is for the LLM; secrets are hidden in it.

    Where approval is needed, the fingerprint says exactly which call it would be for and
    what describes that call for the approver, in words the LLM did not write.
    """

    status: Status
    content: str
    fingerprint: str | None = None
    what: str | None = None
    why: str | None = None  # in the words of the LLM
    reversible: Reversible | None = None
    worked: bool = False  # whether the tool ran, and got done what it was called for
    maybe_done: bool = False  # whether it may have changed something though it did not work

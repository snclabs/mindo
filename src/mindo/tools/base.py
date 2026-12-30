"""What a tool is to the execution layer, and what calling one gives back."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from mindo.config.model import ActionClass
from mindo.llm.base import ToolSpec

Reversible = Literal["yes", "no", "unknown"]
Decision = Literal["allow", "approval", "forbidden"]
Status = Literal["done", "failed", "needs_approval", "forbidden", "unknown_tool"]
# A tool's work: it is given the arguments and whatever the caller passes along about the
# task the call belongs to.
Run = Callable[[Mapping[str, Any], Any], Awaitable[Any]]
# For a tool whose class depends on what it is asked to do (a message to a registered
# conversation, or to any other).
Rule = Callable[[Mapping[str, Any], Any], ActionClass]


@dataclass(frozen=True)
class Tool:
    """A tool as registered: what the LLM is told of it, its action class, and its work."""

    spec: ToolSpec
    action_class: ActionClass
    run: Run
    reversible: Reversible = "unknown"
    rule: Rule | None = None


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
    reversible: Reversible | None = None

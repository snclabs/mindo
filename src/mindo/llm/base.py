"""What an LLM client takes and gives, whatever the format of its API."""

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

Role = Literal["system", "user", "assistant", "tool"]
# Why the LLM could not be used: each kind is tried again in its own way.
Unavailable = Literal["auth", "timeout", "server", "rate", "network", "bad_reply"]


@dataclass(frozen=True)
class ToolSpec:
    """A tool the LLM may call: its name, what it does, and the JSON Schema of its arguments."""

    name: str
    description: str
    parameters: Mapping[str, Any]


@dataclass(frozen=True)
class ToolCall:
    """A call the LLM asked for. The arguments are the text it wrote, not checked yet."""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class Message:
    """One turn of a conversation. A message of the role "tool" answers the call it names."""

    role: Role
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None


@dataclass(frozen=True)
class Reply:
    """What the LLM answered: its message, why it stopped, and what the call cost."""

    message: Message
    finish: str
    input_tokens: int | None = None
    output_tokens: int | None = None


def _not_json(word: str) -> Any:
    raise ValueError(f"{word} is not JSON")


def _finite(digits: str) -> float:
    number = float(digits)
    if not math.isfinite(number):
        raise ValueError("a number is too large")
    return number


def read_arguments(text: str) -> Any:
    """The JSON value that the arguments of a call are. ValueError when they are not JSON.

    Python reads NaN, the infinities and numbers too large to hold; JSON has none of them.
    No text at all stands for no arguments, an empty object.
    """
    if not text.strip():
        return {}
    return json.loads(text, parse_constant=_not_json, parse_float=_finite)


class LlmError(Exception):
    """A call to the LLM that gave no reply."""


class LlmUnavailable(LlmError):
    """The LLM could not be reached or did not answer properly; a later try may work."""

    def __init__(self, kind: Unavailable, detail: str, retry_after: float | None = None) -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.retry_after = retry_after


class LlmRejected(LlmError):
    """The LLM refused the request itself; sending the same request again will not help."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"refused with status {status}: {detail}")
        self.status = status
        self.detail = detail


class LlmClient(Protocol):
    async def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> Reply:
        """Send the conversation and the tools on offer; give the LLM's reply."""
        ...

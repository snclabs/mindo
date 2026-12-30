"""The rules that decide whether a tool call may run. The LLM has no say in them.

A decision comes from the action class the operator registered for the tool, or from the
rule built into the tool. Neither reads what the LLM said about the call.
"""

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from mindo.config.model import ActionClass, ActionRule, ActionSetting
from mindo.tools.base import Decision, Reversible, Tool

_DECISIONS: dict[str, Decision] = {
    "read": "allow",
    "write": "allow",
    "approval": "approval",
    "forbidden": "forbidden",
}


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(f"{type(value).__name__} is not JSON")


def decide(tool: Tool, arguments: Mapping[str, Any], context: Any = None) -> Decision:
    """Whether this call may run, needs approval first, or is forbidden.

    A class that is none of the four, or a rule that fails, never means "go ahead": the
    call then needs approval, and stays forbidden if the tool is registered as forbidden.
    """
    unsure: Decision = "forbidden" if tool.action_class == "forbidden" else "approval"
    action_class: Any = tool.action_class
    if tool.rule is not None:
        try:
            action_class = tool.rule(arguments, context)
        except Exception:
            return unsure
    return _DECISIONS.get(action_class, unsure) if isinstance(action_class, str) else unsure


def fingerprint(name: str, arguments: Mapping[str, Any]) -> str:
    """What identifies a call: the same for the same tool and arguments, however written.

    An approval is given for a fingerprint, so a call that differs in anything (another
    value, another kind of value, one argument more) is another call.
    """
    written = json.dumps(
        [name, arguments], sort_keys=True, separators=(",", ":"), allow_nan=False, default=_plain
    )
    return hashlib.sha256(written.encode("ascii")).hexdigest()


def describe(name: str, arguments: Mapping[str, Any]) -> str:
    """The call in words for an approver: the tool and all of its arguments as they are.

    Characters that do not show, or that change the direction of the text, are written as
    escapes, so that what the approver reads is what will run.
    """
    written = json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=_plain)
    text = f"{name} {written}"
    return "".join(char if char.isprintable() else f"\\u{ord(char):04x}" for char in text)


def registered_class(
    default: ActionClass, settings: Mapping[str, ActionSetting], key: str
) -> tuple[ActionClass, Reversible]:
    """The action class the operator registered for one tool or endpoint, and whether
    its effect can be undone.

    What is written for the tool itself goes first, then what is written for its server
    or API. Where nothing is written, the configuration makes that "approval".
    """
    written = settings.get(key)
    if written is None:
        return default, "unknown"
    if isinstance(written, ActionRule):
        return written.action_class, written.reversible or "unknown"
    return written, "unknown"

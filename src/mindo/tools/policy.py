"""The rules that decide whether a tool call may run. The LLM has no say in them.

A decision comes from the action class the operator registered for the tool, or from the
rule built into the tool. Neither reads what the LLM said about the call.
"""

import hashlib
import json
import unicodedata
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
# Characters that take no room or look like a space though they count as letters or
# symbols: the ones Unicode says to ignore when showing text, and the blank of Braille.
_UNSEEN = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x2800, 0x2800),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(f"{type(value).__name__} is not JSON")


def as_written(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments as their JSON says: plain values, read once.

    Raises when they are not an object of JSON values. Arguments that only look alike
    (the key 1 and the key "1", a tuple and a list) come out as the one thing they are
    written as, so a fingerprint cannot stand for two calls.
    """
    written = json.dumps(arguments, allow_nan=False, default=_plain)
    read = json.loads(written)
    if not isinstance(read, dict):
        raise TypeError("the arguments are not an object")
    return read


def class_of(tool: Tool, arguments: Mapping[str, Any], context: Any = None) -> ActionClass:
    """The action class of this very call.

    A tool registered as forbidden is forbidden, whatever its rule says. For any other
    tool its rule, if it has one, decides for this call. A class that is none of the
    four, or a rule that fails, never means "go ahead": the call then needs approval.
    """
    if tool.action_class == "forbidden":
        return "forbidden"
    action_class: ActionClass = tool.action_class
    if tool.rule is not None:
        try:
            action_class = tool.rule(arguments, context)
        except Exception:
            return "approval"
    # A rule may give anything, whatever it says it gives.
    if type(action_class) is not str or action_class not in _DECISIONS:
        return "approval"
    return action_class


def decide(tool: Tool, arguments: Mapping[str, Any], context: Any = None) -> Decision:
    """Whether this call may run, needs approval first, or is forbidden."""
    return _DECISIONS[class_of(tool, arguments, context)]


def fingerprint(name: str, arguments: Mapping[str, Any]) -> str:
    """What identifies a call: the same for the same tool and arguments, however written.

    An approval is given for a fingerprint, so a call that differs in anything (another
    value, another kind of value, one argument more) is another call.
    """
    written = json.dumps(
        [name, arguments], sort_keys=True, separators=(",", ":"), allow_nan=False, default=_plain
    )
    return hashlib.sha256(written.encode("ascii")).hexdigest()


def _shows(char: str, before: str) -> bool:
    """Whether the character can be seen for what it is where it stands.

    before is what was put out just ahead of it: a character as it is, or an escape.
    """
    code = ord(char)
    if not char.isprintable() or any(first <= code <= last for first, last in _UNSEEN):
        return False
    if unicodedata.category(char) in ("Mn", "Me"):
        # A mark that is drawn onto what stands before it. It belongs to the writing of
        # many languages; on a digit, a Latin letter or an escape it changes what one
        # reads.
        return bool(before) and not before.isascii()
    return True


def describe(name: str, arguments: Mapping[str, Any]) -> str:
    """The call in words for an approver: the tool and all of its arguments as they are.

    Characters that do not show, that change the direction of the text, or that are
    drawn over an ASCII character are written as escapes, so that what the approver
    reads is what will run.
    """
    written = json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=_plain)
    return plainly(f"{name} {written}")


def plainly(text: str) -> str:
    """The text with everything written out that does not show for what it is."""
    if text.isascii() and text.isprintable():
        return text  # nothing in it to write out: most calls
    shown: list[str] = []
    for char in text:
        if _shows(char, shown[-1] if shown else ""):
            shown.append(char)
        else:
            code = ord(char)
            shown.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
    return "".join(shown)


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

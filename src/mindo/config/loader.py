"""Loading the configuration: read, check the shape, check what refers to what.

A message never repeats text from the file unless that text is a setting name or one
plain word. Anything else may be a piece of a secret typed into the file by mistake,
which YAML can read as a key, a name or part of another value; it is pointed at by
where it is written instead.
"""

import functools
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from mindo.config.model import Config, Target, setting_names, settings_chosen_by_type
from mindo.config.problems import ConfigError, Problem
from mindo.config.text import Document, read_yaml
from mindo.config.values import host_of

_PLAIN_MESSAGES = {
    "missing": "is required",
    "extra_forbidden": "is not a known key",
    # The validator's own text for these two quotes the value it was given.
    "union_tag_invalid": "has a type that is not known",
    "union_tag_not_found": "needs a type",
}
_SETTING_NAMES = setting_names()
_CHOSEN_BY_TYPE = settings_chosen_by_type()
# What a mistyped setting name can look like: one word, nothing YAML would have split.
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}")
# One plain word: the only text from the file, besides setting names, that is repeated.
_PLAIN = re.compile(r"[\w.-]{1,60}")
MOST_PROBLEMS_REPORTED = 200


def _at(where: str, place: str | None) -> str:
    return f"{where} ({place})" if place is not None else where


def _steps(
    location: Sequence[int | str], document: Document
) -> Iterator[tuple[int | str, Any, Any]]:
    """The real steps of a location, each as (part, what it is taken from, what it leads to).

    A validator's location also carries labels for the alternatives of a union. They are
    not steps and are left out. For a setting whose shape is chosen by its "type" key, the
    label comes once, right after the setting, and can look like one of the chosen shape's
    own keys (as "tool" does); it is told apart by that position.
    """
    node: Any = document.data
    label_due = False
    last = len(location) - 1
    for position, part in enumerate(location):
        if isinstance(part, int):
            item = node[part] if isinstance(node, list) and 0 <= part < len(node) else None
            yield part, node, item
            node, label_due = item, False
        elif label_due and isinstance(node, dict) and node.get("type") == part:
            label_due = False
        elif isinstance(node, dict) and part in node:
            yield part, node, node[part]
            node, label_due = node[part], part in _CHOSEN_BY_TYPE
        elif position == last and part in _SETTING_NAMES:
            yield part, node, None  # a required setting that is missing
            node = None
        # Anything else is a label for an alternative of a union: not a step.


def _where(location: Sequence[int | str], document: Document) -> str:
    """Turn a location such as ("llm", 0, "token") into "llm[main].token".

    A key that is not a setting name (an environment variable's or a tool's name, or
    text YAML took for a key) is shown as where it is written, e.g. "env[line 12]".
    A list item shows its name when that is one plain word, and its position otherwise.
    """
    text = ""
    for part, parent, child in _steps(location, document):
        if isinstance(part, int):
            name = child.get("name") if isinstance(child, dict) else None
            text += f"[{name if isinstance(name, str) and _PLAIN.fullmatch(name) else part}]"
        elif part in _SETTING_NAMES:
            text += f".{part}" if text else part
        else:
            text += f"[{document.place_of(parent, part) or 'an entry'}]"
    return text or "file"


def _node_at(location: Sequence[int | str], document: Document) -> Any:
    """The part of the file's data a location leads to."""
    node: Any = document.data
    for _part, _parent, child in _steps(location, document):
        node = child
    return node


def _edits(one: str, other: str) -> int:
    """How many slips of the hand apart two words are.

    A slip is a character left out, added or replaced, or two neighbours swapped.
    """
    rows = [list(range(len(other) + 1))]
    for i, a in enumerate(one, start=1):
        row = [i]
        for j, b in enumerate(other, start=1):
            cost = min(rows[-1][j] + 1, row[j - 1] + 1, rows[-1][j - 1] + (a != b))
            if i > 1 and j > 1 and a == other[j - 2] and one[i - 2] == b:
                cost = min(cost, rows[-2][j - 2] + 1)
            row.append(cost)
        rows.append(row)
    return rows[-1][-1]


@functools.lru_cache(maxsize=1024)
def _setting_meant(key: str) -> str | None:
    """The setting a mistyped key most likely stands for, or None when none is near."""
    if len(key) < 3 or not _WORD.fullmatch(key):
        return None
    allowed = 1 if len(key) <= 4 else 2
    near = [
        (edits, abs(len(name) - len(key)), name)
        for name in _SETTING_NAMES
        if abs(len(name) - len(key)) <= allowed and (edits := _edits(key, name)) <= allowed
    ]
    # The fewest slips first, then a word of the same length (a swap or a wrong letter is
    # a likelier slip than a letter left out).
    return min(near)[2] if near else None


def _unknown_key(location: Sequence[int | str], document: Document) -> Problem:
    key = str(location[-1])
    parent = _where(location[:-1], document)
    named = f"{parent}.{key}" if parent != "file" else key
    if key in _SETTING_NAMES:
        return Problem(named, "is not a known key here")
    meant = _setting_meant(key)
    if meant is not None:
        return Problem(named, f"is not a known key; did you mean {meant}?")
    # Not a setting name nor a slip of one. It may be a piece of a value that YAML took
    # for a key, so it is pointed at and not repeated.
    place = document.place_of(_node_at(location[:-1], document), key)
    return Problem(_at(parent, place), "has an unknown key")


def _shape_problems(error: ValidationError, document: Document) -> list[Problem]:
    problems: dict[Problem, None] = {}
    details = error.errors(include_url=False, include_input=False, include_context=False)
    for count, detail in enumerate(details):
        if len(problems) >= MOST_PROBLEMS_REPORTED:
            more = len(details) - count
            problems[Problem("file", f"has {more} more problems; fix these first")] = None
            break
        if detail["type"] == "extra_forbidden":
            problems[_unknown_key(detail["loc"], document)] = None
            continue
        message = _PLAIN_MESSAGES.get(detail["type"], detail["msg"])
        message = message.removeprefix("Value error, ")
        problems[Problem(_where(detail["loc"], document), message)] = None
    return list(problems)


def _named(kind: str, text: str) -> str:
    """ "messenger work", or "the messenger it names" when the name is not one plain word."""
    return f"{kind} {text}" if _PLAIN.fullmatch(text) else f"the {kind} it names"


def _item(group: str, index: int, name: str) -> str:
    """ "llm[main]", or "llm[0]" when the name is not one plain word."""
    return f"{group}[{name if _PLAIN.fullmatch(name) else index}]"


def _reference_problems(config: Config) -> list[Problem]:
    """Problems between items: names used twice, and references to items that are not there."""
    problems: list[Problem] = []

    def refuse(where: str, message: str) -> None:
        problems.append(Problem(where, message))

    groups: dict[str, Sequence[Any]] = {
        "llm": config.llm,
        "mcp_servers": config.mcp_servers,
        "apis": config.apis,
        "messengers": config.messengers,
        "people": config.people,
        "resources": config.resources,
        "watches": config.watches,
        "executors": config.executors,
    }
    for group, items in groups.items():
        seen: set[str] = set()
        for index, item in enumerate(items):
            if item.name in seen:
                refuse(f"{_item(group, index, item.name)}.name", "is used by more than one item")
            seen.add(item.name)

    messengers = {messenger.name: messenger for messenger in config.messengers}
    conversations = {
        messenger.name: {c.id for c in messenger.conversations}
        | {c.screen_name for c in messenger.conversations}
        for messenger in config.messengers
    }
    executors = {executor.name for executor in config.executors}
    approvers = {person.name for person in config.people if "approver" in person.roles}

    def target_problem(target: Target) -> str | None:
        if target.messenger not in messengers:
            return f"{_named('messenger', target.messenger)} is not registered"
        if target.conversation not in conversations[target.messenger]:
            named = _named("conversation", target.conversation)
            return f"{named} is not registered in that messenger"
        return None

    for position, messenger in enumerate(config.messengers):
        where = _item("messengers", position, messenger.name)
        for mode in ("web", "desktop"):
            setting = getattr(messenger, mode)
            if setting is not None and setting.executor not in executors:
                named = _named("executor", setting.executor)
                refuse(f"{where}.{mode}.executor", f"{named} is not registered")
        for index, conversation in enumerate(messenger.conversations):
            if conversation.approver is not None and conversation.approver not in approvers:
                named = _named("person", conversation.approver)
                refuse(
                    f"{where}.conversations[{index}].approver",
                    f"{named} is not registered with the approver role",
                )

    for position, person in enumerate(config.people):
        where = _item("people", position, person.name)
        for key in ("ids", "display_names"):
            for messenger_name in getattr(person, key):
                if messenger_name not in messengers:
                    shown = messenger_name if _PLAIN.fullmatch(messenger_name) else "an entry"
                    refuse(
                        f"{where}.{key}.{shown}",
                        f"{_named('messenger', messenger_name)} is not registered",
                    )

    for position, person in enumerate(config.people):
        by_id = any(m in messengers and messengers[m].uses_api() for m in person.ids)
        by_name = any(m in messengers and messengers[m].uses_screen() for m in person.display_names)
        if messengers and not by_id and not by_name:
            refuse(
                _item("people", position, person.name),
                "nobody could be recognised as this person: needs an id on a messenger that uses "
                "the api mode, or a display name on one that uses web or desktop",
            )

    resources = {resource.name for resource in config.resources}
    tool_owners = {
        "mcp": {s.name for s in config.mcp_servers},
        "api": {a.name for a in config.apis},
    }

    def tool_problem(tool: str) -> str | None:
        parts = tool.split(".", 2)
        if len(parts) != 3 or parts[0] not in tool_owners:
            return "must look like mcp.<server>.<tool> or api.<name>.<operation>"
        if parts[1] not in tool_owners[parts[0]]:
            return f"{_named(parts[0], parts[1])} is not registered"
        return None

    for position, watch in enumerate(config.watches):
        where = _item("watches", position, watch.name)
        if message := target_problem(watch.report_to):
            refuse(f"{where}.report_to", message)
        if watch.check.type == "tool" and (message := tool_problem(watch.check.tool)):
            refuse(f"{where}.check.tool", message)
        for index, fix in enumerate(watch.allowed_fixes):
            resource = getattr(fix, "resource", None)
            if resource is not None and resource not in resources:
                named = _named("resource", resource)
                refuse(f"{where}.allowed_fixes[{index}].resource", f"{named} is not registered")
            tool = getattr(fix, "tool", None)
            if tool is not None and (message := tool_problem(tool)):
                refuse(f"{where}.allowed_fixes[{index}].tool", message)

    report_to = config.proposals.report_to
    if report_to is not None and (message := target_problem(report_to)):
        refuse("proposals.report_to", message)

    registered_hosts = {host_of(server.url) for server in config.mcp_servers if server.url}
    registered_hosts |= {host_of(api.base_url) for api in config.apis}
    for index, host in enumerate(config.allowed_hosts):
        if host.lower() in registered_hosts:
            refuse(
                f"allowed_hosts[{index}]",
                f"{host} is a registered MCP server or API; workspaces reach those only through "
                "tool calls",
            )

    if config.executors and config.executor_hub is None:
        refuse("executor_hub", "is required when executors are registered")

    return problems


def load_config(path: Path, env: Mapping[str, str] | None = None) -> Config:
    """Read and check the configuration file.

    Secrets are taken from `env` (the process environment by default). Raises
    ConfigError listing every problem; nothing is started with a file that has one.
    """
    document = read_yaml(path, _SETTING_NAMES)
    environment = os.environ if env is None else env
    config: Config | None = None
    try:
        config = Config.model_validate(document.data, context={"env": environment})
    except ValidationError as error:
        problems = _shape_problems(error, document)
    else:
        problems = _reference_problems(config)
        more = len(problems) - MOST_PROBLEMS_REPORTED
        if more > 0:
            problems = problems[:MOST_PROBLEMS_REPORTED]
            problems.append(Problem("file", f"has {more} more problems; fix these first"))
    if problems or config is None:
        # Raised here, outside the except block: the validator's own error quotes the
        # values it was given, which for a secret written in the file is the secret,
        # so it must not be attached to this one in any way.
        raise ConfigError(problems)
    return config

"""Loading the configuration: read, check the shape, check what refers to what."""

import difflib
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from mindo.config.model import Config, Target, setting_names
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
# What a mistyped setting name can look like: one word, nothing YAML would have split.
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}")
# What an item's name must look like to be shown: one plain word. A quote left open on
# the name's line makes YAML run the following lines into the name.
_NAME = re.compile(r"[\w.-]{1,60}")
MOST_PROBLEMS_REPORTED = 200


def _at(where: str, place: str | None) -> str:
    return f"{where} ({place})" if place is not None else where


def _steps(
    location: Sequence[int | str], document: Document
) -> Iterator[tuple[int | str, Any, Any]]:
    """The real steps of a location, each as (part, what it is taken from, what it leads to).

    A validator's location also carries labels for the alternatives of a union. They are
    not steps and are left out, including the label of the alternative chosen by "type",
    which comes once, right after the mapping it describes, and can look like one of that
    mapping's own keys (as "tool" does).
    """
    node: Any = document.data
    label_taken = False
    last = len(location) - 1
    for position, part in enumerate(location):
        if isinstance(part, int):
            item = node[part] if isinstance(node, list) and 0 <= part < len(node) else None
            yield part, node, item
            node, label_taken = item, False
        elif isinstance(node, dict) and not label_taken and node.get("type") == part:
            label_taken = True
        elif isinstance(node, dict) and part in node:
            yield part, node, node[part]
            node, label_taken = node[part], False
        elif position == last and (isinstance(node, dict) or node is None):
            yield part, node, None  # a required key that is missing
            node = None


def _where(location: Sequence[int | str], document: Document) -> str:
    """Turn a location such as ("llm", 0, "token") into "llm[main].token".

    Only setting names are repeated. Any other key (the name of an environment variable
    or a tool, or text that YAML took for a key, which may be a piece of a secret typed
    into the file) is pointed at by where it is written instead. A list item shows its
    name when that is one plain word, and its position otherwise.
    """
    text = ""
    for part, parent, child in _steps(location, document):
        if isinstance(part, int):
            name = child.get("name") if isinstance(child, dict) else None
            text += f"[{name if isinstance(name, str) and _NAME.fullmatch(name) else part}]"
        elif part in _SETTING_NAMES:
            text += f".{part}" if text else part
        else:
            return _at(text or "file", document.place_of(parent, part))
    return text or "file"


def _node_at(location: Sequence[int | str], document: Document) -> Any:
    """The part of the file's data a location leads to."""
    node: Any = document.data
    for _part, _parent, child in _steps(location, document):
        node = child
    return node


def _unknown_key(location: Sequence[int | str], document: Document) -> Problem:
    key = str(location[-1])
    parent = _where(location[:-1], document)
    named = f"{parent}.{key}" if parent != "file" else key
    if key in _SETTING_NAMES:
        return Problem(named, "is not a known key here")
    meant = difflib.get_close_matches(key, _SETTING_NAMES, n=1, cutoff=0.75)
    if meant and _WORD.fullmatch(key):
        return Problem(named, f"is not a known key; did you mean {meant[0]}?")
    # Not a setting name nor close to one. It may be a piece of a value that YAML took
    # for a key, so it is pointed at and not repeated.
    place = document.place_of(_node_at(location[:-1], document), key)
    return Problem(_at(parent, place), "has an unknown key")


def _shape_problems(error: ValidationError, document: Document) -> list[Problem]:
    problems: dict[Problem, None] = {}
    for detail in error.errors(include_url=False, include_input=False, include_context=False):
        if detail["type"] == "extra_forbidden":
            problems[_unknown_key(detail["loc"], document)] = None
            continue
        message = _PLAIN_MESSAGES.get(detail["type"], detail["msg"])
        message = message.removeprefix("Value error, ")
        problems[Problem(_where(detail["loc"], document), message)] = None
    return list(problems)


def _reference_problems(config: Config) -> list[Problem]:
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
        for item in items:
            if item.name in seen:
                refuse(f"{group}[{item.name}].name", "is used by more than one item")
            seen.add(item.name)

    messengers = {messenger.name: messenger for messenger in config.messengers}
    executors = {executor.name for executor in config.executors}
    approvers = {person.name for person in config.people if "approver" in person.roles}

    def target_problem(target: Target) -> str | None:
        messenger = messengers.get(target.messenger)
        if messenger is None:
            return f"messenger {target.messenger} is not registered"
        known = {c.id for c in messenger.conversations} | {
            c.screen_name for c in messenger.conversations
        }
        if target.conversation not in known:
            return f"conversation {target.conversation} is not registered in {target.messenger}"
        return None

    for messenger in config.messengers:
        where = f"messengers[{messenger.name}]"
        for mode in ("web", "desktop"):
            setting = getattr(messenger, mode)
            if setting is not None and setting.executor not in executors:
                refuse(f"{where}.{mode}.executor", f"executor {setting.executor} is not registered")
        for index, conversation in enumerate(messenger.conversations):
            if conversation.approver is not None and conversation.approver not in approvers:
                refuse(
                    f"{where}.conversations[{index}].approver",
                    f"{conversation.approver} is not a registered person with the approver role",
                )

    for person in config.people:
        for key in ("ids", "display_names"):
            for messenger_name in getattr(person, key):
                if messenger_name not in messengers:
                    refuse(
                        f"people[{person.name}].{key}.{messenger_name}",
                        f"messenger {messenger_name} is not registered",
                    )

    for person in config.people:
        by_id = any(m in messengers and messengers[m].uses_api() for m in person.ids)
        by_name = any(m in messengers and messengers[m].uses_screen() for m in person.display_names)
        if messengers and not by_id and not by_name:
            refuse(
                f"people[{person.name}]",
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
            return f"{parts[0]} {parts[1]} is not registered"
        return None

    for watch in config.watches:
        where = f"watches[{watch.name}]"
        if message := target_problem(watch.report_to):
            refuse(f"{where}.report_to", message)
        if watch.check.type == "tool" and (message := tool_problem(watch.check.tool)):
            refuse(f"{where}.check.tool", message)
        for index, fix in enumerate(watch.allowed_fixes):
            resource = getattr(fix, "resource", None)
            if resource is not None and resource not in resources:
                refuse(f"{where}.allowed_fixes[{index}].resource", f"{resource} is not registered")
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
    document = read_yaml(path)
    environment = os.environ if env is None else env
    config: Config | None = None
    try:
        config = Config.model_validate(document.data, context={"env": environment})
    except ValidationError as error:
        problems = _shape_problems(error, document)
    else:
        problems = _reference_problems(config)
    if problems or config is None:
        more = len(problems) - MOST_PROBLEMS_REPORTED
        if more > 0:
            problems = problems[:MOST_PROBLEMS_REPORTED]
            problems.append(Problem("file", f"has {more} more problems; fix these first"))
        # Raised here, outside the except block: the validator's own error quotes the
        # values it was given, which for a secret written in the file is the secret,
        # so it must not be attached to this one in any way.
        raise ConfigError(problems)
    return config

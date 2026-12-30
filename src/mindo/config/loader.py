"""Loading the configuration: read, check the shape, check what refers to what."""

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from mindo.config.model import Config, Target
from mindo.config.problems import ConfigError, Problem
from mindo.config.text import read_yaml
from mindo.config.values import host_of

_PLAIN_MESSAGES = {
    "missing": "is required",
    "extra_forbidden": "is not a known key",
}


def _where(location: Sequence[int | str], data: Any) -> str:
    """Turn a location such as ("llm", 0, "token") into "llm[main].token".

    Walks the raw data alongside the location so a list item shows its name, and
    skips the labels a validator adds for the alternatives of a union.
    """
    text = ""
    node: Any = data
    last = len(location) - 1
    for position, part in enumerate(location):
        if isinstance(part, int):
            item = node[part] if isinstance(node, list) and part < len(node) else None
            name = item.get("name") if isinstance(item, dict) else None
            text += f"[{name if isinstance(name, str) else part}]"
            node = item
        elif isinstance(node, dict) and part in node:
            text += f".{part}" if text else part
            node = node[part]
        elif position == last and (isinstance(node, dict) or node is None):
            text += f".{part}" if text else part
    return text or "file"


def _shape_problems(error: ValidationError, data: Any) -> list[Problem]:
    problems = []
    for detail in error.errors(include_url=False, include_input=False, include_context=False):
        message = _PLAIN_MESSAGES.get(detail["type"], detail["msg"])
        message = message.removeprefix("Value error, ")
        problem = Problem(_where(detail["loc"], data), message)
        if problem not in problems:
            problems.append(problem)
    return problems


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
    data = read_yaml(path)
    environment = os.environ if env is None else env
    config: Config | None = None
    try:
        config = Config.model_validate(data, context={"env": environment})
    except ValidationError as error:
        problems = _shape_problems(error, data)
    else:
        problems = _reference_problems(config)
    if problems or config is None:
        # Raised here, outside the except block: the validator's own error quotes the
        # values it was given, which for a secret written in the file is the secret,
        # so it must not be attached to this one in any way.
        raise ConfigError(problems)
    return config

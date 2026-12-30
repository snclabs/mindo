"""Checking the tool calls in a reply before any of them is run.

A call of a tool that does not exist, or with arguments that do not fit the tool, is not
run. The LLM is told what was wrong, so that it can make the call again correctly.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from jsonschema.validators import validator_for
from referencing import Registry

from mindo.llm.base import Message, Reply, ToolCall, ToolSpec, read_arguments
from mindo.llm.names import wire_names

_MOST_NAMES = 40
_MOST_FAULTS = 5
_LONGEST_FAULT = 300
_NOT_AN_OBJECT = {list: "a list", str: "text", bool: "true or false", type(None): "null"}
_CUT_OFF = "length"


@dataclass(frozen=True)
class Checked:
    """A call and what was found: its arguments when it may run, or what is wrong with it."""

    call: ToolCall
    arguments: Mapping[str, Any] | None = None
    problem: str | None = None


def _faults(tool: ToolSpec, arguments: dict[str, Any]) -> list[str] | None:
    """Where the arguments break the tool's rules; None when the rules cannot be applied."""
    try:
        rules = dict(tool.parameters)
        validator = validator_for(rules)
        validator.check_schema(rules)
        # With a registry that holds nothing, rules that point to an address or a file are
        # not fetched: the rules come from the server that offers the tool, and fetching
        # them would let that server make mindo read whatever it names.
        found = sorted(
            validator(rules, registry=Registry()).iter_errors(arguments),
            key=lambda fault: [str(step) for step in fault.absolute_path],
        )
    except Exception:
        # Rules that are not a schema, or that point to rules kept somewhere else. Whatever
        # goes wrong with rules from outside ends here.
        return None
    return [
        f"{'/'.join(map(str, fault.absolute_path)) or 'the arguments'}: "
        f"{fault.message[:_LONGEST_FAULT]}"
        for fault in found[:_MOST_FAULTS]
    ]


def _checked(call: ToolCall, tool: ToolSpec | None, known: Sequence[str], finish: str) -> Checked:
    if tool is None:
        names = ", ".join(known[:_MOST_NAMES]) or "none"
        more = f" and {len(known) - _MOST_NAMES} more" if len(known) > _MOST_NAMES else ""
        return Checked(
            call, problem=f'No tool is named "{call.name[:80]}". The tools: {names}{more}.'
        )
    cut_off = finish.lower() == _CUT_OFF
    if cut_off and not call.arguments.strip():
        # No arguments stand for an empty object, but not where the reply ended early:
        # there the arguments may be what was lost.
        return Checked(
            call,
            problem="Your reply was cut off before the arguments of this call were written."
            " Make the call again.",
        )
    try:
        read = read_arguments(call.arguments)
    except (ValueError, RecursionError) as error:
        if isinstance(error, json.JSONDecodeError):
            why = f"{error.msg} at character {error.pos}"
        else:
            why = (
                str(error)[:_LONGEST_FAULT] if isinstance(error, ValueError) else "nested too deep"
            )
        cut = (
            " Your reply was cut off before the call ended; make the call shorter."
            if cut_off
            else ""
        )
        return Checked(
            call,
            problem=f"The arguments of this call are not valid JSON ({why}).{cut}"
            " Make the call again with a JSON object.",
        )
    if not isinstance(read, dict):
        kind = _NOT_AN_OBJECT.get(type(read), "a number")
        return Checked(call, problem=f"The arguments must be a JSON object, not {kind}.")
    faults = _faults(tool, read)
    if faults is None:
        return Checked(
            call,
            problem="The rules for the arguments of this tool cannot be applied, so it cannot"
            " be called. Say that the tool is set up wrongly.",
        )
    if faults:
        return Checked(
            call, problem="The arguments do not fit this tool. " + "; ".join(faults) + "."
        )
    return Checked(call, arguments=read)


def check_calls(reply: Reply, tools: Sequence[ToolSpec]) -> list[Checked]:
    """Each call of the reply, checked against the tools on offer."""
    by_name = {tool.name: tool for tool in tools}
    # The LLM knows the tools by the names they were sent under.
    known = sorted(wire_names(by_name).values())
    return [
        _checked(call, by_name.get(call.name), known, reply.finish)
        for call in reply.message.tool_calls
    ]


def refusals(checked: Sequence[Checked]) -> list[Message]:
    """The answers to the calls that cannot run, telling the LLM what to correct."""
    return [
        Message("tool", found.problem, tool_call_id=found.call.id)
        for found in checked
        if found.problem is not None
    ]


def reply_problem(reply: Reply) -> str | None:
    """What to tell the LLM about a reply that is empty or was cut off; None for a good one."""
    if reply.message.tool_calls:
        return None
    if reply.finish.lower() == _CUT_OFF:
        return (
            "Your reply was cut off because it was too long. Say it again in fewer words,"
            " or do the work in smaller steps."
        )
    # Text of nothing but spaces and characters that do not show is no answer either.
    if not any(char.isprintable() and not char.isspace() for char in reply.message.content):
        return "Your reply was empty. Answer in text or call a tool."
    return None

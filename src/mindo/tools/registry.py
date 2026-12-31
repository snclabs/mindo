"""The registry of tools, and the one way a tool is run."""

import inspect
from collections.abc import Mapping
from typing import Any

from mindo.llm.base import ToolSpec
from mindo.redact import Redactor, without_excerpts
from mindo.tools.base import Outcome, Tool
from mindo.tools.policy import as_written, decide, describe, fingerprint

_FORBIDDEN = "This action is forbidden here. It is not done, with or without approval."
_NEEDS_APPROVAL = "This action needs the approval of an approver before it is done."
_NOT_SHOWN = "(the tool ran; what it gave back cannot be shown)"
_LONGEST_NAME = 80
_LONGEST_RESULT = 20_000


class Registry:
    """Every tool mindo has. A tool is run through call() and in no other way."""

    def __init__(self, redactor: Redactor) -> None:
        self._redactor = redactor
        self._tools: dict[str, Tool] = {}
        # For the tools that bring a redactor of their own: one that hides both its
        # secrets and the registry's.
        self._joined: dict[Redactor, Redactor] = {}

    def add(self, tool: Tool) -> None:
        """Register a tool. A name that is taken is refused: the tool that has it stays."""
        if tool.spec.name in self._tools:
            raise ValueError(f"a tool named {tool.spec.name} is registered already")
        if tool.redactor is not None and tool.redactor not in self._joined:
            self._joined[tool.redactor] = self._redactor.also(tool.redactor)
        self._tools[tool.spec.name] = tool

    def specs(self, *, forbidden_too: bool = False) -> list[ToolSpec]:
        """The tools to offer to the LLM: all but the forbidden ones.

        With forbidden_too, every tool there is: the list to check the LLM's calls
        against, so that a call of a forbidden tool is answered as forbidden and not as
        a call of a tool that does not exist.
        """
        return [
            tool.spec
            for tool in self._tools.values()
            if forbidden_too or tool.action_class != "forbidden"
        ]

    def _shown(self, result: Any, redactor: Redactor) -> str:
        """What a tool gave back as the LLM gets it: text as it is and anything else as
        JSON, its secrets hidden, and shortened if it is long.

        A result is made ready here and nowhere else, in this order. The secrets are
        hidden in each text of it before anything is written as JSON: written first, a
        secret that came encoded would be encoded twice over and not be recognised. And
        it is shortened only after they are hidden: a cut through a secret leaves half
        of one, which is not recognised either.
        """
        if not isinstance(result, str | Mapping | list | tuple):
            # One value: a number, bytes, or an object that only str() can show.
            result = redactor.data(result)
        if result is None:
            return ""
        if isinstance(result, str):
            shown = redactor.head(result, _LONGEST_RESULT + 1)
        else:
            shown = redactor.written(result, _LONGEST_RESULT + 1)
        if len(shown) <= _LONGEST_RESULT:
            return shown
        cut = f"(cut: the first {_LONGEST_RESULT} characters of a longer text)"
        return f"{shown[:_LONGEST_RESULT]}\n{cut}"

    def _failure(self, error: BaseException, redactor: Redactor) -> str:
        try:
            return self._shown(f"{type(error).__name__}: {without_excerpts(str(error))}", redactor)
        except Exception:
            return type(error).__name__  # an error that cannot even be printed

    async def call(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        context: Any = None,
        approved: str | None = None,
    ) -> Outcome:
        """Run the tool if the rules allow it, and say what came of the call.

        A call that needs approval runs only when approved is the fingerprint of this
        very call, which the approval flow passes after an approver has approved it.
        Nothing in the arguments or the context stands for that. The context is handed
        to the tool and to its rule as it is.
        """
        tool = self._tools.get(name) if isinstance(name, str) else None
        if tool is None:
            try:
                # Hidden first and cut afterwards: a cut through a secret leaves part of it.
                shown = self._redactor.text(str(name))[:_LONGEST_NAME]
            except Exception:
                shown = type(name).__name__
            return Outcome("unknown_tool", f'No tool is named "{shown}".')
        if tool.action_class == "forbidden":
            return Outcome("forbidden", _FORBIDDEN)  # whatever the arguments are
        redactor = self._redactor if tool.redactor is None else self._joined[tool.redactor]
        try:
            # The arguments are written down once, as JSON. What is judged, described,
            # approved and run is that one writing of them: they cannot be changed under
            # the rules afterwards, read differently a second time, or be two things
            # that are written alike.
            arguments = as_written(arguments)
        except Exception as error:
            return Outcome("failed", f"The arguments cannot be read: {type(error).__name__}.")
        decision = decide(tool, arguments, context)
        if decision == "forbidden":
            return Outcome("forbidden", _FORBIDDEN)
        if decision == "approval":
            try:
                mark = fingerprint(name, arguments)
                what = redactor.text(describe(name, arguments))
            except Exception as error:
                # Arguments nested so deep that they can be read but not written out.
                return Outcome("failed", f"The arguments cannot be read: {type(error).__name__}.")
            if type(approved) is not str or approved != mark:
                return Outcome("needs_approval", _NEEDS_APPROVAL, mark, what, tool.reversible)
        try:
            result = tool.run(arguments, context)
            if inspect.isawaitable(result):
                result = await result
        except Exception as error:
            return Outcome("failed", self._failure(error, redactor))
        try:
            shown = self._shown(result, redactor)
        except Exception:
            # The tool has done its work. Calling that a failure would have it done again.
            shown = _NOT_SHOWN
        return Outcome("done", shown)

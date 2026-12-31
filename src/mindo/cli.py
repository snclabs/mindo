"""The commands an operator gives."""

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from mindo import __version__
from mindo.check import check, findings_shown
from mindo.config import Config, ConfigError, load_config
from mindo.logs import setup_logging
from mindo.redact import Redactor
from mindo.status import overview, render
from mindo.store import Store, StoreError


async def _check(config: Config, redactor: Redactor, folder: Path) -> int:
    findings = await check(config, redactor, folder)
    _show(redactor.text(findings_shown(findings)))
    return 1 if any(one.result == "failed" for one in findings) else 0


def _show(text: str) -> None:
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except BrokenPipeError:
        # Whoever read it has seen enough. Nothing is left to be written at the end.
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)


async def _status(config: Config, redactor: Redactor) -> int:
    store = Store(config.database_url.reveal(), redactor, most_connections=1, wait_seconds=15)
    await store.open()
    try:
        seen = await overview(store, config)
    finally:
        await store.close()
    # Hidden before they were written down; and once more, for secrets of today.
    _show(redactor.text(render(seen)))
    return 1 if seen.cut_off else 0


def _arguments(given: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="mindo", description="A self-directed agent.")
    parser.add_argument("--version", action="version", version=f"mindo {__version__}")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("MINDO_CONFIG") or "mindo.yaml"),
        help="the configuration file (default: $MINDO_CONFIG, or mindo.yaml here)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "check",
        help="test every entry of the configuration",
        description="Ends with 1 when an entry cannot be used as it is.",
    )
    commands.add_parser(
        "status",
        help="show what is connected, worked on and waiting",
        description="Ends with 1 when no registered messenger is connected.",
    )
    return parser.parse_args(given)


def main(given: Sequence[str] | None = None) -> int:
    """Run one command; gives its exit code."""
    arguments = _arguments(given)
    for stream in (sys.stdout, sys.stderr):
        # A name in the database that the terminal cannot show does not end the command.
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")
    try:
        config = load_config(arguments.config)
    except ConfigError as error:
        for problem in error.problems:
            print(f"{problem.where}: {problem.message}", file=sys.stderr)
        return 1
    redactor = Redactor(config.secret_values())
    setup_logging(redactor, level=logging.ERROR)
    try:
        if arguments.command == "check":
            return asyncio.run(_check(config, redactor, arguments.config.resolve().parent))
        return asyncio.run(_status(config, redactor))
    except StoreError as error:
        print(f"mindo: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130

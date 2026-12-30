"""Shared test setup: markers and the acceptance-criterion result record."""

import json
import sys
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

_results: dict[str, list[dict[str, Any]]] = {}
_left_out: list[str] = []


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "ac(id): acceptance criterion this test proves")
    config.addinivalue_line("markers", "skeleton: placeholder for a feature that is not built yet")
    config.addinivalue_line("markers", "docker: needs Docker (PostgreSQL, sandbox containers)")


# Where each of these events of the interpreter carries the host that is reached for:
# (index of the argument, whether that argument is an address with the host first).
_REACHING = {
    "socket.connect": (1, True),
    "socket.sendto": (1, True),
    "socket.sendmsg": (1, True),
    "socket.getaddrinfo": (0, False),
    "socket.gethostbyname": (0, False),
    "socket.gethostbyaddr": (0, False),
    "socket.getnameinfo": (0, True),
}
_PROXY_SETTINGS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
_reached: list[str] = []


def _watch(event: str, args: tuple[Any, ...]) -> None:
    """Refuse, and note, a name looked up or data sent anywhere but on this machine."""
    if event not in _REACHING:
        return
    index, is_address = _REACHING[event]
    host = args[index] if len(args) > index else None
    if is_address:
        host = host[0] if isinstance(host, tuple) and host else None
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str) or host in ("", "::1", "localhost") or host.startswith("127."):
        return
    _reached.append(f"{event} {host}")
    raise OSError(f"a test may not reach {host}")


# The interpreter tells of every such call, whichever library makes it and however.
sys.addaudithook(_watch)


@pytest.fixture(autouse=True)
def only_this_machine(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """A test that reaches for another machine fails, whatever the code does about it.

    Tests talk to stand-ins on this machine. A name looked up or a connection opened
    elsewhere means that code under test went out on its own. The proxy settings of
    whoever runs the tests are left out, so the stand-ins are reached directly.
    """
    for name in _PROXY_SETTINGS:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    before = _reached[:]
    _reached.clear()
    assert not before, f"another machine was reached for before this test: {before}"
    yield
    during = _reached[:]
    _reached.clear()
    assert not during, f"the test reached for another machine: {during}"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, Any]:
    outcome = yield
    report = outcome.get_result()
    ran = report.when == "call" or (report.when == "setup" and report.outcome != "passed")
    if not ran:
        return
    skeleton = item.get_closest_marker("skeleton") is not None
    for marker in item.iter_markers("ac"):
        for ac in marker.args:
            _results.setdefault(str(ac), []).append(
                {"test": item.nodeid, "outcome": report.outcome, "skeleton": skeleton}
            )


def pytest_deselected(items: list[pytest.Item]) -> None:
    _left_out.extend(item.nodeid for item in items)


def pytest_sessionfinish(session: pytest.Session) -> None:
    config = session.config
    build = Path(config.rootpath) / "build"
    build.mkdir(exist_ok=True)
    text = json.dumps(_results, ensure_ascii=False, indent=2, sort_keys=True)
    (build / "ac-results.json").write_text(text + "\n", encoding="utf-8")
    # Whether every test ran: results of a part of the tests prove less than they seem to.
    run = {
        "left_out": len(_left_out),
        "only_some_paths": config.args_source == pytest.Config.ArgsSource.ARGS,
    }
    (build / "ac-run.json").write_text(json.dumps(run) + "\n", encoding="utf-8")

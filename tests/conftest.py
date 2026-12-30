"""Shared test setup: markers and the acceptance-criterion result record."""

import json
import socket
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


_THIS_MACHINE = ("127.0.0.1", "::1", "localhost")


@pytest.fixture(autouse=True)
def only_this_machine(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """A test that reaches for another machine fails, whatever the code does about it.

    Tests talk to stand-ins on this machine. A name looked up or a connection opened
    elsewhere means that code under test went out on its own.
    """
    reached: list[str] = []
    connect, connect_ex, look_up = (
        socket.socket.connect,
        socket.socket.connect_ex,
        socket.getaddrinfo,
    )

    def outside(host: Any) -> bool:
        name = host.decode("ascii", "replace") if isinstance(host, bytes) else host
        if not isinstance(name, str) or name in _THIS_MACHINE:
            return False
        reached.append(name)
        return True

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        if isinstance(address, tuple) and outside(address[0]):
            raise OSError(f"a test may not connect to {address[0]}")
        return connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> Any:
        if isinstance(address, tuple) and outside(address[0]):
            raise OSError(f"a test may not connect to {address[0]}")
        return connect_ex(self, address)

    def guarded_look_up(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host is not None and outside(host):
            raise socket.gaierror(f"a test may not look up {host}")
        return look_up(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_look_up)
    yield
    assert not reached, f"the test reached for another machine: {reached}"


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

"""Shared test setup: markers and the acceptance-criterion result record."""

import json
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

_results: dict[str, list[dict[str, Any]]] = {}


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "ac(id): acceptance criterion this test proves")
    config.addinivalue_line("markers", "skeleton: placeholder for a feature that is not built yet")
    config.addinivalue_line("markers", "docker: needs Docker (PostgreSQL, sandbox containers)")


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


def pytest_sessionfinish(session: pytest.Session) -> None:
    out = Path(session.config.rootpath) / "build" / "ac-results.json"
    out.parent.mkdir(exist_ok=True)
    text = json.dumps(_results, ensure_ascii=False, indent=2, sort_keys=True)
    out.write_text(text + "\n", encoding="utf-8")

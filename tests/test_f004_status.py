"""The status command."""

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from fakes.postgres import PASSWORD, Server, server

from mindo.redact import Redactor
from mindo.status import PROBLEM_KINDS
from mindo.store import migrate

KEY = "ghp_Zq9Kx7Lm2Pw4Rt6Yb8Nc1Vd3Hf5Jg0SaQeUi"
CONFIG = """
database_url: ${DB}
llm: [{name: main, url: "https://llm.example.com/v1", token: "${KEY}", model: m}]
mcp_servers: [{name: wiki, url: "https://mcp.example.com/mcp"}]
apis: [{name: orders, base_url: "https://api.example.com", endpoints: [{method: GET, path: /a}]}]
resources: [{name: shop, repo: example-org/shop, token: "${KEY}", check: make test}]
executor_hub: {listen: "0.0.0.0:8443", tls_cert: ./a.crt, tls_key: ./a.key}
executors: [{name: office-pc, token: "${KEY}"}]
messengers:
  - {name: work, kind: slack, mode: api, bot_token: "${KEY}", app_token: "${KEY}",
     conversations: [{id: C1, report: true}]}
  - {name: other, kind: slack, mode: api, bot_token: "${KEY}", app_token: "${KEY}",
     conversations: [{id: C2, report: true}]}
people: [{name: r1, roles: [requester, approver], ids: {work: U1}}]
"""
USED = """
INSERT INTO heartbeats VALUES ('gateway', 'g', now()), ('worker', 'w', now() - interval '3 hours');
INSERT INTO connections (messenger, mode, status, reason) VALUES
    ('work', 'api', 'connected', NULL), ('other', 'api', 'down', 'invalid_auth');
INSERT INTO registry_status VALUES ('llm', 'main', 'ok', NULL, now()),
    ('mcp', 'gone', 'ok', NULL, now());
INSERT INTO conversations (messenger, external_id, kind) VALUES ('work', 'C1', 'channel');
INSERT INTO messages (conversation_id, direction, external_id, ident_key, sent_at, body) VALUES
    (1, 'in', '1', 'k1', now(), E'주문 현황\\n정리해 줘 \\u001b[31mred' || repeat('x', 500));
INSERT INTO tasks (kind, request_message_id, requester_key, status) VALUES
    ('request', 1, 'r1', 'running');
INSERT INTO tasks (kind, requester_key, status) VALUES
    ('fix', 'mindo', 'queued'), ('request', 'r2', 'waiting_answer'),
    ('request', 'r3', 'waiting_approval'), ('request', 'r4', 'at_limit'),
    ('request', 'r5', 'done'), ('request', 'r6', 'failed'), ('request', 'r7', 'cancelled');
INSERT INTO approvals (kind, task_id, what, reversible, args_fingerprint, status) VALUES
    ('action', 4, 'DELETE /orders/1', 'no', 'f', 'pending'),
    ('action', 4, 'already decided', 'no', 'g', 'approved');
INSERT INTO incidents (watch_name, status) VALUES ('shop-health', 'open'), ('old', 'resolved');
INSERT INTO audit_log (kind, actor, subject, detail, at) VALUES
    ('unreachable', 'mindo', 'other', '{"reason": "invalid_auth"}', now()),
    ('unreachable', 'mindo', 'long ago', NULL, now() - interval '30 days'),
    ('no_right', 'someone', 'not a problem', NULL, now());
"""


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        migrate(started.url("template1"), Redactor([]))
        yield started


def status(url: str, folder: Path, config: str = CONFIG) -> tuple[int, str, str]:
    (folder / "mindo.yaml").write_text(config, encoding="utf-8")
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "mindo", "--config", str(folder / "mindo.yaml"), "status"],
        env={"DB": url, "KEY": KEY, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert KEY[:8] not in done.stdout + done.stderr
    assert PASSWORD not in done.stdout + done.stderr
    return done.returncode, done.stdout, done.stderr


def part(text: str, title: str) -> list[str]:
    """The lines under a title."""
    after = text[text.index(f"\n{title}") if not text.startswith(title) else 0 :].lstrip("\n")
    return after.split("\n\n")[0].splitlines()[1:]


def used(postgres: Server, more: str = "") -> str:
    url = postgres.url(postgres.new_database())
    with psycopg.connect(url) as connection:
        connection.execute((USED + more).encode())
    return url


@pytest.mark.docker
@pytest.mark.ac("AC-013-2")
def test_ac_013_2_status_shows_what_is_registered_and_how_it_is_connected(
    postgres: Server, tmp_path: Path
) -> None:
    code, shown, _ = status(used(postgres), tmp_path)

    assert code == 0
    assert part(shown, "Registered") == [
        "  messenger    work: connected by api",
        "  messenger    other: down by api (invalid_auth)",
        "  llm          main: ok",
        "  mcp          wiki: not checked yet",
        "  api          orders: not checked yet",
        "  resource     shop: not checked yet",
        "  executor     office-pc: not checked yet",
    ]
    services = part(shown, "Services")
    assert services[0].split() == ["gateway", "running"]
    assert "not running (last heard of 3h ago)" in services[1]
    assert "not started" in services[2]


@pytest.mark.docker
@pytest.mark.ac("AC-013-2")
def test_ac_013_2_status_shows_tasks_in_progress_waiting_and_queued(
    postgres: Server, tmp_path: Path
) -> None:
    _, shown, _ = status(used(postgres), tmp_path)

    (running,) = part(shown, "In progress: 1")
    assert running.startswith("  #1 주문 현황 정리해 줘 [31mred")
    assert running.count("x") < 100  # one line that is not too long
    assert "\x1b" not in shown
    waiting = part(shown, "Waiting: 3")
    assert [line.split("]")[0] + "]" for line in waiting] == [
        "  #3 [waiting answer]",
        "  #4 [waiting approval]",
        "  #5 [at limit]",
    ]
    (queued,) = part(shown, "Queued: 1")
    assert queued.startswith("  #2 fix — mindo")
    for finished in ("r5", "r6", "r7"):
        assert finished not in shown


@pytest.mark.docker
@pytest.mark.ac("AC-013-2")
def test_ac_013_2_status_shows_what_waits_for_approval(postgres: Server, tmp_path: Path) -> None:
    _, shown, _ = status(used(postgres), tmp_path)

    (approval,) = part(shown, "Waiting for approval: 1")
    assert approval.startswith("  1: DELETE /orders/1 (task #4)")


@pytest.mark.docker
@pytest.mark.ac("AC-013-2")
def test_ac_013_2_status_shows_recent_problems(postgres: Server, tmp_path: Path) -> None:
    _, shown, _ = status(used(postgres), tmp_path)

    problems = "\n".join(part(shown, "Recent problems: 3"))
    assert "open incident: shop-health" in problems
    assert "task 7 failed" in problems
    assert "unreachable: other: invalid_auth" in problems
    assert "long ago" not in shown
    assert "not a problem" not in shown


@pytest.mark.docker
@pytest.mark.ac("AC-013-2")
def test_ac_013_2_long_lists_are_counted_and_not_shown_to_their_end(
    postgres: Server, tmp_path: Path
) -> None:
    more = (
        "INSERT INTO tasks (kind, requester_key, status)"
        " SELECT 'request', 'r', 'queued' FROM generate_series(1, 60);"
    )
    _, shown, _ = status(used(postgres, more), tmp_path)

    queued = part(shown, "Queued: 61")
    assert len(queued) == 21
    assert queued[-1] == "  and 41 more"


@pytest.mark.docker
@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("", 0),
        ("UPDATE connections SET status = 'down';", 1),
        ("DELETE FROM connections;", 1),
        # What a gateway that is gone wrote last does not count.
        ("UPDATE heartbeats SET at = now() - interval '1 hour';", 1),
    ],
    ids=["one is connected", "none is", "none was tried", "no gateway"],
)
def test_status_ends_with_one_when_no_messenger_is_connected(
    postgres: Server, tmp_path: Path, change: str, code: int
) -> None:
    ended, shown, _ = status(used(postgres, change), tmp_path)

    assert ended == code
    assert "Registered" in shown


@pytest.mark.docker
def test_status_without_a_messenger_is_no_failure(postgres: Server, tmp_path: Path) -> None:
    config = CONFIG[: CONFIG.index("messengers:")]

    assert status(postgres.url(postgres.new_database()), tmp_path, config)[0] == 0


@pytest.mark.docker
def test_database_that_mindo_was_never_started_with_is_told(
    postgres: Server, tmp_path: Path
) -> None:
    code, shown, said = status(postgres.url(postgres.new_database("template0")), tmp_path)

    assert (code, shown) == (1, "")
    assert "has not been started" in said


def test_status_says_why_when_it_cannot_tell(tmp_path: Path) -> None:
    code, shown, said = status(f"postgresql://mindo:{PASSWORD}@127.0.0.1:9/mindo", tmp_path)
    assert (code, shown) == (1, "")
    assert said.startswith("mindo: the database cannot be used")
    assert "Traceback" not in said

    code, shown, said = status("x", tmp_path, CONFIG.replace("model: m", "modle: m"))
    assert (code, shown) == (1, "")
    assert "llm[main]" in said


@pytest.mark.docker
@pytest.mark.ac("AC-013-2")
def test_ac_013_2_open_incident_is_not_pushed_out_by_what_happens_often(
    postgres: Server, tmp_path: Path
) -> None:
    more = (
        "UPDATE incidents SET opened_at = now() - interval '9 days';"
        "INSERT INTO incidents (watch_name, status) VALUES ('given up', 'handed_over');"
        "INSERT INTO audit_log (kind, actor, subject)"
        " SELECT 'unreachable', 'mindo', 'again ' || n % 30 FROM generate_series(1, 90) n;"
    )
    _, shown, _ = status(used(postgres, more), tmp_path)

    problems = part(shown, "Recent problems: 34")  # 2 incidents, 1 failed task, 31 entries
    assert "incident handed over: given up" in problems[0]
    assert problems[1] == "  9d ago: open incident: shop-health"
    assert "".join(problems).count(" (3 times)") >= 17
    assert len(problems) == 21
    assert problems[-1] == "  and 14 more"


@pytest.mark.docker
@pytest.mark.ac("AC-013-2")
def test_ac_013_2_what_was_checked_long_ago_is_not_shown_as_it_is_now(
    postgres: Server, tmp_path: Path
) -> None:
    more = (
        "UPDATE registry_status SET checked_at = now() - interval '3 days';"
        "INSERT INTO registry_status VALUES"
        " ('api', 'orders', 'down', 'HTTP 503', now() - interval '20 minutes'),"
        " ('resource', 'shop', 'ok', NULL, now() - interval '10 minutes');"
        "DELETE FROM connections WHERE messenger = 'other';"
    )
    _, shown, _ = status(used(postgres, more), tmp_path)

    registered = part(shown, "Registered")
    assert "  llm          main: unknown (3d ago it was ok)" in registered
    assert "  api          orders: unknown (20m ago it was down: HTTP 503)" in registered
    assert "  resource     shop: ok" in registered
    assert "  messenger    other: not checked yet by api" in registered


@pytest.mark.docker
@pytest.mark.ac("AC-013-2")
def test_ac_013_2_every_kind_of_problem_of_the_last_week_is_shown(
    postgres: Server, tmp_path: Path
) -> None:
    more = "".join(
        f"INSERT INTO audit_log (kind, actor, subject, at)"  # noqa: S608
        f" VALUES ('{kind}', 'mindo', 'x', now() - interval '6 days');"
        for kind in PROBLEM_KINDS
    )
    _, shown, _ = status(used(postgres, more), tmp_path)

    for kind in PROBLEM_KINDS:
        assert f"6d ago: {kind.replace('_', ' ')}: x" in shown
    assert set(PROBLEM_KINDS) >= {"unreachable", "llm_switched", "record_failed", "send_failed"}


@pytest.mark.docker
def test_reader_that_goes_away_is_no_failure(postgres: Server, tmp_path: Path) -> None:
    (tmp_path / "mindo.yaml").write_text(CONFIG, encoding="utf-8")
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "mindo", "--config", str(tmp_path / "mindo.yaml"), "status"],
        env={"DB": used(postgres), "KEY": KEY, "PYTHONUTF8": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as command:
        assert command.stdout is not None
        assert command.stderr is not None
        command.stdout.close()
        said = command.stderr.read()
        assert command.wait(30) == 0

    assert said == b""

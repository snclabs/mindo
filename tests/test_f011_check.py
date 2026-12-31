"""The check command."""

import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fakes.llm import ScriptedLlm
from fakes.postgres import PASSWORD, Server, server
from fakes.slack import APP, BOT, slack
from fakes.slack import Slack as FakeSlack

from mindo.check import Finding, check, findings_shown
from mindo.config import load_config
from mindo.messengers.slack import Slack
from mindo.redact import Redactor

SERVER = str(Path(__file__).parent / "fakes" / "mcp_server.py")
KEY = "orders-Zq9Kx7Lm2Pw4Rt6Yb8Nc"


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        yield started


class Orders(ThreadingHTTPServer):
    """An API that knows one key, and notes what it is asked."""

    status = 200
    asked: list[str]


@contextmanager
def orders() -> Iterator[Orders]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            api.asked.append(f"{self.command} {self.path}")
            known = self.headers.get("Authorization") == f"Bearer {KEY}"
            self.send_response(api.status if known else 401)
            self.end_headers()

        def log_message(self, *given: Any) -> None:
            return None

    api = Orders(("127.0.0.1", 0), Handler)
    api.asked = []
    thread = threading.Thread(target=api.serve_forever)
    thread.start()
    try:
        yield api
    finally:
        api.shutdown()
        thread.join()
        api.server_close()


def written(folder: Path, llm: str, api: int, **changes: str) -> Path:
    text = f"""
database_url: ${{DB}}
llm: [{{name: main, url: "{llm}", token: "${{LLM}}", model: m}}]
mcp_servers:
  - name: wiki
    command: ["{sys.executable}", "{SERVER}"]
    tools: {{delete_page: forbidden}}
apis:
  - name: orders
    base_url: "http://127.0.0.1:{api}/v1"
    auth: {{type: bearer, token: "${{ORDERS}}"}}
    endpoints: [{{method: GET, path: /orders}}, {{method: POST, path: /orders}},
                {{method: DELETE, path: "/orders/{{id}}"}}]
    operations: {{"DELETE /orders/{{id}}": forbidden}}
"""
    for old, new in changes.items():
        assert old in text
        text = text.replace(old, new)
    path = folder / "mindo.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def run(path: Path, env: dict[str, str]) -> tuple[int, list[str], str]:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "mindo", "--config", str(path), "check"],
        env={"PYTHONUTF8": "1", **env},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    for secret in env.values():
        assert secret not in done.stdout + done.stderr
    assert PASSWORD not in done.stdout + done.stderr
    return done.returncode, done.stdout.splitlines(), done.stderr


@pytest.fixture
def env(postgres: Server) -> dict[str, str]:
    url = postgres.url(postgres.new_database("template0"))
    return {"DB": url, "LLM": "llm-Zq9Kx7Lm2Pw4Rt6Yb8Nc", "ORDERS": KEY}


@pytest.mark.docker
@pytest.mark.ac("AC-001-1")
def test_ac_001_1_every_entry_that_works_is_told_and_the_command_ends_with_0(
    env: dict[str, str], tmp_path: Path
) -> None:
    fake = ScriptedLlm(key=env["LLM"])
    fake.say("ok")
    with fake.served() as url, orders() as api:
        code, lines, said = run(written(tmp_path, url, api.server_port), env)

    assert (code, said) == (0, "")
    assert lines[:4] == [
        "ok      database database_url",
        "ok      llm main",
        "ok      mcp wiki",
        "ok      api orders",
    ]
    assert lines[-1] == "everything that was tested works"
    assert api.asked == ["GET /v1"]  # and none of its endpoints


@pytest.mark.docker
@pytest.mark.ac("AC-001-6")
def test_ac_001_6_tools_without_a_class_are_listed_with_those_that_seem_to_read(
    env: dict[str, str], tmp_path: Path
) -> None:
    fake = ScriptedLlm(key=env["LLM"])
    fake.say("ok")
    with fake.served() as url, orders() as api:
        _, lines, _ = run(written(tmp_path, url, api.server_port), env)

    tools = {line.split()[2] + " " + line.split()[3]: line for line in lines if " tool " in line}
    listed = "\n".join(line for line in lines if line.startswith("note    tool"))
    for name, reads in (
        ("mcp.wiki.search:", True),
        ("mcp.wiki.create_page:", False),
        ("api.orders.GET /orders:", True),
        ("api.orders.POST /orders:", False),
    ):
        (line,) = [line for line in lines if name in line]
        assert "has no class and needs approval" in line
        assert ('write "read" for it' in line) is reads
    assert "delete_page" not in listed
    assert "DELETE" not in listed
    assert tools


@pytest.mark.docker
@pytest.mark.ac("AC-001-6")
def test_ac_001_6_class_for_all_the_rest_is_a_class(env: dict[str, str], tmp_path: Path) -> None:
    fake = ScriptedLlm(key=env["LLM"])
    fake.say("ok")
    with fake.served() as url, orders() as api:
        changes = {
            "    tools: {delete": "    default_class: approval\n    tools: {delete",
            "    operations:": "    default_class: read\n    operations:",
        }
        _, lines, _ = run(written(tmp_path, url, api.server_port, **changes), env)

    assert not [line for line in lines if " tool " in line]


FAILS: dict[str, tuple[dict[str, str], str]] = {
    "llm": ({"name: main": "name: main"}, "FAILED  llm main: auth: "),
    "mcp": ({f'"{SERVER}"': '"-c", "raise SystemExit(2)"'}, "FAILED  mcp wiki: "),
    "mcp tool": ({"{delete_page:": "{delete_pages:"}, 'FAILED  mcp wiki: tools: "delete_pages"'),
    "api": ({"/v1": "/v1"}, "FAILED  api orders: HTTP 503"),
    "api endpoint": (
        {'"DELETE /orders/{id}": forbidden': '"DELETE /order": forbidden'},
        'FAILED  api orders: apis[orders].operations: "DELETE /order" is not an endpoint',
    ),
    "api key": ({}, "FAILED  api orders: HTTP 401: the key is refused"),
    "mcp that says why": (
        {f'"{SERVER}"': '"-c", "raise SystemExit(\'missing setting WIKI_URL\')"'},
        "FAILED  mcp wiki: ConnectionClosedError: Connection closed. It wrote: missing setting",
    ),
    "alarm": (
        {"\ndatabase_url:": "\nemergency_webhook: ${LLM}\ndatabase_url:"},
        "FAILED  alarm emergency_webhook: is not a web address",
    ),
    "database": ({}, "FAILED  database database_url: the database cannot be used"),
}


@pytest.mark.docker
@pytest.mark.ac("AC-001-1")
@pytest.mark.parametrize("what", FAILS)
def test_ac_001_1_entry_that_fails_is_told_with_its_reason_and_the_command_ends_with_1(
    env: dict[str, str], tmp_path: Path, what: str
) -> None:
    changes, reason = FAILS[what]
    fake = ScriptedLlm(key="another" if what == "llm" else env["LLM"])
    fake.say("ok")
    if what == "api key":
        env["ORDERS"] = "orders-of-somebody-else"
    if what == "database":
        env["DB"] = f"postgresql://mindo:{PASSWORD}@127.0.0.1:9/mindo"
    with fake.served() as url, orders() as api:
        api.status = 503 if what == "api" else 200
        code, lines, _ = run(written(tmp_path, url, api.server_port, **changes), env)

    assert code == 1
    failed = [line for line in lines if line.startswith("FAILED")]
    assert len(failed) == 1
    assert failed[0].startswith(reason)
    # The others are tested all the same, and what failed stands at the end.
    assert sum(line.startswith("ok") for line in lines) == (4 if what == "alarm" else 3)
    assert lines[-2:] == [failed[0], "1 entry failed"]


@pytest.mark.ac("AC-001-1")
def test_ac_001_1_file_that_is_wrong_is_told_and_nothing_is_tested(tmp_path: Path) -> None:
    path = written(tmp_path, "https://llm.example.com/v1", 9, **{"model: m": "modle: m"})

    code, lines, said = run(path, {"DB": "x", "LLM": "yy", "ORDERS": "zz"})

    assert (code, lines) == (1, [])
    assert "llm[main].model: is required" in said


@pytest.fixture
async def there() -> AsyncIterator[FakeSlack]:
    async with slack() as one:
        yield one


SLACK = """
database_url: ${DB}
llm: [{name: main, url: "http://127.0.0.1:9/v1", token: "${LLM}", model: m}]
messengers:
  - {name: work, kind: slack, bot_token: "${BOT}", app_token: "${APP}",
     conversations: [{id: C1, report: true}, {id: C404}]}
people: [{name: r1, roles: [requester, approver], ids: {work: U1}}]
"""


async def of_messenger(folder: Path, there: FakeSlack, text: str = SLACK) -> list[Finding]:
    (folder / "mindo.yaml").write_text(text, encoding="utf-8")
    env = {
        "DB": "postgresql://x:yyyyyyyy@127.0.0.1:9/z",
        "LLM": "llm-Zq9Kx7Lm",
        "BOT": BOT,
        "APP": APP,
    }
    config = load_config(folder / "mindo.yaml", env=env)
    redactor = Redactor(config.secret_values())
    found = await check(
        config, redactor, folder, adapter=lambda one, mode: Slack(BOT, APP, api=there.api)
    )
    return [one for one in found if one.kind == "messenger"]


@pytest.mark.ac("AC-001-1", "AC-006-2")
async def test_ac_006_2_permissions_that_are_missing_are_told_by_the_command(
    there: FakeSlack, tmp_path: Path
) -> None:
    there.scopes = there.scopes.replace("reactions:write,", "")

    found = await of_messenger(tmp_path, there)

    shown = findings_shown(found)
    assert "FAILED  messenger work: bot_token: missing permissions: reactions:write" in shown
    assert "FAILED  messenger work: conversation C404: channel_not_found" in shown
    assert shown.endswith("1 entry failed\n")
    assert there.reactions == []
    assert there.texts() == []


@pytest.mark.ac("AC-001-1")
async def test_ac_001_1_messenger_that_works_and_one_without_reports(
    there: FakeSlack, tmp_path: Path
) -> None:
    good = SLACK.replace(", {id: C404}", "")
    assert await of_messenger(tmp_path, there, good) == [Finding("ok", "messenger", "work")]

    quiet, ok = await of_messenger(tmp_path, there, good.replace(", report: true", ""))
    assert (quiet.result, ok.result) == ("note", "ok")
    assert "report: true" in quiet.words


def test_findings_stay_on_their_lines_whatever_they_say() -> None:
    odd = Finding("failed", "api", "orders", "a\nFAILED\x1b[31m‮ " + "x" * 2_000)

    first, last = findings_shown([odd]).splitlines()

    assert first.startswith("FAILED  api orders: a FAILED?[31m? xxx")
    assert len(first) < 600
    assert last == "1 entry failed"


@pytest.mark.docker
@pytest.mark.ac("AC-001-1")
@pytest.mark.parametrize(("status", "note"), [(404, False), (403, True)])
def test_ac_001_1_api_with_nothing_at_its_base_address_is_no_failure(
    env: dict[str, str], tmp_path: Path, status: int, note: bool
) -> None:
    fake = ScriptedLlm(key=env["LLM"])
    fake.say("ok")
    with fake.served() as url, orders() as api:
        api.status = status
        code, lines, _ = run(written(tmp_path, url, api.server_port), env)

    assert code == 0
    assert "ok      api orders" in lines
    assert any(line.startswith("note    api orders: HTTP 403") for line in lines) is note


@pytest.mark.docker
@pytest.mark.ac("AC-001-1")
def test_ac_001_1_what_was_not_tested_is_told(env: dict[str, str], tmp_path: Path) -> None:
    more = """
emergency_webhook: ${HOOK}
people: [{name: r1, roles: [requester], display_names: {chat: r1}}]
resources: [{name: shop, repo: example-org/shop, token: "${ORDERS}", check: make test}]
executor_hub: {listen: "0.0.0.0:8443", tls_cert: ./a.crt, tls_key: ./a.key}
executors: [{name: office-pc, token: "${ORDERS}"}]
messengers:
  - {name: chat, kind: other, mode: desktop, conversations: [{screen_name: room, report: true}],
     desktop: {executor: office-pc, profile: ./chat.yaml}}
"""
    fake = ScriptedLlm(key=env["LLM"])
    fake.say("ok")
    with fake.served() as url, orders() as api:
        path = written(tmp_path, url, api.server_port)
        path.write_text(path.read_text("utf-8") + more, encoding="utf-8")
        env["HOOK"] = "https://hooks.example.com/services/Zq9Kx7Lm2Pw4"
        code, lines, said = run(path, env)

    assert (code, said) == (1, "")
    shown = "\n".join(lines)
    assert "FAILED  messenger chat: other cannot be reached by desktop" in shown
    for note in (
        "messenger chat: is read and written on the screen",
        "resource shop: was not tested",
        "executor office-pc: was not tested",
        "alarm emergency_webhook: was not tested",
    ):
        assert f"note    {note}" in shown


@pytest.mark.docker
@pytest.mark.ac("AC-001-1")
def test_ac_001_1_what_a_server_offers_badly_is_a_note(env: dict[str, str], tmp_path: Path) -> None:
    fake = ScriptedLlm(key=env["LLM"])
    fake.say("ok")
    with fake.served() as url, orders() as api:
        odd = {f'"{SERVER}"': f'"{SERVER}", "--odd"'}
        code, lines, _ = run(written(tmp_path, url, api.server_port, **odd), env)

    assert code == 0
    assert "ok      mcp wiki" in lines
    assert any(line.startswith("note    mcp wiki: ") and "more than once" in line for line in lines)

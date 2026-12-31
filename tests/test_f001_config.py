"""Reading and validating the configuration file."""

import random
import time
import traceback
import tracemalloc
from datetime import timedelta
from pathlib import Path

import pytest

from mindo.config import ConfigError, load_config

ENV = {
    "DB_URL": "postgresql://mindo:db-password-1@db/mindo",
    "LLM_TOKEN": "llm-token-1",
    "WIKI_TOKEN": "wiki-token-1",
    "WIKI_EXTRA": "wiki-extra-1",
    "ORDERS_TOKEN": "orders-token-1",
    "SLACK_BOT": "slack-bot-1",
    "SLACK_APP": "slack-app-1",
    "SHOP_TOKEN": "shop-token-1",
    "WEBHOOK": "https://hooks.example.com/emergency-1",
    "PC_TOKEN": "pc-token-1",
}

VALID = """\
database_url: ${DB_URL}
llm:
  - name: main
    url: https://llm.example.com/v1
    token: ${LLM_TOKEN}
    model: my-model
mcp_servers:
  - name: wiki
    url: https://mcp.example.com/mcp
    token: ${WIKI_TOKEN}
    env:
      EXTRA: ${WIKI_EXTRA}
    default_class: read
    tools:
      delete_page: approval
apis:
  - name: orders
    base_url: https://api.example.com
    auth:
      type: bearer
      token: ${ORDERS_TOKEN}
    endpoints:
      - method: GET
        path: /orders/{id}
        description: Read one order
    operations:
      "GET /orders/{id}": read
messengers:
  - name: work
    kind: slack
    mode: api
    bot_token: ${SLACK_BOT}
    app_token: ${SLACK_APP}
    conversations:
      - id: C0000000001
        report: true
people:
  - name: requester-1
    roles: [requester, approver]
    ids:
      work: U0000000001
resources:
  - name: shop
    repo: example-org/shop
    token: ${SHOP_TOKEN}
    check: make test
watches:
  - name: shop-health
    every: 1m
    check:
      type: http
      url: https://shop.example.com/health
    report_to:
      messenger: work
      conversation: C0000000001
    allowed_fixes:
      - resource: shop
allowed_hosts: [pypi.org]
emergency_webhook: ${WEBHOOK}
executor_hub:
  listen: 0.0.0.0:8443
  tls_cert: ./hub.crt
  tls_key: ./hub.key
executors:
  - name: office-pc
    token: ${PC_TOKEN}
"""


def write(tmp_path: Path, text: str | bytes) -> Path:
    path = tmp_path / "mindo.yaml"
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def problems(tmp_path: Path, text: str | bytes, env: dict[str, str] | None = None) -> list[str]:
    with pytest.raises(ConfigError) as raised:
        load_config(write(tmp_path, text), env=ENV if env is None else env)
    return [f"{problem.where}: {problem.message}" for problem in raised.value.problems]


def test_valid_file_loads_with_defaults(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, VALID), env=ENV)

    assert config.llm[0].name == "main"
    assert config.llm[0].format == "openai"
    assert config.llm[0].token.reveal() == "llm-token-1"
    assert config.limits.concurrent_tasks == 3
    assert config.limits.task_steps == 50
    assert config.retention.records == timedelta(days=3 * 365)
    assert config.retention.workspaces == timedelta(days=7)
    assert config.resources[0].default_branch == "main"
    assert config.resources[0].protected_paths == [".github/workflows/**"]
    assert config.watches[0].every == timedelta(minutes=1)
    assert config.messengers[0].conversations[0].watch is True


def test_secret_values_do_not_show_when_printed(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, VALID), env=ENV)

    printed = f"{config!r} {config.llm[0].token} {config.llm[0].token!r}"

    assert "llm-token-1" not in printed
    assert "db-password-1" not in printed


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_missing_required_key_names_item_and_key(tmp_path: Path) -> None:
    text = VALID.replace("    model: my-model\n", "")

    found = problems(tmp_path, text)

    assert any(line.startswith("llm[main].model:") for line in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_wrong_type_names_item_and_key(tmp_path: Path) -> None:
    text = VALID + "limits:\n  concurrent_tasks: three\n"

    found = problems(tmp_path, text)

    assert any(line.startswith("limits.concurrent_tasks:") for line in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_unknown_key_is_reported(tmp_path: Path) -> None:
    text = VALID.replace("    model: my-model\n", "    model: my-model\n    modle: typo\n")

    found = problems(tmp_path, text)

    assert any(line.startswith("llm[main].modle:") for line in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_reference_to_unknown_item_is_reported(tmp_path: Path) -> None:
    text = VALID.replace("      conversation: C0000000001", "      conversation: C9999999999")

    found = problems(tmp_path, text)

    assert any(line.startswith("watches[shop-health].report_to:") for line in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_every_problem_is_reported_at_once(tmp_path: Path) -> None:
    text = VALID.replace("    model: my-model\n", "").replace("    check: make test\n", "")

    found = problems(tmp_path, text)

    assert any(line.startswith("llm[main].model:") for line in found), found
    assert any(line.startswith("resources[shop].check:") for line in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_empty_file_is_reported(tmp_path: Path) -> None:
    found = problems(tmp_path, "")

    assert any(line.startswith("database_url:") for line in found), found
    assert any(line.startswith("llm:") for line in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_missing_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as raised:
        load_config(tmp_path / "nowhere.yaml", env=ENV)

    assert "nowhere.yaml" in raised.value.problems[0].message


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_duplicate_key_names_key_and_line(tmp_path: Path) -> None:
    text = VALID.replace("    model: my-model\n", "    model: my-model\n    model: other\n")

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "model twice" in found[0], found
    assert "line 7" in found[0], found


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_repeated_key_that_is_not_a_setting_is_not_named(tmp_path: Path) -> None:
    text = VALID.replace(ENV_LINES, ENV_LINES + "      EXTRA: ${WIKI_EXTRA}\n")

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "twice" in found[0]
    assert "line 13" in found[0], found
    assert "EXTRA" not in found[0]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_key_that_is_not_plain_text_is_reported(tmp_path: Path) -> None:
    text = VALID.replace("database_url: ${DB_URL}", "database_url: {{ DB_URL }}")

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "line 1" in found[0], found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_person_nobody_could_recognise_is_reported(tmp_path: Path) -> None:
    text = VALID.replace("    ids:\n      work: U0000000001\n", "")

    found = problems(tmp_path, text)

    assert any(line.startswith("people[requester-1]:") for line in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_half_of_the_api_tokens_is_reported(tmp_path: Path) -> None:
    text = VALID.replace("    mode: api\n", "").replace("    app_token: ${SLACK_APP}\n", "")

    found = problems(tmp_path, text)

    matching = [line for line in found if line.startswith("messengers[work]:")]
    assert matching, found
    assert "app_token" in matching[0]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_byte_order_mark_is_reported(tmp_path: Path) -> None:
    found = problems(tmp_path, b"\xef\xbb\xbf" + VALID.encode("utf-8"))

    assert len(found) == 1
    assert "byte order mark" in found[0]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_file_that_is_not_utf8_is_reported(tmp_path: Path) -> None:
    text = VALID.replace("description: Read one order", "description: 주문 조회")

    found = problems(tmp_path, text.encode("cp949"))

    assert len(found) == 1
    assert "UTF-8" in found[0]
    assert "line 25" in found[0], found


SECRET_PLACES = [
    ("database_url", "database_url: ${DB_URL}", "database_url: postgresql://u:literal-1@db/x"),
    ("llm[main].token", "token: ${LLM_TOKEN}", "token: literal-1"),
    ("mcp_servers[wiki].token", "token: ${WIKI_TOKEN}", "token: literal-1"),
    (
        "mcp_servers[wiki].env[line 12]",
        "EXTRA: ${WIKI_EXTRA}",
        "EXTRA: ghp_Zq9Kx7Lm2Pw4Rt6Yb8Nc1Vd3Hf5Jliteral-1",
    ),
    (
        "mcp_servers[wiki].env[line 12]",
        "EXTRA: ${WIKI_EXTRA}",
        "EXTRA: postgresql://wiki:literal-1@db/wiki",
    ),
    ("mcp_servers[wiki].env[line 12]", "EXTRA: ${WIKI_EXTRA}", "WIKI_PASSWORD: literal-1"),
    ("mcp_servers[wiki].env[line 12]", "EXTRA: ${WIKI_EXTRA}", "apiKey: literal-1"),
    ("mcp_servers[wiki].env[line 12]", "EXTRA: ${WIKI_EXTRA}", "EXTRA: x-${WIKI_EXTRA}-literal-1"),
    ("apis[orders].auth.token", "token: ${ORDERS_TOKEN}", "token: literal-1"),
    ("messengers[work].bot_token", "bot_token: ${SLACK_BOT}", "bot_token: literal-1"),
    ("messengers[work].app_token", "app_token: ${SLACK_APP}", "app_token: literal-1"),
    ("resources[shop].token", "token: ${SHOP_TOKEN}", "token: literal-1"),
    (
        "emergency_webhook",
        "emergency_webhook: ${WEBHOOK}",
        "emergency_webhook: https://x/literal-1",
    ),
    ("executors[office-pc].token", "token: ${PC_TOKEN}", "token: literal-1"),
]


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize(("where", "reference", "literal"), SECRET_PLACES)
def test_ac_001_3_literal_secret_is_refused(
    tmp_path: Path, where: str, reference: str, literal: str
) -> None:
    assert VALID.count(reference) == 1

    found = problems(tmp_path, VALID.replace(reference, literal))

    matching = [line for line in found if line.startswith(f"{where}:")]
    assert matching, found
    assert "environment variable" in matching[0]
    assert "${" in matching[0]
    assert all("literal-1" not in line for line in found)


AUTH_BLOCK = "      type: bearer\n      token: ${ORDERS_TOKEN}\n"
OTHER_AUTH = [
    ("value", "      type: header\n      header: X-Api-Key\n      value: {}\n"),
    ("password", "      type: basic\n      username: mindo\n      password: {}\n"),
]


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize(("key", "block"), OTHER_AUTH)
def test_ac_001_3_literal_api_key_or_password_is_refused(
    tmp_path: Path, key: str, block: str
) -> None:
    assert VALID.count(AUTH_BLOCK) == 1
    accepted = load_config(
        write(tmp_path, VALID.replace(AUTH_BLOCK, block.format("${ORDERS_TOKEN}"))), env=ENV
    )
    assert getattr(accepted.apis[0].auth, key).reveal() == "orders-token-1"

    found = problems(tmp_path, VALID.replace(AUTH_BLOCK, block.format("literal-1")))

    matching = [line for line in found if line.startswith(f"apis[orders].auth.{key}:")]
    assert matching, found
    assert "environment variable" in matching[0]
    assert all("literal-1" not in line for line in found)


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_literal_secret_stays_out_of_the_traceback(tmp_path: Path) -> None:
    text = VALID.replace("token: ${LLM_TOKEN}", "token: literal-1")

    with pytest.raises(ConfigError) as raised:
        load_config(write(tmp_path, text), env=ENV)

    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert "literal-1" not in every_trace_of(raised.value)


def every_trace_of(error: BaseException) -> str:
    """Everything a log or a debugger could show for this error, its chain included."""
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        parts.append("".join(traceback.format_exception(current)))
        parts.append(repr(current))
        parts.append(str(current))
        current = current.__cause__ or current.__context__
    return "\n".join(parts)


BASIC_AUTH = AUTH_BLOCK.replace("bearer", "basic").replace(
    "token: ${ORDERS_TOKEN}", "username: mindo\n      password: ${ORDERS_TOKEN}"
)
HEADER_AUTH = AUTH_BLOCK.replace("bearer", "header").replace(
    "token: ${ORDERS_TOKEN}", "header: X-Api-Key\n      value: ${ORDERS_TOKEN}"
)
# Every place a secret goes: the text of a valid file and the one line that holds the secret.
SECRET_LINES = [
    *[(VALID, reference) for _where, reference, _literal in SECRET_PLACES],
    (VALID.replace(AUTH_BLOCK, BASIC_AUTH), "password: ${ORDERS_TOKEN}"),
    (VALID.replace(AUTH_BLOCK, HEADER_AUTH), "value: ${ORDERS_TOKEN}"),
]
# First characters that mean something to YAML, so the line may not even parse.
HOSTILE_STARTS = [
    "",
    "!",
    "!!",
    "!!python/object:os.system ",
    "*",
    "&",
    "@",
    "%",
    "`",
    "|",
    ">",
    "[",
    "{",
    '"',
    "'",
    "#",
    "?",
    "- ",
    ": ",
    "x: ",
    ",",
    "~",
    "=",
    "<<",
    "\t",
]


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize("start", HOSTILE_STARTS)
@pytest.mark.parametrize(("valid_text", "reference"), SECRET_LINES)
def test_ac_001_3_literal_secret_never_leaks_whatever_it_starts_with(
    tmp_path: Path, valid_text: str, reference: str, start: str
) -> None:
    assert valid_text.count(reference) == 1
    key = reference.partition(":")[0]
    text = valid_text.replace(reference, f"{key}: {start}literal-1")

    try:
        config = load_config(write(tmp_path, text), env=ENV)
    except ConfigError as error:
        assert error.__cause__ is None
        assert error.__context__ is None
        assert "literal-1" not in every_trace_of(error)
    else:
        # YAML read the line as something else (a comment, say), so no secret was taken.
        assert "literal-1" not in repr(config)


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize("written", ["*literal-1", "@literal-1", "%literal-1", "`literal-1"])
def test_ac_001_3_secret_line_that_does_not_parse_says_to_use_a_variable(
    tmp_path: Path, written: str
) -> None:
    found = problems(tmp_path, VALID.replace("token: ${LLM_TOKEN}", f"token: {written}"))

    assert len(found) == 1
    assert "line 5" in found[0], found
    assert "environment variable" in found[0]
    assert "${" in found[0]


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_database_address_that_does_not_parse_says_to_use_a_variable(
    tmp_path: Path,
) -> None:
    text = VALID.replace("database_url: ${DB_URL}", "database_url: postgresql://u:pw: x@db/x")

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "line 1" in found[0], found
    assert "environment variable" in found[0]


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_literal_that_looks_like_a_tag_is_refused_at_its_key(tmp_path: Path) -> None:
    text = VALID.replace(AUTH_BLOCK, BASIC_AUTH).replace(
        "password: ${ORDERS_TOKEN}", "password: !Passw0rd-literal-1"
    )

    found = problems(tmp_path, text)

    matching = [line for line in found if line.startswith("apis[orders].auth.password:")]
    assert matching, found
    assert "environment variable" in matching[0]
    assert all("literal-1" not in line for line in found)


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_reference_inside_other_text_is_refused(tmp_path: Path) -> None:
    text = VALID.replace("token: ${LLM_TOKEN}", "token: Bearer ${LLM_TOKEN}")

    found = problems(tmp_path, text)

    assert any(line.startswith("llm[main].token:") for line in found), found


@pytest.mark.ac("AC-001-5")
def test_ac_001_5_unset_variable_is_named(tmp_path: Path) -> None:
    env = {name: value for name, value in ENV.items() if name != "SHOP_TOKEN"}

    found = problems(tmp_path, VALID, env=env)

    matching = [line for line in found if line.startswith("resources[shop].token:")]
    assert matching, found
    assert "SHOP_TOKEN" in matching[0]


@pytest.mark.ac("AC-001-5")
def test_ac_001_5_empty_variable_is_named_and_other_values_stay_hidden(tmp_path: Path) -> None:
    env = {**ENV, "LLM_TOKEN": ""}

    found = problems(tmp_path, VALID, env=env)

    matching = [line for line in found if line.startswith("llm[main].token:")]
    assert matching, found
    assert "LLM_TOKEN" in matching[0]
    assert all(value not in line for line in found for value in ENV.values())


@pytest.mark.ac("AC-001-5")
def test_ac_001_5_variable_holding_only_spaces_counts_as_empty(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID, env={**ENV, "LLM_TOKEN": "   "})

    matching = [line for line in found if line.startswith("llm[main].token:")]
    assert matching, found
    assert "LLM_TOKEN" in matching[0]


@pytest.mark.ac("AC-001-5")
def test_ac_001_5_secrets_come_from_the_process_environment_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("SHOP_TOKEN")
    path = write(tmp_path, VALID)

    with pytest.raises(ConfigError) as raised:
        load_config(path)
    assert [problem.where for problem in raised.value.problems] == ["resources[shop].token"]

    monkeypatch.setenv("SHOP_TOKEN", "shop-token-2")
    assert load_config(path).resources[0].token.reveal() == "shop-token-2"


@pytest.mark.ac("AC-013-9")
@pytest.mark.parametrize("value", ["4y", "1096d", "30000h", "3000000y", "1000000000d"])
def test_ac_013_9_retention_longer_than_three_years_is_refused(tmp_path: Path, value: str) -> None:
    found = problems(tmp_path, VALID + f"retention:\n  records: {value}\n")

    matching = [line for line in found if line.startswith("retention.records:")]
    assert matching, found
    assert "3 years" in matching[0]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_absurdly_long_interval_is_reported(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID.replace("    every: 1m\n", "    every: 99999999999y\n"))

    assert any(line.startswith("watches[shop-health].every:") for line in found), found


@pytest.mark.ac("AC-013-9")
@pytest.mark.parametrize(
    ("value", "days"), [("3y", 1095), ("1095d", 1095), ("90d", 90), ("1y", 365)]
)
def test_ac_013_9_retention_up_to_three_years_is_accepted(
    tmp_path: Path, value: str, days: int
) -> None:
    config = load_config(write(tmp_path, VALID + f"retention:\n  records: {value}\n"), env=ENV)

    assert config.retention.records == timedelta(days=days)


BAD_ADDRESSES = [
    ("apis[orders].base_url", "base_url: https://api.example.com", "'http://[localhost]:8080'"),
    ("apis[orders].base_url", "base_url: https://api.example.com", "'https://api.example.com]'"),
    ("mcp_servers[wiki].url", "url: https://mcp.example.com/mcp", "'http://[::1:3000/mcp'"),
    ("llm[main].url", "url: https://llm.example.com/v1", "not an address"),
    ("llm[main].url", "url: https://llm.example.com/v1", "https://"),
    (
        "watches[shop-health].check.url",
        "url: https://shop.example.com/health",
        "ftp://shop.example.com",
    ),
]


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(("where", "line", "bad"), BAD_ADDRESSES)
def test_ac_001_2_address_that_is_not_one_is_reported(
    tmp_path: Path, where: str, line: str, bad: str
) -> None:
    assert VALID.count(line) == 1
    key = line.partition(":")[0]

    found = problems(tmp_path, VALID.replace(line, f"{key}: {bad}"))

    assert any(entry.startswith(f"{where}:") for entry in found), found


def test_values_that_look_like_dates_or_odd_numbers_stay_as_written(tmp_path: Path) -> None:
    text = (
        VALID.replace("model: my-model", "model: 2026-02-30")
        .replace("id: C0000000001", "id: 0123")
        .replace("conversation: C0000000001", "conversation: 0123")
        .replace("check: make test", "check: 2026-99-99")
        .replace("work: U0000000001", "work: 1234567890")
    )

    config = load_config(write(tmp_path, text), env=ENV)

    assert config.llm[0].model == "2026-02-30"
    assert config.messengers[0].conversations[0].id == "0123"
    assert config.resources[0].check == "2026-99-99"
    assert config.people[0].ids == {"work": "1234567890"}


UNREADABLE_VALUES = [
    "!!int x",
    "!!bool x",
    "!!timestamp x",
    "!!python/object:os.system x",
    "9" * 5000,
    "0",
    "-3",
    "2.5",
]


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize("value", UNREADABLE_VALUES)
def test_ac_001_2_value_that_cannot_be_a_limit_is_reported(tmp_path: Path, value: str) -> None:
    found = problems(tmp_path, VALID + f"limits:\n  task_steps: {value}\n")

    assert len(found) == 1
    assert found[0].startswith("limits.task_steps:") or "line 68" in found[0], found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_alias_is_refused_with_its_line(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID + "more_hosts: *hosts\n")

    assert len(found) == 1
    assert "alias" in found[0]
    assert "line 67" in found[0], found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_anchor_is_refused_with_its_line(tmp_path: Path) -> None:
    text = VALID.replace("allowed_hosts: [pypi.org]", "allowed_hosts: &hosts [pypi.org]")

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "anchor" in found[0]
    assert "line 58" in found[0], found


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_literal_that_looks_like_an_anchor_is_refused(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID.replace("token: ${WIKI_TOKEN}", "token: &literal-1"))

    assert len(found) == 1
    assert "line 10" in found[0], found
    assert "environment variable" in found[0]
    assert "literal-1" not in found[0]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_file_nested_too_deeply_is_refused(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID + "deep: " + "[" * 20000 + "]" * 20000 + "\n")

    assert len(found) == 1
    assert found[0].startswith("file:")


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_key_that_is_a_number_is_refused_with_its_line(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID + "1: one\n")

    assert len(found) == 1
    assert "line 67" in found[0], found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_file_that_is_too_large_is_refused(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID + "# padding\n" * 100_000)

    assert len(found) == 1
    assert "larger" in found[0]


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(
    ("where", "old", "new"),
    [
        ("watches[shop-health].every", "    every: 1m\n", "    every: 0s\n"),
        ("watches[shop-health].every", "    every: 1m\n", "    every: " + "9" * 5000 + "y\n"),
        ("watches[shop-health].every", "    every: 1m\n", "    every: soon\n"),
        ("watches[shop-health].every", "    every: 1m\n", "    every: 60\n"),
    ],
)
def test_ac_001_2_interval_that_is_not_one_is_reported(
    tmp_path: Path, where: str, old: str, new: str
) -> None:
    assert VALID.count(old) == 1

    found = problems(tmp_path, VALID.replace(old, new))

    assert any(entry.startswith(f"{where}:") for entry in found), found
    assert all(len(entry) < 300 for entry in found), "the message repeats the value"


@pytest.mark.ac("AC-013-9")
def test_ac_013_9_retention_of_zero_is_refused(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID + "retention:\n  records: 0d\n")

    assert any(entry.startswith("retention.records:") for entry in found), found


DAMAGE = [
    *"!*&@%`|>[]{}\"'#?-:,~=<$\\ \t\n",
    "literal-1",
    "!!int ",
    "!!python/object:os.system ",
    "\x00",
    chr(0x2028),
    "한글",
    "1e999",
    "- ",
    ": ",
    "---\n",
]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_a_damaged_file_loads_or_is_refused_and_nothing_else(tmp_path: Path) -> None:
    damage = random.Random(20261230)
    path = tmp_path / "mindo.yaml"
    refused = 0

    for _ in range(400):
        text = VALID
        for _ in range(damage.randint(1, 4)):
            at = damage.randrange(len(text))
            text = text[:at] + damage.choice(DAMAGE) + text[at + damage.choice([0, 0, 1, 5]) :]
        path.write_text(text, encoding="utf-8")
        try:
            load_config(path, env=ENV)
        except ConfigError as error:
            refused += 1
            assert error.__cause__ is None
            assert error.__context__ is None
            shown = every_trace_of(error)
            assert all(value not in shown for value in ENV.values())

    assert refused > 300


AUTH_LINES = "    auth:\n" + AUTH_BLOCK
ENV_LINES = "    env:\n      EXTRA: ${WIKI_EXTRA}\n"
LLM_LINES = (
    "  - name: main\n    url: https://llm.example.com/v1\n"
    "    token: ${LLM_TOKEN}\n    model: my-model\n"
)
EXECUTOR_LINES = "  - name: office-pc\n    token: ${PC_TOKEN}\n"
# A literal secret with a comma, written without quotes inside {...}: YAML ends the value
# at the comma and reads the rest as a key.
BRACED_SECRETS = [
    (AUTH_LINES, "    auth: {type: basic, username: mindo, password: Zq9,Kx7}\n", 19),
    (AUTH_LINES, "    auth: {type: basic, username: mindo, password: Zq9,Kx7,Kx7}\n", 19),
    (AUTH_LINES, "    auth: {type: header, header: X-Api-Key, value: Zq9,Kx7}\n", 19),
    (ENV_LINES, "    env: {EXTRA: Zq9,Kx7}\n", 11),
    (LLM_LINES, "  - {name: main, url: https://llm.example.com/v1, token: Zq9,Kx7, model: m}\n", 3),
    (EXECUTOR_LINES, "  - {name: office-pc, token: Zq9,Kx7}\n", None),
]


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize(("block", "braced", "line"), BRACED_SECRETS)
def test_ac_001_3_literal_secret_with_a_comma_inside_braces_never_leaks(
    tmp_path: Path, block: str, braced: str, line: int | None
) -> None:
    assert VALID.count(block) == 1

    with pytest.raises(ConfigError) as raised:
        load_config(write(tmp_path, VALID.replace(block, braced)), env=ENV)

    shown = every_trace_of(raised.value)
    assert "Kx7" not in shown
    assert "Zq9" not in shown
    if line is not None:
        assert f"line {line}" in shown


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_unknown_key_that_does_not_look_like_a_setting_is_not_shown(
    tmp_path: Path,
) -> None:
    text = VALID.replace("    model: my-model\n", "    model: my-model\n    Kx7-Zq9: 1\n")

    found = problems(tmp_path, text)

    assert any(e.startswith("llm[main] (line 7):") and "unknown key" in e for e in found), found
    assert all("Kx7" not in entry for entry in found)


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize("written", ["[literal-1", "{literal-1", '"literal-1', "'literal-1"])
def test_ac_001_3_unfinished_secret_value_points_at_its_own_line(
    tmp_path: Path, written: str
) -> None:
    found = problems(tmp_path, VALID.replace("token: ${LLM_TOKEN}", f"token: {written}"))

    assert len(found) == 1
    assert "line 5" in found[0], found
    assert "environment variable" in found[0]
    assert "literal-1" not in found[0]


CONVERSATION = "      - id: C0000000001\n        report: true\n"
HTTP_CHECK = "      type: http\n      url: https://shop.example.com/health\n"
TOOL_CHECK = "      type: tool\n      tool: {}\n      expect:\n        path: status\n{}"
HUB = "executor_hub:\n  listen: 0.0.0.0:8443\n  tls_cert: ./hub.crt\n  tls_key: ./hub.key\n"
ENDPOINTS = (
    "    endpoints:\n      - method: GET\n        path: /orders/{id}\n"
    "        description: Read one order\n"
)
WEB = (
    "    web:\n      executor: {}\n      url: https://chat.example.com\n"
    "      profile: ./work-web.yaml\n"
)
# Each rule of the file: what to change in a valid file, and where the problem is reported.
BROKEN_RULES = [
    ("mcp_servers[wiki]", "    url: https://mcp.example.com/mcp\n", ""),
    (
        "mcp_servers[wiki]",
        "    url: https://mcp.example.com/mcp\n",
        "    url: https://mcp.example.com/mcp\n    command: [run-wiki]\n",
    ),
    ("apis[orders].auth", AUTH_BLOCK, "      type: bearer\n"),
    ("apis[orders].auth", AUTH_BLOCK, "      type: header\n      value: ${ORDERS_TOKEN}\n"),
    ("apis[orders].auth", AUTH_BLOCK, "      type: basic\n      password: ${ORDERS_TOKEN}\n"),
    ("apis[orders]", ENDPOINTS, ""),
    ("apis[orders]", ENDPOINTS, "    openapi: ./orders.yaml\n" + ENDPOINTS),
    ("executor_hub", HUB, ""),
    ("executor_hub", "  tls_key: ./hub.key\n", ""),
    ("executor_hub", "  tls_cert: ./hub.crt\n  tls_key: ./hub.key\n", ""),
    (
        "executor_hub",
        "  tls_key: ./hub.key\n",
        "  tls_key: ./hub.key\n  local_listen: 0.0.0.0:8442\n",
    ),
    ("llm", LLM_LINES, ""),
    ("llm[main].name", LLM_LINES, LLM_LINES + LLM_LINES),
    (
        "messengers[work].conversations[1]",
        CONVERSATION,
        CONVERSATION + "      - id: D0000000001\n        kind: one_to_one\n",
    ),
    (
        "messengers[work].conversations[0]",
        CONVERSATION,
        CONVERSATION + "        approver: requester-1\n",
    ),
    ("messengers[work]", "    mode: api\n", "    mode: web\n"),
    ("messengers[work]", "    mode: api\n", "    mode: desktop\n"),
    ("messengers[work]", "    kind: slack\n", "    kind: other\n"),
    ("messengers[work]", CONVERSATION, "      - report: true\n"),
    (
        "messengers[work].web.executor",
        "    conversations:\n",
        WEB.format("nobody") + "    conversations:\n",
    ),
    (
        "messengers[work].conversations[1].approver",
        CONVERSATION,
        CONVERSATION
        + "      - id: D0000000001\n        kind: one_to_one\n        approver: nobody\n",
    ),
    ("watches[shop-health].report_to", "      messenger: work\n", "      messenger: other\n"),
    ("people[requester-1].ids.other", "      work: U0000000001\n", "      other: U0000000001\n"),
    ("people[requester-1].roles", "    roles: [requester, approver]\n", "    roles: []\n"),
    ("people[requester-1].roles[0]", "    roles: [requester, approver]\n", "    roles: [owner]\n"),
    (
        "watches[shop-health].allowed_fixes[0].resource",
        "      - resource: shop\n",
        "      - resource: other\n",
    ),
    (
        "watches[shop-health].allowed_fixes[0].tool",
        "      - resource: shop\n",
        "      - tool: mcp.other.search\n",
    ),
    (
        "watches[shop-health].allowed_fixes[0].tool",
        "      - resource: shop\n",
        "      - tool: search\n",
    ),
    (
        "watches[shop-health].check.tool",
        HTTP_CHECK,
        TOOL_CHECK.format("api.other.GET /health", "        equals: ok\n"),
    ),
    (
        "watches[shop-health].check.expect",
        HTTP_CHECK,
        TOOL_CHECK.format("api.orders.GET /orders/{id}", ""),
    ),
    (
        "watches[shop-health].check.expect",
        HTTP_CHECK,
        TOOL_CHECK.format(
            "api.orders.GET /orders/{id}", "        equals: ok\n        contains: o\n"
        ),
    ),
    ("watches[shop-health].check", HTTP_CHECK, "      type: ping\n"),
    ("watches[shop-health].check.max_seconds", HTTP_CHECK, HTTP_CHECK + "      max_seconds: -1\n"),
    ("watches[shop-health].check.max_seconds", HTTP_CHECK, HTTP_CHECK + "      max_seconds: 0\n"),
    ("watches[shop-health].check.max_seconds", HTTP_CHECK, HTTP_CHECK + "      max_seconds: nan\n"),
    ("watches[shop-health].check.max_seconds", HTTP_CHECK, HTTP_CHECK + "      max_seconds: inf\n"),
    ("allowed_hosts[1]", "allowed_hosts: [pypi.org]", "allowed_hosts: [pypi.org, api.example.com]"),
    ("allowed_hosts[1]", "allowed_hosts: [pypi.org]", "allowed_hosts: [pypi.org, mcp.example.com]"),
    ("allowed_hosts[1]", "allowed_hosts: [pypi.org]", "allowed_hosts: [pypi.org, API.Example.COM]"),
    ("allowed_hosts[0]", "allowed_hosts: [pypi.org]", "allowed_hosts: ['https://pypi.org']"),
    ("allowed_hosts[0]", "allowed_hosts: [pypi.org]", "allowed_hosts: ['pypi.org:443']"),
    ("allowed_hosts[0]", "allowed_hosts: [pypi.org]", "allowed_hosts: ['*.example.com']"),
    ("allowed_hosts[0]", "allowed_hosts: [pypi.org]", "allowed_hosts: [pypi.org.]"),
    ("allowed_hosts[0]", "allowed_hosts: [pypi.org]", "allowed_hosts: ['']"),
    ("resources[shop].repo", "    repo: example-org/shop\n", "    repo: not-a-repo\n"),
    (
        "limits.daily_tokens_warn_percent",
        "executors:\n",
        "limits: {daily_tokens_warn_percent: 101}\nexecutors:\n",
    ),
    (
        "limits.daily_tokens_warn_percent",
        "executors:\n",
        "limits: {daily_tokens_warn_percent: 0}\nexecutors:\n",
    ),
    ("limits.task_steps", "executors:\n", "limits: {task_steps: true}\nexecutors:\n"),
    (
        "proposals.report_to",
        "executors:\n",
        "proposals:\n  report_to:\n    messenger: work\n    conversation: C9999999999\n"
        "executors:\n",
    ),
]


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(("where", "old", "new"), BROKEN_RULES)
def test_ac_001_2_each_rule_of_the_file_is_enforced(
    tmp_path: Path, where: str, old: str, new: str
) -> None:
    assert VALID.count(old) == 1, old

    found = problems(tmp_path, VALID.replace(old, new))

    assert any(entry.startswith(f"{where}:") for entry in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_approver_must_have_the_approver_role(tmp_path: Path) -> None:
    text = VALID.replace("roles: [requester, approver]", "roles: [requester]").replace(
        CONVERSATION,
        CONVERSATION
        + "      - id: D0000000001\n        kind: one_to_one\n        approver: requester-1\n",
    )

    found = problems(tmp_path, text)

    assert any(e.startswith("messengers[work].conversations[1].approver:") for e in found), found


def test_other_ways_to_write_a_valid_file_load(tmp_path: Path) -> None:
    text = (
        VALID.replace(
            "    url: https://mcp.example.com/mcp\n", "    command: [run-wiki, --quiet]\n"
        )
        .replace(ENDPOINTS, "    openapi: ./orders.yaml\n")
        .replace("    mode: api\n", "")
        .replace("    conversations:\n", WEB.format("office-pc") + "    conversations:\n")
        .replace(CONVERSATION, "      - id: C0000000001\n        screen_name: team-ops\n")
        .replace(HTTP_CHECK, TOOL_CHECK.format("mcp.wiki.search", "        contains: ok\n"))
        .replace("allowed_hosts: [pypi.org]", "allowed_hosts: [PyPI.org, files.pythonhosted.org]")
    )

    config = load_config(write(tmp_path, text), env=ENV)

    assert config.mcp_servers[0].command == ["run-wiki", "--quiet"]
    assert config.apis[0].openapi == Path("orders.yaml")
    assert config.messengers[0].uses_api() is True
    assert config.messengers[0].uses_screen() is True
    assert config.watches[0].check.type == "tool"


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_a_file_with_very_many_problems_reports_the_first_ones(tmp_path: Path) -> None:
    text = VALID + "".join(f"extra_{number}: 1\n" for number in range(5000))

    found = problems(tmp_path, text)

    assert len(found) == 201
    assert found[0].startswith("file (line 67):")
    assert "4800 more" in found[-1]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_size_is_checked_before_the_file_is_read(tmp_path: Path) -> None:
    path = tmp_path / "mindo.yaml"
    with path.open("wb") as file:
        file.truncate(50_000_000)

    with pytest.raises(ConfigError) as raised:
        load_config(path, env=ENV)

    assert "larger" in raised.value.problems[0].message


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_text_that_cannot_be_printed_is_refused(tmp_path: Path) -> None:
    half_character = chr(92) + "ud83d"
    text = VALID.replace("name: main", f'name: "{half_character}"')

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "line 3" in found[0], found
    assert found[0].encode("utf-8")


def test_a_character_written_as_two_escapes_is_one_character(tmp_path: Path) -> None:
    stop_sign = chr(92) + "ud83d" + chr(92) + "uded1"
    text = VALID.replace("model: my-model", f'model: "{stop_sign}"')

    config = load_config(write(tmp_path, text), env=ENV)

    assert config.llm[0].model == chr(0x1F6D1)


# Text after a comma (or on a following line) of a secret typed into the file, in a shape
# YAML reads as "key: value". The key is a piece of the secret.
PIECES_READ_AS_KEYS = [
    (EXECUTOR_LINES, "  - {name: office-pc, token: zq9,kx7: ab}\n"),
    (ENV_LINES, "    env: {WIKI_SECRET: Zq9,Kx7: ab}\n"),
    (AUTH_LINES, "    auth: {type: basic, username: mindo, password: Zq9,kx7: ab}\n"),
    (LLM_LINES, LLM_LINES.replace("${LLM_TOKEN}", "zq9\n    kx7: ab")),
    (ENV_LINES, "    env:\n      WIKI_SECRET: zq9\n      kx7: ab\n"),
    ("database_url: ${DB_URL}\n", "database_url: zq9\nkx7: ab\n"),
    ("    app_token: ${SLACK_APP}\n", '    app_token:" Zq9: Kx7\n'),
    ("    token: ${SHOP_TOKEN}\n", "    token:Zq9: Kx7\n"),
]


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize("more", ["", "broken: [x\n"])
@pytest.mark.parametrize(("block", "written"), PIECES_READ_AS_KEYS)
def test_ac_001_3_piece_of_a_secret_read_as_a_key_is_never_shown(
    tmp_path: Path, block: str, written: str, more: str
) -> None:
    assert VALID.count(block) == 1

    with pytest.raises(ConfigError) as raised:
        load_config(write(tmp_path, VALID.replace(block, written) + more), env=ENV)

    shown = every_trace_of(raised.value).lower()
    assert "kx7" not in shown
    assert "zq9" not in shown
    assert "line " in shown


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(
    ("where", "old", "new", "meant"),
    [
        (
            "messengers[work].bot-token",
            "    kind: slack\n",
            "    kind: slack\n    bot-token: x\n",
            "bot_token",
        ),
        (
            "mcp_servers[wiki].defaultClass",
            "    default_class: read\n",
            "    defaultClass: read\n",
            "default_class",
        ),
        ("llm[main].tokn", "    model: my-model\n", "    model: my-model\n    tokn: x\n", "token"),
    ],
)
def test_ac_001_2_mistyped_setting_is_named_with_the_one_meant(
    tmp_path: Path, where: str, old: str, new: str, meant: str
) -> None:
    assert VALID.count(old) == 1

    found = problems(tmp_path, VALID.replace(old, new))

    matching = [entry for entry in found if entry.startswith(f"{where}:")]
    assert matching, found
    assert meant in matching[0]


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_secret_with_a_comma_inside_braces_says_to_use_a_variable(tmp_path: Path) -> None:
    braced = "    auth: {type: basic, username: mindo, password: Zq9,Kx7}\n"

    found = problems(tmp_path, VALID.replace(AUTH_LINES, braced))

    assert len(found) == 1
    assert "line 19" in found[0], found
    assert "environment variable" in found[0]
    assert "password" in found[0]


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_unfinished_value_under_env_points_at_its_own_line(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID.replace("EXTRA: ${WIKI_EXTRA}", 'EXTRA: "literal-1'))

    assert len(found) == 1
    assert "quote opened on line 12" in found[0], found
    assert "line 12 sets a secret" in found[0], found
    assert "environment variable" in found[0]
    assert "EXTRA" not in found[0]
    assert "literal-1" not in found[0]


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_setting_that_only_shares_a_name_with_a_secret_is_not_blamed(
    tmp_path: Path,
) -> None:
    text = VALID.replace("      delete_page: approval\n", "      token: read\n")
    assert load_config(write(tmp_path, text), env=ENV).mcp_servers[0].tools == {"token": "read"}

    found = problems(tmp_path, text + "broken: [x\n")

    assert len(found) == 1
    assert "line 15" not in found[0], found
    assert "environment variable" not in found[0]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_unfinished_quote_is_reported_where_it_starts(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID.replace("model: my-model", 'model: "my-model'))

    assert len(found) == 1
    assert "(line 27)" in found[0], found
    assert "quote opened on line 6" in found[0], found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_mistake_inside_braces_over_many_lines_is_reported_at_its_line(
    tmp_path: Path,
) -> None:
    found = problems(tmp_path, VALID + "limits: {\n  task_steps: 10\n  task_minutes: 5\n}\n")

    assert len(found) == 1
    assert "(line 69)" in found[0], found
    assert "opens on line 67" in found[0], found


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(
    ("old", "new", "stopped", "opens"),
    [
        ("allowed_hosts: [pypi.org]", "allowed_hosts: [pypi.org", 59, 58),
        ("allowed_hosts: [pypi.org]", "allowed_hosts: {pypi.org: 1", 59, 58),
    ],
)
def test_ac_001_2_bracket_left_open_is_reported_with_the_line_it_opens_on(
    tmp_path: Path, old: str, new: str, stopped: int, opens: int
) -> None:
    found = problems(tmp_path, VALID.replace(old, new))

    assert len(found) == 1
    assert f"(line {stopped})" in found[0], found
    assert f"opens on line {opens}" in found[0], found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_bracket_left_open_at_the_end_points_at_a_line_that_exists(
    tmp_path: Path,
) -> None:
    found = problems(tmp_path, VALID + "more: [x\n")

    assert len(found) == 1
    assert "(line 67)" in found[0], found
    assert "line 68" not in found[0]


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(
    "harmless",
    [
        'model: "say \\"hi"',
        "model: 'it''s'",
        'model: my-model  # the "main one',
        'model: "a model\n      over two lines"',
    ],
)
def test_ac_001_2_valid_quotes_are_not_blamed_for_a_mistake_elsewhere(
    tmp_path: Path, harmless: str
) -> None:
    text = VALID.replace("model: my-model", harmless)
    load_config(write(tmp_path, text), env=ENV)

    found = problems(tmp_path, text + "broken: [x\n")

    assert len(found) == 1
    assert "quote" not in found[0], found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_quote_left_open_after_the_mistake_is_not_blamed(tmp_path: Path) -> None:
    text = VALID.replace("model: my-model", "model: [my-model").replace(
        "check: make test", 'check: "make test'
    )

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "quote" not in found[0], found


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize("written", ["@x", "*x", "[x", '"x', "x: y: z", "{a: 1, b}"])
def test_ac_001_2_yaml_mistake_is_reported_in_mindos_words_only(
    tmp_path: Path, written: str
) -> None:
    found = problems(tmp_path, VALID.replace("model: my-model", f"model: {written}"))

    assert len(found) == 1
    for library_wording in ("found", "expected", "while ", "scanning", "parsing", "token"):
        assert library_wording not in found[0], found


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_reference_in_braces_is_not_blamed_for_a_mistake_elsewhere(
    tmp_path: Path,
) -> None:
    braced = (
        '  - {name: main, url: "https://llm.example.com/v1", token: "${LLM_TOKEN}", model: m}\n'
    )
    text = VALID.replace(LLM_LINES, braced).replace(
        EXECUTOR_LINES, "  - {name: office-pc, token: '${PC_TOKEN}'}\n"
    )
    load_config(write(tmp_path, text), env=ENV)

    found = problems(tmp_path, text + "broken: [x\n")

    assert len(found) == 1
    assert "environment variable" not in found[0], found


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_reference_without_quotes_inside_braces_says_to_quote_it(
    tmp_path: Path,
) -> None:
    found = problems(
        tmp_path, VALID.replace(EXECUTOR_LINES, "  - {name: office-pc, token: ${PC_TOKEN}}\n")
    )

    assert len(found) == 1
    assert "line 65" in found[0], found
    assert "in quotes" in found[0]
    assert "something other than" not in found[0]


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_literal_in_a_braced_list_item_says_to_use_a_variable(tmp_path: Path) -> None:
    found = problems(
        tmp_path, VALID.replace(EXECUTOR_LINES, "  - {name: office-pc, token: zq9,kx7}\n")
    )

    assert len(found) == 1
    assert "line 65 sets token" in found[0], found
    assert "environment variable" in found[0]


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_the_nearest_literal_before_the_mistake_is_the_one_named(
    tmp_path: Path,
) -> None:
    text = VALID.replace("token: ${LLM_TOKEN}", "token: abc").replace(
        "token: ${WIKI_TOKEN}", "token: *abc"
    )

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "line 10 sets token" in found[0], found
    assert "line 5 sets" not in found[0]


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_name_that_swallowed_the_next_line_is_not_shown(tmp_path: Path) -> None:
    text = VALID.replace(EXECUTOR_LINES, "  - name: 'office-pc\n    token: Zq9Kx7'\n")

    with pytest.raises(ConfigError) as raised:
        load_config(write(tmp_path, text), env=ENV)

    shown = every_trace_of(raised.value)
    assert "Zq9Kx7" not in shown
    assert "executors[0]" in shown


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(
    ("where", "extra", "words"),
    [
        ("watches[shop-health].check.expct", "      expct: 1\n", "did you mean expect?"),
        ("watches[shop-health].check (line 56)", "      Zq9-Kx7: 1\n", "has an unknown key"),
        (
            "watches[shop-health].check.url",
            "      url: https://x.example.com\n",
            "not a known key here",
        ),
    ],
)
def test_ac_001_2_unknown_key_of_a_tool_check_is_reported_at_the_check(
    tmp_path: Path, where: str, extra: str, words: str
) -> None:
    check = TOOL_CHECK.format("mcp.wiki.search", "        contains: ok\n")

    found = problems(tmp_path, VALID.replace(HTTP_CHECK, check + extra))

    matching = [entry for entry in found if entry.startswith(f"{where}:")]
    assert matching, found
    assert words in matching[0]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_unknown_key_inside_braces_is_pointed_at_by_line_and_column(
    tmp_path: Path,
) -> None:
    braced = (
        "  - {name: main, url: https://llm.example.com/v1, "
        'token: "${LLM_TOKEN}", model: m, retries: 3}\n'
    )

    found = problems(tmp_path, VALID.replace(LLM_LINES, braced))

    assert found == ["llm[main] (line 3, column 84): has an unknown key"]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_a_very_long_line_does_not_slow_the_report_down(tmp_path: Path) -> None:
    text = VALID + "broken: [x\n" + " " * 300_000 + "\n"

    started = time.monotonic()
    found = problems(tmp_path, text)

    assert len(found) == 1
    assert time.monotonic() - started < 2.0


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(("mode", "needed"), [("web", "needs web"), ("desktop", "needs desktop")])
def test_ac_001_2_screen_mode_needs_its_own_settings(
    tmp_path: Path, mode: str, needed: str
) -> None:
    text = VALID.replace("    mode: api\n", f"    mode: {mode}\n").replace(
        CONVERSATION, "      - id: C0000000001\n        screen_name: team-ops\n"
    )

    found = problems(tmp_path, text)

    assert any(e.startswith("messengers[work]:") and needed in e for e in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_unknown_check_type_is_reported_without_repeating_it(tmp_path: Path) -> None:
    found = problems(tmp_path, VALID.replace(HTTP_CHECK, "      type: ping-Zq9\n"))

    assert any(entry.startswith("watches[shop-health].check:") for entry in found), found
    assert all("Zq9" not in entry for entry in found)


COMMAND_CHECK = "      type: command\n      run: make health\n"
# The longest host name there can be: 253 characters, in parts of at most 63.
LONGEST_HOST = ".".join(["a" * 63, "b" * 63, "c" * 63, "d" * 61])
MORE_BROKEN_RULES = [
    ("llm", "llm:\n" + LLM_LINES, "llm: []\n"),
    (
        "limits.daily_tokens_warn_percent",
        "executors:\n",
        "limits: {daily_tokens_warn_percent: true}\nexecutors:\n",
    ),
    ("limits.task_steps", "executors:\n", "limits: {task_steps: '50'}\nexecutors:\n"),
    (
        "watches[shop-health].check.expect_status",
        HTTP_CHECK,
        HTTP_CHECK + "      expect_status: true\n",
    ),
    (
        "watches[shop-health].check.expect_status",
        HTTP_CHECK,
        HTTP_CHECK + "      expect_status: -5\n",
    ),
    (
        "watches[shop-health].check.expect_status",
        HTTP_CHECK,
        HTTP_CHECK + "      expect_status: 99999\n",
    ),
    (
        "watches[shop-health].check.max_seconds",
        HTTP_CHECK,
        HTTP_CHECK + "      max_seconds: true\n",
    ),
    (
        "watches[shop-health].check.max_seconds",
        HTTP_CHECK,
        HTTP_CHECK + "      max_seconds: 3601\n",
    ),
    ("allowed_hosts[0]", "allowed_hosts: [pypi.org]", "allowed_hosts: [" + "a" * 254 + "]"),
    ("allowed_hosts[0]", "allowed_hosts: [pypi.org]", "allowed_hosts: [" + "a" * 64 + ".org]"),
    ("allowed_hosts[0]", "allowed_hosts: [pypi.org]", "allowed_hosts: ['pypi.org/simple']"),
    ("allowed_hosts[0]", "allowed_hosts: [pypi.org]", f"allowed_hosts: [{LONGEST_HOST}a]"),
    (
        "watches[shop-health].check.expect_status",
        HTTP_CHECK,
        HTTP_CHECK + "      expect_status: 99\n",
    ),
    (
        "watches[shop-health].check.expect_status",
        HTTP_CHECK,
        HTTP_CHECK + "      expect_status: 600\n",
    ),
    (
        "watches[shop-health].check.expect_status",
        HTTP_CHECK,
        HTTP_CHECK + "      expect_status: '200'\n",
    ),
    (
        "watches[shop-health].check.expect_exit",
        HTTP_CHECK,
        COMMAND_CHECK + "      expect_exit: true\n",
    ),
    (
        "watches[shop-health].check.expect_exit",
        HTTP_CHECK,
        COMMAND_CHECK + "      expect_exit: -1\n",
    ),
    (
        "watches[shop-health].check.expect_exit",
        HTTP_CHECK,
        COMMAND_CHECK + "      expect_exit: 256\n",
    ),
    (
        "watches[shop-health].check.expect_exit",
        HTTP_CHECK,
        COMMAND_CHECK + "      expect_exit: '0'\n",
    ),
]


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(("where", "old", "new"), MORE_BROKEN_RULES)
def test_ac_001_2_each_limit_and_range_is_enforced(
    tmp_path: Path, where: str, old: str, new: str
) -> None:
    assert VALID.count(old) == 1, old

    found = problems(tmp_path, VALID.replace(old, new))

    assert any(entry.startswith(f"{where}:") for entry in found), found


def test_values_at_the_edge_of_their_range_load(tmp_path: Path) -> None:
    hosts = f"[PyPI.org, my_registry, 10.0.0.5, '2001:db8::1', 한글.example, {LONGEST_HOST}]"
    text = VALID.replace("allowed_hosts: [pypi.org]", f"allowed_hosts: {hosts}").replace(
        HTTP_CHECK, HTTP_CHECK + "      max_seconds: 3600\n      expect_status: 599\n"
    )

    config = load_config(write(tmp_path, text), env=ENV)

    assert config.allowed_hosts == [
        "pypi.org",
        "my_registry",
        "10.0.0.5",
        "2001:db8::1",
        "한글.example",
        LONGEST_HOST,
    ]
    assert config.watches[0].check.max_seconds == 3600
    assert config.watches[0].check.expect_status == 599


@pytest.mark.parametrize(("status", "exit_code"), [(100, 0), (599, 255)])
def test_check_results_at_the_edge_of_their_range_load(
    tmp_path: Path, status: int, exit_code: int
) -> None:
    http = VALID.replace(HTTP_CHECK, HTTP_CHECK + f"      expect_status: {status}\n")
    command = VALID.replace(HTTP_CHECK, COMMAND_CHECK + f"      expect_exit: {exit_code}\n")

    assert load_config(write(tmp_path, http), env=ENV).watches[0].check.expect_status == status
    assert load_config(write(tmp_path, command), env=ENV).watches[0].check.expect_exit == exit_code


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_a_huge_file_is_refused_without_reading_all_of_it(tmp_path: Path) -> None:
    path = tmp_path / "mindo.yaml"
    with path.open("wb") as file:
        file.truncate(200_000_000)

    tracemalloc.start()
    try:
        with pytest.raises(ConfigError):
            load_config(path, env=ENV)
        _now, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert most < 20_000_000


WEBHOOK_LINE = "emergency_webhook: ${WEBHOOK}\n"
# A quote opened on one line and closed lines later runs everything between into one value.
# Here the value that grows is not a secret, but what it swallows is.
SWALLOWED_SECRETS = [
    [
        ("      - resource: shop\n", "      - resource: 'shop\n"),
        (WEBHOOK_LINE, "emergency_webhook: Zq9Kx7'\n"),
    ],
    [
        ("      conversation: C0000000001\n", "      conversation: 'C1\n"),
        (WEBHOOK_LINE, "emergency_webhook: Zq9Kx7'\n"),
    ],
    [
        ("      messenger: work\n", "      messenger: 'work\n"),
        (WEBHOOK_LINE, "emergency_webhook: Zq9Kx7'\n"),
    ],
    [
        ("  - name: work\n", "  - name: 'work\n"),
        ("    bot_token: ${SLACK_BOT}\n", "    bot_token: Zq9Kx7'\n"),
    ],
    [
        ("  - name: office-pc\n", "  - name: 'office-pc\n"),
        ("    token: ${PC_TOKEN}\n", "    token: Zq9Kx7'\n"),
    ],
    [
        ("  - name: requester-1\n", "  - name: 'requester-1\n"),
        ("    token: ${SHOP_TOKEN}\n", "    token: Zq9Kx7'\n"),
    ],
    [
        ("    url: https://mcp.example.com/mcp\n", "    url: 'https://mcp.example.com/mcp\n"),
        ("    token: ${WIKI_TOKEN}\n", "    token: Zq9Kx7'\n"),
    ],
    [
        ("allowed_hosts: [pypi.org]\n", "allowed_hosts: ['pypi.org]\n"),
        (WEBHOOK_LINE, "emergency_webhook: Zq9Kx7'\n"),
    ],
    [
        ("      work: U0000000001\n", "      work: 'U0000000001\n"),
        ("    token: ${SHOP_TOKEN}\n", "    token: Zq9Kx7'\n"),
    ],
]


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize("edits", SWALLOWED_SECRETS)
def test_ac_001_3_secret_swallowed_by_a_quote_left_open_is_never_shown(
    tmp_path: Path, edits: list[tuple[str, str]]
) -> None:
    text = VALID
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)

    with pytest.raises(ConfigError) as raised:
        load_config(write(tmp_path, text), env=ENV)

    assert "Zq9Kx7" not in every_trace_of(raised.value)


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(
    ("where", "old", "new"),
    [
        ("llm[0].name", "  - name: main\n", "  - name: 'a: b'\n"),
        ("llm[0].name", "  - name: main\n", "  - name: " + "n" * 61 + "\n"),
        ("llm[0].name", "  - name: main\n", "  - name: ' main'\n"),
        ("resources[shop].repo", "    repo: example-org/shop\n", "    repo: example-org\n"),
        (
            "mcp_servers[wiki].url",
            "    url: https://mcp.example.com/mcp\n",
            "    url: 'https://mcp.example.com/a b'\n",
        ),
        (
            "apis[orders].auth.header",
            AUTH_BLOCK,
            "      type: header\n      header: 5\n      value: ${ORDERS_TOKEN}\n",
        ),
    ],
)
def test_ac_001_2_names_and_addresses_have_a_shape(
    tmp_path: Path, where: str, old: str, new: str
) -> None:
    assert VALID.count(old) == 1

    found = problems(tmp_path, VALID.replace(old, new))

    matching = [entry for entry in found if entry.startswith(f"{where}:")]
    assert matching, found
    assert "pattern" not in matching[0]
    assert "^" not in matching[0]


def test_a_name_may_be_several_words(tmp_path: Path) -> None:
    text = (
        VALID.replace("  - name: requester-1\n", "  - name: 김 대리\n")
        .replace("  - name: main\n", "  - name: Main LLM\n")
        .replace("  - name: office-pc\n", "  - name: O'Brien's PC\n")
        .replace(
            CONVERSATION,
            CONVERSATION
            + "      - id: D0000000001\n        kind: one_to_one\n        approver: 김 대리\n",
        )
    )

    config = load_config(write(tmp_path, text), env=ENV)

    assert config.people[0].name == "김 대리"
    assert config.messengers[0].conversations[1].approver == "김 대리"
    assert config.executors[0].name == "O'Brien's PC"


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_item_with_a_name_of_several_words_is_shown_by_its_position(
    tmp_path: Path,
) -> None:
    text = VALID.replace("  - name: requester-1\n", "  - name: Jane Doe\n").replace(
        "    ids:\n      work: U0000000001\n", ""
    )

    found = problems(tmp_path, text)

    assert any(entry.startswith("people[0]:") for entry in found), found
    assert all("Jane" not in entry for entry in found)


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(
    ("where", "old", "new", "meant"),
    [
        ("llm[main].toke", "    model: my-model\n", "    model: my-model\n    toke: x\n", "token"),
        ("llm[main].nam", "    model: my-model\n", "    model: my-model\n    nam: x\n", "name"),
        ("messengers[work].knd", "    kind: slack\n", "    kind: slack\n    knd: x\n", "kind"),
        ("executers", "executors:\n", "executers: []\nexecutors:\n", "executors"),
        (
            "llm[main].visio",
            "    model: my-model\n",
            "    model: my-model\n    visio: x\n",
            "vision",
        ),
        (
            "watches[shop-health].allowed_fixes[0].resorce",
            "      - resource: shop\n",
            "      - resorce: shop\n",
            "resource",
        ),
    ],
)
def test_ac_001_2_mistyped_setting_gets_the_nearest_setting_as_a_suggestion(
    tmp_path: Path, where: str, old: str, new: str, meant: str
) -> None:
    assert VALID.count(old) == 1

    found = problems(tmp_path, VALID.replace(old, new))

    matching = [entry for entry in found if entry.startswith(f"{where}:")]
    assert matching, found
    assert matching[0].endswith(f"did you mean {meant}?"), matching


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize("key", ["x", "ab", "zzz", "q9"])
def test_ac_001_2_very_short_unknown_key_gets_no_guess(tmp_path: Path, key: str) -> None:
    text = VALID.replace("    model: my-model\n", f"    model: my-model\n    {key}: 1\n")

    found = problems(tmp_path, text)

    assert found == ["llm[main] (line 7): has an unknown key"]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_place_of_a_problem_has_no_made_up_step(tmp_path: Path) -> None:
    text = VALID.replace("      delete_page: approval\n", "      delete_page: {class: aproval}\n")

    found = problems(tmp_path, text)

    assert any(e.startswith("mcp_servers[wiki].tools[line 15].class:") for e in found), found
    assert all("an entry" not in entry for entry in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_wrong_value_of_a_tool_checks_own_tool_key_is_reported_there(
    tmp_path: Path,
) -> None:
    check = (
        "      type: tool\n      tool: [x]\n      expect:\n        path: status\n"
        "        equals: ok\n"
    )

    found = problems(tmp_path, VALID.replace(HTTP_CHECK, check))

    assert any(entry.startswith("watches[shop-health].check.tool:") for entry in found), found


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_problem_below_a_key_that_is_not_a_setting_keeps_the_rest_of_its_place(
    tmp_path: Path,
) -> None:
    text = VALID.replace(
        "      delete_page: approval\n",
        "      delete_page:\n        class: approval\n        reversible: maybe\n",
    )

    found = problems(tmp_path, text)

    assert any(e.startswith("mcp_servers[wiki].tools[line 15].reversible:") for e in found), found


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_long_unknown_key_that_only_ends_like_a_setting_is_not_shown(
    tmp_path: Path,
) -> None:
    text = VALID.replace(
        "    model: my-model\n", "    model: my-model\n    S3cr3tP4ssw0rdtrust_by_conversation: x\n"
    )

    found = problems(tmp_path, text)

    assert found == ["llm[main] (line 7): has an unknown key"]


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize("ending", ["more: [\n", "more: {\n", "more: [x,\n"])
def test_ac_001_2_bracket_opened_on_the_last_line_points_at_lines_that_exist(
    tmp_path: Path, ending: str
) -> None:
    found = problems(tmp_path, VALID + ending)

    assert len(found) == 1
    assert "(line 67)" in found[0], found
    assert "line 68" not in found[0]


MANY_LINE_BRACES = (
    "  - {\n      name: main,\n      url: https://llm.example.com/v1,\n"
    '      token: "${LLM_TOKEN}",\n      model: my-model\n    }\n'
)
FOLDED = LLM_LINES.replace("token: ${LLM_TOKEN}", "token: >-\n      ${LLM_TOKEN}")
BLOCK_TEXT = LLM_LINES.replace(
    "model: my-model", "model: |\n      password: 'text\n      token: abc"
)


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize("written", [MANY_LINE_BRACES, FOLDED, BLOCK_TEXT])
def test_ac_001_3_valid_lines_are_not_blamed_for_a_mistake_elsewhere(
    tmp_path: Path, written: str
) -> None:
    text = VALID.replace(LLM_LINES, written)
    load_config(write(tmp_path, text), env=ENV)

    found = problems(tmp_path, text + "broken: [x\n")

    assert len(found) == 1
    assert "sets" not in found[0], found
    assert "quote" not in found[0], found


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_literal_after_the_mistake_is_not_the_one_named(tmp_path: Path) -> None:
    text = VALID.replace("model: my-model", "model: [my-model").replace(
        "token: ${ORDERS_TOKEN}", "token: abc"
    )

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "line 21 sets" not in found[0], found


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_the_literal_on_the_line_of_the_open_quote_is_the_one_named(
    tmp_path: Path,
) -> None:
    text = VALID.replace("token: ${LLM_TOKEN}", 'token: "abc').replace(
        "token: ${WIKI_TOKEN}", "token: xyz"
    )

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "line 5 sets token" in found[0], found
    assert "line 10 sets" not in found[0]


@pytest.mark.ac("AC-001-2")
def test_ac_001_2_a_problem_that_is_not_about_yaml_gets_no_guess_about_secrets(
    tmp_path: Path,
) -> None:
    text = VALID.replace("token: ${LLM_TOKEN}", "token: xyz").replace(
        "    model: my-model\n", "    model: my-model\n    model: other\n"
    )

    found = problems(tmp_path, text)

    assert len(found) == 1
    assert "twice" in found[0]
    assert "environment variable" not in found[0]


RICH = (
    VALID.replace("    mode: api\n", "")
    .replace(
        "    conversations:\n",
        WEB.format("office-pc")
        + "    desktop:\n      executor: office-pc\n      profile: ./work-desktop.yaml\n"
        + "    conversations:\n",
    )
    .replace(
        CONVERSATION,
        "      - id: C0000000001\n        screen_name: team-ops\n        report: true\n"
        "      - id: D0000000001\n        screen_name: Requester One\n        kind: one_to_one\n"
        "        approver: requester-1\n",
    )
)
# Every line that holds an item's name or names another item.
NAME_LINES = [
    "  - name: main\n",
    "  - name: wiki\n",
    "  - name: orders\n",
    "  - name: work\n",
    "      executor: office-pc\n      url: https://chat.example.com\n",
    "      executor: office-pc\n      profile: ./work-desktop.yaml\n",
    "        approver: requester-1\n",
    "  - name: requester-1\n",
    "  - name: shop\n",
    "  - name: shop-health\n",
    "      messenger: work\n",
    "      - resource: shop\n",
]


def test_the_fuller_valid_file_loads(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, RICH), env=ENV)

    assert config.messengers[0].desktop is not None
    assert config.messengers[0].conversations[1].approver == "requester-1"


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize("name_line", NAME_LINES)
def test_ac_001_3_name_that_swallowed_a_secret_is_refused_and_never_shown(
    tmp_path: Path, name_line: str
) -> None:
    assert RICH.count(name_line) == 1
    first, rest = name_line.split("\n", 1)
    key, value = first.split(": ", 1)
    opened = f"{key}: '{value}\n{rest}"
    text = RICH.replace(name_line, opened).replace(WEBHOOK_LINE, "emergency_webhook: Zq9Kx7'\n")

    with pytest.raises(ConfigError) as raised:
        load_config(write(tmp_path, text), env=ENV)

    assert "Zq9Kx7" not in every_trace_of(raised.value)


@pytest.mark.ac("AC-001-3")
def test_ac_001_3_executors_name_that_swallowed_its_token_is_never_shown(tmp_path: Path) -> None:
    text = RICH.replace("  - name: office-pc\n", "  - name: 'office-pc\n").replace(
        "    token: ${PC_TOKEN}\n", "    token: Zq9Kx7'\n"
    )

    with pytest.raises(ConfigError) as raised:
        load_config(write(tmp_path, text), env=ENV)

    assert "Zq9Kx7" not in every_trace_of(raised.value)


MORE_HARMLESS = [
    "  - {\n      name: main,\n      url: https://llm.example.com/v1,\n"
    '      model: my-model,\n      token: "${LLM_TOKEN}"}\n',
    "  - {\n      name: main,\n      url: https://llm.example.com/v1,\n"
    '      token: "${LLM_TOKEN}", model: my-model}\n',
    LLM_LINES.replace("model: my-model", "model: 'x'  # don't"),
    LLM_LINES.replace("model: my-model", 'model: "C:\\\\models\\\\"'),
    LLM_LINES.replace("model: my-model", "model: 'it''s'  # say \"hi"),
]


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize("written", MORE_HARMLESS)
def test_ac_001_3_more_valid_lines_are_not_blamed_for_a_mistake_elsewhere(
    tmp_path: Path, written: str
) -> None:
    text = VALID.replace(LLM_LINES, written)
    load_config(write(tmp_path, text), env=ENV)

    found = problems(tmp_path, text + "broken: [x\n")

    assert len(found) == 1
    assert "sets" not in found[0], found
    assert "quote" not in found[0], found


# The line of each item's name. A quote opened there that closes one line later runs that
# line into the name, and nothing else is lost: only the rule for names stands in the way.
ITEM_NAME_LINES = [
    "  - name: main\n",
    "  - name: wiki\n",
    "  - name: orders\n",
    "  - name: work\n",
    "  - name: requester-1\n",
    "  - name: shop\n",
    "  - name: shop-health\n",
    "  - name: office-pc\n",
]


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize("name_line", ITEM_NAME_LINES)
def test_ac_001_3_name_that_swallowed_only_a_secret_line_is_refused(
    tmp_path: Path, name_line: str
) -> None:
    assert RICH.count(name_line) == 1
    opened = name_line.replace("name: ", "name: '").rstrip() + "\n    note: Zq9Kx7'\n"

    with pytest.raises(ConfigError) as raised:
        load_config(write(tmp_path, RICH.replace(name_line, opened)), env=ENV)

    assert "Zq9Kx7" not in every_trace_of(raised.value)
    assert any(problem.where.endswith(".name") for problem in raised.value.problems)


# Names with a no-break space, an ideographic space and a zero-width joiner.
OTHER_SPACES = ["김" + chr(0xA0) + "대리", "金" + chr(0x3000) + "部長", "a" + chr(0x200D) + "b"]


@pytest.mark.parametrize("name", OTHER_SPACES)
def test_a_name_may_hold_spaces_of_other_scripts(tmp_path: Path, name: str) -> None:
    text = VALID.replace("  - name: office-pc\n", f"  - name: {name}\n")

    assert load_config(write(tmp_path, text), env=ENV).executors[0].name == name


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize("name", ['"a\\tb"', '"a\\u0007b"', '""', '"a\\u2028b"'])
def test_ac_001_2_name_with_a_control_character_or_nothing_in_it_is_refused(
    tmp_path: Path, name: str
) -> None:
    found = problems(tmp_path, VALID.replace("  - name: office-pc\n", f"  - name: {name}\n"))

    assert any(entry.startswith("executors[0].name:") for entry in found), found


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize(
    "written",
    ['"${LLM_TOKEN}" Zq9', "${LLM_TOKEN}: Zq9", "'${LLM_TOKEN}'Zq9", "${LLM_TOKEN} @Zq9: x"],
)
def test_ac_001_3_text_after_a_reference_is_a_secret_typed_in(tmp_path: Path, written: str) -> None:
    text = VALID.replace("token: ${LLM_TOKEN}", f"token: {written}")

    with pytest.raises(ConfigError) as raised:
        load_config(write(tmp_path, text), env=ENV)

    shown = every_trace_of(raised.value)
    assert "Zq9" not in shown
    assert "line 5" in shown
    assert "environment variable" in shown


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize("opened", ['model: "a \\" b', "model: 'it''s"])
def test_ac_001_2_quote_with_an_escaped_quote_in_it_is_still_seen_as_open(
    tmp_path: Path, opened: str
) -> None:
    found = problems(tmp_path, VALID.replace("model: my-model", opened))

    assert len(found) == 1
    assert "quote opened on line 6" in found[0], found


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(
    ("key", "meant"),
    [("modle", "model"), ("tyep", "type"), ("vison", "vision"), ("default-class", "default_class")],
)
def test_ac_001_2_slip_of_a_setting_name_is_recognised(
    tmp_path: Path, key: str, meant: str
) -> None:
    text = VALID.replace("    model: my-model\n", f"    model: my-model\n    {key}: 1\n")

    found = problems(tmp_path, text)

    assert found == [f"llm[main].{key}: is not a known key; did you mean {meant}?"]


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize("key", ["tokx", "ID", "Zq9Kx7abc", "name2x3"])
def test_ac_001_2_key_that_is_not_a_slip_of_a_setting_gets_no_guess(
    tmp_path: Path, key: str
) -> None:
    text = VALID.replace("    model: my-model\n", f"    model: my-model\n    {key}: 1\n")

    found = problems(tmp_path, text)

    assert found == ["llm[main] (line 7): has an unknown key"]


SEVERAL_WORDS = [
    # (old, new, where the problem is, what the message says, what it must not repeat)
    (
        "      executor: office-pc\n      url:",
        "      executor: Big Desk\n      url:",
        "messengers[work].web.executor",
        "the executor it names is not registered",
        "Big Desk",
    ),
    (
        "        approver: requester-1\n",
        "        approver: Jane Doe\n",
        "messengers[work].conversations[1].approver",
        "the person it names is not registered",
        "Jane",
    ),
    (
        "      messenger: work\n",
        "      messenger: Work Chat\n",
        "watches[shop-health].report_to",
        "the messenger it names is not registered",
        "Work Chat",
    ),
    (
        "      - resource: shop\n",
        "      - resource: The Shop\n",
        "watches[shop-health].allowed_fixes[0].resource",
        "the resource it names is not registered",
        "The Shop",
    ),
    (
        "      conversation: C0000000001\n",
        "      conversation: Team Ops Room\n",
        "watches[shop-health].report_to",
        "the conversation it names is not registered",
        "Team Ops",
    ),
    (
        "  - name: shop-health\n",
        "  - name: Shop Health\n    every: 1m\n    check: {type: tool, tool: mcp.no such.x, "
        "expect: {path: a, equals: b}}\n    report_to: {messenger: work, conversation: "
        "C0000000001}\n  - name: shop-health\n",
        "watches[0].check.tool",
        "the mcp it names is not registered",
        "no such",
    ),
    (
        "      work: U0000000001\n",
        "      work: U0000000001\n      Other Chat: U2\n",
        "people[requester-1].ids.an entry",
        "the messenger it names is not registered",
        "Other Chat",
    ),
]


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize(("old", "new", "where", "says", "hidden"), SEVERAL_WORDS)
def test_ac_001_3_name_of_several_words_is_never_repeated_in_a_message(
    tmp_path: Path, old: str, new: str, where: str, says: str, hidden: str
) -> None:
    assert RICH.count(old) == 1, old

    found = problems(tmp_path, RICH.replace(old, new))

    matching = [entry for entry in found if entry.startswith(f"{where}:")]
    assert matching, found
    assert says in matching[0]
    assert all(hidden not in entry for entry in found), found


@pytest.mark.ac("AC-001-2")
@pytest.mark.parametrize(
    ("group", "name_line", "where"),
    [
        ("llm", "  - name: main\n", "llm[1].name"),
        ("mcp_servers", "  - name: wiki\n", "mcp_servers[1].name"),
        ("messengers", "  - name: work\n", "messengers[1].name"),
        ("people", "  - name: requester-1\n", "people[1].name"),
        ("watches", "  - name: shop-health\n", "watches[1].name"),
    ],
)
def test_ac_001_2_item_named_with_several_words_twice_is_reported_by_position(
    tmp_path: Path, group: str, name_line: str, where: str
) -> None:
    lines = RICH.splitlines(keepends=True)
    start = lines.index(name_line)
    end = next(
        (i for i in range(start + 1, len(lines)) if not lines[i].startswith("    ")), len(lines)
    )
    item = ["  - name: Two Words\n", *lines[start + 1 : end]]
    text = "".join([*lines[:start], *item, *item, *lines[end:]])

    found = problems(tmp_path, text)

    assert any(e.startswith(f"{where}: is used by more than one item") for e in found), found
    assert all("Two Words" not in entry for entry in found)


@pytest.mark.ac("AC-001-3")
@pytest.mark.parametrize(
    "value",
    [
        "/home/worker1/project2a/docs",
        "https://wiki.example.com/api/v2",
        "8080 or so",
        "Asia/Seoul",
        "ap-northeast-2",
        "claude-sonnet-5-5",
        "my-team-wiki-space-2031",
        "2031-01-31T10:00:00Z or later",
        "books, films and more",
    ],
)
def test_ac_001_3_what_is_no_secret_can_be_written_for_a_server_as_it_is(
    tmp_path: Path, value: str
) -> None:
    line = "      EXTRA: ${WIKI_EXTRA}\n"
    text = VALID.replace(line, line + f"      MONKEY: {value}\n")

    config = load_config(write(tmp_path, text), env=ENV)

    given = config.mcp_servers[0].env
    assert given["MONKEY"] == value
    # Only what comes from the environment of mindo is a secret, and is hidden.
    assert ENV["WIKI_EXTRA"] in config.secret_values()
    assert value not in config.secret_values()

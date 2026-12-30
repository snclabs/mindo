"""Reading and validating the configuration file."""

import random
import traceback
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
    assert "model" in found[0]
    assert "line 7" in found[0], found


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
    ("mcp_servers[wiki].env.EXTRA", "EXTRA: ${WIKI_EXTRA}", "EXTRA: literal-1"),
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
    text = VALID.replace("allowed_hosts: [pypi.org]", "allowed_hosts: &hosts [pypi.org]")

    found = problems(tmp_path, text + "more_hosts: *hosts\n")

    assert len(found) == 1
    assert "alias" in found[0]
    assert "line 67" in found[0], found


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

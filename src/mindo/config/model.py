"""The shape of the configuration file."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from mindo.config.values import (
    Duration,
    Environment,
    HostName,
    ItemName,
    Repository,
    Secret,
    SecretValue,
    WebAddress,
    duration_seconds,
)

MAX_RECORD_RETENTION = timedelta(days=3 * 365)


def _number_as_text(value: Any) -> Any:
    # An id made only of digits arrives as a number; it is still an id.
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value


ActionClass = Literal["read", "write", "approval", "forbidden"]
Name = Annotated[str, Field(min_length=1)]
IdText = Annotated[str, BeforeValidator(_number_as_text), Field(min_length=1)]
Count = Annotated[int, Field(strict=True, ge=1, le=1_000_000_000)]


def _yes_no(value: Any) -> Any:
    # YAML reads a bare yes/no as a boolean.
    if isinstance(value, bool):
        return "yes" if value else "no"
    return value


class Strict(BaseModel):
    """Unknown keys are refused, and a loaded configuration does not change."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ActionRule(Strict):
    action_class: ActionClass = Field(alias="class")
    reversible: Annotated[Literal["yes", "no"] | None, BeforeValidator(_yes_no)] = None


ActionSetting = ActionClass | ActionRule


class Llm(Strict):
    name: ItemName
    format: Literal["openai", "anthropic"] = "openai"
    url: WebAddress
    token: SecretValue
    model: Name
    vision: bool = False


class McpServer(Strict):
    name: ItemName
    url: WebAddress | None = None
    command: list[str] | None = None
    token: SecretValue | None = None
    # Not in the repr: what stands here as it is may be a secret that nothing gave away.
    env: Environment = Field(default_factory=dict, repr=False)
    default_class: ActionClass = "approval"
    tools: dict[str, ActionSetting] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _one_way_to_reach_it(self) -> Self:
        if (self.url is None) == (self.command is None):
            raise ValueError("needs exactly one of url and command")
        return self


class ApiAuth(Strict):
    type: Literal["bearer", "header", "basic", "none"] = "none"
    token: SecretValue | None = None
    header: str | None = None
    value: SecretValue | None = None
    username: str | None = None
    password: SecretValue | None = None

    @model_validator(mode="after")
    def _has_what_its_type_needs(self) -> Self:
        needed = {
            "bearer": ("token",),
            "header": ("header", "value"),
            "basic": ("username", "password"),
            "none": (),
        }[self.type]
        missing = [key for key in needed if getattr(self, key) is None]
        if missing:
            raise ValueError(f"type {self.type} needs {' and '.join(missing)}")
        return self


class ApiEndpoint(Strict):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]
    path: Name
    description: str = ""


class Api(Strict):
    name: ItemName
    base_url: WebAddress
    auth: ApiAuth = Field(default_factory=ApiAuth)
    openapi: Path | None = None
    endpoints: list[ApiEndpoint] | None = None
    default_class: ActionClass = "approval"
    operations: dict[str, ActionSetting] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _one_description_of_its_endpoints(self) -> Self:
        if (self.openapi is None) == (self.endpoints is None):
            raise ValueError("needs exactly one of openapi and endpoints")
        return self


class Conversation(Strict):
    id: IdText | None = None
    screen_name: str | None = None
    kind: Literal["channel", "one_to_one"] = "channel"
    watch: bool = True
    report: bool = False
    trust_by_conversation: bool = False
    approver: ItemName | None = None

    @model_validator(mode="after")
    def _approver_goes_with_one_to_one(self) -> Self:
        if self.kind == "one_to_one" and self.approver is None:
            raise ValueError("a one_to_one conversation needs approver")
        if self.kind == "channel" and self.approver is not None:
            raise ValueError("approver is only for a one_to_one conversation")
        return self


class WebMode(Strict):
    executor: ItemName
    url: WebAddress
    profile: Path


class DesktopMode(Strict):
    executor: ItemName
    profile: Path


class Messenger(Strict):
    name: ItemName
    kind: Literal["slack", "telegram", "other"]
    mode: Literal["api", "web", "desktop"] | None = None
    bot_token: SecretValue | None = None
    app_token: SecretValue | None = None
    web: WebMode | None = None
    desktop: DesktopMode | None = None
    conversations: list[Conversation] = Field(default_factory=list)

    def _api_tokens_needed(self) -> tuple[str, ...]:
        return {"slack": ("bot_token", "app_token"), "telegram": ("bot_token",)}.get(self.kind, ())

    def _api_tokens_missing(self) -> list[str]:
        return [key for key in self._api_tokens_needed() if getattr(self, key) is None]

    def uses_api(self) -> bool:
        if self.mode is not None:
            return self.mode == "api"
        return self.kind != "other" and not self._api_tokens_missing()

    def uses_screen(self) -> bool:
        if self.mode is not None:
            return self.mode in ("web", "desktop")
        return self.web is not None or self.desktop is not None

    @model_validator(mode="after")
    def _has_what_its_mode_needs(self) -> Self:
        missing_tokens = self._api_tokens_missing()
        if 0 < len(missing_tokens) < len(self._api_tokens_needed()):
            raise ValueError(f"the api mode needs {' and '.join(missing_tokens)} as well")
        if self.mode == "api":
            if self.kind == "other":
                raise ValueError("kind other has no api mode; use web or desktop")
            if missing := self._api_tokens_missing():
                raise ValueError(f"mode api needs {' and '.join(missing)}")
        if self.mode == "web" and self.web is None:
            raise ValueError("mode web needs web")
        if self.mode == "desktop" and self.desktop is None:
            raise ValueError("mode desktop needs desktop")
        if not self.uses_api() and not self.uses_screen():
            raise ValueError("needs a way to connect: api tokens, web or desktop")
        for index, conversation in enumerate(self.conversations):
            if self.uses_api() and conversation.kind == "channel" and conversation.id is None:
                raise ValueError(f"conversations[{index}] needs id for the api mode")
            if self.uses_screen() and conversation.screen_name is None:
                raise ValueError(f"conversations[{index}] needs screen_name for web and desktop")
        return self


class Person(Strict):
    name: ItemName
    roles: Annotated[list[Literal["requester", "approver"]], Field(min_length=1)]
    ids: dict[str, IdText] = Field(default_factory=dict)
    display_names: dict[str, str] = Field(default_factory=dict)


class Resource(Strict):
    name: ItemName
    kind: Literal["github"] = "github"
    repo: Repository
    token: SecretValue
    default_branch: Name = "main"
    check: Name
    image: Name = "mindo-sandbox"
    api_url: WebAddress = "https://api.github.com"
    protected_paths: list[str] = Field(default_factory=lambda: [".github/workflows/**"])


class HttpCheck(Strict):
    type: Literal["http"]
    url: WebAddress
    expect_status: Annotated[int, Field(strict=True, ge=100, le=599)] = 200
    max_seconds: Annotated[float, Field(strict=True, gt=0, le=3600)] | None = None
    expect_text: str | None = None


class CommandCheck(Strict):
    type: Literal["command"]
    run: Name
    image: Name = "mindo-sandbox"
    expect_exit: Annotated[int, Field(strict=True, ge=0, le=255)] = 0
    expect_text: str | None = None


class Expectation(Strict):
    path: str
    equals: Any = None
    contains: str | None = None

    @model_validator(mode="after")
    def _one_comparison(self) -> Self:
        if (self.equals is None) == (self.contains is None):
            raise ValueError("needs exactly one of equals and contains")
        return self


class ToolCheck(Strict):
    type: Literal["tool"]
    tool: Name
    args: dict[str, Any] = Field(default_factory=dict)
    expect: Expectation


class Target(Strict):
    messenger: ItemName
    conversation: IdText


class ResourceFix(Strict):
    resource: ItemName


class ToolFix(Strict):
    tool: Name


class Watch(Strict):
    name: ItemName
    every: Duration
    check: Annotated[HttpCheck | CommandCheck | ToolCheck, Field(discriminator="type")]
    report_to: Target
    allowed_fixes: list[ResourceFix | ToolFix] = Field(default_factory=list)


class Limits(Strict):
    concurrent_tasks: Count = 3
    task_steps: Count = 50
    task_minutes: Count = 120
    task_tokens: Count = 2_000_000
    attempts: Count = 3
    fix_attempts: Count = 2
    approval_hours: Count = 24
    question_hours: Count = 24
    stuck_minutes: Count = 30
    daily_tokens: Count = 10_000_000
    daily_tokens_warn_percent: Annotated[int, Field(strict=True, ge=1, le=100)] = 80
    ack_seconds_api: Count = 30
    ack_seconds_screen: Count = 60
    problem_after_bad_checks: Count = 2
    problem_report_minutes: Count = 5
    llm_outage_report_minutes: Count = 5
    reconnect_max_minutes: Count = 5
    mode_retest_minutes: Count = 60
    shutdown_seconds: Count = 30
    screen_catchup_hours: Count = 24
    screen_catchup_messages: Count = 200
    attachment_max_mb: Count = 50
    thread_catchup_days: Count = 30


class Retention(Strict):
    records: Duration = MAX_RECORD_RETENTION
    workspaces: Duration = timedelta(days=7)

    @field_validator("records", mode="before")
    @classmethod
    def _at_most_three_years(cls, value: Any) -> Any:
        if duration_seconds(value) > MAX_RECORD_RETENTION.total_seconds():
            raise ValueError("cannot be longer than 3 years (3y)")
        return value


class Proposals(Strict):
    every: Duration = timedelta(days=7)
    report_to: Target | None = None


class ExecutorHub(Strict):
    listen: Name
    tls_cert: Path | None = None
    tls_key: Path | None = None
    local_listen: str | None = None

    @model_validator(mode="after")
    def _encrypted_unless_local(self) -> Self:
        if (self.tls_cert is None) != (self.tls_key is None):
            raise ValueError("tls_cert and tls_key go together")
        if self.tls_cert is None:
            raise ValueError("listen needs tls_cert and tls_key")
        if self.local_listen is not None and not self.local_listen.startswith("127.0.0.1:"):
            raise ValueError("local_listen must be on 127.0.0.1")
        return self


class Executor(Strict):
    name: ItemName
    token: SecretValue


class Phrases(Strict):
    stop: list[str] = Field(default_factory=lambda: ["멈춰", "중지", "취소", "stop"])
    status: list[str] = Field(default_factory=lambda: ["상태", "진행 상황", "status"])


def _secrets_in(value: object) -> Iterator[Secret]:
    # Goes through every setting, so a secret setting added later is found without a list.
    if isinstance(value, Secret):
        yield value
    elif isinstance(value, BaseModel):
        for name in type(value).model_fields:
            yield from _secrets_in(getattr(value, name))
    elif isinstance(value, dict):
        for item in value.values():
            yield from _secrets_in(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _secrets_in(item)


class Config(Strict):
    database_url: SecretValue
    llm: Annotated[list[Llm], Field(min_length=1)]
    mcp_servers: list[McpServer] = Field(default_factory=list)
    apis: list[Api] = Field(default_factory=list)
    messengers: list[Messenger] = Field(default_factory=list)
    people: list[Person] = Field(default_factory=list)
    resources: list[Resource] = Field(default_factory=list)
    watches: list[Watch] = Field(default_factory=list)
    allowed_hosts: list[HostName] = Field(default_factory=list)
    limits: Limits = Field(default_factory=Limits)
    retention: Retention = Field(default_factory=Retention)
    proposals: Proposals = Field(default_factory=Proposals)
    emergency_webhook: SecretValue | None = None
    executor_hub: ExecutorHub | None = None
    executors: list[Executor] = Field(default_factory=list)
    phrases: Phrases = Field(default_factory=Phrases)

    def person_at(self, messenger: str, sender: str) -> Person | None:
        """Who it is that has this user ID in a messenger; None for whoever is not
        registered. What somebody calls themselves there counts for nothing."""
        for person in self.people:
            if person.ids.get(messenger) == sender:
                return person
        return None

    def secret_values(self) -> frozenset[str]:
        """Every secret this configuration holds, to hide them in whatever leaves the process."""
        return frozenset(secret.reveal() for secret in _secrets_in(self))


def setting_names() -> frozenset[str]:
    """Every key the file can have, at any level, as it is written in the file."""
    return frozenset(
        info.alias or name
        for model in Strict.__subclasses__()
        for name, info in model.model_fields.items()
    )


def settings_chosen_by_type() -> frozenset[str]:
    """The settings whose value is one of several shapes, picked by its "type" key."""
    return frozenset(
        info.alias or name
        for model in Strict.__subclasses__()
        for name, info in model.model_fields.items()
        if info.discriminator is not None
    )

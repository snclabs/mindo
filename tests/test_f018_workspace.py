"""The agent loop with a real workspace."""

import json

import pytest
from fakes.llm import ScriptedLlm, call
from test_f017_sandbox import HIDING, IMAGE, World, database, postgres, world  # noqa: F401

from mindo.agent import STEERING, Agent, workspace_of
from mindo.config.model import Llm
from mindo.llm import OpenAiClient
from mindo.queue import Queue
from mindo.tools import Registry
from mindo.tools.workspace import workspace_tools


@pytest.mark.docker
@pytest.mark.ac("AC-009-1")
async def test_ac_009_1_program_is_written_run_mended_and_reported(world: World) -> None:  # noqa: F811
    llm = ScriptedLlm()
    entry = Llm.model_validate(
        {"name": "main", "url": "https://llm.example.com/v1", "token": "${K}", "model": "m"},
        context={"env": {"K": llm.key}},
    )
    client = OpenAiClient(entry, HIDING, transport=llm.transport())
    registry = Registry(HIDING)
    for tool in (*STEERING, *workspace_tools(workspace_of)):
        registry.add(tool)
    await world.rows("UPDATE tasks SET status = 'done' WHERE id = 2 RETURNING 1")
    await world.rows("UPDATE tasks SET status = 'queued' WHERE id = 1 RETURNING 1")
    async with world.store.transaction() as connection:
        await world.store.record_in(connection, 1, "request", "r1", {"text": "합을 구해 줘"})

    plan = {"goal": "합을 구합니다", "done_criteria": ["합이 나온다"], "steps": ["짜기"]}
    wrong, right = "print(sum(range(11))", "print(sum(range(11)))"
    run = ("workspace_run", {"command": "python sum.py"})
    evidence = [{"criterion": 1, "results": ["R3"], "why": "돌려 봤습니다"}]
    for made in (
        [("plan", plan), ("workspace_write", {"path": "sum.py", "content": wrong}), run],
        [("finish", {"report": "55", "evidence": evidence})],
        [("workspace_write", {"path": "sum.py", "content": right}), run],
        [("finish", {"report": "55", "evidence": [evidence[0] | {"results": ["R6"]}]})],
    ):
        llm.say(calls=[call(name, given, f"c{n}") for n, (name, given) in enumerate(made)])
    lease = await Queue(world.store, HIDING, "w", 3).take()
    assert lease is not None
    await Agent(world.store, registry, HIDING, client, world.workspaces, image=IMAGE).work(lease)

    assert await world.rows("SELECT status, verify_failures FROM tasks WHERE id = 1") == [
        ("done", 1)
    ]
    assert "SyntaxError" in llm.requests[1]["messages"][-1]["content"]
    assert '"output": "55' in json.dumps(llm.requests[3]["messages"][-1]["content"]).replace(
        "\\", ""
    )
    assert await world.rows("SELECT count(*) FROM sandboxes WHERE removed_at IS NULL") == [(0,)]

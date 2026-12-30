"""Agent loop: plan, execute, verify, report."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-009-1")
def test_ac_009_1() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-009-2")
def test_ac_009_2() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-009-9")
def test_ac_009_9() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-008-4")
def test_ac_008_4() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-008-6")
def test_ac_008_6() -> None:
    pytest.fail("not built yet")


# The loop checks calls against every tool (Registry.specs(forbidden_too=True), F-006),
# so the LLM is told that the action is forbidden.
@pytest.mark.ac("AC-012-8")
def test_ac_012_8_call_of_a_forbidden_tool_is_answered_as_forbidden() -> None:
    pytest.fail("not built yet")


# Tool results go to the LLM through the registry (F-006), which hides secrets in them.
@pytest.mark.ac("AC-014-1")
def test_ac_014_1_tool_results_reach_the_llm_with_secrets_masked() -> None:
    pytest.fail("not built yet")

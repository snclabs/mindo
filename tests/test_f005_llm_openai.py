"""LLM client for OpenAI-compatible endpoints."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-002-1")
def test_ac_002_1() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-002-4")
def test_ac_002_4() -> None:
    pytest.fail("not built yet")


# What is sent to the LLM is one of the places a secret must not reach (mindo.redact, F-002).
@pytest.mark.ac("AC-014-1")
def test_ac_014_1_text_sent_to_the_llm_has_secrets_masked() -> None:
    pytest.fail("not built yet")

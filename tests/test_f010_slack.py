"""Slack adapter."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-006-1")
def test_ac_006_1() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-006-2")
def test_ac_006_2() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-006-3")
def test_ac_006_3() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-006-4")
def test_ac_006_4() -> None:
    pytest.fail("not built yet")


# A messenger message is one of the places a secret must not reach (mindo.redact, F-002).
@pytest.mark.ac("AC-014-1")
def test_ac_014_1_messages_are_sent_with_secrets_masked() -> None:
    pytest.fail("not built yet")

"""Journal and recovery after a restart."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-009-4")
def test_ac_009_4() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-009-5")
def test_ac_009_5() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-009-6")
def test_ac_009_6() -> None:
    pytest.fail("not built yet")


# The journal is one of the places a secret must not reach (mindo.redact, F-002).
@pytest.mark.ac("AC-014-1")
def test_ac_014_1_journal_is_written_with_secrets_masked() -> None:
    pytest.fail("not built yet")


# What an API answered (F-008 gives it back as a result) is written to the work record.
@pytest.mark.ac("AC-004-2")
def test_ac_004_2_answer_of_an_api_is_written_to_the_work_record() -> None:
    pytest.fail("not built yet")

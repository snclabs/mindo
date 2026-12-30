"""Database schema, migrations and the work record."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-013-1")
def test_ac_013_1() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-013-8")
def test_ac_013_8() -> None:
    pytest.fail("not built yet")


# The work record is one of the places a secret must not reach (mindo.redact, F-002).
@pytest.mark.ac("AC-014-1")
def test_ac_014_1_records_are_written_with_secrets_masked() -> None:
    pytest.fail("not built yet")

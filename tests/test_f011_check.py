"""The check command."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-001-1")
def test_ac_001_1() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-001-6")
def test_ac_001_6() -> None:
    pytest.fail("not built yet")

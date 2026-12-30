"""Usage limits."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-025-1")
def test_ac_025_1() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-025-2")
def test_ac_025_2() -> None:
    pytest.fail("not built yet")

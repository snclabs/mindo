"""LLM outages."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-002-2")
def test_ac_002_2() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-002-3")
def test_ac_002_3() -> None:
    pytest.fail("not built yet")

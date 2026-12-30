"""Registered APIs as tools."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-004-1")
def test_ac_004_1() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-004-2")
def test_ac_004_2() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-004-3")
def test_ac_004_3() -> None:
    pytest.fail("not built yet")

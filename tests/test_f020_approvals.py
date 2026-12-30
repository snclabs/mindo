"""Approvals."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-012-1")
def test_ac_012_1() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-012-2")
def test_ac_012_2() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-012-3")
def test_ac_012_3() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-012-4")
def test_ac_012_4() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-012-6")
def test_ac_012_6() -> None:
    pytest.fail("not built yet")


# End to end: the Outcome that needs approval (F-006) turns into a request that an approver sees.
@pytest.mark.ac("AC-012-7")
def test_ac_012_7_call_that_needs_approval_becomes_an_approval_request() -> None:
    pytest.fail("not built yet")

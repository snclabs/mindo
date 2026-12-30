"""Controlling a messenger web client."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-019-1")
def test_ac_019_1() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-019-2")
def test_ac_019_2() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-019-3")
def test_ac_019_3() -> None:
    pytest.fail("not built yet")


# The browser profile folder is made private, on Windows as well (see mindo.files, F-002).
@pytest.mark.ac("AC-014-6")
def test_ac_014_6_browser_profile_is_kept_for_this_account_only() -> None:
    pytest.fail("not built yet")

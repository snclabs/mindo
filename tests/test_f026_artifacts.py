"""Keeping deliverables and their versions."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-010-6")
def test_ac_010_6() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-010-10")
def test_ac_010_10() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-010-11")
def test_ac_010_11() -> None:
    pytest.fail("not built yet")


# Artifact files are made with mindo.files (F-002).
@pytest.mark.ac("AC-014-6")
def test_ac_014_6_artifacts_are_kept_for_this_account_only() -> None:
    pytest.fail("not built yet")

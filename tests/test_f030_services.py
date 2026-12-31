"""Running the services: recovery, single instance, shutdown."""

import pytest

pytestmark = pytest.mark.skeleton


@pytest.mark.ac("AC-015-1")
def test_ac_015_1() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-015-2")
def test_ac_015_2() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-015-3")
def test_ac_015_3() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-015-4")
def test_ac_015_4() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-001-4")
def test_ac_001_4() -> None:
    pytest.fail("not built yet")


@pytest.mark.ac("AC-013-4")
def test_ac_013_4() -> None:
    pytest.fail("not built yet")


# McpServers (F-007) tells its on_change when a server goes away and when it is back.
@pytest.mark.ac("AC-003-2")
def test_ac_003_2_mcp_server_that_went_away_is_reported_to_the_messenger() -> None:
    pytest.fail("not built yet")

"""The package imports and reports a version."""

import re

import mindo


def test_version_is_a_version_string() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", mindo.__version__)

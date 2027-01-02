"""The rendered UI version must match the released version.

The release workflow tags the merge commit from pyproject.toml's
version, while the page chrome renders aiopass.__version__; if the two
drift, a released image advertises the wrong version.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import aiopass


def test_dunder_version_matches_pyproject() -> None:
    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )
    assert aiopass.__version__ == pyproject["project"]["version"]

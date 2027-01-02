"""aiopass: a forward-auth-gated Quick Connect approval bridge for AIOStreams.

The version lives in pyproject.toml (the release workflow tags from it);
this derives it from the installed distribution's metadata.
"""

from importlib.metadata import version

__version__ = version("aiopass")

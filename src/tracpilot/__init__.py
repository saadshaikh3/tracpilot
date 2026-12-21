"""TracPilot: NHS Trac job application assistant."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("tracpilot")
except PackageNotFoundError:  # running from a source tree that is not installed
    __version__ = "0.0.0"

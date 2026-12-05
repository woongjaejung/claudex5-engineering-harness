"""Build separate environments for trusted gates and the native Codex parent."""

from __future__ import annotations

import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from tempfile import TemporaryDirectory


def _shell_environment() -> dict[str, str]:
    # Keep the operator's executable search path and basic console settings.
    environment = {"PATH": os.environ.get("PATH", os.defpath)}
    for name in ("LANG", "LC_ALL", "LC_CTYPE", "TERM"):
        if name in os.environ:
            environment[name] = os.environ[name]
    return environment


def native_codex_environment() -> dict[str, str]:
    """Allow the native process to find the operator's existing local sign-in."""
    environment = _shell_environment()
    for name in ("HOME", "CODEX_HOME"):
        if name in os.environ:
            environment[name] = os.environ[name]
    return environment


@contextmanager
def gate_environment() -> Generator[dict[str, str], None, None]:
    """Give a trusted local gate an empty home for the duration of the command."""
    try:
        temporary_home = TemporaryDirectory(prefix="claudex5-gate-")
    except OSError:
        raise RuntimeError("Could not create a private gate home") from None
    try:
        home = temporary_home.name
        yield {**_shell_environment(), "HOME": home, "TMPDIR": home, "RUSTUP_AUTO_INSTALL": "0"}
    finally:
        try:
            temporary_home.cleanup()
        except OSError:
            print("WARNING: gate_home_cleanup_failed", file=sys.stderr)

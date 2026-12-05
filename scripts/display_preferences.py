"""Persist only the terminal dashboard's glyph choice, in a single explicit scope."""
from __future__ import annotations

import argparse
from collections.abc import Generator
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
from uuid import uuid4


GLYPHS = ("ascii", "unicode")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--global", dest="shared", action="store_true",
                        help="use the shared display preference instead of this project")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("show", help="print the saved glyph style or unset")
    actions.add_parser("set", help="save a terminal glyph style").add_argument("glyphs", choices=GLYPHS)
    actions.add_parser("clear", help="remove the saved glyph style")


def _name(shared: bool) -> str:
    if shared:
        return "global"
    project = Path.cwd().resolve(strict=True)
    identity = project.stat()
    key = f"{identity.st_dev}:{identity.st_ino}:".encode() + os.fsencode(project)
    return hashlib.sha256(key).hexdigest()


@contextmanager
def _directory(*, create: bool) -> Generator[int, None, None]:
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local/state"))
    if not base.is_absolute():
        raise ValueError("invalid preference directory")
    if create:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(base, flags)
    try:
        for part in ("claudex5-engineering-harness", "preferences"):
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            # The existing application directory may be searchable by others.
            forbidden = 0o077 if part == "preferences" else 0o022
            if info.st_uid != os.geteuid() or info.st_mode & forbidden:
                raise ValueError("unsafe preference directory")
        yield fd
    finally:
        os.close(fd)


def read_glyphs(*, shared: bool) -> str | None:
    name = _name(shared)
    try:
        with _directory(create=False) as parent:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(name, flags, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                        info.st_uid != os.geteuid() or info.st_mode & 0o077):
                    raise ValueError("unsafe preference file")
                value = os.read(fd, 9)
            finally:
                os.close(fd)
    except FileNotFoundError:
        return None
    for glyphs in GLYPHS:
        if value == (glyphs + "\n").encode("ascii"):
            return glyphs
    raise ValueError("invalid preference value")


def run(args: argparse.Namespace) -> None:
    if args.action == "show":
        print(read_glyphs(shared=args.shared) or "unset")
        return
    name = _name(args.shared)
    if args.action == "clear":
        try:
            with _directory(create=False) as parent:
                os.unlink(name, dir_fd=parent)
        except FileNotFoundError:
            pass
        return
    if args.action != "set" or args.glyphs not in GLYPHS:
        raise ValueError("invalid preference request")
    with _directory(create=True) as parent:
        stage = f".pending-{uuid4().hex}"
        fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write((args.glyphs + "\n").encode("ascii"))
                output.flush()
                os.fsync(output.fileno())
            os.replace(stage, name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(stage, dir_fd=parent)
            except FileNotFoundError:
                pass

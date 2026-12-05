"""Local macOS approval for one file mutation in the current invocation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from threading import Lock
from typing import Callable, Protocol
import unicodedata
from uuid import uuid4


# No project files, launch arguments, or environment variables supply this code.
# File and version details go through a private pipe solely as display data.
_SELECT_SCRIPT = """use framework "Foundation"
use scripting additions
on isLocalVolume(folderPath)
    set folderURL to current application's NSURL's fileURLWithPath:folderPath
    set {didRead, valueRead, readError} to folderURL's getResourceValue:(reference) forKey:(current application's NSURLVolumeIsLocalKey) |error|:(reference)
    if not didRead or valueRead is missing value then return false
    return (valueRead's boolValue()) as boolean
end isLocalVolume
on run
    try
        set chosenFolder to choose folder with prompt "Select the local workspace you control. Pause other writers before continuing."
        set chosenPath to POSIX path of chosenFolder
        if not my isLocalVolume(chosenPath) then return "NONLOCAL"
        return "SELECTED" & linefeed & chosenPath
    on error number -128
        return "CANCELLED"
    end try
end run
"""

_CONFIRM_SCRIPT = """use framework "Foundation"
use scripting additions
on run
    set payload to current application's NSFileHandle's fileHandleWithStandardInput()'s readDataToEndOfFile()
    set contentsText to (current application's NSString's alloc()'s initWithData:payload encoding:(current application's NSUTF8StringEncoding)) as text
    set AppleScript's text item delimiters to (ASCII character 12)
    set reviewPages to text items of contentsText
    set AppleScript's text item delimiters to ""
    set pageCount to count of reviewPages
    try
        repeat with pageIndex from 1 to pageCount
            set pageTitle to "Claudex5 file approval (" & pageIndex & "/" & pageCount & ")"
            set reviewPage to item pageIndex of reviewPages
            if pageIndex is pageCount then
                set dialogResult to display dialog reviewPage with title pageTitle buttons {"Cancel", "Approve"} default button "Cancel" cancel button "Cancel" with icon caution
                if button returned of dialogResult is not "Approve" then return "FAILED"
            else
                set dialogResult to display dialog reviewPage with title pageTitle buttons {"Cancel", "Next"} default button "Cancel" cancel button "Cancel" with icon caution
                if button returned of dialogResult is not "Next" then return "FAILED"
            end if
        end repeat
        return "APPROVED"
    on error number -128
        return "CANCELLED"
    end try
end run
"""

_OPERATIONS = {
    "move": ("Moves the file to an absent destination.",),
    "rename": ("Renames the file to an absent destination.",),
    "overwrite": ("Copies the source and keeps the source.", "It replaces the destination file."),
    "delete": ("Permanently deletes one regular file.", "The file is not sent to the Trash."),
}
_ERROR_CODES = frozenset({
    "approval_denied", "approval_scope_mismatch", "approval_unavailable", "approval_uncertain",
    "approval_display_invalid", "approval_expired", "approval_not_granted", "approval_mismatch",
    "approval_consumed", "approval_nonlocal_workspace",
})
_VERSION_NAME = re.compile(r"[A-Za-z][A-Za-z0-9 _-]{0,31}\Z")
_RESERVED_NAMES = frozenset({"operation", "workspace", "session", "source", "destination"})
_COLUMNS = 48
_LINES = 8
_MAX_PAGES = 10
_MAX_VALUE = 512
_SELECT_TIMEOUT = 120.0


class ApprovalError(Exception):
    """An approval failure with a fixed, non-sensitive code."""

    def __init__(self, code: str) -> None:
        self.code = code if code in _ERROR_CODES else "approval_uncertain"
        super().__init__(self.code)


@dataclass(frozen=True, repr=False)
class ApprovalDetails:
    operation: str
    workspace: Path
    session: str
    source: str
    destination: str
    versions: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        # Type hints are not enforced at runtime. Never bind a mutable list,
        # user-defined comparison, or mutable field to a previously shown grant.
        if (
            not isinstance(self.workspace, Path)
            or any(type(value) is not str for value in
                   (self.operation, self.session, self.source, self.destination))
            or type(self.versions) is not tuple
            or len(self.versions) > _MAX_PAGES * _LINES // 2
            or any(type(item) is not tuple or len(item) != 2
                   or type(item[0]) is not str or type(item[1]) is not str for item in self.versions)
        ):
            raise ApprovalError("approval_display_invalid")


class ApprovalService(Protocol):
    def confirm(self, details: ApprovalDetails, *, deadline: float) -> None: ...


class _Runner(Protocol):
    def __call__(
        self, args: list[str], *, input: bytes, stdout: int, stderr: int,
        check: bool, cwd: str, env: dict[str, str], timeout: float,
    ) -> subprocess.CompletedProcess[bytes]: ...


def _safe_text(value: str) -> bool:
    return not any(unicodedata.category(char)[0] == "C"
                   or unicodedata.category(char) in {"Zl", "Zp"} for char in value)


def _pages(details: ApprovalDetails) -> bytes:
    if (
        details.operation not in _OPERATIONS or not details.workspace.is_absolute()
        or not details.session or not details.source
        or (details.operation == "delete") != (not details.destination)
        or not details.versions
    ):
        raise ApprovalError("approval_display_invalid")
    fields = [
        ("Workspace", str(details.workspace)),
        ("Session", details.session),
        ("Source", details.source),
        ("Destination", details.destination),
    ]
    seen = set(_RESERVED_NAMES)
    for name, value in details.versions:
        key = name.casefold()
        if (not _VERSION_NAME.fullmatch(name) or name != name.rstrip()
                or "  " in name or key in seen or not value):
            raise ApprovalError("approval_display_invalid")
        seen.add(key)
        fields.append((name, value))

    pages = [["Operation: " + details.operation, *_OPERATIONS[details.operation],
              "", "Values are quoted; wrapped lines join.", "Non-ASCII uses JSON Unicode escapes."]]
    current: list[str] = []
    for name, value in fields:
        if len(value) > _MAX_VALUE or not _safe_text(value):
            raise ApprovalError("approval_display_invalid")
        if name == "Destination" and details.operation == "delete":
            encoded = "(none)"
        else:
            encoded = json.dumps(value, ensure_ascii=True)
        if len(encoded) > _MAX_VALUE:
            raise ApprovalError("approval_display_invalid")
        lines = [f"{name}:", *(encoded[i:i + _COLUMNS] for i in range(0, len(encoded), _COLUMNS))]
        # Keep the field title on each page, including long value continuations.
        if len(current) + len(lines) > _LINES and current:
            pages.append(current)
            current = []
        while len(lines) > _LINES:
            pages.append(lines[:_LINES])
            lines = [f"{name} (continued):", *lines[_LINES:]]
        current.extend(lines)
    if current:
        pages.append(current)
    final = ["Approve this exact operation?", "Operation: " + details.operation]
    for label, value in (("Workspace", str(details.workspace)), ("From", details.source),
                         ("To", details.destination)):
        if not value:
            continue
        line = label + ": " + json.dumps(value, ensure_ascii=False)
        width = sum(2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1 for char in line)
        final.append(line if width <= _COLUMNS else f"{label}: see earlier pages for the full path.")
    final.append("Cancel if any detail was unclear.")
    pages.append(final)
    if len(pages) > _MAX_PAGES:
        raise ApprovalError("approval_display_invalid")
    reference = "Review " + uuid4().hex[:12]
    return "\f".join("\n".join([reference, *page]) for page in pages).encode("utf-8")


class MacApproval:
    """Use only the native folder picker and native confirmations on macOS."""

    def __init__(
        self,
        *,
        run: _Runner | None = None,
        platform: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._run: _Runner = subprocess.run if run is None else run
        self._platform = sys.platform if platform is None else platform
        self._clock = clock
        self._workspace: Path | None = None
        self._lock = Lock()

    def _dialog(self, source: str, payload: bytes, *, deadline: float) -> bytes:
        if self._platform != "darwin":
            raise ApprovalError("approval_unavailable")
        remaining = deadline - self._clock()
        if not math.isfinite(remaining) or remaining <= 0:
            raise ApprovalError("approval_expired")
        try:
            result = self._run(
                ["/usr/bin/osascript", "-e", source], input=payload,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
                cwd="/", env={"PATH": "/usr/bin:/bin"}, timeout=remaining,
            )
        except subprocess.TimeoutExpired:
            raise ApprovalError("approval_expired") from None
        except OSError:
            raise ApprovalError("approval_unavailable") from None
        except Exception:
            raise ApprovalError("approval_uncertain") from None
        if self._clock() >= deadline:
            raise ApprovalError("approval_expired")
        if result.returncode != 0:
            raise ApprovalError("approval_unavailable")
        if result.stderr != b"" or not isinstance(result.stdout, bytes):
            raise ApprovalError("approval_uncertain")
        if result.stdout == b"CANCELLED\n":
            raise ApprovalError("approval_denied")
        return result.stdout

    def select_workspace(self, expected_root: Path) -> None:
        """Require the operator to select the canonical working directory."""
        with self._lock:
            self._workspace = None
            output = self._dialog(_SELECT_SCRIPT, b"", deadline=self._clock() + _SELECT_TIMEOUT)
            if output == b"NONLOCAL\n":
                raise ApprovalError("approval_nonlocal_workspace")
            if not output.startswith(b"SELECTED\n") or not output.endswith(b"\n") or len(output) > 8192:
                raise ApprovalError("approval_uncertain")
            try:
                selected_text = output[len(b"SELECTED\n"):-1].decode("utf-8")
            except UnicodeError:
                raise ApprovalError("approval_uncertain") from None
            if not _safe_text(selected_text) or not os.path.isabs(selected_text):
                raise ApprovalError("approval_uncertain")
            try:
                selected = Path(selected_text).resolve(strict=True)
                if selected != expected_root or not selected.is_dir():
                    raise ApprovalError("approval_scope_mismatch")
            except (OSError, RuntimeError, ValueError):
                raise ApprovalError("approval_scope_mismatch") from None
            self._workspace = selected

    def confirm(self, details: ApprovalDetails, *, deadline: float) -> None:
        with self._lock:
            if self._workspace is None or self._workspace != details.workspace:
                raise ApprovalError("approval_scope_mismatch")
            if self._dialog(_CONFIRM_SCRIPT, _pages(details), deadline=deadline) != b"APPROVED\n":
                raise ApprovalError("approval_uncertain")


class _State(Enum):
    PENDING = auto()
    APPROVED = auto()
    DENIED = auto()
    EXPIRED = auto()
    CONSUMED = auto()


@dataclass(repr=False)
class _Request:
    details: ApprovalDetails
    deadline: float
    state: _State = _State.PENDING


class ApprovalGate:
    """Bind one in-memory grant to exact details and one monotonic deadline."""

    def __init__(
        self, service: ApprovalService | None = None, *, ttl: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("approval TTL must be finite and positive")
        self._service = MacApproval(clock=clock) if service is None else service
        self._ttl = ttl
        self._clock = clock
        self._lock = Lock()
        self._requests: dict[str, _Request] = {}

    def request(self, details: ApprovalDetails) -> str:
        with self._lock:
            grant_id = uuid4().hex
            while grant_id in self._requests:
                grant_id = uuid4().hex
            pending = _Request(details, self._clock() + self._ttl)
            self._requests[grant_id] = pending
        try:
            if self._service.confirm(details, deadline=pending.deadline) is not None:
                raise ApprovalError("approval_uncertain")
        except BaseException as exc:
            with self._lock:
                expired = (
                    pending.state == _State.EXPIRED or self._clock() >= pending.deadline
                    or (isinstance(exc, ApprovalError) and exc.code == "approval_expired")
                )
                pending.state = _State.EXPIRED if expired else _State.DENIED
            if not isinstance(exc, Exception):
                raise
            if expired:
                raise ApprovalError("approval_expired") from None
            if isinstance(exc, ApprovalError):
                raise
            raise ApprovalError("approval_uncertain") from None

        with self._lock:
            if pending.state == _State.EXPIRED or self._clock() >= pending.deadline:
                pending.state = _State.EXPIRED
                raise ApprovalError("approval_expired")
            pending.state = _State.APPROVED
        return grant_id

    def consume(self, grant_id: str, details: ApprovalDetails) -> None:
        """Call immediately before publishing; a failed comparison revokes the grant."""
        with self._lock:
            pending = self._requests.get(grant_id)
            if pending is None:
                raise ApprovalError("approval_not_granted")
            if pending.state == _State.CONSUMED:
                raise ApprovalError("approval_consumed")
            if pending.state == _State.DENIED:
                raise ApprovalError("approval_not_granted")
            if pending.state == _State.EXPIRED or self._clock() >= pending.deadline:
                pending.state = _State.EXPIRED
                raise ApprovalError("approval_expired")
            if pending.state != _State.APPROVED:
                raise ApprovalError("approval_not_granted")
            if pending.details != details:
                pending.state = _State.DENIED
                raise ApprovalError("approval_mismatch")
            pending.state = _State.CONSUMED

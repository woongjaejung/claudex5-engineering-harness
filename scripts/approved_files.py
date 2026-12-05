"""Prepare and execute one approved regular-file operation on macOS or Linux.

Advisory locks coordinate instances using the same physical workspace root or
operand directory. Operations assume other writers cannot race the final
filesystem call. Network filesystems are outside that guarantee.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import os
import stat
import sys
import threading
import unicodedata
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
_STAGE_PREFIX = ".claudex5-stage-"
_PROTECTED_NAMES = {".git", ".hg", ".svn", ".bzr"}
_BLOCK_SIZE = 1024 * 1024


class FileOperationError(RuntimeError):
    """Report a stable error code without exposing host exception details."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class FileIdentity:
    device: int
    inode: int
    mode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    uid: int
    gid: int
    flags: int
    sha256: str

    def _metadata(self) -> tuple[int, ...]:
        return (
            self.device, self.inode, self.mode, self.size, self.mtime_ns,
            self.ctime_ns, self.uid, self.gid, self.flags,
        )


@dataclass(frozen=True)
class ResourceDetails:
    path: str
    parent_identity: tuple[int, int]
    file: FileIdentity | None


@dataclass(frozen=True)
class OperationDetails:
    operation: str
    workspace: str
    workspace_identity: tuple[int, int]
    source: ResourceDetails
    destination: ResourceDetails | None


@dataclass(frozen=True)
class _Resource:
    details: ResourceDetails
    directories: tuple[tuple[int, int], ...]
    parent_parts: tuple[str, ...]
    parent: int
    name: str
    descriptor: int | None


def _relative_parts(path: str) -> tuple[str, ...]:
    parts = tuple(path.split("/"))
    for part in parts:
        normalized = unicodedata.normalize("NFKC", part).casefold()
        if (
            not part
            or normalized in {".", ".."}
            or normalized in _PROTECTED_NAMES
            or normalized.startswith(_STAGE_PREFIX)
            or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in part)
        ):
            raise FileOperationError("invalid_path")
    return parts


def _identity(status: os.stat_result) -> tuple[int, int]:
    return status.st_dev, status.st_ino


def _lock_directory(descriptor: int, identity: tuple[int, int], held: set[tuple[int, int]]) -> None:
    if identity in held:
        return
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise FileOperationError("workspace_busy") from None
    held.add(identity)


def _open_workspace(workspace: Path, stack: ExitStack) -> int:
    parts = workspace.parts[1:]
    if workspace.anchor != os.sep or not parts:
        raise FileOperationError("invalid_workspace")
    try:
        _relative_parts("/".join(parts))
        with ExitStack() as ancestors:
            current = os.open(os.sep, _DIRECTORY_FLAGS)
            ancestors.callback(os.close, current)
            for part in parts[:-1]:
                current = os.open(part, _DIRECTORY_FLAGS, dir_fd=current)
                ancestors.callback(os.close, current)
            root = os.open(parts[-1], _DIRECTORY_FLAGS, dir_fd=current)
            stack.callback(os.close, root)
            return root
    except (OSError, FileOperationError):
        raise FileOperationError("invalid_workspace") from None


def _walk(
    root: int, root_device: int, parts: tuple[str, ...], stack: ExitStack
) -> tuple[int, tuple[tuple[int, int], ...]]:
    parent = root
    identities = []
    for part in parts:
        parent = os.open(part, _DIRECTORY_FLAGS, dir_fd=parent)
        stack.callback(os.close, parent)
        identity = _identity(os.fstat(parent))
        if identity[0] != root_device:
            raise FileOperationError("cross_filesystem")
        identities.append(identity)
    return parent, tuple(identities)


def _named_stat(parent: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _regular_metadata(status: os.stat_result, device: int) -> tuple[int, ...]:
    if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
        raise FileOperationError("unsafe_resource")
    if status.st_dev != device:
        raise FileOperationError("cross_filesystem")
    return (
        status.st_dev, status.st_ino, status.st_mode, status.st_size,
        status.st_mtime_ns, status.st_ctime_ns, status.st_uid, status.st_gid,
        getattr(status, "st_flags", 0),
    )


def _read_digest(descriptor: int, target: int | None = None) -> str:
    digest = hashlib.sha256()
    os.lseek(descriptor, 0, os.SEEK_SET)
    while block := os.read(descriptor, _BLOCK_SIZE):
        digest.update(block)
        if target is not None:
            remaining = memoryview(block)
            while remaining:
                size = os.write(target, remaining)
                if size == 0:
                    raise OSError(errno.EIO, "short staging write")
                remaining = remaining[size:]
    return digest.hexdigest()


def _file_snapshot(
    descriptor: int, parent: int, name: str, device: int, copy_to: int | None = None
) -> FileIdentity:
    before = _regular_metadata(os.fstat(descriptor), device)
    checksum = _read_digest(descriptor, copy_to)
    after = _regular_metadata(os.fstat(descriptor), device)
    named = _named_stat(parent, name)
    if before != after or named is None or after != _regular_metadata(named, device):
        raise FileOperationError("resource_changed")
    dev, ino, mode, size, mtime, ctime, uid, gid, flags = after
    return FileIdentity(dev, ino, mode, size, mtime, ctime, uid, gid, flags, checksum)


def _resource(
    root: int, root_device: int, path: str, parts: tuple[str, ...],
    existing: bool, stack: ExitStack, held: set[tuple[int, int]],
) -> _Resource:
    name = parts[-1]
    parent_parts = parts[:-1]
    parent, directories = _walk(root, root_device, parent_parts, stack)
    parent_identity = _identity(os.fstat(parent))
    _lock_directory(parent, parent_identity, held)
    status = _named_stat(parent, name)
    descriptor = None
    snapshot = None
    if existing:
        if status is None:
            raise FileOperationError("resource_missing")
        initial = _regular_metadata(status, root_device)
        descriptor = os.open(name, _FILE_FLAGS, dir_fd=parent)
        stack.callback(os.close, descriptor)
        if initial != _regular_metadata(os.fstat(descriptor), root_device):
            raise FileOperationError("resource_changed")
        snapshot = _file_snapshot(descriptor, parent, name, root_device)
    elif status is not None:
        raise FileOperationError("destination_exists")
    details = ResourceDetails(path, parent_identity, snapshot)
    return _Resource(details, directories, parent_parts, parent, name, descriptor)


def _native_no_replace() -> Callable[[int, bytes, int, bytes, int], int]:
    library = ctypes.CDLL(None, use_errno=True)
    name = "renameatx_np" if sys.platform == "darwin" else "renameat2"
    rename = getattr(library, name, None)
    if rename is None:
        raise FileOperationError("unsupported_filesystem")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    return rename


def _check_overwrite_metadata(descriptor: int) -> None:
    status = os.fstat(descriptor)
    if stat.S_IMODE(status.st_mode) & 0o7000 or getattr(status, "st_flags", 0):
        raise FileOperationError("unsupported_metadata")
    if sys.platform == "linux":
        list_attributes = getattr(os, "listxattr")
        if list_attributes(descriptor):
            raise FileOperationError("unsupported_metadata")
        return

    library = ctypes.CDLL(None, use_errno=True)
    list_attributes = library.flistxattr
    list_attributes.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    list_attributes.restype = ctypes.c_ssize_t
    length = list_attributes(descriptor, None, 0, 0)
    if length < 0:
        raise FileOperationError("unsupported_metadata")
    if length:
        names = ctypes.create_string_buffer(length)
        actual = list_attributes(descriptor, names, length, 0)
        if actual != length:
            raise FileOperationError("unsupported_metadata")
        # macOS can add this platform-managed attribute to newly created files.
        if set(names.raw.rstrip(b"\x00").split(b"\x00")) != {b"com.apple.provenance"}:
            raise FileOperationError("unsupported_metadata")

    get_acl = library.acl_get_fd_np
    get_acl.argtypes = [ctypes.c_int, ctypes.c_int]
    get_acl.restype = ctypes.c_void_p
    acl = get_acl(descriptor, 0x00000100)  # ACL_TYPE_EXTENDED
    if acl is not None:
        free_acl = library.acl_free
        free_acl.argtypes = [ctypes.c_void_p]
        free_acl.restype = ctypes.c_int
        free_acl(acl)
        raise FileOperationError("unsupported_metadata")
    if ctypes.get_errno() != errno.ENOENT:
        raise FileOperationError("unsupported_metadata")


class PreparedOperation:
    """Keep the selected root, parent directories and existing files pinned."""

    def __init__(self, details: OperationDetails, source: _Resource, destination: _Resource | None):
        self._details = details
        self._source = source
        self._destination = destination
        self._attempt_lock = threading.RLock()
        self._used = False

    @property
    def details(self) -> OperationDetails:
        return self._details

    def _revalidate(self, *, hash_contents: bool = True) -> None:
        try:
            if hash_contents:
                self._revalidate_pass(hash_contents=True)
            # The first input could change while a later input is being hashed.
            self._revalidate_pass(hash_contents=False)
        except (OSError, FileOperationError):
            raise FileOperationError("resource_changed") from None

    def _revalidate_pass(self, *, hash_contents: bool) -> None:
        with ExitStack() as opened:
            root = _open_workspace(Path(self.details.workspace), opened)
            if _identity(os.fstat(root)) != self.details.workspace_identity:
                raise FileOperationError("resource_changed")
            for resource in (self._source, self._destination):
                if resource is not None:
                    self._revalidate_resource(root, resource, hash_contents, opened)

    def _revalidate_resource(
        self, root: int, resource: _Resource, hash_contents: bool, opened: ExitStack,
    ) -> None:
        device = self.details.workspace_identity[0]
        parent, directories = _walk(root, device, resource.parent_parts, opened)
        if directories != resource.directories or _identity(os.fstat(parent)) != resource.details.parent_identity:
            raise FileOperationError("resource_changed")
        descriptor = resource.descriptor
        expected = resource.details.file
        if descriptor is None or expected is None:
            if _named_stat(parent, resource.name) is not None:
                raise FileOperationError("resource_changed")
        elif hash_contents:
            if _file_snapshot(descriptor, parent, resource.name, device) != expected:
                raise FileOperationError("resource_changed")
        else:
            named = _named_stat(parent, resource.name)
            if (
                named is None
                or _regular_metadata(named, device) != expected._metadata()
                or _regular_metadata(os.fstat(descriptor), device) != expected._metadata()
            ):
                raise FileOperationError("resource_changed")

    def execute(self, authorize: Callable[[], None]) -> None:
        """Revalidate and spend the attempt, consuming approval just before mutation."""
        with self._attempt_lock:
            if self._used:
                raise FileOperationError("operation_used")
            self._used = True
            self._execute(authorize)

    def _close(self) -> None:
        with self._attempt_lock:
            self._used = True

    def _execute(self, authorize: Callable[[], None]) -> None:
        source = self._source
        destination = self._destination
        if self.details.operation == "overwrite" and destination is not None:
            self._overwrite(destination, authorize)
            return

        self._revalidate()
        if destination is None:
            authorize()
            try:
                os.unlink(source.name, dir_fd=source.parent)
            except OSError:
                raise FileOperationError("outcome_uncertain") from None
            self._sync(source)
            return

        rename = _native_no_replace()
        source_name = os.fsencode(source.name)
        destination_name = os.fsencode(destination.name)
        flag = 0x00000004 if sys.platform == "darwin" else 1  # RENAME_EXCL / RENAME_NOREPLACE
        authorize()
        result = rename(source.parent, source_name, destination.parent, destination_name, flag)
        if result != 0:
            error = ctypes.get_errno()
            if error == errno.EEXIST:
                raise FileOperationError("destination_exists")
            if error in {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP}:
                raise FileOperationError("unsupported_filesystem")
            if error == errno.EXDEV:
                raise FileOperationError("cross_filesystem")
            raise FileOperationError("outcome_uncertain")
        self._sync(source, destination)

    def _overwrite(self, destination: _Resource, authorize: Callable[[], None]) -> None:
        self._revalidate(hash_contents=False)
        stage_name = _STAGE_PREFIX + uuid4().hex
        try:
            os.mkdir(stage_name, 0o700, dir_fd=destination.parent)
        except OSError:
            raise FileOperationError("staging_failed") from None
        attempted = False
        try:
            with ExitStack() as opened:
                stage = os.open(stage_name, _DIRECTORY_FLAGS, dir_fd=destination.parent)
                opened.callback(os.close, stage)
                if stat.S_IMODE(os.fstat(stage).st_mode) != 0o700:
                    raise FileOperationError("staging_failed")
                _check_overwrite_metadata(stage)
                try:
                    self._stage_overwrite(stage, destination)
                    self._revalidate()
                    authorize()
                    attempted = True
                    os.replace("content", destination.name, src_dir_fd=stage, dst_dir_fd=destination.parent)
                finally:
                    if _named_stat(stage, "content") is not None:
                        os.unlink("content", dir_fd=stage)
        except OSError:
            code = "outcome_uncertain" if attempted else "staging_failed"
            raise FileOperationError(code) from None
        finally:
            try:
                os.rmdir(stage_name, dir_fd=destination.parent)
            except OSError:
                code = "outcome_uncertain" if attempted else "staging_cleanup_failed"
                raise FileOperationError(code) from None
        self._sync(destination)

    def _stage_overwrite(self, stage: int, destination: _Resource) -> None:
        source = self._source
        source_fd = source.descriptor
        target_fd = destination.descriptor
        expected_source = source.details.file
        expected_target = destination.details.file
        if source_fd is None or target_fd is None or expected_source is None or expected_target is None:
            raise FileOperationError("invalid_operation")
        _check_overwrite_metadata(source_fd)
        _check_overwrite_metadata(target_fd)
        staged_fd = os.open(
            "content", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=stage,
        )
        try:
            _check_overwrite_metadata(staged_fd)
            actual = _file_snapshot(source_fd, source.parent, source.name, expected_source.device, staged_fd)
            if actual != expected_source:
                raise FileOperationError("resource_changed")
            staged_status = os.fstat(staged_fd)
            if staged_status.st_uid != expected_target.uid or staged_status.st_gid != expected_target.gid:
                os.fchown(staged_fd, expected_target.uid, expected_target.gid)
            os.fchmod(staged_fd, stat.S_IMODE(expected_target.mode))
            _check_overwrite_metadata(staged_fd)
            os.fsync(staged_fd)
        finally:
            os.close(staged_fd)

    @staticmethod
    def _sync(source: _Resource, destination: _Resource | None = None) -> None:
        try:
            os.fsync(source.parent)
            if destination is not None and destination.details.parent_identity != source.details.parent_identity:
                os.fsync(destination.parent)
        except OSError:
            raise FileOperationError("outcome_uncertain") from None


@contextmanager
def prepare_operation(
    workspace: Path, operation: str, source: str, destination: str | None = None,
) -> Generator[PreparedOperation, None, None]:
    """Inspect the selected files and hold the directory lock until context exit."""
    if sys.platform not in {"darwin", "linux"}:
        raise FileOperationError("unsupported_platform")
    if operation not in {"delete", "move", "rename", "overwrite"} or (
        (operation == "delete") != (destination is None)
    ):
        raise FileOperationError("invalid_operation")
    source_parts = _relative_parts(source)
    destination_parts = _relative_parts(destination) if destination is not None else None
    if source_parts == destination_parts:
        raise FileOperationError("invalid_operation")

    with ExitStack() as opened:
        root = _open_workspace(workspace, opened)
        try:
            root_identity = _identity(os.fstat(root))
            held: set[tuple[int, int]] = set()
            _lock_directory(root, root_identity, held)
            origin = _resource(root, root_identity[0], source, source_parts, True, opened, held)
            target = None
            if destination is not None and destination_parts is not None:
                target = _resource(
                    root, root_identity[0], destination, destination_parts, operation == "overwrite", opened, held,
                )
                if operation == "rename" and origin.details.parent_identity != target.details.parent_identity:
                    raise FileOperationError("invalid_operation")
                if origin.details.file == target.details.file:
                    raise FileOperationError("invalid_operation")
        except OSError:
            raise FileOperationError("unsafe_resource") from None

        details = OperationDetails(
            operation, str(workspace), root_identity, origin.details, target.details if target is not None else None,
        )
        prepared = PreparedOperation(details, origin, target)
        try:
            yield prepared
        finally:
            prepared._close()

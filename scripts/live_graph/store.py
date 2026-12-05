"""Private append-only storage for Claudex5 live graph events."""

from __future__ import annotations

import copy
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import stat
import time
from typing import Any
from uuid import uuid4

from .model import (
    EDGE_KINDS,
    NODE_KINDS,
    NODE_STATES,
    ROLE_METADATA,
    SCHEMA_VERSION,
    new_snapshot,
    reduce_event,
    validate_identifier,
    validate_record_identifier,
)


_TEXT_FIELDS = frozenset({"label", "title", "session_title", "description"})
_NODE_METADATA_FIELDS = frozenset({"superseded_by", "role"})
_NODE_STRUCTURE_FIELDS = frozenset(
    {"kind", "state", "parent_id", "parent_edge_kind", "dependencies"}
)
_PAYLOAD_FIELDS: dict[str, frozenset[str]] = {
    "session.started": frozenset(),
    "session.ended": frozenset({"state"}),
    "node.created": _NODE_METADATA_FIELDS | _NODE_STRUCTURE_FIELDS,
    "task.created": _NODE_METADATA_FIELDS | _NODE_STRUCTURE_FIELDS | frozenset({"supersedes"}),
    "node.started": _NODE_METADATA_FIELDS | _NODE_STRUCTURE_FIELDS,
    "node.finished": _NODE_METADATA_FIELDS | _NODE_STRUCTURE_FIELDS,
    "task.updated": _NODE_METADATA_FIELDS | _NODE_STRUCTURE_FIELDS | frozenset({"supersedes"}),
    "node.updated": _NODE_METADATA_FIELDS,
    "edge.created": frozenset({"target", "kind"}),
    "checkpoint": frozenset(),
}
_SNAPSHOT_FIELDS = frozenset(
    {
        "schema_version", "session_id", "cwd", "title", "created_at", "updated_at",
        "sequence", "status", "degraded", "root_node_id", "nodes", "edges", "checkpoints",
        "_event_log_size", "_event_log_mtime_ns", "_event_log_sequence",
    }
)
_NODE_FIELDS = frozenset(
    {
        "id", "kind", "label", "description", "state", "sequence", "created_at",
        "started_at", "finished_at", "degraded", "role", "model", "effort", "superseded_by",
    }
)
_EDGE_FIELDS = frozenset({"id", "source", "target", "kind"})
_CHECKPOINT_FIELDS = frozenset({"sequence", "timestamp", "label"})
_GATE_LABELS = frozenset({
    "Deterministic quality gates", "lint", "typecheck", "test", "build", "pytest",
    "unittest", "go-test", "cargo-test",
})
ProjectBinding = tuple[str, int, int]


def _is_int(value: object, *, minimum: int = 0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _valid_snapshot(snapshot: object, session_id: str) -> bool:
    """Validate the persisted presentation schema before returning cached data."""
    if not isinstance(snapshot, dict) or not set(snapshot).issubset(_SNAPSHOT_FIELDS):
        return False
    if snapshot.get("schema_version") != SCHEMA_VERSION or snapshot.get("session_id") != session_id:
        return False
    if not all(isinstance(snapshot.get(key), str) for key in ("cwd", "created_at", "updated_at")):
        return False
    if "title" in snapshot and not isinstance(snapshot["title"], str):
        return False
    if not _is_int(snapshot.get("sequence")) or snapshot.get("status") not in NODE_STATES:
        return False
    for key in ("_event_log_size", "_event_log_mtime_ns", "_event_log_sequence"):
        if key in snapshot and not _is_int(snapshot[key]):
            return False
    if not isinstance(snapshot.get("degraded"), bool):
        return False
    try:
        root_node_id = validate_identifier(snapshot.get("root_node_id"), name="root node identifier")
    except ValueError:
        return False
    nodes = snapshot.get("nodes")
    edges = snapshot.get("edges")
    checkpoints = snapshot.get("checkpoints")
    if not isinstance(nodes, dict) or root_node_id not in nodes or not isinstance(edges, dict) or not isinstance(checkpoints, list):
        return False
    for node_id, node in nodes.items():
        try:
            safe_node_id = validate_identifier(node_id, name="node identifier")
        except ValueError:
            return False
        if not isinstance(node, dict) or not set(node).issubset(_NODE_FIELDS):
            return False
        if node.get("id") != safe_node_id or node.get("kind") not in NODE_KINDS or node.get("state") not in NODE_STATES:
            return False
        if not isinstance(node.get("label"), str) or not _is_int(node.get("sequence")):
            return False
        for key in ("description", "created_at", "started_at", "finished_at", "role", "model", "effort"):
            if key in node and not isinstance(node[key], str):
                return False
        if "degraded" in node and not isinstance(node["degraded"], bool):
            return False
        if "superseded_by" in node:
            try:
                validate_identifier(node["superseded_by"], name="superseding node identifier")
            except ValueError:
                return False
    for edge_id, edge in edges.items():
        if not isinstance(edge_id, str) or not isinstance(edge, dict) or set(edge) != _EDGE_FIELDS:
            return False
        if edge.get("id") != edge_id or edge.get("kind") not in EDGE_KINDS:
            return False
        try:
            validate_identifier(edge.get("source"), name="edge source")
            validate_identifier(edge.get("target"), name="edge target")
        except ValueError:
            return False
    for checkpoint in checkpoints:
        if not isinstance(checkpoint, dict) or set(checkpoint) != _CHECKPOINT_FIELDS:
            return False
        if not _is_int(checkpoint.get("sequence"), minimum=1):
            return False
        if not isinstance(checkpoint.get("timestamp"), str) or not isinstance(checkpoint.get("label"), str):
            return False
    return True


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical_cwd(value: object) -> str:
    if not isinstance(value, (str, os.PathLike)) or not str(value):
        return ""
    return str(Path(value).expanduser().resolve(strict=False))


def _project_binding(cwd: str) -> ProjectBinding:
    directory = Path(cwd).stat()
    if not stat.S_ISDIR(directory.st_mode):
        raise ValueError("project path must be a directory")
    return cwd, directory.st_dev, directory.st_ino


def _safe_payload(event_type: str, payload: dict[str, object]) -> dict[str, object]:
    """Copy only reducer-supported, scalar lifecycle fields into private state."""
    for key in _TEXT_FIELDS:
        if key in payload and not isinstance(payload[key], str):
            raise ValueError("invalid event text field")
    for key in ("role", "model", "effort"):
        if key in payload and not isinstance(payload[key], str):
            raise ValueError("invalid event metadata field")

    allowed = _PAYLOAD_FIELDS.get(event_type, frozenset())
    safe_payload = {key: payload[key] for key in allowed if key in payload}
    kinds = EDGE_KINDS if event_type == "edge.created" else NODE_KINDS
    for key, choices in (("kind", kinds), ("state", NODE_STATES), ("parent_edge_kind", EDGE_KINDS)):
        if key in safe_payload:
            value = safe_payload[key]
            if not isinstance(value, str) or value not in choices:
                raise ValueError("invalid event structural field")
    if "dependencies" in safe_payload:
        dependencies = safe_payload["dependencies"]
        if not isinstance(dependencies, list) or not all(isinstance(item, str) for item in dependencies):
            raise ValueError("invalid event structural field")

    for key in ("parent_id", "target", "superseded_by", "supersedes"):
        if key in safe_payload:
            validate_record_identifier(safe_payload[key], name="event reference")
    if isinstance(dependencies := safe_payload.get("dependencies"), list):
        for dependency in dependencies:
            validate_record_identifier(dependency, name="event dependency")
    role = safe_payload.pop("role", None)
    if isinstance(role, str) and role in ROLE_METADATA:
        safe_payload.update({"role": role, "label": role, **ROLE_METADATA[role]})
    label = payload.get("label")
    if safe_payload.get("kind") == "quality_gate" and isinstance(label, str) and label in _GATE_LABELS:
        safe_payload["label"] = label
    return safe_payload


class StateStore:
    """Store lifecycle events with private permissions and bounded locking."""

    def __init__(
        self, root: Path | None = None, lock_timeout: float = 0.2, *, cwd: Path | str | None = None,
    ):
        if lock_timeout < 0:
            raise ValueError("lock timeout must not be negative")
        if root is None:
            state_home = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local/state"))
            if not state_home.is_absolute():
                raise ValueError("invalid state directory")
            root = state_home / "claudex5-engineering-harness" / "runs"
        self.root = Path(root).expanduser().absolute()
        self.cwd = canonical_cwd(cwd if cwd is not None else Path.cwd())
        if not self.cwd:
            raise ValueError("project directory is required")
        self._project = _project_binding(self.cwd)
        self._managed_path_boundary = (
            self.root.parents[1] if len(self.root.parents) > 1 else self.root.parent
        )
        self.lock_timeout = lock_timeout

    @staticmethod
    def _reject_symlink(path: Path) -> None:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return
        if stat.S_ISLNK(mode):
            raise ValueError("managed state path must not contain a symbolic link")

    def _reject_symlink_components(self, path: Path) -> None:
        """Reject every component inside the caller-managed state boundary."""
        absolute = path.absolute()
        try:
            relative = absolute.relative_to(self._managed_path_boundary)
        except ValueError as error:
            raise ValueError("managed state path escaped its boundary") from error
        current = self._managed_path_boundary
        self._reject_symlink(current)
        for part in relative.parts:
            current /= part
            self._reject_symlink(current)

    def _ensure_root(self) -> None:
        self._reject_symlink_components(self.root)
        if not self.root.exists():
            nearest = self.root.parent
            while not nearest.exists() and nearest != nearest.parent:
                nearest = nearest.parent
            self._reject_symlink(nearest)
        self._reject_symlink(self.root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._reject_symlink_components(self.root)
        os.chmod(self.root, 0o700)

    def _run_dir(self, session_id: object, *, create: bool) -> Path:
        safe_session = validate_identifier(session_id, name="session identifier")
        if create:
            self._ensure_root()
        else:
            self._reject_symlink_components(self.root)
        run_dir = self.root / safe_session
        self._reject_symlink(run_dir)
        if create:
            run_dir.mkdir(mode=0o700, exist_ok=True)
            self._reject_symlink(run_dir)
            os.chmod(run_dir, 0o700)
        return run_dir

    @staticmethod
    def _open_private(path: Path, flags: int) -> int:
        if path.is_symlink():
            raise ValueError("managed state file must not be a symbolic link")
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags | nofollow, 0o600)
        os.fchmod(descriptor, 0o600)
        return descriptor

    def _lock(self, run_dir: Path):
        lock_path = run_dir / ".lock"
        descriptor = self._open_private(lock_path, os.O_CREAT | os.O_RDWR)
        stream = os.fdopen(descriptor, "r+", encoding="utf-8")
        deadline = time.monotonic() + self.lock_timeout
        while True:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not os.path.samestat(os.fstat(stream.fileno()), lock_path.stat()):
                    raise FileNotFoundError("live graph run was removed")
                return stream
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN):
                    stream.close()
                    raise
                if time.monotonic() >= deadline:
                    stream.close()
                    raise TimeoutError("live graph state lock timed out") from None
                time.sleep(min(0.01, max(0, deadline - time.monotonic())))

    def _write_snapshot(self, run_dir: Path, snapshot: dict[str, object]) -> None:
        self._write_private_json(run_dir, "snapshot.json", snapshot)

    def _write_private_json(
        self, run_dir: Path, filename: str, value: dict[str, object],
    ) -> None:
        destination = run_dir / filename
        self._reject_symlink(destination)
        temporary = run_dir / f".snapshot.{os.getpid()}.{uuid4().hex}.tmp"
        descriptor = self._open_private(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
            os.chmod(destination, 0o600)
            directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            directory_fd = os.open(run_dir, directory_flags)
            try:
                os.fsync(directory_fd)
            except OSError as error:
                unsupported = {errno.EBADF, errno.EINVAL}
                if hasattr(errno, "ENOTSUP"):
                    unsupported.add(errno.ENOTSUP)
                if error.errno not in unsupported:
                    raise
            finally:
                os.close(directory_fd)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _read_json(path: Path) -> dict[str, object] | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeError):
            return None
        return value if isinstance(value, dict) else None

    def _verify_project(self) -> None:
        if _project_binding(self.cwd) != self._project:
            raise LookupError("current project is unavailable")

    def _bound_project(self, run_dir: Path, session_id: str) -> ProjectBinding | None:
        marker_path = run_dir / "project.json"
        self._reject_symlink(marker_path)
        marker = self._read_json(marker_path)
        if marker is None or marker.get("session_id") != session_id:
            return None
        project = marker.get("cwd")
        if not isinstance(project, str) or not Path(project).is_absolute():
            return None
        device, inode = marker.get("device"), marker.get("inode")
        if not isinstance(device, int) or isinstance(device, bool) or device < 0:
            return None
        if not isinstance(inode, int) or isinstance(inode, bool) or inode < 1:
            return None
        return project, device, inode

    def _event_log_stat(self, run_dir: Path) -> os.stat_result | None:
        events_path = run_dir / "events.jsonl"
        self._reject_symlink(events_path)
        try:
            return events_path.stat()
        except (FileNotFoundError, OSError):
            return None

    @staticmethod
    def _mark_event_log(snapshot: dict[str, object], event_stat: os.stat_result | None, sequence: int) -> None:
        if event_stat is None:
            snapshot.pop("_event_log_size", None)
            snapshot.pop("_event_log_mtime_ns", None)
            snapshot.pop("_event_log_sequence", None)
            return
        snapshot["_event_log_size"] = event_stat.st_size
        snapshot["_event_log_mtime_ns"] = event_stat.st_mtime_ns
        snapshot["_event_log_sequence"] = sequence

    def _cached_is_current(
        self, snapshot: dict[str, object] | None, run_dir: Path, session_id: str
    ) -> bool:
        if snapshot is None or not _valid_snapshot(snapshot, session_id):
            return False
        marker_size = snapshot.get("_event_log_size")
        marker_mtime = snapshot.get("_event_log_mtime_ns")
        event_stat = self._event_log_stat(run_dir)
        if event_stat is None:
            if isinstance(marker_size, int):
                snapshot["degraded"] = True
            return True
        if marker_size is not None or marker_mtime is not None:
            if isinstance(marker_size, int) and event_stat.st_size < marker_size:
                snapshot["degraded"] = True
                return True
            return marker_size == event_stat.st_size and marker_mtime == event_stat.st_mtime_ns

        # Schema-v1 snapshots created before the durable marker are current when
        # their atomic snapshot write followed the last append. This preserves
        # legacy snapshots without replaying or rewriting them on ordinary reads.
        snapshot_path = run_dir / "snapshot.json"
        try:
            return snapshot_path.stat().st_mtime_ns >= event_stat.st_mtime_ns
        except OSError:
            return False

    def _recover(
        self, run_dir: Path, session_id: str, bound_project: str | None = None,
    ) -> dict[str, object] | None:
        events_path = run_dir / "events.jsonl"
        self._reject_symlink(events_path)
        try:
            lines = events_path.read_bytes().splitlines()
        except (FileNotFoundError, OSError):
            return None
        valid_events: list[dict[str, object]] = []
        degraded = False
        durable_sequence = 0
        for index, line in enumerate(lines):
            try:
                value = json.loads(line.decode("utf-8"))
                if not isinstance(value, dict):
                    raise ValueError
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                if index != len(lines) - 1:
                    degraded = True
                continue
            valid_events.append(value)
            sequence = value.get("sequence")
            if (
                value.get("schema_version") == SCHEMA_VERSION
                and value.get("session_id") == session_id
                and _is_int(sequence, minimum=1)
            ):
                durable_sequence = max(durable_sequence, sequence)
        if not valid_events:
            return None
        cwd = bound_project or ""
        if bound_project is None:
            for event in valid_events:
                payload = event.get("payload")
                if event.get("event_type") == "session.started" and isinstance(payload, dict):
                    cwd = canonical_cwd(payload.get("cwd"))
                    break
        snapshot: dict[str, object] = new_snapshot(
            session_id,
            cwd,
            str(valid_events[0].get("timestamp", _utc_now())),
        )
        for event in valid_events:
            try:
                reduce_event(snapshot, event)
            except (TypeError, ValueError, KeyError):
                degraded = True
        if degraded:
            snapshot["degraded"] = True
        self._mark_event_log(snapshot, self._event_log_stat(run_dir), durable_sequence)
        return snapshot

    def _load_unlocked(
        self, run_dir: Path, session_id: str, bound_project: str | None,
    ) -> dict[str, object] | None:
        snapshot_path = run_dir / "snapshot.json"
        self._reject_symlink(snapshot_path)
        snapshot = self._read_json(snapshot_path)
        if snapshot is not None and self._cached_is_current(snapshot, run_dir, session_id) and (
            bound_project is None or snapshot.get("cwd") == bound_project
        ):
            return snapshot
        return self._recover(run_dir, session_id, bound_project)

    def append(
        self,
        session_id: str,
        event_type: str,
        node_id: str,
        payload: dict[str, object] | None,
        source: str = "explicit",
    ) -> dict[str, object]:
        """Validate, sequence, persist, and reduce a caller event."""
        session_id = validate_record_identifier(session_id, name="session identifier")
        node_id = validate_record_identifier(node_id, name="node identifier")
        validate_identifier(source, name="event source")
        if source not in {"claude-hook", "codex-wrapper", "gate-wrapper"}:
            source = "explicit"
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise ValueError("event payload must be an object")
        self._verify_project()
        starts_session = event_type == "session.started"
        if "cwd" in payload and canonical_cwd(payload["cwd"]) != self.cwd:
            raise ValueError("event directory must match the current project")
        safe_payload = _safe_payload(event_type, payload)
        if starts_session:
            if node_id != f"session:{session_id}":
                raise ValueError("invalid session root node")
            safe_payload["cwd"] = self.cwd
        run_dir = self._run_dir(session_id, create=starts_session)
        if not run_dir.exists():
            raise LookupError("session is unavailable in the current project")
        lock_stream = self._lock(run_dir)
        try:
            self._verify_project()
            bound_project = self._bound_project(run_dir, session_id)
            if bound_project is None:
                if not starts_session or any(
                    os.path.lexists(run_dir / name)
                    for name in ("project.json", "events.jsonl", "snapshot.json")
                ):
                    raise LookupError("session is unavailable in the current project")
                cwd, device, inode = self._project
                self._write_private_json(
                    run_dir, "project.json",
                    {"cwd": cwd, "device": device, "inode": inode, "session_id": session_id},
                )
                bound_project = self._project
            if bound_project != self._project:
                raise LookupError("session is unavailable in the current project")
            snapshot = self._load_unlocked(run_dir, session_id, self.cwd)
            timestamp = _utc_now()
            event_stat = self._event_log_stat(run_dir)
            if snapshot is None:
                if not starts_session or (event_stat is not None and event_stat.st_size > 0):
                    raise LookupError("session is unavailable in the current project")
                snapshot = new_snapshot(session_id, self.cwd, timestamp)
            marker_size = snapshot.get("_event_log_size")
            if isinstance(marker_size, int) and (
                event_stat is None or event_stat.st_size < marker_size
            ):
                raise ValueError("event log is missing or truncated; refusing to append")
            durable_sequence = int(snapshot.get("_event_log_sequence", snapshot.get("sequence", 0)))
            sequence = max(int(snapshot.get("sequence", 0)), durable_sequence) + 1
            event: dict[str, object] = {
                "schema_version": SCHEMA_VERSION,
                "event_id": str(uuid4()),
                "session_id": session_id,
                "sequence": sequence,
                "timestamp": timestamp,
                "event_type": event_type,
                "source": source,
                "node_id": node_id,
                "payload": safe_payload,
            }
            next_snapshot = reduce_event(copy.deepcopy(snapshot), event)
            events_path = run_dir / "events.jsonl"
            descriptor = self._open_private(events_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                separated_partial = False
                if event_stat is not None and event_stat.st_size > 0:
                    with events_path.open("rb") as existing:
                        existing.seek(-1, os.SEEK_END)
                        if existing.read(1) != b"\n":
                            stream.write("\n")
                            separated_partial = True
                stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            if separated_partial:
                next_snapshot["degraded"] = True
            self._mark_event_log(next_snapshot, self._event_log_stat(run_dir), sequence)
            self._write_snapshot(run_dir, next_snapshot)
            return event
        finally:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
            lock_stream.close()

    def load(self, session_id: str) -> dict[str, object] | None:
        return self._load(session_id, all_projects=False)

    def _load(self, session_id: str, *, all_projects: bool) -> dict[str, object] | None:
        session_id = validate_identifier(session_id, name="session identifier")
        if not all_projects:
            self._verify_project()
        run_dir = self._run_dir(session_id, create=False)
        if not run_dir.exists():
            return None
        self._reject_symlink(run_dir)
        project = self._bound_project(run_dir, session_id)
        if all_projects:
            return self._load_unlocked(run_dir, session_id, project[0] if project is not None else None)
        if project != self._project:
            return None
        snapshot_path = run_dir / "snapshot.json"
        self._reject_symlink(snapshot_path)
        cached = self._read_json(snapshot_path)
        if cached is not None and self._cached_is_current(cached, run_dir, session_id) and cached.get("cwd") == self.cwd:
            self._verify_project()
            if self._bound_project(run_dir, session_id) == self._project:
                return cached
            return None
        lock_stream = self._lock(run_dir)
        try:
            self._verify_project()
            if self._bound_project(run_dir, session_id) != self._project:
                return None
            cached = self._read_json(snapshot_path)
            if cached is not None and self._cached_is_current(cached, run_dir, session_id) and cached.get("cwd") == self.cwd:
                return cached
            snapshot = self._recover(run_dir, session_id, self.cwd)
            if snapshot is not None and _valid_snapshot(snapshot, session_id):
                self._write_snapshot(run_dir, snapshot)
                return snapshot
            return None
        finally:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
            lock_stream.close()

    def _snapshots_unordered(self, *, all_projects: bool) -> list[dict[str, object]]:
        if not all_projects:
            self._verify_project()
        self._reject_symlink_components(self.root)
        if not self.root.exists():
            return []
        snapshots: list[dict[str, object]] = []
        for candidate in self.root.iterdir():
            self._reject_symlink(candidate)
            if not candidate.is_dir():
                continue
            try:
                session_id = validate_identifier(candidate.name, name="session identifier")
            except ValueError:
                continue
            snapshot = self._load(session_id, all_projects=all_projects)
            if snapshot is None:
                continue
            snapshots.append(snapshot)
        return snapshots

    def snapshots(self, *, all_projects: bool = False) -> list[dict[str, object]]:
        """Return current session snapshots in stable running-first order."""
        snapshots = self._snapshots_unordered(all_projects=all_projects)
        snapshots.sort(key=lambda snapshot: str(snapshot.get("session_id", "")), reverse=True)
        snapshots.sort(key=lambda snapshot: str(snapshot.get("updated_at", "")), reverse=True)
        snapshots.sort(key=lambda snapshot: snapshot.get("status") != "running")
        return snapshots

    def latest(self) -> dict[str, object] | None:
        snapshots = self.snapshots()
        return snapshots[0] if snapshots else None

    def _remove_run(self, candidate: Path) -> str:
        self._reject_symlink(candidate)
        if candidate.parent != self.root or not candidate.is_dir():
            raise ValueError("run path escaped state root")
        session_id = validate_identifier(candidate.name, name="session identifier")
        if candidate.resolve(strict=True).parent != self.root.resolve(strict=True):
            raise ValueError("run path escaped state root")
        shutil.rmtree(candidate)
        return session_id

    def cleanup(self, max_age_days: float = 7) -> list[str]:
        if not math.isfinite(max_age_days) or max_age_days < 0:
            raise ValueError("maximum age must be finite and nonnegative")
        self._verify_project()
        self._ensure_root()
        cutoff = time.time() - max_age_days * 86400
        removed: list[str] = []
        for candidate in sorted(self.root.iterdir(), key=lambda path: path.name):
            self._reject_symlink(candidate)
            if not candidate.is_dir():
                continue
            validate_identifier(candidate.name, name="session identifier")
            if self._bound_project(candidate, candidate.name) != self._project:
                continue
            event_log = candidate / "events.jsonl"
            snapshot_path = candidate / "snapshot.json"
            self._reject_symlink(event_log)
            self._reject_symlink(snapshot_path)
            timestamps = [
                path.stat().st_mtime
                for path in (event_log, snapshot_path)
                if path.exists()
            ]
            if max(timestamps, default=candidate.stat().st_mtime) >= cutoff:
                continue
            lock_stream = self._lock(candidate)
            try:
                self._verify_project()
                if self._bound_project(candidate, candidate.name) != self._project:
                    continue
                timestamps = [
                    path.stat().st_mtime
                    for path in (event_log, snapshot_path)
                    if path.exists()
                ]
                if max(timestamps, default=candidate.stat().st_mtime) >= cutoff:
                    continue
                snapshot = self._load_unlocked(candidate, candidate.name, self.cwd)
                if snapshot is not None and snapshot.get("status") == "running":
                    continue
                removed.append(self._remove_run(candidate))
            finally:
                fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
                lock_stream.close()
        return removed

    def clear_all(self) -> list[str]:
        self._ensure_root()
        removed: list[str] = []
        for candidate in sorted(self.root.iterdir(), key=lambda path: path.name):
            self._reject_symlink(candidate)
            if candidate.is_dir():
                validate_identifier(candidate.name, name="session identifier")
                with self._lock(candidate):
                    removed.append(self._remove_run(candidate))
            elif candidate.name.startswith(".snapshot."):
                candidate.unlink()
        return removed

#!/usr/bin/env python3
"""Command-line interface for Claudex5 live graph observability."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Mapping, Sequence, TextIO
from uuid import uuid4

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from scripts.execution_env import gate_environment, native_codex_environment
from scripts import display_preferences
from scripts.role_policy import ROLE_POLICIES, SANDBOXES, RolePolicyError, prepare_native_launch, select_role
from scripts.live_graph.sessions import SessionSelection, build_bundle, catalog, group_snapshots
from scripts.live_graph.store import StateStore, canonical_cwd
from scripts.live_graph.terminal import render_all_sessions, render_session_catalog, render_snapshot


class _CommandParser(argparse.ArgumentParser):
    """Keep arbitrary user arguments out of controlled command diagnostics."""
    redact_arguments = False

    def error(self, message: str):
        if (
            self.redact_arguments
            or self.prog in {"claudex5 codex-run", "claudex5 gate-run", "claudex5 file", "claudex5 event"}
            or self.prog.startswith("claudex5 preferences")
        ):
            self.exit(2, "claudex5: invalid_launch_arguments (see --help)\n")
        super().error(message)


def _parser() -> _CommandParser:
    parser = _CommandParser(prog="claudex5", description="Inspect a Claudex5 run graph")
    subparsers = parser.add_subparsers(dest="command", required=True)

    dashboard = subparsers.add_parser("dashboard", help="show the active graph")
    target = dashboard.add_mutually_exclusive_group()
    target.add_argument("--session-id")
    target.add_argument("--all", action="store_true", help="show retained sessions across all projects")
    target.add_argument("--select", action="store_true")
    dashboard.add_argument("--once", action="store_true")
    dashboard.add_argument("--web", action="store_true")
    dashboard.add_argument("--host", default="127.0.0.1")
    dashboard.add_argument("--port", type=int, default=8765)
    dashboard.add_argument("--no-open", action="store_true")
    dashboard.add_argument("--ascii", action="store_true")
    dashboard.add_argument("--use-global-preference", action="store_true")

    status = subparsers.add_parser("status", help="print snapshot status")
    status.add_argument("--session-id")
    status.add_argument("--json", action="store_true")

    sessions = subparsers.add_parser("sessions", help="list retained sessions")
    sessions.add_argument("--all", action="store_true", help="show retained sessions across all projects")

    event = subparsers.add_parser("event", help="record an allowlisted lifecycle event")
    event.add_argument("--session-id", help="existing session ID, or omit for a new session.started ID")
    event.add_argument("--type", required=True, choices=(
        "session.started", "session.ended", "node.created", "node.started",
        "node.finished", "task.created", "task.updated", "edge.created", "checkpoint",
    ))
    event.add_argument("--node-id")
    event.add_argument("--kind")
    event.add_argument("--label", help="only standard quality-gate labels are recorded")
    event.add_argument("--state")
    event.add_argument("--role")
    event.add_argument("--parent-id")
    event.add_argument("--parent-edge-kind")
    event.add_argument("--dependency", action="append", default=[])
    event.add_argument("--target")
    event.add_argument("--edge-kind")
    event.add_argument("--cwd")

    codex_run = subparsers.add_parser("codex-run", help="run a fixed Codex role with lifecycle events")
    codex_run.add_argument("--session-id")
    codex_run.add_argument("--role", required=True, metavar="ROLE", help="registered roles: " + ", ".join(ROLE_POLICIES))
    codex_run.add_argument("--label", help="accepted for compatibility; recorded nodes use the role name")
    codex_run.add_argument("--sandbox", choices=SANDBOXES)
    codex_run.add_argument("--prompt-file", type=Path)
    codex_run.add_argument("--parent-id")
    codex_run.add_argument("--dependency", action="append", default=[])

    gate_run = subparsers.add_parser("gate-run", help="run one deterministic quality gate")
    gate_run.add_argument("--session-id")
    gate_run.add_argument("--group-id")
    gate_run.add_argument("--node-id")
    gate_run.add_argument("--name", required=True, help="standard gate name; custom names are omitted from state")
    gate_run.add_argument("--dependency", action="append", default=[])
    gate_run.add_argument("child", nargs=argparse.REMAINDER)

    files = subparsers.add_parser("file", help="request human approval for one workspace file operation")
    files.add_argument("operation", choices=("move", "rename", "delete", "overwrite"))
    files.add_argument("source", help="workspace-relative source file")
    files.add_argument("destination", nargs="?", help="workspace-relative destination")
    files.add_argument("--session-id", required=True, help="logical session to show for approval")

    clean = subparsers.add_parser("clean", help="remove old private run state")
    clean.add_argument("--all", action="store_true")
    clean.add_argument("--days", type=float, default=7)
    display_preferences.add_arguments(subparsers.add_parser("preferences", help="manage terminal glyph preferences"))
    return parser


def _snapshot(store: StateStore, session_id: str | None) -> dict | None:
    return store.load(session_id) if session_id is not None else store.latest()


def _select_session(
    rows: Sequence[Mapping[str, object]], input_stream: TextIO, output_stream: TextIO
) -> SessionSelection | None:
    """Prompt once per attempt; selection data remains restricted to catalog fields."""
    if not rows:
        output_stream.write("No retained Claudex5 sessions.\n")
        return None
    output_stream.write("Select a Claudex5 session:\n\n")
    for index, row in enumerate(rows, start=1):
        title = row.get("title") or row.get("session_id") or "unknown"
        output_stream.write(f"  {index}  {title} · {row.get('status') or 'unknown'}\n")
        output_stream.write(f"     {row.get('cwd') or 'unknown'}\n")
    output_stream.write("\n  A  All sessions in this project\n  Q  Quit\n\n")
    while True:
        output_stream.write("Choice [1]: ")
        output_stream.flush()
        choice = input_stream.readline()
        if choice == "":
            return None
        choice = choice.strip()
        if not choice:
            return SessionSelection.one(str(rows[0]["session_id"]))
        if choice.upper() == "A":
            return SessionSelection.all()
        if choice.upper() == "Q":
            return None
        try:
            index = int(choice)
        except ValueError:
            index = 0
        if 1 <= index <= len(rows):
            return SessionSelection.one(str(rows[index - 1]["session_id"]))
        output_stream.write("Invalid selection. Enter a number, A, or Q.\n")


def _resolve_dashboard_selection(
    store: StateStore,
    arguments: argparse.Namespace,
    *,
    isatty: bool | None = None,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
) -> SessionSelection | None:
    """Resolve exactly once, so later lifecycle events cannot change the viewed target."""
    if arguments.session_id is not None:
        return SessionSelection.one(arguments.session_id)
    if arguments.all:
        return SessionSelection.all()
    input_stream = input_stream or sys.stdin
    output_stream = output_stream or sys.stdout
    interactive = input_stream.isatty() if isatty is None else isatty
    if arguments.once and not arguments.select:
        interactive = False
    snapshots = store.snapshots()
    rows = catalog(snapshots)
    if arguments.select:
        if not interactive:
            raise ValueError("--select requires an interactive terminal")
        return _select_session(rows, input_stream, output_stream)
    running = [row for row in rows if row.get("status") == "running"]
    if len(running) == 1:
        return SessionSelection.one(str(running[0]["session_id"]))
    if not running and len(rows) == 1:
        return SessionSelection.one(str(rows[0]["session_id"]))
    if not rows:
        return None
    if not interactive:
        raise ValueError("ambiguous dashboard selection; use --session-id or --all")
    return _select_session(rows, input_stream, output_stream)


def _selected_snapshot(bundle: Mapping[str, object]) -> Mapping[str, object] | None:
    projects = bundle.get("projects", [])
    if not isinstance(projects, list):
        return None
    for project in projects:
        if not isinstance(project, Mapping):
            continue
        for key in ("running", "completed"):
            snapshots = project.get(key, [])
            if isinstance(snapshots, list) and snapshots:
                snapshot = snapshots[0]
                if isinstance(snapshot, Mapping):
                    return snapshot
    return None


def _render_dashboard_bundle(
    bundle: Mapping[str, object], selection: SessionSelection, columns: int, ascii_only: bool
) -> str:
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    if selection.mode == "all":
        return render_all_sessions(bundle, columns, now, unicode=not ascii_only)
    return render_snapshot(
        _selected_snapshot(bundle), columns=columns, color=sys.stdout.isatty(),
        unicode=not ascii_only, now=now,
    )


def _session_id(store: StateStore, requested: str | None) -> str:
    if requested is not None:
        return requested
    session_id = f"manual-{uuid4().hex}"
    store.append(session_id, "session.started", f"session:{session_id}", {}, source="explicit")
    return session_id


def _payload(arguments: argparse.Namespace) -> dict[str, object]:
    payload: dict[str, object] = {}
    for key in ("kind", "label", "state", "role", "parent_id", "parent_edge_kind", "target", "cwd"):
        value = getattr(arguments, key, None)
        if value is not None:
            payload[key] = value
    if arguments.dependency:
        payload["dependencies"] = arguments.dependency
    if arguments.edge_kind:
        payload["kind"] = arguments.edge_kind
    return payload


def _run_child(
    command: list[str], *, env: Mapping[str, str], cwd: Path | None = None, prompt: str | None = None,
) -> tuple[int, bool]:
    process = subprocess.Popen(
        command,
        env=env,
        cwd=cwd,
        stdin=subprocess.PIPE if prompt is not None else None,
        text=True,
        start_new_session=True,
    )
    interrupted = False
    forwarded_signal: int | None = None
    previous: dict[int, object] = {}

    def forward(signum: int, _frame: object) -> None:
        nonlocal interrupted, forwarded_signal
        interrupted = True
        forwarded_signal = signum
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            pass

    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, forward)
    try:
        process.communicate(prompt)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    returncode = process.returncode if process.returncode is not None else 1
    if returncode < 0:
        returncode = 128 + abs(returncode)
        interrupted = True
    elif forwarded_signal is not None:
        returncode = 128 + forwarded_signal
    return returncode, interrupted


def _finish_state(returncode: int, interrupted: bool) -> str:
    if interrupted:
        return "interrupted"
    return "passed" if returncode == 0 else "failed"


def _record_finished_safely(
    store: StateStore,
    session_id: str,
    node_id: str,
    payload: dict[str, object],
    returncode: int,
    interrupted: bool,
    *,
    source: str,
    started: bool = True,
    close_session: bool = False,
) -> None:
    """Keep optional telemetry from replacing the wrapped command's result."""
    state = _finish_state(returncode, interrupted)
    if started:
        try:
            store.append(session_id, "node.finished", node_id, {**payload, "state": state}, source=source)
        except Exception:
            print("WARNING: Claudex5 could not record the final graph event.", file=sys.stderr)
    if close_session:
        try:
            store.append(session_id, "session.ended", f"session:{session_id}", {"state": state}, source=source)
        except Exception:
            print("WARNING: Claudex5 could not close the graph session.", file=sys.stderr)


def _codex_run(arguments: argparse.Namespace, store: StateStore) -> int:
    selection = select_role(arguments.role, arguments.sandbox)
    plan = prepare_native_launch(selection, Path.cwd())
    if plan.disposition != "allow":
        raise RolePolicyError(plan.reason, "Controlled native launch is unavailable.")
    model, effort, kind = selection.model, selection.effort, selection.kind
    if arguments.prompt_file is not None:
        if not sys.stdin.isatty():
            piped = sys.stdin.read()
            if piped:
                raise ValueError("use either --prompt-file or standard input, not both")
        prompt = arguments.prompt_file.read_text(encoding="utf-8")
    else:
        if sys.stdin.isatty():
            raise ValueError("codex-run requires --prompt-file or prompt data on standard input")
        prompt = sys.stdin.read()
    if not prompt:
        raise ValueError("Codex prompt must not be empty")
    session_id = _session_id(store, arguments.session_id)
    node_id = f"codex:{uuid4().hex}"
    payload = {
        "kind": kind,
        "role": arguments.role,
        "model": model,
        "effort": effort,
        "parent_id": arguments.parent_id or f"session:{session_id}",
        "dependencies": arguments.dependency,
    }
    returncode = 1
    interrupted = False
    started = False
    try:
        store.append(session_id, "node.started", node_id, payload, source="codex-wrapper")
        started = True
        codex = shutil.which("codex")
        if not codex:
            raise RuntimeError("Codex CLI is not available")
        command = [
            codex, "exec", "--ephemeral", "--model", model,
            "-c", f'model_reasoning_effort="{effort}"',
            "--sandbox", selection.sandbox, "-",
        ]
        returncode, interrupted = _run_child(
            command, env=native_codex_environment(), cwd=plan.cwd, prompt=prompt,
        )
        return returncode
    finally:
        _record_finished_safely(
            store, session_id, node_id, payload, returncode, interrupted,
            source="codex-wrapper", started=started, close_session=arguments.session_id is None,
        )


def _gate_run(arguments: argparse.Namespace, store: StateStore) -> int:
    child = list(arguments.child)
    if child and child[0] == "--":
        child.pop(0)
    if not child:
        raise ValueError("gate-run requires a child command after --")
    session_id = _session_id(store, arguments.session_id)
    node_id = arguments.node_id or f"gate:{uuid4().hex}"
    group_id = arguments.group_id or f"session:{session_id}"
    payload = {
        "kind": "quality_gate",
        "label": arguments.name,
        "parent_id": group_id,
        "parent_edge_kind": "gates",
        "dependencies": arguments.dependency,
    }
    returncode = 1
    interrupted = False
    started = False
    try:
        store.append(session_id, "node.started", node_id, payload, source="gate-wrapper")
        started = True
        with gate_environment() as environment:
            returncode, interrupted = _run_child(child, env=environment)
        return returncode
    finally:
        _record_finished_safely(
            store, session_id, node_id, payload, returncode, interrupted,
            source="gate-wrapper", started=started, close_session=arguments.session_id is None,
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = list(sys.argv[1:] if argv is None else argv)
    parser.redact_arguments = bool(args and args[0] in {"codex-run", "gate-run", "file", "event", "preferences"})
    arguments = parser.parse_args(args)
    if arguments.command == "file":
        from scripts.file_command import run_file_command

        return run_file_command(arguments)
    if arguments.command == "preferences":
        try:
            display_preferences.run(arguments)
            return 0
        except (OSError, ValueError):
            parser.exit(2, "claudex5: preferences_unavailable\n")
    try:
        store = StateStore()
        if arguments.command == "event":
            starts_session = arguments.type == "session.started"
            payload = _payload(arguments)
            if arguments.cwd is not None and canonical_cwd(arguments.cwd) != store.cwd:
                raise ValueError("event directory must match the current project")
            if not starts_session and (arguments.session_id is None or arguments.node_id is None):
                raise ValueError("recording this event requires --session-id and --node-id")
            generated = arguments.session_id is None
            session_id = f"manual-{uuid4().hex}" if generated else arguments.session_id
            node_id = arguments.node_id
            if starts_session and (generated or node_id is None):
                node_id = f"session:{session_id}"
            store.append(
                session_id,
                arguments.type,
                node_id,
                payload,
                source="explicit",
            )
            if generated:
                print(session_id)
            return 0
        if arguments.command == "status":
            snapshot = _snapshot(store, arguments.session_id)
            if arguments.json:
                print(json.dumps(snapshot, ensure_ascii=False, sort_keys=True))
            else:
                print("no run" if snapshot is None else f"{snapshot['session_id']}: {snapshot['status']}")
            return 0
        if arguments.command == "sessions":
            snapshots = store.snapshots(all_projects=arguments.all)
            if arguments.all:
                rows = catalog(snapshots)
            else:
                groups = group_snapshots(snapshots, completed_limit=1)
                retained = [
                    snapshot
                    for group in groups
                    for key in ("running", "completed")
                    for snapshot in group[key]
                ]
                rows = catalog(retained)
            from datetime import datetime, timezone

            sys.stdout.write(render_session_catalog(rows, datetime.now(timezone.utc), unicode=not getattr(arguments, "ascii", False)))
            return 0
        if arguments.command == "dashboard":
            if not arguments.web and not arguments.ascii:
                try:
                    arguments.ascii = display_preferences.read_glyphs(shared=arguments.use_global_preference) == "ascii"
                except (OSError, ValueError):
                    parser.exit(2, "claudex5: preferences_unavailable\n")
            selection = _resolve_dashboard_selection(store, arguments)
            if arguments.web:
                if selection is None:
                    return 0
                if selection.session_id and store.load(selection.session_id) is None:
                    raise LookupError("selected session is unavailable")
                from scripts.live_graph.web import serve_dashboard

                return serve_dashboard(
                    store, selection, arguments.host, arguments.port, not arguments.no_open,
                    all_projects=arguments.all,
                )
            if selection is None:
                rendered = render_snapshot(
                    None,
                    columns=shutil.get_terminal_size((120, 24)).columns,
                    color=sys.stdout.isatty(),
                    unicode=not arguments.ascii,
                )
                sys.stdout.write(rendered)
                return 0
            previous = None
            last_valid_bundle: dict[str, object] | None = None
            degraded = False
            while True:
                try:
                    bundle = build_bundle(store, selection, completed_limit=1, all_projects=arguments.all)
                    last_valid_bundle = bundle
                    degraded = False
                except (OSError, TimeoutError, ValueError):
                    if last_valid_bundle is None:
                        raise
                    bundle = last_valid_bundle
                    degraded = True
                rendered = _render_dashboard_bundle(
                    bundle, selection, shutil.get_terminal_size((120, 24)).columns, arguments.ascii
                )
                if degraded:
                    rendered = "STATE READ DEGRADED\n" + rendered
                if arguments.once:
                    sys.stdout.write(rendered)
                    return 0
                if rendered != previous:
                    sys.stdout.write("\033[2J\033[H" + rendered)
                    sys.stdout.flush()
                    previous = rendered
                time.sleep(1)
        if arguments.command == "codex-run":
            return _codex_run(arguments, store)
        if arguments.command == "gate-run":
            return _gate_run(arguments, store)
        if arguments.command == "clean":
            removed = store.clear_all() if arguments.all else store.cleanup(arguments.days)
            print(f"Removed {len(removed)} run{'s' if len(removed) != 1 else ''}.")
            return 0
    except KeyboardInterrupt:
        return 130
    except RolePolicyError as error:
        parser.exit(2, f"claudex5: {error.code}\n")
    except (LookupError, OSError, RuntimeError, TimeoutError, ValueError) as error:
        if arguments.command in {"codex-run", "gate-run"}:
            parser.exit(2, "claudex5: launch_failed\n")
        parser.error(str(error))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations


from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

from scripts.live_graph.store import StateStore
from scripts.live_graph.record import record_hook


class LiveGraphIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "state" / "runs"
        self.alpha = self.base / "alpha"
        self.beta = self.base / "beta"
        self.alpha.mkdir()
        self.beta.mkdir()

    def test_concurrent_duplicate_starts_bind_exactly_one_project(self) -> None:
        barrier = threading.Barrier(2)

        def start(project: Path) -> Path | None:
            store = StateStore(self.root, cwd=project, lock_timeout=2)
            barrier.wait(timeout=2)
            try:
                store.append("shared", "session.started", "session:shared", {"cwd": str(project)})
            except LookupError:
                return None
            return project

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(start, (self.alpha, self.beta)))
        self.assertEqual(sum(project is not None for project in results), 1)
        for project, result in zip((self.alpha, self.beta), results):
            store = StateStore(self.root, cwd=project)
            self.assertEqual(store.load("shared") is not None, result is not None)
            if result is None:
                with self.assertRaises(LookupError):
                    store.append("shared", "checkpoint", "session:shared", {})

    def test_hook_binding_rejects_wrong_cwd_and_unbound_session(self) -> None:
        alpha = StateStore(self.root, cwd=self.alpha)
        beta = StateStore(self.root, cwd=self.beta)

        def hook(store: StateStore, name: str, cwd: Path, **values: object) -> list[dict[str, object]]:
            return record_hook({"session_id": "shared", "hook_event_name": name, "cwd": str(cwd), **values}, store)

        self.assertEqual(hook(beta, "Stop", self.beta), [])
        self.assertEqual(hook(alpha, "SessionStart", self.beta), [])
        self.assertTrue(hook(alpha, "SessionStart", self.alpha, session_title="hidden-session-title"))
        self.assertEqual(hook(beta, "SessionStart", self.beta), [])
        self.assertEqual(hook(beta, "Stop", self.alpha), [])
        self.assertEqual(hook(beta, "Stop", self.beta), [])
        self.assertEqual(record_hook({"session_id": "shared", "hook_event_name": "Stop"}, alpha), [])
        self.assertTrue(hook(alpha, "TaskCreated", self.alpha, task_id="1", task_subject="hidden-task-subject", task_description="hidden-task-description"))
        self.assertTrue(hook(alpha, "SubagentStart", self.alpha, agent_id="abcdeffed", agent_type="hidden-agent-role"))
        self.assertEqual(len(alpha.snapshots()), 1)
        self.assertEqual(beta.snapshots(), [])
        self.assertEqual(len(beta.snapshots(all_projects=True)), 1)
        encoded = b"".join(path.read_bytes() for path in self.root.rglob("*") if path.is_file())
        self.assertNotIn(b"hidden-", encoded)

    def test_legacy_snapshot_is_aggregate_only_and_cannot_be_adopted(self) -> None:
        store = StateStore(self.root, cwd=self.alpha)
        store.append("legacy", "session.started", "session:legacy", {})
        (self.root / "legacy" / "project.json").unlink()
        snapshot_path = self.root / "legacy" / "snapshot.json"
        snapshot = json.loads(snapshot_path.read_text())
        snapshot["title"] = "historical local description"
        snapshot_path.write_text(json.dumps(snapshot))
        self.assertIsNone(store.load("legacy"))
        self.assertEqual(store.snapshots(), [])
        self.assertEqual(store.snapshots(all_projects=True)[0]["title"], "historical local description")
        with self.assertRaises(LookupError):
            store.append("legacy", "session.started", "session:legacy", {})

    def test_replacement_directory_cannot_read_replay_write_or_clean_old_project(self) -> None:
        original = StateStore(self.root, cwd=self.alpha)
        original.append("shared", "session.started", "session:shared", {})
        original.append("shared", "session.ended", "session:shared", {"state": "passed"})
        self.alpha.rename(self.base / "original")
        self.alpha.mkdir()
        new_location = StateStore(self.root, cwd=self.base / "original")
        replacement = StateStore(self.root, cwd=self.alpha)
        with self.assertRaises(LookupError):
            original.load("shared")
        self.assertIsNone(new_location.load("shared"))
        self.assertIsNone(replacement.load("shared"))
        with self.assertRaises(LookupError):
            replacement.append("shared", "session.started", "session:shared", {})

        run = self.root / "shared"
        cache = run / "snapshot.json"
        cache.unlink()
        old = time.time() - 10 * 86400
        os.utime(run / "events.jsonl", (old, old))
        self.assertIsNone(replacement.load("shared"))
        self.assertFalse(cache.exists())
        self.assertEqual(replacement.cleanup(), [])
        self.assertEqual(replacement.snapshots(all_projects=True)[0]["status"], "passed")
        self.assertFalse(cache.exists())

    def test_unknown_hook_node_ids_are_opaque_and_stable(self) -> None:
        store = StateStore(self.root, cwd=self.alpha)
        fields = {"session_id": "shared", "cwd": str(self.alpha)}
        record_hook({**fields, "hook_event_name": "SessionStart"}, store)
        agent = "customer-secret-identifier"
        start = record_hook({**fields, "hook_event_name": "SubagentStart", "agent_id": agent}, store)
        stop = record_hook({**fields, "hook_event_name": "SubagentStop", "agent_id": agent}, store)
        self.assertEqual(start[0]["node_id"], stop[0]["node_id"])
        self.assertNotIn(agent, str(start[0]["node_id"]))
        self.assertNotIn(agent, (self.root / "shared" / "events.jsonl").read_text())

    def test_project_scoping_applies_to_canonical_aliases(self) -> None:
        alias = self.base / "alias"
        alias.symlink_to(self.alpha, target_is_directory=True)
        store = StateStore(self.root, cwd=alias)
        store.append("shared", "session.started", "session:shared", {"cwd": str(alias)})
        self.assertIsNotNone(StateStore(self.root, cwd=self.alpha).load("shared"))

    def test_aggregate_reads_leave_missing_state_root_untouched(self) -> None:
        store = StateStore(self.root, cwd=self.alpha)
        self.assertEqual(store.snapshots(all_projects=True), [])
        self.assertFalse(self.root.exists())

    def test_credentials_and_unrecognized_structural_values_never_reach_state(self) -> None:
        store = StateStore(self.root, cwd=self.alpha)
        store.append("shared", "session.started", "session:shared", {})
        store.append("shared", "node.started", "task:example", {"kind": "task"})
        credential = "ghp_" + "a" * 25
        event_log = self.root / "shared" / "events.jsonl"
        baseline = event_log.read_bytes()
        with self.assertRaises(ValueError):
            store.append("shared", "node.finished", "task:example", {"kind": "private-value", "state": "passed"})
        with self.assertRaises(ValueError):
            store.append("shared", "node.started", "task:example", {"dependencies": [f"task:{credential}"]})
        with self.assertRaises(ValueError):
            store.append(credential, "session.started", f"session:{credential}", {})
        self.assertEqual(event_log.read_bytes(), baseline)
        self.assertFalse((self.root / credential).exists())

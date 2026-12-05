import contextlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.live_graph.store import StateStore


class StatePathTests(unittest.TestCase):
    def test_empty_state_home_uses_home_and_relative_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "project"
            home = root / "home"
            project.mkdir()
            home.mkdir()
            with contextlib.chdir(project), patch.dict(os.environ, {"HOME": str(home), "XDG_STATE_HOME": ""}):
                store = StateStore()
                store.append("run-1", "session.started", "session:run-1", {})
                self.assertTrue(store.root.is_relative_to(home / ".local/state"))
                with patch.dict(os.environ, {"XDG_STATE_HOME": "local-state"}):
                    with self.assertRaises(ValueError):
                        StateStore()
                self.assertEqual(list(project.iterdir()), [])

    def test_cleanup_rejects_nonfinite_retention(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            store = StateStore(root / "runs", cwd=root)
            store.append("ended", "session.started", "session:ended", {})
            store.append("ended", "session.ended", "session:ended", {"state": "passed"})
            for age in (float("nan"), float("inf"), float("-inf")):
                with self.subTest(age=age), self.assertRaises(ValueError):
                    store.cleanup(age)
            self.assertIsNotNone(store.load("ended"))

import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import live_graph_cli as cli


class DisplayPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.state = self.root / "state"
        self.a = self.root / "one"
        self.b = self.root / "two"
        self.a.mkdir()
        self.b.mkdir()
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state)}))

    def invoke(self, project, *args):
        with contextlib.chdir(project), contextlib.redirect_stdout(io.StringIO()) as out:
            status = cli.main(args)
            self.assertEqual(status, 0)
            return out.getvalue().strip()

    def test_project_and_shared_values_are_separate(self):
        self.invoke(self.a, "preferences", "set", "ascii")
        self.assertEqual(self.invoke(self.a, "preferences", "show"), "ascii")
        self.assertEqual(self.invoke(self.b, "preferences", "show"), "unset")
        self.invoke(self.b, "preferences", "--global", "set", "unicode")
        self.assertEqual(self.invoke(self.a, "preferences", "--global", "show"), "unicode")
        self.assertEqual(self.invoke(self.b, "preferences", "show"), "unset")
        self.invoke(self.a, "preferences", "clear")
        self.assertEqual(self.invoke(self.a, "preferences", "show"), "unset")
        self.assertEqual(self.invoke(self.b, "preferences", "--global", "show"), "unicode")

    def test_terminal_dashboard_reads_only_selected_preference(self):
        self.invoke(self.a, "preferences", "--global", "set", "ascii")
        with patch.object(cli, "render_snapshot", return_value="dashboard") as render:
            self.invoke(self.b, "dashboard", "--once")
            self.assertTrue(render.call_args.kwargs["unicode"])
            self.invoke(self.b, "dashboard", "--once", "--use-global-preference")
            self.assertFalse(render.call_args.kwargs["unicode"])
            self.invoke(self.b, "preferences", "set", "ascii")
            self.invoke(self.b, "dashboard", "--once")
            self.assertFalse(render.call_args.kwargs["unicode"])

    def test_only_enum_values_persist_privately_and_diagnostics_are_fixed(self):
        secret = "synthetic-private-free-text"
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            self.invoke(self.a, "preferences", "set", secret)
        self.assertNotIn(secret, err.getvalue())
        self.invoke(self.a, "preferences", "set", "ascii")
        files = [p for p in self.state.rglob("*") if p.is_file()]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), b"ascii\n")
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(files[0].parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(str(self.a), str(files[0].relative_to(self.state)))
        target = self.root / "outside"
        target.write_text("preserve")
        files[0].unlink()
        files[0].symlink_to(target)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.invoke(self.a, "preferences", "show")
        self.assertEqual(target.read_text(), "preserve")

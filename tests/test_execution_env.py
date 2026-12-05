import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.execution_env import gate_environment, native_codex_environment


class ExecutionEnvironmentTests(unittest.TestCase):
    def test_gate_can_find_tools_and_uses_a_private_disposable_home(self):
        with tempfile.TemporaryDirectory() as fixture:
            fixture_path = Path(fixture)
            executable = fixture_path / "test-gate"
            executable.write_text(
                '#!/bin/sh\n'
                'printf "%s\\n" "$HOME" "$TMPDIR" "${CODEX_HOME-unset}" '
                '"${OPENAI_API_KEY-unset}" "${PRIVATE_VARIABLE-unset}" '
                '"${XDG_CONFIG_HOME-unset}" "${BASH_ENV-unset}"\n',
                encoding="utf-8",
            )
            executable.chmod(0o755)
            parent_home = fixture_path / "parent-home"
            parent_home.mkdir()
            with patch.dict(
                os.environ,
                {
                    "HOME": str(parent_home),
                    "PATH": fixture,
                    "TMPDIR": fixture,
                    "CODEX_HOME": str(parent_home / ".codex"),
                    "OPENAI_API_KEY": "synthetic-openai-secret",
                    "PRIVATE_VARIABLE": "synthetic-unknown-secret",
                    "XDG_CONFIG_HOME": str(parent_home / ".config"),
                    "BASH_ENV": str(parent_home / "bash-hook"),
                },
                clear=True,
            ):
                with gate_environment() as environment:
                    self.assertEqual(environment.get("RUSTUP_AUTO_INSTALL"), "0")
                    home = Path(environment["HOME"])
                    self.assertNotEqual(home, parent_home)
                    self.assertNotEqual(home, fixture_path)
                    self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
                    self.assertEqual(list(home.iterdir()), [])
                    completed = subprocess.run(
                        ["test-gate"],
                        env=environment,
                        capture_output=True,
                        check=True,
                        text=True,
                    )
                    self.assertEqual(
                        completed.stdout.splitlines(),
                        [str(home), str(home), "unset", "unset", "unset", "unset", "unset"],
                    )
                    (home / "scratch").touch()
                self.assertFalse(home.exists())

    def test_cleanup_failure_preserves_child_result_and_hides_paths(self):
        def completed_gate() -> int:
            with gate_environment():
                return 9

        with patch("scripts.execution_env.TemporaryDirectory") as directory:
            directory.return_value.name = "/synthetic-home"
            directory.return_value.cleanup.side_effect = OSError("private-fixture-path")
            with patch("sys.stderr") as stderr:
                self.assertEqual(completed_gate(), 9)
            stderr.write.assert_any_call("WARNING: gate_home_cleanup_failed")
            self.assertNotIn("private-fixture-path", str(stderr.write.call_args_list))

    def test_gate_fails_closed_with_a_generic_setup_error(self):
        with patch(
            "scripts.execution_env.TemporaryDirectory",
            side_effect=OSError("synthetic-secret"),
        ):
            with self.assertRaisesRegex(RuntimeError, "^Could not create a private gate home$"):
                with gate_environment():
                    self.fail("gate environment was yielded without an isolated home")

    def test_native_parent_gets_only_shell_basics_and_auth_location(self):
        with patch.dict(
            os.environ,
            {
                "HOME": "/fixture/home",
                "CODEX_HOME": "/fixture/native-codex",
                "PATH": "/fixture/bin",
                "LANG": "C.UTF-8",
                "LC_CTYPE": "C",
                "OPENAI_API_KEY": "synthetic-openai-secret",
                "CODEX_API_KEY": "synthetic-codex-secret",
                "CODEX_OTHER": "synthetic-codex-metadata",
                "PRIVATE_VARIABLE": "synthetic-unknown-secret",
                "BASH_ENV": "/fixture/hook",
            },
            clear=True,
        ):
            native = native_codex_environment()
        self.assertEqual(
            native,
            {
                "HOME": "/fixture/home",
                "CODEX_HOME": "/fixture/native-codex",
                "PATH": "/fixture/bin",
                "LANG": "C.UTF-8",
                "LC_CTYPE": "C",
            },
        )
        self.assertNotIn("synthetic-", json.dumps(native))

    def test_native_parent_leaves_default_auth_lookup_available(self):
        with patch.dict(os.environ, {"HOME": "/fixture/home"}, clear=True):
            native = native_codex_environment()
        self.assertEqual(native, {"HOME": "/fixture/home", "PATH": os.defpath})


if __name__ == "__main__":
    unittest.main()

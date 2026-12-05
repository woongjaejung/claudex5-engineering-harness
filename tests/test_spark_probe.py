import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.spark_probe import ProbeState, probe_spark


PROBE_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "spark_probe.py"


class SparkProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.fixture = Path(self.temporary_directory.name)
        self.fake_codex = self.fixture / "codex"
        self.user_home = self.fixture / "native-home"
        self.user_home.mkdir()
        self.codex_home = self.fixture / "native-codex"
        self.codex_home.mkdir()
        (self.fixture / "python3").symlink_to(sys.executable)
        self.test_env = {
            "HOME": str(self.user_home),
            "PATH": f"{self.fixture}{os.pathsep}{os.defpath}",
            "OPENAI_API_KEY": "synthetic-openai-secret",
            "CODEX_API_KEY": "synthetic-codex-secret",
            "PRIVATE_VARIABLE": "synthetic-unknown-secret",
        }
        self.fake_codex.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env python3
                import json
                import os
                from pathlib import Path
                import sys
                import time

                if sys.argv[1:] != ["app-server"]:
                    raise SystemExit(64)

                for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "PRIVATE_VARIABLE"):
                    if key in os.environ:
                        print(os.environ[key], file=sys.stderr, flush=True)
                        raise SystemExit(65)

                home = Path(os.environ["HOME"])
                codex_home = Path(os.environ.get("CODEX_HOME", home / ".codex"))
                scenario = (codex_home / "test-sign-in-scenario").read_text().strip()
                if scenario == "timeout":
                    time.sleep(10)
                    raise SystemExit(0)

                initialize = json.loads(sys.stdin.readline())
                if scenario == "malformed":
                    print("not-json", flush=True)
                    raise SystemExit(0)
                print(json.dumps({"id": initialize["id"], "result": {}}), flush=True)
                json.loads(sys.stdin.readline())

                while True:
                    request = json.loads(sys.stdin.readline())
                    if scenario == "error":
                        (home / "test-denial-observed").touch()
                        print(json.dumps({"id": request["id"], "error": {"code": -1, "message": "synthetic-json-secret"}}), flush=True)
                        print("synthetic-stderr-secret", file=sys.stderr, flush=True)
                        break
                    cursor = request.get("params", {}).get("cursor")
                    if scenario == "paginated" and cursor is None:
                        data = [{"id": "gpt-5.6-sol", "model": "gpt-5.6-sol"}]
                        next_cursor = "page-2"
                    elif scenario in {"available", "paginated"}:
                        data = [{"id": "gpt-5.3-codex-spark", "model": "gpt-5.3-codex-spark"}]
                        next_cursor = None
                    else:
                        data = [{"id": "gpt-5.6-sol", "model": "gpt-5.6-sol"}]
                        next_cursor = None
                    print(json.dumps({"id": request["id"], "result": {"data": data, "nextCursor": next_cursor}}), flush=True)
                    if next_cursor is None:
                        break
                """
            ),
            encoding="utf-8",
        )
        self.fake_codex.chmod(0o755)

    def probe(self, scenario: str, timeout: float = 2.0) -> ProbeState:
        (self.codex_home / "test-sign-in-scenario").write_text(scenario, encoding="utf-8")
        with patch.dict(os.environ, {**self.test_env, "CODEX_HOME": str(self.codex_home)}, clear=True):
            return probe_spark(str(self.fake_codex), timeout).state

    def run_script(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(PROBE_SCRIPT), "--codex-bin", str(self.fake_codex)],
            cwd=self.fixture,
            env=self.test_env,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_direct_script_can_use_native_default_home(self):
        default_codex_home = self.user_home / ".codex"
        default_codex_home.mkdir()
        (default_codex_home / "test-sign-in-scenario").write_text("available", encoding="utf-8")
        completed = self.run_script()
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout, "available\n")
        self.assertEqual(completed.stderr, "")

    def test_direct_script_hides_native_error_details(self):
        default_codex_home = self.user_home / ".codex"
        default_codex_home.mkdir()
        (default_codex_home / "test-sign-in-scenario").write_text("error", encoding="utf-8")
        completed = self.run_script()
        self.assertEqual(completed.returncode, 2)
        self.assertTrue((self.user_home / "test-denial-observed").is_file())
        self.assertEqual(completed.stdout, "unknown\n")
        self.assertEqual(completed.stderr, "")

    def test_available_model_is_detected(self):
        self.assertEqual(self.probe("available"), ProbeState.AVAILABLE)

    def test_completed_catalog_without_spark_is_unavailable(self):
        self.assertEqual(self.probe("unavailable"), ProbeState.UNAVAILABLE)

    def test_paginated_catalog_is_followed(self):
        self.assertEqual(self.probe("paginated"), ProbeState.AVAILABLE)

    def test_malformed_protocol_is_unknown(self):
        self.assertEqual(self.probe("malformed"), ProbeState.UNKNOWN)

    def test_app_server_error_is_unknown(self):
        self.assertEqual(self.probe("error"), ProbeState.UNKNOWN)

    def test_timeout_is_unknown(self):
        self.assertEqual(self.probe("timeout", timeout=0.1), ProbeState.UNKNOWN)


if __name__ == "__main__":
    unittest.main()

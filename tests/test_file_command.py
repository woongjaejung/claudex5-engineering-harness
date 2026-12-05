"""End-to-end operator commands using synthetic files and a mocked native dialogue."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import errno
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import file_command
from scripts.file_approval import ApprovalDetails, ApprovalError, ApprovalGate, MacApproval
from scripts.live_graph_cli import main


class FileCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.dialog = self.enterContext(patch.object(file_command, "MacApproval", autospec=True)).return_value
        self.dialog.confirm.return_value = None
        self.enterContext(patch.object(Path, "cwd", return_value=self.root))
        self.src = self.root / "private-source.txt"
        self.dst = self.root / "private-target.txt"
        self.src.write_bytes(b"private sample bytes")

    def invoke(self, *args: str) -> tuple[int, str]:
        console = io.StringIO()
        with redirect_stdout(console), redirect_stderr(console):
            status = main(["file", "--session-id", "fixture-01", *args])
        output = console.getvalue()
        self.assertNotIn("private-", output)
        self.assertNotIn("private sample bytes", output)
        return status, output

    def test_workspace_selection_precedes_any_resource_inspection(self) -> None:
        self.dialog.select_workspace.side_effect = ApprovalError("approval_scope_mismatch")
        with patch.object(file_command, "prepare_operation") as prepare:
            status, output = self.invoke("delete", self.src.name)
        self.assertNotEqual(status, 0)
        self.assertIn("approval_scope_mismatch", output)
        prepare.assert_not_called()
        self.dialog.confirm.assert_not_called()
        self.assertTrue(self.src.is_file())

    def test_cancel_leaves_both_files_and_returns_stable_reason(self) -> None:
        self.dst.write_bytes(b"original")
        self.dialog.confirm.side_effect = ApprovalError("approval_denied")
        status, output = self.invoke("overwrite", self.src.name, self.dst.name)
        self.assertNotEqual(status, 0)
        self.assertIn("approval_denied", output)
        self.assertEqual(self.src.read_bytes(), b"private sample bytes")
        self.assertEqual(self.dst.read_bytes(), b"original")

    def test_all_four_operations_via_cli_after_confirmation(self) -> None:
        (self.root / "nested").mkdir()
        for operation, source, destination in (
            ("rename", self.src.name, "renamed.txt"),
            ("move", "renamed.txt", "nested/moved.txt"),
            ("overwrite", "nested/moved.txt", self.dst.name),
            ("delete", self.dst.name, None),
        ):
            with self.subTest(operation=operation):
                if operation == "overwrite":
                    self.dst.write_bytes(b"prior contents")
                args = [operation, source]
                if destination:
                    args.append(destination)
                status, output = self.invoke(*args)
                self.assertEqual(status, 0, output)
                self.assertIn("file_operation_completed", output)
                binding = self.dialog.confirm.call_args.args[0]
                self.assertIsInstance(binding, ApprovalDetails)
                self.assertEqual(binding.operation, operation)
                self.assertEqual(binding.session, "fixture-01")
                self.assertEqual(binding.workspace, self.root)
                self.assertEqual(binding.source, source)
                self.assertEqual(binding.destination, destination or "")
                if destination:
                    self.assertEqual((self.root / destination).read_bytes(), b"private sample bytes")
                self.assertEqual((self.root / source).exists(), operation == "overwrite")
        self.assertEqual(self.dialog.select_workspace.call_count, 4)
        self.assertEqual(self.dialog.confirm.call_count, 4)

    def test_operand_count_is_rejected_before_picker(self) -> None:
        for args in [("delete", self.src.name, self.dst.name), ("overwrite", self.src.name)]:
            status, output = self.invoke(*args)
            self.assertEqual(status, 2)
            self.assertIn("invalid_file_arguments", output)
        self.dialog.select_workspace.assert_not_called()

    def test_version_change_during_dialog_prevents_delete(self) -> None:
        def change_source(*_args: object, **_kwargs: object) -> None:
            self.src.write_bytes(b"changed")

        self.dialog.confirm.side_effect = change_source
        status, output = self.invoke("delete", self.src.name)
        self.assertEqual(status, 2)
        self.assertIn("resource_changed", output)
        self.assertEqual(self.src.read_bytes(), b"changed")

    def test_exclusive_rename_known_failure_is_not_uncertain(self) -> None:
        import ctypes

        def collision(*_args: object) -> int:
            ctypes.set_errno(errno.EEXIST)
            return -1

        with patch("scripts.approved_files._native_no_replace", return_value=collision):
            status, output = self.invoke("rename", self.src.name, self.dst.name)
        self.assertEqual(status, 2)
        self.assertIn("destination_exists", output)
        self.assertTrue(self.src.exists())

    def test_post_mutation_sync_error_reports_unknown_without_retry(self) -> None:
        with patch("scripts.approved_files.os.fsync", side_effect=OSError("private-path")) as sync:
            status, output = self.invoke("delete", self.src.name)
        self.assertEqual(status, 3)
        self.assertIn("outcome_uncertain", output)
        self.assertNotIn("file_operation_completed", output)
        sync.assert_called_once()
        self.dialog.confirm.assert_called_once()
        self.assertFalse(self.src.exists())

    def test_unavailable_service_never_retries(self) -> None:
        self.dialog.confirm.side_effect = ApprovalError("approval_unavailable")
        status, output = self.invoke("delete", self.src.name)
        self.assertNotEqual(status, 0)
        self.assertIn("approval_unavailable", output)
        self.dialog.confirm.assert_called_once()
        self.assertTrue(self.src.is_file())

    def test_native_protocol_selects_root_and_confirms_exact_overwrite(self) -> None:
        self.dst.write_bytes(b"old target")
        transport = Mock(side_effect=[
            subprocess.CompletedProcess([], 0, stdout=f"SELECTED\n{self.root}/\n".encode(), stderr=b""),
            subprocess.CompletedProcess([], 0, stdout=b"APPROVED\n", stderr=b""),
        ])
        service = MacApproval(run=transport, platform="darwin")
        with patch.object(file_command, "MacApproval", return_value=service):
            status, output = self.invoke("overwrite", self.src.name, self.dst.name)
        self.assertEqual(status, 0, output)
        self.assertEqual(transport.call_count, 2)
        pages = transport.call_args.kwargs["input"].decode()
        for field in (self.src.name, self.dst.name, "fixture-01", "source sha256", "destination sha256"):
            self.assertIn(field, pages)
        self.assertNotIn("private sample bytes", pages)
        self.assertEqual(self.src.read_bytes(), self.dst.read_bytes())

    def test_grant_expiring_during_overwrite_staging_preserves_target(self) -> None:
        self.dst.write_bytes(b"old target")
        now = [0.0]
        gate = ApprovalGate(self.dialog, ttl=5.0, clock=lambda: now[0])

        def expire_during_sync(_fd: int) -> None:
            now[0] = 5.0

        with patch.object(file_command, "ApprovalGate", return_value=gate), patch(
            "scripts.approved_files.os.fsync", side_effect=expire_during_sync
        ):
            status, output = self.invoke("overwrite", self.src.name, self.dst.name)
        self.assertEqual(status, 2)
        self.assertIn("approval_expired", output)
        self.assertEqual(self.dst.read_bytes(), b"old target")
        self.assertEqual(set(self.root.iterdir()), {self.src, self.dst})

    def test_backend_failure_stays_private_and_reports_mutation_boundary(self) -> None:
        with patch.object(file_command, "prepare_operation", side_effect=AttributeError("private-backend")):
            status, output = self.invoke("delete", self.src.name)
        self.assertEqual(status, 2)
        self.assertIn("file_operation_unavailable", output)
        self.assertTrue(self.src.exists())
        with patch("scripts.approved_files.os.fsync", side_effect=AttributeError("private-backend")):
            status, output = self.invoke("delete", self.src.name)
        self.assertEqual(status, 3)
        self.assertIn("outcome_uncertain", output)
        self.assertFalse(self.src.exists())

    def test_operator_launcher_uses_isolated_python_for_detection_and_dispatch(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        shim = self.root / "test-python"
        log = self.root / "calls"
        shim.write_text('#!/bin/sh\nprintf "%s %s\\n" "$1" "$2" >> "$TEST_LOG"\n')
        shim.chmod(0o700)
        result = subprocess.run(
            [str(repo / "bin/claudex5"), "file", "--help"],
            cwd=self.root, env={"PATH": os.defpath, "HOME": str(self.root),
                                "CLAUDEX5_PYTHON": str(shim), "TEST_LOG": str(log)},
            text=True, capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.read_text().splitlines(), ["-I -S", "-I -S"])

    def test_cli_refuses_noninteractive_override_without_native_prompt(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [str(repo / "bin/claudex5"), "file", "delete", self.src.name,
             "--session-id", "fixture-01", "--yes"],
            cwd=self.root, env={"HOME": str(self.root), "PATH": os.defpath,
                                "CLAUDEX5_PYTHON": sys.executable, "PYTHONDONTWRITEBYTECODE": "1"},
            input="yes\n", text=True, capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(self.src.name, result.stderr)
        self.assertTrue(self.src.is_file())


if __name__ == "__main__":
    unittest.main()

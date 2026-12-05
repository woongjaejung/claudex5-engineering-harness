from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from scripts.file_approval import ApprovalDetails, ApprovalError, ApprovalGate, MacApproval


def details(root: Path) -> ApprovalDetails:
    return ApprovalDetails("overwrite", root, "session-1", "a.txt", "b.txt",
                           (("Source SHA256", "a" * 64),))


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class GrantTests(unittest.TestCase):
    def setUp(self) -> None:
        self.details = details(Path("/synthetic"))
        self.clock = Clock()
        self.service = Mock()
        self.service.confirm.return_value = None
        self.gate = ApprovalGate(self.service, ttl=10.0, clock=self.clock)

    def test_same_details_consume_once_and_forged_id_is_rejected(self) -> None:
        with self.assertRaisesRegex(ApprovalError, "^approval_not_granted$"):
            self.gate.consume("invented", self.details)
        grant = self.gate.request(self.details)
        self.gate.consume(grant, self.details)
        with self.assertRaisesRegex(ApprovalError, "^approval_consumed$"):
            self.gate.consume(grant, self.details)
        self.assertNotEqual(grant, self.gate.request(self.details))

    def test_every_field_is_bound_and_a_mismatch_invalidates_the_grant(self) -> None:
        for changed in (
            replace(self.details, operation="move"),
            replace(self.details, workspace=Path("/other")),
            replace(self.details, session="abc"),
            replace(self.details, source="elsewhere.txt"),
            replace(self.details, destination="elsewhere.txt"),
            replace(self.details, versions=(("Source SHA256", "b" * 64),)),
        ):
            grant = self.gate.request(self.details)
            with self.assertRaisesRegex(ApprovalError, "^approval_mismatch$"):
                self.gate.consume(grant, changed)
            with self.assertRaisesRegex(ApprovalError, "^approval_not_granted$"):
                self.gate.consume(grant, self.details)

    def test_mutable_resource_versions_are_not_accepted(self) -> None:
        # Even an untyped caller must not be able to mutate the approved binding.
        with self.assertRaisesRegex(ApprovalError, "^approval_display_invalid$"):
            replace(self.details, versions=Mock(spec=list))

    def test_deadline_includes_confirmation_and_applies_at_exact_boundary(self) -> None:
        grant = self.gate.request(self.details)
        self.clock.now += 10.0
        with self.assertRaisesRegex(ApprovalError, "^approval_expired$"):
            self.gate.consume(grant, self.details)

        def approve_too_late(*_args: object, **_kwargs: object) -> None:
            self.clock.now += 10.0

        self.service.confirm.side_effect = approve_too_late
        with self.assertRaisesRegex(ApprovalError, "^approval_expired$"):
            self.gate.request(self.details)

    def test_denial_and_unexpected_service_failure_never_approve(self) -> None:
        for error, reason in (
            (ApprovalError("approval_denied"), "approval_denied"),
            (ApprovalError("approval_unavailable"), "approval_unavailable"),
            (RuntimeError("synthetic-sensitive"), "approval_uncertain"),
        ):
            self.service.confirm.side_effect = error
            with self.assertRaisesRegex(ApprovalError, f"^{reason}$") as result:
                self.gate.request(self.details)
            self.assertEqual(result.exception.code, reason)

        self.service.confirm.side_effect = None
        self.service.confirm.return_value = True
        with self.assertRaisesRegex(ApprovalError, "^approval_uncertain$"):
            self.gate.request(self.details)

    def test_pending_cannot_be_consumed_and_concurrent_consumption_has_one_winner(self) -> None:
        entered = Event()
        released = Event()

        def pause(*_args: object, **_kwargs: object) -> None:
            entered.set()
            if not released.wait(3):
                raise RuntimeError("test stalled")

        def consume(grant: str) -> str:
            try:
                self.gate.consume(grant, self.details)
            except ApprovalError as exc:
                return exc.code
            return "ok"

        self.service.confirm.side_effect = pause
        with patch("scripts.file_approval.uuid4") as uuid, ThreadPoolExecutor(4) as workers:
            uuid.return_value.hex = "predictable-only-in-test"
            pending = workers.submit(self.gate.request, self.details)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(consume("predictable-only-in-test"), "approval_not_granted")
            finally:
                released.set()
            grant = pending.result(timeout=3)
            results = list(workers.map(consume, (grant,) * 12))
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(results.count("approval_consumed"), 11)


class MacApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.transport = Mock()
        self.clock = Clock()
        self.service = MacApproval(run=self.transport, platform="darwin", clock=self.clock)

    def outcome(self, output: bytes, *, error: bytes = b"", status: int = 0) -> CompletedProcess[bytes]:
        return CompletedProcess(["synthetic"], status, stdout=output, stderr=error)

    def select(self) -> None:
        self.transport.return_value = self.outcome(b"SELECTED\n" + str(self.root).encode() + b"/\n")
        self.service.select_workspace(self.root)

    def test_will_not_open_confirmation_until_correct_workspace_selected(self) -> None:
        with self.assertRaisesRegex(ApprovalError, "^approval_scope_mismatch$"):
            self.service.confirm(details(self.root), deadline=110)
        self.transport.assert_not_called()
        different = self.root / "different"
        different.mkdir()
        self.transport.return_value = self.outcome(b"SELECTED\n" + str(different).encode() + b"/\n")
        with self.assertRaisesRegex(ApprovalError, "^approval_scope_mismatch$"):
            self.service.select_workspace(self.root)
        self.select()
        self.transport.reset_mock()
        with self.assertRaisesRegex(ApprovalError, "^approval_scope_mismatch$"):
            self.service.confirm(details(different), deadline=110)
        self.transport.assert_not_called()

    def test_exact_confirmation_uses_fixed_command_cancel_default_and_no_parent_environment(self) -> None:
        self.select()
        self.transport.return_value = self.outcome(b"APPROVED\n")
        candidate = replace(details(self.root), source='"quote" 한글 + source.txt')
        self.service.confirm(candidate, deadline=110)
        args, kwargs = self.transport.call_args
        self.assertEqual(args[0][:2], ["/usr/bin/osascript", "-e"])
        self.assertEqual(len(args[0]), 3)
        self.assertNotIn(candidate.source, args[0][2])
        self.assertIn('default button "Cancel"', args[0][2])
        self.assertIn('cancel button "Cancel"', args[0][2])
        self.assertEqual(kwargs["timeout"], 10)
        self.assertEqual(kwargs["cwd"], "/")
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs["env"], {"PATH": "/usr/bin:/bin"})
        data = kwargs["input"].decode("utf-8")
        self.assertIn("keeps the source", data)
        self.assertIn("replaces the destination", data)
        self.assertIn(r'\"quote\" \ud55c\uae00 + source.txt', data)
        self.assertIn("Source SHA256:", data)
        self.assertIn("session-1", data)
        pages = data.split("\f")
        ref = pages[0].splitlines()[0]
        self.assertRegex(ref, r"^Review [0-9a-f]{12}$")
        self.assertTrue(all(page.startswith(ref + "\n") for page in pages))
        self.assertIn("한글", pages[-1])
        self.assertIn("b.txt", pages[-1])
        self.assertTrue(all(len(line) <= 48 for page in data.split("\f") for line in page.splitlines()))

    def test_copy_move_rename_and_permanent_delete_include_distinct_semantics(self) -> None:
        self.select()
        self.transport.return_value = self.outcome(b"APPROVED\n")
        for operation, expected in (
            ("move", "Moves the file to an absent destination."),
            ("rename", "Renames the file to an absent destination."),
            ("delete", "Permanently deletes one regular file."),
        ):
            candidate = replace(details(self.root), operation=operation,
                                destination="" if operation == "delete" else "b.txt")
            self.service.confirm(candidate, deadline=110)
            payload = self.transport.call_args.kwargs["input"].decode("ascii")
            self.assertIn(f"Operation: {operation}", payload)
            self.assertIn(expected, payload)
            self.assertIn("(none)" if operation == "delete" else '"b.txt"', payload)

    def test_failed_repeat_selection_clears_previous_scope(self) -> None:
        self.select()
        self.transport.return_value = self.outcome(b"CANCELLED\n")
        with self.assertRaisesRegex(ApprovalError, "^approval_denied$"):
            self.service.select_workspace(self.root)
        self.transport.reset_mock()
        with self.assertRaisesRegex(ApprovalError, "^approval_scope_mismatch$"):
            self.service.confirm(details(self.root), deadline=110)
        self.transport.assert_not_called()

    def test_controls_oversized_fields_and_ambiguous_version_names_never_open_ui(self) -> None:
        self.select()
        self.transport.reset_mock()
        for candidate in (
            replace(details(self.root), source="bad\u202efile"),
            replace(details(self.root), source="bad\nfile"),
            replace(details(self.root), destination="x" * 513),
            replace(details(self.root), versions=(("source\nfile", "1"),)),
            replace(details(self.root), versions=(("Source ", "1"),)),
            replace(details(self.root), versions=(("Field", "1"), ("field", "2"))),
            replace(details(self.root), operation="unknown"),
        ):
            with self.assertRaisesRegex(ApprovalError, "^approval_display_invalid$"):
                self.service.confirm(candidate, deadline=110)
        self.transport.assert_not_called()

    def test_cancel_errors_malformed_output_and_timeouts_fail_closed(self) -> None:
        for output, reason in (
            (b"CANCELLED\n", "approval_denied"),
            (b"NONLOCAL\n", "approval_nonlocal_workspace"),
            (b"APPROVED\n", "approval_uncertain"),
            (b"SELECTED\n\xff\n", "approval_uncertain"),
        ):
            self.transport.return_value = self.outcome(output)
            with self.assertRaisesRegex(ApprovalError, f"^{reason}$"):
                self.service.select_workspace(self.root)
        self.select()
        for output, status, error, reason in (
            (b"CANCELLED\n", 0, b"", "approval_denied"),
            (b"APPROVED\nEXTRA\n", 0, b"", "approval_uncertain"),
            (b" APPROVED\n", 0, b"", "approval_uncertain"),
            (b"APPROVED\n", 1, b"", "approval_unavailable"),
            (b"APPROVED\n", 0, b"synthetic-sensitive", "approval_uncertain"),
        ):
            self.transport.return_value = self.outcome(output, status=status, error=error)
            with self.assertRaisesRegex(ApprovalError, f"^{reason}$"):
                self.service.confirm(details(self.root), deadline=110)
        self.transport.side_effect = TimeoutExpired("synthetic", 10)
        with self.assertRaisesRegex(ApprovalError, "^approval_expired$"):
            self.service.confirm(details(self.root), deadline=110)

    def test_late_result_and_unavailable_transport_fail_closed(self) -> None:
        self.select()

        def late(*_args: object, **_kwargs: object) -> CompletedProcess[bytes]:
            self.clock.now = 110.0
            return self.outcome(b"APPROVED\n")

        self.transport.side_effect = late
        with self.assertRaisesRegex(ApprovalError, "^approval_expired$"):
            self.service.confirm(details(self.root), deadline=110)
        self.transport.side_effect = FileNotFoundError("synthetic-sensitive")
        with self.assertRaisesRegex(ApprovalError, "^approval_unavailable$"):
            self.service.select_workspace(self.root)
        self.transport.reset_mock(side_effect=True)
        non_mac = MacApproval(run=self.transport, platform="linux")
        with self.assertRaisesRegex(ApprovalError, "^approval_unavailable$"):
            non_mac.select_workspace(self.root)
        self.transport.assert_not_called()


if __name__ == "__main__":
    unittest.main()

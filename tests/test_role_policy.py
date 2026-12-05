import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from scripts.role_policy import (
    ROLE_POLICIES,
    SANDBOXES,
    RolePolicyError,
    prepare_native_launch,
    select_role,
)


READ_ROLES = {
    "harness_sol_research",
    "harness_sol_plan_review",
    "harness_sol_review",
    "harness_sol_adversarial_review",
}
WRITE_CAPABLE_ROLES = {
    "harness_luna_implementation",
    "harness_spark_ui_iteration",
}


class RolePolicyTests(unittest.TestCase):
    def test_fixed_roles_default_to_read_only(self) -> None:
        self.assertEqual(set(ROLE_POLICIES), READ_ROLES | WRITE_CAPABLE_ROLES)
        for name in ROLE_POLICIES:
            with self.subTest(name=name):
                selection = select_role(name)
                self.assertEqual(selection.role, name)
                self.assertEqual(selection.disposition, "allow")
                self.assertEqual(selection.sandbox, "read-only")

    def test_fixed_routing_metadata(self) -> None:
        plan = select_role("harness_sol_plan_review")
        self.assertEqual((plan.model, plan.effort, plan.kind), ("gpt-5.6-sol", "high", "review"))
        luna = select_role("harness_luna_implementation")
        self.assertEqual((luna.model, luna.effort, luna.kind), ("gpt-5.6-luna", "max", "codex_agent"))
        spark = select_role("harness_spark_ui_iteration")
        self.assertEqual(spark.model, "gpt-5.3-codex-spark")

    def test_unknown_role_and_mode_are_denied(self) -> None:
        with self.assertRaises(RolePolicyError) as unknown:
            select_role("unknown")
        self.assertEqual(unknown.exception.code, "role_unknown")
        with self.assertRaises(RolePolicyError) as invalid:
            select_role("harness_sol_review", "unknown")
        self.assertEqual(invalid.exception.code, "sandbox_invalid")

    def test_roles_cannot_exceed_write_ceiling(self) -> None:
        self.assertEqual(SANDBOXES, ("read-only", "workspace-write", "danger-full-access"))
        for name in READ_ROLES:
            with self.subTest(name=name), self.assertRaises(RolePolicyError) as denied:
                select_role(name, "workspace-write")
            self.assertEqual(denied.exception.code, "sandbox_above_ceiling")
        for name in ROLE_POLICIES:
            with self.subTest(name=name), self.assertRaises(RolePolicyError) as denied:
                select_role(name, "danger-full-access")
            self.assertEqual(denied.exception.code, "sandbox_above_ceiling")

    def test_write_within_ceiling_is_ask_not_allow(self) -> None:
        for name in WRITE_CAPABLE_ROLES:
            with self.subTest(name=name):
                selection = select_role(name, "workspace-write")
                self.assertEqual(selection.disposition, "ask")
                self.assertEqual(selection.sandbox, "workspace-write")

    def test_parent_ceiling_can_only_narrow(self) -> None:
        luna = "harness_luna_implementation"
        with self.assertRaises(RolePolicyError) as denied:
            select_role(luna, "workspace-write", parent_sandbox="read-only")
        self.assertEqual(denied.exception.code, "sandbox_above_ceiling")
        self.assertEqual(
            select_role(luna, "workspace-write", parent_sandbox="workspace-write").disposition, "ask"
        )
        with self.assertRaises(RolePolicyError) as denied:
            select_role("harness_sol_review", "workspace-write", parent_sandbox="danger-full-access")
        self.assertEqual(denied.exception.code, "sandbox_above_ceiling")
        with self.assertRaises(RolePolicyError) as invalid:
            select_role(luna, parent_sandbox="unknown")
        self.assertEqual(invalid.exception.code, "sandbox_invalid")


class NativeLaunchTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name).resolve() / "workspace"
        self.workspace.mkdir()

    def test_review_plan_uses_exact_canonical_workspace_and_denies_unproved_launch(self) -> None:
        alias = self.workspace.with_name("alias")
        alias.symlink_to(self.workspace, target_is_directory=True)
        plan = prepare_native_launch(select_role("harness_sol_review"), alias)
        self.assertEqual(plan.cwd, self.workspace)
        self.assertEqual(plan.read_roots, (self.workspace,))
        self.assertEqual(plan.write_roots, ())
        self.assertEqual(plan.disposition, "deny")
        self.assertEqual(plan.reason, "native_policy_unverified")

    def test_write_plan_is_bounded_to_cwd_but_requires_confirmation(self) -> None:
        plan = prepare_native_launch(
            select_role("harness_luna_implementation", "workspace-write"), self.workspace
        )
        self.assertEqual(plan.cwd, self.workspace)
        self.assertEqual(plan.read_roots, (self.workspace,))
        self.assertEqual(plan.write_roots, (self.workspace,))
        self.assertEqual(plan.disposition, "ask")
        self.assertEqual(plan.reason, "workspace_write_confirmation_required")

    def test_missing_or_non_directory_workspace_is_denied(self) -> None:
        not_a_directory = self.workspace / "file"
        not_a_directory.touch()
        for workspace in (self.workspace / "missing", not_a_directory):
            with self.subTest(workspace=workspace), self.assertRaises(RolePolicyError) as invalid:
                prepare_native_launch(select_role("harness_sol_review"), workspace)
            self.assertEqual(invalid.exception.code, "workspace_invalid")

    def test_forged_selection_cannot_represent_a_launchable_policy(self) -> None:
        approved = select_role("harness_luna_implementation", "workspace-write")
        with self.assertRaises(RolePolicyError) as invalid:
            prepare_native_launch(replace(approved, disposition="allow"), self.workspace)
        self.assertEqual(invalid.exception.code, "role_selection_invalid")


if __name__ == "__main__":
    unittest.main()

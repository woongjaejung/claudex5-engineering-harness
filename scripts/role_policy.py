"""Role ceilings and fail-closed launch decisions for controlled Codex runs.

A role's permission ceiling is not an operating-system permission grant.
Phase 1 cannot prove that Codex applies the requested policy together with
the host's existing restrictions, so none of these decisions launches it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Mapping


Sandbox = Literal["read-only", "workspace-write", "danger-full-access"]
BoundedSandbox = Literal["read-only", "workspace-write"]
SANDBOXES: tuple[Sandbox, ...] = ("read-only", "workspace-write", "danger-full-access")
_SANDBOX_LEVEL = {mode: level for level, mode in enumerate(SANDBOXES)}


class RolePolicyError(ValueError):
    """A denied request with a stable code and safe human-readable text."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RolePolicy:
    model: str
    effort: str
    kind: Literal["codex_agent", "review"]
    ceiling: BoundedSandbox = "read-only"


ROLE_POLICIES: Mapping[str, RolePolicy] = MappingProxyType({
    "harness_sol_research": RolePolicy("gpt-5.6-sol", "high", "codex_agent"),
    "harness_sol_plan_review": RolePolicy("gpt-5.6-sol", "high", "review"),
    "harness_luna_implementation": RolePolicy(
        "gpt-5.6-luna", "max", "codex_agent", "workspace-write"
    ),
    "harness_sol_review": RolePolicy("gpt-5.6-sol", "high", "review"),
    "harness_sol_adversarial_review": RolePolicy("gpt-5.6-sol", "high", "review"),
    "harness_spark_ui_iteration": RolePolicy(
        "gpt-5.3-codex-spark", "high", "codex_agent", "workspace-write"
    ),
})


@dataclass(frozen=True)
class RoleSelection:
    role: str
    model: str
    effort: str
    kind: Literal["codex_agent", "review"]
    sandbox: BoundedSandbox
    disposition: Literal["allow", "ask"]


def _validate_mode(value: str) -> Sandbox:
    for mode in SANDBOXES:
        if value == mode:
            return mode
    raise RolePolicyError("sandbox_invalid", "Unrecognized Codex sandbox mode.")


def select_role(
    role: str, sandbox: str | None = None, *, parent_sandbox: str | None = None
) -> RoleSelection:
    """Evaluate the role request without launching or granting permissions.

    Defaults to a read-only request. An explicit write request within both
    ceilings is ASK, never a confirmation. Parent bounds can only tighten a
    role's ceiling; they do not stand in for verification of the host policy.
    """
    policy = ROLE_POLICIES.get(role)
    if policy is None:
        raise RolePolicyError("role_unknown", "Unregistered controlled Codex role.")
    requested = _validate_mode(sandbox) if sandbox is not None else "read-only"
    ceiling = _SANDBOX_LEVEL[policy.ceiling]
    if parent_sandbox is not None:
        ceiling = min(ceiling, _SANDBOX_LEVEL[_validate_mode(parent_sandbox)])
    if requested == "danger-full-access" or _SANDBOX_LEVEL[requested] > ceiling:
        raise RolePolicyError(
            "sandbox_above_ceiling", "Requested sandbox exceeds the controlled role's permissions."
        )
    return RoleSelection(
        role, policy.model, policy.effort, policy.kind, requested,
        "ask" if requested == "workspace-write" else "allow",
    )


@dataclass(frozen=True)
class NativeLaunchPlan:
    """Required workspace bounds, not executable options or actual grants.

    These roots describe project data only. A future verified launcher must
    also bound the minimum operating-system/runtime paths needed to run.
    """

    role: RoleSelection
    cwd: Path
    read_roots: tuple[Path, ...]
    write_roots: tuple[Path, ...]
    disposition: Literal["deny", "ask"]
    reason: Literal["native_policy_unverified", "workspace_write_confirmation_required"]


def prepare_native_launch(selection: RoleSelection, cwd: Path) -> NativeLaunchPlan:
    """Resolve the effective workspace, then fail closed without running Codex."""
    if selection != select_role(selection.role, selection.sandbox):
        raise RolePolicyError("role_selection_invalid", "Invalid controlled Codex role selection.")
    try:
        workspace = cwd.resolve(strict=True)
        is_workspace = workspace != workspace.parent and workspace.is_dir()
    except (OSError, RuntimeError, ValueError):
        is_workspace = False
    if not is_workspace:
        raise RolePolicyError("workspace_invalid", "Controlled Codex requires a workspace directory.")
    if selection.disposition == "ask":
        return NativeLaunchPlan(
            selection, workspace, (workspace,), (workspace,),
            "ask", "workspace_write_confirmation_required",
        )
    return NativeLaunchPlan(
        selection, workspace, (workspace,), (), "deny", "native_policy_unverified"
    )

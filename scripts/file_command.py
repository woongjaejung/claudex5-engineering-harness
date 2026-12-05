"""Interactive operator entry point for one bounded file operation."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sys

from scripts.approved_files import FileOperationError, OperationDetails, prepare_operation
from scripts.file_approval import ApprovalDetails, ApprovalError, ApprovalGate, MacApproval
from scripts.live_graph.model import validate_identifier


def _binding(details: OperationDetails, session: str) -> ApprovalDetails:
    # Bind every directory and file identity, including an absent destination.
    encoded = json.dumps(asdict(details), sort_keys=True, separators=(",", ":")).encode("ascii")
    versions: list[tuple[str, str]] = []
    for label, resource in (("source", details.source), ("destination", details.destination)):
        if resource is not None and resource.file is not None:
            versions.append((f"{label} bytes", str(resource.file.size)))
            versions.append((f"{label} sha256", resource.file.sha256))
    versions.append(("resource binding", hashlib.sha256(encoded).hexdigest()))
    return ApprovalDetails(
        operation=details.operation, workspace=Path(details.workspace), session=session,
        source=details.source.path, destination=details.destination.path if details.destination else "",
        versions=tuple(versions),
    )


def run_file_command(args: argparse.Namespace) -> int:
    started = False
    try:
        if (args.operation == "delete") != (args.destination is None):
            print("claudex5: invalid_file_arguments", file=sys.stderr)
            return 2
        session = validate_identifier(args.session_id, name="session")
        root = Path.cwd().resolve(strict=True)
        # Pin the caller's workspace across the independent native folder selection.
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            identity = os.fstat(fd)
            service = MacApproval()
            service.select_workspace(root)
            with prepare_operation(root, args.operation, args.source, args.destination) as prepared:
                if prepared.details.workspace_identity != (identity.st_dev, identity.st_ino):
                    raise ApprovalError("approval_scope_mismatch")
                details = _binding(prepared.details, session)
                gate = ApprovalGate(service)
                grant = gate.request(details)

                # A lost process/console after this marker requires manual inspection.
                # Flush before revalidation so a slow console cannot widen the gap
                # between the final identity check and the filesystem call.
                print("file_operation_final_check", file=sys.stderr, flush=True)

                def authorize() -> None:
                    nonlocal started
                    gate.consume(grant, details)
                    started = True

                prepared.execute(authorize)
        finally:
            os.close(fd)
        print("file_operation_completed", flush=True)
        return 0
    except (ApprovalError, FileOperationError) as error:
        code = error.code
    except KeyboardInterrupt:
        code = "outcome_uncertain" if started else "file_operation_interrupted"
    except Exception:
        # Native backend and display failures can contain sensitive paths.
        code = "outcome_uncertain" if started else "file_operation_unavailable"
    print(f"claudex5: {code}", file=sys.stderr)
    return 3 if code == "outcome_uncertain" else 2

# SPDX-License-Identifier: MIT
"""Compare canonical RecastRoom evidence from the HTTP API and real CLI."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from openjutsu.developer_client import (DEFAULT_DEVELOPER_BASE_URL, DeveloperClient,
                                        DeveloperClientError)


def _failure(code: str, message: str) -> int:
    print(json.dumps({"error": {"code": code, "message": message}}, sort_keys=True),
          file=sys.stderr)
    return 2


def _child_environment() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", "")} | (
        {"PYTHONPATH": os.environ["PYTHONPATH"]} if "PYTHONPATH" in os.environ else {}
    )


def main(argv: list[str] | None = None) -> int:
    """Verify and optionally save exact canonical evidence bytes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project_id")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--server",
                        default=os.environ.get("RECASTROOM_SERVER", DEFAULT_DEVELOPER_BASE_URL))
    args = parser.parse_args(argv)
    try:
        client = DeveloperClient(args.server, args.timeout)
        metadata = client.evidence(args.project_id)
        exported = client.evidence_export(args.project_id)
        command = [sys.executable, "-m", "openjutsu.cli", "evidence", args.project_id,
                   "--server", args.server, "--timeout", str(args.timeout)]
        cli = subprocess.run(command, capture_output=True, check=False,
                             env=_child_environment(), timeout=30)
    except (ValueError, DeveloperClientError, subprocess.SubprocessError) as error:
        details = error.as_dict() if isinstance(error, DeveloperClientError) else {
            "code": "EVIDENCE_EXPORT_FAILED", "message": "The local export failed."}
        print(json.dumps({"error": details}, sort_keys=True), file=sys.stderr)
        return 2
    if cli.returncode != 0:
        try:
            details = json.loads(cli.stderr.decode("utf-8"))["error"]
        except (UnicodeDecodeError, ValueError, KeyError):
            details = {"code": "CLI_EXPORT_FAILED",
                       "message": "The local developer CLI export failed."}
        print(json.dumps({"error": details}, sort_keys=True), file=sys.stderr)
        return 2
    digest = hashlib.sha256(exported).hexdigest()
    if cli.stdout != exported or metadata.get("canonical_sha256") != digest:
        return _failure("EVIDENCE_MISMATCH", "API metadata, API bytes, and CLI bytes disagree.")
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(exported)
    payload = {"project_id": args.project_id, "canonical_sha256": digest,
               "content_sha256": metadata.get("content_sha256"),
               "canonical_bytes": len(exported), "api_and_cli_match": True,
               "output": args.output.name if args.output is not None else None}
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

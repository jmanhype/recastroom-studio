# SPDX-License-Identifier: MIT
"""Append one operator review through the local RecastRoom HTTP API."""
from __future__ import annotations

import argparse
import json
import os
import sys

from openjutsu.developer_client import (DEFAULT_DEVELOPER_BASE_URL, DeveloperClient,
                                        DeveloperClientError)


def main(argv: list[str] | None = None) -> int:
    """Append one review and print the public review record."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("take_id")
    parser.add_argument("--verdict", required=True, choices=("keeper", "reject", "needs_review"))
    parser.add_argument("--note", required=True)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--server",
                        default=os.environ.get("RECASTROOM_SERVER", DEFAULT_DEVELOPER_BASE_URL))
    args = parser.parse_args(argv)
    try:
        review = DeveloperClient(args.server, args.timeout).review(
            args.take_id, args.verdict, args.note
        )
    except (ValueError, DeveloperClientError) as error:
        details = error.as_dict() if isinstance(error, DeveloperClientError) else {
            "code": "INVALID_SERVER", "message": str(error)}
        print(json.dumps({"error": details}, sort_keys=True), file=sys.stderr)
        return 2
    print(json.dumps(review, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

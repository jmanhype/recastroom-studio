# SPDX-License-Identifier: MIT
"""Read local RecastRoom health, queue, and durable developer events."""
from __future__ import annotations

import argparse
import json
import os
import sys

from openjutsu.developer_client import (DEFAULT_DEVELOPER_BASE_URL, DeveloperClient,
                                        DeveloperClientError)


def main(argv: list[str] | None = None) -> int:
    """Print one deterministic public status/events snapshot."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--server",
                        default=os.environ.get("RECASTROOM_SERVER", DEFAULT_DEVELOPER_BASE_URL))
    args = parser.parse_args(argv)
    try:
        client = DeveloperClient(args.server, args.timeout)
        payload = {"health": client.health(), "queue": client.queue(args.project_id),
                   "events": client.events(args.project_id, args.limit, args.offset)}
    except (ValueError, DeveloperClientError) as error:
        details = error.as_dict() if isinstance(error, DeveloperClientError) else {
            "code": "INVALID_SERVER", "message": str(error)}
        print(json.dumps({"error": details}, sort_keys=True), file=sys.stderr)
        return 2
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

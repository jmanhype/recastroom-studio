# SPDX-License-Identifier: MIT
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback
import uuid

import requests

from openjutsu import __version__
from openjutsu.comfy_legacy import ComfyLegacyRunner
from openjutsu.config import load_settings
from openjutsu.developer_client import (
    DEFAULT_DEVELOPER_BASE_URL,
    DeveloperClient,
    DeveloperClientError,
)
from openjutsu.pipeline import prepare_workflow
from openjutsu.scene import analyze_scene


def command_inspect(args: argparse.Namespace) -> int:
    report = analyze_scene(args.source, args.ffprobe)
    print(report.to_json(), end="")
    return 0 if report.recommended else 2


def command_words(args: argparse.Namespace) -> int:
    command = [
        args.whisper,
        str(args.source),
        "--model",
        args.model,
        "--task",
        "transcribe",
        "--word_timestamps",
        "True",
        "--output_format",
        "json",
        "--output_dir",
        str(args.output_dir),
        "--verbose",
        "False",
    ]
    subprocess.run(command, check=True)
    stem = Path(args.source).stem
    generated = args.output_dir / f"{stem}.json"
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        generated.replace(args.json)
        generated = args.json
    payload = json.loads(generated.read_text(encoding="utf-8"))
    print(json.dumps(payload, indent=2))
    return 0


def command_prepare(args: argparse.Namespace) -> int:
    settings = load_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    job_id = args.job_id or uuid.uuid4().hex[:12]
    job, workflow = prepare_workflow(
        settings,
        job_id=job_id,
        source=args.source,
        reference_1=args.reference_1,
        reference_2=args.reference_2,
        words_path=args.words,
        rights_attested=args.attest_rights,
        identity_description=args.identity,
        seed=args.seed,
    )
    output = Path(args.output) if args.output else Path(job.workflow_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(workflow, indent=2) + "\n", encoding="utf-8")
    print(output)
    print(job.to_json(), end="")
    return 0


def command_run(args: argparse.Namespace) -> int:
    settings = load_settings()
    workflow = json.loads(Path(args.workflow).read_text(encoding="utf-8"))
    runner = ComfyLegacyRunner(settings.comfy_url)
    stats = runner.system_stats()
    print("COMFY_READY", json.dumps(stats, sort_keys=True))
    result = runner.run(workflow)
    print("PROMPT_ID", result.prompt_id)
    print(json.dumps(result.outputs, indent=2))
    return 0


def _developer_client(args: argparse.Namespace) -> DeveloperClient:
    return DeveloperClient(args.server, args.timeout)


def _print_json(payload: object) -> None:
    print(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def command_status(args: argparse.Namespace) -> int:
    client = _developer_client(args)
    health = client.health()
    queue = client.queue(args.project_id) if args.project_id is not None else None
    if args.json:
        payload: dict[str, object] = {"health": health}
        if queue is not None:
            payload["queue"] = queue
        _print_json(payload)
    else:
        print(
            "SERVER",
            f"ok={health.get('ok', False)}",
            f"backend={health.get('backend', 'unknown')}",
            f"renderer_ready={health.get('renderer_ready', False)}",
        )
        if queue is not None:
            print("QUEUE", f"items={len(queue)}")
            for item in queue:
                print(
                    "ITEM",
                    f"attempt_id={item.get('attempt_id', '')}",
                    f"state={item.get('durable_state', item.get('state', 'unknown'))}",
                )
    return 0


def command_events(args: argparse.Namespace) -> int:
    events = _developer_client(args).events(args.project_id, args.limit, args.offset)
    if args.json:
        _print_json(events)
    else:
        print("EVENTS", f"project_id={args.project_id}", f"count={len(events)}")
        for event in events:
            print(
                "EVENT",
                f"attempt_id={event.get('attempt_id', '')}",
                f"sequence={event.get('sequence', '')}",
                f"kind={event.get('kind', '')}",
            )
    return 0


def command_review(args: argparse.Namespace) -> int:
    review = _developer_client(args).review(args.take_id, args.verdict, args.note)
    if args.json:
        _print_json(review)
    else:
        print(
            "REVIEW",
            f"id={review.get('id', '')}",
            f"take_id={review.get('take_id', '')}",
            f"verdict={review.get('verdict', '')}",
        )
    return 0


def command_evidence(args: argparse.Namespace) -> int:
    canonical = _developer_client(args).evidence_export(args.project_id)
    sys.stdout.buffer.write(canonical)
    sys.stdout.buffer.flush()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="RecastRoom Studio CLI")
    parser.add_argument("--version", action="version", version=__version__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect = subparsers.add_parser("inspect", help="probe and preflight a source clip")
    inspect.add_argument("source", type=Path)
    inspect.add_argument("--ffprobe", default="ffprobe")
    inspect.set_defaults(handler=command_inspect)

    words = subparsers.add_parser("words", help="transcribe word timings with local Whisper")
    words.add_argument("source", type=Path)
    words.add_argument("--model", default="base.en")
    words.add_argument("--whisper", default="whisper")
    words.add_argument("--output-dir", type=Path, default=Path("work/words"))
    words.add_argument("--json", type=Path)
    words.set_defaults(handler=command_words)

    prepare = subparsers.add_parser("prepare", help="build a parameterized H3 workflow")
    prepare.add_argument("--source", type=Path, required=True)
    prepare.add_argument("--reference-1", type=Path, required=True)
    prepare.add_argument("--reference-2", type=Path)
    prepare.add_argument("--words", type=Path)
    prepare.add_argument("--identity")
    prepare.add_argument("--seed", type=int, default=49)
    prepare.add_argument(
        "--attest-rights",
        action="store_true",
        required=True,
        help="confirm you own or have permission to modify the source and every reference likeness",
    )
    prepare.add_argument("--job-id")
    prepare.add_argument("--output", type=Path)
    prepare.set_defaults(handler=command_prepare)

    run = subparsers.add_parser("run", help="queue an API workflow to local ComfyUI")
    run.add_argument("workflow", type=Path)
    run.add_argument(
        "--attest-rights",
        action="store_true",
        required=True,
        help="confirm this workflow uses authorized source and reference media",
    )
    run.set_defaults(handler=command_run)

    developer_options = argparse.ArgumentParser(add_help=False)
    developer_options.add_argument(
        "--server",
        default=os.environ.get("RECASTROOM_SERVER", DEFAULT_DEVELOPER_BASE_URL),
        help="local RecastRoom base URL (default: http://127.0.0.1:8768)",
    )
    developer_options.add_argument("--timeout", type=float, default=10.0)
    developer_options.add_argument("--debug", action="store_true")

    status = subparsers.add_parser(
        "status", parents=[developer_options], help="report local server and queue health"
    )
    status.add_argument("--project-id")
    status.add_argument("--json", action="store_true")
    status.set_defaults(handler=command_status)

    events = subparsers.add_parser(
        "events", parents=[developer_options], help="print durable project events"
    )
    events.add_argument("project_id")
    events.add_argument("--limit", type=int, default=100)
    events.add_argument("--offset", type=int, default=0)
    events.add_argument("--json", action="store_true")
    events.set_defaults(handler=command_events)

    review = subparsers.add_parser(
        "review", parents=[developer_options], help="append a take review"
    )
    review.add_argument("take_id")
    review.add_argument("--verdict", required=True, choices=("keeper", "reject", "needs_review"))
    review.add_argument("--note", required=True)
    review.add_argument("--json", action="store_true")
    review.set_defaults(handler=command_review)

    evidence = subparsers.add_parser(
        "evidence", parents=[developer_options], help="print canonical project evidence JSON"
    )
    evidence.add_argument("project_id")
    evidence.set_defaults(handler=command_evidence)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except DeveloperClientError as error:
        if args.debug:
            traceback.print_exc()
        elif args.json:
            print(
                json.dumps(
                    {"error": error.as_dict()},
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
        else:
            print(f"ERROR {error.code}: {error.message}", file=sys.stderr)
        return 2
    except requests.RequestException as error:
        print(f"ComfyUI connection failed: {error}", file=sys.stderr)
        print(
            "Start ComfyUI and confirm RECASTROOM_COMFY_URL points to it before running a workflow.",
            file=sys.stderr,
        )
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

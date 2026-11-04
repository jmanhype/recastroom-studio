#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Submit one owner-authorized joint three-person H3 operation."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any

from openjutsu.joint_operation_service import JointOperationService
from openjutsu.joint_recast_graph import JOINT_RECAST_GRAPH_PATH, load_joint_recast_graph
from openjutsu.joint_sdk_runner import JointSdkRunner
from openjutsu.workspace_store import WorkspaceStore


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _probe(path: Path, ffprobe: str) -> dict[str, Any]:
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return json.loads(result.stdout)


def _api_key(api_key_file: Path | None) -> str:
    if api_key_file is not None:
        key = api_key_file.read_text(encoding="utf-8").strip()
        if key:
            return key
    secret_path = (
        Path.home()
        / "Library/Application Support/comfy-cli/secrets.json"
    )
    payload = json.loads(secret_path.read_text(encoding="utf-8"))
    token = payload["cloud_session"]["tokens"]["access_token"]
    if not isinstance(token, str) or not token.strip():
        raise RuntimeError("Comfy CLI OAuth token is unavailable")
    return token


def run(args: argparse.Namespace) -> dict[str, Any]:
    prepared = json.loads(args.prepared_status.read_text(encoding="utf-8"))
    store = WorkspaceStore(args.workspace)
    service = JointOperationService(store)
    operation = service.get(prepared["project_id"], prepared["operation_id"])
    expected = {
        "operation_fingerprint": operation.fingerprint,
        "graph_sha256": operation.graph_sha256,
        "effective_graph_sha256": operation.effective_graph_sha256,
        "captions": list(operation.captions),
        "target_count": len(operation.targets),
    }
    if any(prepared.get(key) != value for key, value in expected.items()):
        raise RuntimeError("prepared joint operation does not match durable state")
    if operation.seed != prepared["seed"]:
        raise RuntimeError("prepared joint seed does not match durable state")

    request_key = f"joint-10cu-{operation.fingerprint}"
    attempt, created = service.authorize(
        prepared["project_id"],
        operation.id,
        request_key,
        "sdk",
        consent=True,
    )
    attempts = service.attempts(prepared["project_id"], operation.id)
    if len(attempts) != 1 or attempts[0].id != attempt.id:
        raise RuntimeError("joint operation must have exactly one durable attempt")

    source = store.resolve_asset(operation.source_asset_id)
    scene_reference = store.resolve_asset(operation.scene_reference_asset_id)
    graph = load_joint_recast_graph(args.graph)
    endpoint = args.endpoint.rstrip("/")
    endpoint_fingerprint = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()
    preflight = {
        "schema_version": "recastroom.m2-joint-run.v1",
        "owner_cap": "10 CU; one submission; no automatic retry",
        "project_id": operation.project_id,
        "operation_id": operation.id,
        "operation_fingerprint": operation.fingerprint,
        "attempt_id": attempt.id,
        "attempt_created": created,
        "client_request_id": attempt.client_request_id,
        "backend_profile": operation.backend_profile,
        "endpoint_fingerprint": endpoint_fingerprint,
        "build_id": args.build_id,
        "release_id": args.release_id,
        "deployment_id": args.deployment_id,
        "graph_sha256": graph.sha256,
        "effective_graph_sha256": operation.effective_graph_sha256,
        "source_sha256": operation.source_sha256,
        "scene_reference_sha256": operation.scene_reference_sha256,
        "captions": list(operation.captions),
        "target_count": len(operation.targets),
        "seed": operation.seed,
        "submitted": False,
    }
    _write(args.output_dir / "preflight.json", preflight)

    api_key = _api_key(args.api_key_file)
    runner = JointSdkRunner(
        api_key=api_key,
        base_url=endpoint,
        asset_bridge="openjutsu-v1",
        deployment_path=args.deploy_spec,
    )
    client = runner.client()
    try:
        _plan, _files, workflow = runner.bind(
            graph.workflow,
            source.path,
            scene_reference.path,
            captions=operation.captions,
            seed=operation.seed,
            client=client,
        )
        submitted_at = time.time()
        job = client.submit(
            workflow,
            idempotency_key=attempt.client_request_id,
        )
        preflight.update(
            submitted=True,
            provider_job_id=job.id,
            submitted_unix=submitted_at,
        )
        _write(args.output_dir / "submission.json", preflight)
        job.wait(timeout=args.timeout_seconds)
        if job.status != "succeeded":
            raise RuntimeError(f"joint provider job ended with status {job.status}")
        outputs = job.get_outputs(graph.output_node_id)
        videos = [item for item in outputs if item.name.lower().endswith(".mp4")]
        if len(videos) != 1:
            raise RuntimeError(
                f"joint output node returned {len(videos)} MP4 outputs; expected one"
            )
        generated = args.output_dir / "joint-three-person.mp4"
        videos[0].to_file(generated)
        completed_at = time.time()
        generated_hash = _sha256(generated)
        output_record = store.stage_asset(
            operation.project_id,
            generated.name,
            io.BytesIO(generated.read_bytes()),
            role="joint_attempt_output",
            protected=True,
        )
        if output_record.sha256 != generated_hash:
            raise RuntimeError("protected joint output hash mismatch")
        output_probe = _probe(generated, args.ffprobe)
        video_stream = next(
            stream for stream in output_probe["streams"]
            if stream.get("codec_type") == "video"
        )
        durable_output = store.record_joint_attempt_output(
            project_id=operation.project_id,
            operation_id=operation.id,
            attempt_id=attempt.id,
            provider_job_id=job.id,
            output_asset_id=output_record.asset_id,
            output_sha256=output_record.sha256,
            frame_count=int(video_stream["nb_frames"]),
        )
        receipt = {
            **preflight,
            "job_status": job.status,
            "provider_job_id": job.id,
            "completed_unix": completed_at,
            "active_window_seconds": completed_at - submitted_at,
            "output": {
                "asset_id": output_record.asset_id,
                "sha256": output_record.sha256,
                "bytes": generated.stat().st_size,
                "filename": generated.name,
                "durable_output_id": durable_output.output_id,
                "frame_count": durable_output.frame_count,
            },
        }
        _write(args.output_dir / "run-receipt.json", receipt)
        _write(args.output_dir / "probe.json", output_probe)
        return receipt
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepared-status", required=True, type=Path)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--build-id", required=True)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--deployment-id", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--api-key-file", type=Path)
    parser.add_argument("--graph", type=Path, default=JOINT_RECAST_GRAPH_PATH)
    parser.add_argument(
        "--deploy-spec",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "deploy/comfy/comfy-build.yaml",
    )
    parser.add_argument("--timeout-seconds", type=float, default=1200)
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args()
    print(json.dumps(run(args), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()

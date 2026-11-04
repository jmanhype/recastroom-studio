# SPDX-License-Identifier: MIT
"""Strict local validation and byte binding for the pinned joint H3 graph."""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias

from .joint_recast_graph import (
    JOINT_RECAST_GRAPH_PATH,
    load_joint_recast_graph,
)

if TYPE_CHECKING:
    from comfy_sdk import Comfy, Workflow

WorkflowGraph: TypeAlias = dict[str, dict[str, Any]]
JointAssetFiles: TypeAlias = dict[str, tuple[bytes, str]]
JOINT_BRIDGE_ID = "openjutsu_assets"
JOINT_BRIDGE_TYPE = "OpenJutsuJointAssetPlan"


class JointAssetError(ValueError):
    """The graph or local joint input bytes are unsupported."""


@dataclass(frozen=True, slots=True)
class JointAssetPlan:
    """Path-free semantic facts and typed node IDs for one joint submission."""

    graph_sha256: str
    effective_graph_sha256: str
    source_node_id: str
    scene_reference_node_id: str
    caption_node_ids: tuple[str, str, str]
    seed_node_id: str
    output_node_id: str
    captions: tuple[str, ...]
    seed: int
    source_sha256: str
    scene_reference_sha256: str

    def validate_workflow(self, workflow: WorkflowGraph) -> None:
        """Fail closed if the in-memory graph is not the exact pinned joint graph."""
        graph = load_joint_recast_graph(JOINT_RECAST_GRAPH_PATH)
        if (
            workflow != graph.workflow
            or self.graph_sha256 != graph.sha256
            or self.source_node_id != graph.source_node_id
            or self.scene_reference_node_id != graph.scene_reference_node_id
            or self.caption_node_ids != graph.caption_node_ids
            or self.seed_node_id != graph.seed_node_id
            or self.output_node_id != graph.output_node_id
        ):
            raise JointAssetError("Unsupported joint graph")
        if not 2 <= len(self.captions) <= 3:
            raise JointAssetError("Joint graph requires two or three captions")
        expected = graph.effective_hash(
            captions=self.captions,
            source_sha256=self.source_sha256,
            scene_reference_sha256=self.scene_reference_sha256,
            seed=self.seed,
        )
        if self.effective_graph_sha256 != expected:
            raise JointAssetError("Joint semantic graph hash does not match its inputs")

    def bridge_payload(self) -> dict[str, Any]:
        """Return the serialized plan without source filenames or local paths."""
        return {
            "schema_version": 1,
            "graph_sha256": self.graph_sha256,
            "effective_graph_sha256": self.effective_graph_sha256,
            "caption_count": len(self.captions),
            "captions": list(self.captions),
            "seed": self.seed,
        }


def validate_joint_inputs(
    workflow: WorkflowGraph,
    source: str | Path,
    scene_reference: str | Path,
    *,
    captions: tuple[str, ...],
    seed: int,
) -> tuple[JointAssetPlan, JointAssetFiles, str]:
    """Snapshot protected local bytes and derive the semantic joint graph identity."""
    graph = load_joint_recast_graph(JOINT_RECAST_GRAPH_PATH)
    if workflow != graph.workflow:
        raise JointAssetError("Unsupported joint graph")
    if not 2 <= len(captions) <= 3:
        raise JointAssetError("Joint graph requires two or three complete targets")
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**63:
        raise JointAssetError("Joint seed is outside the pinned graph range")

    files: JointAssetFiles = {}
    for key, value, suffixes in (
        ("source", source, {".mp4", ".mov", ".webm", ".mkv"}),
        ("scene_reference", scene_reference, {".png", ".jpg", ".jpeg", ".webp"}),
    ):
        path = Path(value)
        if not path.is_file() or path.is_symlink() or path.suffix.lower() not in suffixes:
            raise JointAssetError(f"Invalid joint {key} input file")
        data = path.read_bytes()
        if not data:
            raise JointAssetError(f"Empty joint {key} input file")
        files[key] = (data, path.suffix.lower())

    source_hash = _bytes_hash(files["source"][0])
    reference_hash = _bytes_hash(files["scene_reference"][0])
    effective = graph.effective_hash(
        captions=captions,
        source_sha256=source_hash,
        scene_reference_sha256=reference_hash,
        seed=seed,
    )
    plan = JointAssetPlan(
        graph_sha256=graph.sha256,
        effective_graph_sha256=effective,
        source_node_id=graph.source_node_id,
        scene_reference_node_id=graph.scene_reference_node_id,
        caption_node_ids=graph.caption_node_ids,
        seed_node_id=graph.seed_node_id,
        output_node_id=graph.output_node_id,
        captions=captions,
        seed=seed,
        source_sha256=source_hash,
        scene_reference_sha256=reference_hash,
    )
    canonical = json.dumps(workflow, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    fingerprint = hashlib.sha256(canonical.encode("utf-8"))
    for key, (data, suffix) in files.items():
        fingerprint.update(key.encode("utf-8") + suffix.encode("utf-8") + hashlib.sha256(data).digest())
    fingerprint.update(captions_json(captions).encode("utf-8"))
    return plan, files, fingerprint.hexdigest()


def bind_joint_graph(
    client: Comfy,
    workflow: WorkflowGraph,
    plan: JointAssetPlan,
    files: JointAssetFiles,
) -> Workflow:
    """Upload both byte snapshots and return a path-free graph before submission."""
    plan.validate_workflow(workflow)
    if set(files) != {"source", "scene_reference"}:
        raise JointAssetError("Joint graph requires exactly source and scene-reference bytes")
    graph = copy.deepcopy(workflow)
    graph[plan.source_node_id]["inputs"]["video"] = ""
    graph[plan.scene_reference_node_id]["inputs"]["image"] = ""
    padded_captions = (*plan.captions, "", "")[: len(plan.caption_node_ids)]
    for node_id, caption in zip(
        plan.caption_node_ids, padded_captions, strict=True
    ):
        graph[node_id]["inputs"]["value"] = caption
    graph[plan.seed_node_id]["inputs"]["noise_seed"] = plan.seed
    graph[plan.output_node_id]["inputs"]["filename_prefix"] = (
        f"openjutsu/joint/{plan.effective_graph_sha256}"
    )

    inputs: dict[str, Any] = {"plan": json.dumps(
        plan.bridge_payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )}
    for key, (data, suffix) in files.items():
        name = hashlib.sha256(data).hexdigest() + suffix
        asset = client.assets.from_bytes(data, filename=name)
        inputs[key] = asset.as_reference()
    graph[JOINT_BRIDGE_ID] = {
        "class_type": JOINT_BRIDGE_TYPE,
        "inputs": inputs,
    }
    # VHS_LoadVideoFFmpeg and LoadImage expose filename widgets, not connectable
    # filename sockets. Keep the bridge for plan provenance, but bind the same
    # committed core/ASSET references directly to those widgets so the backend
    # materializes bytes into the input directory before graph execution.
    graph[plan.source_node_id]["inputs"]["video"] = inputs["source"]
    graph[plan.scene_reference_node_id]["inputs"]["image"] = inputs["scene_reference"]
    if (
        graph[plan.source_node_id]["inputs"]["video"] is not inputs["source"]
        or graph[plan.scene_reference_node_id]["inputs"]["image"]
        is not inputs["scene_reference"]
    ):
        raise JointAssetError("Joint graph retained a local input filename")
    return client.workflows.from_json(graph)


def captions_json(captions: tuple[str, ...]) -> str:
    return json.dumps(list(captions), separators=(",", ":"), ensure_ascii=False)


def _bytes_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

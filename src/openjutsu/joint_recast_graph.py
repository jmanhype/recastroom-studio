# SPDX-License-Identifier: MIT
"""Strict offline contract for the pinned joint MiniMax H3 Recast graph."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


JOINT_RECAST_GRAPH_PATH = Path(__file__).resolve().parents[2] / "workflows/h3_recast_multi.api.json"
JOINT_RECAST_GRAPH_SHA256 = "b5dcd37a5f70546ee1e142ff473c3bac251308b0bba936fb31c41982978734b3"

_CREDENTIAL_KEYS = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|token|secret|password|authorization|credential)(?:$|[_-])",
    re.IGNORECASE,
)
_CREDENTIAL_VALUES = re.compile(
    r"(?:^|\s)(?:bearer\s|sk-[a-z0-9]{12,}|akia[0-9a-z]{12,})",
    re.IGNORECASE,
)
_WINDOWS_PATH = re.compile(r"^[a-z]:[\\/]", re.IGNORECASE)
_PERSON_TITLES = ("Person 1", "Person 2", "Person 3")
_CAPTION_TITLES = ("Caption, 1 person", "Caption, 2 people", "Caption, 3 people")
_CAPTION_PLACEHOLDERS = {
    "Caption, 1 person": ("{d1}", "{t1}"),
    "Caption, 2 people": ("{d1}", "{t1}", "{d2}", "{t2}"),
    "Caption, 3 people": ("{d1}", "{t1}", "{d2}", "{t2}", "{d3}", "{t3}"),
}


class JointRecastGraphError(ValueError):
    """The pinned joint graph does not satisfy the offline contract."""


@dataclass(frozen=True, slots=True)
class JointRecastGraph:
    """Typed, path-free facts for the vendored Comfy API-format graph."""

    workflow: dict[str, dict[str, Any]]
    sha256: str
    source_node_id: str
    scene_reference_node_id: str
    caption_node_ids: tuple[str, str, str]
    reference_node_id: str
    conditioning_node_id: str
    seed_node_id: str
    resolution_node_id: str
    output_node_id: str

    def validate(self) -> None:
        """Fail closed unless every joint H3 execution boundary is unambiguous."""
        _validate_private_values(self.workflow)
        _validate_references(self.workflow)
        source = _single_node(self.workflow, "VHS_LoadVideoFFmpeg", "source video")
        scene = _single_node(self.workflow, "LoadImage", "joint scene reference")
        reference = _single_node(self.workflow, "MiniMaxH3ReferenceToVideo", "H3 reference")
        conditioning = _single_node(self.workflow, "MiniMaxH3AddGuide", "H3 conditioning")
        seed = _single_node(self.workflow, "RandomNoise", "seed")
        resolution = _single_node(self.workflow, "ResolutionSelector", "resolution")
        output = _single_node(self.workflow, "SaveVideo", "final output")
        _single_node(self.workflow, "ImageResizeKJv2", "joint source resize")
        _single_node(self.workflow, "ResizeImageMaskNode", "scene-reference resize")
        _single_node(self.workflow, "CreateVideo", "joint video carrier")

        _validate_caption_path(self.workflow, self.caption_node_ids, reference["id"])
        _validate_source_and_resolution_path(
            self.workflow, source["id"], scene["id"], resolution["id"],
            reference["id"], conditioning["id"], output["id"],
        )

    def facts(self) -> dict[str, Any]:
        """Return stable node identities without graph paths or input values."""
        return {
            "sha256": self.sha256,
            "format": "comfy-api",
            "caption_capacity": 3,
            "nodes": {
                "source_video": self.source_node_id,
                "scene_reference": self.scene_reference_node_id,
                "captions": list(self.caption_node_ids),
                "h3_reference": self.reference_node_id,
                "h3_conditioning": self.conditioning_node_id,
                "seed": self.seed_node_id,
                "resolution": self.resolution_node_id,
                "output": self.output_node_id,
            },
        }

    def effective_hash(self, *, captions: tuple[str, ...], source_sha256: str,
                       scene_reference_sha256: str, seed: int) -> str:
        """Hash the in-memory semantic graph without materializing paths or IDs."""
        semantic = json.loads(json.dumps(self.workflow, ensure_ascii=False))
        semantic[self.source_node_id]["inputs"]["video"] = source_sha256
        semantic[self.scene_reference_node_id]["inputs"]["image"] = scene_reference_sha256
        semantic[self.seed_node_id]["inputs"]["noise_seed"] = seed
        filled = (*captions, "", "")[:3]
        for node_id, caption in zip(self.caption_node_ids, filled, strict=True):
            semantic[node_id]["inputs"]["value"] = caption
        canonical = json.dumps(
            semantic, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_joint_recast_graph(path: Path) -> JointRecastGraph:
    """Load and validate the exact pinned joint graph bytes."""
    if not isinstance(path, Path):
        raise JointRecastGraphError("joint graph path must be a Path")
    try:
        graph_bytes = path.read_bytes()
    except OSError as error:
        raise JointRecastGraphError("pinned joint graph is unavailable") from error
    raw_sha256 = hashlib.sha256(graph_bytes).hexdigest()
    if raw_sha256 != JOINT_RECAST_GRAPH_SHA256:
        raise JointRecastGraphError("pinned joint graph bytes changed")
    try:
        workflow = json.loads(graph_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise JointRecastGraphError("pinned joint graph JSON is malformed") from error
    if not isinstance(workflow, dict) or not workflow:
        raise JointRecastGraphError("pinned joint graph root must be a node map")

    def typed(class_type: str, title: str) -> str:
        matches = [
            node_id for node_id, node in workflow.items()
            if node.get("class_type") == class_type
            and node.get("_meta", {}).get("title") == title
        ]
        if len(matches) != 1:
            raise JointRecastGraphError(f"joint graph requires one {title} node")
        return matches[0]

    graph = JointRecastGraph(
        workflow=workflow,
        sha256=raw_sha256,
        source_node_id=typed("VHS_LoadVideoFFmpeg", "Your clip"),
        scene_reference_node_id=typed(
            "LoadImage", "Scene reference: one frame of YOUR clip with everyone edited"
        ),
        caption_node_ids=tuple(
            typed("PrimitiveString", title) for title in _PERSON_TITLES
        ),
        reference_node_id=typed(
            "MiniMaxH3ReferenceToVideo", "MiniMax H3 Reference to Video"
        ),
        conditioning_node_id=typed(
            "MiniMaxH3AddGuide", "Add Guide for MiniMax H3"
        ),
        seed_node_id=typed("RandomNoise", "Seed"),
        resolution_node_id=typed(
            "ResolutionSelector", "Resolution (aspect + megapixels)"
        ),
        output_node_id=typed("SaveVideo", "Save Video"),
    )
    graph.validate()
    return graph


def _single_node(
    workflow: dict[str, dict[str, Any]], class_type: str, label: str
) -> dict[str, Any]:
    matches = [{"id": node_id, **node} for node_id, node in workflow.items()
               if node.get("class_type") == class_type]
    if len(matches) != 1:
        raise JointRecastGraphError(
            f"joint graph requires exactly one {label} node; found {len(matches)}"
        )
    return matches[0]


def _validate_private_values(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and _CREDENTIAL_KEYS.search(key):
                raise JointRecastGraphError(f"credential-like graph key: {key}")
            _validate_private_values(item)
    elif isinstance(value, list):
        for item in value:
            _validate_private_values(item)
    elif isinstance(value, str):
        if (
            value.startswith(("/", "\\"))
            or value.startswith("~/")
            or _WINDOWS_PATH.fullmatch(value) is not None
            or "://" in value
            or ".." in Path(value).parts
            or _CREDENTIAL_VALUES.search(value) is not None
        ):
            raise JointRecastGraphError("joint graph contains an unsafe path or credential")


def _validate_references(workflow: dict[str, dict[str, Any]]) -> None:
    for node_id, node in workflow.items():
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            raise JointRecastGraphError(f"joint graph node {node_id} lacks typed inputs")
        for field, reference in inputs.items():
            if not isinstance(reference, list) or len(reference) != 2:
                continue
            target, slot = reference
            if target not in workflow or (
                isinstance(slot, bool) or not isinstance(slot, int) or slot < 0
            ):
                raise JointRecastGraphError(
                    f"joint graph node {node_id} has broken input {field}"
                )


def _referenced_by(
    workflow: dict[str, dict[str, Any]], node_id: str, input_name: str
) -> list[str]:
    return [
        candidate_id for candidate_id, node in workflow.items()
        if node.get("inputs", {}).get(input_name) == [node_id, 0]
    ]


def _validate_caption_path(
    workflow: dict[str, dict[str, Any]],
    caption_ids: tuple[str, str, str],
    reference_node_id: str,
) -> None:
    for title, node_id in zip(_PERSON_TITLES, caption_ids, strict=True):
        node = workflow[node_id]
        if node.get("_meta", {}).get("title") != title:
            raise JointRecastGraphError("joint caption ordering is ambiguous")
        if not isinstance(node.get("inputs", {}).get("value"), str):
            raise JointRecastGraphError(f"{title} caption must be a string")
        extractors = [
            item for item in workflow.values()
            if item.get("class_type") == "RegexExtract"
            and item.get("inputs", {}).get("string") == [node_id, 0]
        ]
        groups = sorted(
            item.get("inputs", {}).get("group_index") for item in extractors
        )
        if groups != [1, 2] or len(extractors) != 2:
            raise JointRecastGraphError(f"{title} caption lacks source/replacement parsing")

    for title in _CAPTION_TITLES:
        nodes = [
            node_id for node_id, node in workflow.items()
            if node.get("class_type") == "PrimitiveStringMultiline"
            and node.get("_meta", {}).get("title") == title
        ]
        if len(nodes) != 1:
            raise JointRecastGraphError(f"joint graph requires one {title} template")
        value = workflow[nodes[0]].get("inputs", {}).get("value")
        if not isinstance(value, str) or any(
            token not in value for token in _CAPTION_PLACEHOLDERS[title]
        ):
            raise JointRecastGraphError(f"{title} template lacks its person placeholders")

    for caption_id in caption_ids[1:]:
        length_nodes = _referenced_by(workflow, caption_id, "string")
        length_classes = [workflow[node_id].get("class_type") for node_id in length_nodes]
        if length_classes.count("StringLength") != 1:
            raise JointRecastGraphError("joint caption fill detection is broken")
    expressions = {
        node.get("inputs", {}).get("expression"): node_id
        for node_id, node in workflow.items()
        if node.get("class_type") == "ComfyMathExpression"
    }
    for expression in (
        "max((a > 0) * 1, (b > 0) * 2, (c > 0) * 3)", "a >= 2", "a >= 3"
    ):
        if expression not in expressions:
            raise JointRecastGraphError("joint caption count selector is missing")
    switches = [
        node_id for node_id, node in workflow.items()
        if node.get("class_type") == "ComfySwitchNode"
    ]
    if len(switches) != 2:
        raise JointRecastGraphError("joint caption template selector is ambiguous")
    first_fill = [
        node_id for node_id, node in workflow.items()
        if node.get("class_type") == "StringReplace"
        and node.get("inputs", {}).get("find") == "{d1}"
    ]
    if len(first_fill) != 1:
        raise JointRecastGraphError("joint caption fill chain is ambiguous")
    if workflow[first_fill[0]].get("inputs", {}).get("string") not in (
        [node_id, 0] for node_id in switches
    ):
        raise JointRecastGraphError("joint caption template is not selected")
    prompt = workflow[reference_node_id].get("inputs", {}).get("prompt")
    if not isinstance(prompt, list) or len(prompt) != 2 or prompt[0] not in workflow:
        raise JointRecastGraphError("joint caption prompt reference is broken")
    cursor_node = str(prompt[0])
    for token in ("{t3}", "{d3}", "{t2}", "{d2}", "{t1}"):
        node = workflow[cursor_node]
        cursor = node.get("inputs", {}).get("string")
        if (
            node.get("class_type") != "StringReplace"
            or node.get("inputs", {}).get("find") != token
            or not isinstance(cursor, list)
            or len(cursor) != 2
            or cursor[0] not in workflow
        ):
            raise JointRecastGraphError("joint caption replacement chain is broken")
        cursor_node = str(cursor[0])
    if cursor_node != first_fill[0]:
        raise JointRecastGraphError("joint caption replacement chain is broken")


def _validate_source_and_resolution_path(
    workflow: dict[str, dict[str, Any]],
    source_node_id: str,
    scene_node_id: str,
    resolution_node_id: str,
    reference_node_id: str,
    conditioning_node_id: str,
    output_node_id: str,
) -> None:
    resize = _single_node(workflow, "ImageResizeKJv2", "joint source resize")
    scene_resize = _single_node(workflow, "ResizeImageMaskNode", "scene-reference resize")
    carrier = _single_node(workflow, "CreateVideo", "joint video carrier")
    sampler = _single_node(workflow, "SamplerCustomAdvanced", "joint sampler")
    resize_inputs = resize["inputs"]
    if (
        resize_inputs.get("image") != [source_node_id, 0]
        or resize_inputs.get("width") != [resolution_node_id, 0]
        or resize_inputs.get("height") != [resolution_node_id, 1]
    ):
        raise JointRecastGraphError("source/resolution path is not wired to joint resize")
    if scene_resize["inputs"].get("input") != [scene_node_id, 0]:
        raise JointRecastGraphError("joint scene reference is not project-owned input")
    if workflow[conditioning_node_id]["inputs"].get("image") != [resize["id"], 0]:
        raise JointRecastGraphError("joint H3 guide does not use the source resize")
    if workflow[reference_node_id]["inputs"].get("ref_images.ref_image_0") != [
        scene_resize["id"], 0
    ]:
        raise JointRecastGraphError("joint H3 reference does not use the scene reference")
    if sampler["inputs"].get("noise") is None or output_node_id not in workflow:
        raise JointRecastGraphError("joint seed/output path is incomplete")
    if carrier["inputs"].get("images") is None or workflow[output_node_id]["inputs"].get(
        "video"
    ) != [carrier["id"], 0]:
        raise JointRecastGraphError("joint final output path is ambiguous")

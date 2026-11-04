# SPDX-License-Identifier: MIT
"""Recipe Manifest v1 DTO, hash, role, cost, package, and readiness proofs."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any

import pytest

from openjutsu.recipe_manifest import RecipeManifest, RecipeManifestError, RecipePackage
from openjutsu.recipe_manifest_service import evaluate_recipe_readiness
from openjutsu.studio_catalog import BUILTIN_MANIFESTS


def payload() -> dict[str, Any]:
    return BUILTIN_MANIFESTS[0].as_dict()


def rehash(value: dict[str, Any]) -> dict[str, Any]:
    value["canonical_sha256"] = RecipeManifest.calculate_hash(value)
    return value


def rejects(value: dict[str, Any], message: str) -> None:
    with pytest.raises(RecipeManifestError, match=message):
        RecipeManifest.from_json(rehash(value))


def test_manifest_is_deterministic_strict_and_tamper_evident() -> None:
    original = BUILTIN_MANIFESTS[0]
    decoded = RecipeManifest.from_json(json.loads(original.to_json()))
    assert decoded == original and decoded.to_json() == original.to_json()
    canonical = json.dumps(original.as_dict(include_hash=False), sort_keys=True, separators=(",", ":"))
    assert original.canonical_sha256 == hashlib.sha256(canonical.encode()).hexdigest()
    forged = original.as_dict(); forged["name"] = "Forged";
    with pytest.raises(RecipeManifestError, match="canonical manifest hash"):
        RecipeManifest.from_json(forged)
    unknown = payload(); unknown["unexpected"] = True
    rejects(unknown, "Extra inputs")
    nested = payload(); nested["input_contract"]["graph_path"] = "owner"
    rejects(nested, "Extra inputs")
    version = payload(); version["schema_version"] = 2
    rejects(version, "schema_version")
    role = payload(); role["runtime"]["role"] = "remote_browser"; rejects(role, "Input should be")
    model = payload(); model["models"].append({"filename": "evil.safetensors", "role": "remote"}); rejects(model, "Input should be")


def test_cost_public_safety_and_executable_fields_fail_closed() -> None:
    settled = payload()
    settled["cost"] = {
        "state": "local_no_provider_charge", "basis": "Settled invoice",
        "uncertainty": "Exact final billed amount",
    }
    rejects(settled, "cost policy may not claim")
    unsafe = payload(); unsafe["summary"] = "http://127.0.0.1:8188 /Users/secret"
    rejects(unsafe, "forbidden URL or local path")
    local = payload(); local["summary"] = "/tmp/secret"; rejects(local, "forbidden URL or local path")
    traversal = payload(); traversal["summary"] = "../secret"; rejects(traversal, "forbidden URL or local path")
    executable = payload(); executable["runtime"]["graph"] = {"class_type": "Python"}
    rejects(executable, "Extra inputs")


def test_provider_cost_words_estimate_basis_and_uncertainty() -> None:
    joint = BUILTIN_MANIFESTS[1]
    assert joint.runtime.role.value == "official_sdk"
    assert joint.cost.state.value == "provider_estimate_unavailable" and joint.cost.basis and joint.cost.uncertainty
    assert "settled_invoice" not in json.dumps(joint.as_dict())


def test_package_shape_is_strict_and_wraps_a_valid_manifest() -> None:
    manifest = BUILTIN_MANIFESTS[0]
    package = RecipePackage.from_json({
        "schema_version": 1, "package_id": "project-package", "version": "v1",
        "shareability": "private", "provenance": {
            "owner_approved": True, "source": "Owner project recipe",
            "license": "MIT", "wording": "Owner-approved private transfer."
        }, "manifest": manifest.as_dict()
    })
    assert package.manifest == manifest
    changed = package.as_dict(); changed["unexpected"] = True;
    with pytest.raises(RecipeManifestError, match="Extra inputs"):
        RecipePackage.from_json(changed)


@dataclass(frozen=True)
class Snapshot:
    ready: bool
    code: str
    message: str


def test_readiness_fails_closed_with_actionable_dependency() -> None:
    manifest = BUILTIN_MANIFESTS[0]
    missing = evaluate_recipe_readiness(manifest, {})
    assert not missing.ready and missing.code == "local_comfyui_readiness_missing"
    assert "No verified readiness evidence" in missing.detail
    blocked = evaluate_recipe_readiness(
        manifest, {"local_comfyui": Snapshot(False, "renderer_unreachable", "Start ComfyUI.")}
    )
    assert (blocked.code, blocked.detail) == ("renderer_unreachable", "Start ComfyUI.")
    ready = evaluate_recipe_readiness(
        manifest, {"local_comfyui": Snapshot(True, "renderer_reachable", "Ready.")}
    )
    assert ready.ready and ready.code == "renderer_reachable"

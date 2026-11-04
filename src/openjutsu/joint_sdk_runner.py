# SPDX-License-Identifier: MIT
"""Fail-closed local configuration for the joint H3 Comfy SDK path."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any, Iterable, Mapping

from .joint_assets import (
    JointAssetFiles,
    JointAssetPlan,
    bind_joint_graph,
    validate_joint_inputs,
)


DEPLOYMENT_PATH = Path(__file__).resolve().parents[2] / "deploy/comfy/comfy-build.yaml"
JOINT_REQUIRED_MODELS = frozenset({
    "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
    "qwen3vl_32b_minimax_h3_int8_convrot.safetensors",
    "minimax_h3_video_vae_fp16.safetensors",
    "minimax_h3_audio_vae_fp32.safetensors",
    "minimax_h3_character_swap_v1.0_ref2va_r64_gl.safetensors",
})
JOINT_REQUIRED_CUSTOM_NODES = frozenset({
    "ComfyUI-KJNodes",
    "ComfyUI-VideoHelperSuite",
    "ComfyUI-BFSNodes",
    "openjutsu_assets",
})
JOINT_UPSTREAM = "https://github.com/Bambushu/h3-recast"
JOINT_UPSTREAM_COMMIT = "19304d8023bc4a78a4c412d1be5e156f72540852"
JOINT_UPSTREAM_LICENSE = "MIT"


class JointSdkConfigurationError(RuntimeError):
    """Machine-readable local configuration failure before any network client."""

    def __init__(self, code: str, message: str, environment_variable: str | None = None) -> None:
        self.code = code
        self.message = message
        self.environment_variable = environment_variable
        super().__init__(f"{code}: {message}")

    def as_dict(self) -> dict[str, dict[str, str | None]]:
        error: dict[str, str | None] = {
            "code": self.code,
            "message": self.message,
        }
        if self.environment_variable is not None:
            error["environment_variable"] = self.environment_variable
        return {"error": error}


@dataclass(frozen=True, slots=True)
class JointDeploymentSpec:
    """Offline requirements provenance; no download or compatibility claim."""

    models: frozenset[str]
    custom_nodes: frozenset[str]
    upstream: str
    upstream_commit: str
    license: str


def load_joint_deployment(path: Path = DEPLOYMENT_PATH) -> JointDeploymentSpec:
    """Read the repository-owned build definition without fetching anything."""
    try:
        import yaml

        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise JointSdkConfigurationError(
            "joint_deployment_unavailable",
            "The joint Comfy deployment definition is unavailable or malformed.",
        ) from error
    definition = payload.get("definition", {})
    provenance = payload.get("jointH3Provenance", {})
    models = frozenset(
        item.get("filename") for item in definition.get("models", [])
        if isinstance(item, dict) and isinstance(item.get("filename"), str)
    )
    nodes = frozenset(
        item.get("name") for item in definition.get("customNodes", [])
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    )
    spec = JointDeploymentSpec(
        models=models,
        custom_nodes=nodes,
        upstream=str(provenance.get("upstream", "")),
        upstream_commit=str(provenance.get("upstreamCommit", "")),
        license=str(provenance.get("license", "")),
    )
    if (
        spec.upstream != JOINT_UPSTREAM
        or spec.upstream_commit != JOINT_UPSTREAM_COMMIT
        or spec.license != JOINT_UPSTREAM_LICENSE
    ):
        raise JointSdkConfigurationError(
            "joint_provenance_missing",
            "The deployment definition must record the exact MIT joint graph upstream.",
        )
    return spec


class JointSdkRunner:
    """Validate every local boundary first; this story never submits a provider job."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        asset_bridge: str | None = None,
        deployment_path: Path = DEPLOYMENT_PATH,
        models: Mapping[str, str] | None = None,
        custom_nodes: Iterable[str] | None = None,
    ) -> None:
        self._api_key = api_key or os.environ.get("COMFY_API_KEY")
        self._base_url = base_url or os.environ.get("COMFY_BASE_URL")
        self._asset_bridge = asset_bridge or os.environ.get("COMFY_SDK_ASSET_BRIDGE")
        if not (self._api_key or "").strip():
            raise JointSdkConfigurationError(
                "missing_comfy_api_key",
                "A Comfy API joint deployment requires an API key; no key was supplied.",
                "COMFY_API_KEY",
            )
        if not (self._base_url or "").strip():
            raise JointSdkConfigurationError(
                "missing_comfy_base_url",
                "A Comfy API joint deployment URL is required to avoid Comfy Cloud.",
                "COMFY_BASE_URL",
            )
        if self._asset_bridge != "openjutsu-v1":
            raise JointSdkConfigurationError(
                "sdk_bridge_not_configured",
                "Set COMFY_SDK_ASSET_BRIDGE=openjutsu-v1 for the joint asset bridge.",
                "COMFY_SDK_ASSET_BRIDGE",
            )
        if models is None and custom_nodes is None:
            spec = load_joint_deployment(deployment_path)
            model_names = spec.models
            node_names = spec.custom_nodes
        else:
            model_names = frozenset(models or {})
            node_names = frozenset(custom_nodes or ())
        missing_models = sorted(JOINT_REQUIRED_MODELS - model_names)
        if missing_models:
            raise JointSdkConfigurationError(
                "joint_model_missing",
                "The joint graph requires exact model: " + ", ".join(missing_models),
            )
        missing_nodes = sorted(JOINT_REQUIRED_CUSTOM_NODES - node_names)
        if missing_nodes:
            raise JointSdkConfigurationError(
                "joint_custom_node_missing",
                "The joint graph requires custom node: " + ", ".join(missing_nodes),
            )

    def bind(
        self,
        workflow: dict[str, dict[str, Any]],
        source: str | Path,
        scene_reference: str | Path,
        *,
        captions: tuple[str, ...],
        seed: int,
        client: Any | None = None,
    ) -> tuple[JointAssetPlan, JointAssetFiles, Any]:
        """Validate local graph/files, upload bytes, and stop before submit."""
        plan, files, _fingerprint = validate_joint_inputs(
            workflow, source, scene_reference, captions=captions, seed=seed
        )
        selected_client = client if client is not None else self._comfy_client()
        return plan, files, bind_joint_graph(
            selected_client, workflow, plan, files
        )

    def client(self) -> Any:
        """Return an SDK client bound to this runner's explicit deployment URL.

        The official SDK resolves its target from ``COMFY_BASE_URL`` at client
        construction and has no base-url constructor argument. Setting the
        variable only around construction prevents an inherited cloud URL from
        silently redirecting a deployment-qualified joint run to Comfy Cloud.
        """
        return self._comfy_client()

    def _comfy_client(self) -> Any:
        try:
            from comfy_sdk import Comfy
        except ImportError as error:
            raise JointSdkConfigurationError(
                "comfy_sdk_unavailable",
                "Install the official Comfy SDK before preparing a joint submission.",
            ) from error
        previous = os.environ.get("COMFY_BASE_URL")
        os.environ["COMFY_BASE_URL"] = self._base_url or ""
        try:
            return Comfy(api_key=self._api_key, client_info="recastroom-joint")
        finally:
            if previous is None:
                os.environ.pop("COMFY_BASE_URL", None)
            else:
                os.environ["COMFY_BASE_URL"] = previous

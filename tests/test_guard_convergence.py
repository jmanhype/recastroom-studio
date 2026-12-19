# SPDX-License-Identifier: MIT
"""Convergence proof: every public-payload guard rejects every shared marker."""
from __future__ import annotations

import pytest

from openjutsu.api_contracts import PublicDataContractError, assert_public_payload
from openjutsu.m3_completion import _public_safe
from openjutsu.queue_service import QueueItem, QueueServiceError, public_queue_json
from openjutsu.recipe_gallery import (
    GalleryEntry,
    RecipeGalleryError,
    public_gallery_json,
)

SHARED_MARKERS = (
    "/users/", "/home/", "/var/", "c:\\", "/tmp/", "../",
    "workspace.sqlite3", "asset_id", "api_key", "credential",
    "authorization:", "127.0.0.1", "localhost",
)


def _note(marker: str) -> dict[str, str]:
    return {"note": f"prefix {marker} suffix"}


def _queue_item(next_action: str) -> QueueItem:
    return QueueItem(
        attempt_id="attempt-1",
        project_id="project-1",
        operation_id="operation-1",
        recipe_id="recipe-1",
        recipe_version="v1",
        shot_id="shot-1",
        target_count=1,
        mode="dry_run",
        execution_class="non_inference",
        state="queued",
        durable_state="queued",
        last_event="created",
        updated_at="2026-01-01T00:00:00Z",
        runtime_role="official_sdk",
        runtime_ready=True,
        readiness_code="ready",
        readiness_reason="Runtime ready.",
        cost_basis="none",
        cost_uncertainty="none",
        next_action=next_action,
        actions=(),
        intent_history=(),
    )


def _gallery_entry(summary: str) -> GalleryEntry:
    return GalleryEntry(
        package_id="package-1",
        package_version="v1",
        recipe_id="recipe-1",
        recipe_version="v1",
        name="Gallery recipe",
        summary=summary,
        category="test",
        availability="needs_review",
        availability_reason="Production review pending.",
        exact_package_bytes_sha256="0" * 64,
        manifest_content_sha256="0" * 64,
        provenance={
            "owner_approved": True,
            "source": "Owner project",
            "license": "MIT",
            "wording": "Owner approved.",
        },
        runtime={
            "role": "local_comfyui",
            "graph_sha256": "0" * 64,
            "readiness_code": "local_ready",
        },
        models=({"filename": "model.safetensors", "role": "checkpoint"},),
        cost={"state": "known", "basis": "local", "uncertainty": "none"},
        review={"required": True, "criteria": ["quality"]},
        canonical_json="{}",
    )


@pytest.mark.parametrize("marker", SHARED_MARKERS)
def test_m3_guard_rejects_every_shared_marker(marker: str) -> None:
    assert _public_safe(_note(marker)) is False


@pytest.mark.parametrize("marker", SHARED_MARKERS)
def test_queue_guard_rejects_every_shared_marker(marker: str) -> None:
    item = _queue_item(f"prefix {marker} suffix")
    with pytest.raises(QueueServiceError):
        public_queue_json([item])


@pytest.mark.parametrize("marker", SHARED_MARKERS)
def test_gallery_guard_rejects_every_shared_marker(marker: str) -> None:
    entry = _gallery_entry(f"prefix {marker} suffix")
    with pytest.raises(RecipeGalleryError):
        public_gallery_json((entry,))


@pytest.mark.parametrize("marker", SHARED_MARKERS)
def test_api_guard_rejects_every_shared_marker(marker: str) -> None:
    with pytest.raises(PublicDataContractError):
        assert_public_payload(_note(marker), label="convergence")


def test_api_guard_also_rejects_url_marker() -> None:
    with pytest.raises(PublicDataContractError):
        assert_public_payload(_note("://"), label="convergence")


def test_clean_payloads_pass_every_guard() -> None:
    assert _public_safe(_note("clean")) is True
    assert public_queue_json([_queue_item("Wait for the next step.")])
    assert public_gallery_json((_gallery_entry("Public-safe package."),))
    assert_public_payload(_note("clean"), label="convergence")

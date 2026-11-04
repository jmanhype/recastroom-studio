#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real selected-take provenance service, HTTP, SQLite, and Chrome proofs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from openjutsu.casting_service import CastingService
from openjutsu.m1_types import (
    CastPlan,
    CastTarget,
    ExecutionMode,
    FrameRange,
    ReviewVerdict,
    SourcePersonTrack,
    TimelineProvenanceShot,
)
from openjutsu.recipe_service import OFFLINE_PIN, OFFLINE_REFERENCE_SHA256, RecipeService
from openjutsu.take_service import TakeService
from openjutsu.timeline_service import TimelineService
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _workspace
from test_m1_scenes import _client
from test_m1_worker import _worker
from tools.foundation_runtime import FoundationServer, free_loopback_port


def _provenance_fixture(root: Path):
    store, scene_id, *character = _workspace(root)
    character_version = tuple(character)
    project_id = store.list_projects()[0].project_id
    first_plan = CastPlan(
        "provenance-plan",
        project_id,
        scene_id,
        "first",
        (SourcePersonTrack("subject", "largest_person", FrameRange(0, 8), None),),
        (CastTarget("lead", "subject", character_version, OFFLINE_REFERENCE_SHA256),),
    )
    cast_record = CastingService(store).create_plan(first_plan)

    def resolve(shot_id: str, seed: int):
        return RecipeService(store).resolve(
            project_id,
            scene_id,
            shot_id,
            OFFLINE_PIN,
            character_version,
            seed,
            rights_attested=True,
            cast_plan_asset_id=cast_record.asset_id if shot_id == "first" else None,
        )

    operations = {
        ("first", 0): resolve("first", 117),
        ("first", 1): resolve("first", 118),
        ("second", 0): resolve("second", 117),
    }
    for key, operation in operations.items():
        store.authorize_attempt(operation, f"provenance-{key[0]}-{key[1]}", ExecutionMode.DRY_RUN, None)
    with store.worker_lock("provenance-worker"):
        assert all(_worker(store) for _ in operations)
    takes = {
        "first": store.list_attached_takes(project_id, scene_id, "first"),
        "second": store.list_attached_takes(project_id, scene_id, "second"),
    }
    service = TakeService(store)
    service.review(takes["first"][0].id, ReviewVerdict.NEEDS_REVIEW, "human first pass")
    service.review(takes["first"][0].id, ReviewVerdict.KEEPER, "human accepted take")
    selections = {
        "first": service.select(project_id, scene_id, "first", takes["first"][0].id, 0),
        "second": service.select(project_id, scene_id, "second", takes["second"][0].id, 0),
    }
    return store, project_id, scene_id, operations, takes, selections, first_plan, cast_record


def _counts(store: WorkspaceStore) -> dict[str, int]:
    query = (
        "SELECT 'operations',COUNT(*) FROM operations UNION ALL "
        "SELECT 'attempts',COUNT(*) FROM attempts UNION ALL "
        "SELECT 'takes',COUNT(*) FROM takes UNION ALL "
        "SELECT 'reviews',COUNT(*) FROM reviews UNION ALL "
        "SELECT 'selection_events',COUNT(*) FROM selection_events UNION ALL "
        "SELECT 'assets',COUNT(*) FROM assets"
    )
    with store._connect() as database:
        return dict(database.execute(query).fetchall())


def test_selected_and_null_provenance_is_deterministic_after_selection_review_and_restart(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, operations, takes, selections, plan, record = _provenance_fixture(tmp_path)
    service = TimelineService(store)
    before = service.provenance_snapshot(project_id, scene_id)
    assert [(shot.shot_id, shot.state) for shot in before.shots] == [
        ("first", "ready"), ("second", "ready"), ("tail", "complete"),
    ]
    first, second, tail = before.shots
    incumbent = operations[("first", 0)]
    incumbent_character = json.loads(incumbent.canonical_json)["character"]["version"]
    assert first.selected_take_id == takes["first"][0].id
    assert first.output_sha256 == takes["first"][0].output.sha256
    assert first.operation_id == incumbent.id
    assert first.operation_fingerprint == incumbent.fingerprint
    assert first.latest_review_verdict is ReviewVerdict.KEEPER
    assert first.review_count == 2
    assert first.character_version == tuple(incumbent_character)
    assert first.reference_hashes == OFFLINE_REFERENCE_SHA256
    assert first.casting is not None
    assert first.casting.plan_id == plan.id
    assert first.casting.plan_sha256 == record.sha256
    assert first.casting.execution_qualified is True
    assert first.casting.targets[0].readiness.metadata_complete is True
    assert first.casting.targets[0].readiness.execution_qualified is True
    assert second.latest_review_verdict is None and second.review_count == 0
    assert second.operation_id == operations[("second", 0)].id
    assert second.casting is None
    assert (tail.selected_take_id, tail.output_sha256, tail.operation_id) == (None, None, None)
    assert (tail.operation_fingerprint, tail.latest_review_verdict, tail.character_version) == (None, None, None)
    assert tail.reference_hashes is None and tail.casting is None and tail.review_count == 0
    serialized = before.to_json()
    assert "asset_id" not in serialized and "/Users/" not in serialized
    assert str(tmp_path) not in serialized

    appended = TakeService(store).review(
        takes["second"][0].id, ReviewVerdict.NEEDS_REVIEW, "human asks for review"
    )
    after_review = service.provenance_snapshot(project_id, scene_id)
    assert after_review.shots[1].latest_review_verdict is appended.verdict
    assert after_review.shots[1].review_count == 1
    reselected = TakeService(store).select(
        project_id, scene_id, "first", takes["first"][1].id, selections["first"].revision
    )
    after_selection = service.provenance_snapshot(project_id, scene_id)
    assert after_selection.shots[0].selected_take_id == takes["first"][1].id
    assert after_selection.shots[0].operation_id == operations[("first", 1)].id
    assert after_selection != before and after_selection != after_review
    assert reselected.revision == selections["first"].revision + 1

    reopened = WorkspaceStore(store.root)
    reopened_snapshot = TimelineService(reopened).provenance_snapshot(project_id, scene_id)
    assert reopened_snapshot == after_selection

    valid = after_selection.shots[0]
    invalid_selected = {
        "shot_id": valid.shot_id, "kind": valid.kind, "state": valid.state,
        "source_range": {"start": 0, "end": 8}, "timeline_range": {"start": 0, "end": 8},
        "candidate_count": 2, "selected_take_id": "take", "selection_revision": 1,
        "output_sha256": "not-a-hash", "operation_id": "operation",
        "operation_fingerprint": "a" * 64, "latest_review_verdict": None,
        "review_count": 0, "character_version": ["char", 1],
        "reference_hashes": ["a" * 64, "b" * 64], "casting": None,
    }
    with pytest.raises(ValueError, match="lowercase SHA-256"):
        TimelineProvenanceShot.from_json(invalid_selected)
    invalid_null = dict(
        invalid_selected,
        state="needs_take",
        candidate_count=0,
        selected_take_id=None,
        selection_revision=0,
        output_sha256="a" * 64,
        review_count=1,
    )
    with pytest.raises(ValueError, match="unselected provenance fields"):
        TimelineProvenanceShot.from_json(invalid_null)


def test_real_timeline_provenance_http_is_public_safe_scope_checked_and_read_only(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, *_rest = _provenance_fixture(tmp_path)
    foreign_project = store.create_project("Foreign provenance project")
    before = _counts(store)
    expected_keys = {
        "scene_revision_id", "project_id", "source_frame_count", "source_timebase", "shots",
    }
    expected_shot_keys = {
        "shot_id", "kind", "state", "source_range", "timeline_range", "candidate_count",
        "selected_take_id", "selection_revision", "output_sha256", "operation_id",
        "operation_fingerprint", "latest_review_verdict", "review_count",
        "character_version", "reference_hashes", "casting",
    }
    for main, client in _client(store.root):
        assert main._workspace_store().root == store.root
        response = client.get(
            f"/api/projects/{project_id}/scene-revisions/{scene_id}/timeline/provenance"
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert set(payload) == expected_keys
        assert set(payload["shots"][0]) == expected_shot_keys
        assert [shot["shot_id"] for shot in payload["shots"]] == ["first", "second", "tail"]
        assert payload["shots"][0]["review_count"] == 2
        assert payload["shots"][0]["casting"]["execution_qualified"] is True
        assert payload["shots"][2]["output_sha256"] is None
        assert "/Users/" not in response.text and str(tmp_path) not in response.text
        assert "asset_id" not in response.text

        foreign = client.get(
            f"/api/projects/{foreign_project.project_id}/scene-revisions/{scene_id}/timeline/provenance"
        )
        missing = client.get(
            f"/api/projects/{project_id}/scene-revisions/missing/timeline/provenance"
        )
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json()["detail"] == missing.json()["detail"] == "scene revision not found"
    assert _counts(store) == before
    assert TimelineService(WorkspaceStore(store.root)).provenance_snapshot(
        project_id, scene_id
    ) == TimelineService(store).provenance_snapshot(project_id, scene_id)


def test_real_chrome_timeline_provenance_refresh_has_zero_posts(tmp_path: Path) -> None:
    store, project_id, scene_id, operations, takes, *_rest = _provenance_fixture(tmp_path)
    evidence_root = tmp_path / "browser-evidence"
    evidence_root.mkdir()
    selected = takes["first"][0]
    fingerprint = operations[("first", 0)].fingerprint
    browser_program = dedent(r'''
        import json, sys
        from pathlib import Path
        from playwright.sync_api import sync_playwright

        base_url, evidence_root, project_id, output_hash, fingerprint = sys.argv[1:]
        evidence_root = Path(evidence_root)
        posts, errors = [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1200})
            page.on("request", lambda request: posts.append(request.url)
                    if request.method == "POST" else None)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.locator("#advanced-studio > summary").click()
            page.wait_for_selector("#project-select", state="visible")
            page.select_option("#project-select", project_id)
            page.wait_for_selector("#character-select option:not([value=''])", state="attached")
            page.select_option("#character-select", index=1)
            page.wait_for_selector("#m1-timeline-track .timeline-shot", state="attached")
            page.wait_for_function(
                "() => window.TimelineUI.getState().snapshot?.shots.length === 3"
            )
            assert page.locator(".timeline-shot").evaluate_all(
                "nodes => nodes.map(node => node.dataset.reviewState)"
            ) == ["review_ready", "needs_review", "pass_through"]
            first_text = page.locator(".timeline-shot").nth(0).inner_text()
            assert output_hash[:8] in first_text and fingerprint[:8] in first_text
            assert "latest review keeper" in first_text
            assert "not rights verification" in page.locator("#m1-timeline-note").inner_text()
            page.click("#m1-timeline-refresh")
            page.wait_for_function(
                "() => window.TimelineUI.getState().lastError === null"
                " && window.TimelineUI.getState().snapshot?.shots.length === 3"
            )
            assert not posts
            page.locator("#m1-timeline-panel").screenshot(
                path=str(evidence_root / "timeline-provenance.png")
            )
            browser.close()
        (evidence_root / "browser.json").write_text(
            json.dumps({"posts": posts, "errors": errors}, indent=2), encoding="utf-8"
        )
    ''')
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log")
    before = _counts(store)
    server.start()
    try:
        result = subprocess.run(
            [sys.executable, "-", server.base_url, str(evidence_root), project_id,
             selected.output.sha256, fingerprint],
            input=browser_program,
            text=True,
            timeout=120,
            capture_output=True,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(evidence_root),
                "TMPDIR": str(evidence_root),
            },
        )
        (evidence_root / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (evidence_root / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr
    finally:
        server.stop()
    browser_evidence = json.loads((evidence_root / "browser.json").read_text())
    assert browser_evidence == {"posts": [], "errors": []}
    assert (evidence_root / "timeline-provenance.png").is_file()
    assert _counts(store) == before
    assert TimelineService(WorkspaceStore(store.root)).provenance_snapshot(
        project_id, scene_id
    ) == TimelineService(store).provenance_snapshot(project_id, scene_id)

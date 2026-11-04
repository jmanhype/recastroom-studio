#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real service, HTTP, SQLite, and Chrome proofs for joint scene-reference binding."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest

from openjutsu.casting_service import CastingService
from openjutsu.m1_types import (
    CastPlan,
    CastTarget,
    FrameRange,
    ShotSpec,
    SourcePersonTrack,
    TargetRightsRecord,
)
from openjutsu.recipe_service import OFFLINE_REFERENCE_SHA256
from openjutsu.scene_reference_service import SceneReferenceService
from openjutsu.scene_service import SceneService
from openjutsu.workspace_store import WorkspaceStore
from test_m1_scenes import _client
from test_m2_joint_graph import _joint_plan, _media_workspace
from tools.foundation_runtime import (
    FFPROBE,
    FoundationServer,
    free_loopback_port,
    run_tool,
)


def _counts(store: WorkspaceStore) -> dict[str, int]:
    tables = (
        "operations", "preparation_bindings", "attempts", "prepared_configs",
        "takes", "reviews", "selection_events", "attempt_events",
    )
    with sqlite3.connect(f"file:{store.root / 'workspace.sqlite3'}?mode=ro", uri=True) as db:
        return {
            table: int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in tables
        }


def _masked_plan(
    project_id: str, scene_id: str, values: dict[str, Any], mask_asset_id: str
) -> CastPlan:
    return CastPlan(
        "joint-masked-plan",
        project_id,
        scene_id,
        "second",
        (
            SourcePersonTrack(
                "left-person", "explicit_mask", FrameRange(8, 16), mask_asset_id
            ),
            SourcePersonTrack("right-person", "largest_person", FrameRange(8, 16), None),
        ),
        (
            CastTarget("left-lead", "left-person", values["left"], OFFLINE_REFERENCE_SHA256),
            CastTarget("right-lead", "right-person", values["right"], OFFLINE_REFERENCE_SHA256),
        ),
    )


def _second_source_scene(
    root: Path, store: WorkspaceStore, project_id: str
) -> tuple[str, str]:
    alternate = root / "alternate-source.mp4"
    run_tool([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
        "-i", "testsrc2=size=160x90:rate=24", "-t", "1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(alternate),
    ])
    source = store.stage_asset(
        project_id,
        alternate.name,
        io.BytesIO(alternate.read_bytes()),
        role="source",
        protected=True,
    )
    timing = SceneService(store, ffprobe=str(FFPROBE)).probe_source(source.asset_id)
    scene = SceneService(store, ffprobe=str(FFPROBE)).confirm_shots(
        project_id,
        source.asset_id,
        (ShotSpec("second", FrameRange(0, timing.frame_count), "render"),),
    )
    return scene.id, "second"


def test_bundle_is_public_safe_idempotent_and_changes_with_every_bound_value(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    mask = store.stage_asset(
        project_id,
        "person-mask.json",
        io.BytesIO(b'{"mask":"operator-reviewed"}'),
        role="person_mask",
        protected=True,
    )
    plan_record = CastingService(store).create_plan(
        _masked_plan(project_id, scene_id, values, mask.asset_id)
    )
    service = SceneReferenceService(store)
    bundle = service.validate_and_bind(
        project_id, scene_id, "second", plan_record.asset_id,
        values["scene"].asset_id, FrameRange(10, 12),
    )
    identical = service.validate_and_bind(
        project_id, scene_id, "second", plan_record.asset_id,
        values["scene"].asset_id, FrameRange(10, 12),
    )
    assert identical == bundle
    assert bundle.human_inspection_state == "unreviewed"
    assert bundle.execution_ready is False
    assert bundle.targets[0].mask_sha256 == mask.sha256
    assert bundle.targets[0].mask_usage == "qc_provenance_not_sampling"
    assert bundle.targets[1].mask_sha256 is None
    assert bundle.rights_record_hashes == tuple(
        record.record_sha256 for record in bundle.rights_records
    )
    public = bundle.to_json()
    assert "asset_id" not in public and "/Users/" not in public
    assert str(tmp_path) not in public and mask.asset_id not in public
    assert values["scene"].asset_id not in public and plan_record.asset_id not in public

    changed_reference = store.stage_asset(
        project_id,
        "second-joint-reference.png",
        io.BytesIO((tmp_path / "media" / "input" / "foundation-secondary.png").read_bytes()),
        role="joint_scene_reference",
        protected=True,
    )
    changed_reference_bundle = service.validate_and_bind(
        project_id, scene_id, "second", plan_record.asset_id,
        changed_reference.asset_id, FrameRange(10, 12),
    )
    assert changed_reference_bundle.content_sha256 != bundle.content_sha256
    assert changed_reference_bundle.binding_sha256 != bundle.binding_sha256

    unmasked_record = CastingService(store).create_plan(
        _joint_plan(project_id, scene_id, values)
    )
    changed_plan_bundle = service.validate_and_bind(
        project_id, scene_id, "second", unmasked_record.asset_id,
        values["scene"].asset_id, FrameRange(10, 12),
    )
    assert changed_plan_bundle.binding_sha256 != bundle.binding_sha256

    changed_mask = store.stage_asset(
        project_id,
        "person-mask-v2.json",
        io.BytesIO(b'{"mask":"operator-reviewed-v2"}'),
        role="person_mask",
        protected=True,
    )
    changed_mask_record = CastingService(store).create_plan(
        _masked_plan(project_id, scene_id, values, changed_mask.asset_id)
    )
    changed_mask_bundle = service.validate_and_bind(
        project_id, scene_id, "second", changed_mask_record.asset_id,
        values["scene"].asset_id, FrameRange(10, 12),
    )
    assert changed_mask_bundle.binding_sha256 != bundle.binding_sha256

    alternate_scene_id, alternate_shot_id = _second_source_scene(tmp_path, store, project_id)
    alternate_scene = store.get_scene_revision(project_id, alternate_scene_id)
    alternate_range = FrameRange(0, alternate_scene.source.frame_count)
    alternate_plan = CastPlan(
        "alternate-source-plan",
        project_id,
        alternate_scene_id,
        alternate_shot_id,
        (
            SourcePersonTrack("left-person", "largest_person", alternate_range, None),
            SourcePersonTrack("right-person", "largest_person", alternate_range, None),
        ),
        (
            CastTarget("left-lead", "left-person", values["left"], OFFLINE_REFERENCE_SHA256),
            CastTarget("right-lead", "right-person", values["right"], OFFLINE_REFERENCE_SHA256),
        ),
    )
    alternate_record = CastingService(store).create_plan(alternate_plan)
    alternate_bundle = service.validate_and_bind(
        project_id, alternate_scene_id, alternate_shot_id, alternate_record.asset_id,
        values["scene"].asset_id, alternate_range,
    )
    assert alternate_bundle.source_sha256 != bundle.source_sha256
    assert alternate_bundle.binding_sha256 != bundle.binding_sha256


def test_dto_and_service_failure_paths_close_before_managed_state(tmp_path: Path) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    rights = {
        "target_id": "left", "source_performer_authority": True,
        "replacement_likeness_consent": False, "license_reference": "contract 12",
        "reviewer_name": "Operator", "state": "accepted", "revision": 1,
        "verification_basis": "operator_attestation_only",
    }
    with pytest.raises(ValueError, match="accepted target rights require"):
        TargetRightsRecord.from_json(
            rights | {"record_sha256": TargetRightsRecord.content_sha256(rights)}
        )

    plan_record = CastingService(store).create_plan(
        _joint_plan(project_id, scene_id, values)
    )
    service = SceneReferenceService(store)
    foreign_project = store.create_project("Foreign joint owner")
    foreign_scene = store.stage_asset(
        foreign_project.project_id,
        "foreign-reference.png",
        io.BytesIO((tmp_path / "media" / "input" / "foundation-primary.png").read_bytes()),
        role="joint_scene_reference",
        protected=True,
    )
    for asset_id, message in (
        (foreign_scene.asset_id, "protected project-owned PNG"),
        ("0" * 32, "joint scene reference is unavailable"),
    ):
        with pytest.raises(Exception, match=message):
            service.validate_and_bind(
                project_id, scene_id, "second", plan_record.asset_id, asset_id, None
            )
    unprotected = store.stage_asset(
        project_id,
        "unprotected-reference.png",
        io.BytesIO((tmp_path / "media" / "input" / "foundation-primary.png").read_bytes()),
        role="joint_scene_reference",
    )
    with pytest.raises(Exception, match="protected project-owned PNG"):
        service.validate_and_bind(
            project_id, scene_id, "second", plan_record.asset_id,
            unprotected.asset_id, None,
        )
    non_image = store.stage_asset(
        project_id,
        "reference.txt",
        io.BytesIO(b"\x89PNG\r\n\x1a\nnot really an image"),
        role="joint_scene_reference",
        protected=True,
    )
    with pytest.raises(Exception, match="protected project-owned PNG"):
        service.validate_and_bind(
            project_id, scene_id, "second", plan_record.asset_id,
            non_image.asset_id, None,
        )
    changed = store.resolve_asset(values["scene"].asset_id)
    original = changed.path.read_bytes()
    changed.path.write_bytes(original + b"changed")
    try:
        with pytest.raises(Exception, match="joint scene reference is unavailable"):
            service.validate_and_bind(
                project_id, scene_id, "second", plan_record.asset_id,
                values["scene"].asset_id, None,
            )
    finally:
        changed.path.write_bytes(original)
    with pytest.raises(Exception, match="cast plan"):
        service.validate_and_bind(
            project_id, scene_id, "first", plan_record.asset_id,
            values["scene"].asset_id, None,
        )
    assert _counts(store) == {table: 0 for table in _counts(store)}
    assert not (store.root / "managed").exists()


def test_rights_are_append_only_independent_and_required_for_execution(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    plan_record = CastingService(store).create_plan(
        _joint_plan(project_id, scene_id, values)
    )
    service = SceneReferenceService(store)
    bundle = service.validate_and_bind(
        project_id, scene_id, "second", plan_record.asset_id,
        values["scene"].asset_id, None,
    )
    asset_id = service.bundle_asset_by_binding(project_id, bundle.binding_sha256)
    left, right = bundle.targets
    accepted_left = service.append_rights_record(
        project_id, asset_id, left.target_id,
        source_performer_authority=True, replacement_likeness_consent=True,
        license_reference="Signed release 12", reviewer_name="Operator",
        state="accepted",
    )
    assert accepted_left.rights_records[0].state == "accepted"
    assert accepted_left.rights_records[1].state == "unreviewed"
    assert accepted_left.execution_ready is False
    human_accepted = service.set_human_inspection(project_id, asset_id, "accepted")
    assert human_accepted.execution_ready is False
    ready = service.append_rights_record(
        project_id, asset_id, right.target_id,
        source_performer_authority=True, replacement_likeness_consent=True,
        license_reference="Signed release 13", reviewer_name="Operator",
        state="accepted",
    )
    assert ready.execution_ready is True
    assert [record.revision for record in ready.rights_records] == [2, 2]

    reopened = WorkspaceStore(store.root)
    assert SceneReferenceService(reopened).load_bundle(project_id, asset_id) == ready
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        assert db.execute(
            "SELECT COUNT(*) FROM target_rights_records"
        ).fetchone()[0] == 4
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(
                "UPDATE target_rights_records SET reviewer_name='rewritten'"
            )
    assert _counts(store) == {table: 0 for table in _counts(store)}


def test_http_bundle_create_get_preview_and_review_are_public_safe_and_read_only(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    plan_record = CastingService(store).create_plan(
        _joint_plan(project_id, scene_id, values)
    )
    before = _counts(store)
    for _main, client in _client(store.root):
        plans = client.get(
            f"/api/projects/{project_id}/joint-scene-reference/cast-plans",
            params={"scene_revision_id": scene_id, "shot_id": "second"},
        )
        assert plans.status_code == 200, plans.text
        assert plans.json() == [{
            "plan_id": "joint-plan", "plan_sha256": plan_record.sha256,
            "scene_revision_id": scene_id, "shot_id": "second", "target_count": 2,
        }]
        created = client.post(
            f"/api/projects/{project_id}/joint-scene-reference-bundles",
            files={"scene_reference": (
                "operator-frame.png",
                (tmp_path / "media" / "input" / "foundation-primary.png").read_bytes(),
                "image/png",
            )},
            data={
                "scene_revision_id": scene_id, "shot_id": "second",
                "cast_plan_sha256": plan_record.sha256,
            },
        )
        assert created.status_code == 201, created.text
        payload = created.json()
        bundle = payload["bundle"]
        assert bundle["human_inspection_state"] == "unreviewed"
        assert bundle["execution_ready"] is False
        assert payload["provenance"]["automated_legal_verification"] is False
        assert payload["provenance"]["mask_usage"] == "qc_provenance_not_sampling"
        assert "asset_id" not in created.text and str(tmp_path) not in created.text
        fetched = client.get(
            f"/api/projects/{project_id}/joint-scene-reference-bundles/{payload['bundle_id']}"
        )
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["bundle"] == bundle
        image = client.get(payload["image_preview_url"])
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"
        assert image.content == (
            tmp_path / "media" / "input" / "foundation-primary.png"
        ).read_bytes()

        human = client.put(
            f"/api/projects/{project_id}/joint-scene-reference-bundles/{payload['bundle_id']}/human-inspection",
            json={"state": "accepted"},
        )
        assert human.status_code == 200, human.text
        assert human.json()["bundle"]["execution_ready"] is False
        for index, target in enumerate(bundle["targets"]):
            rights = client.put(
                f"/api/projects/{project_id}/joint-scene-reference-bundles/"
                f"{payload['bundle_id']}/targets/{target['target_id']}/rights",
                json={
                    "source_performer_authority": True,
                    "replacement_likeness_consent": True,
                    "license_reference": f"Signed release {index + 12}",
                    "reviewer_name": "Operator",
                    "state": "accepted",
                },
            )
            assert rights.status_code == 200, rights.text
        assert rights.json()["bundle"]["execution_ready"] is True
    assert _counts(store) == before
    assert not (store.root / "managed").exists()


def test_real_chrome_uploads_previews_and_reviews_joint_reference(tmp_path: Path) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    plan_record = CastingService(store).create_plan(
        _joint_plan(project_id, scene_id, values)
    )
    evidence_root = tmp_path / "browser-evidence"
    evidence_root.mkdir()
    browser_program = dedent(r'''
        import json, sys
        from pathlib import Path
        from playwright.sync_api import sync_playwright

        base_url, evidence_root, project_id, scene_id, image_path = sys.argv[1:]
        evidence_root = Path(evidence_root)
        posts, errors = [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1400})
            page.on("request", lambda request: posts.append(request.url)
                    if request.method == "POST" else None)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.locator("#advanced-studio > summary").click()
            page.wait_for_selector("#project-select", state="visible")
            page.select_option("#project-select", project_id)
            page.wait_for_function("() => window.M1UI.getState().scenes.length === 1")
            page.wait_for_selector(
                f"#m1-joint-scene-select option[value={scene_id}]", state="attached"
            )
            page.select_option("#m1-joint-scene-select", scene_id)
            page.evaluate("() => window.M1UI.refresh()")
            page.wait_for_function("() => window.M1UI.getState().jointPlans.length === 1")
            page.set_input_files("#m1-joint-reference", image_path)
            page.click("#m1-joint-bind")
            page.wait_for_function("() => Boolean(window.M1UI.getState().jointBundle)")
            page.wait_for_function("() => document.getElementById('m1-joint-preview').naturalWidth > 0")
            state = page.evaluate("() => window.M1UI.getState()")
            targets = state["jointBundle"]["targets"]
            assert [target["replacement_caption"] for target in targets] == [
                "left-person becomes a composed woman with long silver hair",
                "right-person becomes a tall man with short dark hair",
            ]
            page.click("#m1-joint-human-accept")
            page.wait_for_function(
                "() => window.M1UI.getState().jointBundle?.human_inspection_state === 'accepted'"
            )
            for index in range(len(targets)):
                row = page.locator("#m1-joint-targets > li").nth(index)
                row.locator("input[type=checkbox]").nth(0).check()
                row.locator("input[type=checkbox]").nth(1).check()
                row.locator("input[type=text]").nth(0).fill(f"Signed release {index + 12}")
                row.locator("input[type=text]").nth(1).fill("Operator")
                row.locator("select").select_option("accepted")
                row.locator("button").click()
                page.wait_for_function(
                    f"() => window.M1UI.getState().jointBundle?.rights_records[{index}]?.state === 'accepted'"
                )
            page.wait_for_function("() => window.M1UI.getState().jointBundle?.execution_ready === true")
            assert not [url for url in posts if "/attempts" in url or "/operations/" in url]
            joint_note = page.locator("#m1-joint-note").inner_text()
            assert "not automated" in joint_note and "semantic QC" in joint_note
            page.locator("#m1-joint-targets").screenshot(
                path=str(evidence_root / "joint-reference.png")
            )
            browser.close()
        (evidence_root / "browser.json").write_text(
            json.dumps({"posts": posts, "errors": errors}, indent=2), encoding="utf-8"
        )
    ''')
    before = _counts(store)
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log")
    server.start()
    try:
        result = subprocess.run(
            [sys.executable, "-", server.base_url, str(evidence_root), project_id,
             scene_id, str(tmp_path / "media" / "input" / "foundation-primary.png")],
            input=browser_program, text=True, timeout=120, capture_output=True,
            env={"PATH": os.environ["PATH"], "HOME": str(evidence_root), "TMPDIR": str(evidence_root)},
        )
        (evidence_root / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (evidence_root / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr
    finally:
        server.stop()
    evidence = json.loads((evidence_root / "browser.json").read_text(encoding="utf-8"))
    assert evidence["errors"] == []
    assert not [url for url in evidence["posts"] if "/attempts" in url]
    assert (evidence_root / "joint-reference.png").is_file()
    assert _counts(store) == before

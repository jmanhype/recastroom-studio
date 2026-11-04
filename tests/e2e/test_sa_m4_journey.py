#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""One real SA-M4 Chrome journey with restart and owner-gated qualification."""
from __future__ import annotations

import hashlib, json, shutil, sqlite3, subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from openjutsu.m1_types import FrameRange, ShotSpec
from openjutsu.native_camera import NativeCameraService
from openjutsu.sa_m4_render_qualification import evaluate_sa_m4_render_qualification
from openjutsu.scene_service import SceneService
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import FFPROBE, FoundationServer, free_loopback_port, generate_media, sha256_file


ROOT = Path(__file__).resolve().parents[2]
LIVE_RECEIPT = ROOT / "docs/evidence/sa-m4-live-camera/receipt.json"
EVIDENCE = ROOT / "docs/evidence/sa-m4-journey"
TABLES = ("operations", "attempts", "takes", "reviews", "selection_events", "edit_revisions", "exports", "provider_receipts")
VIEWPORT = {"x": 32, "y": 18, "width": 128, "height": 72, "output_width": 320, "output_height": 180}


def _counts(workspace: Path) -> tuple[int, ...]:
    database = f"file:{workspace / 'workspace.sqlite3'}?mode=ro"
    with sqlite3.connect(database, uri=True) as connection:
        return tuple(
            int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in TABLES
        )


def _dimensions(path: Path) -> tuple[int, int, int]:
    result = subprocess.run(
        [str(FFPROBE), "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,nb_read_frames", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    stream = json.loads(result.stdout)["streams"][0]
    return int(stream["width"]), int(stream["height"]), int(stream["nb_read_frames"])


def _fixture(root: Path) -> tuple[WorkspaceStore, str, str, Path, dict[str, Any]]:
    workspace = root / "workspace"
    store = WorkspaceStore(workspace)
    project = store.create_project("SA-M4 complete journey")
    media = generate_media(root / "input")
    with media["source"].open(mode="rb") as content:
        source = store.stage_asset(
            project.project_id, media["source"].name, content,
            role="source", protected=True,
        )
    scene = SceneService(store, ffprobe=str(FFPROBE)).confirm_shots(
        project.project_id, source.asset_id,
        (ShotSpec("camera", FrameRange(0, 24), "render"),),
    )
    facts = NativeCameraService(store, ffprobe=str(FFPROBE)).inspect(
        project.project_id, scene.id, "camera"
    )
    return store, project.project_id, scene.id, workspace, facts.model_dump(mode="json")


def _seal(payload: dict[str, Any]) -> None:
    content = dict(payload)
    content.pop("receipt_sha256", None)
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    payload["receipt_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _gate_variant(
    root: Path, name: str, mutate: Callable[[dict[str, Any]], None]
) -> dict[str, Any]:
    variant = root / "qualification" / name
    variant.mkdir(parents=True)
    shutil.copyfile(
        LIVE_RECEIPT.parent / "owner-authorization.json",
        variant / "owner-authorization.json",
    )
    artifact = b"recorded-sa-m4-qualification-artifact"
    (variant / "render.mp4").write_bytes(artifact)
    payload = json.loads(LIVE_RECEIPT.read_text(encoding="utf-8"))
    payload["artifact"] = {"filename": "render.mp4", "sha256": hashlib.sha256(artifact).hexdigest()}
    mutate(payload)
    _seal(payload)
    receipt = variant / "receipt.json"
    receipt.write_text(json.dumps(payload), encoding="utf-8")
    return evaluate_sa_m4_render_qualification(receipt)


def test_real_chrome_journey_restart_and_owner_gated_qualification(
    tmp_path: Path,
) -> None:
    _store, project_id, scene_id, workspace, source_facts = _fixture(tmp_path)
    evidence = EVIDENCE
    evidence.mkdir(parents=True, exist_ok=True)
    port = free_loopback_port()
    requests_seen: list[tuple[str, str]] = []
    page_errors: list[str] = []
    server = FoundationServer(port, workspace, evidence / "server-one.log")
    server.start()
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True, channel="chrome",
            args=["--no-first-run", "--no-default-browser-check"],
        )
        page = browser.new_page(
            viewport={"width": 1440, "height": 1200}, accept_downloads=True
        )
        page.on("request", lambda request: requests_seen.append((request.method, request.url)))
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(f"{server.base_url}/camera.html", wait_until="domcontentloaded")
        page.wait_for_function("() => Boolean(window.CameraStudio)")
        page.locator("#camera-project").select_option(project_id)
        page.locator("#camera-shot").select_option("camera")
        page.wait_for_function(
            "() => document.getElementById('camera-facts').textContent.includes('320×180 · 24 frames')"
        )
        assert "native_camera_transform" in page.locator("#camera-label").inner_text()
        assert "local_ffmpeg" in page.locator("#camera-label").inner_text()
        assert "is_3d=false" in page.locator("#camera-label").inner_text()
        assert "NOT 3D novel-view" in page.locator("#camera-label").inner_text()
        for key, value in VIEWPORT.items():
            page.locator(f"#camera-{key.replace('_', '-')}").fill(str(value))
        page.locator("#camera-rights").check()
        page.locator("#camera-preview").click()
        page.wait_for_function(
            "() => document.getElementById('camera-preview-video').videoWidth == 320"
        )
        page.locator("#camera-studio").screenshot(path=str(evidence / "facts-preview.png"))
        page.locator("#camera-submit").click()
        page.wait_for_function(
            "() => document.getElementById('camera-status').textContent.includes('Transform completed')"
        )
        page.wait_for_function(
            "() => document.getElementById('camera-comparison-video').videoWidth == 640"
        )
        take_id, output_sha256 = page.evaluate("() => { const s = window.CameraStudio.getState(); return [s.candidateTakeId, s.takes.at(-1).output.sha256]; }")
        page.fill("#camera-review-note", "Human reviewed the complete camera journey in Chrome.")
        page.locator("#camera-review").click()
        page.wait_for_function(
            "() => document.getElementById('camera-status').textContent.includes('Keeper review appended')"
        )
        page.locator("#camera-select").click()
        page.wait_for_function(
            "() => document.getElementById('camera-status').textContent.includes('Selected keeper')"
        )
        page.locator("#camera-export").click()
        page.wait_for_function(
            "() => document.getElementById('camera-status').textContent.includes('Fixed export')"
        )
        export = page.evaluate("() => window.CameraStudio.getState().exportRecord")
        with page.expect_download() as download:
            page.locator("#camera-download").click()
        download.value.save_as(str(evidence / "fixed-edit.mp4"))
        assert _dimensions(evidence / "fixed-edit.mp4") == (320, 180, 24)
        assert sha256_file(evidence / "fixed-edit.mp4") == export["sha256"]
        page.locator("#camera-studio").screenshot(path=str(evidence / "fixed-edit.png"))

        server.stop()
        database_before_restart = sha256_file(workspace / "workspace.sqlite3")
        server = FoundationServer(port, workspace, evidence / "server-two.log")
        server.start()
        page.goto(f"{server.base_url}/camera.html", wait_until="domcontentloaded")
        page.wait_for_function("() => Boolean(window.CameraStudio)")
        page.locator("#camera-project").select_option(project_id)
        page.locator("#camera-shot").select_option("camera")
        page.wait_for_function(
            "id => document.getElementById('camera-take-facts').textContent.includes(id)",
            arg=take_id,
        )
        assert "Explicit keeper" in page.locator("#camera-take-facts").inner_text()
        assert "revision 1" in page.locator("#camera-facts").inner_text()
        page.locator("#camera-studio").screenshot(path=str(evidence / "restart.png"))
        assert sha256_file(workspace / "workspace.sqlite3") == database_before_restart
        browser.close()
    server.stop()

    assert page_errors == []
    assert not any(urlsplit(url).scheme in {"http", "https"} and urlsplit(url).hostname != "127.0.0.1" for _method, url in requests_seen)
    assert sum(method == "POST" and url.endswith("/native-cameras") for method, url in requests_seen) == 1

    reopened = WorkspaceStore(workspace)
    take = reopened.get_take(project_id, take_id)
    operation = reopened.get_operation(project_id, take.operation_id)
    review = reopened.list_reviews(take_id)[-1]
    selection = reopened.list_selections(project_id, scene_id, "camera")[-1]
    persisted_export = reopened.get_export(project_id, export["id"])
    assert take.output.sha256 == output_sha256
    assert export["sha256"] == sha256_file(evidence / "fixed-edit.mp4")
    assert persisted_export.sha256 == export["sha256"]
    assert operation.fingerprint
    assert _counts(workspace) == (1, 1, 1, 1, 1, 1, 1, 0)

    gate_results = {
        "owner_authorization_missing": _gate_variant(
            tmp_path, "owner-missing", lambda payload: payload.pop("authorization")
        ),
        "render_output_missing": _gate_variant(
            tmp_path, "render-missing", lambda payload: payload.update(artifact=None)
        ),
        "spend_unknown": _gate_variant(
            tmp_path, "spend-unknown",
            lambda payload: payload.update(spend={"status": "unknown"}),
        ),
        "spend_over_cap": _gate_variant(
            tmp_path, "spend-over-cap",
            lambda payload: payload.update(
                balance={"status": "recorded", "before_cents": 16, "after_cents": 0},
                spend={"status": "recorded", "cents": 16},
            ),
        ),
    }
    expected = {
        "owner_authorization_missing": ("OWNER_BLOCKED", ["owner_authorization_missing"]),
        "render_output_missing": ("OWNER_BLOCKED", ["render_artifact_missing"]),
        "spend_unknown": ("FAIL", ["spend_unknown"]),
        "spend_over_cap": ("FAIL", ["spend_over_cap"]),
    }
    for name, (status, reasons) in expected.items():
        assert gate_results[name]["status"] == status
        assert gate_results[name]["reasons"] == reasons
        assert gate_results[name]["provider_calls"] == 0
        assert gate_results[name]["network_calls"] == 0
        assert gate_results[name]["evaluator_performed_render"] is False
        assert gate_results[name]["claims"]["three_d_capability"] is False

    receipt = {
        "schema_version": 1, "scope": "complete_sa_m4_camera_journey",
        "browser_journey": "PASS", "labels": list(source_facts["labels"]),
        "project_id": project_id, "scene_revision_id": scene_id, "shot_id": "camera",
        "operation_id": operation.id, "operation_fingerprint": operation.fingerprint,
        "take_id": take_id, "output_sha256": take.output.sha256,
        "review_verdict": review.verdict.value, "selection_revision": selection.revision,
        "export_sha256": export["sha256"],
        "download_sha256": sha256_file(evidence / "fixed-edit.mp4"),
        "database_sha256_before_restart": database_before_restart,
        "database_sha256_after_restart": sha256_file(workspace / "workspace.sqlite3"),
        "counts": dict(zip(TABLES, _counts(workspace))),
        "requests": {"total": len(requests_seen), "all_loopback": True,
                     "native_camera_post_count": 1, "provider_calls": 0},
        "server_processes": 2, "server_restart": "PASS",
        "qualification_gate": gate_results,
        "qualification_boundary": {
            "owner_authorization_artifact": "present",
            "owner_authorized_render_artifact": "missing_from_clean_checkout",
            "local_transform_is_live_render": False,
            "three_d_capability_claimed": False,
        },
    }
    (evidence / "browser-evidence.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    public_evidence = (evidence / "browser-evidence.json").read_text(encoding="utf-8")
    assert "/Users/" not in public_evidence and "COMFY_API_KEY" not in public_evidence

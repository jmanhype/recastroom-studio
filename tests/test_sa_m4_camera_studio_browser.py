#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real SA-M4 Chrome camera compare/review/edit and restart proof."""
from __future__ import annotations
import hashlib, json, sqlite3, subprocess
from pathlib import Path
from urllib.parse import urlsplit
from openjutsu.m1_types import FrameRange, ShotSpec
from openjutsu.scene_service import SceneService
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import FFMPEG, FFPROBE, FoundationServer, free_loopback_port, generate_media, sha256_file

ROOT = Path(__file__).resolve().parents[1]
TABLES = ("operations", "attempts", "takes", "reviews", "selection_events", "edit_revisions", "exports", "provider_receipts")
VIEWPORT = {"x": 32, "y": 18, "width": 128, "height": 72, "output_width": 320, "output_height": 180}

def counts(workspace: Path) -> tuple[int, ...]:
    with sqlite3.connect(f"file:{workspace / 'workspace.sqlite3'}?mode=ro", uri=True) as db:
        return tuple(int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in TABLES)

def dimensions(path: Path) -> tuple[int, int, int]:
    raw = subprocess.run([str(FFPROBE), "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries", "stream=width,height,nb_read_frames", "-of", "json", str(path)], check=True, capture_output=True, text=True).stdout
    stream = json.loads(raw)["streams"][0]
    return int(stream["width"]), int(stream["height"]), int(stream["nb_read_frames"])

def fixture(root: Path) -> tuple[WorkspaceStore, str, str, Path]:
    workspace = root / "workspace"; store = WorkspaceStore(workspace)
    project = store.create_project("SA-M4 camera browser")
    media = generate_media(root / "input")
    with media["source"].open("rb") as content:
        source = store.stage_asset(project.project_id, media["source"].name, content, role="source", protected=True)
    scene = SceneService(store, ffprobe=str(FFPROBE)).confirm_shots(project.project_id, source.asset_id, (
        ShotSpec("camera", FrameRange(0, 12), "render"), ShotSpec("pass", FrameRange(12, 24), "pass_through"),
    ))
    return store, project.project_id, scene.id, workspace

def test_real_chrome_camera_compare_review_edit_download_and_restart(tmp_path: Path) -> None:
    _store, project_id, scene_id, workspace = fixture(tmp_path)
    assert counts(workspace) == (0, 0, 0, 0, 0, 0, 0, 0)
    evidence = ROOT / "docs/evidence/sa-m4-camera-studio"; evidence.mkdir(parents=True, exist_ok=True)
    port, requests_seen, errors = free_loopback_port(), [], []
    server = FoundationServer(port, workspace, evidence / "server-one.log"); server.start()
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, channel="chrome", args=["--no-first-run", "--no-default-browser-check"])
        page = browser.new_page(viewport={"width": 1440, "height": 1200}, accept_downloads=True)
        page.on("request", lambda request: requests_seen.append((request.method, request.url)))
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"{server.base_url}/camera.html", wait_until="domcontentloaded")
        page.wait_for_function("() => Boolean(window.CameraStudio)")
        page.locator("#camera-project").select_option(project_id)
        page.wait_for_function("() => document.getElementById('camera-facts').textContent.includes('320×180')")
        assert "native_camera_transform" in page.locator("#camera-label").inner_text()
        assert "local_ffmpeg" in page.locator("#camera-label").inner_text() and "NOT 3D novel-view" in page.locator("#camera-label").inner_text()
        page.locator("#camera-preview").click(); page.wait_for_function("() => document.getElementById('camera-status').textContent.includes('permission')")
        for key, value in VIEWPORT.items(): page.locator(f"#camera-{key.replace('_', '-')}").fill(str(value))
        page.locator("#camera-rights").check()
        page.locator("#camera-x").fill("193"); page.locator("#camera-preview").click()
        page.wait_for_function("() => document.getElementById('camera-status').textContent.includes('geometry is invalid')")
        page.locator("#camera-studio").screenshot(path=str(evidence / "invalid-geometry.png"))
        assert counts(workspace) == (0, 0, 0, 0, 0, 0, 0, 0)
        page.locator("#camera-x").fill("32"); page.locator("#camera-preview").click()
        page.wait_for_function("() => document.getElementById('camera-preview-video').videoWidth == 320")
        page.locator("#camera-studio").screenshot(path=str(evidence / "facts-preview.png"))
        page.evaluate("take => window.CameraStudio.select(take, 0)", arg="missing-camera-take")
        page.wait_for_function("() => document.getElementById('camera-status').textContent.includes('Selection refused')")
        page.locator("#camera-shot").select_option("pass")
        page.wait_for_function("() => document.getElementById('camera-status').textContent.includes('Camera facts refused')")
        page.locator("#camera-studio").screenshot(path=str(evidence / "scope-mismatch.png"))
        assert page.locator("#camera-select").is_disabled() and page.locator("#camera-export").is_disabled()
        assert counts(workspace) == (0, 0, 0, 0, 0, 0, 0, 0)
        page.locator("#camera-shot").select_option("camera")
        page.wait_for_function("() => document.getElementById('camera-facts').textContent.includes('320×180')")
        page.locator("#camera-submit").click()
        page.wait_for_function("() => document.getElementById('camera-status').textContent.includes('Transform completed')")
        page.wait_for_function("() => document.getElementById('camera-comparison-video').videoWidth == 640")
        assert page.locator("#camera-comparison-video").get_attribute("src").endswith("/comparison")
        take = page.evaluate("() => window.CameraStudio.getState().candidateTakeId")
        page.evaluate("take => window.CameraStudio.select(take, 0)", arg=take)
        page.wait_for_function("() => document.getElementById('camera-status').textContent.includes('keeper review')")
        page.locator("#camera-studio").screenshot(path=str(evidence / "unreviewed-refusal.png"))
        page.fill("#camera-review-note", "Human reviewed the camera comparison in Chrome."); page.locator("#camera-review").click()
        page.wait_for_function("() => document.getElementById('camera-status').textContent.includes('Keeper review appended')")
        page.locator("#camera-select").click(); page.wait_for_function("() => document.getElementById('camera-status').textContent.includes('Selected keeper')")
        page.evaluate("take => window.CameraStudio.select(take, 0)", arg=take)
        page.wait_for_function("() => document.getElementById('camera-status').textContent.includes('Selection refused')")
        page.locator("#camera-studio").screenshot(path=str(evidence / "stale-selection.png"))
        assert counts(workspace)[4:] == (1, 0, 0, 0)
        page.locator("#camera-export").click()
        page.wait_for_function("() => document.getElementById('camera-status').textContent.includes('Fixed export')")
        export = page.evaluate("() => window.CameraStudio.getState().exportRecord")
        with page.expect_download() as download: page.locator("#camera-download").click()
        download.value.save_as(str(evidence / "fixed-edit.mp4"))
        assert dimensions(evidence / "fixed-edit.mp4") == (320, 180, 12)
        assert sha256_file(evidence / "fixed-edit.mp4") == export["sha256"]
        page.locator("#camera-studio").screenshot(path=str(evidence / "fixed-edit.png"))
        server.stop()
        database_before = sha256_file(workspace / "workspace.sqlite3")
        server = FoundationServer(port, workspace, evidence / "server-two.log"); server.start()
        page.goto(f"{server.base_url}/camera.html", wait_until="domcontentloaded")
        page.wait_for_function("() => Boolean(window.CameraStudio)")
        page.locator("#camera-project").select_option(project_id)
        page.wait_for_function("id => document.getElementById('camera-take-facts').textContent.includes(id)", arg=take)
        assert "revision 1" in page.locator("#camera-facts").inner_text()
        page.locator("#camera-studio").screenshot(path=str(evidence / "restart.png"))
        assert sha256_file(workspace / "workspace.sqlite3") == database_before
        browser.close()
    server.stop()
    assert errors == []
    assert not any(
        urlsplit(url).scheme in {"http", "https"} and urlsplit(url).hostname != "127.0.0.1"
        for _method, url in requests_seen
    )
    assert sum(method == "POST" and url.endswith("/native-cameras") for method, url in requests_seen) == 1
    reopen = WorkspaceStore(workspace); persisted = reopen.get_export(project_id, export["id"])
    persisted_take = reopen.get_take(project_id, take)
    persisted_operation = reopen.get_operation(project_id, persisted_take.operation_id)
    persisted_review = reopen.list_reviews(take)[-1]
    persisted_selection = reopen.list_selections(project_id, scene_id, "camera")[-1]
    assert persisted.sha256 == export["sha256"] == sha256_file(evidence / "fixed-edit.mp4")
    assert counts(workspace) == (1, 1, 1, 1, 1, 1, 1, 0)
    assert reopen.get_take(project_id, take).output.frame_count == 12
    subprocess.run([str(FFMPEG), "-y", "-i", str(evidence / "facts-preview.png"), "-i", str(evidence / "scope-mismatch.png"), "-i", str(evidence / "fixed-edit.png"), "-i", str(evidence / "restart.png"), "-filter_complex", "[0:v]scale=720:600[a];[1:v]scale=720:600[b];[2:v]scale=720:600[c];[3:v]scale=720:600[d];[a][b]hstack[top];[c][d]hstack[bottom];[top][bottom]vstack", str(evidence / "contact-sheet.png")], check=True, capture_output=True)
    for name in ("invalid-geometry.png", "unreviewed-refusal.png", "stale-selection.png"):
        (evidence / name).unlink()
    receipt = {"schema_version": 1, "scope": "original_sa_m4_camera_browser", "labels": ["native_camera_transform", "local_ffmpeg", "is_3d=false", "NOT 3D novel-view"], "project_id": project_id, "scene_revision_id": scene_id, "operation_id": persisted_operation.id, "operation_fingerprint": persisted_operation.fingerprint, "take_id": take, "output_sha256": persisted_take.output.sha256, "review_id": persisted_review.id, "review_verdict": persisted_review.verdict.value, "selection_take_id": persisted_selection.take_id, "selection_revision": persisted_selection.revision, "export_id": persisted.id, "export_sha256": export["sha256"], "download_sha256": sha256_file(evidence / "fixed-edit.mp4"), "download_bytes": (evidence / "fixed-edit.mp4").stat().st_size, "contact_sheet_sha256": sha256_file(evidence / "contact-sheet.png"), "database_sha256_before_restart": database_before, "database_sha256_after_restart": sha256_file(workspace / "workspace.sqlite3"), "counts": dict(zip(TABLES, counts(workspace))), "request_count": len(requests_seen), "native_camera_post_count": 1, "server_processes": 2, "spend": "none"}
    (evidence / "browser-evidence.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    assert "/Users/" not in (evidence / "browser-evidence.json").read_text()

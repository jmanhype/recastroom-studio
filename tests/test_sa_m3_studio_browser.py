#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real Chrome, loopback HTTP, SQLite, FFmpeg, download, and restart proof."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from textwrap import dedent

from openjutsu.m1_types import AttemptState, FrameRange, ShotSpec
from openjutsu.native_effect import NATIVE_EFFECT_MANIFEST
from openjutsu.recipe_manifest_service import RecipeManifestService
from openjutsu.recipe_package_service import RecipePackageService
from openjutsu.scene_service import SceneService
from openjutsu.timeline_service import TimelineService
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import FFPROBE, generate_media, sha256_file


ROOT = Path(__file__).resolve().parents[1]
COUNT_TABLES = (
    "operations", "attempts", "takes", "reviews", "selection_events",
    "edit_revisions", "exports", "provider_receipts",
)


def _counts(workspace: Path) -> tuple[int, ...]:
    database = workspace / "workspace.sqlite3"
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
        return tuple(int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                     for table in COUNT_TABLES)


def _fixture(root: Path) -> tuple[WorkspaceStore, str, str, Path]:
    workspace = root / "workspace"
    store = WorkspaceStore(workspace)
    owner = store.create_project("Native recipe owner")
    RecipeManifestService(store).save(owner.project_id, NATIVE_EFFECT_MANIFEST)
    package = RecipePackageService(store).export_package(
        owner.project_id,
        NATIVE_EFFECT_MANIFEST.recipe_id,
        NATIVE_EFFECT_MANIFEST.version,
        owner_approved=True,
        source="Owner project",
        license="MIT",
        wording="Owner-approved private transfer without workspace facts.",
    )
    project = store.create_project("SA-M3 studio review")
    media = generate_media(root / "input")
    with media["source"].open(mode="rb") as content:
        source = store.stage_asset(
            project.project_id, media["source"].name, content,
            role="source", protected=True,
        )
    scene = SceneService(store, ffprobe=str(FFPROBE)).confirm_shots(
        project.project_id, source.asset_id,
        (ShotSpec("all-native", FrameRange(0, 24), "render"),),
    )
    RecipePackageService(store).import_package(project.project_id, package)
    return store, project.project_id, scene.id, workspace


def test_real_chrome_reviews_native_take_downloads_matching_edit_and_restarts(tmp_path: Path) -> None:
    store, project_id, scene_id, workspace = _fixture(tmp_path)
    baseline = _counts(workspace)
    assert baseline == (0, 0, 0, 0, 0, 0, 0, 0)
    evidence_root = ROOT / "docs/evidence/sa-m3-studio"
    evidence_root.mkdir(parents=True, exist_ok=True)
    program = dedent(r'''
        import hashlib
        import json
        from pathlib import Path
        import sqlite3
        import sys
        from urllib.parse import urlsplit

        from playwright.sync_api import sync_playwright
        from tools.foundation_runtime import FoundationServer, free_loopback_port

        workspace, evidence_root, project_id, baseline_text = sys.argv[1:]
        workspace = Path(workspace)
        evidence_root = Path(evidence_root)
        baseline = tuple(int(item) for item in baseline_text.split(","))
        tables = ("operations", "attempts", "takes", "reviews", "selection_events",
                  "edit_revisions", "exports", "provider_receipts")

        def counts():
            database = workspace / "workspace.sqlite3"
            with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
                return tuple(int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                             for table in tables)

        requests = []
        errors = []
        def observed(request):
            requests.append({"method": request.method, "url": request.url})
        def failed(error):
            errors.append(str(error))

        server = FoundationServer(
            free_loopback_port(), workspace, evidence_root / "server-one.log",
            test_lifespan="off",
        )
        server.start()
        receipt = {"schema_version": 1, "scope": "original_sa_m3_studio"}
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel="chrome")
                page = browser.new_page(viewport={"width": 1440, "height": 1600})
                page.on("request", observed)
                page.on("pageerror", failed)
                page.route("**/recipe_packages.js*", lambda route: route.abort())
                page.goto(server.base_url, wait_until="domcontentloaded")
                page.wait_for_function("() => Boolean(window.StudioUI && window.ProductionDesk)")
                page.evaluate("() => window.StudioUI.finishWalkthrough()")
                page.evaluate(
                    "project => { delete window.RecipePackagesUI; window.ProductionDesk.render(project); }",
                    arg=project_id,
                )
                page.wait_for_function(
                    "() => document.getElementById('desk-recipe').options.length > 1"
                )
                page.locator("#desk-recipe").select_option("native-whole-frame")
                page.wait_for_function("() => !document.getElementById('desk-native-controls').hidden")
                page.locator("#desk-scene").select_option(index=1)
                page.wait_for_function("() => document.getElementById('desk-shot').options.length > 1")
                page.locator("#desk-shot").select_option("all-native")
                page.locator("#desk-source").select_option(index=1)
                page.locator("#desk-native-preset").select_option("warm_film")
                page.locator("#desk-runtime-label").scroll_into_view_if_needed()
                runtime_label = page.locator("#desk-runtime-label").inner_text()
                assert "LOCAL FFMPEG" in runtime_label
                assert "NO MODEL" in runtime_label and "NO PROVIDER" in runtime_label and "NO GPU" in runtime_label

                page.locator("#desk-native-check").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('rights_not_attested')"
                )
                assert page.locator("#desk-native-run").is_disabled()
                page.locator("#desk-rights").check()
                page.locator("#desk-native-check").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('region_mismatch')"
                )
                assert page.locator("#desk-native-run").is_disabled()
                refusal_counts = counts()
                assert refusal_counts == baseline
                page.locator("#production-desk").screenshot(path=str(evidence_root / "refusal.png"))

                page.locator("#desk-region-full").click()
                assert page.locator("#desk-region-width").get_attribute("max") == "320"
                assert page.locator("#desk-region-height").get_attribute("max") == "180"
                page.locator("#desk-native-check").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-readiness').textContent.includes('Ready')"
                    + " && document.getElementById('desk-runtime-label').textContent.includes('LOCAL FFMPEG')"
                )
                ready_dom = page.locator("#desk-readiness").inner_text()
                assert "320×180" in ready_dom

                request_count_before_stale = len(requests)
                page.locator("#desk-region-width").fill("319")
                page.wait_for_function(
                    "() => document.getElementById('desk-readiness').textContent.includes('Stale / refused')"
                )
                assert page.locator("#desk-native-run").is_disabled()
                assert len(requests) == request_count_before_stale
                page.locator("#production-desk").screenshot(path=str(evidence_root / "stale-refusal.png"))
                page.locator("#desk-region-full").click()

                page.locator("#desk-native-run").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Native FFmpeg effect completed')"
                )
                page.wait_for_function(
                    "() => { const video = document.getElementById('desk-comparison'); "
                    "return !video.hidden && video.readyState >= 1 && video.videoWidth > 0; }"
                )
                take = page.evaluate("() => window.ProductionDesk.getState().nativeTake")
                comparison = page.locator("#desk-comparison")
                assert comparison.get_attribute("src").endswith(f"/takes/{take['id']}/comparison")
                geometry = page.evaluate(
                    "() => ({width: document.getElementById('desk-comparison').videoWidth, "
                    "height: document.getElementById('desk-comparison').videoHeight})"
                )
                assert geometry == {"width": 640, "height": 180}
                page.locator("#production-desk").screenshot(path=str(evidence_root / "native-comparison.png"))

                assert page.locator("#desk-select").is_disabled()
                assert page.locator("#desk-select-candidate").is_disabled()
                request_count_before_unreviewed = len(requests)
                page.locator("#desk-select-candidate").dispatch_event("click")
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes("
                    "'Selection refused: append a keeper review')"
                )
                assert len(requests) == request_count_before_unreviewed
                service_refusals = page.evaluate(
                    """async take => {
                        const selection = await fetch(
                            `/api/projects/${take.project_id}/scene-revisions/`
                              + `${take.scene_revision_id}/shots/${take.shot_id}/selection`,
                            {
                              method: 'PUT',
                              headers: {'Content-Type': 'application/json'},
                              body: JSON.stringify({
                                take_id: take.id,
                                expected_revision: 0,
                              }),
                            },
                        );
                        const selection_detail = (await selection.json()).detail;
                        const edit = await fetch(
                            `/api/projects/${take.project_id}/edit-revisions`,
                            {
                              method: 'POST',
                              headers: {'Content-Type': 'application/json'},
                              body: JSON.stringify({
                                scene_revision_id: take.scene_revision_id,
                                audio: 'source_edit_map',
                                items: [{
                                  shot_id: take.shot_id,
                                  take_id: take.id,
                                  source_range: {start: 0, end: 24},
                                  decoder_keep: null,
                                  timeline_range: {start: 0, end: 24},
                                }],
                              }),
                            },
                        );
                        const edit_detail = (await edit.json()).detail;
                        return {
                          selection_status: selection.status,
                          selection_detail,
                          edit_status: edit.status,
                          edit_detail,
                        };
                    }""",
                    arg=take,
                )
                assert service_refusals["selection_status"] == 422
                assert "explicit keeper review" in service_refusals["selection_detail"]
                assert service_refusals["edit_status"] == 422
                assert "explicit keeper review" in service_refusals["edit_detail"]
                unreviewed_refusal_counts = counts()
                assert unreviewed_refusal_counts[3] == 0
                assert unreviewed_refusal_counts[4:] == (0, 0, 0, 0)
                page.locator("#production-desk").screenshot(
                    path=str(evidence_root / "unreviewed-selection-refusal.png")
                )
                page.fill("#desk-review-note", "Human reviewed the local FFmpeg comparison in Chrome.")
                page.locator("#desk-review").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Keeper review appended')"
                )
                page.locator("#desk-select").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Selected keeper')"
                )
                page.locator("#desk-export").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Fixed export')"
                )
                export = page.evaluate("() => window.ProductionDesk.getState().exportRecord")
                with page.expect_download() as download:
                    page.locator("#desk-download").click()
                download.value.save_as(str(evidence_root / "fixed-edit.mp4"))
                downloaded = (evidence_root / "fixed-edit.mp4").read_bytes()
                downloaded_sha256 = hashlib.sha256(downloaded).hexdigest()
                assert downloaded_sha256 == export["sha256"]
                page.locator("#production-desk").screenshot(path=str(evidence_root / "fixed-edit.png"))
                selected_before_restart = page.evaluate(
                    "() => window.ProductionDesk.getState().selectedTakeId"
                )
                browser.close()

            server.stop()
            server = FoundationServer(
                free_loopback_port(), workspace, evidence_root / "server-two.log",
                test_lifespan="off",
            )
            server.start()
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel="chrome")
                page = browser.new_page(viewport={"width": 1440, "height": 1600})
                page.on("request", observed)
                page.on("pageerror", failed)
                page.goto(server.base_url, wait_until="domcontentloaded")
                page.wait_for_function("() => Boolean(window.StudioUI && window.ProductionDesk)")
                page.evaluate("() => window.StudioUI.finishWalkthrough()")
                page.evaluate(
                    "project => { delete window.RecipePackagesUI; window.ProductionDesk.reload(project); }",
                    arg=project_id,
                )
                page.wait_for_function(
                    "() => document.getElementById('desk-recipe').options.length > 1"
                )
                page.locator("#desk-recipe").select_option("native-whole-frame")
                page.wait_for_function(
                    "() => document.getElementById('desk-native-facts').textContent.includes('Local FFmpeg worker')"
                )
                page.locator("#desk-scene").select_option(index=1)
                page.locator("#desk-shot").select_option("all-native")
                page.wait_for_function(
                    "id => document.getElementById('desk-native-facts').textContent.includes(id)",
                    arg=selected_before_restart,
                )
                page.locator("#production-desk").screenshot(path=str(evidence_root / "restart.png"))
                browser.close()
        finally:
            server.stop()

        assert errors == []
        assert all(urlsplit(item["url"]).scheme == "http" and urlsplit(item["url"]).hostname == "127.0.0.1"
                   for item in requests)
        posts = [item for item in requests if item["method"] == "POST"]
        native_posts = [item for item in posts if item["url"].endswith("/native-effects")]
        assert len(native_posts) == 1
        assert not any(item["method"] == "POST" and "/attempts" in item["url"] for item in requests)
        methods = {}
        for item in requests:
            methods[item["method"]] = methods.get(item["method"], 0) + 1
        receipt.update({
            "project_id": project_id,
            "requests": {
                "total": len(requests), "methods": methods, "all_loopback": True,
                "comparison_get_count": sum(
                    item["method"] == "GET" and "/comparison" in item["url"]
                    for item in requests
                ),
                "artifact_download_count": sum(
                    item["method"] == "GET" and "/artifact" in item["url"]
                    for item in requests
                ),
            },
            "post_count": len(posts),
            "native_effect_post_count": len(native_posts),
            "refusal_counts": dict(zip(tables, refusal_counts)),
            "take": take,
            "export": export,
            "download_path": "fixed-edit.mp4",
            "download_bytes": len(downloaded),
            "download_sha256": downloaded_sha256,
            "selected_before_restart": selected_before_restart,
            "unreviewed_refusals": {
                "alternate_button_disabled": True,
                "alternate_click_sent_request": False,
                "selection_status": service_refusals["selection_status"],
                "edit_status": service_refusals["edit_status"],
                "counts": dict(zip(tables, unreviewed_refusal_counts)),
            },
            "server_processes": 2,
            "spend": {
                "external_http_requests": 0,
                "charge_bearing_attempts": 0,
                "provider_receipts": 0,
                "external_account_credentials_used": 0,
            },
        })
        (evidence_root / "browser-evidence.json").write_text(
            json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    ''')
    result = subprocess.run(
        [sys.executable, "-", str(workspace), str(evidence_root), project_id,
         ",".join(str(item) for item in baseline)],
        input=program, text=True, timeout=240, capture_output=True,
        env={"PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
             "HOME": str(tmp_path), "TMPDIR": str(tmp_path)},
    )
    (evidence_root / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (evidence_root / "stderr.log").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stderr

    receipt = json.loads((evidence_root / "browser-evidence.json").read_text(encoding="utf-8"))
    assert receipt["download_sha256"] == receipt["export"]["sha256"]
    assert sha256_file(evidence_root / "fixed-edit.mp4") == receipt["export"]["sha256"]
    assert _counts(workspace) == (1, 1, 1, 1, 1, 1, 1, 0)
    reopened = WorkspaceStore(workspace)
    attempt = reopened.list_attempts(project_id)[0]
    assert attempt.state is AttemptState.COMPLETED and attempt.provider_id is None
    snapshot = TimelineService(reopened).snapshot(project_id, scene_id)
    assert snapshot.shots[0].candidate_count == 1
    assert snapshot.shots[0].selected_take_id == receipt["take"]["id"]
    take = reopened.get_take(project_id, receipt["take"]["id"])
    assert hashlib.sha256(
        reopened.resolve_asset(take.output.asset_id).path.read_bytes()
    ).hexdigest() == take.output.sha256
    for name in ("refusal.png", "stale-refusal.png", "native-comparison.png",
                 "unreviewed-selection-refusal.png", "fixed-edit.png", "restart.png"):
        assert (evidence_root / name).is_file()
    public_evidence = json.dumps(receipt)
    assert "/Users/" not in public_evidence and "COMFY_API_KEY" not in public_evidence

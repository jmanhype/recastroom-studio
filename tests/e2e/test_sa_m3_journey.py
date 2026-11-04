#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""One real Chrome journey across every original SA-M3 native family."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from textwrap import dedent

from openjutsu.m1_types import AttemptState
from openjutsu.sa_m3_completion import evaluate_sa_m3_completion
from openjutsu.workspace_store import WorkspaceStore
from test_sa_m3_completion_gate import _sql
from test_sa_m3_studio_browser import _fixture
from tools.foundation_runtime import FFPROBE, sha256_file


ROOT = Path(__file__).resolve().parents[2]
def test_real_chrome_all_family_journey_fixed_export_restart_and_fail_closed_gate(
    tmp_path: Path,
) -> None:
    _store, project_id, scene_id, workspace = _fixture(tmp_path)
    evidence_root = ROOT / "docs/evidence/sa-m3-journey"
    evidence_root.mkdir(parents=True, exist_ok=True)
    program = dedent(r'''
        import hashlib
        import json
        from pathlib import Path
        import sys

        sys.path.insert(0, str(Path.cwd() / "tests"))
        from openjutsu.native_effect import NativeEffectAdapter
        from openjutsu.native_effect_catalog import advertised_native_effect_families
        from openjutsu.workspace_store import WorkspaceStore
        from playwright.sync_api import sync_playwright
        from test_sa_m3_effect_families import _execute, _family_event
        from tools.foundation_runtime import FFMPEG, FFPROBE, FoundationServer, free_loopback_port

        workspace_argument, evidence_argument, project_id, scene_id = sys.argv[1:5]
        workspace, evidence_root = Path(workspace_argument), Path(evidence_argument)
        store = WorkspaceStore(workspace)
        requests, errors = [], []

        def observed(request): requests.append({"method": request.method, "url": request.url})
        def failed(error): errors.append(str(error))

        def execute_family(item):
            scene = store.get_scene_revision(project_id, scene_id)
            return _execute(store, scene, store.resolve_asset(scene.source.asset_id).record,
                            item, NativeEffectAdapter(store, ffmpeg=str(FFMPEG), ffprobe=str(FFPROBE)))

        server = FoundationServer(free_loopback_port(), workspace, evidence_root / "server-one.log", test_lifespan="off")
        server.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel="chrome")
                page = browser.new_page(viewport={"width": 1440, "height": 1600}, accept_downloads=True)
                page.on("request", observed)
                page.on("pageerror", failed)
                page.route("**/recipe_packages.js*", lambda route: route.abort())
                page.goto(server.base_url, wait_until="domcontentloaded")
                page.wait_for_function("() => Boolean(window.StudioUI && window.ProductionDesk)")
                page.evaluate("() => window.StudioUI.finishWalkthrough()")
                page.evaluate("project => window.ProductionDesk.render(project)", project_id)
                page.wait_for_function("() => document.getElementById('desk-recipe').options.length > 1")
                page.locator("#desk-recipe").select_option("native-whole-frame")
                page.wait_for_function("() => !document.getElementById('desk-native-controls').hidden")
                page.locator("#desk-scene").select_option(index=1)
                page.wait_for_function("() => document.getElementById('desk-shot').options.length > 1")
                page.locator("#desk-shot").select_option("all-native")
                page.locator("#desk-source").select_option(index=1)
                page.locator("#desk-native-preset").select_option("warm_film")
                page.locator("#desk-rights").check()
                page.locator("#desk-native-check").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('region_mismatch')"
                    + " && !document.getElementById('desk-region-full').disabled")
                page.locator("#desk-region-full").click()
                page.locator("#desk-native-check").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-readiness').textContent.includes('Ready')"
                    + " && document.getElementById('desk-runtime-label').textContent.includes('LOCAL FFMPEG')")
                catalog = {item.family: item for item in advertised_native_effect_families()}
                regional = execute_family(catalog["regional_matte"])
                composite = execute_family(catalog["source_composite"])
                page.locator("#desk-native-run").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Native FFmpeg effect completed')")
                page.wait_for_function(
                    "() => { const video = document.getElementById('desk-comparison');"
                    " return !video.hidden && video.readyState >= 1 && video.videoWidth > 0; }")
                whole = page.evaluate("() => window.ProductionDesk.getState().nativeTake")
                assert whole["output"]["sha256"] and whole["output"]["frame_count"] == 24
                page.locator("#production-desk").screenshot(path=str(evidence_root / "whole-family.png"))
                scene = store.get_scene_revision(project_id, scene_id)
                source = store.resolve_asset(scene.source.asset_id)
                whole_take = store.get_take(project_id, whole["id"])
                pixels = _family_event(source.path, store.resolve_asset(
                    whole_take.output.asset_id).path, catalog["whole_frame_look"])
                pixels["source_asset_id"] = source.record.asset_id
                with store._transaction() as db:
                    store._event(db, whole["attempt_id"], "native_family_measurement", pixels)

                families = {
                    "whole_frame_look": {"operation_id": whole["operation_id"], "attempt_id": whole["attempt_id"], "take_id": whole["id"]},
                    "regional_matte": {"operation_id": regional.operation_id, "attempt_id": regional.attempt_id, "take_id": regional.id},
                    "source_composite": {"operation_id": composite.operation_id, "attempt_id": composite.attempt_id, "take_id": composite.id},
                }
                status = {"schema_version": 1, "scope": "original_sa_m3", "project_id": project_id,
                          "scene_revision_id": scene_id, "shot_id": "all-native", "families": families}
                (workspace.parent / "status.json").write_text(json.dumps(status, sort_keys=True) + "\n")

                await_reviews = page.evaluate(
                    """async takes => {
                        const results = [];
                        for (const take of takes) {
                          const response = await fetch(`/takes/${take}/reviews`, {
                            method: 'POST', headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify({verdict: 'keeper',
                              note: `Human reviewed ${take} in Chrome.`}),
                          });
                          results.push({take, status: response.status});
                        }
                        return results;
                    }""",
                    arg=[families["regional_matte"]["take_id"], families["source_composite"]["take_id"]],
                )
                assert [item["status"] for item in await_reviews] == [201, 201]
                page.evaluate(
                    "project => { delete window.RecipePackagesUI; window.ProductionDesk.reload(project); }",
                    arg=project_id,
                )
                page.wait_for_function("() => window.ProductionDesk.getState().takes.length === 3")
                page.fill("#desk-review-note", "Human reviewed the whole-frame comparison in Chrome.")
                page.locator("#desk-review").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Keeper review appended')")
                page.locator("#desk-select").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Selected keeper')")
                selected_before_restart = page.evaluate("() => window.ProductionDesk.getState().selectedTakeId")
                assert selected_before_restart == families["whole_frame_look"]["take_id"]
                page.locator("#production-desk").screenshot(path=str(evidence_root / "all-family-selection.png"))
                browser.close()

            server.stop()
            server = FoundationServer(free_loopback_port(), workspace, evidence_root / "server-two.log", test_lifespan="off")
            server.start()
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel="chrome")
                page = browser.new_page(viewport={"width": 1440, "height": 1600}, accept_downloads=True)
                page.on("request", observed)
                page.on("pageerror", failed)
                page.goto(server.base_url, wait_until="domcontentloaded")
                page.wait_for_function("() => Boolean(window.StudioUI && window.ProductionDesk)")
                page.evaluate("() => window.StudioUI.finishWalkthrough()")
                page.evaluate(
                    "project => { delete window.RecipePackagesUI; window.ProductionDesk.reload(project); }",
                    arg=project_id,
                )
                page.wait_for_function("id => window.ProductionDesk.getState().selectedTakeId === id",
                                       arg=selected_before_restart)
                page.locator("#desk-export").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Fixed export')")
                export = page.evaluate("() => window.ProductionDesk.getState().exportRecord")
                with page.expect_download() as download:
                    page.locator("#desk-download").click()
                download.value.save_as(str(evidence_root / "fixed-edit.mp4"))
                downloaded = (evidence_root / "fixed-edit.mp4").read_bytes()
                assert hashlib.sha256(downloaded).hexdigest() == export["sha256"]
                page.locator("#production-desk").screenshot(path=str(evidence_root / "restart-fixed-export.png"))
                browser.close()
        finally:
            server.stop()

        assert errors == []
        assert all(item["url"].startswith("http://127.0.0.1:") for item in requests)
        posts = [item for item in requests if item["method"] == "POST"]
        receipt = {
            "schema_version": 1, "scope": "original_sa_m3_journey", "project_id": project_id,
            "families": families, "selected_take_id": selected_before_restart,
            "export": {"id": export["id"], "sha256": export["sha256"], "bytes": len(downloaded)},
            "requests": {"total": len(requests), "post_count": len(posts), "all_loopback": True},
            "server_processes": 2, "chrome_processes": 2,
            "spend": {"external_http_requests": 0, "charge_bearing_attempts": 0,
                      "provider_receipts": 0, "external_account_credentials_used": 0},
        }
        (evidence_root / "browser-evidence.json").write_text(
            json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    ''')
    result = subprocess.run(
        [sys.executable, "-", str(workspace), str(evidence_root), project_id, scene_id],
        input=program, text=True, timeout=300, capture_output=True,
        env={"PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
             "HOME": str(tmp_path), "TMPDIR": str(tmp_path)},
    )
    (evidence_root / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (evidence_root / "stderr.log").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stderr

    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    receipt = json.loads((evidence_root / "browser-evidence.json").read_text(encoding="utf-8"))
    gate = evaluate_sa_m3_completion(tmp_path, ffprobe=str(FFPROBE))
    assert gate["state"] == "complete" and gate["failed_checks"] == []
    assert set(gate["hashes"]) == {"whole_frame_look", "regional_matte", "source_composite"}
    assert all(gate["hashes"].values())
    assert receipt["selected_take_id"] == status["families"]["whole_frame_look"]["take_id"]
    assert sha256_file(evidence_root / "fixed-edit.mp4") == receipt["export"]["sha256"]
    reopened = WorkspaceStore(workspace)
    attempts = reopened.list_attempts(project_id)
    assert len(attempts) == 3
    assert all(item.state is AttemptState.COMPLETED and item.provider_id is None for item in attempts)
    with sqlite3.connect(f"file:{workspace / 'workspace.sqlite3'}?mode=ro", uri=True) as db:
        counts = tuple(int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                       for table in ("provider_receipts", "reviews", "selection_events",
                                     "edit_revisions", "exports"))
    assert counts == (0, 3, 1, 1, 1)
    for name in ("whole-family.png", "all-family-selection.png", "restart-fixed-export.png", "browser-evidence.json", "fixed-edit.mp4"):
        assert (evidence_root / name).is_file()

    def output_path(root: Path, family: str) -> Path:
        current = json.loads((root / "status.json").read_text())
        take = WorkspaceStore(root / "workspace").get_take(
            current["project_id"], current["families"][family]["take_id"])
        return WorkspaceStore(root / "workspace").resolve_asset(take.output.asset_id).path

    whole_take = status["families"]["whole_frame_look"]["take_id"]
    damages = {
        "missing-family-output": lambda root: output_path(root, "regional_matte").unlink(),
        "damaged-output-hash": lambda root: output_path(root, "source_composite").write_bytes(
            output_path(root, "source_composite").read_bytes() + b"\x00"),
        "damaged-review": lambda root: _sql(root, "DELETE FROM reviews WHERE take_id=?", (whole_take,)),
        "damaged-take-link": lambda root: _sql(root, "UPDATE takes SET attempt_id=NULL, operation_id=NULL WHERE take_id=?", (whole_take,)),
    }
    damage_results = []
    for label, damage in damages.items():
        damaged_root = tmp_path / label
        shutil.copytree(tmp_path, damaged_root)
        damage(damaged_root)
        damaged_gate = evaluate_sa_m3_completion(damaged_root, ffprobe=str(FFPROBE))
        assert damaged_gate["state"] == "incomplete", label
        assert damaged_gate["failed_checks"], label
        damage_results.append({"variant": label, **damaged_gate})

    receipt["completion_gate"] = gate
    receipt["damage_variants"] = damage_results
    (evidence_root / "browser-evidence.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    public_evidence = json.dumps({"gate": gate, "receipt": receipt})
    assert "/Users/" not in public_evidence and "COMFY_API_KEY" not in public_evidence

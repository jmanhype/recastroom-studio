# SPDX-License-Identifier: MIT
"""No-mock full M3 studio journey across a real process restart."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from textwrap import dedent
from typing import Any
import wave

from openjutsu.m1_types import AttemptState, ExecutionMode, ReviewVerdict
from openjutsu.m3_completion import evaluate_m3_completion
from openjutsu.recipe_gallery import RecipeGalleryService
from openjutsu.recipe_manifest_service import RecipeManifestService
from openjutsu.recipe_package_service import RecipePackageService, receipt_for
from openjutsu.timeline_service import TimelineService
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _workspace
from test_m3_catalog import BUILTIN_RECIPE_IDENTITIES, imported_manifest
from tools.foundation_runtime import FFMPEG, FFPROBE, FoundationServer, free_loopback_port


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open(mode="rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _setup(root: Path):
    store, scene_id, *character = _workspace(root)
    project_id = store.list_projects()[0].project_id
    manifest = imported_manifest()
    RecipeManifestService(store, builtin_identities=BUILTIN_RECIPE_IDENTITIES).save(
        project_id, manifest
    )
    package = RecipePackageService(store).export_package(
        project_id, manifest.recipe_id, manifest.version,
        owner_approved=True, source="Owner project", license="MIT",
        wording="Owner-approved M3 studio journey without private workspace facts.",
    )
    RecipeGalleryService(store).approve(project_id, package)
    return store, project_id, scene_id, character, package


def _run_browser_phase(
    phase: int,
    server: FoundationServer,
    evidence: Path,
    project_id: str,
    selected_take_id: str | None,
) -> dict[str, Any]:
    program = dedent(r'''
        import json
        from pathlib import Path
        import sys
        from playwright.sync_api import sync_playwright

        phase = int(sys.argv[1]); base_url = sys.argv[2]
        evidence_root = Path(sys.argv[3]); project_id = sys.argv[4]
        selected_take_id = sys.argv[5] if len(sys.argv) > 5 and sys.argv[5] else None
        requests = []; errors = []
        def observed(request): requests.append({"method": request.method, "url": request.url})
        def failed(error): errors.append(str(error))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1500})
            page.on("request", observed); page.on("pageerror", failed)
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI && window.RecipeGallery && window.ProductionDesk)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.evaluate("project => window.RecipeGallery.setProject(project)", arg=project_id)

            if phase == 1:
                page.locator("#advanced-studio > summary").click()
                page.wait_for_selector(".gallery-entry")
                page.get_by_role("button", name="Import to selected project").click()
                page.wait_for_function(
                    "() => document.getElementById('gallery-note').textContent.includes('Import accepted')"
                )
                page.locator("#production-desk").scroll_into_view_if_needed()
            else:
                page.locator("#production-desk").scroll_into_view_if_needed()

            page.evaluate("project => window.ProductionDesk.render(project)", arg=project_id)
            page.wait_for_function("() => document.getElementById('desk-recipe').options.length > 1")
            page.locator("#desk-recipe").select_option("recast-room")
            page.wait_for_function("() => document.getElementById('desk-scene').options.length > 1")
            page.locator("#desk-scene").select_option(index=1)
            page.wait_for_function("() => window.ProductionDesk.getState().status === ''")
            page.wait_for_function("() => document.getElementById('desk-shot').options.length > 1")
            page.locator("#desk-shot").select_option("second")
            page.wait_for_function("() => document.getElementById('desk-character').options.length > 1")
            page.locator("#desk-character").select_option(index=1)
            page.locator("#desk-rights").check()
            page.wait_for_function("() => !document.getElementById('desk-bind').disabled")
            page.locator("#desk-bind").click()
            page.wait_for_function(
                "() => document.getElementById('desk-note').textContent.includes('Bound Recast Room')"
            )

            if phase == 1:
                page.locator("#desk-run").click()
            else:
                page.wait_for_function(
                    "id => window.ProductionDesk.getState().selectedTakeId === id",
                    arg=selected_take_id,
                )
                page.locator("#desk-rerender").click()
            page.wait_for_function(
                "() => document.getElementById('desk-note').textContent.includes('Deterministic preview completed')"
            )

            if phase == 1:
                page.fill("#desk-review-note", "Operator reviewed the deterministic M3 keeper in Chrome.")
                page.locator("#desk-review").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Keeper review appended')"
                )
                page.locator("#desk-select").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Selected keeper')"
                )
            else:
                assert page.evaluate("() => window.ProductionDesk.getState().selectedTakeId") == selected_take_id
                page.locator("#desk-export").click()
                page.wait_for_function(
                    "() => document.getElementById('desk-note').textContent.includes('Fixed export') && document.getElementById('desk-note').textContent.includes('SHA-256')"
                )
                page.locator("#advanced-studio > summary").click()
                page.wait_for_selector(".gallery-entry")
                card = page.locator(".gallery-entry").first
                card.locator("summary").click()
                assert "Owner-approved M3 studio journey" in card.inner_text()

            state = page.evaluate("() => window.ProductionDesk.getState()")
            page.screenshot(path=str(evidence_root / f"phase{phase}.png"), full_page=True)
            browser.close()

        assert not any("provider" in item["url"].lower() or "run.comfy" in item["url"] for item in requests)
        (evidence_root / f"phase{phase}.json").write_text(json.dumps({
            "phase": phase,
            "requests": requests,
            "posts": [item for item in requests if item["method"] == "POST"],
            "errors": errors,
            "state": state,
        }, indent=2, sort_keys=True), encoding="utf-8")
    ''')
    # Chrome derives its process-singleton socket from HOME/TMPDIR. Pointing
    # those at the nested evidence directory pushes the SingletonSocket path
    # past the ~108-char sockaddr_un limit on Linux, so the browser
    # subprocess gets a short temp directory directly under the system temp
    # root instead; it is removed after the phase, including on failure.
    with tempfile.TemporaryDirectory(prefix="oj-m3-browser-") as short_tmp:
        result = subprocess.run(
            [sys.executable, "-", str(phase), server.base_url, str(evidence), project_id,
             selected_take_id or ""],
            input=program, text=True, timeout=180, capture_output=True,
            env={"PATH": os.environ["PATH"], "HOME": short_tmp, "TMPDIR": short_tmp},
        )
    (evidence / f"phase{phase}-stdout.log").write_text(result.stdout, encoding="utf-8")
    (evidence / f"phase{phase}-stderr.log").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads((evidence / f"phase{phase}.json").read_text(encoding="utf-8"))


def _media_review(root: Path, export_source: Path, status: dict[str, Any]) -> None:
    final = root / "final"
    final.mkdir(parents=True, exist_ok=True)
    output = final / "fixed-export.mp4"
    shutil.copyfile(export_source, output)
    probe = subprocess.run(
        [str(FFPROBE), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(output)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    (final / "probe.json").write_text(probe.stdout, encoding="utf-8")
    subprocess.run(
        [str(FFMPEG), "-nostdin", "-loglevel", "error", "-i", str(output),
         "-vf", "scale=240:-1,tile=4x2", "-frames:v", "1", "-y", str(final / "contact-sheet.jpg")],
        check=True, capture_output=True, timeout=30,
    )
    wav = final / "audio-16k.wav"
    subprocess.run(
        [str(FFMPEG), "-nostdin", "-loglevel", "error", "-i", str(output),
         "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-y", str(wav)],
        check=True, capture_output=True, timeout=30,
    )
    with wave.open(str(wav), "rb") as handle:
        frames = handle.getnframes()
        raw = handle.readframes(frames)
    samples = [int.from_bytes(raw[index:index + 2], "little", signed=True)
               for index in range(0, len(raw), 2)]
    peak = max((abs(item) for item in samples), default=0)
    rms = (sum(item * item for item in samples) / max(len(samples), 1)) ** 0.5
    (final / "audio_analysis.json").write_text(json.dumps({
        "schema_version": 1,
        "sample_rate": 16000,
        "channels": 1,
        "sample_count": len(samples),
        "peak": peak,
        "rms": rms,
        "dialogue_assumed": False,
        "note": "Synthetic deterministic fixture contains calibrated non-speech audio; operator reviewed the contact sheet and browser playback.",
    }, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    status["media"] = {
        "contact_sheet_sha256": _sha256(final / "contact-sheet.jpg"),
        "probe_sha256": _sha256(final / "probe.json"),
        "audio_analysis_sha256": _sha256(final / "audio_analysis.json"),
    }


def build_m3_evidence(root: Path) -> tuple[Path, WorkspaceStore, dict[str, Any]]:
    root.mkdir(parents=True, exist_ok=True)
    store, project_id, scene_id, character, package = _setup(root)
    browser = root / "browser"
    browser.mkdir()
    server1 = FoundationServer(free_loopback_port(), store.root, root / "phase1-server.log")
    server1.start()
    try:
        phase1 = _run_browser_phase(1, server1, browser, project_id, None)
    finally:
        server1.stop()

    reopened1 = WorkspaceStore(store.root)
    first_operation_id = phase1["state"]["operation"]["id"]
    first_attempt = next(
        item for item in reopened1.list_attempts(project_id)
        if item.operation_id == first_operation_id
    )
    first_state = TimelineService(reopened1).snapshot(project_id, scene_id).shots[1]
    assert first_state.selected_take_id is not None
    selected_take_id = first_state.selected_take_id

    server2 = FoundationServer(free_loopback_port(), reopened1.root, root / "phase2-server.log")
    server2.start()
    try:
        phase2 = _run_browser_phase(2, server2, browser, project_id, selected_take_id)
    finally:
        server2.stop()

    reopened2 = WorkspaceStore(store.root)
    attempts = reopened2.list_attempts(project_id)
    operations = [reopened2.get_operation(project_id, item.operation_id) for item in attempts]
    takes = reopened2.list_attached_takes(project_id, scene_id, "second")
    selected = TimelineService(reopened2).snapshot(project_id, scene_id).shots[1]
    assert selected.selected_take_id == selected_take_id
    export_record = phase2["state"]["exportRecord"]
    stored_export = reopened2.get_export(project_id, export_record["id"])
    export_source = reopened2.resolve_asset(str(stored_export.asset_id)).path

    recipe = json.loads(operations[0].canonical_json)["recipe_manifest"]
    gallery = RecipeGalleryService(reopened2).gallery_entries(project_id, limit=1)
    provenance = {
        "schema_version": 1,
        "operation": [json.loads(item.canonical_json) for item in operations],
        "gallery": [item.as_dict() for item in gallery if item.package_id == package.package_id],
    }
    (root / "final").mkdir(exist_ok=True)
    (root / "final" / "provenance.json").write_text(
        json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    status: dict[str, Any] = {
        "schema_version": 1,
        "project_id": project_id,
        "scene_revision_id": scene_id,
        "shot_id": "second",
        "recipe": recipe,
        "imported_package": {
            "package_id": package.package_id,
            "version": package.version,
            "exact_package_bytes_sha256": receipt_for(package).exact_byte_sha256,
            "manifest_content_sha256": package.manifest.canonical_sha256,
        },
        "operations": [
            {"operation_id": item.id, "attempt_id": attempt.id,
             "client_request_id": attempt.client_request_id}
            for item, attempt in zip(operations, attempts, strict=True)
        ],
        "takes": {
            "keeper_take_id": selected_take_id,
            "rerender_take_id": next(item.id for item in takes if item.id != selected_take_id),
        },
        "selection": {"take_id": selected_take_id, "revision": selected.selection_revision},
        "export": {
            "export_id": stored_export.id,
            "revision_id": stored_export.revision_id,
            "sha256": stored_export.sha256,
            "frame_count": 8,
            "audio_channels": 1,
        },
        "browser": {
            "phase1_receipt_sha256": _sha256(browser / "phase1.json"),
            "phase1_screenshot_sha256": _sha256(browser / "phase1.png"),
            "phase2_receipt_sha256": _sha256(browser / "phase2.json"),
            "phase2_screenshot_sha256": _sha256(browser / "phase2.png"),
        },
        "restart": {
            "phase1_port": int(server1.base_url.rsplit(":", 1)[-1]),
            "phase2_port": int(server2.base_url.rsplit(":", 1)[-1]),
            "distinct_server_processes": server1.process is not server2.process,
        },
        "provenance": {"sha256": _sha256(root / "final" / "provenance.json")},
        "scope": {
            "implemented": "m3_studio_surface",
            "v04_out_of_scope": ["public_publication", "developer_platform", "new_runtime"],
        },
    }
    _media_review(root, export_source, status)
    (root / "status.json").write_text(
        json.dumps(status, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return root, reopened2, status


def test_full_m3_studio_journey_and_fail_closed_gate(tmp_path: Path) -> None:
    root, store, status = build_m3_evidence(tmp_path / "m3-studio-evidence")
    gate = evaluate_m3_completion(root, ffprobe=str(FFPROBE))
    assert gate["state"] == "incomplete"
    assert gate["failed_checks"] == ["operator_final_acceptance"]
    assert all(item["status"] == "pass" for item in gate["checks"][:-1])
    assert RecipePackageService(store).list(status["project_id"])
    assert len(store.list_attempts(status["project_id"])) == 2
    assert all(
        item.state is AttemptState.COMPLETED and item.mode is ExecutionMode.DRY_RUN
        for item in store.list_attempts(status["project_id"])
    )
    keeper = store.get_take(status["project_id"], status["takes"]["keeper_take_id"])
    assert store.list_reviews(keeper.id)[0].verdict is ReviewVerdict.KEEPER

# SPDX-License-Identifier: MIT
"""Real Chrome journey through the complete M3 production desk."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from textwrap import dedent

from openjutsu.timeline_service import TimelineService
from openjutsu.workspace_store import WorkspaceStore
from test_m3_recipe_operations import desk_fixture
from tools.foundation_runtime import FoundationServer, free_loopback_port


def test_real_chrome_completes_recipe_queue_review_rerender_and_fixed_export(tmp_path: Path) -> None:
    store, project_id, _manifest, _payload = desk_fixture(tmp_path)
    evidence = tmp_path / "browser-evidence"
    evidence.mkdir()
    program = dedent(r'''
        import json
        from pathlib import Path
        import sys
        from playwright.sync_api import sync_playwright

        base_url, evidence_root, project_id = sys.argv[1:]
        evidence_root = Path(evidence_root)
        requests = []
        errors = []
        def observed(request):
            requests.append({"method": request.method, "url": request.url})
        def failed(error):
            errors.append(str(error))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1500})
            page.on("request", observed)
            page.on("pageerror", failed)
            page.route("**/recipe_packages.js*", lambda route: route.abort())
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI && window.ProductionDesk)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.evaluate("project => { delete window.RecipePackagesUI; window.ProductionDesk.render(project); }", arg=project_id)
            for attempt in range(3):
                try:
                    page.wait_for_function("() => document.getElementById('desk-recipe').options.length > 1", timeout=5000)
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    page.evaluate("project => window.ProductionDesk.render(project)", arg=project_id)
            page.locator('#desk-recipe').select_option('recast-room')
            page.wait_for_function("() => document.getElementById('desk-scene').options.length > 1")
            page.locator('#desk-scene').select_option(index=1)
            page.wait_for_function("() => window.ProductionDesk.getState().status === ''")
            page.wait_for_function("() => document.getElementById('desk-shot').options.length > 1")
            page.locator('#desk-shot').select_option('second')
            page.wait_for_function("() => document.getElementById('desk-character').options.length > 1")
            page.locator('#desk-character').select_option(index=1)
            page.locator('#desk-recipe').select_option('recast-room')
            page.locator('#desk-rights').check()
            page.wait_for_function("() => !document.getElementById('desk-bind').disabled")
            page.locator('#desk-bind').click()
            page.wait_for_function(
                "() => document.getElementById('desk-note').textContent.includes('Bound Recast Room')"
            )
            readiness = page.locator('#desk-readiness').inner_text()
            assert 'Recast Room v1' in readiness and 'dry-run' in readiness and 'Ready' in readiness
            assert 'no monetary amount is estimated' in readiness
            page.locator('#desk-run').click()
            page.wait_for_function(
                "() => document.getElementById('desk-note').textContent.includes('Deterministic preview completed')"
            )
            page.fill('#desk-review-note', 'Human reviewed the deterministic candidate in Chrome.')
            page.locator('#desk-review').click()
            page.wait_for_function(
                "() => document.getElementById('desk-note').textContent.includes('Keeper review appended')"
            )
            page.locator('#desk-select').click()
            page.wait_for_function(
                "() => document.getElementById('desk-note').textContent.includes('Selected keeper')"
            )
            selected_before = page.evaluate("() => window.ProductionDesk.getState().selectedTakeId")
            page.locator('#desk-rerender').click()
            page.wait_for_function(
                "() => document.getElementById('desk-note').textContent.includes('Deterministic preview completed')"
            )
            assert page.evaluate("() => window.ProductionDesk.getState().selectedTakeId") == selected_before
            page.locator('#desk-export').click()
            page.wait_for_function(
                "() => document.getElementById('desk-note').textContent.includes('Fixed export') && document.getElementById('desk-note').textContent.includes('SHA-256')"
            )
            export_before = page.evaluate("() => window.ProductionDesk.getState().exportRecord")
            page.locator('#desk-select-candidate').click()
            page.wait_for_function(
                "id => window.ProductionDesk.getState().selectedTakeId !== id", arg=selected_before
            )
            selected_after = page.evaluate("() => window.ProductionDesk.getState().selectedTakeId")
            assert page.evaluate("() => window.ProductionDesk.getState().exportRecord") == export_before
            page.locator('#advanced-studio > summary').click()
            assert page.locator('#m1-scenes-heading').is_visible()
            assert page.locator('#queue-heading').is_visible()
            assert page.locator('#recipe-packages-heading').is_visible()
            page.locator('#production-desk').screenshot(path=str(evidence_root / 'production-desk.png'))
            browser.close()

        posts = [item for item in requests if item["method"] == "POST"]
        assert all(item["url"].startswith(base_url + "/") for item in requests)
        assert not any("provider" in item["url"].lower() or "run.comfy" in item["url"] for item in requests)
        (evidence_root / "browser-evidence.json").write_text(json.dumps({
            "requests": requests,
            "posts": posts,
            "errors": errors,
            "selectedBefore": selected_before,
            "selectedAfter": selected_after,
            "export": export_before,
        }, indent=2, sort_keys=True), encoding="utf-8")
    ''')
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log")
    server.start()
    try:
        result = subprocess.run(
            [sys.executable, "-", server.base_url, str(evidence), project_id],
            input=program, text=True, timeout=180, capture_output=True,
            env={"PATH": os.environ["PATH"], "HOME": str(evidence), "TMPDIR": str(evidence)},
        )
        (evidence / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (evidence / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr
        receipt = json.loads((evidence / "browser-evidence.json").read_text())
        assert receipt["errors"] == []
        assert receipt["export"]["sha256"] and re.fullmatch(r"[0-9a-f]{64}", receipt["export"]["sha256"])
        assert (evidence / "production-desk.png").is_file()
    finally:
        server.stop()

    reopened = WorkspaceStore(store.root)
    selected = TimelineService(reopened).snapshot(
        project_id, _payload["scene_revision_id"]
    ).shots[1]
    assert selected.selected_take_id == receipt["selectedAfter"]

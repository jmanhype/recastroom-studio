# SPDX-License-Identifier: MIT
"""Real Chrome desktop/mobile gallery accessibility and import proof."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent

from openjutsu.recipe_gallery import RecipeGalleryService
from openjutsu.workspace_store import WorkspaceStore
from test_m3_gallery import gallery_package
from test_m3_recipe_packages import project_recipe
from tools.foundation_runtime import FoundationServer, free_loopback_port


def test_real_chrome_gallery_desktop_mobile_import_and_keyboard_access(tmp_path: Path) -> None:
    store, project_id, _manifest = project_recipe(tmp_path)
    _gallery_manifest, package = gallery_package(store, project_id, "browser-gallery")
    RecipeGalleryService(store).approve(project_id, package)
    evidence = Path(os.environ.get("OJ_RZGT_EVIDENCE", str(tmp_path / "browser-evidence")))
    evidence.mkdir(parents=True, exist_ok=True)
    program = dedent(r'''
        import json
        from pathlib import Path
        import sys
        from playwright.sync_api import sync_playwright

        base_url, evidence_root, project_id = sys.argv[1:]
        evidence_root = Path(evidence_root)
        requests = []
        def observed(request):
            requests.append({"method": request.method, "url": request.url})
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1300})
            page.on("request", observed)
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI && window.RecipeGallery)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.evaluate("project => window.RecipeGallery.setProject(project)", arg=project_id)
            page.locator("#advanced-studio > summary").click()
            page.wait_for_selector(".gallery-entry")
            assert "runtime_unavailable" in page.locator(".gallery-entry").inner_text()
            assert "Import never executes." in page.locator("#gallery-note").inner_text()

            card = page.locator(".gallery-entry").first
            summary = card.locator("summary")
            card.focus()
            page.keyboard.press("Tab")
            assert summary.evaluate("node => node === document.activeElement")
            page.keyboard.press("Enter")
            assert card.locator("details").get_attribute("open") is not None
            provenance = card.inner_text()
            for expected in ("Package ", "Source Owner project", "License MIT",
                             "Runtime local_comfyui", "Cost ", "readiness local_comfyui_not_selected"):
                assert expected in provenance, expected
            page.screenshot(path=str(evidence_root / "gallery-desktop.png"), full_page=True)

            malformed = evidence_root / "malformed.json"
            malformed.write_text('{"unexpected":true}')
            page.locator("#gallery-import-file").set_input_files(str(malformed))
            page.locator("#gallery-import").click()
            page.wait_for_function(
                "() => document.getElementById('gallery-note').textContent.includes('Import refused')"
            )
            malformed_note = page.locator("#gallery-note").inner_text()

            page.get_by_role("button", name="Import to selected project").click()
            page.wait_for_function(
                "() => document.getElementById('gallery-note').textContent.includes('Import accepted')"
            )
            accepted_note = page.locator("#gallery-note").inner_text()
            assert "no execution queued" in accepted_note

            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_function("() => window.innerWidth === 390")
            page.screenshot(path=str(evidence_root / "gallery-mobile.png"), full_page=True)
            assert page.locator(".gallery-entry").is_visible()
            browser.close()

        posts = [item for item in requests if item["method"] == "POST"]
        assert len(posts) == 2 and all(item["url"].endswith("/recipe-packages") for item in posts)
        (evidence_root / "browser-evidence.json").write_text(json.dumps({
            "requests": requests,
            "posts": posts,
            "malformedNote": malformed_note,
            "acceptedNote": accepted_note,
            "accessibility": {
                "keyboardProvenanceFocus": True,
                "detailsKeyboardOpen": True,
                "desktopScreenshot": "gallery-desktop.png",
                "mobileScreenshot": "gallery-mobile.png",
            },
        }, indent=2, sort_keys=True), encoding="utf-8")
    ''')
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log", test_lifespan="off")
    server.start()
    try:
        result = subprocess.run(
            [sys.executable, "-", server.base_url, str(evidence), project_id],
            input=program, text=True, timeout=120, capture_output=True,
            env={"PATH": os.environ["PATH"], "HOME": str(evidence), "TMPDIR": str(evidence)},
        )
        (evidence / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (evidence / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr
        receipt = json.loads((evidence / "browser-evidence.json").read_text())
        assert len(receipt["posts"]) == 2
        assert receipt["accessibility"]["keyboardProvenanceFocus"] is True
        assert (evidence / "gallery-desktop.png").is_file()
        assert (evidence / "gallery-mobile.png").is_file()
    finally:
        server.stop()

    reopened = RecipeGalleryService(WorkspaceStore(store.root))
    assert reopened.gallery_entries(project_id, limit=1)[0].package_id == package.package_id

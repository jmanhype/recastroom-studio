# SPDX-License-Identifier: MIT
"""Real Chrome recipe package export/import and malformed-refusal proof."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent

from openjutsu.recipe_package_service import RecipePackageService
from openjutsu.workspace_store import WorkspaceStore
from test_m3_recipe_packages import project_recipe
from tools.foundation_runtime import FoundationServer, free_loopback_port


def test_real_chrome_exports_imports_and_visibly_refuses_malformed_packages(tmp_path: Path) -> None:
    store, project_id, manifest = project_recipe(tmp_path)
    package = RecipePackageService(store).export_package(
        project_id, manifest.recipe_id, manifest.version,
        owner_approved=True, source="Owner project", license="MIT",
        wording="Owner-approved private transfer without workspace facts.",
    )
    evidence = tmp_path / "browser-evidence"
    evidence.mkdir()
    program = dedent(r'''
        import json
        from pathlib import Path
        import sys
        from playwright.sync_api import sync_playwright

        base_url, evidence_root, project_id, package_id, valid_json = sys.argv[1:]
        evidence_root = Path(evidence_root)
        requests = []
        def observed(request):
            requests.append({"method": request.method, "url": request.url})
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1400})
            page.on("request", observed)
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI && window.RecipePackagesUI)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.evaluate("project => window.RecipePackagesUI.render(project)", arg=project_id)
            page.locator("#advanced-studio > summary").click()
            page.wait_for_function("() => document.getElementById('recipe-package-select').options.length > 1")
            page.locator("#recipe-package-select").select_option("imported-project-recast")
            page.fill("#package-source", "Owner project")
            page.fill("#package-license", "MIT")
            page.fill("#package-wording", "Owner-approved private transfer without workspace facts.")
            page.locator("#package-owner-approved").check()
            page.locator("#recipe-package-export").click()
            page.wait_for_function(
                "() => document.getElementById('recipe-package-json').value.length > 100"
            )
            hash_text = page.locator("#recipe-package-hashes").inner_text()
            assert hash_text.startswith("Package bytes ") and " · manifest content " in hash_text
            exported = page.locator("#recipe-package-json").input_value()

            malformed = evidence_root / "malformed.json"
            malformed.write_text('{"unexpected":true}')
            page.locator("#recipe-package-file").set_input_files(str(malformed))
            page.locator("#recipe-package-import").click()
            page.wait_for_function(
                "() => document.getElementById('recipe-package-note').textContent.includes('Import refused')"
            )

            valid = evidence_root / "valid.json"
            valid.write_text(valid_json)
            page.locator("#recipe-package-file").set_input_files(str(valid))
            page.locator("#recipe-package-import").click()
            page.wait_for_function(
                "() => document.getElementById('recipe-package-note').textContent.includes('Import accepted')"
            )
            assert "no execution queued" in page.locator("#recipe-package-note").inner_text()
            page_note = page.locator("#recipe-package-note").inner_text()
            page.locator("#recipe-packages-heading").screenshot(path=str(evidence_root / "recipe-packages.png"))
            browser.close()

        posts = [item for item in requests if item["method"] == "POST"]
        assert len(posts) == 2 and all(item["url"].endswith("/recipe-packages") for item in posts)
        (evidence_root / "browser-evidence.json").write_text(json.dumps({
            "requests": requests,
            "posts": posts,
            "exportedBytes": exported,
            "note": page_note,
        }, indent=2, sort_keys=True), encoding="utf-8")
    ''')
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log", test_lifespan="off")
    server.start()
    try:
        result = subprocess.run(
            [sys.executable, "-", server.base_url, str(evidence), project_id,
             package.package_id, package.to_json()],
            input=program, text=True, timeout=120, capture_output=True,
            env={"PATH": os.environ["PATH"], "HOME": str(evidence), "TMPDIR": str(evidence)},
        )
        (evidence / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (evidence / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr
        receipt = json.loads((evidence / "browser-evidence.json").read_text())
        assert len(receipt["posts"]) == 2
        assert (evidence / "recipe-packages.png").is_file()
    finally:
        server.stop()

    persisted = RecipePackageService(WorkspaceStore(store.root)).list(project_id)
    assert package in persisted

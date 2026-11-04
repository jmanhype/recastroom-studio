# SPDX-License-Identifier: MIT
"""Real HTTP and Chrome proofs for the truthful M3 recipe catalog."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent

import requests

from openjutsu.recipe_manifest import RecipeManifest
from openjutsu.recipe_manifest_service import RecipeManifestService
from openjutsu.studio_catalog import BUILTIN_MANIFESTS, BUILTIN_RECIPE_IDENTITIES
from openjutsu.workspace_store import WorkspaceStore
from tools.foundation_runtime import FoundationServer, free_loopback_port


def imported_manifest() -> RecipeManifest:
    payload = BUILTIN_MANIFESTS[0].as_dict()
    payload.update({
        "recipe_id": "imported-project-recast", "version": "v1",
        "name": "Imported Project Recast", "summary": "A project-owned recipe.",
    })
    payload["canonical_sha256"] = RecipeManifest.calculate_hash(payload)
    return RecipeManifest.from_json(payload)


def assert_public_safe(text: str) -> None:
    assert not any(item in text.lower() for item in (
        "/users/", "workspace.sqlite3", "asset_id", "api_key", "credential",
        "authorization:", "127.0.0.1", "localhost",
    ))


def test_real_http_catalog_is_truthful_and_backward_compatible(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path / "workspace")
    project = store.create_project("Catalog"); manifest = imported_manifest()
    RecipeManifestService(store, builtin_identities=BUILTIN_RECIPE_IDENTITIES).save(project.project_id, manifest)
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log")
    server.start()
    try:
        legacy = requests.get(f"{server.base_url}/api/workflows", timeout=10)
        typed = requests.get(
            f"{server.base_url}/api/recipes/v1", params={"project_id": project.project_id}, timeout=10
        )
        assert legacy.status_code == typed.status_code == 200
        cards = {item["id"]: item for item in legacy.json()["workflows"]}; recipes = {item["id"]: item for item in typed.json()}
        assert set(cards["recast-room"]) == {
            "id", "name", "status", "summary", "description", "model", "available",
            "action", "badges", "availability_reason",
        }
        assert (cards["recast-room"]["status"], cards["recast-room"]["model"]) == ("Production", "MiniMax H3 Ref2VA")
        assert all(item["available"] is False for item in cards.values())
        assert recipes["recast-room"]["runtime"]["role"] == "local_comfyui"
        assert recipes["multi-person-recast"]["runtime"]["role"] == "official_sdk"
        assert (recipes["imported-project-recast"]["source"], recipes["recast-room"]["source"]) == ("project", "built_in")
        assert recipes["custom-recast"]["availability_reason"] == "Import and pin an owner-supplied compatible graph hash before this advanced recipe can run."
        assert recipes["studio-queue"]["action"] is None and recipes["studio-queue"]["availability_reason"] == "Concept recipe: no runtime action is enabled in this release."
        assert recipes["multi-person-recast"]["cost"]["state"] == "provider_estimate_unavailable"
        assert_public_safe(legacy.text); assert_public_safe(typed.text)
    finally:
        server.stop()


def test_real_chrome_catalog_renders_truth_and_concepts_without_actions(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path / "workspace")
    evidence = tmp_path / "browser-evidence"; evidence.mkdir()
    program = dedent(r'''
        import json, sys
        from pathlib import Path
        from playwright.sync_api import sync_playwright
        base_url, evidence_root = sys.argv[1:]; evidence_root = Path(evidence_root)
        requests, posts, errors = [], [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1200})
            page.on("request", lambda request: (requests.append((request.method, request.url)), posts.append(request.url) if request.method == "POST" else None))
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.locator("#advanced-studio > summary").click()
            page.wait_for_function(
                "() => document.querySelectorAll('#workflow-catalog > article').length === 4"
            )
            page.wait_for_function(
                "() => document.querySelectorAll('#workflow-catalog > article button').length === 0"
            )
            body = page.locator("#workflow-catalog").inner_text()
            assert page.locator("#workflow-catalog > button:disabled").count() == 3
            assert all(item in body for item in (
                "Select the local ComfyUI backend", "Select the official SDK backend",
                "Import and pin an owner-supplied compatible graph hash",
                "Concept recipe: no runtime action", "provider_estimate_unavailable",
                "Usage and provider pricing can change",
            ))
            page.locator("#workflow-catalog").screenshot(
                path=str(evidence_root / "m3-recipe-catalog.png")
            )
            browser.close()
        assert posts == [] and all(method == "GET" for method, _url in requests)
        (evidence_root / "browser.json").write_text(json.dumps({
            "requests": requests, "posts": posts, "errors": errors
        }), encoding="utf-8")
    ''')
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log")
    server.start()
    try:
        result = subprocess.run(
            [sys.executable, "-", server.base_url, str(evidence)], input=program,
            text=True, timeout=120, capture_output=True,
            env={"PATH": os.environ["PATH"], "HOME": str(evidence), "TMPDIR": str(evidence)},
        )
        (evidence / "stdout.log").write_text(result.stdout, encoding="utf-8"); (evidence / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr
        receipt = json.loads((evidence / "browser.json").read_text())
        assert receipt["posts"] == [] and receipt["errors"] == [] and (evidence / "m3-recipe-catalog.png").is_file()
    finally:
        server.stop()

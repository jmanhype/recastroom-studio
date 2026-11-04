# SPDX-License-Identifier: MIT
"""Real Chrome proof that the durable queue survives refresh without fake progress."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent

from openjutsu.m1_types import ExecutionMode
from openjutsu.queue_service import QueueService
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _resolve, _workspace
from test_m3_queue import reconcile_needed
from tools.foundation_runtime import FoundationServer, free_loopback_port


def test_real_chrome_durable_queue_reconcile_and_refresh(tmp_path: Path) -> None:
    store, scene_id, *character = _workspace(tmp_path)
    operation = _resolve(store, scene_id, tuple(character))
    unknown = reconcile_needed(store, operation, "browser-unknown")
    queued = store.authorize_attempt(operation, "browser-queued", ExecutionMode.DRY_RUN, None)
    sdk = store.authorize_attempt(operation, "browser-sdk", ExecutionMode.SDK, None)
    evidence = tmp_path / "browser-evidence"
    evidence.mkdir()
    program = dedent(r'''
        import json
        from pathlib import Path
        import sys
        from playwright.sync_api import sync_playwright

        base_url, evidence_root, project_id, attempt_id = sys.argv[1:]
        evidence_root = Path(evidence_root)
        requests = []
        def observed(request):
            requests.append({"method": request.method, "url": request.url})
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1200})
            page.on("request", observed)
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI && window.QueueUI)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.evaluate("project => window.QueueUI.render(project)", arg=project_id)
            page.locator("#advanced-studio > summary").click()
            page.wait_for_function("id => document.querySelector(`[data-attempt-id='${id}']`)", arg=attempt_id)
            visible = page.locator("#queue-list").inner_text()
            for expected in (
                "NON-INFERENCE", "reconcile_needed", "remote outcome may exist",
                "no live progress is invented", "No estimate is published here", "Usage and provider pricing can change",
            ):
                assert expected in visible, expected
            disabled = page.locator(f"[data-attempt-id='{attempt_id}'] button[disabled]")
            assert disabled.count() == 1
            assert "uncertain outcome is reconciled" in disabled.first.get_attribute("title")
            page.locator(f"[data-attempt-id='{attempt_id}']").get_by_role(
                "button", name="Request queue reconciliation"
            ).click()
            page.wait_for_function(
                "() => document.getElementById('queue-note').textContent.includes('No provider submission was made')"
            )
            before = page.evaluate("() => window.QueueUI.getState()")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI && window.QueueUI)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.locator("#advanced-studio > summary").click()
            page.evaluate("project => window.QueueUI.render(project)", arg=project_id)
            page.wait_for_function(
                "id => window.QueueUI.getState().items.some(item => item.attempt_id === id && item.last_event === 'reconcile_intent')",
                arg=attempt_id,
            )
            after = page.evaluate("() => window.QueueUI.getState()")
            assert [item["attempt_id"] for item in after["items"]] == [item["attempt_id"] for item in before["items"]]
            page.locator("#queue-list").screenshot(path=str(evidence_root / "durable-queue.png"))
            browser.close()
        posts = [item for item in requests if item["method"] == "POST"]
        assert len(posts) == 1 and posts[0]["url"].endswith("/reconcile-request")
        (evidence_root / "browser-evidence.json").write_text(json.dumps({
            "requests": requests, "posts": posts, "stateAfterRefresh": after,
        }, indent=2, sort_keys=True), encoding="utf-8")
    ''')
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log", test_lifespan="off")
    server.start()
    try:
        result = subprocess.run(
            [sys.executable, "-", server.base_url, str(evidence), operation.project_id, unknown.id],
            input=program, text=True, timeout=120, capture_output=True,
            env={"PATH": os.environ["PATH"], "HOME": str(evidence), "TMPDIR": str(evidence)},
        )
        (evidence / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (evidence / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr
        receipt = json.loads((evidence / "browser-evidence.json").read_text())
        assert len(receipt["posts"]) == 1
        assert (evidence / "durable-queue.png").is_file()
    finally:
        server.stop()

    persisted = {item.attempt_id: item for item in QueueService(WorkspaceStore(store.root)).list(operation.project_id)}
    assert any(item.endswith(":reconcile_intent") for item in persisted[unknown.id].intent_history)
    assert persisted[queued.id].state == "queued"

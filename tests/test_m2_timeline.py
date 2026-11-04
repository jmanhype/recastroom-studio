#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real M2 timeline DTO, service, HTTP, persistence, and Chrome proofs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from openjutsu.m1_types import (
    ExecutionMode,
    FrameRange,
    Timebase,
    TimelineSnapshot,
    TimelineShotState,
)
from openjutsu.take_service import TakeService
from openjutsu.timeline_service import TimelineService
from openjutsu.workspace_store import WorkspaceStore
from test_m1_resolution import _resolve, _workspace
from test_m1_scenes import _client
from test_m1_worker import _worker
from tools.foundation_runtime import FoundationServer, free_loopback_port


def _timeline_fixture(root: Path):
    store, scene_id, *character = _workspace(root)
    character_version = tuple(character)
    operations = {
        shot_id: _resolve(store, scene_id, character_version, shot_id=shot_id)
        for shot_id in ("first", "second")
    }
    for shot_id, operation in operations.items():
        store.authorize_attempt(
            operation, f"timeline-{shot_id}", ExecutionMode.DRY_RUN, None
        )
    with store.worker_lock("timeline-worker"):
        assert all(_worker(store) for _ in operations)
    project_id = store.list_projects()[0].project_id
    takes = {
        shot_id: store.list_attached_takes(project_id, scene_id, shot_id)
        for shot_id in ("first", "second")
    }
    selections = {
        shot_id: TakeService(store).select(
            project_id, scene_id, shot_id, candidates[0].id, 0
        )
        for shot_id, candidates in takes.items()
    }
    return store, project_id, scene_id, takes, selections


def test_timeline_dto_validation_and_contiguous_state_derivation(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, takes, selections = _timeline_fixture(tmp_path)
    snapshot = TimelineService(store).snapshot(project_id, scene_id)
    assert snapshot.source_frame_count == 24
    assert snapshot.source_timebase == Timebase(1, 24)
    assert [(shot.shot_id, shot.kind, shot.state) for shot in snapshot.shots] == [
        ("first", "render", "ready"),
        ("second", "render", "ready"),
        ("tail", "pass_through", "complete"),
    ]
    assert [(shot.source_range, shot.timeline_range) for shot in snapshot.shots] == [
        (FrameRange(0, 8), FrameRange(0, 8)),
        (FrameRange(8, 16), FrameRange(8, 16)),
        (FrameRange(16, 24), FrameRange(16, 24)),
    ]
    assert [shot.candidate_count for shot in snapshot.shots] == [1, 1, 0]
    assert [shot.selected_take_id for shot in snapshot.shots] == [
        takes["first"][0].id,
        takes["second"][0].id,
        None,
    ]
    assert [shot.selection_revision for shot in snapshot.shots] == [
        selections["first"].revision,
        selections["second"].revision,
        0,
    ]
    assert str(tmp_path) not in snapshot.to_json()

    reopened = WorkspaceStore(store.root)
    assert TimelineService(reopened).snapshot(project_id, scene_id) == snapshot

    ready = TimelineShotState(
        "ready-shot", "render", "ready", FrameRange(0, 8),
        FrameRange(0, 8), 1, "take", 1,
    )
    assert ready.to_json()
    with pytest.raises(ValueError, match="source frame length"):
        TimelineShotState(
            "wrong-length", "render", "needs_take", FrameRange(0, 8),
            FrameRange(0, 9), 0, None, 0,
        )
    with pytest.raises(ValueError, match="complete without a take"):
        TimelineShotState(
            "wrong-pass-through", "pass_through", "ready", FrameRange(0, 8),
            FrameRange(0, 8), 0, None, 0,
        )
    valid = TimelineSnapshot(
        "scene", "project", 8, Timebase(1, 24), (ready,),
    )
    payload = json.loads(valid.to_json())
    payload["shots"][0]["timeline_range"]["end"] = 9
    with pytest.raises(ValueError, match="source frame length"):
        TimelineSnapshot.from_json(payload)


def test_real_timeline_http_is_scope_checked_and_read_only(tmp_path: Path) -> None:
    store, project_id, scene_id, *_rest = _timeline_fixture(tmp_path)
    foreign_project = store.create_project("Foreign timeline project")
    counts = (
        "SELECT 'attempts',COUNT(*) FROM attempts UNION ALL "
        "SELECT 'takes',COUNT(*) FROM takes UNION ALL "
        "SELECT 'selection_events',COUNT(*) FROM selection_events"
    )
    with store._connect() as database:
        before = dict(database.execute(counts).fetchall())
    for main, client in _client(store.root):
        assert main._workspace_store().root == store.root
        response = client.get(
            f"/api/projects/{project_id}/scene-revisions/{scene_id}/timeline"
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert set(payload) == {
            "scene_revision_id",
            "project_id",
            "source_frame_count",
            "source_timebase",
            "shots",
        }
        assert payload["project_id"] == project_id
        assert payload["scene_revision_id"] == scene_id
        assert payload["source_frame_count"] == 24
        assert [shot["shot_id"] for shot in payload["shots"]] == [
            "first", "second", "tail",
        ]
        assert "/Users/" not in response.text
        assert str(tmp_path) not in response.text

        foreign = client.get(
            f"/api/projects/{foreign_project.project_id}/scene-revisions/{scene_id}/timeline"
        )
        missing = client.get(
            f"/api/projects/{project_id}/scene-revisions/missing-scene/timeline"
        )
        assert foreign.status_code == 404
        assert foreign.json()["detail"] == "scene revision not found"
        assert missing.status_code == 404
        assert missing.json()["detail"] == "scene revision not found"
    with store._connect() as database:
        after = dict(database.execute(counts).fetchall())
    assert after == before


def test_real_chrome_timeline_navigation_and_one_shot_rerender(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, takes, selections = _timeline_fixture(tmp_path)
    evidence_root = tmp_path / "browser-evidence"
    evidence_root.mkdir()
    browser_program = dedent(r'''
        import json, sys
        from pathlib import Path
        from playwright.sync_api import sync_playwright

        base_url, evidence_root, project_id, incumbent_take_id = sys.argv[1:]
        evidence_root = Path(evidence_root)
        posts, errors = [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1200})
            page.on("request", lambda request: posts.append(request.url)
                    if request.method == "POST" else None)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.locator("#advanced-studio > summary").click()
            page.wait_for_selector("#project-select", state="visible")
            page.select_option("#project-select", project_id)
            page.wait_for_selector("#character-select option:not([value=''])", state="attached")
            page.select_option("#character-select", index=1)
            page.wait_for_selector("#m1-timeline-track .timeline-shot", state="attached")
            page.wait_for_function(
                "() => window.TimelineUI.getState().snapshot?.shots.length === 3"
            )
            assert page.locator(".timeline-shot").evaluate_all(
                "nodes => nodes.map(node => node.style.flexGrow)"
            ) == ["8", "8", "8"]
            assert page.locator(".timeline-shot").nth(2).get_attribute("data-state") == "complete"
            page.click("button[data-timeline-open='second']")
            assert page.locator("#m1-shot-select").input_value() == "second"
            assert page.locator("#m1-review-shot").input_value() == "second"
            page.wait_for_function(
                "() => window.M1UI.getState().takes.some(take => take.id === "
                + repr(incumbent_take_id)
                + ")"
            )
            assert not posts
            page.check("#m1-rights")
            page.click("#m1-resolve")
            page.wait_for_function(
                "() => window.M1UI.getState().resolvedOperation?.shot_id === 'second'"
            )
            page.select_option("#m1-incumbent-select", incumbent_take_id)
            attempt_posts = [url for url in posts if url.endswith("/attempts")]
            assert not attempt_posts
            page.check("#m1-challenger-rights")
            page.click("#m1-challenger-authorize")
            page.wait_for_function(
                "() => window.M1UI.getState().attempts.some(attempt => attempt.state === 'completed'"
                " && attempt.challenger_of)"
            )
            attempt_posts = [url for url in posts if url.endswith("/attempts")]
            assert len(attempt_posts) == 1 and attempt_posts[0].endswith(
                f"/api/projects/{project_id}/attempts"
            )
            page.evaluate("() => window.TimelineUI.refresh()")
            page.wait_for_function(
                "() => window.TimelineUI.getState().snapshot?.shots.find(shot => shot.shot_id"
                " === 'second')?.candidate_count === 2"
            )
            assert "separate consent" in page.locator("#m1-timeline-boundary").inner_text()
            page.locator("#m1-timeline-panel").screenshot(
                path=str(evidence_root / "timeline.png")
            )
            browser.close()
        (evidence_root / "browser.json").write_text(
            json.dumps(
                {"posts": posts, "attemptPosts": attempt_posts, "errors": errors},
                indent=2,
            ), encoding="utf-8",
        )
    ''')
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log")
    server.start()
    try:
        result = subprocess.run(
            [sys.executable, "-", server.base_url, str(evidence_root), project_id,
             takes["second"][0].id],
            input=browser_program,
            text=True,
            timeout=120,
            capture_output=True,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(evidence_root),
                "TMPDIR": str(evidence_root),
            },
        )
        (evidence_root / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (evidence_root / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr
    finally:
        server.stop()

    browser_evidence = json.loads((evidence_root / "browser.json").read_text())
    assert browser_evidence["errors"] == []
    assert len(browser_evidence["attemptPosts"]) == 1
    assert browser_evidence["attemptPosts"][0].endswith(
        f"/api/projects/{project_id}/attempts"
    )
    assert (evidence_root / "timeline.png").is_file()

    reopened = WorkspaceStore(store.root)
    assert len(reopened.list_attached_takes(project_id, scene_id, "first")) == 1
    assert len(reopened.list_attached_takes(project_id, scene_id, "second")) == 2
    assert reopened.list_selections(project_id, scene_id, "first") == [
        selections["first"]
    ]
    assert reopened.list_selections(project_id, scene_id, "second") == [
        selections["second"]
    ]
    persisted = TimelineService(reopened).snapshot(project_id, scene_id)
    assert [shot.candidate_count for shot in persisted.shots] == [1, 2, 0]
    assert [shot.selected_take_id for shot in persisted.shots] == [
        takes["first"][0].id,
        takes["second"][0].id,
        None,
    ]
    assert [shot.selection_revision for shot in persisted.shots] == [1, 1, 0]

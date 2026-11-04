#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Real store/router/Chrome and offline configuration proofs for joint execution."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from typing import Any

import pytest

from openjutsu.casting_service import CastingService
from openjutsu.joint_assets import (
    JOINT_BRIDGE_ID,
    bind_joint_graph,
    validate_joint_inputs,
)
from openjutsu.joint_operation_service import JointOperationService
from openjutsu.joint_recast_graph import JOINT_RECAST_GRAPH_PATH, load_joint_recast_graph
from openjutsu.joint_sdk_runner import (
    JOINT_REQUIRED_CUSTOM_NODES,
    JOINT_REQUIRED_MODELS,
    JointSdkConfigurationError,
    JointSdkRunner,
    load_joint_deployment,
)
from openjutsu.scene_reference_service import SceneReferenceService
from openjutsu.workspace_store import WorkspaceStore
from test_m1_scenes import _client
from test_m2_joint_graph import _joint_plan, _media_workspace
from tools.foundation_runtime import FoundationServer, free_loopback_port


ROOT = Path(__file__).resolve().parents[1]


def _counts(store: WorkspaceStore) -> dict[str, int]:
    tables = (
        "operations", "preparation_bindings", "attempts", "joint_operations",
        "joint_attempts", "attempt_events",
    )
    with sqlite3.connect(f"file:{store.root / 'workspace.sqlite3'}?mode=ro", uri=True) as db:
        return {
            table: int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in tables
        }


def _ready_bundle(
    store: WorkspaceStore,
    project_id: str,
    scene_id: str,
    values: dict[str, Any],
    reference_asset_id: str | None = None,
) -> tuple[Any, str, Any]:
    plan_record = CastingService(store).create_plan(
        _joint_plan(project_id, scene_id, values)
    )
    service = SceneReferenceService(store)
    bundle = service.validate_and_bind(
        project_id, scene_id, "second", plan_record.asset_id,
        reference_asset_id or values["scene"].asset_id, None,
    )
    asset_id = service.bundle_asset_by_binding(project_id, bundle.binding_sha256)
    bundle = service.set_human_inspection(project_id, asset_id, "accepted")
    for target in bundle.targets:
        bundle = service.append_rights_record(
            project_id, asset_id, target.target_id,
            source_performer_authority=True,
            replacement_likeness_consent=True,
            license_reference=f"Signed joint release {target.target_id}",
            reviewer_name="Operator",
            state="accepted",
        )
    return plan_record, asset_id, bundle


def test_joint_operation_is_durable_idempotent_and_removes_single_target_collapse(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    plan_record, bundle_asset_id, _bundle = _ready_bundle(
        store, project_id, scene_id, values
    )
    service = JointOperationService(store)
    def resolve(asset: str, seed: int = 117):
        return service.resolve(
            project_id, scene_id, "second", plan_record.asset_id, asset, seed,
            rights_attested=True,
        )

    operation = resolve(bundle_asset_id)
    identical = resolve(bundle_asset_id)
    assert identical == operation
    assert operation == service.get(project_id, operation.id)
    attempt, _created = service.authorize(
        project_id, operation.id, f"joint-output-{operation.fingerprint}",
        operation.backend_profile, consent=True,
    )
    output = store.stage_asset(
        project_id, "joint-output.mp4", io.BytesIO(b"joint-output"),
        role="joint_attempt_output", protected=True,
    )
    durable_output = store.record_joint_attempt_output(
        project_id=project_id, operation_id=operation.id, attempt_id=attempt.id,
        provider_job_id="provider-joint-test", output_asset_id=output.asset_id,
        output_sha256=output.sha256, frame_count=141,
    )
    assert durable_output == store.record_joint_attempt_output(
        project_id=project_id, operation_id=operation.id, attempt_id=attempt.id,
        provider_job_id="provider-joint-test", output_asset_id=output.asset_id,
        output_sha256=output.sha256, frame_count=141,
    )
    assert durable_output == store.get_joint_attempt_output(project_id, attempt.id)
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        with pytest.raises(sqlite3.IntegrityError, match="joint attempt output is immutable"):
            db.execute(
                "UPDATE joint_attempt_outputs SET frame_count=140 WHERE attempt_id=?",
                (attempt.id,),
            )
    assert [target.source_track_id for target in operation.targets] == [
        "left-person", "right-person",
    ]
    assert [target.replacement_character_id for target in operation.targets] == [
        values["left"][0], values["right"][0],
    ]
    assert operation.captions == tuple(
        target.replacement_caption for target in operation.targets
    )
    assert operation.backend_profile == "joint_sdk_v1"
    assert operation.rights_attested is True
    public = operation.public_json()
    assert "asset_id" not in json.dumps(public)
    assert str(tmp_path) not in json.dumps(public)

    changed_seed = resolve(bundle_asset_id, 118)
    assert changed_seed.id != operation.id
    assert changed_seed.fingerprint != operation.fingerprint

    changed_reference = store.stage_asset(
        project_id,
        "joint-reference-v2.png",
        io.BytesIO(
            store.resolve_asset(values["scene"].asset_id).path.read_bytes() + b"\x00changed"
        ),
        role="joint_scene_reference",
        protected=True,
    )
    changed_plan, changed_asset, changed_bundle = _ready_bundle(
        store, project_id, scene_id, values, changed_reference.asset_id
    )
    assert changed_bundle.scene_reference_sha256 != operation.scene_reference_sha256
    changed_reference_operation = service.resolve(
        project_id, scene_id, "second", changed_plan.asset_id, changed_asset, 117,
        rights_attested=True,
    )
    assert changed_reference_operation.id != operation.id

    rights_service = SceneReferenceService(store)
    latest = rights_service.append_rights_record(
        project_id, bundle_asset_id, operation.targets[0].target_id,
        source_performer_authority=True, replacement_likeness_consent=True,
        license_reference="Signed joint release revision 2", reviewer_name="Operator",
        state="accepted",
    )
    changed_rights = service.resolve(
        project_id, scene_id, "second", plan_record.asset_id, bundle_asset_id, 117,
        rights_attested=True,
    )
    assert changed_rights.bundle_sha256 == latest.content_sha256
    assert changed_rights.id != operation.id

    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0
        assert db.execute(
            "SELECT COUNT(*) FROM joint_operations"
        ).fetchone()[0] == 4
        with pytest.raises(sqlite3.IntegrityError, match="joint operation is immutable"):
            db.execute("UPDATE joint_operations SET seed=999")


def test_joint_resolution_fails_closed_without_accepted_human_and_rights(
    tmp_path: Path,
) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    plan_record = CastingService(store).create_plan(
        _joint_plan(project_id, scene_id, values)
    )
    service = SceneReferenceService(store)
    bundle = service.validate_and_bind(
        project_id, scene_id, "second", plan_record.asset_id,
        values["scene"].asset_id, None,
    )
    bundle_asset_id = service.bundle_asset_by_binding(project_id, bundle.binding_sha256)
    operations = JointOperationService(store)
    for shot, rights, message in (
        ("second", False, "explicit rights attestation"),
        ("second", True, "accepted human review"),
        ("missing", True, "joint shot is not present"),
    ):
        with pytest.raises(Exception, match=message):
            operations.resolve(
                project_id, scene_id, shot, plan_record.asset_id, bundle_asset_id,
                117, rights_attested=rights,
            )
    assert _counts(store)["joint_operations"] == 0


def test_real_http_status_is_read_only_and_authorization_is_explicit_and_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    plan_record, bundle_asset_id, _bundle = _ready_bundle(
        store, project_id, scene_id, values
    )
    locator = SceneReferenceService(store).bundle_locator(
        project_id, bundle_asset_id
    )
    before = _counts(store)
    for key in ("COMFY_API_KEY", "COMFY_BASE_URL", "COMFY_SDK_ASSET_BRIDGE"):
        monkeypatch.delenv(key, raising=False)
    for _module, client in _client(store.root):
        created = client.post(
            f"/api/projects/{project_id}/joint-operations",
            json={
                "scene_revision_id": scene_id,
                "shot_id": "second",
                "bundle_id": locator,
                "cast_plan_sha256": plan_record.sha256,
                "seed": 117,
                "backend_profile": "sdk",
                "rights_attested": True,
            },
        )
        assert created.status_code == 201, created.text
        operation = created.json()
        assert operation["targets"][0]["source_track_id"] == "left-person"
        assert operation["attempts"] == []
        assert operation["provider_attempt_submitted"] is False
        assert "asset_id" not in created.text and str(tmp_path) not in created.text

        read = client.get(
            f"/api/projects/{project_id}/joint-operations/{operation['operation_id']}"
        )
        assert read.status_code == 200, read.text
        assert read.json()["attempts"] == []
        assert _counts(store) == before | {"joint_operations": 1}

        authorize_path = (
            f"/api/projects/{project_id}/joint-operations/"
            f"{operation['operation_id']}/authorize"
        )
        authorize_payload = {
            "client_request_id": f"joint-{operation['fingerprint']}",
            "backend_profile": "sdk",
            "consent": True,
        }
        blocked = client.post(
            authorize_path,
            json=authorize_payload,
        )
        assert blocked.status_code == 503, blocked.text
        assert blocked.json()["detail"]["code"] == "missing_comfy_api_key"
        assert blocked.json()["detail"]["environment_variable"] == "COMFY_API_KEY"
        assert _counts(store)["joint_attempts"] == 0

        monkeypatch.setenv("COMFY_API_KEY", "for-test-local-configuration")
        monkeypatch.setenv("COMFY_BASE_URL", "https://joint-fixture.invalid")
        monkeypatch.setenv("COMFY_SDK_ASSET_BRIDGE", "openjutsu-v1")
        authorized = client.post(
            authorize_path,
            json=authorize_payload,
        )
        assert authorized.status_code == 201, authorized.text
        attempt = authorized.json()["attempts"][0]
        assert attempt["state"] == "authorized_not_submitted"
        assert authorized.json()["provider_attempt_submitted"] is False
        repeat = client.post(
            authorize_path,
            json=authorize_payload,
        )
        assert repeat.status_code == 200, repeat.text
        assert repeat.json()["attempts"][0]["id"] == attempt["id"]
    assert _counts(store) == before | {"joint_operations": 1, "joint_attempts": 1}
    assert _counts(store)["operations"] == 0


def test_joint_asset_binding_uses_real_graph_bytes_and_strips_local_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    _plan, _bundle_asset, bundle = _ready_bundle(store, project_id, scene_id, values)
    graph = load_joint_recast_graph(JOINT_RECAST_GRAPH_PATH)
    captions = tuple(target.replacement_caption for target in bundle.targets)
    plan, files, fingerprint = validate_joint_inputs(
        graph.workflow,
        store.resolve_asset(values["source"].asset_id).path,
        store.resolve_asset(values["scene"].asset_id).path,
        captions=captions,
        seed=117,
    )
    assert plan.output_node_id != "751"
    assert plan.effective_graph_sha256 == graph.effective_hash(
        captions=captions,
        source_sha256=bundle.source_sha256,
        scene_reference_sha256=bundle.scene_reference_sha256,
        seed=117,
    )
    assert len(fingerprint) == 64

    operations: list[str] = []

    class Asset:
        def __init__(self, name: str, data: bytes) -> None:
            self.name = name
            self.data = data

        def as_reference(self) -> dict[str, str]:
            return {"__type": "core/ASSET", "name": self.name}

    class Client:
        def __init__(self) -> None:
            self.assets = SimpleNamespace(from_bytes=self._from_bytes)
            self.workflows = SimpleNamespace(from_json=self._from_json)

        def _from_bytes(self, data: bytes, *, filename: str) -> Asset:
            operations.append(f"upload:{filename}")
            return Asset(filename, data)

        def _from_json(self, workflow: dict[str, Any]) -> SimpleNamespace:
            operations.append("build-workflow")
            return SimpleNamespace(graph=workflow)

    fake = Client()
    bound = bind_joint_graph(fake, graph.workflow, plan, files)
    graph_out = bound.graph
    assert operations[:2] == [
        f"upload:{plan.source_sha256}.mp4",
        f"upload:{plan.scene_reference_sha256}.png",
    ]
    assert "submit" not in operations
    bridge = graph_out[JOINT_BRIDGE_ID]
    assert bridge["class_type"] == "OpenJutsuJointAssetPlan"
    assert json.loads(bridge["inputs"]["plan"]) == plan.bridge_payload()
    assert graph_out[plan.source_node_id]["inputs"]["video"] == {
        "__type": "core/ASSET", "name": f"{plan.source_sha256}.mp4",
    }
    assert graph_out[plan.scene_reference_node_id]["inputs"]["image"] == {
        "__type": "core/ASSET", "name": f"{plan.scene_reference_sha256}.png",
    }
    assert graph_out[plan.output_node_id]["inputs"]["filename_prefix"] == (
        f"openjutsu/joint/{plan.effective_graph_sha256}"
    )
    serialized = json.dumps(graph_out)
    assert "joint-source.mp4" not in serialized
    assert "joint-scene-reference.png" not in serialized
    assert str(tmp_path) not in serialized

    changed = json.loads(json.dumps(graph.workflow))
    changed[graph.output_node_id]["class_type"] = "VHS_VideoCombine"
    with pytest.raises(ValueError, match="Unsupported joint graph"):
        plan.validate_workflow(changed)


def test_joint_bridge_node_and_deployment_requirements_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    input_root = tmp_path / "input"
    input_root.mkdir()
    (input_root / "source.mp4").write_bytes(b"source")
    (input_root / "reference.png").write_bytes(b"reference")
    monkeypatch.setitem(sys.modules, "folder_paths", SimpleNamespace(
        get_input_directory=lambda: str(input_root),
        get_annotated_filepath=lambda name: str(input_root / name),
    ))
    spec = importlib.util.spec_from_file_location(
        "joint_bridge", ROOT / "custom_nodes/openjutsu_assets/__init__.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    payload = json.dumps({
        "schema_version": 1, "caption_count": 2, "captions": ["a becomes b", "c becomes d"],
        "graph_sha256": "0" * 64, "effective_graph_sha256": "1" * 64, "seed": 117,
    })
    assert module.OpenJutsuJointAssetPlan().bind(
        payload, "source.mp4", "reference.png"
    ) == ("source.mp4", "reference.png")

    deployment = load_joint_deployment()
    assert JOINT_REQUIRED_MODELS <= deployment.models
    assert JOINT_REQUIRED_CUSTOM_NODES <= deployment.custom_nodes
    assert deployment.license == "MIT"
    assert deployment.upstream_commit == "19304d8023bc4a78a4c412d1be5e156f72540852"

    for key, expected in (
        ("COMFY_API_KEY", "missing_comfy_api_key"),
        ("COMFY_BASE_URL", "missing_comfy_base_url"),
        ("COMFY_SDK_ASSET_BRIDGE", "sdk_bridge_not_configured"),
    ):
        environment = {
            "COMFY_API_KEY": "local-test-configuration-only",
            "COMFY_BASE_URL": "https://joint-fixture.invalid",
            "COMFY_SDK_ASSET_BRIDGE": "openjutsu-v1",
        }
        environment.pop(key)
        monkeypatch.setattr(os, "environ", environment)
        with pytest.raises(JointSdkConfigurationError) as error:
            JointSdkRunner()
        assert error.value.code == expected
        assert error.value.as_dict()["error"]["code"] == expected

    environment = {
        "COMFY_API_KEY": "local-test-configuration-only",
        "COMFY_BASE_URL": "https://joint-fixture.invalid",
        "COMFY_SDK_ASSET_BRIDGE": "openjutsu-v1",
    }
    monkeypatch.setattr(os, "environ", environment)
    with pytest.raises(JointSdkConfigurationError, match="joint_model_missing"):
        JointSdkRunner(models={}, custom_nodes=JOINT_REQUIRED_CUSTOM_NODES)
    with pytest.raises(JointSdkConfigurationError, match="joint_custom_node_missing"):
        JointSdkRunner(models=JOINT_REQUIRED_MODELS, custom_nodes=())

    monkeypatch.setenv("COMFY_BASE_URL", "https://cloud.comfy.org")
    runner = JointSdkRunner(
        api_key="for-test-local-configuration",
        base_url="https://joint-explicit-fixture.invalid",
        asset_bridge="openjutsu-v1",
        models=JOINT_REQUIRED_MODELS,
        custom_nodes=JOINT_REQUIRED_CUSTOM_NODES,
    )
    client = runner.client()
    assert repr(client) == (
        "Comfy(base_url='https://joint-explicit-fixture.invalid', authenticated=True)"
    )
    assert os.environ["COMFY_BASE_URL"] == "https://cloud.comfy.org"
    client.close()


def test_real_chrome_joint_desk_authorizes_once_and_status_never_posts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, project_id, scene_id, values = _media_workspace(tmp_path)
    plan_record = CastingService(store).create_plan(
        _joint_plan(project_id, scene_id, values)
    )
    evidence_root = tmp_path / "browser-evidence"
    evidence_root.mkdir()
    browser_program = dedent(r'''
        import json, sys, time
        from pathlib import Path
        from playwright.sync_api import sync_playwright

        base_url, evidence_root, project_id, scene_id, plan_hash, reference_path = sys.argv[1:]
        evidence_root = Path(evidence_root)
        requests, posts, errors = [], [], []
        def document_text(page):
            return page.locator("#advanced-studio").inner_text()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1440, "height": 1500})
            page.on("request", lambda request: (
                requests.append((request.method, request.url)),
                posts.append(request.url) if request.method == "POST" else None,
            ))
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.StudioUI)")
            page.evaluate("() => window.StudioUI.finishWalkthrough()")
            page.locator("#advanced-studio > summary").click()
            page.wait_for_selector("#project-select", state="visible")
            page.select_option("#project-select", project_id)
            page.wait_for_function("() => window.M1UI.getState().scenes.length === 1")
            page.select_option("#m1-joint-scene-select", scene_id)
            page.evaluate("() => window.M1UI.refresh()")
            page.wait_for_function("() => window.M1UI.getState().jointPlans.length === 1")
            page.select_option("#m1-joint-plan-select", plan_hash)
            page.set_input_files("#m1-joint-reference", reference_path)
            page.click("#m1-joint-bind")
            page.wait_for_function("() => Boolean(window.M1UI.getState().jointBundle)")
            page.click("#m1-joint-human-accept")
            page.wait_for_function(
                "() => window.M1UI.getState().jointBundle?.human_inspection_state === 'accepted'"
            )
            targets = page.evaluate(
                "() => window.M1UI.getState().jointBundle.targets.map((target) => target.target_id)"
            )
            for index, target_id in enumerate(targets):
                row = page.locator("#m1-joint-targets > li").nth(index)
                row.locator("input[type=checkbox]").nth(0).check()
                row.locator("input[type=checkbox]").nth(1).check()
                row.locator("input[type=text]").nth(0).fill(
                    f"Signed joint release {target_id}"
                )
                row.locator("input[type=text]").nth(1).fill("Operator")
                row.locator("select").select_option("accepted")
                row.locator("button").click()
                page.wait_for_function(
                    f"() => window.M1UI.getState().jointBundle?.rights_records[{index}]?.state === 'accepted'"
                )
            page.wait_for_function(
                "() => window.M1UI.getState().jointBundle?.execution_ready === true"
            )
            page.fill("#m1-joint-seed", "117")
            page.click("#m1-joint-operation-resolve")
            page.wait_for_function("() => Boolean(window.M1UI.getState().jointOperation)")
            state = page.evaluate("() => window.M1UI.getState()")
            assert len(state["jointOperation"]["targets"]) == 2
            assert state["jointOperation"]["provider_attempt_submitted"] is False
            assert document_text(page).find(state["jointOperation"]["graph_sha256"]) >= 0
            page.check("#m1-joint-consent")
            page.click("#m1-joint-authorize")
            page.wait_for_function(
                "() => window.M1UI.getState().jointAttempts.length === 1"
            )
            attempt_state = page.evaluate(
                "() => window.M1UI.getState().jointAttempts[0].state"
            )
            assert attempt_state == "authorized_not_submitted"
            posts.clear(); requests.clear()
            page.click("#m1-joint-status")
            page.wait_for_function(
                "() => window.M1UI.getState().jointAttempts.length === 1"
            )
            time.sleep(0.25)
            assert posts == []
            assert all(method == "GET" for method, _url in requests)
            page.locator("#m1-joint-operation-facts").screenshot(
                path=str(evidence_root / "joint-execution-desk.png")
            )
            browser.close()
        (evidence_root / "browser.json").write_text(
            json.dumps({"posts": posts, "requests": requests, "errors": errors}, indent=2),
            encoding="utf-8",
        )
    ''')

    import tools.foundation_runtime as runtime
    original_environment = runtime.child_environment

    def configured_environment(data_dir: Path) -> dict[str, str]:
        return original_environment(data_dir) | {
            "COMFY_API_KEY": "local-browser-configuration-only",
            "COMFY_BASE_URL": "https://joint-browser-fixture.invalid",
            "COMFY_SDK_ASSET_BRIDGE": "openjutsu-v1",
        }

    monkeypatch.setattr(runtime, "child_environment", configured_environment)
    server = FoundationServer(free_loopback_port(), store.root, tmp_path / "server.log")
    server.start()
    try:
        result = subprocess.run(
            [sys.executable, "-", server.base_url, str(evidence_root), project_id,
             scene_id, plan_record.sha256,
             str(tmp_path / "media" / "input" / "foundation-primary.png")],
            input=browser_program, text=True, timeout=120, capture_output=True,
            env={"PATH": os.environ["PATH"], "HOME": str(evidence_root),
                 "TMPDIR": str(evidence_root)},
        )
        (evidence_root / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (evidence_root / "stderr.log").write_text(result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stderr
    finally:
        server.stop()
    evidence = json.loads((evidence_root / "browser.json").read_text(encoding="utf-8"))
    assert evidence["errors"] == []
    assert evidence["posts"] == []
    assert (evidence_root / "joint-execution-desk.png").is_file()
    assert _counts(store) == {
        "operations": 0, "preparation_bindings": 0, "attempts": 0,
        "joint_operations": 1, "joint_attempts": 1, "attempt_events": 0,
    }

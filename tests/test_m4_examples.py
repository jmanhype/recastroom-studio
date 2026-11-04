# SPDX-License-Identifier: MIT
"""Real-subprocess proofs for every shipped RecastRoom developer example."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import subprocess
import sys

import requests

from openjutsu.webhook_service import WebhookService
from openjutsu.event_projection import EventProjectionService
from openjutsu.workspace_store import WorkspaceStore
from test_m4_evidence_export import accepted_evidence
from tools.foundation_runtime import FoundationServer, child_environment, free_loopback_port


REPO = Path(__file__).resolve().parents[1]
EXAMPLES = REPO / "examples" / "developer"
PYTHON = Path(sys.executable)
PUBLIC_OUTPUT_MARKERS = (
    "/users/", "/tmp/", "workspace.sqlite3", "asset_id", "api_key", "credential", "authorization:",
    "traceback", "run.comfy", "api.openai.com", "anthropic.com", "replicate.com", "fal.run",
)


def run_example(name: str, arguments: list[str], data_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(PYTHON), str(EXAMPLES / name), *arguments], cwd=REPO,
        env=child_environment(data_dir), capture_output=True, text=True, timeout=45, check=False)


def assert_public_output(*values: str) -> None:
    assert all(not any(m in value.casefold() for m in PUBLIC_OUTPUT_MARKERS) for value in values)


def no_spend_counts(root: Path) -> tuple[int, int]:
    with sqlite3.connect(root / "workspace.sqlite3") as db:
        sql = ("SELECT (SELECT COUNT(*) FROM provider_receipts),"
               "(SELECT COUNT(*) FROM attempts WHERE mode != 'dry_run')")
        return tuple(db.execute(sql).fetchone())


def documented_example_commands() -> list[str]:
    readme = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```bash\n(.*?)```", readme, flags=re.DOTALL)
    return [
        line
        for block in blocks
        for line in block.splitlines()
        if line.startswith(".venv/bin/python examples/developer/")
    ]


def documented_environment(data_dir: Path, **values: object) -> dict[str, str]:
    environment = child_environment(data_dir)
    environment.pop("PYTHONPATH", None)
    environment.update({key: str(value) for key, value in values.items()})
    return environment


def test_examples_use_real_local_api_cli_mcp_and_signed_webhook(
    tmp_path: Path, m3_studio_evidence: Path
) -> None:
    store, _root, project_id = accepted_evidence(tmp_path, m3_studio_evidence)
    scene = store.list_scene_revisions(project_id)[0]
    take = next(t for shot in scene.shots for t in
                store.list_attached_takes(project_id, scene.id, shot.id))
    webhook_attempt = EventProjectionService(store).list(project_id, limit=200)[-1].attempt_id
    before = no_spend_counts(store.root)
    before_reviews = len(store.list_reviews(take.id))
    server = FoundationServer(free_loopback_port(), store.root,
                              tmp_path / "developer-examples-server.log",
                              test_lifespan="off")
    server.start()
    receiver: subprocess.Popen[str] | None = None
    try:
        common = ["--server", server.base_url, "--timeout", "10"]
        status = run_example("api_status.py",
                             ["--project-id", project_id, *common], store.root)
        assert status.returncode == 0, status.stderr
        status_payload = json.loads(status.stdout)
        assert status_payload["health"]["backend"] == "dry_run"
        assert status_payload["queue"] and status_payload["events"]

        export_path = tmp_path / "m4-example-evidence.json"
        exported = run_example("export_evidence.py",
                               [project_id, "--output", str(export_path), *common],
                               store.root)
        assert exported.returncode == 0, exported.stderr
        export_payload = json.loads(exported.stdout)
        exact_bytes = export_path.read_bytes()
        assert export_payload["api_and_cli_match"] is True
        assert export_payload["canonical_sha256"] == hashlib.sha256(exact_bytes).hexdigest()
        assert export_payload["canonical_sha256"] != export_payload["content_sha256"]

        reviewed = run_example("review_take.py", [
            take.id, "--verdict", "needs_review", "--note",
            "Developer example reviewed the deterministic take", *common
        ], store.root)
        assert reviewed.returncode == 0, reviewed.stderr
        review_payload = json.loads(reviewed.stdout)
        assert review_payload["take_id"] == take.id
        assert len(store.list_reviews(take.id)) == before_reviews + 1

        mcp = run_example("mcp_client.py", common, store.root)
        assert mcp.returncode == 0, mcp.stderr
        mcp_payload = json.loads(mcp.stdout)
        assert mcp_payload["initialize"]["serverInfo"]["name"] == "recastroom_mcp"
        assert "recastroom_list_events" in mcp_payload["tools"]
        assert mcp_payload["health"]["backend"] == "dry_run"

        signing_secret = secrets.token_urlsafe(32)
        receiver_port = free_loopback_port()
        receiver = subprocess.Popen(
            [str(PYTHON), str(EXAMPLES / "webhook_receiver.py"), "--port",
             str(receiver_port), "--secret", signing_secret], cwd=REPO,
            env=child_environment(store.root), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        ready = json.loads(receiver.stdout.readline() if receiver.stdout else "")
        assert ready == {"host": "loopback", "listening": True, "port": receiver_port}
        base = f"{server.base_url}/api/developer/v1/projects/{project_id}/webhooks"
        registration = requests.post(base, timeout=10, json={
            "url": f"http://127.0.0.1:{receiver_port}/webhook", "secret": signing_secret,
            "events": ("m4_example_signal",)})
        assert registration.status_code == 201, registration.text
        assert "secret" not in registration.text
        with store._transaction() as db:
            store._event(db, str(webhook_attempt), "m4_example_signal", {"public": True})
        service = WebhookService(WorkspaceStore(store.root), timeout_seconds=1,
                                 retry_delays_seconds=(0, 0, 0))
        with requests.Session() as session:
            outcomes = service.dispatch_pending(project_id, session.post)
        assert len(outcomes) == 1 and outcomes[0].status == "succeeded"
        receiver_stdout, receiver_stderr = receiver.communicate(timeout=10)
        assert receiver.returncode == 0, receiver_stdout + receiver_stderr
        receipt = json.loads(receiver_stdout.splitlines()[-1])
        assert receipt["event_kind"] == "m4_example_signal"
        assert receipt["signature_verified"] is True
        assert_public_output(status.stdout, exported.stdout, reviewed.stdout, mcp.stdout,
                             receiver_stdout, receiver_stderr)
        receiver = None
    finally:
        if receiver is not None and receiver.poll() is None:
            receiver.terminate()
            receiver.wait(timeout=5)
        server.stop()

    assert no_spend_counts(store.root) == before
    assert before[1] == 0


def test_readme_commands_execute_with_setup_venv_and_real_services(
    tmp_path: Path, m3_studio_evidence: Path
) -> None:
    commands = documented_example_commands()
    assert {command.split()[1].rsplit("/", 1)[-1] for command in commands} == {
        "api_status.py", "export_evidence.py", "mcp_client.py",
        "review_take.py", "webhook_receiver.py",
    }
    assert Path(sys.executable).resolve() == (REPO / ".venv/bin/python").resolve()

    unavailable = documented_environment(
        tmp_path, PROJECT_ID="0" * 32, RECASTROOM_SERVER="http://127.0.0.1:9"
    )
    negative = subprocess.run(
        commands[0], cwd=REPO, env=unavailable, capture_output=True, text=True,
        timeout=15, check=False, shell=True)
    assert negative.returncode == 2, negative.stdout + negative.stderr
    assert json.loads(negative.stderr)["error"]["code"] == "SERVER_UNREACHABLE"
    assert "Traceback" not in negative.stderr

    store, _root, project_id = accepted_evidence(tmp_path, m3_studio_evidence)
    scene = store.list_scene_revisions(project_id)[0]
    take = next(t for shot in scene.shots for t in
                store.list_attached_takes(project_id, scene.id, shot.id))
    webhook_attempt = EventProjectionService(store).list(project_id, limit=200)[-1].attempt_id
    before = no_spend_counts(store.root)
    server = FoundationServer(free_loopback_port(), store.root,
                              tmp_path / "readme-server.log", test_lifespan="off")
    server.start()
    receiver: subprocess.Popen[str] | None = None
    try:
        secret = secrets.token_urlsafe(32)
        receiver_port = free_loopback_port()
        output = REPO / "readme-evidence.json"
        common = documented_environment(
            store.root, PROJECT_ID=project_id, TAKE_ID=take.id,
            REVIEW_NOTE="README command review", RECASTROOM_SERVER=server.base_url,
            EVIDENCE_OUTPUT="readme-evidence.json", WEBHOOK_PORT=receiver_port,
            WEBHOOK_SECRET=secret)

        def copied(name: str) -> subprocess.CompletedProcess[str]:
            command = next(item for item in commands if f"/{name}" in item)
            return subprocess.run(
                command, cwd=REPO, env=common, capture_output=True, text=True,
                timeout=45, check=False, shell=True)

        status = copied("api_status.py")
        assert status.returncode == 0, status.stderr
        status_payload = json.loads(status.stdout)
        assert status_payload["health"]["backend"] == "dry_run"

        exported = copied("export_evidence.py")
        assert exported.returncode == 0, exported.stderr
        export_payload = json.loads(exported.stdout.splitlines()[0])
        assert export_payload["api_and_cli_match"] is True
        assert exported.stdout.splitlines()[1].split()[0] == export_payload["canonical_sha256"]
        assert hashlib.sha256(output.read_bytes()).hexdigest() == export_payload["canonical_sha256"]

        reviewed = copied("review_take.py")
        assert reviewed.returncode == 0, reviewed.stderr
        assert json.loads(reviewed.stdout)["take_id"] == take.id

        mcp = copied("mcp_client.py")
        assert mcp.returncode == 0, mcp.stderr
        mcp_payload = json.loads(mcp.stdout)
        assert mcp_payload["initialize"]["serverInfo"]["name"] == "recastroom_mcp"
        assert "recastroom_list_events" in mcp_payload["tools"]

        webhook_command = next(item for item in commands if "/webhook_receiver.py" in item)
        receiver = subprocess.Popen(
            webhook_command, cwd=REPO, env=common, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, shell=True, start_new_session=True)
        ready = json.loads(receiver.stdout.readline() if receiver.stdout else "")
        assert ready == {"host": "loopback", "listening": True, "port": receiver_port}
        base = f"{server.base_url}/api/developer/v1/projects/{project_id}/webhooks"
        registration = requests.post(base, timeout=10, json={
            "url": f"http://127.0.0.1:{receiver_port}/webhook", "secret": secret,
            "events": ("readme_example_signal",)})
        assert registration.status_code == 201, registration.text
        with store._transaction() as db:
            store._event(db, str(webhook_attempt), "readme_example_signal", {"public": True})
        service = WebhookService(WorkspaceStore(store.root), timeout_seconds=1,
                                 retry_delays_seconds=(0, 0, 0))
        with requests.Session() as session:
            outcomes = service.dispatch_pending(project_id, session.post)
        assert len(outcomes) == 1 and outcomes[0].status == "succeeded"
        receiver_stdout, receiver_stderr = receiver.communicate(timeout=10)
        assert receiver.returncode == 0, receiver_stdout + receiver_stderr
        assert json.loads(receiver_stdout.splitlines()[-1])["signature_verified"] is True
        assert_public_output(status.stdout, exported.stdout, reviewed.stdout, mcp.stdout,
                             receiver_stdout, receiver_stderr)
        receiver = None
    finally:
        output.unlink(missing_ok=True)
        if receiver is not None and receiver.poll() is None:
            os.killpg(os.getpgid(receiver.pid), signal.SIGTERM)
            receiver.wait(timeout=5)
        server.stop()

    assert no_spend_counts(store.root) == before
    assert before[1] == 0


def test_negative_failure_and_public_safety(tmp_path: Path) -> None:
    result = run_example("api_status.py", [
        "--project-id", "0" * 32, "--server", "http://127.0.0.1:9",
        "--timeout", "0.1"], tmp_path)
    error = json.loads(result.stderr)["error"]
    assert result.returncode == 2 and error["code"] == "SERVER_UNREACHABLE"
    assert "Start" in error["message"] and "Traceback" not in result.stderr
    shipped = [EXAMPLES / "README.md", *sorted(EXAMPLES.glob("*.py"))]
    assert len(list(EXAMPLES.glob("*.py"))) == 5
    for path in shipped:
        text = path.read_text(encoding="utf-8")
        lowered = text.casefold()
        assert not any(marker in lowered for marker in PUBLIC_OUTPUT_MARKERS)
        assert "https://" not in lowered and "mock" not in lowered and "skipif" not in lowered
        assert not re.search(r"(api[_-]?key|token|password)\s*=\s*['\"]", lowered)
    readme = (EXAMPLES / "README.md").read_text(encoding="utf-8").casefold()
    assert all(word in readme for word in ("rights", "review", "dry_run", "v0.4", "v0.5"))

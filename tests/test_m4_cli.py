# SPDX-License-Identifier: MIT
"""Real-process proofs for the M4 RecastRoom developer CLI."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import warnings

import pytest

from openjutsu.cli import build_parser, command_events, command_status, command_review, main
from openjutsu.developer_client import DeveloperClient, DeveloperClientError
from openjutsu.event_projection import EventProjectionService
from openjutsu.m1_types import ExecutionMode
from test_m1_resolution import _resolve, _workspace
from tools.foundation_runtime import FoundationServer, child_environment, free_loopback_port

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`.*")
    from test_m1_worker import _worker


PYTHON = Path(sys.executable)
RECASTROOM_CLI = PYTHON.with_name("recastroom")
REPO = Path(__file__).resolve().parents[1]
PRIVATE_MARKERS = (
    "/users/",
    "/tmp/",
    "workspace.sqlite3",
    "asset_id",
    "api_key",
    "credential",
    "authorization:",
    "localhost",
    "127.0.0.1",
)


def assert_public_output(text: str) -> None:
    lowered = text.casefold()
    assert not any(marker in lowered for marker in PRIVATE_MARKERS)


def run_cli(arguments: list[str], *, data_dir: Path) -> subprocess.CompletedProcess[str]:
    assert RECASTROOM_CLI.is_file()
    return subprocess.run(
        [str(RECASTROOM_CLI), *arguments],
        cwd=REPO,
        env=child_environment(data_dir),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _take_fixture(tmp_path: Path):
    store, scene_id, *character = _workspace(tmp_path)
    operation = _resolve(store, scene_id, tuple(character))
    store.authorize_attempt(operation, "m4-cli", ExecutionMode.DRY_RUN, None)
    with store.worker_lock("m4-cli-worker"):
        assert _worker(store)
    with store._connect() as db:
        take_id = str(
            db.execute("SELECT take_id FROM takes WHERE operation_id=?", (operation.id,)).fetchone()[0]
        )
    return store, operation, take_id


def test_parser_and_typed_client_errors_are_stable() -> None:
    parser = build_parser()
    wired = (
        (["status", "--project-id", "0" * 32, "--json"], command_status),
        (["events", "0" * 32, "--limit", "2", "--offset", "1", "--json"], command_events),
        (["review", "take-1", "--verdict", "keeper", "--note", "checked"], command_review),
    )
    for arguments, handler in wired:
        assert parser.parse_args(arguments).handler is handler

    with pytest.raises(ValueError, match="local loopback"):
        DeveloperClient("https://example.invalid")
    with pytest.raises(DeveloperClientError) as invalid_page:
        DeveloperClient("http://127.0.0.1:9").events("0" * 32, limit=0)
    assert invalid_page.value.code == "INVALID_REQUEST_PARAMETER"
    with pytest.raises(DeveloperClientError) as invalid_review:
        DeveloperClient("http://127.0.0.1:9").review("take-1", "keeper", "")
    assert invalid_review.value.code == "INVALID_REVIEW_REQUEST"


def test_unreachable_and_interrupt_exit_codes_are_stable(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["events", "0" * 32, "--json", "--server", "http://127.0.0.1:9", "--timeout", "0.1"]) == 2
    output = capsys.readouterr()
    error = json.loads(output.err)
    assert error["error"]["code"] == "SERVER_UNREACHABLE"
    assert "Traceback" not in output.err

    def interrupt(args: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr("openjutsu.cli.command_status", interrupt)
    assert main(["status"]) == 130


def test_real_cli_controls_real_local_server_and_reports_public_safe_json(
    tmp_path: Path,
) -> None:
    store, operation, take_id = _take_fixture(tmp_path)
    expected_events = EventProjectionService(store).list(operation.project_id, limit=2, offset=1)
    footprint_sql = "SELECT (SELECT COUNT(*) FROM provider_receipts),(SELECT COUNT(*) FROM attempt_events WHERE kind='submit_started')"
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        submission_before = db.execute(footprint_sql).fetchone()
    server = FoundationServer(
        free_loopback_port(), store.root, tmp_path / "m4-cli-server.log", test_lifespan="off"
    )
    server.start()
    try:
        common = ["--server", server.base_url]

        def succeeded(*arguments: str) -> subprocess.CompletedProcess[str]:
            result = run_cli([*arguments, *common], data_dir=store.root)
            assert result.returncode == 0
            return result

        def failed(*arguments: str) -> subprocess.CompletedProcess[str]:
            result = run_cli([*arguments, *common], data_dir=store.root)
            assert result.returncode == 2 and "Traceback" not in result.stderr
            return result

        health = succeeded("status", "--json")
        health_payload = json.loads(health.stdout)
        assert set(health_payload) == {"health"} and health_payload["health"]["ok"] is True
        assert health_payload["health"]["backend"] == "dry_run"
        assert health.stdout == json.dumps(health_payload, sort_keys=True, separators=(",", ":")) + "\n"

        status = succeeded("status", "--project-id", operation.project_id, "--json")
        status_payload = json.loads(status.stdout)
        assert set(status_payload) == {"health", "queue"}
        assert status_payload["queue"][0]["attempt_id"].startswith("attempt-")

        events = succeeded("events", operation.project_id, "--limit", "2", "--offset", "1", "--json")
        assert json.loads(events.stdout) == [event.as_dict() for event in expected_events]
        human = succeeded("events", operation.project_id)
        assert human.stdout.startswith("EVENTS ") and "EVENT " in human.stdout

        review = succeeded("review", take_id, "--verdict", "keeper", "--note", "CLI comparison reviewed", "--json")
        review_payload = json.loads(review.stdout)
        assert (review_payload["take_id"], review_payload["verdict"]) == (take_id, "keeper")
        assert review_payload["note"] == "CLI comparison reviewed"
        for output in (health.stdout, status.stdout, events.stdout, human.stdout, review.stdout):
            assert_public_output(output)

        missing = failed("events", "0" * 32, "--json")
        assert json.loads(missing.stderr)["error"]["code"] == "PROJECT_NOT_FOUND"
        empty_note = failed("review", take_id, "--verdict", "keeper", "--note", "", "--json")
        assert json.loads(empty_note.stderr)["error"]["code"] == "INVALID_REVIEW_REQUEST"
        invalid_verdict = failed("review", take_id, "--verdict", "invalid", "--note", "checked")
        assert "invalid choice" in invalid_verdict.stderr
    finally:
        server.stop()

    reviews = store.list_reviews(take_id)
    assert len(reviews) == 1
    assert reviews[0].take_id == take_id
    assert reviews[0].verdict.value == "keeper"
    with sqlite3.connect(store.root / "workspace.sqlite3") as db:
        submission_after = db.execute(footprint_sql).fetchone()
    assert submission_after == submission_before

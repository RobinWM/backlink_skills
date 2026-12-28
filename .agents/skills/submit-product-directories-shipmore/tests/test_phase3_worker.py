from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest


SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = SKILL_ROOT / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from agent_browser_adapter import AgentBrowserAdapter, AgentBrowserError  # noqa: E402
from final_action_guard import (  # noqa: E402
    FinalActionError,
    FinalActionJournal,
    prepare_server_final_action_from_env,
    release_server_client_block_from_env,
    server_final_action_fence_enabled,
)
from shipmore_queue_client import (  # noqa: E402
    ShipmoreClientError,
    ShipmoreQueueClient,
    apply_debug_history_view,
    build_parser,
)
from shipmore_worker import run_worker  # noqa: E402
from site_experience_client import (  # noqa: E402
    SiteExperienceClient,
    SiteExperienceError,
    sync_experience_soft,
    validate_experience_note,
)
from visual_closing_lock import (  # noqa: E402
    VisualClosingLock,
    VisualClosingLockError,
    read_lock_status,
)


class RecordingQueueClient(ShipmoreQueueClient):
    def __init__(self, responses=None) -> None:
        super().__init__(
            base_url="https://shipmore.example",
            api_key="test-api-key",
            worker_id="worker-01",
        )
        self.responses = list(responses or [])
        self.posted: list[dict] = []

    def post(self, payload, url=None):
        self.posted.append(payload)
        if self.responses:
            value = self.responses.pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        return {"success": True, **payload}


class ImmediateChild:
    def __init__(self, code: int = 0) -> None:
        self.code = code

    def poll(self):
        return self.code

    def terminate(self) -> None:
        self.code = -15


def test_site_experience_validation_blocks_private_and_secret_content():
    kind, note, obs_date = validate_experience_note(
        "free_tier",
        "Free listing card is at the bottom of the pricing page",
        observed_at="2026-12-28",
    )
    assert (kind, obs_date) == ("free_tier", "2026-12-28")
    assert "Free listing" in note

    bad_cases = [
        ("free_tier", "See https://dir.example/private?token=abc"),
        ("field", "Contact owner@example.com for access"),
        ("field", "Call +1 555 234 5678 before submitting"),
        ("entry", "Use password=secret to unlock"),
        ("entry", "Opaque id abcdefghijklmnopqrstuvwxyz1234567890"),
        ("entry", "Line1\nLine2"),
        ("entry", "pipe | not allowed"),
        ("unknown_kind", "Valid short note"),
    ]
    for bad_kind, bad_note in bad_cases:
        with pytest.raises(SiteExperienceError):
            validate_experience_note(bad_kind, bad_note)

    with pytest.raises(SiteExperienceError):
        validate_experience_note("entry", "Valid note", verified_public=False)


def test_site_experience_soft_sync_never_blocks_on_missing_config_or_http_error(monkeypatch):
    missing = sync_experience_soft(
        base_url="",
        api_key="",
        worker_id="worker-01",
        directory_id="dir-1",
        run_item_id="item-1",
        kind="image",
        note="Logo must be square PNG <= 2MB",
    )
    assert missing["synced"] is False
    assert "missing API config" in missing["note"]

    def failing_record(self, *args, **kwargs):
        raise SiteExperienceError("HTTP 500")

    monkeypatch.setattr(SiteExperienceClient, "record_experience", failing_record)
    failed = sync_experience_soft(
        base_url="https://shipmore.example",
        api_key="test-key",
        worker_id="worker-01",
        directory_id="dir-1",
        run_item_id="item-1",
        kind="image",
        note="Logo must be square PNG <= 2MB",
    )
    assert failed["synced"] is False
    assert "HTTP 500" in failed["note"]


def test_visual_closing_lock_enforces_single_holder_and_reports_status(tmp_path):
    lock_file = tmp_path / "visual-closing.lock"
    assert read_lock_status(lock_file)["locked"] is False

    first = VisualClosingLock(run_item_id="item-close-1", worker_id="w1", lock_path=lock_file)
    second = VisualClosingLock(run_item_id="item-close-2", worker_id="w2", lock_path=lock_file)
    first.acquire()
    try:
        status = read_lock_status(lock_file)
        assert status["locked"] is True
        assert status["holder"]["runItemId"] == "item-close-1"
        with pytest.raises(VisualClosingLockError, match="currently owns"):
            second.acquire(timeout_seconds=0)
    finally:
        first.release()

    assert read_lock_status(lock_file)["locked"] is False
    second.acquire()
    second.release()


def test_queue_client_phase3_claim_defer_and_fencing_payloads():
    client = RecordingQueueClient()

    client.claim(
        "run-1",
        300,
        host_id="host-a",
        provider="ego-browser",
        claim_phase="auto",
    )
    assert client.posted[-1] == {
        "operation": "claim",
        "runId": "run-1",
        "workerId": "worker-01",
        "leaseSeconds": 300,
        "hostId": "host-a",
        "provider": "ego-browser",
        "claimPhase": "auto",
    }

    client.defer(
        "item-1",
        "awaiting_email",
        delay_seconds=60,
        preferred_host_id="host-a",
        preferred_provider="ego-browser",
        recovery_note="Waiting for magic link email",
        submission_status="awaiting_email_verification",
    )
    deferred = client.posted[-1]
    assert deferred["operation"] == "defer"
    assert deferred["reason"] == "awaiting_email"
    assert deferred["phase"] == "regular"
    assert deferred["notBeforeAt"].endswith("Z")
    assert deferred["preferredHostId"] == "host-a"
    assert deferred["submissionStatus"] == "awaiting_email_verification"

    # Rejects raw email or secret query URL in recoveryNote.
    with pytest.raises(ShipmoreClientError, match="recoveryNote"):
        client.defer("item-1", "awaiting_email", recovery_note="Sent to user@example.com")
    with pytest.raises(ShipmoreClientError, match="recoveryNote"):
        client.defer(
            "item-1",
            "manual_verification",
            recovery_note="Resume at https://dir.example/login?token=abc",
        )
    # Rejects terminal submissionStatus on defer.
    with pytest.raises(ShipmoreClientError, match="submissionStatus"):
        client.defer("item-1", "awaiting_email", submission_status="published")

    # Prepare & release server fencing payloads.
    client.prepare_final_action("item-1", "submit", idempotency_key="k1", host_id="host-a")
    assert client.posted[-1] == {
        "operation": "prepare_final_action",
        "runItemId": "item-1",
        "workerId": "worker-01",
        "actionType": "submit",
        "idempotencyKey": "k1",
        "hostId": "host-a",
    }
    client.release_client_blocked_final_action(
        "item-1",
        "submit",
        matched_requests=0,
        url_changed=False,
        observer_failed=False,
        reason="URL is required",
        interaction_attempts=1,
    )
    assert client.posted[-1] == {
        "operation": "release_client_blocked_final_action",
        "runItemId": "item-1",
        "workerId": "worker-01",
        "actionType": "submit",
        "matchedRequests": 0,
        "urlChanged": False,
        "observerFailed": False,
        "reason": "URL is required",
    }

    client.heartbeat("item-1", 300, host_id="host-a", provider="ego-browser")
    assert client.posted[-1] == {
        "operation": "heartbeat",
        "runItemId": "item-1",
        "workerId": "worker-01",
        "leaseSeconds": 300,
        "hostId": "host-a",
        "provider": "ego-browser",
    }

    with pytest.raises(ShipmoreClientError, match="zero matchedRequests"):
        client.release_client_blocked_final_action(
            "item-1",
            "submit",
            matched_requests=1,
            url_changed=False,
            observer_failed=False,
            reason="URL is required",
        )


def test_debug_history_view_preserves_phase3_scheduling_and_directory_experiences(monkeypatch):
    monkeypatch.setenv("SHIPMORE_DEBUG_IGNORE_HISTORY", "1")
    payload = {
        "success": True,
        "reason": "claimed",
        "data": {
            "id": "item-1",
            "productDirectoryId": "pd-1",
            "submissionStatus": "published",
            "exactResult": "old result",
            "schedulePhase": "closing",
            "deferReason": "manual_verification",
            "deferCount": 1,
            "recoveryNote": "Stopped before Turnstile",
            "crossHostTakeover": True,
            "directoryExperiences": [
                {"kind": "free_tier", "note": "Basic free at bottom", "observedAt": "2026-12-28"}
            ],
        },
    }
    masked = apply_debug_history_view(payload)
    assert masked["data"]["submissionStatus"] == "not_attempted"
    assert masked["data"]["exactResult"] is None
    assert masked["data"]["schedulePhase"] == "closing"
    assert masked["data"]["crossHostTakeover"] is True
    assert len(masked["data"]["directoryExperiences"]) == 1


def test_server_final_action_fence_integrates_with_adapter_and_blocks_cross_host_duplicate(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SHIPMORE_FINAL_ACTION_JOURNAL_DIR", str(tmp_path))
    monkeypatch.setattr("agent_browser_adapter.refresh_lease_from_env", lambda *a, **k: {"success": True})

    # Server denies duplicate cross-host submit before local click runs.
    def deny_prepare(self, *args, **kwargs):
        return {
            "success": False,
            "allowed": False,
            "reason": "final_action_already_prepared",
            "finalActionId": "fa-1",
            "state": "prepared",
            "completionEventId": "srv-evt-1",
        }

    monkeypatch.setattr(ShipmoreQueueClient, "prepare_final_action", deny_prepare)

    clicked = {"count": 0}

    def runner(command, **kwargs):
        joined = " ".join(command)
        if " click " in f" {joined} ":
            clicked["count"] += 1
        if "is visible" in joined:
            return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {"visible": True}}), "")
        if "is enabled" in joined:
            return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {"enabled": True}}), "")
        return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {}}), "")

    adapter = AgentBrowserAdapter(
        "item-fenced",
        runner=runner,
        env={
            "BACKLINK_APP_URL": "https://shipmore.example",
            "SHIPMORE_API_KEY": "test-key",
            "BACKLINK_WORKER_ID": "worker-b",
        },
    )
    adapter.env.pop("SHIPMORE_SERVER_FINAL_ACTION_FENCE", None)
    with pytest.raises(AgentBrowserError, match="final_action_already_prepared"):
        adapter.final_click("submit", "@e1", observe=False)
    assert clicked["count"] == 0

    # When server allows, adapter persists server completionEventId and fenceToken into journal.
    def allow_prepare(self, *args, **kwargs):
        return {
            "success": True,
            "allowed": True,
            "finalActionId": "fa-2",
            "fenceToken": "fence-tok-2",
            "completionEventId": "srv-evt-2",
            "interactionAttempts": 1,
        }

    monkeypatch.setattr(ShipmoreQueueClient, "prepare_final_action", allow_prepare)
    dispatched = adapter.final_click("submit", "@e1", observe=False)
    assert clicked["count"] == 1
    assert dispatched["completionEventId"] == "srv-evt-2"
    assert dispatched["fenceToken"] == "fence-tok-2"
    assert dispatched["finalActionId"] == "fa-2"


def test_managed_worker_handles_queue_waiting_and_closing_visual_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("SHIPMORE_LEASE_GUARD_DIR", str(tmp_path / "guards"))
    monkeypatch.setenv("SHIPMORE_VISUAL_CLOSING_LOCK_PATH", str(tmp_path / "visual.lock"))

    client = RecordingQueueClient(
        responses=[
            {"success": True, "reason": "queue_waiting", "nextAvailableAt": "2099-01-01T00:00:00Z"},
            {
                "success": True,
                "reason": "claimed",
                "data": {
                    "id": "item-close-1",
                    "schedulePhase": "closing",
                    "crossHostTakeover": True,
                },
            },
            {"success": True},  # initial heartbeat
            {"success": True, "reason": "queue_empty"},
        ]
    )
    sleeps: list[float] = []
    launched_envs: list[dict[str, str]] = []
    lock_states_during_child: list[bool] = []

    def popen(command, **kwargs):
        launched_envs.append(kwargs["env"])
        lock_states_during_child.append(read_lock_status(tmp_path / "visual.lock")["locked"])
        return ImmediateChild(0)

    code = run_worker(
        client,
        run_id="run-phase3",
        item_command=["processor"],
        heartbeat_interval=60,
        claim_phase="auto",
        max_wait_seconds=12.0,
        sleeper=sleeps.append,
        popen_factory=popen,
    )
    assert code == 0
    assert sleeps == [12.0]
    assert lock_states_during_child == [True]
    assert read_lock_status(tmp_path / "visual.lock")["locked"] is False
    assert launched_envs[0]["SHIPMORE_SCHEDULE_PHASE"] == "closing"
    assert launched_envs[0]["SHIPMORE_CROSS_HOST_TAKEOVER"] == "1"


def test_server_fence_defaults_on_when_api_configured_and_respects_override():
    assert server_final_action_fence_enabled({
        "BACKLINK_APP_URL": "https://shipmore.example",
        "SHIPMORE_API_KEY": "key-1",
    }) is True
    assert server_final_action_fence_enabled({
        "BACKLINK_APP_URL": "https://shipmore.example",
        "SHIPMORE_API_KEY": "key-1",
        "SHIPMORE_SERVER_FINAL_ACTION_FENCE": "0",
    }) is False
    assert server_final_action_fence_enabled({}) is False
    assert server_final_action_fence_enabled({"SHIPMORE_SERVER_FINAL_ACTION_FENCE": "1"}) is True
    with pytest.raises(FinalActionError, match="requires BACKLINK_APP_URL"):
        prepare_server_final_action_from_env(
            "item-x",
            "submit",
            env={"SHIPMORE_SERVER_FINAL_ACTION_FENCE": "1"},
        )


def test_phase3_cli_parsers_expose_new_commands():
    parser = build_parser()
    claim_args = parser.parse_args(["claim", "--run-id", "r1", "--host-id", "h1", "--provider", "ego-browser", "--claim-phase", "closing"])
    assert (claim_args.host_id, claim_args.provider, claim_args.claim_phase) == ("h1", "ego-browser", "closing")

    defer_args = parser.parse_args(["defer", "--run-item-id", "i1", "--reason", "manual_verification", "--recovery-note", "at captcha"])
    assert (defer_args.reason, defer_args.recovery_note) == ("manual_verification", "at captcha")

    prep_args = parser.parse_args(["prepare-final-action", "--run-item-id", "i1", "--action-type", "submit"])
    assert (prep_args.run_item_id, prep_args.action_type) == ("i1", "submit")

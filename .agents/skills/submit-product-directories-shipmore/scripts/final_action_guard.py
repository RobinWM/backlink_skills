#!/usr/bin/env python3
"""Durable local fence for irreversible browser actions."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time
import uuid
from typing import Any


DEFAULT_JOURNAL_ROOT = Path.home() / ".shipmore" / "final-actions"
FINAL_ACTION_TYPES = {"submit", "publish", "claim", "gmail_send"}
MAX_CLIENT_VALIDATION_INTERACTIONS = 4
SERVER_FENCE_ENV = "SHIPMORE_SERVER_FINAL_ACTION_FENCE"


class FinalActionError(RuntimeError):
    pass


def _journal_root() -> Path:
    return Path(
        os.environ.get("SHIPMORE_FINAL_ACTION_JOURNAL_DIR", str(DEFAULT_JOURNAL_ROOT))
    ).expanduser()


def final_action_journal_path(run_item_id: str, action_type: str) -> Path:
    if action_type not in FINAL_ACTION_TYPES:
        raise FinalActionError(f"unsupported final action type: {action_type}")
    value = (run_item_id or "").strip()
    if not value:
        raise FinalActionError("run_item_id is required")
    digest = hashlib.sha256(f"{value}:{action_type}".encode("utf-8")).hexdigest()
    return _journal_root() / f"{digest}.json"


def _write_replace(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    temp = path.with_suffix(f".{os.getpid()}.tmp")
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    try:
        temp.chmod(0o600)
    except OSError:
        pass
    os.replace(temp, path)


class FinalActionJournal:
    def __init__(self, run_item_id: str, action_type: str) -> None:
        if action_type not in FINAL_ACTION_TYPES:
            raise FinalActionError(f"unsupported final action type: {action_type}")
        self.run_item_id = run_item_id
        self.action_type = action_type
        self.path = final_action_journal_path(run_item_id, action_type)

    def read(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except json.JSONDecodeError as exc:
            raise FinalActionError("final-action journal is corrupt") from exc
        if not isinstance(value, dict):
            raise FinalActionError("final-action journal is invalid")
        return value

    def prepare(
        self,
        *,
        worker_id: str,
        session_id: str,
        completion_event_id: str | None = None,
        fence_token: str | None = None,
        final_action_id: str | None = None,
    ) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.parent.chmod(0o700)
        except OSError:
            pass
        now = time.time()
        record = {
            "version": 1,
            "runItemId": self.run_item_id,
            "actionType": self.action_type,
            "state": "prepared",
            "workerId": worker_id,
            "sessionId": session_id,
            "preparedAtEpoch": now,
            "interactionAttempts": 1,
            "completionEventId": (
                completion_event_id or f"shipmore:{self.run_item_id}:complete:{uuid.uuid4()}"
            ),
        }
        if fence_token:
            record["fenceToken"] = fence_token
        if final_action_id:
            record["finalActionId"] = final_action_id
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        try:
            fd = os.open(self.path, flags, 0o600)
        except FileExistsError as exc:
            existing = self.read() or {}
            if existing.get("state") == "client_validation_blocked":
                attempts = int(existing.get("interactionAttempts") or 1)
                if attempts >= MAX_CLIENT_VALIDATION_INTERACTIONS:
                    raise FinalActionError(
                        "final action interaction retry limit reached "
                        f"({attempts}/{MAX_CLIENT_VALIDATION_INTERACTIONS})"
                    ) from exc
                existing["state"] = "prepared"
                existing["workerId"] = worker_id
                existing["sessionId"] = session_id
                existing["interactionAttempts"] = attempts + 1
                existing["updatedAtEpoch"] = now
                if completion_event_id:
                    existing["completionEventId"] = completion_event_id
                if fence_token:
                    existing["fenceToken"] = fence_token
                if final_action_id:
                    existing["finalActionId"] = final_action_id
                _write_replace(self.path, existing)
                return existing
            raise FinalActionError(
                "final action already fenced locally "
                f"(state={existing.get('state') or 'unknown'})"
            ) from exc
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        return record

    def transition(self, state: str, **metadata: Any) -> dict[str, Any]:
        record = self.read()
        if not record:
            raise FinalActionError("final-action journal has not been prepared")
        record["state"] = state
        record["updatedAtEpoch"] = time.time()
        for key, value in metadata.items():
            if value is not None:
                record[key] = value
        _write_replace(self.path, record)
        return record

    def mark_attempting(self) -> dict[str, Any]:
        return self.transition("attempting")

    def mark_dispatched(self) -> dict[str, Any]:
        return self.transition("dispatched")

    def record_observation(self, observation: dict[str, Any]) -> dict[str, Any]:
        """Attach sanitized post-click observation metadata without altering state."""
        record = self.read()
        if not record:
            raise FinalActionError("final-action journal has not been prepared")
        return self.transition(str(record["state"]), evidenceObservation=observation)

    def release_if_client_validation_blocked(
        self,
        *,
        matched_requests: int,
        url_changed: bool,
        observer_failed: bool,
        reason: str,
        observation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Allow another form submission attempt only on proven zero-request client validation."""
        record = self.read()
        if not record:
            raise FinalActionError("final-action journal has not been prepared")
        state = str(record.get("state") or "")
        if state not in {"attempting", "dispatched"}:
            raise FinalActionError(
                f"cannot release final-action fence from state '{state}'"
            )
        cleaned_reason = (reason or "").strip()
        if matched_requests != 0 or url_changed or observer_failed or not cleaned_reason:
            self.transition(
                "outcome_unknown",
                evidenceObservation=observation,
            )
            raise FinalActionError(
                "refused to release final-action fence because dispatch could not be ruled out"
            )
        return self.transition(
            "client_validation_blocked",
            lastClientBlockReason=cleaned_reason[:200],
            evidenceObservation=observation,
        )

    def resolve(self, outcome: str) -> dict[str, Any]:
        if outcome not in {"confirmed", "outcome_unknown", "rejected"}:
            raise FinalActionError(f"unsupported final outcome: {outcome}")
        return self.transition(outcome)


def server_final_action_fence_enabled(env: dict[str, str] | None = None) -> bool:
    """Default to enabled when API credentials are configured unless explicitly disabled."""
    source = env if env is not None else os.environ
    raw = (source.get(SERVER_FENCE_ENV) or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    has_api_config = bool(
        (source.get("BACKLINK_APP_URL") or "").strip()
        and (source.get("SHIPMORE_API_KEY") or "").strip()
    )
    return has_api_config


def _build_queue_client_from_env(env: dict[str, str] | None = None) -> Any:
    from shipmore_queue_client import (
        SHIPMORE_API_KEY_ENV,
        ShipmoreQueueClient,
    )

    source = env if env is not None else os.environ
    base_url = (source.get("BACKLINK_APP_URL") or "").strip()
    api_key = (source.get(SHIPMORE_API_KEY_ENV) or "").strip()
    worker_id = (source.get("BACKLINK_WORKER_ID") or "").strip()
    if not base_url or not api_key or not worker_id:
        raise FinalActionError(
            "server final-action fencing requires BACKLINK_APP_URL, SHIPMORE_API_KEY, and BACKLINK_WORKER_ID"
        )
    return ShipmoreQueueClient(
        base_url=base_url,
        api_key=api_key,
        worker_id=worker_id,
    )


def prepare_server_final_action_from_env(
    run_item_id: str,
    action_type: str,
    *,
    idempotency_key: str | None = None,
    host_id: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Acquire server-side final-action fence when SHIPMORE_SERVER_FINAL_ACTION_FENCE is enabled."""
    if not server_final_action_fence_enabled(env):
        return None
    from shipmore_queue_client import ShipmoreClientError

    source = env if env is not None else os.environ
    resolved_host = host_id or (source.get("SHIPMORE_WORKER_INSTANCE_ID") or "").strip() or None
    client = _build_queue_client_from_env(source)
    try:
        response = client.prepare_final_action(
            run_item_id,
            action_type,
            idempotency_key=idempotency_key or f"{run_item_id}:{action_type}",
            host_id=resolved_host,
        )
    except ShipmoreClientError as exc:
        raise FinalActionError(f"server final-action fence denied: {exc}") from exc
    if response.get("allowed") is not True or response.get("success") is False:
        reason = response.get("reason") or "final_action_already_prepared"
        raise FinalActionError(f"server final-action fence denied: {reason}")
    return response


def release_server_client_block_from_env(
    run_item_id: str,
    action_type: str,
    *,
    matched_requests: int,
    url_changed: bool,
    observer_failed: bool,
    reason: str,
    interaction_attempts: int | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Sync proven zero-request client-validation release to the server fence when enabled."""
    if not server_final_action_fence_enabled(env):
        return None
    from shipmore_queue_client import ShipmoreClientError

    client = _build_queue_client_from_env(env)
    try:
        response = client.release_client_blocked_final_action(
            run_item_id,
            action_type,
            matched_requests=matched_requests,
            url_changed=url_changed,
            observer_failed=observer_failed,
            reason=reason,
            interaction_attempts=interaction_attempts,
        )
    except ShipmoreClientError as exc:
        raise FinalActionError(f"server client-block release refused: {exc}") from exc
    if response.get("success") is False:
        raise FinalActionError(
            f"server client-block release refused: {response.get('reason') or 'denied'}"
        )
    return response


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Shipmore final-action journal")
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status")
    status.add_argument("--run-item-id", required=True)
    status.add_argument("--action-type", required=True, choices=sorted(FINAL_ACTION_TYPES))

    resolve = sub.add_parser("resolve")
    resolve.add_argument("--run-item-id", required=True)
    resolve.add_argument("--action-type", required=True, choices=sorted(FINAL_ACTION_TYPES))
    resolve.add_argument(
        "--outcome",
        required=True,
        choices=["confirmed", "outcome_unknown", "rejected"],
    )

    args = parser.parse_args()
    journal = FinalActionJournal(args.run_item_id, args.action_type)
    try:
        if args.command == "status":
            print(json.dumps(journal.read(), ensure_ascii=False, indent=2))
        else:
            print(
                json.dumps(
                    journal.resolve(args.outcome),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        return 0
    except FinalActionError as exc:
        print(str(exc), file=os.sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

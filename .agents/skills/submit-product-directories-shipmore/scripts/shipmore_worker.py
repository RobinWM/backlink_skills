#!/usr/bin/env python3
"""Long-lived Shipmore runtime around one-item agent processor invocations."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import inspect
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Sequence

from lease_keeper import (
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    DEFAULT_LEASE_SECONDS,
    LeaseGuardError,
    LeaseKeeper,
    lease_guard_path,
)
from shipmore_queue_client import CLAIM_PHASES, ShipmoreClientError, ShipmoreQueueClient
from visual_closing_lock import VisualClosingLock, VisualClosingLockError
from worker_identity import (
    WorkerIdentityError,
    WorkerProcessLock,
    get_worker_instance_id,
)


STOP_REASONS = {"run_paused", "run_terminal", "queue_empty"}
ACTIVE_REASONS = {"claimed", "reused"}
WAITING_REASON = "queue_waiting"
DEFAULT_WAITING_MIN_SECONDS = 1.0
DEFAULT_WAITING_MAX_SECONDS = 30.0


class WorkerRuntimeError(RuntimeError):
    pass


def _claim_reason(response: dict[str, Any]) -> str:
    reason = response.get("reason")
    if isinstance(reason, str):
        return reason
    data = response.get("data")
    if isinstance(data, dict) and isinstance(data.get("reason"), str):
        return data["reason"]
    return ""


def _claim_data(response: dict[str, Any]) -> dict[str, Any]:
    data = response.get("data")
    if not isinstance(data, dict):
        raise WorkerRuntimeError("claim response is missing data")
    return data


def _resolved_worker_id() -> str:
    explicit = (os.environ.get("BACKLINK_WORKER_ID") or "").strip()
    return explicit or get_worker_instance_id()


def _resolve_command(command: Sequence[str]) -> list[str]:
    result = list(command)
    if result and result[0] == "--":
        result = result[1:]
    if not result:
        raise WorkerRuntimeError("item processor command is required after --")
    resolved = shutil.which(result[0], path=os.environ.get("PATH"))
    if resolved:
        result[0] = resolved
    return result


def _call_claim(
    client: Any,
    run_id: str,
    lease_seconds: int,
    *,
    host_id: str | None = None,
    provider: str | None = None,
    claim_phase: str | None = None,
) -> dict[str, Any]:
    """Pass Phase 3 scheduling arguments when supported by the queue client."""
    params = inspect.signature(client.claim).parameters
    kwargs: dict[str, Any] = {}
    if "host_id" in params and host_id:
        kwargs["host_id"] = host_id
    if "provider" in params and provider:
        kwargs["provider"] = provider
    if "claim_phase" in params and claim_phase:
        kwargs["claim_phase"] = claim_phase
    return client.claim(run_id, lease_seconds, **kwargs)


def _compute_wait_seconds(
    claim: dict[str, Any],
    *,
    min_seconds: float = DEFAULT_WAITING_MIN_SECONDS,
    max_seconds: float = DEFAULT_WAITING_MAX_SECONDS,
) -> float:
    raw = claim.get("nextAvailableAt")
    if isinstance(raw, str) and raw.strip():
        try:
            target = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            delta = (target - datetime.now(timezone.utc)).total_seconds()
            return max(min_seconds, min(max_seconds, delta))
        except ValueError:
            pass
    return min(max_seconds, max(min_seconds, 5.0))


def _child_env(
    *,
    run_id: str,
    worker_id: str,
    worker_instance_id: str,
    run_item_id: str,
    claim_reason: str,
    guard_path: Path,
    schedule_phase: str = "regular",
    cross_host_takeover: bool = False,
) -> dict[str, str]:
    env = os.environ.copy()
    env["SHIPMORE_RUN_ID"] = run_id
    env["BACKLINK_WORKER_ID"] = worker_id
    env["SHIPMORE_WORKER_INSTANCE_ID"] = worker_instance_id
    env["SHIPMORE_RUN_ITEM_ID"] = run_item_id
    env["SHIPMORE_CLAIM_REASON"] = claim_reason
    env["SHIPMORE_RECOVERY_MODE"] = "1" if claim_reason == "reused" else "0"
    env["SHIPMORE_MANAGED_LEASE"] = "1"
    env["SHIPMORE_LEASE_GUARD_PATH"] = str(guard_path)
    env["SHIPMORE_SCHEDULE_PHASE"] = schedule_phase or "regular"
    env["SHIPMORE_CROSS_HOST_TAKEOVER"] = "1" if cross_host_takeover else "0"
    return env


def _wait_child(child: subprocess.Popen[str]) -> int:
    while True:
        code = child.poll()
        if code is not None:
            return code
        time.sleep(1)


def run_worker(
    client: ShipmoreQueueClient,
    *,
    run_id: str,
    item_command: Sequence[str],
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    heartbeat_interval: int = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    claim_phase: str | None = None,
    max_wait_seconds: float = DEFAULT_WAITING_MAX_SECONDS,
    sleeper: Callable[[float], None] = time.sleep,
    popen_factory=subprocess.Popen,
) -> int:
    command = _resolve_command(item_command)
    worker_id = client.require_worker_id()
    worker_instance_id = (
        os.environ.get("SHIPMORE_WORKER_INSTANCE_ID") or worker_id
    ).strip()
    provider = (os.environ.get("BACKLINK_BROWSER_PROVIDER") or "").strip() or None
    resolved_claim_phase = claim_phase or (os.environ.get("SHIPMORE_CLAIM_PHASE") or "").strip() or None
    pending_claim: dict[str, Any] | None = None
    while True:
        claim = pending_claim or _call_claim(
            client,
            run_id,
            lease_seconds,
            host_id=worker_instance_id,
            provider=provider,
            claim_phase=resolved_claim_phase,
        )
        pending_claim = None
        reason = _claim_reason(claim)

        if reason in STOP_REASONS:
            return 0
        if reason == WAITING_REASON:
            sleeper(_compute_wait_seconds(claim, max_seconds=max_wait_seconds))
            continue
        if reason == "run_not_found":
            raise WorkerRuntimeError("Shipmore run was not found")
        if reason not in ACTIVE_REASONS:
            raise WorkerRuntimeError(f"unexpected claim reason: {reason or 'missing'}")

        task = _claim_data(claim)
        run_item_id = str(task.get("id") or "").strip()
        if not run_item_id:
            raise WorkerRuntimeError("claim data is missing runItemId")
        schedule_phase = str(task.get("schedulePhase") or "regular").strip() or "regular"
        cross_host_takeover = bool(task.get("crossHostTakeover"))

        guard = lease_guard_path(run_item_id)
        keeper = LeaseKeeper(
            client,
            run_item_id,
            lease_seconds=lease_seconds,
            interval_seconds=heartbeat_interval,
            guard_path=guard,
        )
        try:
            keeper.start()
        except LeaseGuardError as exc:
            raise WorkerRuntimeError(
                f"initial heartbeat failed for {run_item_id}: {exc}"
            ) from exc

        env = _child_env(
            run_id=run_id,
            worker_id=worker_id,
            worker_instance_id=worker_instance_id,
            run_item_id=run_item_id,
            claim_reason=reason,
            guard_path=guard,
            schedule_phase=schedule_phase,
            cross_host_takeover=cross_host_takeover,
        )
        visual_lock: VisualClosingLock | None = None
        child = None
        try:
            if schedule_phase == "closing":
                visual_lock = VisualClosingLock(
                    run_item_id=run_item_id,
                    worker_id=worker_id,
                )
                visual_lock.acquire(timeout_seconds=max_wait_seconds)
            child = popen_factory(command, env=env, text=True)
            child_code = _wait_child(child)
        except KeyboardInterrupt:
            if child is not None and child.poll() is None:
                child.terminate()
            raise
        except (OSError, VisualClosingLockError) as exc:
            raise WorkerRuntimeError(
                f"failed to start item processor: {exc}"
            ) from exc
        finally:
            if visual_lock is not None:
                visual_lock.release()
            keeper.stop(
                "worker_interrupted" if child is not None and child.poll() is None
                else "item_processor_exited"
            )

        # Re-claim with the same stable worker ID. If the item was completed or deferred,
        # this safely leases the next item. If it was not completed, Shipmore
        # returns reason=reused with the same Run Item and we stop rather than
        # launching the processor a second time.
        post_claim = _call_claim(
            client,
            run_id,
            lease_seconds,
            host_id=worker_instance_id,
            provider=provider,
            claim_phase=resolved_claim_phase,
        )
        post_reason = _claim_reason(post_claim)

        if post_reason == "reused":
            post_data = _claim_data(post_claim)
            post_id = str(post_data.get("id") or "")
            if post_id == run_item_id:
                raise WorkerRuntimeError(
                    "item processor exited without terminal completion; "
                    "refusing automatic re-execution of the same Run Item"
                )

        if post_reason in ACTIVE_REASONS:
            pending_claim = post_claim
            if child_code != 0:
                print(
                    f"item processor exited {child_code}, but Shipmore confirms "
                    "the previous item is terminal; continuing with next item",
                    file=sys.stderr,
                )
            continue

        if post_reason == WAITING_REASON:
            pending_claim = post_claim
            continue

        if post_reason in STOP_REASONS:
            return 0
        if post_reason == "run_not_found":
            raise WorkerRuntimeError("Shipmore run disappeared after item processing")
        raise WorkerRuntimeError(
            f"unexpected post-item claim reason: {post_reason or 'missing'}"
        )

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Long-lived Shipmore worker runtime")
    parser.add_argument("--run-id", default=os.environ.get("SHIPMORE_RUN_ID"))
    parser.add_argument(
        "--claim-phase",
        choices=CLAIM_PHASES,
        default=os.environ.get("SHIPMORE_CLAIM_PHASE") or None,
    )
    parser.add_argument(
        "--lease-seconds",
        type=int,
        default=int(os.environ.get("SHIPMORE_LEASE_SECONDS", DEFAULT_LEASE_SECONDS)),
    )
    parser.add_argument(
        "--heartbeat-interval",
        type=int,
        default=int(
            os.environ.get(
                "SHIPMORE_HEARTBEAT_INTERVAL_SECONDS",
                DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
            )
        ),
    )
    parser.add_argument("item_command", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    if not args.run_id:
        print("--run-id or SHIPMORE_RUN_ID is required", file=sys.stderr)
        return 2

    worker_id = _resolved_worker_id()
    base_url = (os.environ.get("BACKLINK_APP_URL") or "").strip()
    api_key = (os.environ.get("SHIPMORE_API_KEY") or "").strip()
    if not base_url or not api_key:
        print("BACKLINK_APP_URL and SHIPMORE_API_KEY are required", file=sys.stderr)
        return 2

    client = ShipmoreQueueClient(
        base_url=base_url,
        api_key=api_key,
        worker_id=worker_id,
    )
    try:
        with WorkerProcessLock(worker_id):
            return run_worker(
                client,
                run_id=args.run_id,
                item_command=args.item_command,
                lease_seconds=args.lease_seconds,
                heartbeat_interval=args.heartbeat_interval,
                claim_phase=args.claim_phase,
            )
    except (
        WorkerRuntimeError,
        ShipmoreClientError,
        LeaseGuardError,
        WorkerIdentityError,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

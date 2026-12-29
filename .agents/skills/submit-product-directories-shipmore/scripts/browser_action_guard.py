#!/usr/bin/env python3
"""Browser-provider-independent Shipmore mutation and final-action guard."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from final_action_guard import (
    FinalActionError,
    FinalActionJournal,
    FINAL_ACTION_TYPES,
    prepare_server_final_action_from_env,
    release_server_client_block_from_env,
)
from lease_keeper import (
    LeaseGuardError,
    assert_lease_guard_valid,
    refresh_lease_from_env,
)
from submission_evidence import (
    evaluate_submission_evidence,
    extract_network_requests,
    extract_snapshot_texts,
)
from tab_budget import DEFAULT_KEEP_LABELS, TabBudgetError, TabBudgetPolicy, parse_tab_list


ALLOWED_PROVIDERS = {"default", "ego-browser", "agent-browser"}
DEFAULT_PROVIDER = "ego-browser"
PROVIDER_PREFIXES = {
    "agent-browser": "agent",
    "ego-browser": "ego",
    "default": "default",
}
DEFAULT_PROVIDER_LOCK_ROOT = Path.home() / ".shipmore" / "browser-providers"


class BrowserProviderGuardError(RuntimeError):
    pass


def provider_from_env(explicit: str | None = None) -> str:
    provider = (explicit or os.environ.get("BACKLINK_BROWSER_PROVIDER") or DEFAULT_PROVIDER).strip()
    if provider not in ALLOWED_PROVIDERS:
        raise BrowserProviderGuardError(
            f"unsupported browser provider: {provider}; expected one of {sorted(ALLOWED_PROVIDERS)}"
        )
    return provider


def _lock_root() -> Path:
    return Path(
        os.environ.get("SHIPMORE_BROWSER_PROVIDER_LOCK_DIR", str(DEFAULT_PROVIDER_LOCK_ROOT))
    ).expanduser()


def provider_lock_path(run_item_id: str) -> Path:
    value = (run_item_id or "").strip()
    if not value:
        raise BrowserProviderGuardError("run_item_id is required")
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]
    return _lock_root() / f"{digest}.json"


def provider_identity(run_item_id: str, provider: str) -> str:
    digest = hashlib.sha256(run_item_id.encode("utf-8")).hexdigest()[:32]
    prefix = PROVIDER_PREFIXES.get(provider, provider)
    return f"shipmore-{prefix}-{digest}"


def lock_provider(run_item_id: str, provider: str | None = None) -> dict[str, Any]:
    selected = provider_from_env(provider)
    path = provider_lock_path(run_item_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        existing = None
    except json.JSONDecodeError as exc:
        raise BrowserProviderGuardError("browser provider lock is corrupt") from exc

    if existing is not None:
        locked = str(existing.get("provider") or "")
        if locked != selected:
            raise BrowserProviderGuardError(
                f"Run Item browser provider already locked to {locked or 'unknown'}"
            )
        return existing

    record = {
        "version": 1,
        "runItemId": run_item_id,
        "provider": selected,
        "providerIdentity": provider_identity(run_item_id, selected),
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return lock_provider(run_item_id, selected)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(record, handle, ensure_ascii=False, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    return record


def assert_mutation_allowed(run_item_id: str) -> dict[str, Any]:
    record = lock_provider(run_item_id)
    worker_id = (os.environ.get("BACKLINK_WORKER_ID") or "").strip()
    guard_path = (os.environ.get("SHIPMORE_LEASE_GUARD_PATH") or "").strip()
    managed = os.environ.get("SHIPMORE_MANAGED_LEASE") == "1"

    if managed and not guard_path:
        raise BrowserProviderGuardError(
            "managed Shipmore worker is missing SHIPMORE_LEASE_GUARD_PATH"
        )
    if guard_path:
        if not worker_id:
            raise BrowserProviderGuardError("BACKLINK_WORKER_ID is required")
        try:
            assert_lease_guard_valid(
                guard_path,
                expected_worker_id=worker_id,
                expected_run_item_id=run_item_id,
            )
        except LeaseGuardError as exc:
            raise BrowserProviderGuardError(str(exc)) from exc
    return record


def final_begin(run_item_id: str, action_type: str) -> dict[str, Any]:
    record = assert_mutation_allowed(run_item_id)
    worker_id = (os.environ.get("BACKLINK_WORKER_ID") or "").strip()
    if not worker_id:
        raise BrowserProviderGuardError("BACKLINK_WORKER_ID is required")

    try:
        refresh_lease_from_env(run_item_id)
    except LeaseGuardError as exc:
        raise BrowserProviderGuardError(str(exc)) from exc
    assert_mutation_allowed(run_item_id)

    journal = FinalActionJournal(run_item_id, action_type)
    try:
        server_fence = prepare_server_final_action_from_env(
            run_item_id,
            action_type,
        )
        prepared = journal.prepare(
            worker_id=worker_id,
            session_id=str(record["providerIdentity"]),
            completion_event_id=(
                str(server_fence["completionEventId"])
                if server_fence and server_fence.get("completionEventId")
                else None
            ),
            fence_token=(
                str(server_fence["fenceToken"])
                if server_fence and server_fence.get("fenceToken")
                else None
            ),
            final_action_id=(
                str(server_fence["finalActionId"])
                if server_fence and server_fence.get("finalActionId")
                else None
            ),
        )
        return journal.mark_attempting() | {
            "provider": record["provider"],
            "completionEventId": prepared["completionEventId"],
        }
    except FinalActionError as exc:
        raise BrowserProviderGuardError(str(exc)) from exc


def _parse_json_arg(raw: str | None, *, name: str) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BrowserProviderGuardError(f"{name} must be valid JSON") from exc


def evaluate_final_action(
    run_item_id: str,
    action_type: str,
    *,
    before_url: str,
    after_url: str,
    before_texts: Any,
    after_texts: Any,
    new_requests: Any = (),
    observer_failed: bool = False,
    auto_release_client_block: bool = True,
) -> dict[str, Any]:
    """Evaluate provider-captured post-click evidence and update the local journal."""
    observation = evaluate_submission_evidence(
        before_url=before_url,
        after_url=after_url,
        before_texts=extract_snapshot_texts(before_texts),
        after_texts=extract_snapshot_texts(after_texts),
        new_requests=extract_network_requests(new_requests),
        observer_failed=observer_failed,
    )
    obs_dict = observation.to_dict()
    journal = FinalActionJournal(run_item_id, action_type)
    fence_released = False
    if observation.can_unlock_journal and auto_release_client_block:
        reason = "; ".join(
            signal.summary
            for signal in observation.signals
            if signal.kind == "client_validation"
        ) or "client-side validation blocked submission"
        current = journal.read() or {}
        release_server_client_block_from_env(
            run_item_id,
            action_type,
            matched_requests=observation.matched_requests,
            url_changed=observation.url_changed,
            observer_failed=observation.observer_failed,
            reason=reason,
            interaction_attempts=current.get("interactionAttempts"),
        )
        record = journal.release_if_client_validation_blocked(
            matched_requests=observation.matched_requests,
            url_changed=observation.url_changed,
            observer_failed=observation.observer_failed,
            reason=reason,
            observation=obs_dict,
        )
        fence_released = True
    else:
        record = journal.record_observation(obs_dict)
    return record | {
        "evidenceObservation": obs_dict,
        "suggestedSubmissionStatus": observation.suggested_status,
        "fenceReleased": fence_released,
    }


def final_finish(
    run_item_id: str,
    action_type: str,
    *,
    outcome: str,
    before_url: str = "",
    after_url: str = "",
    before_texts: Any = None,
    after_texts: Any = None,
    new_requests: Any = (),
    observer_failed: bool = False,
    auto_release_client_block: bool = True,
) -> dict[str, Any]:
    """Combine final-dispatched, optional final-evaluate, and final-resolve in one step."""
    journal = FinalActionJournal(run_item_id, action_type)
    current = journal.read()
    if not current:
        raise FinalActionError("final-action journal has not been prepared")
    if current.get("state") == "attempting":
        current = journal.mark_dispatched()

    has_evidence = bool(
        before_url
        or after_url
        or before_texts
        or after_texts
        or new_requests
        or observer_failed
    )
    evaluated: dict[str, Any] | None = None
    if has_evidence:
        evaluated = evaluate_final_action(
            run_item_id,
            action_type,
            before_url=before_url,
            after_url=after_url,
            before_texts=before_texts if before_texts is not None else [],
            after_texts=after_texts if after_texts is not None else [],
            new_requests=new_requests,
            observer_failed=observer_failed,
            auto_release_client_block=auto_release_client_block,
        )
        if evaluated.get("fenceReleased"):
            return evaluated

    resolved = journal.resolve(outcome)
    if evaluated is not None:
        return resolved | {
            "evidenceObservation": evaluated.get("evidenceObservation"),
            "suggestedSubmissionStatus": evaluated.get("suggestedSubmissionStatus"),
            "fenceReleased": False,
        }
    return resolved


def evaluate_tab_budget(
    tabs_payload: Any,
    *,
    max_tabs: int | None = None,
    keep_labels: tuple[str, ...] = DEFAULT_KEEP_LABELS,
    protected_labels: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Check active tab quota and identify safe helper tabs to close."""
    policy = TabBudgetPolicy(max_tabs=max_tabs)
    tabs = parse_tab_list(tabs_payload)
    return policy.summarize(
        tabs,
        keep_labels=keep_labels,
        protected_labels=protected_labels,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Shipmore browser provider guard")
    sub = parser.add_subparsers(dest="command", required=True)

    select = sub.add_parser("select")
    select.add_argument("--run-item-id", required=True)
    select.add_argument("--provider", choices=sorted(ALLOWED_PROVIDERS))

    mutation = sub.add_parser("mutation-check")
    mutation.add_argument("--run-item-id", required=True)

    begin = sub.add_parser("final-begin")
    begin.add_argument("--run-item-id", required=True)
    begin.add_argument("--action-type", required=True, choices=sorted(FINAL_ACTION_TYPES))

    dispatched = sub.add_parser("final-dispatched")
    dispatched.add_argument("--run-item-id", required=True)
    dispatched.add_argument("--action-type", required=True, choices=sorted(FINAL_ACTION_TYPES))

    evaluate = sub.add_parser("final-evaluate")
    evaluate.add_argument("--run-item-id", required=True)
    evaluate.add_argument("--action-type", required=True, choices=sorted(FINAL_ACTION_TYPES))
    evaluate.add_argument("--before-url", default="")
    evaluate.add_argument("--after-url", default="")
    evaluate.add_argument("--before-texts-json", default="[]")
    evaluate.add_argument("--after-texts-json", default="[]")
    evaluate.add_argument("--new-requests-json", default="[]")
    evaluate.add_argument("--observer-failed", action="store_true")
    evaluate.add_argument("--no-auto-release", action="store_true")

    resolve = sub.add_parser("final-resolve")
    resolve.add_argument("--run-item-id", required=True)
    resolve.add_argument("--action-type", required=True, choices=sorted(FINAL_ACTION_TYPES))
    resolve.add_argument(
        "--outcome",
        required=True,
        choices=["confirmed", "outcome_unknown", "rejected"],
    )

    finish = sub.add_parser("final-finish")
    finish.add_argument("--run-item-id", required=True)
    finish.add_argument("--action-type", required=True, choices=sorted(FINAL_ACTION_TYPES))
    finish.add_argument(
        "--outcome",
        required=True,
        choices=["confirmed", "outcome_unknown", "rejected"],
    )
    finish.add_argument("--before-url", default="")
    finish.add_argument("--after-url", default="")
    finish.add_argument("--before-texts-json", default="[]")
    finish.add_argument("--after-texts-json", default="[]")
    finish.add_argument("--new-requests-json", default="[]")
    finish.add_argument("--observer-failed", action="store_true")
    finish.add_argument("--no-auto-release", action="store_true")

    tabs = sub.add_parser("tab-budget")
    tabs.add_argument("--tabs-json", required=True)
    tabs.add_argument("--max-tabs", type=int)
    tabs.add_argument("--keep-label", action="append", default=[])
    tabs.add_argument("--protected-label", action="append", default=[])

    status = sub.add_parser("status")
    status.add_argument("--run-item-id", required=True)
    status.add_argument("--action-type", choices=sorted(FINAL_ACTION_TYPES))

    args = parser.parse_args()
    try:
        if args.command == "select":
            result = lock_provider(args.run_item_id, args.provider)
        elif args.command == "mutation-check":
            result = assert_mutation_allowed(args.run_item_id)
        elif args.command == "final-begin":
            result = final_begin(args.run_item_id, args.action_type)
        elif args.command == "final-dispatched":
            result = FinalActionJournal(args.run_item_id, args.action_type).mark_dispatched()
        elif args.command == "final-evaluate":
            result = evaluate_final_action(
                args.run_item_id,
                args.action_type,
                before_url=args.before_url,
                after_url=args.after_url,
                before_texts=_parse_json_arg(args.before_texts_json, name="--before-texts-json"),
                after_texts=_parse_json_arg(args.after_texts_json, name="--after-texts-json"),
                new_requests=_parse_json_arg(args.new_requests_json, name="--new-requests-json"),
                observer_failed=args.observer_failed,
                auto_release_client_block=not args.no_auto_release,
            )
        elif args.command == "final-resolve":
            result = FinalActionJournal(args.run_item_id, args.action_type).resolve(args.outcome)
        elif args.command == "final-finish":
            result = final_finish(
                args.run_item_id,
                args.action_type,
                outcome=args.outcome,
                before_url=args.before_url,
                after_url=args.after_url,
                before_texts=_parse_json_arg(args.before_texts_json, name="--before-texts-json"),
                after_texts=_parse_json_arg(args.after_texts_json, name="--after-texts-json"),
                new_requests=_parse_json_arg(args.new_requests_json, name="--new-requests-json"),
                observer_failed=args.observer_failed,
                auto_release_client_block=not args.no_auto_release,
            )
        elif args.command == "tab-budget":
            keep = tuple(args.keep_label) if args.keep_label else DEFAULT_KEEP_LABELS
            result = evaluate_tab_budget(
                _parse_json_arg(args.tabs_json, name="--tabs-json"),
                max_tabs=args.max_tabs,
                keep_labels=keep,
                protected_labels=tuple(args.protected_label),
            )
        else:
            result = {"provider": lock_provider(args.run_item_id)}
            if args.action_type:
                result["finalAction"] = FinalActionJournal(
                    args.run_item_id, args.action_type
                ).read()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (BrowserProviderGuardError, FinalActionError, TabBudgetError) as exc:
        print(str(exc), file=os.sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

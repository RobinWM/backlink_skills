from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

import pytest


SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = SKILL_ROOT / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from agent_browser_adapter import AgentBrowserAdapter, AgentBrowserError  # noqa: E402
from browser_action_guard import (  # noqa: E402
    evaluate_final_action,
    evaluate_tab_budget,
    final_begin,
)
from final_action_guard import (  # noqa: E402
    FinalActionError,
    FinalActionJournal,
    MAX_CLIENT_VALIDATION_INTERACTIONS,
)
from shipmore_queue_client import (  # noqa: E402
    ShipmoreClientError,
    ShipmoreQueueClient,
    build_parser,
)
from submission_evidence import (  # noqa: E402
    CompleteEvidenceValidator,
    CompleteValidationError,
    evaluate_submission_evidence,
    inspect_backend_json,
    is_business_request,
)
from tab_budget import (  # noqa: E402
    DEFAULT_MAX_ACTIVE_TABS,
    TabBudgetError,
    TabBudgetPolicy,
    TabEntry,
    parse_tab_list,
    resolve_max_active_tabs,
)


class RecordingQueueClient(ShipmoreQueueClient):
    def __init__(self) -> None:
        super().__init__(
            base_url="https://shipmore.example",
            api_key="test-api-key",
            worker_id="worker-01",
        )
        self.posted: list[dict] = []

    def post(self, payload, url=None):
        self.posted.append(payload)
        return {"success": True, **payload}


def _complete_args(**overrides) -> argparse.Namespace:
    base = dict(
        event_id="evt-1",
        run_item_id="item-evidence-1",
        status="completed",
        submission_status="awaiting_approval",
        action_channel="web_form",
        content_surface="directory_listing",
        verification_status="no_verification_presented",
        last_error=None,
        exact_result="提交已被站点接收并进入审核队列",
        evidence_reference="ev-123",
        public_listing_url=None,
        backend_checked_at=None,
        mailbox_checked_at=None,
        public_page_checked_at=None,
        follow_up_at=None,
        follow_up_note=None,
        retry_diagnostic_json=None,
        submission_evidence_json=None,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def test_tab_budget_resolves_default_and_validates_bounds():
    assert resolve_max_active_tabs(env={}) == DEFAULT_MAX_ACTIVE_TABS == 10
    assert resolve_max_active_tabs(env={"SHIPMORE_MAX_ACTIVE_TABS": "6"}) == 6
    with pytest.raises(TabBudgetError):
        resolve_max_active_tabs(env={"SHIPMORE_MAX_ACTIVE_TABS": "0"})
    with pytest.raises(TabBudgetError):
        resolve_max_active_tabs(env={"SHIPMORE_MAX_ACTIVE_TABS": "11"})
    with pytest.raises(TabBudgetError):
        resolve_max_active_tabs(env={"SHIPMORE_MAX_ACTIVE_TABS": "abc"})


def test_tab_budget_reclaims_only_helper_tabs_and_protects_directory():
    raw = {
        "success": True,
        "data": {
            "tabs": [
                {"id": "t1", "label": "directory", "url": "https://dir.example/submit", "active": True},
                {"id": "t2", "label": "gmail", "url": "https://mail.google.com/mail/u/0/"},
                {"id": "t3", "label": "oauth-popup", "url": "https://accounts.google.com/o/oauth2"},
                {"id": "t4", "label": "takeover", "url": "https://dir.example/challenge"},
                {"id": "t5", "label": "", "url": "about:blank"},
            ]
        },
    }
    tabs = parse_tab_list(raw)
    policy = TabBudgetPolicy(max_tabs=5)
    with pytest.raises(TabBudgetError, match="quota reached"):
        policy.assert_room(tabs)

    reclaimable = policy.select_reclaimable(tabs, protected_labels=("takeover",))
    targets = [tab.close_target for tab in reclaimable]
    assert targets == ["gmail", "oauth-popup", "t5"]

    summary = evaluate_tab_budget(raw, max_tabs=5, protected_labels=("takeover",))
    assert summary["activeCount"] == 5
    assert summary["hasRoom"] is False
    assert summary["reclaimableTargets"] == ["gmail", "oauth-popup", "t5"]


def test_adapter_tab_open_enforces_quota_and_cleanup_closes_helpers():
    closed_calls = []

    def runner(command, **kwargs):
        joined = " ".join(command)
        if " tab --json" in f" {joined}":
            tabs = [
                {"id": "t1", "label": "directory", "url": "https://dir.example/submit"},
                {"id": "t2", "label": "gmail", "url": "https://mail.google.com/"},
            ]
            return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {"tabs": tabs}}), "")
        if " tab close " in f" {joined} ":
            closed_calls.append(command[-1])
            return subprocess.CompletedProcess(command, 0, json.dumps({"success": True}), "")
        return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {}}), "")

    adapter = AgentBrowserAdapter(
        "item-tabs",
        runner=runner,
        env={"SHIPMORE_MAX_ACTIVE_TABS": "2"},
    )
    with pytest.raises(AgentBrowserError, match="quota reached"):
        adapter.open_tab("https://helper.example", label="search")

    cleaned = adapter.cleanup_helper_tabs()
    assert cleaned["closed"] == ["gmail"]
    assert closed_calls == ["gmail"]


def test_business_request_filter_ignores_readonly_and_telemetry():
    assert is_business_request({"method": "GET", "url": "https://dir.example/submit"}) is False
    assert is_business_request({"method": "POST", "url": "https://dir.example/api/analytics/collect"}) is False
    assert is_business_request({"method": "POST", "url": "https://dir.example/api/validate"}) is False
    assert is_business_request({"method": "POST", "url": "https://dir.example/static/app.js"}) is False
    assert is_business_request({"method": "POST", "url": "https://dir.example/api/tools/submit"}) is True


def test_backend_json_requires_explicit_success_not_bare_200():
    assert inspect_backend_json({"message": "ok"}) is None
    assert inspect_backend_json({"success": True}) == ("backend_success", "explicit success=true")
    assert inspect_backend_json({"data": {"status": "queued"}}) == ("backend_success", "explicit status=queued")
    assert inspect_backend_json({"success": False, "error": "bad"}) == ("error", "explicit backend failure")


def test_evaluate_submission_evidence_distinguishes_client_block_receipt_and_negation():
    # Pure client-side validation block with zero requests allows journal unlock.
    blocked = evaluate_submission_evidence(
        before_url="https://dir.example/submit",
        after_url="https://dir.example/submit",
        before_texts=["Submit your tool", "Name", "URL"],
        after_texts=["Submit your tool", "Name", "URL", "This field is required"],
        new_requests=[{"method": "POST", "url": "https://dir.example/api/analytics/track", "status": 200}],
    )
    assert blocked.observation == "client_validation_blocked"
    assert blocked.suggested_status == "form_in_progress"
    assert blocked.can_unlock_journal is True

    # Negated phrasing must never become a positive receipt.
    negated = evaluate_submission_evidence(
        before_url="https://dir.example/submit",
        after_url="https://dir.example/submit",
        before_texts=["Submit your tool"],
        after_texts=["Submit your tool", "Your tool was not successfully submitted"],
        new_requests=[{"method": "POST", "url": "https://dir.example/api/submit", "status": 200}],
    )
    assert negated.observation == "rejected_without_effect"
    assert negated.suggested_status == "submission_outcome_unknown"
    assert negated.can_unlock_journal is False

    # Bare HTTP 200 without explicit backend marker or native text stays unknown.
    bare_200 = evaluate_submission_evidence(
        before_url="https://dir.example/submit",
        after_url="https://dir.example/submit",
        before_texts=["Submit your tool"],
        after_texts=["Submit your tool"],
        new_requests=[{"method": "POST", "url": "https://dir.example/api/submit", "status": 200}],
    )
    assert bare_200.observation == "request_observed"
    assert bare_200.suggested_status == "submission_outcome_unknown"
    assert bare_200.can_unlock_journal is False

    # Matched request + explicit review receipt yields awaiting_approval.
    receipt = evaluate_submission_evidence(
        before_url="https://dir.example/submit",
        after_url="https://dir.example/submit",
        before_texts=["Submit your tool"],
        after_texts=["Submit your tool", "Your tool has been submitted for admin review"],
        new_requests=[{"method": "POST", "url": "https://dir.example/api/submit", "status": 201}],
    )
    assert receipt.observation == "receipt_matched"
    assert receipt.suggested_status == "awaiting_approval"
    assert receipt.can_unlock_journal is False


def test_final_action_journal_client_block_release_reuses_event_id_and_caps_retries(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SHIPMORE_FINAL_ACTION_JOURNAL_DIR", str(tmp_path))
    journal = FinalActionJournal("item-retry", "submit")
    first = journal.prepare(worker_id="w1", session_id="s1")
    event_id = first["completionEventId"]
    journal.mark_attempting()
    journal.mark_dispatched()

    # Refuses release when a business request was observed.
    with pytest.raises(FinalActionError, match="refused to release"):
        journal.release_if_client_validation_blocked(
            matched_requests=1,
            url_changed=False,
            observer_failed=False,
            reason="This field is required",
        )
    assert journal.read()["state"] == "outcome_unknown"

    # Fresh item allows up to MAX_CLIENT_VALIDATION_INTERACTIONS total attempts.
    j2 = FinalActionJournal("item-retry-2", "submit")
    event_id_2 = j2.prepare(worker_id="w1", session_id="s1")["completionEventId"]
    for attempt in range(1, MAX_CLIENT_VALIDATION_INTERACTIONS):
        j2.mark_attempting()
        j2.mark_dispatched()
        released = j2.release_if_client_validation_blocked(
            matched_requests=0,
            url_changed=False,
            observer_failed=False,
            reason="URL is required",
        )
        assert released["state"] == "client_validation_blocked"
        reprepared = j2.prepare(worker_id="w1", session_id="s1")
        assert reprepared["completionEventId"] == event_id_2
        assert reprepared["interactionAttempts"] == attempt + 1

    j2.mark_attempting()
    j2.mark_dispatched()
    j2.release_if_client_validation_blocked(
        matched_requests=0,
        url_changed=False,
        observer_failed=False,
        reason="Still missing field",
    )
    with pytest.raises(FinalActionError, match="retry limit reached"):
        j2.prepare(worker_id="w1", session_id="s1")


def test_adapter_final_click_releases_fence_on_client_block_then_captures_transient_receipt(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SHIPMORE_FINAL_ACTION_JOURNAL_DIR", str(tmp_path))
    monkeypatch.setenv("SHIPMORE_SERVER_FINAL_ACTION_FENCE", "0")
    monkeypatch.setattr("agent_browser_adapter.refresh_lease_from_env", lambda *a, **k: {"success": True})

    state = {"clicks": 0, "poll": 0}

    def runner(command, **kwargs):
        joined = " ".join(command)
        if "is visible" in joined:
            return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {"visible": True}}), "")
        if "is enabled" in joined:
            return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {"enabled": True}}), "")
        if "get url" in joined:
            return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {"url": "https://dir.example/submit"}}), "")
        if " click " in f" {joined} ":
            state["clicks"] += 1
            state["poll"] = 0
            return subprocess.CompletedProcess(command, 0, json.dumps({"success": True}), "")
        if "snapshot" in joined:
            if state["clicks"] == 0:
                text = "Submit tool form"
            elif state["clicks"] == 1:
                text = "Submit tool form\nThis field is required"
            else:
                state["poll"] += 1
                text = (
                    "Submit tool form"
                    if state["poll"] == 1
                    else "Submit tool form\nYour tool has been submitted for admin review"
                )
            return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {"text": text}}), "")
        if "network requests" in joined:
            if state["clicks"] < 2:
                reqs = []
            else:
                reqs = [{"method": "POST", "url": "https://dir.example/api/submit", "status": 200}]
            return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {"requests": reqs}}), "")
        return subprocess.CompletedProcess(command, 0, json.dumps({"success": True, "data": {}}), "")

    adapter = AgentBrowserAdapter(
        "item-flow",
        runner=runner,
        env={"BACKLINK_WORKER_ID": "worker-01"},
    )
    first = adapter.final_click("submit", "@e9", poll_attempts=2, poll_interval_seconds=0, sleeper=lambda _: None)
    assert first["fenceReleased"] is True
    assert first["state"] == "client_validation_blocked"
    assert first["evidenceObservation"]["observation"] == "client_validation_blocked"

    second = adapter.final_click("submit", "@e9", poll_attempts=3, poll_interval_seconds=0, sleeper=lambda _: None)
    assert second["fenceReleased"] is False
    assert second["completionEventId"] == first["completionEventId"]
    assert second["evidenceObservation"]["observation"] == "receipt_matched"
    assert second["suggestedSubmissionStatus"] == "awaiting_approval"


def test_ego_guard_final_evaluate_releases_client_block_and_records_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("SHIPMORE_BROWSER_PROVIDER_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("SHIPMORE_FINAL_ACTION_JOURNAL_DIR", str(tmp_path / "journals"))
    monkeypatch.setenv("SHIPMORE_SERVER_FINAL_ACTION_FENCE", "0")
    monkeypatch.setenv("BACKLINK_BROWSER_PROVIDER", "ego-browser")
    monkeypatch.setenv("BACKLINK_WORKER_ID", "worker-01")
    monkeypatch.delenv("SHIPMORE_MANAGED_LEASE", raising=False)
    monkeypatch.delenv("SHIPMORE_LEASE_GUARD_PATH", raising=False)
    monkeypatch.setattr("browser_action_guard.refresh_lease_from_env", lambda *a, **k: {"success": True})

    begun = final_begin("item-ego-1", "submit")
    FinalActionJournal("item-ego-1", "submit").mark_dispatched()
    evaluated = evaluate_final_action(
        "item-ego-1",
        "submit",
        before_url="https://dir.example/submit",
        after_url="https://dir.example/submit",
        before_texts=["Name", "Website"],
        after_texts=["Name", "Website", "URL is required"],
        new_requests=[],
    )
    assert evaluated["fenceReleased"] is True
    assert evaluated["state"] == "client_validation_blocked"

    # Re-begin succeeds with the same completionEventId after fixing the form.
    begun_again = final_begin("item-ego-1", "submit")
    assert begun_again["completionEventId"] == begun["completionEventId"]


def test_complete_validator_blocks_unverified_positive_and_leaks_and_mismatches(tmp_path, monkeypatch):
    monkeypatch.setenv("SHIPMORE_FINAL_ACTION_JOURNAL_DIR", str(tmp_path))
    client = RecordingQueueClient()

    # Local journal resolved as outcome_unknown blocks positive complete.
    journal = FinalActionJournal("item-evidence-1", "submit")
    journal.prepare(worker_id="worker-01", session_id="s1")
    journal.mark_attempting()
    journal.resolve("outcome_unknown")
    with pytest.raises(ShipmoreClientError, match="outcome_unknown"):
        client.complete(_complete_args(submission_status="submitted"))

    # Dispatched journal with non-receipt observation blocks positive complete.
    j2 = FinalActionJournal("item-evidence-2", "submit")
    j2.prepare(worker_id="worker-01", session_id="s1")
    j2.mark_dispatched()
    j2.record_observation({"observation": "dispatch_uncertain", "signals": []})
    with pytest.raises(ShipmoreClientError, match="not 'receipt_matched'"):
        client.complete(_complete_args(run_item_id="item-evidence-2", submission_status="awaiting_approval"))

    # Explicit --submission-evidence-json with error signal blocks positive complete.
    with pytest.raises(ShipmoreClientError, match="blocking/error signals"):
        client.complete(
            _complete_args(
                run_item_id="item-evidence-3",
                submission_evidence_json=json.dumps({
                    "observation": "receipt_matched",
                    "signals": [{"kind": "error", "summary": "HTTP 500", "source": "network"}],
                }),
            )
        )

    # Channel / surface mismatches are blocked.
    with pytest.raises(ShipmoreClientError, match="email-only status"):
        client.complete(
            _complete_args(
                run_item_id="item-evidence-4",
                action_channel="web_form",
                submission_status="email_sent_awaiting_reply",
            )
        )
    with pytest.raises(ShipmoreClientError, match="no-action content surface"):
        client.complete(
            _complete_args(
                run_item_id="item-evidence-5",
                content_surface="short_note_no_action",
                submission_status="submitted",
            )
        )

    # Weak or contradictory exactResult is blocked.
    with pytest.raises(ShipmoreClientError, match="HTTP 200"):
        client.complete(_complete_args(run_item_id="item-evidence-6", exact_result="HTTP 200"))
    with pytest.raises(ShipmoreClientError, match="contradicts"):
        client.complete(_complete_args(run_item_id="item-evidence-7", exact_result="提交失败【500】"))

    # Raw email or credentials are blocked.
    with pytest.raises(ShipmoreClientError, match="raw email"):
        client.complete(_complete_args(run_item_id="item-evidence-8", exact_result="sent to founder@example.com"))
    with pytest.raises(ShipmoreClientError, match="credentials"):
        client.complete(_complete_args(run_item_id="item-evidence-9", follow_up_note="token=secret123"))

    # Valid receipt_matched evidence passes and is not leaked into API payload.
    result = client.complete(
        _complete_args(
            run_item_id="item-evidence-10",
            submission_evidence_json=json.dumps({
                "observation": "receipt_matched",
                "signals": [{"kind": "review", "summary": "In review queue", "source": "dom_diff"}],
            }),
        )
    )
    assert result["success"] is True
    assert "submissionEvidence" not in client.posted[-1]


def test_complete_cli_accepts_submission_evidence_json():
    args = build_parser().parse_args([
        "complete",
        "--run-item-id", "item-1",
        "--event-id", "evt-1",
        "--status", "completed",
        "--submission-status", "awaiting_approval",
        "--submission-evidence-json", '{"observation":"receipt_matched","signals":[]}',
    ])
    assert args.submission_evidence_json == '{"observation":"receipt_matched","signals":[]}'


def test_phase_one_and_two_docs_and_env_contracts():
    skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    worker = (SKILL_ROOT / "references" / "worker-loop.md").read_text(encoding="utf-8")
    auth = (SKILL_ROOT / "references" / "account-authentication.md").read_text(encoding="utf-8")
    entry = (SKILL_ROOT / "references" / "entry-and-content-routing.md").read_text(encoding="utf-8")
    routing = (SKILL_ROOT / "references" / "browser-control-routing.md").read_text(encoding="utf-8")
    agent_rt = (SKILL_ROOT / "references" / "agent-browser-runtime.md").read_text(encoding="utf-8")
    ego_rt = (SKILL_ROOT / "references" / "ego-browser-runtime.md").read_text(encoding="utf-8")
    checklist = (SKILL_ROOT / "EXEC-CHECKLIST.md").read_text(encoding="utf-8")
    example_env = (SKILL_ROOT / "example.env").read_text(encoding="utf-8")

    assert "SHIPMORE_MAX_ACTIVE_TABS=10" in skill
    assert "SHIPMORE_MAX_ACTIVE_TABS=10" in example_env
    assert "普通选择项" in skill and "普通选择项" in worker
    assert "刷新受影响登录页最多 3 次" in auth
    assert "New password" in auth
    assert "同稿预览" in entry and "公开读者页" in entry
    assert "视觉与结构信息的按需互补" in routing
    assert "tab-cleanup" in agent_rt
    assert "final-evaluate" in ego_rt
    assert "tab-budget" in ego_rt
    assert "前端校验拦截" in checklist


def test_rate_limited_http_429_and_daily_quota_are_not_rejected():
    # HTTP 429 from network request classifies as rate_limited and keeps fence locked.
    obs_net = evaluate_submission_evidence(
        before_url="https://newname.ai/submit",
        after_url="https://newname.ai/submit",
        before_texts=["Submit"],
        after_texts=["Submit"],
        new_requests=[{"method": "POST", "url": "https://newname.ai/api/submit", "status": 429}],
    )
    assert obs_net.observation == "rate_limited"
    assert obs_net.suggested_status == "form_in_progress"
    assert obs_net.can_unlock_journal is False
    assert any(s.kind == "rate_limited" for s in obs_net.signals)

    # DOM daily free quota message classifies as rate_limited.
    obs_dom = evaluate_submission_evidence(
        before_url="https://newname.ai/submit",
        after_url="https://newname.ai/submit",
        before_texts=["Submit"],
        after_texts=["Submit", "当日 3 个免费名额已满，请明天再试"],
        new_requests=[],
    )
    assert obs_dom.observation == "rate_limited"
    assert obs_dom.can_unlock_journal is False

    validator = CompleteEvidenceValidator()
    with pytest.raises(CompleteValidationError, match="429"):
        validator.validate(
            status="completed",
            submission_status="rejected",
            exact_result="提交被拒：当日 3 个免费名额已满（HTTP 429）",
        )
    with pytest.raises(CompleteValidationError, match="429"):
        validator.validate(
            status="completed",
            submission_status="rejected",
            exact_result="今日提交额度已用完",
            submission_evidence=obs_net.to_dict(),
        )
    # Normal permanent rejection still passes validation.
    validator.validate(
        status="completed",
        submission_status="rejected",
        exact_result="目录审核拒绝：仅接受开源项目",
    )


def test_expanded_client_validation_patterns_unlock_fence():
    for error_text in (
        "Category is required",
        "Please select a category",
        "You must accept the terms",
        "产品名称不能为空",
        "请勾选服务条款",
    ):
        obs = evaluate_submission_evidence(
            before_url="https://apprater.net/submit",
            after_url="https://apprater.net/submit",
            before_texts=["Submit for review"],
            after_texts=["Submit for review", error_text],
            new_requests=[],
        )
        assert obs.observation == "client_validation_blocked", error_text
        assert obs.can_unlock_journal is True


def test_p0_and_p1_doc_contracts():
    worker = (SKILL_ROOT / "references" / "worker-loop.md").read_text(encoding="utf-8")
    auth = (SKILL_ROOT / "references" / "account-authentication.md").read_text(encoding="utf-8")
    status = (SKILL_ROOT / "references" / "status-mapping.md").read_text(encoding="utf-8")

    # Backlink registration happens after account auth.
    assert worker.index("账号认证（含环境能力短路）") < worker.index("必需 backlink/badge 的首页链接注册与验证")
    assert "email-reader: gws|gmail-web|unavailable" in auth
    assert "无邮箱读信能力短路规则" in auth
    assert "一次受控免费注册尝试" in auth
    assert "临时限流 / 当日免费配额已满" in status

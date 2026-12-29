#!/usr/bin/env python3
"""Submission receipt observation, client-validation detection, and Complete validation."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from diagnostic_sanitizer import (
    CREDENTIAL_TEXT_RE,
    EMAIL_RE,
    sanitize_text,
    strip_url_secrets,
)


POSITIVE_SIGNAL_KINDS = frozenset({"submitted", "received", "review", "backend_success"})
NEGATIVE_SIGNAL_KINDS = frozenset({"challenge", "client_validation", "error", "placeholder", "rate_limited"})
POSITIVE_SUBMISSION_STATUSES = frozenset({"submitted", "awaiting_approval", "published"})
EMAIL_ONLY_STATUSES = frozenset({"email_sent_awaiting_reply", "email_send_outcome_unknown"})
NO_ACTION_SURFACES = frozenset({
    "short_note_no_action",
    "long_post_no_action",
    "unknown_no_action",
})
MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH"})

_READ_ONLY_ENDPOINT_RE = re.compile(
    r"(?:^|/)(?:search|suggest|autocomplete|validate|validation|check|preview|draft|"
    r"analytics|track|tracking|telemetry|events?|collect|captcha|verify|verification|"
    r"heartbeat|ping|metrics|log|logs|pixel|beacon)(?:/|$)",
    re.I,
)
_STATIC_ASSET_RE = re.compile(
    r"\.(?:css|js|mjs|map|png|jpe?g|gif|svg|webp|ico|woff2?|ttf|otf|mp4|webm)(?:$|\?)",
    re.I,
)

# Guard against negated or conditional sentences masquerading as positive receipts.
_NEGATED_POSITIVE_RE = re.compile(
    r"(?i)(?:not|never|n't)\s+(?:been\s+)?(?:successfully\s+)?(?:submitted|received|saved|accepted)|"
    r"\b(?:if|when|once)\s+your\s+(?:tool|product|submission|request|listing)\s+"
    r"(?:was|has been|is)\s+(?:successfully\s+)?(?:submitted|received)|"
    r"submission\s+(?:unsuccessful|failed)|failed\s+to\s+submit|"
    r"未提交|没有提交|未能提交|未保存|没保存|提交失败|提交未成功",
)

# Ordered signal rules: high-priority blockers/errors come before positive receipts.
_SIGNAL_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "challenge",
        re.compile(
            r"(?i)(?:re[ -]?captcha|hcaptcha|turnstile|captcha).{0,45}"
            r"(?:failed|invalid|expired|required|please try again)|"
            r"(?:please|must).{0,25}(?:verify\s+(?:that\s+)?you(?:'re|\s+are)\s+(?:a\s+)?human|"
            r"complete\s+(?:the\s+)?(?:verification|captcha))|"
            r"complete\s+the\s+cloudflare\s+check|verification\s+(?:needed|required|failed|expired)|"
            r"人机验证(?:失败|已过期|必填)|请完成(?:人机|安全)验证",
        ),
    ),
    (
        "rate_limited",
        re.compile(
            r"(?i)(?:daily\s+(?:free\s+)?(?:quota|limit|slots?)\s+(?:reached|exceeded|full|exhausted)|"
            r"(?:free\s+)?(?:quota|limit)\s+(?:reached|exceeded)\s+(?:for\s+)?today|"
            r"no\s+(?:more\s+)?free\s+slots?\s+(?:left|available|remaining)|"
            r"too\s+many\s+requests|rate\s+limit(?:ed|\s+exceeded)?|"
            r"(?:try|come\s+back)\s+again\s+tomorrow|"
            r"(?:当日|今日).{0,12}(?:免费)?(?:名额|配额|额度|次数)(?:已满|用完|耗尽|达到上限)|"
            r"(?:免费)?(?:名额|配额)已满|达到每日上限|请明天再试)",
        ),
    ),
    (
        "client_validation",
        re.compile(
            r"(?i)(?:this\s+field\s+is\s+required|required\s+field|"
            r"(?:name|title|description|tagline|category|tags?|email|url|website|logo|image|field)\s+"
            r"(?:is\s+required|cannot\s+be\s+(?:empty|blank)|must\s+not\s+be\s+empty)|"
            r"please\s+(?:fill\s+(?:out|in)|enter|provide|select|choose|check|agree|accept|complete)\s+"
            r"(?:this|all|a\s+valid|at\s+least|the\s+required|to\s+the|an?\s+(?:category|option|tag|file|image|logo|value|field))|"
            r"you\s+must\s+(?:agree|accept|select|enter|provide)|"
            r"invalid\s+(?:email|url|website|format|value|input|field)|"
            r"(?:email|url|website|field)\s+is\s+(?:required|invalid)|"
            r"must\s+be\s+a\s+valid\s+(?:url|email)|"
            r"too\s+(?:short|long)|at\s+least\s+\d+\s+characters|no\s+more\s+than\s+\d+\s+characters|"
            r"请填写(?:此|必填|有效)|此字段为必填|字段必填|不能为空|请选择|请勾选|请同意|"
            r"格式(?:错误|不正确|无效)|至少(?:需要)?\s*\d+\s*个?字|不能超过\s*\d+\s*个?字)",
        ),
    ),
    (
        "placeholder",
        re.compile(
            r"(?i)\b(?:placeholder|form\s+not\s+configured|demo\s+form|not\s+saved|changes\s+not\s+saved)\b",
        ),
    ),
    (
        "error",
        re.compile(
            r"(?i)(?:submission|request)\s+(?:was\s+|has\s+)?(?:failed|rejected|unsuccessful|denied)|"
            r"there\s+was\s+an\s+error\s+trying\s+to\s+send|"
            r"(?:failed|unable|could\s+not|cannot)\s+to\s+(?:submit|save|send|process)|"
            r"something\s+went\s+wrong|please\s+try\s+again\s+later|"
            r"提交失败|提交未成功|请求失败|发信失败",
        ),
    ),
    (
        "review",
        re.compile(
            r"(?i)your\s+(?:tool|product|submission|request|suggestion|listing|startup|app)\s+"
            r"(?:was|has\s+been|is)\s+(?:successfully\s+)?(?:submitted|queued|received)\s+"
            r"(?:for|to|in)\s+(?:admin(?:istrator)?\s+)?(?:review|approval)|"
            r"(?:pending|awaiting|under)\s+(?:admin(?:istrator)?\s+)?(?:review|approval)|"
            r"in\s+the\s+(?:free\s+|waiting\s+)?(?:review\s+)?queue|"
            r"we(?:'|’)ll\s+review\s+your\s+(?:tool|product|submission)|"
            r"已提交(?:至|进行)?审核|等待审核|等待批准|进入审核队列|审核中",
        ),
    ),
    (
        "submitted",
        re.compile(
            r"(?i)(?:your\s+|this\s+)?(?:tool|product|submission|request|suggestion|listing|startup|app)\s+"
            r"(?:was|has\s+been|is)\s+(?:successfully\s+)?submitted|"
            r"successfully\s+submitted|submitted\s+successfully|submission\s+(?:was\s+)?successful|"
            r"your\s+response\s+has\s+been\s+recorded|"
            r"提交成功|已成功提交|提交已成功",
        ),
    ),
    (
        "received",
        re.compile(
            r"(?i)(?:your\s+)?(?:tool|product|submission|request|suggestion|listing|startup|app)\s+"
            r"(?:was|has\s+been|is)\s+(?:successfully\s+)?received\b|"
            r"submission\s+(?:has\s+been\s+)?received|"
            r"we\s+(?:have\s+)?received\s+your\s+(?:submission|request|tool|product)|"
            r"(?:thank\s*you|thanks)\s+for\s+(?:your\s+)?(?:submission|submitting)|"
            r"站点已收件|已收到(?:您的|你的)?(?:提交|申请)",
        ),
    ),
    (
        "pending",
        re.compile(
            r"(?i)\b(?:review\s+queue|waiting\s+queue|queue\s*#\d+)\b",
        ),
    ),
)

_WEAK_EXACT_RESULT_RE = re.compile(
    r"(?i)^\s*(?:ok|done|clicked|click\s+succeeded|http\s*200|200\s*ok|navigated|form\s+cleared)\s*[.!]?\s*$"
)
_CONTRADICTORY_POSITIVE_EXACT_RESULT_RE = re.compile(
    r"(?i)(?:submission\s+failed|failed\s+to\s+submit|not\s+submitted|outcome\s+unknown|"
    r"提交失败|提交未成功|未提交|结果不明|发信失败)"
)
_TEMPORARY_RATE_LIMIT_EXACT_RESULT_RE = re.compile(
    r"(?i)(?:\bhttp\s*429\b|\b429\b|too\s+many\s+requests|rate\s+limit|"
    r"daily\s+(?:free\s+)?(?:quota|limit|slots?)\s+(?:reached|exceeded|full)|"
    r"(?:当日|今日).{0,12}(?:免费)?(?:名额|配额|额度|次数)(?:已满|用完|达到上限)|"
    r"(?:免费)?(?:名额|配额)已满|达到每日上限)"
)


class CompleteValidationError(ValueError):
    """Raised when a Complete payload contradicts local evidence or safety rules."""


@dataclass(frozen=True)
class EvidenceSignal:
    """Sanitized atomic evidence signal observed after a final action."""

    kind: str
    summary: str
    source: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "summary": self.summary, "source": self.source}


@dataclass(frozen=True)
class SubmissionObservation:
    """Deterministic classification produced from pre/post-click browser observations."""

    observation: str
    suggested_status: str
    matched_requests: int
    response_statuses: tuple[int, ...]
    signals: tuple[EvidenceSignal, ...]
    url_changed: bool
    observer_failed: bool
    can_unlock_journal: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation": self.observation,
            "suggestedStatus": self.suggested_status,
            "matchedRequests": self.matched_requests,
            "responseStatuses": list(self.response_statuses),
            "signals": [signal.to_dict() for signal in self.signals],
            "urlChanged": self.url_changed,
            "observerFailed": self.observer_failed,
            "canUnlockJournal": self.can_unlock_journal,
        }


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _normalized_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    return strip_url_secrets(cleaned)


def _walk_strings(node: Any, out: set[str], *, limit: int = 500) -> None:
    if len(out) >= limit or node is None:
        return
    if isinstance(node, str):
        for line in node.splitlines():
            text = _normalize_text(line)
            if text and len(text) <= 450:
                out.add(text)
                if len(out) >= limit:
                    return
        return
    if isinstance(node, Mapping):
        for key, value in node.items():
            # Skip raw URLs or opaque ref keys when harvesting visible text.
            if str(key).lower() in {"ref", "id", "href", "src", "url", "selector"}:
                continue
            _walk_strings(value, out, limit=limit)
    elif isinstance(node, (list, tuple, set)):
        for item in node:
            _walk_strings(item, out, limit=limit)


def extract_snapshot_texts(payload: Any) -> set[str]:
    """Extract normalized text snippets from an agent-browser snapshot payload or string list."""
    found: set[str] = set()
    _walk_strings(payload, found)
    return found


def extract_network_requests(payload: Any) -> list[dict[str, Any]]:
    """Extract a list of network request dicts from agent-browser network JSON."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, Mapping):
        data = payload.get("data")
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if isinstance(data, Mapping):
            for key in ("requests", "items", "entries"):
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        for key in ("requests", "items", "entries"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def is_business_request(request: Mapping[str, Any]) -> bool:
    """Return True when a network entry looks like a state-changing submission request."""
    method = str(request.get("method") or "").strip().upper()
    if method not in MUTATING_HTTP_METHODS:
        return False
    url = str(request.get("url") or "").strip()
    if not url:
        return True
    parsed = urlsplit(url)
    path = parsed.path or "/"
    if _STATIC_ASSET_RE.search(path):
        return False
    if _READ_ONLY_ENDPOINT_RE.search(path):
        return False
    return True


def inspect_backend_json(data: Any, *, depth: int = 0) -> tuple[str, str] | None:
    """Inspect parsed JSON for explicit success/failure markers; ignore bare HTTP 200."""
    if depth > 2 or not isinstance(data, Mapping):
        return None
    status = str(data.get("status") or "").strip().lower()
    error = data.get("error")
    explicit_failure = (
        data.get("success") is False
        or data.get("ok") is False
        or bool(error)
        or status in {"error", "failed", "failure", "rejected", "invalid"}
    )
    if explicit_failure:
        return ("error", "explicit backend failure")
    if data.get("success") is True:
        return ("backend_success", "explicit success=true")
    if data.get("ok") is True:
        return ("backend_success", "explicit ok=true")
    if status in {"success", "submitted", "received", "pending", "queued", "awaiting approval", "in review"}:
        return ("backend_success", f"explicit status={status}")
    for key in ("data", "result"):
        nested = inspect_backend_json(data.get(key), depth=depth + 1)
        if nested is not None:
            return nested
    return None


def classify_text_signals(
    before_texts: Iterable[str],
    after_texts: Iterable[str],
) -> list[EvidenceSignal]:
    """Classify newly appeared visible texts against pre-click baseline."""
    baseline = {_normalize_text(item) for item in before_texts if _normalize_text(item)}
    signals: list[EvidenceSignal] = []
    seen: set[tuple[str, str]] = set()
    for raw in after_texts:
        text = _normalize_text(raw)
        if not text or text in baseline:
            continue
        matched_kind = _match_signal_kind(text)
        if not matched_kind:
            continue
        summary = sanitize_text(text)[:180]
        key = (matched_kind, summary)
        if key not in seen:
            seen.add(key)
            signals.append(EvidenceSignal(kind=matched_kind, summary=summary, source="dom_diff"))
    return signals


def _match_signal_kind(text: str) -> str | None:
    for kind, pattern in _SIGNAL_RULES:
        if not pattern.search(text):
            continue
        if kind in POSITIVE_SIGNAL_KINDS or kind == "pending":
            if _NEGATED_POSITIVE_RE.search(text):
                return "error"
        return kind
    return None


def _collect_network_signals(
    new_requests: Sequence[Mapping[str, Any]],
    request_matcher: Callable[[Mapping[str, Any]], bool],
) -> tuple[int, list[int], list[EvidenceSignal]]:
    matched_count = 0
    statuses: list[int] = []
    signals: list[EvidenceSignal] = []
    for req in new_requests:
        if not request_matcher(req):
            continue
        matched_count += 1
        status = req.get("status")
        if isinstance(status, int):
            statuses.append(status)
            if status == 429:
                signals.append(
                    EvidenceSignal(
                        kind="rate_limited",
                        summary="HTTP 429 temporary quota or rate limit",
                        source="network",
                    )
                )
            elif status >= 400:
                signals.append(
                    EvidenceSignal(
                        kind="error",
                        summary=f"HTTP {status} business response",
                        source="network",
                    )
                )
        json_body = req.get("responseJson")
        if isinstance(json_body, Mapping):
            backend = inspect_backend_json(json_body)
            if backend is not None:
                signals.append(
                    EvidenceSignal(kind=backend[0], summary=backend[1], source="network")
                )
    return matched_count, statuses, signals


def evaluate_submission_evidence(
    *,
    before_url: str,
    after_url: str,
    before_texts: Iterable[str],
    after_texts: Iterable[str],
    new_requests: Sequence[Mapping[str, Any]] = (),
    observer_failed: bool = False,
    request_matcher: Callable[[Mapping[str, Any]], bool] = is_business_request,
) -> SubmissionObservation:
    """Evaluate pre/post-click signals to distinguish client block, receipt, or unknown."""
    url_changed = bool(_normalized_url(before_url) and _normalized_url(after_url)
                       and _normalized_url(before_url) != _normalized_url(after_url))
    dom_signals = classify_text_signals(before_texts, after_texts)
    matched_requests, statuses, net_signals = _collect_network_signals(
        new_requests, request_matcher
    )
    all_signals = tuple(dom_signals + net_signals)
    kinds = {signal.kind for signal in all_signals}

    # Strict unlock condition: client validation blocked with zero business requests and intact observer.
    if (
        "client_validation" in kinds
        and matched_requests == 0
        and not url_changed
        and not observer_failed
        and not (kinds & (POSITIVE_SIGNAL_KINDS | {"pending"}))
    ):
        return SubmissionObservation(
            observation="client_validation_blocked",
            suggested_status="form_in_progress",
            matched_requests=0,
            response_statuses=tuple(statuses),
            signals=all_signals,
            url_changed=False,
            observer_failed=False,
            can_unlock_journal=True,
        )

    # Temporary quota exhaustion or HTTP 429 is retryable later, never a permanent rejection.
    if "rate_limited" in kinds:
        return SubmissionObservation(
            observation="rate_limited",
            suggested_status="form_in_progress",
            matched_requests=matched_requests,
            response_statuses=tuple(statuses),
            signals=all_signals,
            url_changed=url_changed,
            observer_failed=observer_failed,
            can_unlock_journal=False,
        )

    # Any error, placeholder, or verification challenge vetoes a positive receipt.
    if kinds & NEGATIVE_SIGNAL_KINDS:
        observation = "rejected_without_effect" if matched_requests > 0 else "dispatch_uncertain"
        return SubmissionObservation(
            observation=observation,
            suggested_status="submission_outcome_unknown",
            matched_requests=matched_requests,
            response_statuses=tuple(statuses),
            signals=all_signals,
            url_changed=url_changed,
            observer_failed=observer_failed,
            can_unlock_journal=False,
        )

    # Positive receipt requires either a matched business request or a post-click navigation + native signal.
    has_positive = bool(kinds & POSITIVE_SIGNAL_KINDS)
    if has_positive and (matched_requests > 0 or url_changed):
        waiting = bool(kinds & {"review", "pending"}) or any(
            re.search(r"(?i)review|queue|awaiting|pending|审核|批准", signal.summary)
            for signal in all_signals
            if signal.kind in POSITIVE_SIGNAL_KINDS
        )
        return SubmissionObservation(
            observation="receipt_matched",
            suggested_status="awaiting_approval" if waiting else "submitted",
            matched_requests=matched_requests,
            response_statuses=tuple(statuses),
            signals=all_signals,
            url_changed=url_changed,
            observer_failed=observer_failed,
            can_unlock_journal=False,
        )

    observation = "request_observed" if matched_requests > 0 else "dispatch_uncertain"
    return SubmissionObservation(
        observation=observation,
        suggested_status="submission_outcome_unknown",
        matched_requests=matched_requests,
        response_statuses=tuple(statuses),
        signals=all_signals,
        url_changed=url_changed,
        observer_failed=observer_failed,
        can_unlock_journal=False,
    )


class CompleteEvidenceValidator:
    """Validates Shipmore Complete payloads against evidence, channel, surface, and privacy rules."""

    def validate(
        self,
        *,
        status: str,
        submission_status: str,
        action_channel: str | None = None,
        content_surface: str | None = None,
        exact_result: str | None = None,
        last_error: str | None = None,
        evidence_reference: str | None = None,
        follow_up_note: str | None = None,
        public_listing_url: str | None = None,
        submission_evidence: Mapping[str, Any] | None = None,
        final_action_journals: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        self._check_channel_and_surface(submission_status, action_channel, content_surface)
        self._check_privacy(exact_result, last_error, evidence_reference, follow_up_note)
        self._check_rate_limit_not_rejected(
            submission_status=submission_status,
            exact_result=exact_result,
            submission_evidence=submission_evidence,
        )
        self._check_positive_result_claims(
            status=status,
            submission_status=submission_status,
            exact_result=exact_result,
            public_listing_url=public_listing_url,
            submission_evidence=submission_evidence,
            final_action_journals=final_action_journals,
        )

    def _check_channel_and_surface(
        self,
        submission_status: str,
        action_channel: str | None,
        content_surface: str | None,
    ) -> None:
        if action_channel == "web_form" and submission_status in EMAIL_ONLY_STATUSES:
            raise CompleteValidationError(
                f"web_form cannot complete with email-only status {submission_status}"
            )
        if action_channel == "official_contact_email" and submission_status in POSITIVE_SUBMISSION_STATUSES:
            raise CompleteValidationError(
                f"official_contact_email cannot use web form status {submission_status}"
            )
        if content_surface in NO_ACTION_SURFACES and submission_status in (
            POSITIVE_SUBMISSION_STATUSES | {"form_in_progress", "draft_saved"}
        ):
            raise CompleteValidationError(
                f"no-action content surface {content_surface} cannot complete with {submission_status}"
            )

    def _check_privacy(
        self,
        exact_result: str | None,
        last_error: str | None,
        evidence_reference: str | None,
        follow_up_note: str | None,
    ) -> None:
        fields = {
            "exactResult": exact_result,
            "lastError": last_error,
            "evidenceReference": evidence_reference,
            "followUpNote": follow_up_note,
        }
        for name, value in fields.items():
            if not value:
                continue
            if EMAIL_RE.search(value):
                raise CompleteValidationError(
                    f"{name} must not contain raw email addresses"
                )
            if CREDENTIAL_TEXT_RE.search(value):
                raise CompleteValidationError(
                    f"{name} must not contain credentials, tokens, cookies, or OTP values"
                )

    def _check_rate_limit_not_rejected(
        self,
        *,
        submission_status: str,
        exact_result: str | None,
        submission_evidence: Mapping[str, Any] | None,
    ) -> None:
        if submission_status != "rejected":
            return
        if submission_evidence is not None:
            observation = str(submission_evidence.get("observation") or "").strip()
            signals = submission_evidence.get("signals") or []
            has_rate_limit_signal = any(
                isinstance(item, Mapping) and item.get("kind") == "rate_limited"
                for item in signals
            )
            if observation == "rate_limited" or has_rate_limit_signal:
                raise CompleteValidationError(
                    "temporary rate limit / daily quota exhaustion (HTTP 429) must not be "
                    "completed as permanent 'rejected'; block with followUpAt for next-day retry"
                )
        if exact_result and _TEMPORARY_RATE_LIMIT_EXACT_RESULT_RE.search(exact_result):
            raise CompleteValidationError(
                "exactResult indicates temporary HTTP 429 / daily quota limit; "
                "do not mark as permanent 'rejected'"
            )

    def _check_positive_result_claims(
        self,
        *,
        status: str,
        submission_status: str,
        exact_result: str | None,
        public_listing_url: str | None,
        submission_evidence: Mapping[str, Any] | None,
        final_action_journals: Sequence[Mapping[str, Any]],
    ) -> None:
        if status == "skipped" or submission_status not in POSITIVE_SUBMISSION_STATUSES:
            return
        if exact_result is not None:
            if _WEAK_EXACT_RESULT_RE.match(exact_result):
                raise CompleteValidationError(
                    "exactResult cannot rely solely on click, HTTP 200, or navigation"
                )
            if _CONTRADICTORY_POSITIVE_EXACT_RESULT_RE.search(exact_result):
                raise CompleteValidationError(
                    f"exactResult contradicts positive submissionStatus {submission_status}"
                )
        if submission_evidence is not None:
            self._check_submission_evidence(submission_status, public_listing_url, submission_evidence)
        self._check_journals(submission_status, public_listing_url, final_action_journals)

    def _check_submission_evidence(
        self,
        submission_status: str,
        public_listing_url: str | None,
        evidence: Mapping[str, Any],
    ) -> None:
        observation = str(evidence.get("observation") or "").strip()
        signals = evidence.get("signals") or []
        signal_kinds = {
            str(item.get("kind") or "")
            for item in signals
            if isinstance(item, Mapping)
        }
        if signal_kinds & NEGATIVE_SIGNAL_KINDS:
            raise CompleteValidationError(
                f"submission evidence contains blocking/error signals ({sorted(signal_kinds & NEGATIVE_SIGNAL_KINDS)}); "
                f"cannot complete as {submission_status}"
            )
        if submission_status == "published" and (public_listing_url or "").strip():
            return
        if observation != "receipt_matched":
            raise CompleteValidationError(
                f"submission evidence observation is '{observation or 'missing'}', not 'receipt_matched'; "
                "use submission_outcome_unknown or verify receipt before completing as positive"
            )

    def _check_journals(
        self,
        submission_status: str,
        public_listing_url: str | None,
        journals: Sequence[Mapping[str, Any]],
    ) -> None:
        for journal in journals:
            state = str(journal.get("state") or "").strip()
            if state in {"outcome_unknown", "rejected", "client_validation_blocked"}:
                raise CompleteValidationError(
                    f"local final-action journal is '{state}'; resolve with confirmed evidence "
                    f"before completing as {submission_status}"
                )
            obs = journal.get("evidenceObservation")
            if state == "dispatched" and isinstance(obs, Mapping):
                self._check_submission_evidence(submission_status, public_listing_url, obs)

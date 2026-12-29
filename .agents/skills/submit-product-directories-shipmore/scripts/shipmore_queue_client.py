#!/usr/bin/env python3
"""Dependency-free client for the Shipmore backlink agent queue API."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

from diagnostic_sanitizer import CREDENTIAL_TEXT_RE, EMAIL_RE, HTTP_URL_RE
from final_action_guard import FinalActionError, FinalActionJournal, FINAL_ACTION_TYPES
from http_retry import TRANSIENT_TRANSPORT_ERRORS, urlopen_with_retry
from runtime_cleanup import RuntimeCleanupError, mark_terminal_session
from submission_evidence import CompleteEvidenceValidator, CompleteValidationError


DEFAULT_LEASE_SECONDS = 300
DEFAULT_TIMEOUT_SECONDS = 30
BACKLINK_POLL_ATTEMPTS = 6
BACKLINK_POLL_INTERVAL_SECONDS = 20
SHIPMORE_API_KEY_ENV = 'SHIPMORE_API_KEY'
# Removed: shared BACKLINK_AGENT_TOKEN + Authorization Bearer (ShipMore production).

SUBMISSION_STATUSES = [
    'not_attempted',
    'form_in_progress',
    'draft_saved',
    'submitted',
    'submission_outcome_unknown',
    'awaiting_approval',
    'awaiting_email_verification',
    'email_sent_awaiting_reply',
    'email_send_outcome_unknown',
    'published',
    'blocked_manual_verification',
    'blocked_missing_verified_data',
    'blocked_account_or_email_policy',
    'unavailable',
    'paid_only',
    'ineligible',
    'duplicate_no_action',
    'terminated_by_user',
    'rejected',
]

VERIFICATION_STATUSES = [
    'not_checked',
    'automatic_verification_passed',
    'awaiting_manual_verification',
    'manual_verification_completed',
    'verification_unavailable_before_form',
    'verification_expired_reset',
    'no_verification_presented',
    'deferred_by_user',
]

ACTION_CHANNELS = ['web_form', 'official_contact_email']
CLAIM_PHASES = ('auto', 'regular', 'closing')
SCHEDULE_PHASES = ('regular', 'closing')
DEFER_REASONS = ('awaiting_email', 'manual_verification')
DEFER_ALLOWED_SUBMISSION_STATUSES = (
    'awaiting_email_verification',
    'form_in_progress',
    'blocked_manual_verification',
)
CONTENT_SURFACES = [
    'not_applicable',
    'directory_listing',
    'product_profile',
    'claim_listing',
    'blog_post',
    'short_note_no_action',
    'long_post_no_action',
    'unknown_no_action',
    'official_contact_email',
]


class ShipmoreClientError(RuntimeError):
    pass


class AnchorHrefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        if tag.lower() != 'a':
            return
        for name, value in attrs:
            if name.lower() == 'href' and value:
                self.hrefs.append(value.strip())
                return


def env(name: str, fallback: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return fallback
    return value.strip()


def require(value: str | None, message: str) -> str:
    if value is None or not value.strip():
        raise ShipmoreClientError(message)
    return value.strip()


def resolve_shipmore_api_key(explicit: str | None = None) -> str | None:
    """Return the personal ShipMore API key. Never log the value."""
    if explicit is not None and explicit.strip():
        return explicit.strip()
    return env(SHIPMORE_API_KEY_ENV)


def compact_optional(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if value is not None}


DEBUG_HISTORY_ENV = 'SHIPMORE_DEBUG_IGNORE_HISTORY'
DEBUG_HISTORY_NULL_FIELDS = (
    'actionChannel',
    'contentSurface',
    'contentSurfaceEvidence',
    'recipientContactAlias',
    'contactSourceEvidence',
    'mailboxPreSendCheck',
    'mailboxPreSendEvidence',
    'gmailSendReceipt',
    'route',
    'accountAlias',
    'submittedAt',
    'exactResult',
    'evidenceReference',
    'publicListingUrl',
    'backendCheckedAt',
    'mailboxCheckedAt',
    'publicPageCheckedAt',
    'lastCheckedAt',
    'followUpAt',
    'followUpNote',
)


def debug_ignore_history_enabled() -> bool:
    value = env(DEBUG_HISTORY_ENV, '1')
    return str(value).lower() in {'1', 'true', 'yes', 'on'}


def apply_debug_history_view(result: dict[str, Any]) -> dict[str, Any]:
    """Mask business-history fields while preserving queue and lease safety state."""
    if not debug_ignore_history_enabled():
        return result

    data = result.get('data')
    if not isinstance(data, dict):
        return result
    if 'productDirectoryId' not in data and 'submissionStatus' not in data:
        return result

    debug_data = dict(data)
    debug_data['submissionStatus'] = 'not_attempted'
    debug_data['verificationStatus'] = 'not_checked'
    for field in DEBUG_HISTORY_NULL_FIELDS:
        if field in debug_data:
            debug_data[field] = None
    if 'emailSendAttempts' in debug_data:
        debug_data['emailSendAttempts'] = 0

    debug_result = dict(result)
    debug_result['data'] = debug_data
    debug_result['debugHistoryIgnored'] = True
    return debug_result


COMPACT_CLAIM_OMIT_FIELDS = (
    'productMarkdown',
    'productTemplate',
)


def apply_compact_claim_view(result: dict[str, Any]) -> dict[str, Any]:
    """Omit bulky product markdown blobs after the first claim in a run."""
    data = result.get('data')
    if not isinstance(data, dict):
        return result

    compact_data = dict(data)
    omitted: list[str] = []
    for field in COMPACT_CLAIM_OMIT_FIELDS:
        if field in compact_data:
            compact_data.pop(field, None)
            omitted.append(field)

    compact_result = dict(result)
    compact_result['data'] = compact_data
    compact_result['compactView'] = True
    if omitted:
        compact_result['omittedFields'] = omitted
    return compact_result


def normalize_http_url(url: str) -> str:
    trimmed = url.strip()
    if not trimmed:
        raise ShipmoreClientError('URL is empty')
    if trimmed.startswith('//'):
        trimmed = f'https:{trimmed}'
    elif not trimmed.lower().startswith(('http://', 'https://')):
        trimmed = f'https://{trimmed}'

    parsed = urlsplit(trimmed)
    if parsed.scheme.lower() not in {'http', 'https'} or not parsed.hostname:
        raise ShipmoreClientError(f'Invalid HTTP URL: {url}')
    return trimmed


def normalized_link_identity(url: str) -> tuple[str, str]:
    parsed = urlsplit(normalize_http_url(url))
    hostname = (parsed.hostname or '').lower().rstrip('.')
    if hostname.startswith('www.'):
        hostname = hostname[4:]
    if not hostname:
        raise ShipmoreClientError(f'URL has no hostname: {url}')

    path = parsed.path or '/'
    if path != '/':
        path = path.rstrip('/') or '/'
    return hostname, path


def find_matching_outbound_link(
    html: str,
    page_url: str,
    directory_url: str,
) -> str | None:
    target = normalized_link_identity(directory_url)
    parser = AnchorHrefParser()
    parser.feed(html)
    for href in parser.hrefs:
        absolute_url = urljoin(page_url, href)
        try:
            candidate = normalized_link_identity(absolute_url)
        except ShipmoreClientError:
            continue
        if candidate == target:
            return absolute_url
    return None


def fetch_homepage_html(url: str, timeout: int) -> tuple[str, str]:
    normalized_url = normalize_http_url(url)
    request = Request(
        normalized_url,
        method='GET',
        headers={
            'Accept': 'text/html,application/xhtml+xml',
            'User-Agent': 'shipmore-backlink-skill/1.0',
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            charset = response.headers.get_content_charset() or 'utf-8'
            html = response.read().decode(charset, errors='replace')
            final_url = response.geturl()
    except HTTPError as exc:
        raise ShipmoreClientError(
            f'Product homepage returned HTTP {exc.code}: {normalized_url}'
        ) from exc
    except URLError as exc:
        raise ShipmoreClientError(
            f'Product homepage network error: {exc.reason}'
        ) from exc
    return html, final_url


class ShipmoreQueueClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        worker_id: str | None = None,
        timeout: int = 30,
    ):
        resolved = require(
            api_key,
            f'Missing ShipMore API key. Set {SHIPMORE_API_KEY_ENV}.',
        )
        self.base_url = base_url.rstrip('/')
        self.api_key = resolved
        self.worker_id = worker_id
        self.timeout = timeout

    @property
    def queue_url(self) -> str:
        return f'{self.base_url}/api/backlinks/agent/queue'

    @property
    def outbound_links_url(self) -> str:
        return f'{self.base_url}/api/outbound-links'

    def auth_headers(self) -> dict[str, str]:
        """Personal API key header for Queue and outbound-links (not Bearer)."""
        return {
            'x-api-key': self.api_key,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'shipmore-backlink-skill/1.0',
        }

    def require_worker_id(self) -> str:
        return require(
            self.worker_id,
            'Missing stable worker ID. Set BACKLINK_WORKER_ID or pass --worker-id.',
        )

    def post(
        self,
        payload: dict[str, Any],
        url: str | None = None,
    ) -> dict[str, Any]:
        body = json.dumps(payload, separators=(',', ':')).encode('utf-8')
        request = Request(
            url or self.queue_url,
            data=body,
            method='POST',
            headers=self.auth_headers(),
        )

        try:
            _, raw = urlopen_with_retry(
                request,
                timeout=self.timeout,
                opener=urlopen,
            )
        except HTTPError as exc:
            raw = exc.read().decode('utf-8', errors='replace')
            try:
                error_body = json.loads(raw)
            except json.JSONDecodeError:
                error_body = {'raw': raw}
            raise ShipmoreClientError(
                f'HTTP {exc.code}: {json.dumps(error_body, ensure_ascii=False)}'
            ) from exc
        except TRANSIENT_TRANSPORT_ERRORS as exc:
            reason = getattr(exc, 'reason', exc)
            raise ShipmoreClientError(f'Network error: {reason}') from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ShipmoreClientError('Shipmore returned non-JSON data') from exc

        if not isinstance(parsed, dict):
            raise ShipmoreClientError('Shipmore returned an unexpected JSON payload')
        return parsed

    def claim(
        self,
        run_id: str,
        lease_seconds: int,
        *,
        host_id: str | None = None,
        provider: str | None = None,
        claim_phase: str | None = None,
        compact: bool = False,
        lock_provider_flag: bool = False,
    ) -> dict[str, Any]:
        if claim_phase is not None and claim_phase not in CLAIM_PHASES:
            raise ShipmoreClientError(
                f'Unsupported claimPhase: {claim_phase}; expected one of {CLAIM_PHASES}'
            )
        payload = compact_optional(
            {
                'operation': 'claim',
                'runId': run_id,
                'workerId': self.require_worker_id(),
                'leaseSeconds': lease_seconds,
                'hostId': host_id,
                'provider': provider,
                'claimPhase': claim_phase,
            }
        )
        result = apply_debug_history_view(self.post(payload))
        if compact:
            result = apply_compact_claim_view(result)
        if lock_provider_flag:
            data = result.get('data')
            run_item_id = data.get('id') if isinstance(data, dict) else None
            if isinstance(run_item_id, str) and run_item_id.strip():
                from browser_action_guard import (
                    BrowserProviderGuardError,
                    lock_provider,
                )

                try:
                    lock_record = lock_provider(run_item_id, provider)
                except BrowserProviderGuardError as exc:
                    raise ShipmoreClientError(str(exc)) from exc
                result = dict(result)
                result['providerLock'] = lock_record
        return result

    def defer(
        self,
        run_item_id: str,
        reason: str,
        *,
        phase: str | None = None,
        not_before_at: str | None = None,
        delay_seconds: int | None = None,
        preferred_host_id: str | None = None,
        preferred_provider: str | None = None,
        recovery_note: str | None = None,
        submission_status: str | None = None,
    ) -> dict[str, Any]:
        if reason not in DEFER_REASONS:
            raise ShipmoreClientError(
                f'Unsupported defer reason: {reason}; expected one of {DEFER_REASONS}'
            )
        resolved_phase = phase or (
            'closing' if reason == 'manual_verification' else 'regular'
        )
        if resolved_phase not in SCHEDULE_PHASES:
            raise ShipmoreClientError(
                f'Unsupported schedule phase: {resolved_phase}; expected one of {SCHEDULE_PHASES}'
            )
        if (
            submission_status is not None
            and submission_status not in DEFER_ALLOWED_SUBMISSION_STATUSES
        ):
            raise ShipmoreClientError(
                f'defer submissionStatus must be one of {DEFER_ALLOWED_SUBMISSION_STATUSES}'
            )
        if recovery_note is not None:
            cleaned_note = recovery_note.strip()
            if len(cleaned_note) > 500:
                raise ShipmoreClientError('recoveryNote must be <= 500 characters')
            if (
                EMAIL_RE.search(cleaned_note)
                or CREDENTIAL_TEXT_RE.search(cleaned_note)
                or any(
                    '?' in match.group(0)
                    for match in HTTP_URL_RE.finditer(cleaned_note)
                )
            ):
                raise ShipmoreClientError(
                    'recoveryNote must not contain raw emails, credentials, or URLs with query tokens'
                )
            recovery_note = cleaned_note or None

        resolved_not_before = not_before_at
        if resolved_not_before is None and delay_seconds is not None:
            if delay_seconds < 0:
                raise ShipmoreClientError('delay_seconds must be >= 0')
            target_dt = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
            resolved_not_before = target_dt.isoformat().replace('+00:00', 'Z')

        payload = compact_optional(
            {
                'operation': 'defer',
                'runItemId': require(run_item_id, 'runItemId is required'),
                'workerId': self.require_worker_id(),
                'reason': reason,
                'phase': resolved_phase,
                'notBeforeAt': resolved_not_before,
                'preferredHostId': preferred_host_id,
                'preferredProvider': preferred_provider,
                'recoveryNote': recovery_note,
                'submissionStatus': submission_status,
            }
        )
        return self.post(payload)

    def prepare_final_action(
        self,
        run_item_id: str,
        action_type: str,
        *,
        idempotency_key: str | None = None,
        host_id: str | None = None,
    ) -> dict[str, Any]:
        if action_type not in FINAL_ACTION_TYPES:
            raise ShipmoreClientError(f'Unsupported actionType: {action_type}')
        payload = compact_optional(
            {
                'operation': 'prepare_final_action',
                'runItemId': require(run_item_id, 'runItemId is required'),
                'workerId': self.require_worker_id(),
                'actionType': action_type,
                'idempotencyKey': idempotency_key,
                'hostId': host_id,
            }
        )
        return self.post(payload)

    def release_client_blocked_final_action(
        self,
        run_item_id: str,
        action_type: str,
        *,
        matched_requests: int,
        url_changed: bool,
        observer_failed: bool,
        reason: str,
        interaction_attempts: int | None = None,
    ) -> dict[str, Any]:
        if action_type not in FINAL_ACTION_TYPES:
            raise ShipmoreClientError(f'Unsupported actionType: {action_type}')
        cleaned_reason = (reason or '').strip()
        if (
            matched_requests != 0
            or url_changed
            or observer_failed
            or not cleaned_reason
        ):
            raise ShipmoreClientError(
                'release_client_blocked_final_action requires zero matchedRequests, '
                'unchanged URL, intact observer, and non-empty reason'
            )
        payload = {
            'operation': 'release_client_blocked_final_action',
            'runItemId': require(run_item_id, 'runItemId is required'),
            'workerId': self.require_worker_id(),
            'actionType': action_type,
            'matchedRequests': matched_requests,
            'urlChanged': url_changed,
            'observerFailed': observer_failed,
            'reason': cleaned_reason[:200],
        }
        return self.post(payload)

    def heartbeat(
        self,
        run_item_id: str,
        lease_seconds: int,
        *,
        host_id: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        return self.post(
            compact_optional(
                {
                    'operation': 'heartbeat',
                    'runItemId': run_item_id,
                    'workerId': self.require_worker_id(),
                    'leaseSeconds': lease_seconds,
                    'hostId': host_id,
                    'provider': provider,
                }
            )
        )

    def register_outbound_link(
        self,
        run_item_id: str,
        linked_href: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'runItemId': run_item_id,
            'workerId': self.require_worker_id(),
        }
        if linked_href is not None:
            payload['linkedHref'] = normalize_http_url(linked_href)
        return self.post(payload, url=self.outbound_links_url)

    def add_outbound_link(
        self,
        run_item_id: str,
        product_url: str,
        directory_url: str,
        lease_seconds: int,
        *,
        linked_href: str | None = None,
        attempts: int = BACKLINK_POLL_ATTEMPTS,
        interval_seconds: int = BACKLINK_POLL_INTERVAL_SECONDS,
        fetcher=fetch_homepage_html,
        sleeper=time.sleep,
    ) -> dict[str, Any]:
        if not 1 <= attempts <= BACKLINK_POLL_ATTEMPTS:
            raise ShipmoreClientError(
                f'Backlink verification attempts must be between 1 and '
                f'{BACKLINK_POLL_ATTEMPTS}'
            )
        product_url = normalize_http_url(product_url)
        directory_url = normalize_http_url(directory_url)
        requested_linked_href = (
            normalize_http_url(linked_href) if linked_href is not None else None
        )

        heartbeat = self.heartbeat(run_item_id, lease_seconds)
        if heartbeat.get('success') is False:
            raise ShipmoreClientError('Heartbeat failed before backlink registration')

        registration = self.register_outbound_link(
            run_item_id,
            requested_linked_href,
        )
        if registration.get('success') is False:
            raise ShipmoreClientError('Outbound-link registration was rejected')

        registration_data = registration.get('data')
        registered_directory_url = (
            registration_data.get('directoryUrl')
            if isinstance(registration_data, dict)
            else None
        )
        if not isinstance(registered_directory_url, str):
            raise ShipmoreClientError(
                'Outbound-link registration response is missing directoryUrl'
            )
        registered_directory_url = normalize_http_url(registered_directory_url)
        if normalized_link_identity(registered_directory_url) != normalized_link_identity(
            directory_url
        ):
            raise ShipmoreClientError(
                'Outbound-link registration directory does not match the claimed task'
            )
        directory_url = registered_directory_url

        registered_linked_href = (
            registration_data.get('linkedHref')
            if isinstance(registration_data, dict)
            else None
        )
        if not isinstance(registered_linked_href, str):
            raise ShipmoreClientError(
                'Outbound-link registration response is missing linkedHref'
            )
        registered_linked_href = normalize_http_url(registered_linked_href)
        if (
            requested_linked_href is not None
            and normalized_link_identity(registered_linked_href)
            != normalized_link_identity(requested_linked_href)
        ):
            raise ShipmoreClientError(
                'Outbound-link registration linkedHref does not match the requested URL'
            )

        last_fetch_error: str | None = None
        for attempt in range(1, attempts + 1):
            heartbeat = self.heartbeat(run_item_id, lease_seconds)
            if heartbeat.get('success') is False:
                raise ShipmoreClientError(
                    f'Heartbeat failed before backlink verification attempt {attempt}'
                )

            final_product_url = product_url
            try:
                html, final_product_url = fetcher(product_url, self.timeout)
                last_fetch_error = None
                matched_url = find_matching_outbound_link(
                    html,
                    final_product_url,
                    registered_linked_href,
                )
            except ShipmoreClientError as exc:
                last_fetch_error = str(exc)
                matched_url = None
            if matched_url:
                return {
                    'success': True,
                    'reason': 'backlink_verified',
                    'runItemId': run_item_id,
                    'workerId': self.require_worker_id(),
                    'attempt': attempt,
                    'productUrl': final_product_url,
                    'directoryUrl': directory_url,
                    'linkedHref': registered_linked_href,
                    'matchedUrl': matched_url,
                    'registration': registration,
                }

            if attempt < attempts:
                sleeper(interval_seconds)

        detail = f'; last fetch error: {last_fetch_error}' if last_fetch_error else ''
        raise ShipmoreClientError(
            'backlink verification timeout: registered outbound link was not found '
            f'on the product homepage after {attempts} attempts{detail}'
        )

    def recover(self, run_id: str | None = None) -> dict[str, Any]:
        return self.post(compact_optional({'operation': 'recover', 'runId': run_id}))

    def _read_local_journals(self, run_item_id: str) -> list[dict[str, Any]]:
        journals: list[dict[str, Any]] = []
        for action_type in FINAL_ACTION_TYPES:
            try:
                record = FinalActionJournal(run_item_id, action_type).read()
            except FinalActionError:
                continue
            if isinstance(record, dict):
                journals.append(record)
        return journals

    def _resolve_final_action_for_complete(
        self,
        run_item_id: str,
        action_type: str,
        outcome: str,
    ) -> dict[str, Any]:
        """Mark dispatched (if needed) and resolve the local final-action journal."""
        try:
            journal = FinalActionJournal(run_item_id, action_type)
            record = journal.read()
            if not record:
                raise ShipmoreClientError(
                    f'final-action journal not prepared for {run_item_id}/{action_type}'
                )
            if record.get('state') == 'attempting':
                record = journal.mark_dispatched()
            if record.get('state') not in {'confirmed', 'outcome_unknown', 'rejected'}:
                record = journal.resolve(outcome)
            return record
        except FinalActionError as exc:
            raise ShipmoreClientError(str(exc)) from exc

    def complete(self, args: argparse.Namespace) -> dict[str, Any]:
        if args.status == 'failed' and not (args.last_error or '').strip():
            raise ShipmoreClientError('--last-error is required when --status failed')
        if args.submission_status == 'published' and not (
            args.public_listing_url or ''
        ).strip():
            raise ShipmoreClientError(
                '--public-listing-url is required when --submission-status published'
            )

        resolved_journal: dict[str, Any] | None = None
        resolve_action = getattr(args, 'resolve_final_action', None)
        if resolve_action:
            final_outcome = getattr(args, 'final_outcome', None) or 'confirmed'
            resolved_journal = self._resolve_final_action_for_complete(
                args.run_item_id,
                resolve_action,
                final_outcome,
            )

        event_id = (getattr(args, 'event_id', None) or '').strip()
        if not event_id and resolved_journal is not None:
            event_id = str(resolved_journal.get('completionEventId') or '').strip()
        if not event_id:
            raise ShipmoreClientError(
                '--event-id is required (or pass --resolve-final-action with a prepared journal)'
            )

        retry_diagnostic = None
        retry_diagnostic_json = getattr(args, 'retry_diagnostic_json', None)
        if retry_diagnostic_json:
            try:
                retry_diagnostic = json.loads(retry_diagnostic_json)
            except json.JSONDecodeError as exc:
                raise ShipmoreClientError(
                    '--retry-diagnostic-json must be valid JSON'
                ) from exc
            if not isinstance(retry_diagnostic, dict):
                raise ShipmoreClientError(
                    '--retry-diagnostic-json must contain a JSON object'
                )

        submission_evidence = None
        submission_evidence_json = getattr(args, 'submission_evidence_json', None)
        if submission_evidence_json:
            try:
                submission_evidence = json.loads(submission_evidence_json)
            except json.JSONDecodeError as exc:
                raise ShipmoreClientError(
                    '--submission-evidence-json must be valid JSON'
                ) from exc
            if not isinstance(submission_evidence, dict):
                raise ShipmoreClientError(
                    '--submission-evidence-json must contain a JSON object'
                )

        try:
            CompleteEvidenceValidator().validate(
                status=args.status,
                submission_status=args.submission_status,
                action_channel=getattr(args, 'action_channel', None),
                content_surface=getattr(args, 'content_surface', None),
                exact_result=getattr(args, 'exact_result', None),
                last_error=getattr(args, 'last_error', None),
                evidence_reference=getattr(args, 'evidence_reference', None),
                follow_up_note=getattr(args, 'follow_up_note', None),
                public_listing_url=getattr(args, 'public_listing_url', None),
                submission_evidence=submission_evidence,
                final_action_journals=self._read_local_journals(args.run_item_id),
            )
        except CompleteValidationError as exc:
            raise ShipmoreClientError(str(exc)) from exc

        payload = compact_optional(
            {
                'operation': 'complete',
                'eventId': event_id,
                'runItemId': args.run_item_id,
                'workerId': self.require_worker_id(),
                'status': args.status,
                'submissionStatus': args.submission_status,
                'actionChannel': getattr(args, 'action_channel', None),
                'contentSurface': getattr(args, 'content_surface', None),
                'contentSurfaceEvidence': getattr(args, 'content_surface_evidence', None),
                'recipientContactAlias': getattr(args, 'recipient_contact_alias', None),
                'contactSourceEvidence': getattr(args, 'contact_source_evidence', None),
                'mailboxPreSendCheck': getattr(args, 'mailbox_pre_send_check', None),
                'mailboxPreSendEvidence': getattr(args, 'mailbox_pre_send_evidence', None),
                'emailSendAttempts': getattr(args, 'email_send_attempts', None),
                'gmailSendReceipt': getattr(args, 'gmail_send_receipt', None),
                'retryDiagnostic': retry_diagnostic,
                'verificationStatus': args.verification_status,
                'lastError': args.last_error,
                'exactResult': args.exact_result,
                'evidenceReference': args.evidence_reference,
                'publicListingUrl': args.public_listing_url,
                'backendCheckedAt': args.backend_checked_at,
                'mailboxCheckedAt': args.mailbox_checked_at,
                'publicPageCheckedAt': args.public_page_checked_at,
                'followUpAt': args.follow_up_at,
                'followUpNote': args.follow_up_note,
            }
        )
        result = self.post(payload)
        if result.get('success') is True:
            try:
                mark_terminal_session(
                    args.run_item_id,
                    status=args.status,
                    submission_status=args.submission_status,
                )
            except (RuntimeCleanupError, OSError, ValueError) as exc:
                result = dict(result)
                result['localRuntimeWarning'] = (
                    f'terminal session cleanup registration failed: {exc}'
                )
        return result


def add_common_connection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        '--base-url',
        default=env('BACKLINK_APP_URL'),
        help='Shipmore base URL; defaults to BACKLINK_APP_URL',
    )
    parser.add_argument(
        '--api-key',
        default=env(SHIPMORE_API_KEY_ENV),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        '--worker-id',
        default=env('BACKLINK_WORKER_ID'),
        help='Stable worker alias; defaults to BACKLINK_WORKER_ID',
    )
    parser.add_argument(
        '--timeout',
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f'HTTP timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS})',
    )


def add_lease_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        '--lease-seconds',
        type=int,
        default=DEFAULT_LEASE_SECONDS,
        choices=range(30, 3601),
        metavar='30..3600',
        help=f'Lease duration in seconds (default: {DEFAULT_LEASE_SECONDS})',
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Shipmore backlink submission Queue API client'
    )
    add_common_connection_args(parser)
    subparsers = parser.add_subparsers(dest='command', required=True)

    claim = subparsers.add_parser('claim', help='Claim or reuse one Run Item lease')
    claim.add_argument('--run-id', required=True)
    claim.add_argument('--host-id', default=env('SHIPMORE_WORKER_INSTANCE_ID'))
    claim.add_argument('--provider', default=env('BACKLINK_BROWSER_PROVIDER'))
    claim.add_argument('--claim-phase', choices=CLAIM_PHASES)
    claim.add_argument(
        '--compact',
        action='store_true',
        help='Omit bulky productMarkdown/productTemplate blobs from claim output to save context',
    )
    claim.add_argument(
        '--lock-provider',
        action='store_true',
        help='Lock browser provider immediately after claim in the same process',
    )
    add_lease_arg(claim)

    defer = subparsers.add_parser(
        'defer',
        help='Defer a leased Run Item for async email wait or closing verification',
    )
    defer.add_argument('--run-item-id', required=True)
    defer.add_argument('--reason', required=True, choices=DEFER_REASONS)
    defer.add_argument('--phase', choices=SCHEDULE_PHASES)
    defer.add_argument('--not-before-at')
    defer.add_argument('--delay-seconds', type=int)
    defer.add_argument('--preferred-host-id', default=env('SHIPMORE_WORKER_INSTANCE_ID'))
    defer.add_argument('--preferred-provider', default=env('BACKLINK_BROWSER_PROVIDER'))
    defer.add_argument('--recovery-note')
    defer.add_argument('--submission-status', choices=DEFER_ALLOWED_SUBMISSION_STATUSES)

    prepare_final = subparsers.add_parser(
        'prepare-final-action',
        help='Request server-side atomic fencing before an irreversible final action',
    )
    prepare_final.add_argument('--run-item-id', required=True)
    prepare_final.add_argument(
        '--action-type', required=True, choices=sorted(FINAL_ACTION_TYPES)
    )
    prepare_final.add_argument('--idempotency-key')
    prepare_final.add_argument('--host-id', default=env('SHIPMORE_WORKER_INSTANCE_ID'))

    release_final = subparsers.add_parser(
        'release-client-blocked-final-action',
        help='Release server final-action fence only on proven zero-request client block',
    )
    release_final.add_argument('--run-item-id', required=True)
    release_final.add_argument(
        '--action-type', required=True, choices=sorted(FINAL_ACTION_TYPES)
    )
    release_final.add_argument('--matched-requests', type=int, required=True)
    release_final.add_argument('--url-changed', action='store_true')
    release_final.add_argument('--observer-failed', action='store_true')
    release_final.add_argument('--reason', required=True)
    release_final.add_argument('--interaction-attempts', type=int)

    heartbeat = subparsers.add_parser('heartbeat', help='Heartbeat one leased Run Item')
    heartbeat.add_argument('--run-item-id', required=True)
    heartbeat.add_argument('--host-id', default=env('SHIPMORE_WORKER_INSTANCE_ID'))
    heartbeat.add_argument('--provider', default=env('BACKLINK_BROWSER_PROVIDER'))
    add_lease_arg(heartbeat)

    add_outbound_link = subparsers.add_parser(
        'add-outbound-link',
        help='Register and verify a mandatory directory backlink',
    )
    add_outbound_link.add_argument('--run-item-id', required=True)
    add_outbound_link.add_argument('--product-url', required=True)
    add_outbound_link.add_argument('--directory-url', required=True)
    add_outbound_link.add_argument(
        '--linked-href',
        help=(
            'Optional exact outbound URL on the current directory hostname; '
            'defaults to --directory-url'
        ),
    )
    add_lease_arg(add_outbound_link)

    recover = subparsers.add_parser('recover', help='Recover expired Run Item leases')
    recover.add_argument('--run-id')

    complete = subparsers.add_parser('complete', help='Complete one leased Run Item')
    complete.add_argument('--run-item-id', required=True)
    complete.add_argument(
        '--event-id',
        help='Completion event ID (optional when --resolve-final-action reads it from journal)',
    )
    complete.add_argument(
        '--resolve-final-action',
        choices=sorted(FINAL_ACTION_TYPES),
        help='Auto-mark dispatched, resolve local final-action journal, and reuse its completionEventId',
    )
    complete.add_argument(
        '--final-outcome',
        choices=['confirmed', 'outcome_unknown', 'rejected'],
        default='confirmed',
        help='Outcome used with --resolve-final-action (default: confirmed)',
    )
    complete.add_argument(
        '--status',
        required=True,
        choices=['completed', 'blocked', 'failed', 'skipped'],
    )
    complete.add_argument(
        '--submission-status', required=True, choices=SUBMISSION_STATUSES
    )
    complete.add_argument('--action-channel', choices=ACTION_CHANNELS)
    complete.add_argument('--content-surface', choices=CONTENT_SURFACES)
    complete.add_argument('--content-surface-evidence')
    complete.add_argument('--recipient-contact-alias')
    complete.add_argument('--contact-source-evidence')
    complete.add_argument('--mailbox-pre-send-check')
    complete.add_argument('--mailbox-pre-send-evidence')
    complete.add_argument('--email-send-attempts', type=int, choices=[0, 1])
    complete.add_argument('--gmail-send-receipt')
    complete.add_argument(
        '--retry-diagnostic-json',
        help='JSON object describing one controlled retry diagnosis',
    )
    complete.add_argument(
        '--submission-evidence-json',
        help='Optional local JSON object from final-click/final-evaluate for pre-complete consistency validation',
    )
    complete.add_argument('--verification-status', choices=VERIFICATION_STATUSES)
    complete.add_argument('--last-error')
    complete.add_argument('--exact-result')
    complete.add_argument('--evidence-reference')
    complete.add_argument('--public-listing-url')
    complete.add_argument('--backend-checked-at')
    complete.add_argument('--mailbox-checked-at')
    complete.add_argument('--public-page-checked-at')
    complete.add_argument('--follow-up-at')
    complete.add_argument('--follow-up-note')

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        base_url = require(
            args.base_url,
            'Missing Shipmore base URL. Set BACKLINK_APP_URL or pass --base-url.',
        )
        api_key = require(
            resolve_shipmore_api_key(getattr(args, 'api_key', None)),
            f'Missing ShipMore API key. Set {SHIPMORE_API_KEY_ENV}.',
        )

        client = ShipmoreQueueClient(
            base_url=base_url,
            api_key=api_key,
            worker_id=args.worker_id,
            timeout=args.timeout,
        )

        if args.command == 'claim':
            result = client.claim(
                args.run_id,
                args.lease_seconds,
                host_id=args.host_id,
                provider=args.provider,
                claim_phase=args.claim_phase,
                compact=args.compact,
                lock_provider_flag=args.lock_provider,
            )
        elif args.command == 'defer':
            result = client.defer(
                args.run_item_id,
                args.reason,
                phase=args.phase,
                not_before_at=args.not_before_at,
                delay_seconds=args.delay_seconds,
                preferred_host_id=args.preferred_host_id,
                preferred_provider=args.preferred_provider,
                recovery_note=args.recovery_note,
                submission_status=args.submission_status,
            )
        elif args.command == 'prepare-final-action':
            result = client.prepare_final_action(
                args.run_item_id,
                args.action_type,
                idempotency_key=args.idempotency_key,
                host_id=args.host_id,
            )
        elif args.command == 'release-client-blocked-final-action':
            result = client.release_client_blocked_final_action(
                args.run_item_id,
                args.action_type,
                matched_requests=args.matched_requests,
                url_changed=args.url_changed,
                observer_failed=args.observer_failed,
                reason=args.reason,
                interaction_attempts=args.interaction_attempts,
            )
        elif args.command == 'heartbeat':
            result = client.heartbeat(
                args.run_item_id,
                args.lease_seconds,
                host_id=args.host_id,
                provider=args.provider,
            )
        elif args.command == 'add-outbound-link':
            result = client.add_outbound_link(
                args.run_item_id,
                args.product_url,
                args.directory_url,
                args.lease_seconds,
                linked_href=args.linked_href,
            )
        elif args.command == 'recover':
            result = client.recover(args.run_id)
        elif args.command == 'complete':
            result = client.complete(args)
        else:
            raise ShipmoreClientError(f'Unknown command: {args.command}')

        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    except ShipmoreClientError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

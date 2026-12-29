#!/usr/bin/env python3
"""Client and privacy validator for shared public directory experiences."""

from __future__ import annotations

import argparse
from datetime import date
import json
import os
import re
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from diagnostic_sanitizer import CREDENTIAL_TEXT_RE, EMAIL_RE, HTTP_URL_RE
from http_retry import TRANSIENT_TRANSPORT_ERRORS, urlopen_with_retry


DEFAULT_TIMEOUT_SECONDS = 30
SHIPMORE_API_KEY_ENV = "SHIPMORE_API_KEY"
EXPERIENCE_KINDS = frozenset({"entry", "field", "image", "free_tier", "verify_entry"})
MAX_NOTE_LENGTH = 180

_PHONE_RE = re.compile(r"(?:\+?\d[\d ()-]{7,}\d)")
_OPAQUE_SECRET_RE = re.compile(r"\b[A-Za-z0-9_-]{32,}\b")
_SENSITIVE_TERMS_RE = re.compile(
    r"(?i)\b(?:password|passwd|cookie|token|secret|otp|magic[-_]?link|x-api-key|authorization)\b|"
    r"密码|口令|凭据|令牌|会话|账号|账户|邮箱地址|收件人|手机号|回执编号|投稿编号"
)


class SiteExperienceError(RuntimeError):
    """Raised when a directory experience fails validation or hard API sync."""


def validate_experience_note(
    kind: str,
    note: str,
    *,
    verified_public: bool = True,
    observed_at: str | None = None,
) -> tuple[str, str, str]:
    """Validate and normalize one public directory experience before network IO."""
    if not verified_public:
        raise SiteExperienceError("experience must be verified_public=True")
    normalized_kind = (kind or "").strip()
    if normalized_kind not in EXPERIENCE_KINDS:
        raise SiteExperienceError(
            f"unsupported experience kind '{normalized_kind}'; expected one of {sorted(EXPERIENCE_KINDS)}"
        )
    cleaned_note = (note or "").strip()
    if not cleaned_note or len(cleaned_note) > MAX_NOTE_LENGTH:
        raise SiteExperienceError(
            f"experience note must be between 1 and {MAX_NOTE_LENGTH} characters"
        )
    if any(ch in cleaned_note for ch in ("\r", "\n", "|")):
        raise SiteExperienceError("experience note must be single-line without pipe characters")
    if (
        HTTP_URL_RE.search(cleaned_note)
        or EMAIL_RE.search(cleaned_note)
        or CREDENTIAL_TEXT_RE.search(cleaned_note)
        or _PHONE_RE.search(cleaned_note)
        or _SENSITIVE_TERMS_RE.search(cleaned_note)
        or _OPAQUE_SECRET_RE.search(cleaned_note)
    ):
        raise SiteExperienceError(
            "experience note contains private, credential, URL, or contact data"
        )

    resolved_date = (observed_at or date.today().isoformat()).strip()
    try:
        date.fromisoformat(resolved_date)
    except ValueError as exc:
        raise SiteExperienceError("observed_at must be ISO date YYYY-MM-DD") from exc
    return normalized_kind, cleaned_note, resolved_date


class SiteExperienceClient:
    """Posts verified public directory experiences to Shipmore."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        worker_id: str,
        *,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.worker_id = (worker_id or "").strip()
        self.timeout = timeout
        if not self.base_url:
            raise SiteExperienceError("base_url is required")
        if not self.api_key:
            raise SiteExperienceError(f"Missing ShipMore API key ({SHIPMORE_API_KEY_ENV})")
        if not self.worker_id:
            raise SiteExperienceError("worker_id is required")

    def endpoint_for(self, directory_id: str) -> str:
        cleaned = (directory_id or "").strip()
        if not cleaned or any(ch in cleaned for ch in ("/", "\\", "\0")):
            raise SiteExperienceError("invalid directory_id")
        return f"{self.base_url}/api/directories/{quote(cleaned, safe='')}/experiences"

    def record_experience(
        self,
        directory_id: str,
        *,
        run_item_id: str,
        kind: str,
        note: str,
        observed_at: str | None = None,
        verified_public: bool = True,
    ) -> dict[str, Any]:
        """Validate locally and POST a public experience to Shipmore."""
        run_item = (run_item_id or "").strip()
        if not run_item:
            raise SiteExperienceError("run_item_id is required")
        valid_kind, valid_note, valid_date = validate_experience_note(
            kind,
            note,
            verified_public=verified_public,
            observed_at=observed_at,
        )
        payload = {
            "runItemId": run_item,
            "workerId": self.worker_id,
            "kind": valid_kind,
            "note": valid_note,
            "observedAt": valid_date,
            "verifiedPublic": True,
        }
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = Request(
            self.endpoint_for(directory_id),
            data=body,
            method="POST",
            headers={
                "x-api-key": self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "shipmore-backlink-skill/1.0",
            },
        )
        try:
            _, raw = urlopen_with_retry(
                request,
                timeout=self.timeout,
                opener=urlopen,
            )
        except HTTPError as exc:
            raise SiteExperienceError(f"HTTP {exc.code}") from exc
        except TRANSIENT_TRANSPORT_ERRORS as exc:
            reason = getattr(exc, "reason", exc)
            raise SiteExperienceError(f"network error: {reason}") from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SiteExperienceError("invalid JSON response from Shipmore") from exc
        if not isinstance(parsed, dict):
            raise SiteExperienceError("unexpected JSON payload from Shipmore")
        return parsed


def sync_experience_soft(
    *,
    base_url: str | None,
    api_key: str | None,
    worker_id: str | None,
    directory_id: str,
    run_item_id: str,
    kind: str,
    note: str,
    observed_at: str | None = None,
    verified_public: bool = True,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Best-effort experience sync that never blocks Run Item completion on network/API errors."""
    # Always enforce local privacy/schema validation strictly first.
    valid_kind, valid_note, valid_date = validate_experience_note(
        kind,
        note,
        verified_public=verified_public,
        observed_at=observed_at,
    )
    if not (base_url or "").strip() or not (api_key or "").strip() or not (worker_id or "").strip():
        return {
            "synced": False,
            "note": "Directory experience sync skipped【missing API config】",
        }
    try:
        client = SiteExperienceClient(
            base_url=str(base_url),
            api_key=str(api_key),
            worker_id=str(worker_id),
            timeout=timeout,
        )
        response = client.record_experience(
            directory_id,
            run_item_id=run_item_id,
            kind=valid_kind,
            note=valid_note,
            observed_at=valid_date,
            verified_public=True,
        )
        return {
            "synced": bool(response.get("success", True)),
            "deduplicated": bool(response.get("deduplicated", False)),
            "skipped": bool(response.get("skipped", False)),
            "response": response,
        }
    except SiteExperienceError as exc:
        return {
            "synced": False,
            "note": f"Directory experience sync failed【{exc}】",
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Shipmore public directory experience client")
    parser.add_argument("--base-url", default=os.environ.get("BACKLINK_APP_URL"))
    parser.add_argument("--api-key", default=os.environ.get(SHIPMORE_API_KEY_ENV), help=argparse.SUPPRESS)
    parser.add_argument("--worker-id", default=os.environ.get("BACKLINK_WORKER_ID"))
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)

    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="Record one verified public directory experience")
    rec.add_argument("--directory-id", required=True)
    rec.add_argument("--run-item-id", required=True)
    rec.add_argument("--kind", required=True, choices=sorted(EXPERIENCE_KINDS))
    rec.add_argument("--note", required=True)
    rec.add_argument("--observed-at", help="ISO date YYYY-MM-DD; defaults to today")
    rec.add_argument("--strict", action="store_true", help="Exit non-zero on API/network failures")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.strict:
            client = SiteExperienceClient(
                base_url=args.base_url or "",
                api_key=args.api_key or "",
                worker_id=args.worker_id or "",
                timeout=args.timeout,
            )
            result = client.record_experience(
                args.directory_id,
                run_item_id=args.run_item_id,
                kind=args.kind,
                note=args.note,
                observed_at=args.observed_at,
            )
        else:
            result = sync_experience_soft(
                base_url=args.base_url,
                api_key=args.api_key,
                worker_id=args.worker_id,
                directory_id=args.directory_id,
                run_item_id=args.run_item_id,
                kind=args.kind,
                note=args.note,
                observed_at=args.observed_at,
                timeout=args.timeout,
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except SiteExperienceError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

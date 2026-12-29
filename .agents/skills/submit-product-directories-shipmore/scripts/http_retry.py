#!/usr/bin/env python3
"""Shared retry helper for transient SSL and transport errors on idempotent HTTP calls."""

from __future__ import annotations

import http.client
import ssl
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE_SECONDS = 0.5
MAX_BACKOFF_SECONDS = 5.0
RETRYABLE_HTTP_STATUSES = frozenset({429, 502, 503, 504})

TRANSIENT_TRANSPORT_ERRORS = (
    ssl.SSLError,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    TimeoutError,
    http.client.RemoteDisconnected,
    http.client.IncompleteRead,
    URLError,
)


def _retry_delay_seconds(
    attempt: int,
    backoff_base: float,
    retry_after_header: str | None = None,
) -> float:
    """Compute bounded exponential backoff, honoring numeric Retry-After when present."""
    if retry_after_header:
        try:
            parsed = float(retry_after_header.strip())
            if parsed > 0:
                return min(parsed, MAX_BACKOFF_SECONDS)
        except ValueError:
            pass
    return min(backoff_base * (2 ** attempt), MAX_BACKOFF_SECONDS)


def urlopen_with_retry(
    request: Request,
    *,
    timeout: int = 30,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_base: float = DEFAULT_BACKOFF_BASE_SECONDS,
    opener: Callable[..., Any] = urlopen,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[int, str]:
    """Execute one urllib request with bounded retries on transient SSL/network/5xx errors.

    Returns ``(status_code, body_text)`` on success. Re-raises non-retryable
    ``HTTPError`` immediately and re-raises the final error once retries are exhausted.
    """
    attempts = max(0, int(max_retries))
    for attempt in range(attempts + 1):
        try:
            with opener(request, timeout=timeout) as response:
                getcode = getattr(response, 'getcode', None)
                status_code = (
                    getattr(response, 'status', None)
                    or (getcode() if callable(getcode) else 200)
                    or 200
                )
                body = response.read().decode('utf-8')
                return int(status_code), body
        except HTTPError as exc:
            is_retryable = exc.code in RETRYABLE_HTTP_STATUSES
            if not is_retryable or attempt >= attempts:
                raise
            retry_after = exc.headers.get('Retry-After') if exc.headers else None
            sleep_fn(_retry_delay_seconds(attempt, backoff_base, retry_after))
        except TRANSIENT_TRANSPORT_ERRORS:
            if attempt >= attempts:
                raise
            sleep_fn(_retry_delay_seconds(attempt, backoff_base))

    raise RuntimeError('unreachable retry loop exit')

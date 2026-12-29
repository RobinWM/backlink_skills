#!/usr/bin/env python3
"""Unit tests for shared HTTP retry helper and compact claim output."""

from __future__ import annotations

import io
import json
import ssl
import sys
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import directory_admin_client  # noqa: E402
import http_retry  # noqa: E402
import shipmore_queue_client  # noqa: E402
import site_experience_client  # noqa: E402


class FakeResponse:
    def __init__(self, body: dict | str, status: int = 200) -> None:
        self.status = status
        self._raw = (
            body.encode('utf-8')
            if isinstance(body, str)
            else json.dumps(body).encode('utf-8')
        )

    def read(self) -> bytes:
        return self._raw

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def make_http_error(
    code: int,
    body: dict | str,
    headers: dict[str, str] | None = None,
) -> HTTPError:
    msg = Message()
    for key, value in (headers or {}).items():
        msg[key] = value
    raw = (
        body.encode('utf-8')
        if isinstance(body, str)
        else json.dumps(body).encode('utf-8')
    )
    return HTTPError(
        url='https://shipmore.example/api/test',
        code=code,
        msg=f'HTTP {code}',
        hdrs=msg,
        fp=io.BytesIO(raw),
    )


class HttpRetryTests(unittest.TestCase):
    def test_retries_transient_ssl_eof_and_succeeds(self) -> None:
        calls = 0
        sleeps: list[float] = []

        def opener(_req, timeout=30):
            nonlocal calls
            calls += 1
            if calls < 3:
                raise ssl.SSLEOFError(8, 'EOF occurred in violation of protocol')
            return FakeResponse({'success': True})

        req = Request('https://shipmore.example/api/queue', method='POST')
        status, body = http_retry.urlopen_with_retry(
            req,
            max_retries=3,
            backoff_base=0.25,
            opener=opener,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {'success': True})
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [0.25, 0.5])

    def test_retries_http_503_and_429_honoring_retry_after(self) -> None:
        calls = 0
        sleeps: list[float] = []

        def opener(_req, timeout=30):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise make_http_error(503, {'error': 'temporarily unavailable'})
            if calls == 2:
                raise make_http_error(
                    429,
                    {'error': 'rate limited'},
                    headers={'Retry-After': '1.5'},
                )
            return FakeResponse({'ok': True})

        req = Request('https://shipmore.example/api/queue', method='POST')
        status, body = http_retry.urlopen_with_retry(
            req,
            max_retries=3,
            backoff_base=0.5,
            opener=opener,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {'ok': True})
        self.assertEqual(sleeps, [0.5, 1.5])

    def test_does_not_retry_non_retryable_http_errors(self) -> None:
        for status_code in (400, 409):
            calls = 0
            sleeps: list[float] = []

            def opener(_req, timeout=30, code=status_code):
                nonlocal calls
                calls += 1
                raise make_http_error(code, {'error': 'client error'})

            req = Request('https://shipmore.example/api/queue', method='POST')
            with self.assertRaises(HTTPError) as ctx:
                http_retry.urlopen_with_retry(
                    req,
                    max_retries=3,
                    opener=opener,
                    sleep_fn=sleeps.append,
                )
            self.assertEqual(ctx.exception.code, status_code)
            self.assertEqual(calls, 1)
            self.assertEqual(sleeps, [])

    def test_raises_after_exhausting_retries(self) -> None:
        calls = 0
        sleeps: list[float] = []

        def opener(_req, timeout=30):
            nonlocal calls
            calls += 1
            raise ConnectionResetError('connection reset by peer')

        req = Request('https://shipmore.example/api/queue', method='POST')
        with self.assertRaises(ConnectionResetError):
            http_retry.urlopen_with_retry(
                req,
                max_retries=2,
                backoff_base=0.1,
                opener=opener,
                sleep_fn=sleeps.append,
            )
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [0.1, 0.2])


class ClientRetryIntegrationTests(unittest.TestCase):
    def test_queue_client_post_retries_transient_ssl_error(self) -> None:
        calls = 0

        def fake_urlopen(_req, timeout=30):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ssl.SSLEOFError(8, 'UNEXPECTED_EOF_WHILE_READING')
            return FakeResponse({'success': True, 'data': None})

        client = shipmore_queue_client.ShipmoreQueueClient(
            base_url='https://shipmore.example',
            api_key='test-key',
            worker_id='worker-1',
        )
        with (
            mock.patch.object(shipmore_queue_client, 'urlopen', side_effect=fake_urlopen),
            mock.patch.object(http_retry.time, 'sleep'),
        ):
            result = client.post({'operation': 'heartbeat'})

        self.assertEqual(result, {'success': True, 'data': None})
        self.assertEqual(calls, 2)

    def test_site_experience_client_retries_transient_ssl_error(self) -> None:
        calls = 0

        def fake_urlopen(_req, timeout=30):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ssl.SSLEOFError(8, 'UNEXPECTED_EOF_WHILE_READING')
            return FakeResponse({'success': True, 'deduplicated': False})

        client = site_experience_client.SiteExperienceClient(
            base_url='https://shipmore.example',
            api_key='test-key',
            worker_id='worker-1',
        )
        with (
            mock.patch.object(site_experience_client, 'urlopen', side_effect=fake_urlopen),
            mock.patch.object(http_retry.time, 'sleep'),
        ):
            result = client.record_experience(
                directory_id='dir-1',
                run_item_id='ri-1',
                kind='entry',
                note='Submit button opens modal form',
            )

        self.assertTrue(result['success'])
        self.assertEqual(calls, 2)

    def test_directory_admin_client_retries_transient_ssl_error(self) -> None:
        calls = 0

        def fake_urlopen(_req, timeout=30):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ssl.SSLEOFError(8, 'UNEXPECTED_EOF_WHILE_READING')
            return FakeResponse({'success': True, 'data': {'id': 'dir-1'}})

        client = directory_admin_client.DirectoryAdminClient(
            base_url='https://shipmore.example',
            api_key='test-key',
        )
        with (
            mock.patch.object(directory_admin_client, 'urlopen', side_effect=fake_urlopen),
            mock.patch.object(http_retry.time, 'sleep'),
        ):
            result = client._request(
                'PATCH',
                client.directories_url,
                {'id': 'dir-1', 'pricing': 'free'},
            )

        self.assertTrue(result['ok'])
        self.assertEqual(result['data']['data']['id'], 'dir-1')
        self.assertEqual(calls, 2)


class CompactClaimTests(unittest.TestCase):
    def test_claim_compact_omits_bulky_markdown_and_keeps_core_fields(self) -> None:
        raw_response = {
            'success': True,
            'reason': 'claimed',
            'data': {
                'id': 'ri-123',
                'directoryId': 'dir-1',
                'directoryName': 'Example Dir',
                'directoryUrl': 'https://example.com',
                'submitUrl': 'https://example.com/submit',
                'productName': 'Demo Product',
                'productUrl': 'https://demo.example',
                'productMarkdown': '# Huge markdown\n' + ('x' * 5000),
                'productTemplate': 'Long template text',
                'directoryExperiences': [
                    {'kind': 'entry', 'note': 'Direct form', 'observedAt': '2026-12-29'}
                ],
            },
        }
        client = shipmore_queue_client.ShipmoreQueueClient(
            base_url='https://shipmore.example',
            api_key='test-key',
            worker_id='worker-1',
        )
        with (
            mock.patch.object(client, 'post', return_value=raw_response),
            mock.patch.object(
                shipmore_queue_client, 'debug_ignore_history_enabled', return_value=False
            ),
        ):
            compact = client.claim('run-1', lease_seconds=900, compact=True)

        self.assertTrue(compact['compactView'])
        self.assertEqual(compact['omittedFields'], ['productMarkdown', 'productTemplate'])
        self.assertNotIn('productMarkdown', compact['data'])
        self.assertNotIn('productTemplate', compact['data'])
        self.assertEqual(compact['data']['id'], 'ri-123')
        self.assertEqual(compact['data']['submitUrl'], 'https://example.com/submit')
        self.assertEqual(compact['data']['productName'], 'Demo Product')
        self.assertEqual(len(compact['data']['directoryExperiences']), 1)

    def test_compact_view_leaves_empty_queue_response_untouched(self) -> None:
        empty = {'success': True, 'data': None, 'reason': 'queue_empty'}
        self.assertEqual(
            shipmore_queue_client.apply_compact_claim_view(empty),
            empty,
        )

    def test_cli_parser_accepts_compact_flag_on_claim(self) -> None:
        parser = shipmore_queue_client.build_parser()
        args = parser.parse_args(['claim', '--run-id', 'run-1', '--compact'])
        self.assertEqual(args.command, 'claim')
        self.assertTrue(args.compact)

        args_default = parser.parse_args(['claim', '--run-id', 'run-1'])
        self.assertFalse(args_default.compact)


if __name__ == '__main__':
    unittest.main()

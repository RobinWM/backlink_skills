#!/usr/bin/env python3
"""Unit tests for compound CLI steps (claim --lock-provider, final-finish, complete --resolve-final-action)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import browser_action_guard  # noqa: E402
import final_action_guard  # noqa: E402
import shipmore_queue_client  # noqa: E402


class CompoundCliStepsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                'SHIPMORE_BROWSER_PROVIDER_LOCK_DIR': str(
                    Path(self._tmpdir.name) / 'locks'
                ),
                'SHIPMORE_FINAL_ACTION_JOURNAL_DIR': str(
                    Path(self._tmpdir.name) / 'journals'
                ),
                'BACKLINK_BROWSER_PROVIDER': 'default',
                'BACKLINK_WORKER_ID': 'worker-test-01',
                'SHIPMORE_SERVER_FINAL_ACTION_FENCE': '0',
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_claim_with_lock_provider_locks_in_single_step(self) -> None:
        raw_response = {
            'success': True,
            'reason': 'claimed',
            'data': {
                'id': 'ri-lock-1',
                'directoryId': 'dir-1',
                'productMarkdown': 'huge markdown',
            },
        }
        client = shipmore_queue_client.ShipmoreQueueClient(
            base_url='https://shipmore.example',
            api_key='test-key',
            worker_id='worker-test-01',
        )
        with (
            mock.patch.object(client, 'post', return_value=raw_response),
            mock.patch.object(
                shipmore_queue_client, 'debug_ignore_history_enabled', return_value=False
            ),
        ):
            result = client.claim(
                'run-1',
                900,
                provider='default',
                compact=True,
                lock_provider_flag=True,
            )

        self.assertTrue(result['compactView'])
        self.assertEqual(result['providerLock']['provider'], 'default')
        self.assertEqual(result['providerLock']['runItemId'], 'ri-lock-1')
        self.assertTrue(browser_action_guard.provider_lock_path('ri-lock-1').exists())

    def test_final_finish_marks_dispatched_and_resolves_in_one_call(self) -> None:
        browser_action_guard.lock_provider('ri-finish-1', 'default')
        journal = final_action_guard.FinalActionJournal('ri-finish-1', 'submit')
        prepared = journal.prepare(
            worker_id='worker-test-01',
            session_id='shipmore-default-test',
        )
        journal.mark_attempting()

        resolved = browser_action_guard.final_finish(
            'ri-finish-1',
            'submit',
            outcome='confirmed',
        )
        self.assertEqual(resolved['state'], 'confirmed')
        self.assertEqual(resolved['completionEventId'], prepared['completionEventId'])

    def test_complete_with_resolve_final_action_auto_fills_event_id_and_resolves(
        self,
    ) -> None:
        browser_action_guard.lock_provider('ri-comp-1', 'default')
        journal = final_action_guard.FinalActionJournal('ri-comp-1', 'submit')
        prepared = journal.prepare(
            worker_id='worker-test-01',
            session_id='shipmore-default-test',
        )
        journal.mark_attempting()

        parser = shipmore_queue_client.build_parser()
        args = parser.parse_args(
            [
                'complete',
                '--run-item-id',
                'ri-comp-1',
                '--resolve-final-action',
                'submit',
                '--final-outcome',
                'confirmed',
                '--status',
                'completed',
                '--submission-status',
                'awaiting_approval',
                '--action-channel',
                'web_form',
                '--exact-result',
                'Submitted successfully',
            ]
        )

        client = shipmore_queue_client.ShipmoreQueueClient(
            base_url='https://shipmore.example',
            api_key='test-key',
            worker_id='worker-test-01',
        )
        captured: list[dict] = []

        def fake_post(payload, url=None):
            captured.append(payload)
            return {'success': True, 'data': {'id': 'ri-comp-1'}}

        with mock.patch.object(client, 'post', side_effect=fake_post):
            client.complete(args)

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]['eventId'], prepared['completionEventId'])
        self.assertEqual(journal.read()['state'], 'confirmed')

    def test_complete_still_requires_event_id_without_resolve_final_action(
        self,
    ) -> None:
        parser = shipmore_queue_client.build_parser()
        args = parser.parse_args(
            [
                'complete',
                '--run-item-id',
                'ri-no-event',
                '--status',
                'completed',
                '--submission-status',
                'ineligible',
                '--exact-result',
                'Not eligible',
            ]
        )
        client = shipmore_queue_client.ShipmoreQueueClient(
            base_url='https://shipmore.example',
            api_key='test-key',
            worker_id='worker-test-01',
        )
        with self.assertRaises(shipmore_queue_client.ShipmoreClientError):
            client.complete(args)


if __name__ == '__main__':
    unittest.main()

#!/usr/bin/env python3
"""Unit tests for observed submitUrl Admin sync."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import directory_admin_client  # noqa: E402


class SubmitUrlSyncTests(unittest.TestCase):
    def test_is_same_directory_domain_rules(self) -> None:
        self.assertTrue(
            directory_admin_client.is_same_directory_domain(
                'aicoming.net',
                'https://aicoming.net/settings/tools/new',
            )
        )
        self.assertTrue(
            directory_admin_client.is_same_directory_domain(
                'https://www.hifriendbot.com',
                'https://hifriendbot.com/ai-list/submit/',
            )
        )
        self.assertTrue(
            directory_admin_client.is_same_directory_domain(
                'https://example.com',
                'https://app.example.com/submit',
            )
        )
        self.assertFalse(
            directory_admin_client.is_same_directory_domain(
                'https://aicoming.net',
                'https://evil-aicoming.net/submit',
            )
        )

    def test_skips_when_normalized_submit_url_matches(self) -> None:
        client = mock.Mock()
        result = directory_admin_client.sync_submit_url_if_changed(
            client,
            directory_id='dir-1',
            directory_url='https://aicoming.net',
            claim_submit_url='https://www.aicoming.net/settings/tools/new/',
            observed_submit_url='https://aicoming.net/settings/tools/new',
        )
        self.assertFalse(result['changed'])
        self.assertFalse(result['synced'])
        self.assertTrue(result['ok'])
        client.update_directory.assert_not_called()

    def test_rejects_cross_domain_without_calling_api(self) -> None:
        client = mock.Mock()
        result = directory_admin_client.sync_submit_url_if_changed(
            client,
            directory_id='dir-1',
            directory_url='https://aicoming.net',
            claim_submit_url='https://aicoming.net/old',
            observed_submit_url='https://other-site.com/submit',
        )
        self.assertTrue(result['rejectedDomainMismatch'])
        self.assertFalse(result['ok'])
        client.update_directory.assert_not_called()

    def test_patches_when_same_domain_submit_url_changed(self) -> None:
        client = mock.Mock()
        client.update_directory.return_value = {
            'ok': True,
            'statusCode': 200,
            'note': 'Admin 提交入口同步成功',
        }
        result = directory_admin_client.sync_submit_url_if_changed(
            client,
            directory_id='dir-1',
            directory_url='https://aicoming.net',
            claim_submit_url='https://aicoming.net/my-tools/add',
            observed_submit_url='https://aicoming.net/settings/tools/new',
        )
        self.assertTrue(result['changed'])
        self.assertTrue(result['synced'])
        self.assertTrue(result['ok'])
        client.update_directory.assert_called_once_with(
            'dir-1',
            submit_url='https://aicoming.net/settings/tools/new',
        )

    def test_cli_parser_supports_sync_observed_submit_url(self) -> None:
        parser = directory_admin_client.build_parser()
        args = parser.parse_args(
            [
                'sync-observed-submit-url',
                '--directory-id',
                'dir-1',
                '--directory-url',
                'https://aicoming.net',
                '--claim-submit-url',
                'https://aicoming.net/old',
                '--observed-submit-url',
                'https://aicoming.net/settings/tools/new',
            ]
        )
        self.assertEqual(args.command, 'sync-observed-submit-url')
        self.assertEqual(args.directory_id, 'dir-1')
        self.assertEqual(args.observed_submit_url, 'https://aicoming.net/settings/tools/new')


if __name__ == '__main__':
    unittest.main()

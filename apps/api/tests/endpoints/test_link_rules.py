"""Tests for the Project Doctor link definition URL rule check."""

import typing
import unittest
from unittest import mock

from imbi.api import link_policy
from imbi.api.endpoints import _link_rules

_MODULE = 'imbi.api.endpoints._link_rules'

GRAFANA = link_policy.LinkPolicy(
    allow_query_parameters=False,
    allow_authorization=False,
    require_https=True,
)


class LinkRulesTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = mock.AsyncMock()
        self.links: dict[str, str] = {}
        self.policies: dict[str, link_policy.LinkPolicy] = {
            'grafana': GRAFANA,
            'docs': link_policy.LinkPolicy(),
        }
        self.lookup = self._start(
            mock.patch(
                f'{_MODULE}.read_project_links',
                side_effect=lambda *_: dict(self.links),
            )
        )
        self._start(
            mock.patch(
                f'{_MODULE}.link_policy.load_policies',
                side_effect=lambda *_: dict(self.policies),
            )
        )
        self.update = self._start(
            mock.patch(f'{_MODULE}.update_project_link', return_value=True)
        )

    def _start(self, patcher: typing.Any) -> mock.MagicMock:
        m = patcher.start()
        self.addCleanup(patcher.stop)
        return m

    # -- check ---------------------------------------------------------

    async def test_check_passes_when_links_follow_rules(self) -> None:
        self.links = {
            'grafana': 'https://g.example.com/d/a',
            'docs': 'http://u@docs.example.com/?a=1',
            'unknown': 'ftp://x.example.com/',
        }
        [item] = await _link_rules.check_link_rules(self.db, 'eng', 'p1')
        self.assertEqual('pass', item.status)
        self.assertEqual('link-rules:ok', item.slug)

    async def test_check_warns_when_links_cannot_be_read(self) -> None:
        self.lookup.side_effect = ValueError('unreadable')
        [item] = await _link_rules.check_link_rules(self.db, 'eng', 'p1')
        self.assertEqual('warn', item.status)
        self.assertEqual('link-rules:unreadable', item.slug)

    async def test_check_reports_unparsable_link(self) -> None:
        self.links = {
            'grafana': 'http://[::1/x?x=1',
            'docs': 'http://docs.example.com/',
        }
        [item] = await _link_rules.check_link_rules(self.db, 'eng', 'p1')
        self.assertEqual('warn', item.status)
        self.assertEqual('link-rules:grafana', item.slug)
        self.assertIsNone(item.remediation)

    async def test_check_offers_fix_for_fixable_link(self) -> None:
        self.links = {'grafana': 'http://u:p@g.example.com/d/a?var-env=t'}
        [item] = await _link_rules.check_link_rules(self.db, 'eng', 'p1')
        self.assertEqual('warn', item.status)
        self.assertEqual('link-rules:grafana', item.slug)
        self.assertIn('query parameters', item.description)
        self.assertNotIn('u:p@', item.description)
        assert item.remediation is not None
        self.assertEqual('normalize-link:grafana', item.remediation.id)
        self.assertTrue(item.remediation.destructive)
        self.assertFalse(item.remediation.sweepable)
        self.assertNotIn('example.com', item.remediation.confirm or '')

    async def test_check_offers_no_fix_for_unfixable_link(self) -> None:
        self.links = {'grafana': 'ftp://g.example.com/d/a'}
        [item] = await _link_rules.check_link_rules(self.db, 'eng', 'p1')
        self.assertEqual('warn', item.status)
        self.assertIsNone(item.remediation)
        self.assertIn('Edit the project link', item.description)

    # -- remediate -----------------------------------------------------

    async def test_remediate_rewrites_link(self) -> None:
        self.links = {'grafana': 'https://g.example.com/d/a?var-env=t'}
        result = await _link_rules.remediate_link_rules(
            self.db, 'eng', 'p1', 'normalize-link:grafana'
        )
        self.assertEqual('fixed', result.status)
        self.update.assert_awaited_once_with(
            self.db,
            'p1',
            'grafana',
            'https://g.example.com/d/a',
            expected='https://g.example.com/d/a?var-env=t',
        )

    async def test_remediate_is_noop_when_link_follows_rules(self) -> None:
        self.links = {'grafana': 'https://g.example.com/d/a'}
        result = await _link_rules.remediate_link_rules(
            self.db, 'eng', 'p1', 'normalize-link:grafana'
        )
        self.assertEqual('noop', result.status)
        self.update.assert_not_awaited()

    async def test_remediate_is_noop_when_link_is_gone(self) -> None:
        result = await _link_rules.remediate_link_rules(
            self.db, 'eng', 'p1', 'normalize-link:grafana'
        )
        self.assertEqual('noop', result.status)
        self.update.assert_not_awaited()

    async def test_remediate_is_noop_when_definition_is_gone(self) -> None:
        self.links = {'grafana': 'http://g.example.com/d/a'}
        self.policies = {}
        result = await _link_rules.remediate_link_rules(
            self.db, 'eng', 'p1', 'normalize-link:grafana'
        )
        self.assertEqual('noop', result.status)
        self.update.assert_not_awaited()

    async def test_remediate_fails_for_unfixable_link(self) -> None:
        self.links = {'grafana': 'ftp://g.example.com/d/a'}
        result = await _link_rules.remediate_link_rules(
            self.db, 'eng', 'p1', 'normalize-link:grafana'
        )
        self.assertEqual('failed', result.status)
        self.update.assert_not_awaited()

    async def test_remediate_fails_when_links_change(self) -> None:
        self.links = {'grafana': 'https://g.example.com/d/a?var-env=t'}
        self.update.side_effect = _link_rules.ProjectLinksChangedError()
        result = await _link_rules.remediate_link_rules(
            self.db, 'eng', 'p1', 'normalize-link:grafana'
        )
        self.assertEqual('failed', result.status)

    async def test_remediate_fails_when_links_cannot_be_read(self) -> None:
        self.lookup.side_effect = RuntimeError('graph down')
        result = await _link_rules.remediate_link_rules(
            self.db, 'eng', 'p1', 'normalize-link:grafana'
        )
        self.assertEqual('failed', result.status)
        self.update.assert_not_awaited()

    async def test_remediate_fails_for_unparsable_link(self) -> None:
        self.links = {'grafana': 'http://[::1/x?x=1'}
        result = await _link_rules.remediate_link_rules(
            self.db, 'eng', 'p1', 'normalize-link:grafana'
        )
        self.assertEqual('failed', result.status)
        self.update.assert_not_awaited()

    async def test_remediate_rejects_unknown_id(self) -> None:
        result = await _link_rules.remediate_link_rules(
            self.db, 'eng', 'p1', 'set-default:grafana'
        )
        self.assertEqual('failed', result.status)
        self.lookup.assert_not_awaited()

"""Tests for the link definition URL rules."""

import dataclasses
import unittest
from unittest import mock

import fastapi
import pydantic

from imbi.api import link_policy

STRICT = link_policy.LinkPolicy(
    allow_query_parameters=False,
    allow_authorization=False,
    require_https=True,
)
LENIENT = link_policy.LinkPolicy(
    allow_query_parameters=True,
    allow_authorization=True,
    require_https=False,
)


class FromNodeTestCase(unittest.TestCase):
    def test_missing_flags_are_unrestricted(self) -> None:
        self.assertEqual(
            link_policy.LinkPolicy.from_node({'slug': 'x'}),
            link_policy.LinkPolicy(True, True, False),
        )
        self.assertEqual(link_policy.STORED_DEFAULT, LENIENT)

    def test_new_definition_defaults(self) -> None:
        self.assertEqual(
            link_policy.NEW_DEFINITION,
            link_policy.LinkPolicy(True, False, True),
        )

    def test_false_flags_are_read(self) -> None:
        node = {
            'allow_query_parameters': False,
            'allow_authorization': False,
            'require_https': False,
        }
        self.assertEqual(
            link_policy.LinkPolicy.from_node(node),
            link_policy.LinkPolicy(False, False, False),
        )


class TightensTestCase(unittest.TestCase):
    def test_each_rule_tightens(self) -> None:
        for change in (
            {'allow_query_parameters': False},
            {'allow_authorization': False},
            {'require_https': True},
        ):
            with self.subTest(change=change):
                tighter = dataclasses.replace(LENIENT, **change)
                self.assertTrue(tighter.tightens(LENIENT))
                self.assertFalse(LENIENT.tightens(tighter))

    def test_same_policy_does_not_tighten(self) -> None:
        self.assertFalse(STRICT.tightens(STRICT))
        self.assertFalse(LENIENT.tightens(LENIENT))


class ViolationsTestCase(unittest.TestCase):
    def test_clean_url(self) -> None:
        self.assertEqual(
            link_policy.violations('https://example.com/a', STRICT), []
        )

    def test_each_rule(self) -> None:
        self.assertEqual(
            link_policy.violations('http://u:p@example.com/a?b=1', STRICT),
            [
                'must use https',
                'must not include an authorization segment',
                'must not include query parameters',
            ],
        )

    def test_lenient_allows_everything(self) -> None:
        self.assertEqual(
            link_policy.violations('http://u:p@example.com/a?b=1', LENIENT),
            [],
        )


class NormalizeTestCase(unittest.TestCase):
    def test_strict(self) -> None:
        self.assertEqual(
            link_policy.normalize(
                'http://u:p@example.com:8443/a#frag?x', STRICT
            ),
            'https://example.com:8443/a#frag?x',
        )

    def test_strips_query(self) -> None:
        self.assertEqual(
            link_policy.normalize(
                'https://grafana.example.com/d/abc?var-env=testing', STRICT
            ),
            'https://grafana.example.com/d/abc',
        )

    def test_lenient_is_unchanged(self) -> None:
        url = 'http://u@example.com/a?b=1'
        self.assertEqual(link_policy.normalize(url, LENIENT), url)

    def test_other_scheme_is_unchanged(self) -> None:
        url = 'ssh://git@example.com/repo.git'
        self.assertEqual(
            link_policy.normalize(
                url, link_policy.LinkPolicy(require_https=True)
            ),
            url,
        )


class ValidateLinksTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = mock.AsyncMock()
        self.db.execute.return_value = [
            {
                'ld': {
                    'slug': 'grafana',
                    'allow_query_parameters': False,
                    'allow_authorization': False,
                    'require_https': True,
                }
            },
            {'ld': {'slug': 'github'}},
        ]
        patcher = mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_rejects_new_violating_link(self) -> None:
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await link_policy.validate_links(
                self.db,
                'eng',
                {'grafana': 'https://g.example.com/d/a?var-env=testing'},
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn('grafana', str(ctx.exception.detail))
        self.assertIn('query parameters', str(ctx.exception.detail))

    async def test_accepts_compliant_link(self) -> None:
        await link_policy.validate_links(
            self.db,
            'eng',
            {
                'grafana': 'https://g.example.com/d/a',
                'github': 'https://u@github.example.com/x?y=1',
            },
        )

    async def test_ignores_unchanged_link(self) -> None:
        url = 'http://g.example.com/d/a?var-env=testing'
        await link_policy.validate_links(
            self.db, 'eng', {'grafana': url}, {'grafana': url}
        )
        self.db.execute.assert_not_awaited()

    async def test_ignores_link_unchanged_after_parsing(self) -> None:
        """A stored link that ``AnyUrl`` rewrites is still unchanged."""
        await link_policy.validate_links(
            self.db,
            'eng',
            {'grafana': pydantic.AnyUrl('http://g.example.com')},
            {'grafana': 'http://g.example.com'},
        )
        self.db.execute.assert_not_awaited()

    async def test_ignores_unknown_definition(self) -> None:
        await link_policy.validate_links(
            self.db, 'eng', {'other': 'http://x.example.com/?a=1'}
        )

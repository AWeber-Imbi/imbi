"""Tests for the catalog access checks in the prompt resolver."""

import unittest
from unittest import mock

from imbi.common.prompts import resolve


class MayUseModelIdTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_grant_lookup_uses_the_row_organization(self) -> None:
        db = mock.AsyncMock()
        db.execute.side_effect = [
            [{'slug': 'chat', 'access_scope': 'restricted', 'org_id': 'a'}],
            [],
        ]
        with mock.patch.object(
            resolve.graph, 'parse_agtype', side_effect=lambda v: v
        ):
            allowed = await resolve.member_may_use_model_id(
                db, 'X', 'ada@example.com', org_ids=['a', 'b']
            )
        self.assertFalse(allowed)
        self.assertEqual(
            db.execute.await_args_list[1].args[1]['org_ids'], ['a']
        )


def _prompt(pid: str, org_id: str | None, slug: str = 'system') -> dict:
    return {
        'id': pid,
        'namespace': 'imbi-assistant',
        'slug': slug,
        'name': slug,
        'org_id': org_id,
        'created_at': '2026-11-30T00:00:00Z',
        'updated_at': '2026-11-30T00:00:00Z',
    }


class OrgSelectionTestCase(unittest.IsolatedAsyncioTestCase):
    """ADR 0035: the organization's override, else the default."""

    ROWS = (
        _prompt('default', None),
        _prompt('acme', 'org-acme'),
        _prompt('beta', 'org-beta'),
        _prompt('other-default', None, slug='other'),
    )

    def _db(self, *rows: dict) -> mock.AsyncMock:
        db = mock.AsyncMock()
        db.execute.return_value = [{'p': r, 'latest': 2} for r in rows]
        return db

    def test_for_org(self) -> None:
        prompts = [resolve.parse_prompt(r) for r in self.ROWS]
        for org_id, expected in (
            ('org-acme', ['acme', 'other-default']),
            ('org-gamma', ['default', 'other-default']),
            (None, ['default', 'other-default']),
        ):
            with self.subTest(org_id=org_id):
                self.assertEqual(
                    [p.id for p in resolve.for_org(prompts, org_id)],
                    expected,
                )

    async def test_fetch_prompt(self) -> None:
        with mock.patch.object(
            resolve.graph, 'parse_agtype', side_effect=lambda v: v
        ):
            for org_id, rows, expected in (
                ('org-acme', self.ROWS[:3], 'acme'),
                ('org-gamma', self.ROWS[:3], 'default'),
                (None, self.ROWS[:3], 'default'),
            ):
                with self.subTest(org_id=org_id):
                    prompt, latest = await resolve.fetch_prompt(
                        self._db(*rows),
                        'imbi-assistant',
                        'system',
                        org_id=org_id,
                    )
                    self.assertEqual((prompt.id, latest), (expected, 2))
            # Another organization's prompt is never used.
            with self.assertRaises(resolve.PromptNotFound):
                await resolve.fetch_prompt(
                    self._db(self.ROWS[2]),
                    'imbi-assistant',
                    'system',
                    org_id='org-acme',
                )

    async def test_fetch_by_name(self) -> None:
        with mock.patch.object(
            resolve.graph, 'parse_agtype', side_effect=lambda v: v
        ):
            prompt, _ = await resolve.fetch_by_name(
                self._db(*self.ROWS[1:3], self.ROWS[0]),
                'imbi-assistant',
                'system',
            )
            self.assertEqual(prompt.id, 'default')
            # An organization's prompt is never read by name.
            with self.assertRaises(resolve.PromptNotFound):
                await resolve.fetch_by_name(
                    self._db(self.ROWS[1]), 'imbi-assistant', 'system'
                )
            with self.assertRaises(resolve.PromptNotFound):
                await resolve.fetch_by_name(
                    self._db(*self.ROWS[1:3]), 'imbi-assistant', 'system'
                )

"""Tests for the prompt organization backfill rules."""

import typing
import unittest
from unittest import mock

from imbi.api import prompt_orgs

ORGS = [{'id': 'org-1', 'slug': 'acme'}, {'id': 'org-2', 'slug': 'beta'}]


def graph(
    candidates: list[tuple[str, str]],
    agent_refs: tuple[tuple[str, str], ...] = (),
) -> mock.AsyncMock:
    db = mock.AsyncMock()

    async def execute(
        query: str, params: dict[str, typing.Any], columns: object
    ) -> list:
        if query is prompt_orgs._CANDIDATES:
            return [
                {'id': f'{ns}/{slug}', 'namespace': ns, 'slug': slug}
                for ns, slug in candidates
            ]
        if query is prompt_orgs._ORGS:
            return ORGS
        if query is prompt_orgs._AGENT_REFS:
            return [{'ref': ref, 'org': org} for ref, org in agent_refs]
        return [{'id': params['prompt']}]

    db.execute.side_effect = execute
    return db


def links(db: mock.AsyncMock) -> list[object]:
    return [
        c.args[1]
        for c in db.execute.await_args_list
        if c.args[0] is prompt_orgs._LINK
    ]


@mock.patch('imbi.common.graph.parse_agtype', side_effect=lambda x: x)
class BackfillTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_slug_prefix_names_the_organization(self, _: object) -> None:
        db = graph([('agents', 'acme.triage'), ('workflows', 'beta.wf.n1')])
        self.assertEqual(await prompt_orgs.backfill(db), 2)
        self.assertEqual(
            links(db),
            [
                {'prompt': 'agents/acme.triage', 'org': 'org-1'},
                {'prompt': 'workflows/beta.wf.n1', 'org': 'org-2'},
            ],
        )

    async def test_unprefixed_agent_prompt_uses_its_agents(
        self, _: object
    ) -> None:
        db = graph(
            [('agents', 'triage')],
            (('agents/triage@stable', 'org-2'), ('agents/triage@3', 'org-2')),
        )
        self.assertEqual(await prompt_orgs.backfill(db), 1)
        self.assertEqual(
            links(db), [{'prompt': 'agents/triage', 'org': 'org-2'}]
        )

    async def test_unplaced_prompts_are_logged(self, _: object) -> None:
        db = graph(
            [('agents', 'gone.triage'), ('agents', 'shared')],
            (('agents/shared', 'org-1'), ('agents/shared@stable', 'org-2')),
        )
        with self.assertLogs('imbi.api.prompt_orgs', 'WARNING') as logs:
            self.assertEqual(await prompt_orgs.backfill(db), 0)
        self.assertEqual(links(db), [])
        self.assertEqual(len(logs.records), 2)

    async def test_nothing_to_link(self, _: object) -> None:
        db = graph([])
        self.assertEqual(await prompt_orgs.backfill(db), 0)
        self.assertEqual(db.execute.await_count, 1)

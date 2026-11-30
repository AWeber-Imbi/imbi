"""Tests for the prompt organization backfill rules."""

import json
import typing
import unittest
from unittest import mock

from imbi.api import prompt_orgs
from imbi.api.endpoints import prompts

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
        # No organization has the prefix; no agent uses the other one.
        db = graph([('agents', 'gone.triage'), ('agents', 'unused')])
        with self.assertLogs('imbi.api.prompt_orgs', 'WARNING') as logs:
            self.assertEqual(await prompt_orgs.backfill(db), 0)
        self.assertEqual(links(db), [])
        self.assertEqual(len(logs.records), 2)

    async def test_nothing_to_link(self, _: object) -> None:
        db = graph([])
        self.assertEqual(await prompt_orgs.backfill(db), 0)
        self.assertEqual(db.execute.await_count, 1)


class SharedGraph:
    """An in-memory graph for the queries of the copy of a shared
    agent prompt."""

    def __init__(self) -> None:
        self.prompts: dict[str, dict[str, typing.Any]] = {
            'p-1': {
                'id': 'p-1',
                'namespace': 'agents',
                'slug': 'shared',
                'name': 'Shared',
                'kind': 'generative',
                'labels': json.dumps([{'name': 'stable', 'version': 2}]),
                'default_label': 'stable',
            }
        }
        self.versions: list[dict[str, typing.Any]] = [
            {'id': f'v-{n}', 'prompt_id': 'p-1', 'n': n, 'system': f's{n}'}
            for n in (1, 2)
        ]
        # (agent id, org id, prompt_ref)
        self.agents = {
            'a-1': ['org-1', 'agents/shared@stable'],
            'a-2': ['org-2', 'agents/shared@2'],
            'a-3': ['org-2', 'agents/other'],
        }
        # (agent id, n) -> snapshot
        self.snapshots = {
            ('a-1', 1): {'prompt_ref': 'agents/shared@1'},
            ('a-2', 1): {'prompt_ref': 'agents/shared'},
            ('a-3', 1): {'prompt_ref': None},
        }
        self.db = mock.AsyncMock()
        self.db.execute.side_effect = self.execute
        self.db.locked.side_effect = self.locked

    async def locked(self, _key: str, work: typing.Any) -> typing.Any:
        return await work(self.execute)

    async def execute(
        self, query: str, params: dict[str, typing.Any], columns: object
    ) -> list[dict[str, typing.Any]]:
        orgs = {o['id']: o['slug'] for o in ORGS}
        if query is prompt_orgs._CANDIDATES:
            return [
                {'id': p['id'], 'namespace': p['namespace'], 'slug': p['slug']}
                for p in self.prompts.values()
                if p.get('org_id') is None
            ]
        if query is prompt_orgs._ORGS:
            return ORGS
        if query is prompt_orgs._AGENT_REFS:
            return [{'ref': r, 'org': o} for o, r in self.agents.values()]
        if query is prompt_orgs._ORG_SLUG:
            return [{'slug': orgs[params['org_id']]}]
        if query is prompts._PROMPT_QUERY:
            return [
                {'p': dict(p), 'latest': None}
                for p in self.prompts.values()
                if (p['namespace'], p['slug'])
                == (params['namespace'], params['slug'])
            ]
        if query is prompt_orgs._PROMPT:
            return [{'p': dict(self.prompts[params['id']])}]
        if query is prompts._VERSIONS_QUERY:
            return [
                {'v': dict(v)}
                for v in self.versions
                if v['prompt_id'] == params['prompt_id']
            ]
        if 'CREATE (p:Prompt' in query:
            self.prompts[params['id']] = dict(params)
            return []
        if 'CREATE (v:PromptVersion' in query:
            self.versions.append(dict(params))
            return []
        if query is prompts._AGENT_REFS_QUERY:
            return [
                {'id': a, 'ref': r}
                for a, (o, r) in self.agents.items()
                if o == params['org_id']
            ]
        if query is prompts._SET_AGENT_REF_QUERY:
            self.agents[params['id']][1] = params['ref']
            return []
        if query is prompts._AGENT_VERSIONS_QUERY:
            return [
                {'agent_id': a, 'n': n, 'snapshot': json.dumps(s)}
                for (a, n), s in self.snapshots.items()
                if self.agents[a][0] == params['org_id']
            ]
        if query is prompts._SET_AGENT_SNAPSHOT_QUERY:
            key = (params['agent_id'], params['n'])
            self.snapshots[key] = json.loads(params['snapshot'])
            return []
        raise AssertionError(f'Unexpected query: {query}')


@mock.patch('imbi.common.graph.parse_agtype', side_effect=lambda x: x)
class SharedPromptTestCase(unittest.IsolatedAsyncioTestCase):
    """Agents of two organizations use one unprefixed prompt."""

    def copy(self, fake: SharedGraph, slug: str) -> dict[str, typing.Any]:
        (found,) = [p for p in fake.prompts.values() if p['slug'] == slug]
        return found

    async def test_each_org_gets_a_copy(self, _: object) -> None:
        fake = SharedGraph()
        original = dict(fake.prompts['p-1'])
        with self.assertLogs('imbi.api.prompt_orgs', 'WARNING') as logs:
            self.assertEqual(await prompt_orgs.backfill(fake.db), 2)
        self.assertIn('agents/shared', logs.output[0])
        self.assertEqual(fake.prompts['p-1'], original)
        for org_id, org_slug in (('org-1', 'acme'), ('org-2', 'beta')):
            with self.subTest(org=org_slug):
                copy = self.copy(fake, f'{org_slug}.shared')
                self.assertNotEqual(copy['id'], 'p-1')
                self.assertEqual(copy['org_id'], org_id)
                self.assertEqual(
                    {k: v for k, v in copy.items() if k not in _CHANGED},
                    {k: v for k, v in original.items() if k not in _CHANGED},
                )
                versions = [
                    v for v in fake.versions if v['prompt_id'] == copy['id']
                ]
                self.assertEqual(
                    [(v['n'], v['system']) for v in versions],
                    [(1, 's1'), (2, 's2')],
                )
                self.assertFalse({'v-1', 'v-2'} & {v['id'] for v in versions})
        locks = [c.args[0] for c in fake.db.locked.call_args_list]
        self.assertEqual(
            locks, ['organization-delete:org-1', 'organization-delete:org-2']
        )
        self.assertEqual(
            fake.agents,
            {
                'a-1': ['org-1', 'agents/acme.shared@stable'],
                'a-2': ['org-2', 'agents/beta.shared@2'],
                'a-3': ['org-2', 'agents/other'],
            },
        )
        self.assertEqual(
            fake.snapshots,
            {
                ('a-1', 1): {'prompt_ref': 'agents/acme.shared@1'},
                ('a-2', 1): {'prompt_ref': 'agents/beta.shared'},
                ('a-3', 1): {'prompt_ref': None},
            },
        )

    async def test_second_run_makes_nothing_new(self, _: object) -> None:
        fake = SharedGraph()
        await prompt_orgs.backfill(fake.db)
        state = (dict(fake.prompts), list(fake.versions), dict(fake.agents))
        with self.assertLogs('imbi.api.prompt_orgs', 'WARNING'):
            self.assertEqual(await prompt_orgs.backfill(fake.db), 0)
        self.assertEqual((fake.prompts, fake.versions, fake.agents), state)

    async def test_existing_copy_is_used(self, _: object) -> None:
        fake = SharedGraph()
        fake.prompts['p-2'] = {
            **fake.prompts['p-1'],
            'id': 'p-2',
            'slug': 'acme.shared',
            'org_id': 'org-1',
        }
        self.assertEqual(await prompt_orgs.backfill(fake.db), 1)
        self.assertEqual(self.copy(fake, 'acme.shared')['id'], 'p-2')
        self.assertEqual(fake.agents['a-1'][1], 'agents/acme.shared@stable')


#: The properties that a copy does not take from the original.
_CHANGED = frozenset({'id', 'slug', 'org_id'})

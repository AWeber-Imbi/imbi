"""The prefixes of ticket ids (ADR 0041), against the live Postgres that
``root:services`` boots."""

import asyncio
import typing
import unittest

import httpx

from apps.api.tests.endpoints import test_initiatives
from imbi.api import tickets
from imbi.api.tickets import prefixes
from imbi.api.workflows import shipped, ticket_steps


class PrefixTests(test_initiatives.InitiativeTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= {'team:read', 'team:update', 'team:delete'}
        self.addAsyncCleanup(self._drop_prefixes)

    async def _drop_prefixes(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.ticket_prefixes'
                ' WHERE organization_id = ANY(%s)',
                ([self.org, self.other_org],),
            )

    async def ticket(self, **body: typing.Any) -> str:
        """Make a ticket for an agent; return its id."""
        response = await self.create_task(**body)
        self.assertEqual(response.status_code, 201, response.text)
        return str(response.json()['short_id'])

    async def person_ticket(self, **body: typing.Any) -> str:
        return await self.ticket(
            agent_slug=None, assignee_kind='person', **body
        )

    async def set_key(self, key: str | None) -> httpx.Response:
        return await self.client.put(self.team_path('key'), json={'key': key})

    def team_path(self, path: str = '') -> str:
        return f'/organizations/{self.org}/teams/{self.team_id}/{path}'

    async def new_task(self, **values: typing.Any) -> str:
        """Make a ticket as a part of Imbi does; return its id."""
        task = tickets.NewTask(
            **{
                'organization_id': self.org,
                'agent_id': None,
                'agent_version': None,
                'prompt_version': None,
                'service_account_id': None,
                'title': 'Work',
                'description': '',
                'origin_kind': 'schedule',
                'origin_id': 'job',
                'origin': {},
                'idempotency_key': None,
                'owner': self.email,
                'budget': None,
                'assignee_kind': 'person',
            }
            | values
        )
        row, _ = await self.store.create(
            task, tickets.Actor('system', 'imbi', 'api'), {}
        )
        return str(row['short_id'])

    async def test_the_tickets_of_people_and_agents(self) -> None:
        self.assertEqual(await self.ticket(), 'T-1')
        self.assertEqual(await self.person_ticket(), 'IMBI-1')
        self.assertEqual(
            await self.person_ticket(assignee=self.email), 'IMBI-2'
        )
        self.assertEqual(await self.ticket(), 'T-2')

    async def test_an_initiative_wins_over_a_team(self) -> None:
        await self.made()
        self.assertEqual((await self.set_key('ops')).status_code, 200)
        both = {'initiative': 'CSLEAD', 'team': self.team_id}
        self.assertEqual(await self.ticket(**both), 'CSLEAD-1')
        self.assertEqual(await self.person_ticket(**both), 'CSLEAD-2')
        self.assertEqual(await self.ticket(team=self.team_id), 'OPS-1')

    async def test_a_move_keeps_the_id(self) -> None:
        await self.made()
        short_id = await self.person_ticket()
        response = await self.client.put(
            self.url(f'{short_id}/initiative'), json={'initiative': 'CSLEAD'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['short_id'], short_id)

    async def test_the_owner_of_the_projects(self) -> None:
        projects = {'project_ids': [self.project_id]}
        # The team has no key.
        self.assertEqual(await self.person_ticket(**projects), 'IMBI-1')
        await self.set_key('OPS')
        self.assertEqual(await self.person_ticket(**projects), 'OPS-1')
        # Only for a person.
        self.assertEqual(await self.ticket(**projects), 'T-1')

    async def test_projects_of_two_teams(self) -> None:
        await self.set_key('OPS')
        ids = {'team': f'{self.team_id}-2', 'project': f'{self.project_id}-2'}
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            ' CREATE (t:Team {{id: {team}, slug: {team}}})'
            ' CREATE (t)-[:BELONGS_TO]->(o)'
            ' CREATE (p:Project {{id: {project}, slug: {project}}})'
            ' CREATE (p)-[:OWNED_BY]->(t) RETURN t.id AS id',
            {'org': self.org, **ids},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': list(ids.values())},
            ['ok'],
        )
        self.assertEqual(
            await self.person_ticket(
                project_ids=[self.project_id, ids['project']]
            ),
            'IMBI-1',
        )

    async def test_machines(self) -> None:
        await self.made()
        self.assertEqual(await self.new_task(), 'T-1')
        self.assertEqual(
            await self.new_task(
                origin_kind='human', origin={'workflow_run_id': 'run'}
            ),
            'T-2',
        )
        self.assertEqual(
            await self.new_task(
                origin_kind=tickets.store.SWARM_RUN_ORIGIN,
                initiative='CSLEAD',
            ),
            'SWARM-1',
        )
        parent = await self.ticket(initiative='CSLEAD')
        self.assertEqual(parent, 'CSLEAD-1')
        self.assertEqual(await self.new_task(parent=parent), 'T-3')
        self.assertEqual(await self.new_task(initiative='CSLEAD'), 'CSLEAD-2')

    async def test_two_organizations(self) -> None:
        await self.person_ticket()
        self.assertEqual(
            await self.new_task(
                organization_id=self.other_org, origin_kind='human'
            ),
            'IMBI-1',
        )

    async def test_tickets_at_the_same_time(self) -> None:
        await self.made()
        ids = await asyncio.gather(
            *(self.ticket(initiative='CSLEAD') for _ in range(6))
        )
        self.assertEqual(set(ids), {f'CSLEAD-{n}' for n in range(1, 7)})

    async def test_the_key_of_an_initiative_locks(self) -> None:
        await self.made()
        self.assertEqual((await self.patch(key='LEADS')).status_code, 200)
        # The old key is free again.
        await self.made(key='CSLEAD', name='Other')
        await self.ticket(initiative='LEADS')
        response = await self.patch('LEADS', key='NEW')
        self.assertEqual(response.status_code, 409)
        self.assertIn('LEADS', response.json()['detail'])
        self.assertEqual(
            (await self.patch('LEADS', name='Other name')).status_code, 200
        )

    async def test_an_initiative_older_than_the_prefixes(self) -> None:
        await self.made()
        await self._drop_prefixes()
        self.assertEqual((await self.set_key('CSLEAD')).status_code, 409)
        self.assertEqual((await self.set_key('OPS')).status_code, 200)
        self.assertEqual(await self.ticket(initiative='CSLEAD'), 'CSLEAD-1')
        self.assertEqual((await self.patch(key='NEW')).status_code, 409)

    async def test_the_key_of_a_team(self) -> None:
        async def key() -> dict[str, typing.Any]:
            response = await self.client.get(self.team_path('key'))
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        self.assertEqual(await key(), {'key': None, 'locked': False})
        self.assertEqual((await self.set_key('ops')).status_code, 200)
        self.assertEqual((await self.set_key('ops2')).status_code, 200)
        self.assertEqual(await key(), {'key': 'OPS2', 'locked': False})
        self.assertEqual((await self.set_key(None)).status_code, 200)
        self.assertEqual((await self.set_key('OPS')).status_code, 200)
        await self.ticket(team=self.team_id)
        self.assertEqual(await key(), {'key': 'OPS', 'locked': True})
        for other in ('NEW', None):
            self.assertEqual((await self.set_key(other)).status_code, 409)
        self.assertEqual((await self.set_key('OPS')).status_code, 200)

    async def test_keys_are_unique(self) -> None:
        await self.made()
        self.assertEqual((await self.set_key('CSLEAD')).status_code, 409)
        await self.set_key('OPS')
        self.assertEqual((await self.create(key='OPS')).status_code, 409)
        for key in ('T', 'SWARM', 'imbi', 'X', '1A', 'A-B', 'A' * 11):
            self.assertEqual((await self.set_key(key)).status_code, 422)

    async def test_the_permissions_of_a_team_key(self) -> None:
        self.permissions -= {'team:update'}
        self.assertEqual((await self.set_key('OPS')).status_code, 403)
        self.permissions -= {'team:read'}
        response = await self.client.get(self.team_path('key'))
        self.assertEqual(response.status_code, 403)
        self.permissions |= {'team:update'}
        response = await self.client.put(
            f'/organizations/{self.org}/teams/none/key', json={'key': 'OPS'}
        )
        self.assertEqual(response.status_code, 404)

    async def test_a_deleted_team(self) -> None:
        """A used key stays, so that an id is not given again."""

        async def claimed() -> prefixes.TeamKey:
            async with self.pool.connection() as conn:
                return await prefixes.of_team(conn, self.org, self.team_id)

        for used in (False, True):
            with self.subTest(used=used):
                await self.set_key('OPS')
                if used:
                    await self.ticket(team=self.team_id)
                response = await self.client.delete(self.team_path()[:-1])
                self.assertEqual(response.status_code, 204)
                self.assertEqual(
                    await claimed(),
                    prefixes.TeamKey(key='OPS', locked=True)
                    if used
                    else prefixes.TeamKey(),
                )
                await self.graph.execute(
                    'MATCH (o:Organization {{id: {org}}})'
                    ' CREATE (t:Team {{id: {team}, slug: {team}}})'
                    ' CREATE (t)-[:BELONGS_TO]->(o) RETURN t.id AS id',
                    {'org': self.org, 'team': self.team_id},
                    ['id'],
                )

    async def test_only_the_keys_of_tickets(self) -> None:
        await self.person_ticket()
        self.assertEqual(
            await shipped.only_tickets(
                self.pool, self.org, ['IMBI-1', 'IMBI-2', 'ABC-1']
            ),
            {'IMBI-1'},
        )
        self.assertEqual(
            await shipped.only_tickets(self.pool, self.other_org, ['IMBI-1']),
            set(),
        )


class KeyTests(unittest.TestCase):
    """Ticket keys in titles and branches."""

    def test_the_keys_of_each_prefix(self) -> None:
        self.assertEqual(
            shipped.ticket_keys(
                'CSLEAD-12: fix, also T-9 and t-010',
                'feature/cslead-3-login',
                'XT-1y',
                None,
            ),
            ['CSLEAD-3', 'CSLEAD-12', 'T-9', 'T-10'],
        )

    def test_the_pattern_of_a_key(self) -> None:
        pattern = ticket_steps.key_pattern('CSLEAD-12')
        self.assertRegex('feature/cslead-012-login', pattern)
        for text in ('CSLEAD-123', 'XCSLEAD-12', 'T-12'):
            self.assertNotRegex(text, pattern)

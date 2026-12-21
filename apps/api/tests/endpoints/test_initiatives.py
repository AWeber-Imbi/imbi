"""Tests for the initiative endpoints (ADR 0038), against the live
Postgres that ``root:services`` boots."""

import typing
import uuid

import httpx

from apps.api.tests.endpoints import test_agent_tasks
from imbi.api import initiatives, swarms
from imbi.api.endpoints.initiatives import InitiativeWrite

ALL = frozenset(
    f'initiative:{action}'
    for action in ('read', 'write', 'level', 'process', 'cancel', 'weights')
)


class InitiativeTestCase(test_agent_tasks.AgentTaskTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= ALL
        await swarms.initialize()
        self.test_app.dependency_overrides[swarms._inject_store] = lambda: (
            swarms.SwarmStore(self.pool)
        )
        self.agent_id = await self.make_agent()
        self.addAsyncCleanup(self._drop_initiatives)

    async def _drop_initiatives(self) -> None:
        orgs = [self.org, self.other_org]
        for org in orgs:
            await self.graph.execute(
                'MATCH (i:Initiative)-[:BELONGS_TO]->'
                '(:Organization {{id: {org}}}) DETACH DELETE i'
                ' RETURN 1 AS ok',
                {'org': org},
                ['ok'],
            )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET initiative_id = NULL'
                ' WHERE organization_id = ANY(%s)',
                (orgs,),
            )
            # The events cascade.
            await conn.execute(
                'DELETE FROM tickets.initiatives'
                ' WHERE organization_id = ANY(%s)',
                (orgs,),
            )

    def path(self, path: str = '', org: str | None = None) -> str:
        return f'/organizations/{org or self.org}/initiatives/{path}'

    async def create(
        self, org: str | None = None, **body: typing.Any
    ) -> httpx.Response:
        return await self.client.post(
            self.path(org=org),
            json={'key': 'CSLEAD', 'name': 'Leads', 'kind': 'stream'} | body,
        )

    async def made(self, **body: typing.Any) -> dict[str, typing.Any]:
        response = await self.create(**body)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def patch(
        self, path: str = 'CSLEAD', /, **values: typing.Any
    ) -> httpx.Response:
        return await self.client.patch(
            self.path(path),
            json=[
                {'op': 'replace', 'path': f'/{field}', 'value': value}
                for field, value in values.items()
            ],
        )

    async def events(self, key: str = 'CSLEAD') -> list[dict[str, typing.Any]]:
        response = await self.client.get(self.path(f'{key}/events'))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class CrudTests(InitiativeTestCase):
    async def test_round_trip(self) -> None:
        body = {
            'key': 'search',
            'name': ' New search ',
            'description': 'Find things.',
            'level': 'high',
            'kind': 'bounded',
            'start_date': '2026-12-01',
            'target_date': '2027-03-01',
            'assignees': {
                'teams': [self.team_id],
                'people': [self.member],
                'agents': ['triage'],
            },
            'roles': {'Product Owner': self.member},
            'guidance': 'Small pull requests.',
            'approval': {'agent': 'triage', 'role': 'Product Owner'},
        }
        made = await self.made(**body)
        self.assertEqual(
            {k: made[k] for k in body},
            body
            | {
                'key': 'SEARCH',
                'name': 'New search',
                'roles': {'product-owner': self.member},
                'approval': {'agent': 'triage', 'role': 'product-owner'},
            },
        )
        self.assertEqual(made['status'], 'active')
        self.assertEqual(made['created_by'], self.email)
        # The path does not depend on the case of the key.
        response = await self.client.get(self.path('search'))
        self.assertEqual(response.json(), made)
        response = await self.client.get(self.path())
        self.assertEqual(response.json(), [made])

    async def test_node_is_in_the_graph(self) -> None:
        """A document attaches to the node (ADR 0038)."""
        made = await self.made()
        records = await self.graph.execute(
            'MATCH (i:Initiative {{id: {id}}})-[:BELONGS_TO]->'
            '(o:Organization) RETURN o.id AS org',
            {'id': made['id']},
            ['org'],
        )
        self.assertEqual(len(records), 1)

    async def test_key_is_unique_in_the_organization(self) -> None:
        await self.made()
        self.assertEqual((await self.create(key='cslead')).status_code, 409)
        # The refused create left no node.
        records = await self.graph.execute(
            'MATCH (i:Initiative)-[:BELONGS_TO]->(:Organization {{id: {org}}})'
            ' RETURN i.id AS id',
            {'org': self.org},
            ['id'],
        )
        self.assertEqual(len(records), 1)
        response = await self.create(org=self.other_org)
        self.assertEqual(response.status_code, 201, response.text)
        await self.made(key='OTHER')
        self.assertEqual(
            (await self.patch('OTHER', key='cslead')).status_code, 409
        )

    async def test_values_that_are_not_valid(self) -> None:
        for body in (
            {'key': 'T'},
            {'key': 'swarm'},
            {'key': 'IMBI'},
            {'key': 'A-B'},
            {'key': '1AB'},
            {'key': 'ABCDEFGHIJK'},
            {'name': ' '},
            {'name': 'a\x00b'},
            {'level': 'urgent'},
            {'kind': 'bounded'},
            {'kind': 'stream', 'target_date': '2027-01-01'},
            {
                'kind': 'bounded',
                'start_date': '2027-02-01',
                'target_date': '2027-01-01',
            },
            {'assignees': {'teams': ['nope']}},
            {'assignees': {'agents': ['nope']}},
            {'assignees': {'people': ['nope@example.com']}},
            {'roles': {'product-owner': 'nope@example.com'}},
            {'approval': {'agent': 'nope'}},
            {'approval': {'role': '--'}},
        ):
            with self.subTest(body):
                response = await self.create(**body)
                self.assertEqual(response.status_code, 422, response.text)

    async def test_patch_changes_only_what_it_names(self) -> None:
        made = await self.made(guidance='Be brief.')
        response = await self.patch(level='low', name='Sales leads')
        self.assertEqual(response.status_code, 200, response.text)
        changed = response.json()
        self.assertGreater(changed['updated_at'], made['updated_at'])
        self.assertEqual(
            changed,
            made
            | {
                'level': 'low',
                'name': 'Sales leads',
                'updated_at': changed['updated_at'],
            },
        )
        self.assertEqual((await self.patch(kind='bounded')).status_code, 400)
        self.assertEqual((await self.patch('NONE')).status_code, 404)

    async def test_patch_cannot_change_the_status(self) -> None:
        await self.made()
        self.assertEqual((await self.patch(status='done')).status_code, 400)
        response = await self.client.get(self.path('CSLEAD'))
        self.assertEqual(response.json()['status'], 'active')

    async def test_write_after_an_old_read_is_refused(self) -> None:
        """The permissions were checked against the read, so a write must
        not reach a row that changed after it."""
        await self.made()
        row = await initiatives.get(self.graph, self.org, 'CSLEAD')
        assert row is not None
        self.assertEqual((await self.patch(level='high')).status_code, 200)
        self.assertIsNone(
            await initiatives.update(
                self.graph,
                row,
                {'name': 'Old'},
                initiatives.Actor('human', self.email),
                {},
            )
        )
        self.assertEqual(len(await self.events()), 2)

    async def test_person_who_left_gets_no_new_role(self) -> None:
        await self.made(
            assignees={'teams': [], 'people': [self.member], 'agents': []}
        )
        await self.graph.execute(
            'MATCH (:User {{email: {email}}})-[r:MEMBER_OF]->'
            '(:Organization {{id: {org}}}) DELETE r RETURN 1 AS ok',
            {'email': self.member, 'org': self.org},
            ['ok'],
        )
        # What was there stays.
        self.assertEqual((await self.patch(name='New')).status_code, 200)
        response = await self.patch(roles={'lead': self.member})
        self.assertEqual(response.status_code, 422, response.text)

    async def test_deleted_agent_keeps_the_approval(self) -> None:
        """A delete of the approver must not mean that nobody approves."""
        await self.made(
            approval={'agent': 'triage'}, assignees={'agents': ['triage']}
        )
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}}) DETACH DELETE a RETURN 1 AS ok',
            {'id': self.agent_id},
            ['ok'],
        )
        response = await self.patch(name='Renamed')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['approval']['agent'], self.agent_id)
        self.assertEqual(
            response.json()['assignees']['agents'], [self.agent_id]
        )


class EventTests(InitiativeTestCase):
    async def test_each_change_is_recorded(self) -> None:
        await self.made()
        await self.patch(level='high')
        # A patch that changes nothing writes nothing.
        await self.patch(level='high')
        newest, first = await self.events()
        self.assertEqual(newest['type'], 'updated')
        self.assertEqual(newest['actor'], self.email)
        self.assertEqual(newest['actor_kind'], 'human')
        self.assertEqual(
            newest['changes'], {'level': {'from': 'medium', 'to': 'high'}}
        )
        self.assertEqual(first['type'], 'created')
        self.assertEqual(
            first['changes']['name'], {'from': None, 'to': 'Leads'}
        )

    async def test_pages(self) -> None:
        await self.made()
        for number in range(4):
            await self.patch(name=f'Name {number}')
        url: str | None = self.path('CSLEAD/events') + '?limit=2'
        seen: list[str] = []
        while url:
            response = await self.client.get(url)
            self.assertEqual(response.status_code, 200, response.text)
            seen += [event['id'] for event in response.json()]
            url = response.links.get('next', {}).get('url')
        self.assertEqual(seen, [event['id'] for event in await self.events()])
        self.assertEqual(len(seen), 5)
        for cursor in ('!', 'MjAyNi0xMi0xNlQwMDowMDowMHxub3BlCg'):
            response = await self.client.get(
                self.path('CSLEAD/events'), params={'cursor': cursor}
            )
            self.assertEqual(response.status_code, 400, response.text)


class AccessTests(InitiativeTestCase):
    async def test_other_organization_reads_nothing(self) -> None:
        await self.made()
        response = await self.client.get(self.path(org=self.other_org))
        self.assertEqual(response.json(), [])
        for path in ('CSLEAD', 'CSLEAD/events'):
            response = await self.client.get(
                self.path(path, org=self.other_org)
            )
            self.assertEqual(response.status_code, 404)
        # Not a member.
        response = await self.client.get(self.path(org=self.foreign_org))
        self.assertEqual(response.status_code, 403)

    async def test_each_read_needs_the_read_permission(self) -> None:
        # The assistant and the Slack bot call these routes as the person
        # who asks (PRD I2), so this is also the check of their tools.
        await self.made()
        self.permissions = set(self.permissions) - {'initiative:read'}
        for path in (
            '',
            'CSLEAD',
            'CSLEAD/events',
            'CSLEAD/numbers',
            'CSLEAD/proposals',
            'CSLEAD/merge-checks',
            'pool-shares',
        ):
            with self.subTest(path):
                response = await self.client.get(self.path(path))
                self.assertEqual(response.status_code, 403, response.text)

    async def test_names_of_another_organization_are_refused(self) -> None:
        await self.make_agent('foreign', org=self.other_org)
        for body in (
            {'assignees': {'agents': ['foreign']}},
            {'approval': {'agent': 'foreign'}},
            {'assignees': {'agents': [self.agent_id]}},
        ):
            response = await self.create(**body)
            self.assertEqual(response.status_code, 422, response.text)

    async def test_each_permission_is_needed(self) -> None:
        await self.made()
        cases: tuple[tuple[str, dict[str, typing.Any]], ...] = (
            ('write', {'name': 'Other'}),
            ('write', {'roles': {'lead': self.member}}),
            ('level', {'level': 'high'}),
            ('process', {'guidance': 'Be brief.'}),
            ('process', {'approval': {'role': 'lead'}}),
        )
        everything = set(self.permissions)
        for action, values in cases:
            with self.subTest(values):
                self.permissions = everything - {f'initiative:{action}'}
                response = await self.patch(**values)
                self.assertEqual(response.status_code, 403, response.text)
                # No other initiative permission but read is needed.
                self.permissions = (everything - ALL) | {
                    'initiative:read',
                    f'initiative:{action}',
                }
                response = await self.patch(**values)
                self.assertEqual(response.status_code, 200, response.text)

    async def test_create_needs_the_permission_of_each_value(self) -> None:
        self.permissions -= {'initiative:level', 'initiative:process'}
        for values in (
            {'level': 'high'},
            {'guidance': 'Be brief.'},
            {'approval': {'role': 'lead'}},
        ):
            response = await self.create(**values)
            self.assertEqual(response.status_code, 403, response.text)
        await self.made()
        self.permissions -= {'initiative:write'}
        self.assertEqual((await self.create(key='TWO')).status_code, 403)
        self.permissions = set(self.permissions) - {'initiative:read'}
        for path in ('', 'CSLEAD', 'CSLEAD/events'):
            response = await self.client.get(self.path(path))
            self.assertEqual(response.status_code, 403)

    async def test_approver_role_needs_the_process_permission(self) -> None:
        """Who holds the role that approves is part of the approval."""
        await self.made(approval={'role': 'lead'}, roles={'lead': self.member})
        everything = set(self.permissions)
        self.permissions = everything - {'initiative:process'}
        for roles in ({'lead': self.email}, {}):
            response = await self.patch(roles=roles)
            self.assertEqual(response.status_code, 403, response.text)
        # Another role is not part of it.
        response = await self.patch(
            roles={'lead': self.member, 'designer': self.email}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.permissions = everything
        response = await self.patch(roles={'lead': self.email})
        self.assertEqual(response.status_code, 200, response.text)
        await self.act_as_service_account(member=True)
        response = await self.patch(roles={'lead': self.member})
        self.assertEqual(response.status_code, 403, response.text)

    async def test_only_a_person_changes_the_approval(self) -> None:
        await self.made(approval={'role': 'lead'})
        await self.act_as_service_account(member=True)
        response = await self.patch(approval={'agent': None, 'role': None})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('person', response.json()['detail'])
        self.assertEqual((await self.patch(name='Other')).status_code, 200)


class DeletedOrganizationTests(InitiativeTestCase):
    async def test_deleted_organization_gets_no_row(self) -> None:
        """The organization node is gone: no row and no event stay."""
        org_id = f'gone-{uuid.uuid4().hex[:8]}'
        with self.assertRaises(initiatives.relational.OrganizationDeleted):
            await initiatives.create(
                self.graph,
                org_id,
                InitiativeWrite(
                    key='GONE', name='Gone', kind='stream'
                ).model_dump(),
                initiatives.Actor('human', self.email),
                {},
            )
        self.assertIsNone(await initiatives.get(self.graph, org_id, 'GONE'))

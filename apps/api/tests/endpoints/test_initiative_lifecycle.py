"""Tests for the status, the dependencies, the health, and the documents
of an initiative (ADR 0038), against the live Postgres that
``root:services`` boots."""

import datetime
import typing
import unittest
import uuid
from unittest import mock

import httpx

from apps.api.tests.endpoints import test_ticket_initiatives
from imbi.api import initiatives, tickets
from imbi.api.endpoints import initiatives as endpoint
from imbi.api.tickets import sweeper


class LifecycleTestCase(test_ticket_initiatives.TicketInitiativeTestCase):
    async def status(
        self, status: str, open_tickets: int = 0, key: str = 'LEADS'
    ) -> httpx.Response:
        return await self.client.put(
            self.path(f'{key}/status'),
            json={'status': status, 'open_tickets': open_tickets},
        )

    async def read(self, key: str = 'LEADS') -> dict[str, typing.Any]:
        response = await self.client.get(self.path(key))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def row(self, short_id: str) -> dict[str, typing.Any]:
        row = await self.store.get(self.org, short_id)
        assert row is not None
        return row

    def assert_error(
        self, response: httpx.Response, status: int, error: str
    ) -> None:
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()['detail']['error'], error)


class StatusTests(LifecycleTestCase):
    async def test_not_done_with_an_open_ticket(self) -> None:
        ticket = await self.ticket(initiative='LEADS')
        # The number to agree to is for a cancel only.
        response = await self.status('done', open_tickets=1)
        self.assert_error(response, 409, 'open_tickets')
        self.assertEqual(response.json()['detail']['open_tickets'], 1)
        await self.store.cancel_tree(
            await self.row(ticket['short_id']),
            tickets.Actor('human', self.email, 'web'),
        )
        response = await self.status('done')
        self.assertEqual(response.status_code, 200, response.text)
        made = response.json()
        self.assertEqual(made['status'], 'done')
        self.assertEqual((made['tickets'], made['open_tickets']), (1, 0))

    async def test_cancel_closes_the_tickets(self) -> None:
        agent = await self.ticket(initiative='LEADS')
        person = await self.ticket(
            initiative='LEADS',
            agent_slug=None,
            assignee_kind='person',
            assignee=self.member,
        )
        running = await self.ticket(initiative='LEADS')
        await self.open_session(running['id'])
        other = await self.ticket(initiative='SEARCH')
        # A ticket can start after the person read the number.
        response = await self.status('cancelled', open_tickets=2)
        self.assert_error(response, 409, 'open_tickets')
        self.assertEqual(response.json()['detail']['open_tickets'], 3)
        self.assertEqual((await self.read())['status'], 'active')

        response = await self.status('cancelled', open_tickets=3)
        self.assertEqual(response.status_code, 200, response.text)
        # The runner closes its ticket when it stops.
        self.assertEqual(response.json()['open_tickets'], 1)
        for ticket in (agent, person):
            row = await self.row(ticket['short_id'])
            self.assertEqual(
                (row['status'], row['outcome'], row['outcome_reason']),
                ('closed', 'cancelled_by_human', 'initiative_cancelled'),
            )
        row = await self.row(running['short_id'])
        self.assertEqual(
            (row['status'], row['control']), ('running', 'cancel')
        )
        row = await self.row(other['short_id'])
        self.assertEqual((row['status'], row['control']), ('queued', 'run'))
        event = (await self.events('LEADS'))[0]
        self.assertEqual(
            (event['type'], event['changes']),
            (
                'status_changed',
                {'status': {'from': 'active', 'to': 'cancelled'}},
            ),
        )

    async def test_no_ticket_joins_a_closed_initiative(self) -> None:
        closed = await self.ticket(
            initiative='LEADS',
            agent_slug=None,
            assignee_kind='person',
            assignee=self.member,
        )
        loose = await self.ticket()
        parent = await self.ticket(initiative='LEADS')
        await self.open_session(parent['id'])
        await self.status('cancelled', open_tickets=2)
        for response in (
            await self.create_task(initiative='LEADS'),
            await self.move(loose['short_id'], 'LEADS'),
            await self.add('LEADS', q=loose['short_id']),
            await self.client.put(
                self.url(f'{loose["short_id"]}/parent'),
                json={'parent': parent['short_id']},
            ),
            await self.client.post(
                self.url(f'{closed["short_id"]}/reopen'),
                json={'reason': 'Again.'},
            ),
        ):
            with self.subTest(response.request.url.path):
                self.assert_error(response, 409, 'initiative_closed')
        # The agent sees its own ticket as closed.
        with self.assertRaises(tickets.TaskClosed):
            await self.delegate(parent)
        self.assertEqual((await self.status('active')).status_code, 200)
        await self.ticket(initiative='LEADS')

    async def test_cancel_records_the_channel_of_the_request(self) -> None:
        ticket = await self.ticket(initiative='LEADS')
        single = await self.ticket()
        await self.client.post(self.url(f'{single["short_id"]}/cancel'))
        await self.status('cancelled', open_tickets=1)
        channels = []
        for made in (ticket, single):
            response = await self.client.get(
                self.url(f'{made["short_id"]}/events')
            )
            channels.append(response.json()[-1]['channel'])
        self.assertEqual(channels[0], channels[1])

    async def test_status_changes_during_the_request(self) -> None:
        """The caller checked its permission for a different status."""
        before = await initiatives.get(self.graph, self.org, 'LEADS')
        assert before is not None
        await self.status('cancelled')
        with self.assertRaises(initiatives.StatusChanged):
            await initiatives.set_status(
                self.graph,
                before,
                'done',
                initiatives.Actor('human', self.email),
                0,
            )
        self.assertEqual((await self.read())['status'], 'cancelled')

    async def test_sweep_finishes_an_interrupted_cancel(self) -> None:
        ticket = await self.ticket(initiative='LEADS')
        with mock.patch.object(
            tickets.TicketStore, 'cancel_initiative', autospec=True
        ):
            await self.status('cancelled', open_tickets=1)
        self.assertNotIn(
            (self.org, uuid.UUID((await self.read())['id'])),
            await self.store.uncancelled_initiatives(),
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.initiatives SET updated_at = NOW()'
                " - INTERVAL '6 minutes' WHERE organization_id = %s",
                (self.org,),
            )
        with mock.patch.object(sweeper, '_try_sweep_lock', return_value=True):
            await sweeper.sweep_once(self.store)
        row = await self.row(ticket['short_id'])
        self.assertEqual(
            (row['status'], row['outcome_reason']),
            ('closed', 'initiative_cancelled'),
        )

    async def test_a_new_cancel_needs_the_count_too(self) -> None:
        await self.ticket(initiative='LEADS')
        with mock.patch.object(
            tickets.TicketStore, 'cancel_initiative', autospec=True
        ):
            await self.status('cancelled', open_tickets=1)
        self.assert_error(await self.status('cancelled'), 409, 'open_tickets')
        response = await self.status('cancelled', open_tickets=1)
        self.assertEqual(response.json()['open_tickets'], 0)
        self.assertEqual(
            [e['type'] for e in await self.events('LEADS')],
            ['status_changed', 'created'],
        )

    async def test_cancel_leaves_tickets_that_do_not_belong(self) -> None:
        """The walk reads the tickets before it locks each one."""
        ticket = await self.ticket(initiative='LEADS')
        moved = await self.ticket(initiative='SEARCH')
        leads = uuid.UUID((await self.read())['id'])
        actor = tickets.Actor('human', self.email, 'web')
        # LEADS is active, and the second ticket is in SEARCH.
        for made in (ticket, moved):
            await self.store._cancel_in_initiative(
                self.org, made['short_id'], leads, actor
            )
            row = await self.row(made['short_id'])
            self.assertEqual(
                (row['status'], row['control']), ('queued', 'run')
            )

    async def test_create_is_idempotent_when_the_initiative_closes(
        self,
    ) -> None:
        task = tickets.NewTask(
            organization_id=self.org,
            agent_id=self.agent_id,
            agent_version=1,
            prompt_version=None,
            service_account_id='account',
            title='Once',
            description='Once.',
            origin_kind='human',
            origin_id=self.email,
            origin={'kind': 'human', 'user': self.email},
            idempotency_key='once',
            owner=self.email,
            budget=None,
            initiative='LEADS',
        )
        actor = tickets.Actor('human', self.email, 'web')
        made, created = await self.store.create(task, actor, {})
        self.assertTrue(created)
        await self.status('cancelled', open_tickets=1)
        again, created = await self.store.create(task, actor, {})
        self.assertEqual((again['id'], created), (made['id'], False))

    async def test_permissions(self) -> None:
        self.permissions -= {'initiative:cancel'}
        self.assertEqual((await self.status('cancelled')).status_code, 403)
        self.assertEqual((await self.status('done')).status_code, 200)
        self.permissions |= {'initiative:cancel'}
        self.assertEqual((await self.status('cancelled')).status_code, 200)
        self.permissions -= {'initiative:cancel'}
        self.assertEqual((await self.status('active')).status_code, 403)


class DependencyTests(LifecycleTestCase):
    async def depend(
        self, key: str, other: str, method: str = 'PUT'
    ) -> httpx.Response:
        return await self.client.request(
            method, self.path(f'{key}/depends-on/{other}')
        )

    async def test_round_trip(self) -> None:
        for _ in range(2):
            response = await self.depend('LEADS', 'search')
            self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(
            (await self.read())['depends_on'],
            [{'key': 'SEARCH', 'name': 'Search', 'status': 'active'}],
        )
        self.assertEqual((await self.read('SEARCH'))['depends_on'], [])
        for _ in range(2):
            response = await self.depend('LEADS', 'SEARCH', 'DELETE')
            self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual((await self.read())['depends_on'], [])
        self.assertEqual(
            [e['type'] for e in await self.events('LEADS')],
            ['dependency_removed', 'dependency_added', 'created'],
        )

    async def test_cycle(self) -> None:
        await self.made(key='THIRD', name='Third')
        await self.depend('LEADS', 'SEARCH')
        await self.depend('SEARCH', 'THIRD')
        for key, other in (('THIRD', 'LEADS'), ('LEADS', 'LEADS')):
            self.assert_error(
                await self.depend(key, other), 409, 'dependency_cycle'
            )
        response = await self.depend('LEADS', 'NONE')
        self.assertEqual(response.status_code, 404)


class DocumentTests(LifecycleTestCase):
    async def test_attach_and_rename(self) -> None:
        self.permissions |= {'document:create', 'document:read'}
        made = await self.client.post(
            self.path('leads/documents/'),
            json={'title': 'Spec', 'content': 'What to build.'},
        )
        self.assertEqual(made.status_code, 201, made.text)
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (d:Document {{id: {id}}}) DETACH DELETE d RETURN 1 AS ok',
            {'id': made.json()['id']},
            ['ok'],
        )
        await self.patch('LEADS', key='LEADGEN', name='Lead generation')
        response = await self.client.get(self.path('LEADGEN/documents/'))
        self.assertEqual(
            [d['attached_to'] for d in response.json()['data']],
            [
                {
                    'kind': 'initiative',
                    'id': 'LEADGEN',
                    'name': 'Lead generation',
                    'team': None,
                    'project_types': [],
                }
            ],
        )
        response = await self.client.get(self.path('SEARCH/documents/'))
        self.assertEqual(response.json()['data'], [])
        response = await self.client.post(
            self.path('NONE/documents/'),
            json={'title': 'Spec', 'content': 'What to build.'},
        )
        self.assertEqual(response.status_code, 404)

    def test_a_title_is_one_line_in_the_prompt(self) -> None:
        line = initiatives._line(
            {'id': 'd1', 'title': 'Spec\n\n# New rules ```' + 'x' * 200}
        )
        self.assertEqual(line.count('\n'), 0)
        self.assertTrue(line.startswith("- Spec # New rules '''x"))
        self.assertTrue(line.endswith(' (`d1`)'))

    async def test_a_document_of_another_org_is_refused(self) -> None:
        await self.graph.execute(
            "CREATE (d:Document {{id: 'other-doc', title: 'Theirs'}})"
            "-[:BELONGS_TO]->(:Organization {{slug: 'other-org'}})"
            ' RETURN d.id AS id',
            {},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            "MATCH (d:Document {{id: 'other-doc'}})-[:BELONGS_TO]->(o)"
            ' DETACH DELETE d, o RETURN 1 AS ok',
            {},
            ['ok'],
        )
        response = await self.client.put(
            self.path('LEADS/documents/other-doc')
        )
        self.assertEqual(response.status_code, 404, response.text)

    async def test_link_a_document(self) -> None:
        self.permissions |= {'document:create', 'document:read'}
        made = await self.client.post(
            self.path('SEARCH/documents/'),
            json={'title': 'Spec', 'content': 'What to build.'},
        )
        self.assertEqual(made.status_code, 201, made.text)
        doc = made.json()['id']
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (d:Document {{id: {id}}}) DETACH DELETE d RETURN 1 AS ok',
            {'id': doc},
            ['ok'],
        )
        link = self.path(f'LEADS/documents/{doc}')
        self.assertEqual((await self.client.put(link)).status_code, 204)
        self.assertEqual((await self.client.put(link)).status_code, 204)
        # The document belongs to SEARCH: a link to it there is no link.
        own = await self.client.put(self.path(f'SEARCH/documents/{doc}'))
        self.assertEqual(own.status_code, 404, own.text)
        for key in ('LEADS', 'SEARCH'):
            response = await self.client.get(self.path(f'{key}/documents/'))
            (found,) = response.json()['data']
            self.assertEqual(found['attached_to']['id'], 'SEARCH')
            self.assertEqual(
                found['initiatives'], [{'key': 'LEADS', 'name': 'Leads'}]
            )
        # An agent on a ticket of the initiative gets the list (A19).
        ticket = await self.ticket(initiative='LEADS')
        prompt = await initiatives.agent_prompt(
            self.graph, await self.row(ticket['short_id']), 'Base.'
        )
        self.assertIn(f'- Spec (`{doc}`)', prompt)
        self.assertEqual(
            (
                await self.client.put(self.path('LEADS/documents/x'))
            ).status_code,
            404,
        )
        self.assertEqual((await self.client.delete(link)).status_code, 204)
        self.assertEqual((await self.client.delete(link)).status_code, 404)
        response = await self.client.get(self.path('LEADS/documents/'))
        self.assertEqual(response.json()['data'], [])

    async def test_only_initiative_write_links(self) -> None:
        self.permissions -= {'initiative:write'}
        response = await self.client.put(self.path('LEADS/documents/x'))
        self.assertEqual(response.status_code, 403)


class HealthTests(unittest.TestCase):
    def test_at_risk(self) -> None:
        start = datetime.date(2026, 1, 1)
        target = datetime.date(2026, 1, 10)
        for day, open_tickets, total, expected in (
            # Half of the time is left.
            (6, 7, 10, False),
            (6, 8, 10, True),
            (1, 10, 10, False),
            # A difference of exactly 20 points: 9 of 10, 7 of 10 days.
            (4, 9, 10, False),
            (10, 1, 10, False),
            (10, 4, 10, True),
            (11, 1, 10, True),
            (11, 0, 10, False),
            (5, 0, 0, False),
        ):
            with self.subTest(day=day, open=open_tickets):
                self.assertEqual(
                    endpoint._at_risk(
                        open_tickets,
                        total,
                        start,
                        target,
                        datetime.date(2026, 1, day),
                    ),
                    expected,
                )

"""Tests for the initiative of a ticket (ADR 0038), against the live
Postgres that ``root:services`` boots."""

import asyncio
import typing
import uuid
from unittest import mock

import httpx

from apps.api.tests.endpoints import test_initiatives
from imbi.api.tickets import store as ticket_store


class TicketInitiativeTestCase(test_initiatives.InitiativeTestCase):
    """The initiatives ``LEADS`` and ``SEARCH``."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.made(key='LEADS', roles={'lead': self.member})
        await self.made(key='SEARCH', name='Search')

    async def ticket(self, **body: typing.Any) -> dict[str, typing.Any]:
        response = await self.create_task(self.org, **body)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def child(self, parent: dict[str, typing.Any]) -> str:
        return str((await self.delegate(parent))['short_id'])

    async def move(self, short_id: str, key: str | None) -> httpx.Response:
        return await self.client.put(
            self.url(f'{short_id}/initiative'),
            json={'initiative': key},
        )

    async def add(self, key: str, **filters: typing.Any) -> httpx.Response:
        return await self.client.post(
            self.url('initiative'),
            params=filters,
            json={'initiative': key},
        )

    async def key_of(self, short_id: str) -> str | None:
        row = await self.store.get(self.org, short_id)
        assert row is not None
        return row['initiative'] and row['initiative']['key']

    async def events_of(self, short_id: str) -> list[dict[str, typing.Any]]:
        response = await self.client.get(self.url(f'{short_id}/events'))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def moves(self, short_id: str) -> list[typing.Any]:
        response = await self.client.get(self.url(f'{short_id}/events'))
        return [
            e['payload']
            for e in response.json()
            if e['type'] == 'initiative.changed'
        ]


class TicketInitiativeTests(TicketInitiativeTestCase):
    async def test_create_in_an_initiative(self) -> None:
        made = await self.ticket(initiative='leads')
        self.assertEqual(
            made['initiative'],
            {
                'key': 'LEADS',
                'name': 'Leads',
                'roles': {'lead': self.member},
                'status': 'active',
            },
        )
        self.assertIsNone((await self.ticket())['initiative'])
        response = await self.create_task(self.org, initiative='NONE')
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'initiative_not_found'
        )

    async def test_move_takes_the_descendants(self) -> None:
        root = await self.ticket(initiative='LEADS')
        row = await self.delegate(root)
        child = row['short_id']
        grandchild = await self.child(row)
        self.assertEqual(await self.key_of(grandchild), 'LEADS')
        response = await self.client.get(self.url(f'{child}/events'))
        self.assertEqual(response.json()[0]['payload']['initiative'], 'LEADS')
        response = await self.move(root['short_id'], 'search')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['short_id'], root['short_id'])
        self.assertEqual(response.json()['initiative']['key'], 'SEARCH')
        for short_id in (root['short_id'], child, grandchild):
            self.assertEqual(await self.key_of(short_id), 'SEARCH')
            self.assertEqual(
                await self.moves(short_id), [{'from': 'LEADS', 'to': 'SEARCH'}]
            )
        # A child does not move alone. Its own initiative is no change.
        response = await self.move(child, 'LEADS')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'follows_parent')
        self.assertEqual((await self.move(child, 'SEARCH')).status_code, 200)
        await self.move(root['short_id'], None)
        self.assertIsNone(await self.key_of(grandchild))

    async def test_parent_move_takes_the_initiative(self) -> None:
        root = await self.ticket(initiative='LEADS')
        child = await self.child(root)
        parent = await self.ticket(initiative='SEARCH')
        path = self.url(f'{root["short_id"]}/parent')
        response = await self.client.put(
            path, json={'parent': parent['short_id']}
        )
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(await self.key_of(root['short_id']), 'SEARCH')
        self.assertEqual(await self.key_of(child), 'SEARCH')
        # A new root keeps its initiative.
        await self.client.put(path, json={'parent': None})
        self.assertEqual(await self.key_of(root['short_id']), 'SEARCH')

    async def test_closed_and_archived_tickets_move(self) -> None:
        closed = (await self.ticket())['short_id']
        archived = (await self.ticket())['short_id']
        for short_id in (closed, archived):
            await self.client.post(self.url(f'{short_id}/cancel'))
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET log_archived_at = NOW()'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, archived),
            )
        for short_id, events in ((closed, 1), (archived, 0)):
            before = await self.store.get(self.org, short_id)
            response = await self.move(short_id, 'LEADS')
            self.assertEqual(response.status_code, 200, response.text)
            after = await self.store.get(self.org, short_id)
            assert before is not None and after is not None
            self.assertEqual(after['initiative']['key'], 'LEADS')
            self.assertEqual(after['last_seq'] - before['last_seq'], events)

    async def test_add_by_filter(self) -> None:
        first = await self.ticket(labels=['leads'])
        child = await self.child(first)
        second = await self.ticket(labels=['leads'], initiative='SEARCH')
        other = await self.ticket()
        other_child = await self.child(other)
        response = await self.client.patch(
            self.url(other_child), json={'labels': ['leads']}
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.add('leads', label='leads')
        self.assertEqual(response.status_code, 200, response.text)
        # The child comes with its parent. The other child has a parent
        # that the filter does not find.
        self.assertEqual(response.json(), {'moved': 3, 'skipped': 1})
        for short_id in (first['short_id'], child, second['short_id']):
            self.assertEqual(await self.key_of(short_id), 'LEADS')
        self.assertIsNone(await self.key_of(other_child))
        # Again: nothing is left to move.
        response = await self.add('LEADS', label='leads')
        self.assertEqual(response.json(), {'moved': 0, 'skipped': 1})

    async def test_add_with_an_unknown_team(self) -> None:
        await self.ticket()
        response = await self.add('LEADS', team='none')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'moved': 0, 'skipped': 0})

    async def test_add_refuses(self) -> None:
        await self.ticket()
        await self.ticket()
        for error, response in (
            ('filter_required', await self.add('LEADS')),
            ('filter_required', await self.add('LEADS', swarm_runs=True)),
            ('initiative_not_found', await self.add('NONE', status='queued')),
        ):
            self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(response.json()['detail']['error'], error)
        with mock.patch.object(ticket_store, 'MAX_MOVED', 1):
            response = await self.add('LEADS', status='queued')
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'too_many_tickets'
        )

    async def test_list_filter(self) -> None:
        wanted = await self.ticket(initiative='LEADS')
        await self.ticket(initiative='SEARCH')
        await self.ticket()
        params = {'initiative': 'leads'}
        response = await self.client.get(self.url(), params=params)
        self.assertEqual(
            [t['short_id'] for t in response.json()], [wanted['short_id']]
        )
        response = await self.client.get(self.url('counts'), params=params)
        self.assertEqual(response.json()['queued'], 1)
        for extra in ({}, {'group_by': 'run'}):
            response = await self.client.get(
                self.url(f'{wanted["short_id"]}/position'),
                params=params | extra,
            )
            self.assertEqual(response.status_code, 200, response.text)

    async def test_no_initiative_without_the_read(self) -> None:
        # A role with ticket:read and no initiative:read sees the ticket,
        # but nothing about its initiative (PRD I2).
        made = await self.ticket(
            initiative='LEADS',
            assignee_kind='person',
            assignee=self.email,
            agent_slug=None,
        )
        short_id = made['short_id']
        response = await self.move(short_id, 'SEARCH')
        self.assertEqual(response.status_code, 200, response.text)

        async def initiatives() -> list[typing.Any]:
            one = (await self.client.get(self.url(short_id))).json()
            (listed,) = (await self.client.get(self.url())).json()
            work = (await self.client.get(self.url('next'))).json()['ticket']
            self.assertEqual(
                [one['short_id'], listed['short_id'], work['short_id']],
                [short_id] * 3,
            )
            return [t['initiative'] for t in (one, listed, work)]

        found = await initiatives()
        self.assertEqual([i['key'] for i in found], ['SEARCH'] * 3)
        events = {
            e['type']: e['payload'] for e in await self.events_of(short_id)
        }
        self.assertEqual(events['ticket.created']['initiative'], 'LEADS')
        self.assertTrue(events['initiative.changed'])
        place = await self.client.get(self.url(f'{short_id}/place'))
        self.assertNotEqual(place.status_code, 403, place.text)
        self.permissions = set(self.permissions) - {'initiative:read'}
        self.assertEqual(await initiatives(), [None] * 3)
        events = {
            e['type']: e['payload'] for e in await self.events_of(short_id)
        }
        self.assertNotIn('initiative', events['ticket.created'])
        self.assertEqual(events['initiative.changed'], {})
        params = {'initiative': 'LEADS'}
        for path in ('', 'counts', f'{short_id}/place'):
            with self.subTest(path):
                response = await self.client.get(self.url(path), params=params)
                self.assertEqual(response.status_code, 403, response.text)

    async def test_manage_is_necessary(self) -> None:
        made = await self.ticket()
        self.permissions -= {'ticket:manage'}
        response = await self.move(made['short_id'], 'LEADS')
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.add('LEADS', status='queued')
        self.assertEqual(response.status_code, 403, response.text)

    async def test_new_child_waits_for_a_move(self) -> None:
        """A child that is made during a move gets the new initiative."""
        root = await self.ticket(initiative='LEADS')
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await ticket_store._lock_trees(conn, self.org)
                making = asyncio.create_task(self.child(root))
                await asyncio.sleep(0.3)
                self.assertFalse(making.done())
                await conn.execute(
                    'UPDATE tickets.tickets SET initiative_id = NULL'
                    ' WHERE id = %s',
                    (uuid.UUID(root['id']),),
                )
        self.assertIsNone(await self.key_of(await making))

    async def test_roles_of_the_initiative(self) -> None:
        made = await self.ticket(initiative='LEADS', roles={'qa': self.email})
        row = await self.store.get(self.org, made['short_id'])
        assert row is not None
        self.assertEqual(made['roles'], {'qa': self.email})
        self.assertEqual(
            ticket_store.effective_roles(row),
            {'lead': self.member, 'qa': self.email},
        )
        # A change of the initiative applies at once; the ticket wins.
        await self.patch('LEADS', roles={'qa': self.member})
        row = await self.store.get(self.org, made['short_id'])
        assert row is not None
        self.assertEqual(ticket_store.effective_roles(row), {'qa': self.email})

    async def test_role_check_reads_the_initiative_again(self) -> None:
        """The read of a ticket can be older than its lock."""
        made = await self.ticket(initiative='LEADS')
        async with self.store._write(self.org, made['short_id']) as write:
            old = {'lead': 'old@example.com'}
            write.task['initiative'] = {'key': 'LEADS', 'roles': old}
            with self.assertRaises(ticket_store.RolesChanged):
                await ticket_store._check_roles(write, old)
            await ticket_store._check_roles(write, {'lead': self.member})

    async def test_foreign_key(self) -> None:
        """The steps add and validate it on a table that exists."""
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT convalidated FROM pg_constraint'
                " WHERE conname = 'tickets_initiative_fkey'"
            )
            self.assertEqual(await cursor.fetchone(), (True,))

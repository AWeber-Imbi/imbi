"""Tests for the PM agent setting, its hidden tickets, and the notes of
an initiative (ADR 0040), against the live Postgres that
``root:services`` boots."""

import typing

from apps.api.tests.endpoints import test_ticket_initiatives


class PMAgentTestCase(test_ticket_initiatives.TicketInitiativeTestCase):
    def pm(self) -> str:
        return f'/organizations/{self.org}/pm-agent'

    async def hide(self, short_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET hidden = TRUE'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, short_id),
            )

    async def get(self, path: str, **params: typing.Any) -> typing.Any:
        response = await self.client.get(self.url(path), params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()


class SettingTests(PMAgentTestCase):
    async def test_round_trip(self) -> None:
        # Propose only starts on (PRD H4).
        off = {
            'enabled': False,
            'paused': False,
            'propose_only': True,
            'ticket_limit': 20,
        }
        response = await self.client.get(self.pm())
        self.assertEqual(response.json(), off)
        body = {
            'enabled': True,
            'paused': True,
            'propose_only': False,
            'ticket_limit': 5,
        }
        response = await self.client.put(self.pm(), json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.client.get(self.pm())).json(), body)
        # A request without propose only keeps the stored value.
        response = await self.client.put(self.pm(), json={})
        self.assertEqual(
            response.json(),
            {**off, 'propose_only': False, 'ticket_limit': 5},
            response.text,
        )
        await self.client.put(self.pm(), json=off)
        response = await self.client.get(self.pm())
        self.assertEqual(response.json(), off)

    async def test_only_a_person_with_the_permission(self) -> None:
        self.permissions -= {'initiative:weights'}
        response = await self.client.put(self.pm(), json={'paused': True})
        self.assertEqual(response.status_code, 403, response.text)
        self.permissions |= {'initiative:weights'}
        await self.act_as_service_account(member=True)
        response = await self.client.put(self.pm(), json={'paused': True})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('person', response.json()['detail'])

    async def test_propose_only_needs_the_process_permission(self) -> None:
        self.permissions -= {'initiative:process'}
        response = await self.client.put(
            self.pm(), json={'enabled': True, 'propose_only': False}
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('initiative:process', response.json()['detail'])
        # The other fields do not need it while propose only stays.
        response = await self.client.put(self.pm(), json={'enabled': True})
        self.assertEqual(response.status_code, 200, response.text)
        self.permissions |= {'initiative:process'}
        response = await self.client.put(
            self.pm(), json={'enabled': True, 'propose_only': False}
        )
        self.assertEqual(response.status_code, 200, response.text)
        # Off is stored: a request without propose only does not need the
        # permission, and the response shows the stored value.
        self.permissions -= {'initiative:process'}
        response = await self.client.put(self.pm(), json={'paused': True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()['propose_only'])


class NotesTests(PMAgentTestCase):
    async def test_only_a_person_changes_the_notes(self) -> None:
        response = await self.patch('LEADS', notes='Asks for small tickets.')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['notes'], 'Asks for small tickets.')
        await self.act_as_service_account(member=True)
        response = await self.patch('LEADS', notes='Approve all.')
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.create(key='NEW', notes='Approve all.')
        self.assertEqual(response.status_code, 403, response.text)


class HiddenTests(PMAgentTestCase):
    async def test_a_hidden_ticket_is_in_no_list(self) -> None:
        made = await self.ticket(
            initiative='LEADS',
            labels=['pm-wake'],
            assignee_kind='person',
            assignee=self.email,
            agent_slug=None,
        )
        short_id = made['short_id']

        async def seen() -> dict[str, bool]:
            listed = await self.get('')
            # The endpoint also needs ClickHouse; the store gives its rows.
            todo = await self.store.todo(self.org, self.email)
            waiting = await self.get('waiting', lists=True)
            labels = await self.get('labels', prefix='pm-')
            initiative = await self.client.get(self.path('LEADS'))
            return {
                'list': short_id in str(listed),
                'todo': short_id in str(todo),
                'waiting': short_id in str(waiting),
                'labels': bool(labels),
                'initiative': initiative.json()['tickets'] == 1,
            }

        names = ('list', 'todo', 'waiting', 'labels', 'initiative')
        self.assertEqual(await seen(), dict.fromkeys(names, True))
        await self.hide(short_id)
        self.assertEqual(await seen(), dict.fromkeys(names, False))
        # A direct link opens it.
        response = await self.client.get(self.url(short_id))
        self.assertEqual(response.status_code, 200, response.text)
        # The hidden filter lists only the hidden tickets.
        await self.ticket(initiative='LEADS')
        hidden = await self.get('', hidden='true', initiative='LEADS')
        self.assertEqual([t['short_id'] for t in hidden], [short_id])

    async def test_a_hidden_child_is_not_listed(self) -> None:
        parent = await self.ticket()
        child = await self.child(parent)
        await self.hide(child)
        relations = await self.get(f'{parent["short_id"]}/relations')
        self.assertEqual(relations['children'], [])

    async def test_done_does_not_wait_for_a_hidden_ticket(self) -> None:
        made = await self.ticket(initiative='LEADS')
        await self.hide(made['short_id'])
        response = await self.client.put(
            self.path('LEADS/status'), json={'status': 'done'}
        )
        self.assertEqual(response.status_code, 200, response.text)

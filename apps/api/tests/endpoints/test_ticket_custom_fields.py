"""Tests for ticket custom fields (``Ticket`` blueprints)."""

import typing
import uuid
from unittest import mock

import httpx

from apps.api.tests.endpoints import test_initiatives, test_person_tickets
from imbi.api.tickets import custom_fields
from imbi.common import models


class TicketCustomFieldTests(test_person_tickets.PersonTicketTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # Blueprints are global: a label of this test only keeps them
        # away from the tickets of other tests.
        self.label = f'cf-{self.team_id}'
        self.blueprints: list[str] = []
        self.addAsyncCleanup(self._delete_blueprints)
        await self.blueprint(
            'Incident',
            {
                'severity': {'type': 'string', 'enum': ['sev1', 'sev2']},
                'region': {'type': 'string', 'default': 'us-east-1'},
                'due_by': {'type': 'string', 'format': 'date'},
                'count': {'type': 'integer'},
            },
            required=['severity', 'region'],
            ticket_type=['bug'],
        )
        await self.blueprint(
            'Notes', {'reviewer': {'type': 'string', 'title': 'Reviewer'}}
        )

    async def blueprint(
        self,
        name: str,
        properties: dict[str, typing.Any],
        required: list[str] | None = None,
        ticket_type: list[str] | None = None,
    ) -> None:
        bp = models.Blueprint(
            name=f'{name} {self.label}',
            type='Ticket',
            filter={'ticket_type': ticket_type or [], 'label': [self.label]},
            json_schema=models.Schema.model_validate(
                {
                    'type': 'object',
                    'properties': properties,
                    'required': required or [],
                }
            ),
        )
        await self.graph.create(bp)
        self.blueprints.append(bp.id)

    async def _delete_blueprints(self) -> None:
        await self.graph.execute(
            'MATCH (b:Blueprint) WHERE b.id IN {ids} DETACH DELETE b'
            ' RETURN 1 AS ok',
            {'ids': self.blueprints},
            ['ok'],
        )

    async def make(self, **body: typing.Any) -> dict[str, typing.Any]:
        response = await self.create_person(labels=[self.label], **body)
        self.assertEqual(response.status_code, 201, response.text)
        return typing.cast(dict[str, typing.Any], response.json())

    async def test_create_needs_required_fields(self) -> None:
        response = await self.create_person(
            labels=[self.label],
            type='bug',
            custom_fields={'count': 'many', 'other': 1},
        )
        self.assertEqual(response.status_code, 422, response.text)
        detail = response.json()['detail']
        self.assertEqual(detail['error'], 'custom_fields_invalid')
        [missing] = detail['missing']
        self.assertEqual(missing['field'], 'severity')
        self.assertEqual(missing['enum'], ['sev1', 'sev2'])
        self.assertEqual(
            sorted(i['field'] for i in detail['invalid']), ['count', 'other']
        )

    async def test_create_fills_defaults_and_cleans_values(self) -> None:
        task = await self.make(
            type='bug',
            custom_fields={'severity': 'SEV1', 'due_by': '2026-12-01'},
        )
        self.assertEqual(
            task['custom_fields'],
            {
                'severity': 'sev1',
                'region': 'us-east-1',
                'due_by': '2026-12-01',
            },
        )
        # The Incident blueprint does not match a task: no field is
        # required, and its fields are unknown.
        task = await self.make(custom_fields={'reviewer': 'ann'})
        self.assertEqual(task['custom_fields'], {'reviewer': 'ann'})
        response = await self.create_person(
            labels=[self.label], custom_fields={'severity': 'sev1'}
        )
        self.assertEqual(response.status_code, 422, response.text)

    async def test_patch_checks_only_sent_fields(self) -> None:
        task = await self.make(
            type='bug', custom_fields={'severity': 'sev2', 'count': 3}
        )
        url = self.url(task['short_id'])
        # A type change hides the Incident fields; the values stay.
        response = await self.client.patch(
            url, json={'type': 'task', 'custom_fields': {'reviewer': 'ann'}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()['custom_fields'],
            {
                'severity': 'sev2',
                'region': 'us-east-1',
                'count': 3,
                'reviewer': 'ann',
            },
        )
        response = await self.client.patch(
            url, json={'custom_fields': {'count': 4}}
        )
        self.assertEqual(response.status_code, 422, response.text)
        # ``null`` clears one field, also a hidden one.
        response = await self.client.patch(
            url, json={'custom_fields': {'count': None, 'reviewer': None}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()['custom_fields'],
            {'severity': 'sev2', 'region': 'us-east-1'},
        )
        events = await self.store.events(task['id'], 0, 100)
        self.assertEqual(
            [e['type'] for e in events].count('custom_fields.changed'), 2
        )

    async def test_schema(self) -> None:
        response = await self.client.get(
            self.url('schema'), params={'type': 'bug', 'label': self.label}
        )
        self.assertEqual(response.status_code, 200, response.text)
        sections = response.json()['sections']
        self.assertEqual(
            [s['name'] for s in sections],
            [f'Incident {self.label}', f'Notes {self.label}'],
        )
        self.assertEqual(sections[0]['scope'], 'ticket')
        self.assertEqual(sections[0]['required'], ['severity', 'region'])
        response = await self.client.get(
            self.url('schema'), params={'label': self.label}
        )
        self.assertEqual(
            [s['name'] for s in response.json()['sections']],
            [f'Notes {self.label}'],
        )
        # The fields to filter on do not depend on the ticket.
        filterable = {f['field']: f for f in response.json()['filterable']}
        self.assertEqual(filterable['severity']['enum'], ['sev1', 'sev2'])
        self.assertEqual(filterable['reviewer']['title'], 'Reviewer')

    async def test_list_filter(self) -> None:
        a = await self.make(
            type='bug', custom_fields={'severity': 'sev1', 'count': 3}
        )
        b = await self.make(type='bug', custom_fields={'severity': 'sev2'})
        c = await self.make()

        async def found(*filters: str) -> list[str]:
            response = await self.client.get(
                self.url(), params=[('filter', f) for f in filters]
            )
            self.assertEqual(response.status_code, 200, response.text)
            return sorted(t['short_id'] for t in response.json())

        self.assertEqual(await found('severity:eq:sev1'), [a['short_id']])
        self.assertEqual(
            await found('severity:in:sev1,sev2'),
            sorted([a['short_id'], b['short_id']]),
        )
        self.assertEqual(await found('severity:ne:sev1'), [b['short_id']])
        self.assertEqual(await found('count:eq:3'), [a['short_id']])
        self.assertEqual(await found('severity:not_exists'), [c['short_id']])
        self.assertEqual(
            await found('severity:exists', 'count:not_exists'),
            [b['short_id']],
        )
        response = await self.client.get(
            self.url(), params={'filter': 'nope:eq:1'}
        )
        self.assertEqual(response.status_code, 400, response.text)

    async def test_summary_fields(self) -> None:
        await self.blueprint(
            'Delivery',
            {
                'stage': {
                    'type': 'string',
                    'title': 'Stage',
                    'x-ui': {
                        'summary': True,
                        'color-map': {'review': 'amber'},
                    },
                },
                'risk': {'type': 'string'},
            },
            ticket_type=['task'],
        )
        a = await self.make(
            custom_fields={'stage': 'review', 'risk': 'low', 'reviewer': 'x'}
        )
        # The Delivery blueprint stops matching b: its value stays,
        # hidden.
        b = await self.make(custom_fields={'stage': 'live'})
        response = await self.client.patch(
            self.url(b['short_id']),
            json={'type': 'bug', 'custom_fields': {'severity': 'sev1'}},
        )
        self.assertEqual(response.status_code, 200, response.text)
        c = await self.make()
        expected = [
            {
                'key': 'stage',
                'title': 'Stage',
                'value': 'review',
                'type': 'string',
                'format': None,
                'minimum': None,
                'maximum': None,
                'x-ui': {
                    'summary': True,
                    'color-map': {'review': 'amber'},
                    'editable': True,
                },
                'x-display': {},
            }
        ]
        wanted = {
            a['short_id']: expected,
            b['short_id']: [],
            c['short_id']: [],
        }

        reads = mock.Mock(wraps=custom_fields.all_blueprints)
        with mock.patch.object(custom_fields, 'all_blueprints', new=reads):
            response = await self.client.get(
                self.url(), params={'label': self.label}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                {t['short_id']: t['summary_fields'] for t in response.json()},
                wanted,
            )
            # The blueprints are read once for the page, not per ticket.
            self.assertEqual(reads.call_count, 1)

            response = await self.client.get(self.url('todo'))
            self.assertEqual(response.status_code, 200, response.text)
            todo = {
                t['short_id']: t['summary_fields']
                for t in response.json()['tickets']
            }
            self.assertEqual({k: todo[k] for k in wanted}, wanted)
            self.assertEqual(reads.call_count, 2)


class InitiativeFilterTests(test_initiatives.InitiativeTestCase):
    """A blueprint applies to the tickets of an initiative."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # Blueprints are global: a key of this test only.
        self.key = f'BF{uuid.uuid4().hex[:6]}'.upper()
        await self.made(key=self.key, name='Flow')
        self.blueprint = models.Blueprint(
            name=f'Flow {self.key}',
            type='Ticket',
            filter={'initiative': [self.key.lower()]},
            json_schema=models.Schema.model_validate(
                {
                    'type': 'object',
                    'properties': {
                        'design': {
                            'type': 'string',
                            'x-ui': {'summary': True},
                        }
                    },
                }
            ),
        )
        await self.graph.create(self.blueprint)
        self.addAsyncCleanup(self._delete_blueprint)

    async def _delete_blueprint(self) -> None:
        await self.graph.execute(
            'MATCH (b:Blueprint {{id: {id}}}) DETACH DELETE b RETURN 1 AS ok',
            {'id': self.blueprint.id},
            ['ok'],
        )

    async def ticket(self, **body: typing.Any) -> httpx.Response:
        return await self.client.post(
            self.url(),
            json={
                'assignee_kind': 'person',
                'title': 'A ticket',
                'description': 'Do it.',
            }
            | body,
        )

    async def design(self, short_id: str) -> int:
        """Set the design, and return the status code."""
        response = await self.client.patch(
            self.url(short_id), json={'custom_fields': {'design': 'Plan'}}
        )
        return response.status_code

    async def test_create(self) -> None:
        fields = {'design': 'Plan'}
        made = await self.ticket(initiative=self.key, custom_fields=fields)
        self.assertEqual(made.status_code, 201, made.text)
        self.assertEqual(made.json()['custom_fields'], fields)
        other = await self.ticket(custom_fields=fields)
        self.assertEqual(other.status_code, 422, other.text)
        self.assertEqual(
            other.json()['detail']['error'], 'custom_fields_invalid'
        )

    async def test_the_fields_follow_the_initiative(self) -> None:
        short_id = (await self.ticket()).json()['short_id']
        self.assertEqual(await self.design(short_id), 422)
        for key, status, shown in (
            (self.key, 200, ['design']),
            (None, 422, []),
        ):
            with self.subTest(key=key):
                response = await self.client.put(
                    self.url(f'{short_id}/initiative'),
                    json={'initiative': key},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(await self.design(short_id), status)
                listed = (await self.client.get(self.url())).json()
                (row,) = [t for t in listed if t['short_id'] == short_id]
                self.assertEqual(
                    [f['key'] for f in row['summary_fields']], shown
                )
                # The value stays.
                self.assertEqual(row['custom_fields'], {'design': 'Plan'})

    async def test_schema(self) -> None:
        for params, names in (
            ({'initiative': self.key.lower()}, [self.blueprint.name]),
            ({}, []),
        ):
            response = await self.client.get(self.url('schema'), params=params)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                [
                    s['name']
                    for s in response.json()['sections']
                    if s['name'] == self.blueprint.name
                ],
                names,
            )

    async def test_a_ticket_under_a_parent(self) -> None:
        """A new ticket gets the initiative of its parent."""
        store = self.store
        parent = (await self.ticket(initiative=self.key)).json()['short_id']
        for initiative, under, expected in (
            (None, parent, self.key),
            (self.key, None, self.key),
            ('NOPE', None, None),
            (None, None, None),
        ):
            with self.subTest(initiative=initiative, parent=under):
                found, _ = await store.initiative_for_new(
                    self.org, initiative=initiative, parent=under
                )
                self.assertEqual(found, expected)

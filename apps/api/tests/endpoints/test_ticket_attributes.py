"""Tests for ticket type, due date, labels, roles, and backlog rank."""

import typing
import unittest
import uuid
from unittest import mock

import httpx

from apps.api.tests.endpoints import test_person_tickets
from imbi.api.endpoints import tickets as tickets_api
from imbi.api.llm.dependencies import _get_anthropic_client
from imbi.api.tickets import store
from imbi.common.llm import AnthropicClient, CompletionResult
from imbi.common.prompts import system as system_prompts


class NormalizeLabelTests(unittest.TestCase):
    def test_normalize(self) -> None:
        for raw, want in [
            ('API', 'api'),
            ('api-', 'api'),
            (' Api ', 'api'),
            ('Front_End  work', 'front-end-work'),
            ('a--b', 'a-b'),
            ('--x.y--', 'x.y'),
            ('!!!', ''),
            ('Café', 'café'),
            ('été!', 'été'),
            ('日本語', '日本語'),
            ('का', 'का'),
            ('_x_', 'x'),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(store.normalize_label(raw), want)

    def test_normalize_labels_drops_repeats(self) -> None:
        self.assertEqual(
            store.normalize_labels(['API', 'api-', 'web']), ['api', 'web']
        )


class TicketAttributeTests(test_person_tickets.PersonTicketTestCase):
    async def make(self, **body: typing.Any) -> dict[str, typing.Any]:
        response = await self.create_person(**body)
        self.assertEqual(response.status_code, 201, response.text)
        return typing.cast(dict[str, typing.Any], response.json())

    async def rank(self, short_id: str, after: str | None) -> httpx.Response:
        return await self.client.post(
            self.url(f'{short_id}/rank'), json={'after': after}
        )

    async def backlog(self) -> list[str]:
        response = await self.client.get(
            self.url(), params={'group': 'queued'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return [t['short_id'] for t in response.json()]

    async def test_create_defaults(self) -> None:
        task = await self.make()
        self.assertEqual(task['type'], 'task')
        self.assertIsNone(task['due_date'])
        self.assertEqual(task['labels'], [])
        self.assertEqual(task['roles'], {})
        self.assertIsNone(task['backlog_rank'])

    async def test_create_normalizes_labels_and_roles(self) -> None:
        task = await self.make(
            type='bug',
            due_date='2026-12-01',
            labels=['API', 'api-', 'Front End'],
            roles={'Code Reviewer': self.member},
        )
        self.assertEqual(task['type'], 'bug')
        self.assertEqual(task['due_date'], '2026-12-01')
        self.assertEqual(task['labels'], ['api', 'front-end'])
        self.assertEqual(task['roles'], {'code-reviewer': self.member})

    async def test_create_refuses_bad_values(self) -> None:
        for body in (
            {'labels': ['!!!']},
            {'labels': ['x' * 51]},
            {'roles': {'QA': self.member, 'qa': self.email}},
            {'type': 'epic'},
        ):
            with self.subTest(body=body):
                response = await self.create_person(**body)
                self.assertEqual(response.status_code, 422, response.text)

    async def test_create_refuses_role_outside_org(self) -> None:
        response = await self.create_person(
            roles={'qa': 'stranger@example.com'}
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('stranger@example.com', response.text)

    async def test_update_checks_a_moved_role_person(self) -> None:
        # A person who left the org keeps a role that does not change,
        # but cannot take a different role.
        task = await self.make()
        await self.store.set_fields(
            self.org,
            task['short_id'],
            {'roles': {'reviewer': 'gone@example.com'}},
            store.Actor('human', self.email, 'web'),
        )
        url = self.url(task['short_id'])
        response = await self.client.patch(
            url, json={'roles': {'approver': 'gone@example.com'}}
        )
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.patch(
            url,
            json={
                'roles': {'reviewer': 'gone@example.com', 'qa': self.member}
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_update_refuses_roles_changed_after_the_check(self) -> None:
        # A role that was not checked must still be on the ticket when
        # the change is written.
        task = await self.make()
        with self.assertRaises(store.RolesChanged):
            await self.store.set_fields(
                self.org,
                task['short_id'],
                {'roles': {'reviewer': 'gone@example.com'}},
                store.Actor('human', self.email, 'web'),
                roles_read={'reviewer': 'gone@example.com'},
            )
        with mock.patch.object(
            self.store, 'set_fields', side_effect=store.RolesChanged('x')
        ):
            response = await self.client.patch(
                self.url(task['short_id']), json={'roles': {'qa': self.member}}
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'roles_changed')

    async def test_update_writes_one_event_per_change(self) -> None:
        task = await self.make(labels=['api'])
        response = await self.client.patch(
            self.url(task['short_id']),
            json={
                'type': 'feature',
                'due_date': '2027-01-02',
                'labels': ['API', 'Docs'],
                'roles': {'QA': self.member},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['type'], 'feature')
        self.assertEqual(body['labels'], ['api', 'docs'])
        self.assertEqual(body['roles'], {'qa': self.member})
        events = await self.store.events(task['id'], 0, 100)
        changes = {
            e['type']: e['payload']
            for e in events
            if e['type'].endswith('.changed')
        }
        self.assertEqual(
            changes['labels.changed'],
            {'from': ['api'], 'to': ['api', 'docs']},
        )
        self.assertEqual(
            changes['due_date.changed'], {'from': None, 'to': '2027-01-02'}
        )
        self.assertEqual(
            changes['type.changed'], {'from': 'task', 'to': 'feature'}
        )
        self.assertIn('roles.changed', changes)

    async def test_update_leaves_unsent_fields(self) -> None:
        task = await self.make(type='bug', due_date='2026-12-01')
        response = await self.client.patch(
            self.url(task['short_id']), json={'due_date': None}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['due_date'])
        self.assertEqual(response.json()['type'], 'bug')
        response = await self.client.patch(
            self.url(task['short_id']), json={'labels': None}
        )
        self.assertEqual(response.status_code, 422)

    async def test_update_needs_manage(self) -> None:
        task = await self.make()
        self.permissions.discard('ticket:manage')
        response = await self.client.patch(
            self.url(task['short_id']), json={'type': 'bug'}
        )
        self.assertEqual(response.status_code, 403)

    async def test_update_title_and_description(self) -> None:
        task = await self.make()
        response = await self.client.patch(
            self.url(task['short_id']),
            json={'title': 'Rotate both keys', 'description': 'Both.'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['title'], 'Rotate both keys')
        self.assertEqual(response.json()['description'], 'Both.')
        events = await self.store.events(task['id'], 0, 100)
        changes = {e['type']: e['payload'] for e in events}
        self.assertEqual(
            changes['title.changed'],
            {'from': 'Rotate the key', 'to': 'Rotate both keys'},
        )
        self.assertEqual(
            changes['description.changed'],
            {'from': 'Rotate the deploy key.', 'to': 'Both.'},
        )

    async def test_update_refuses_empty_text(self) -> None:
        task = await self.make()
        for body in (
            {'title': ''},
            {'title': '   '},
            {'title': 'a\x00b'},
            {'title': None},
            {'description': '\n '},
            {'description': None},
        ):
            with self.subTest(body=body):
                response = await self.client.patch(
                    self.url(task['short_id']), json=body
                )
                self.assertEqual(response.status_code, 422, response.text)

    async def test_owner_edits_text_without_manage(self) -> None:
        mine = await self.make()
        theirs = await self.make()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET owner = %s, assignee = %s'
                ' WHERE id = %s',
                ('other@example.com', None, theirs['id']),
            )
        self.permissions = {'ticket:read'}
        response = await self.client.patch(
            self.url(mine['short_id']), json={'title': 'Mine'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        for short_id, body in (
            (mine['short_id'], {'title': 'Mine', 'type': 'bug'}),
            (theirs['short_id'], {'title': 'Theirs'}),
        ):
            with self.subTest(short_id=short_id, body=body):
                response = await self.client.patch(
                    self.url(short_id), json=body
                )
                self.assertEqual(response.status_code, 403, response.text)
        self.permissions = {'ticket:manage'}
        response = await self.client.patch(
            self.url(theirs['short_id']), json={'title': 'Theirs'}
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_empty_update_needs_manage(self) -> None:
        task = await self.make()
        self.permissions = {'ticket:read'}
        response = await self.client.patch(self.url(task['short_id']), json={})
        self.assertEqual(response.status_code, 403, response.text)

    async def test_text_edit_rechecks_the_party_under_the_lock(self) -> None:
        task = await self.make()
        self.permissions = {'ticket:read'}
        stale = await self.store.get(self.org, task['short_id'])
        # The owner changes after the request read the ticket.
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET owner = %s, assignee = %s'
                ' WHERE id = %s',
                ('other@example.com', None, task['id']),
            )
        with mock.patch.object(
            tickets_api, '_get_task', mock.AsyncMock(return_value=stale)
        ):
            response = await self.client.patch(
                self.url(task['short_id']), json={'title': 'Mine'}
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_changed')

    async def test_agent_ticket_text_changes_until_claimed(self) -> None:
        await self.make_agent()
        response = await self.create_task()
        self.assertEqual(response.status_code, 201, response.text)
        task = response.json()
        self.assertEqual(task['status'], 'queued')
        response = await self.client.patch(
            self.url(task['short_id']), json={'description': 'Narrower.'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        # A runner claim leaves the ticket queued until its session opens.
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO harness.chains (root_ticket_id, organization_id)'
                ' VALUES (%s, %s)',
                (task['id'], self.org),
            )
            await conn.execute(
                'INSERT INTO harness.claims'
                ' (ticket_id, attempt, chain_id, runner_id)'
                ' VALUES (%s, 1, %s, %s)',
                (task['id'], task['id'], uuid.uuid4()),
            )
        response = await self.client.patch(
            self.url(task['short_id']), json={'description': 'Wider.'}
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_claimed')
        # Unchanged text does not stop the other fields.
        response = await self.client.patch(
            self.url(task['short_id']),
            json={'description': 'Narrower.', 'type': 'feature'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['type'], 'feature')
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'running' WHERE id = %s",
                (task['id'],),
            )
        response = await self.client.patch(
            self.url(task['short_id']), json={'description': 'Wider.'}
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_claimed')
        # The other fields still change.
        response = await self.client.patch(
            self.url(task['short_id']), json={'type': 'bug'}
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_team_set_cleared_and_filtered(self) -> None:
        team = {'id': self.team_id, 'slug': self.team_id, 'name': 'Ops'}
        a = await self.make(team=self.team_id)
        self.assertEqual(a['team'], team)
        b = await self.make()
        self.assertIsNone(b['team'])
        response = await self.client.get(
            self.url(), params={'team': self.team_id}
        )
        self.assertEqual(
            [t['short_id'] for t in response.json()], [a['short_id']]
        )
        response = await self.client.patch(
            self.url(b['short_id']), json={'team': self.team_id}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['team'], team)
        response = await self.client.patch(
            self.url(a['short_id']), json={'team': None}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['team'])
        events = await self.store.events(a['id'], 0, 100)
        self.assertEqual(
            [e['payload'] for e in events if e['type'] == 'team.changed'],
            [{'from': self.team_id, 'to': None}],
        )

    async def test_team_is_read_from_the_graph(self) -> None:
        task = await self.make(team=self.team_id)
        new_slug = f'renamed-{self.team_id}'
        await self.graph.execute(
            'MATCH (t:Team {{id: {id}}})'
            " SET t.slug = {slug}, t.name = 'Platform' RETURN t.id AS id",
            {'id': self.team_id, 'slug': new_slug},
            ['id'],
        )
        response = await self.client.get(self.url(task['short_id']))
        self.assertEqual(
            response.json()['team'],
            {'id': self.team_id, 'slug': new_slug, 'name': 'Platform'},
        )
        response = await self.client.get(self.url(), params={'team': new_slug})
        [found] = response.json()
        self.assertEqual(found['short_id'], task['short_id'])
        self.assertEqual(found['team']['name'], 'Platform')
        response = await self.client.get(
            self.url(), params={'team': self.team_id}
        )
        self.assertEqual(response.json(), [])
        response = await self.client.get(
            self.url('counts'), params={'team': 'no-such-team'}
        )
        self.assertEqual(sum(response.json().values()), 0)
        # A deleted team node gives no team.
        await self.graph.execute(
            'MATCH (t:Team {{id: {id}}}) DETACH DELETE t RETURN 1 AS ok',
            {'id': self.team_id},
            ['ok'],
        )
        response = await self.client.get(self.url(task['short_id']))
        self.assertIsNone(response.json()['team'])

    async def test_team_must_be_in_the_org(self) -> None:
        await self.graph.execute(
            'MATCH (o:Organization {{slug: {org}}})'
            ' CREATE (:Team {{id: {slug}, slug: {slug}, name: {slug}}})'
            '-[:BELONGS_TO]->(o) RETURN o.id AS id',
            {'org': self.other_org, 'slug': f'other-{self.team_id}'},
            ['id'],
        )
        task = await self.make()
        for slug in ('no-such-team', f'other-{self.team_id}'):
            with self.subTest(slug=slug):
                response = await self.create_person(team=slug)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(
                    response.json()['detail']['error'], 'team_not_found'
                )
                response = await self.client.patch(
                    self.url(task['short_id']), json={'team': slug}
                )
                self.assertEqual(response.status_code, 422, response.text)

    async def test_label_filter_and_suggestions(self) -> None:
        a = await self.make(labels=['api', 'web'])
        await self.make(labels=['api'])
        for _ in range(3):
            await self.make(labels=['api-docs'])
        response = await self.client.get(
            self.url(), params=[('label', 'API'), ('label', 'web')]
        )
        self.assertEqual(
            [t['short_id'] for t in response.json()], [a['short_id']]
        )
        response = await self.client.get(
            self.url('labels'), params={'q': 'API'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        # The exact match comes first, also when it is used less.
        self.assertEqual(
            response.json(),
            [{'name': 'api', 'count': 2}, {'name': 'api-docs', 'count': 3}],
        )
        response = await self.client.get(
            self.url('labels'), params={'q': 'api', 'limit': 1}
        )
        self.assertEqual(response.json(), [{'name': 'api', 'count': 2}])

    async def test_rank_orders_the_backlog(self) -> None:
        t1 = (await self.make())['short_id']
        t2 = (await self.make())['short_id']
        t3 = (await self.make())['short_id']
        # Unranked: newest first.
        self.assertEqual(await self.backlog(), [t3, t2, t1])
        response = await self.rank(t1, None)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(await self.backlog(), [t1, t3, t2])
        # After an unranked ticket: the ones down to it get ranks too.
        response = await self.rank(t3, t2)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(await self.backlog(), [t1, t2, t3])
        response = await self.rank(t3, t1)
        self.assertEqual(await self.backlog(), [t1, t3, t2])
        events = await self.store.events(response.json()['id'], 0, 100)
        self.assertEqual(events[-1]['type'], 'rank.changed')
        self.assertEqual(events[-1]['payload']['after'], t1)

    async def test_unrank_undoes_a_rank(self) -> None:
        t1 = (await self.make())['short_id']
        t2 = (await self.make())['short_id']
        await self.rank(t1, None)
        self.assertEqual(await self.backlog(), [t1, t2])
        response = await self.client.delete(self.url(f'{t1}/rank'))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['backlog_rank'])
        self.assertEqual(await self.backlog(), [t2, t1])
        events = await self.store.events(response.json()['id'], 0, 100)
        self.assertEqual(events[-1]['type'], 'rank.changed')
        self.assertIsNone(events[-1]['payload']['to'])
        # Again: nothing to undo, no event.
        response = await self.client.delete(self.url(f'{t1}/rank'))
        self.assertEqual(response.status_code, 200, response.text)
        again = await self.store.events(response.json()['id'], 0, 100)
        self.assertEqual(len(again), len(events))

    async def test_rank_renumbers_when_ranks_meet(self) -> None:
        t1 = (await self.make())['short_id']
        t2 = (await self.make())['short_id']
        t3 = (await self.make())['short_id']
        await self.rank(t1, None)
        await self.rank(t2, t1)
        await self.rank(t3, t2)
        # Each move halves the gap after t1, until a renumber.
        for _ in range(40):
            await self.rank(t3, t1)
            await self.rank(t2, t1)
        self.assertEqual(await self.backlog(), [t1, t2, t3])

    async def test_rank_renumber_moves_the_ticket(self) -> None:
        # The renumber must not change the stored rank of the moved
        # ticket to the rank that it then computes for it.
        a, b, c, d = [(await self.make())['short_id'] for _ in range(4)]
        async with self.pool.connection() as conn:
            for short_id, rank in ((a, 0), (b, 2**-31), (c, 2**-30)):
                await conn.execute(
                    'UPDATE tickets.tickets SET backlog_rank = %s'
                    ' WHERE organization_id = %s AND short_id = %s',
                    (rank, self.org, short_id),
                )
            await conn.execute(
                'UPDATE tickets.tickets SET backlog_rank = 1.5'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, d),
            )
        response = await self.rank(d, a)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(await self.backlog(), [a, d, b, c])
        # The event shows the move in the new numbers: last to second.
        events = await self.store.events(response.json()['id'], 0, 100)
        self.assertEqual(events[-1]['type'], 'rank.changed')
        self.assertEqual(
            (events[-1]['payload']['from'], events[-1]['payload']['to']),
            (4, 1.5),
        )

    async def test_rank_renumber_in_place_returns_new_rank(self) -> None:
        # The renumber gives b the rank that the move computes, so no
        # event is written, but the response shows the stored rank.
        a, b, c = [(await self.make())['short_id'] for _ in range(3)]
        async with self.pool.connection() as conn:
            for short_id, rank in ((a, 0), (b, 2**-31), (c, 2**-30)):
                await conn.execute(
                    'UPDATE tickets.tickets SET backlog_rank = %s'
                    ' WHERE organization_id = %s AND short_id = %s',
                    (rank, self.org, short_id),
                )
        response = await self.rank(b, a)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['backlog_rank'], 2)
        events = await self.store.events(response.json()['id'], 0, 100)
        self.assertNotIn('rank.changed', [e['type'] for e in events])

    async def test_rank_after_unknown_ticket(self) -> None:
        task = await self.make()
        response = await self.rank(task['short_id'], 'T-999')
        self.assertEqual(response.status_code, 422)
        response = await self.rank(task['short_id'], task['short_id'])
        self.assertEqual(response.status_code, 422)
        response = await self.rank('T-999', None)
        self.assertEqual(response.status_code, 404)


class SubjectFromTests(unittest.TestCase):
    def test_first_line_without_links(self) -> None:
        self.assertEqual(
            tickets_api.subject_from(
                'Fix the crash https://sentry.io/issues/1\nmore'
            ),
            'Fix the crash',
        )
        self.assertEqual(
            tickets_api.subject_from('https://x.y/z'), 'Work from a link'
        )
        self.assertEqual(len(tickets_api.subject_from('x' * 200)), 96)


class TicketSubjectTests(test_person_tickets.PersonTicketTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.anthropic = mock.MagicMock(spec=AnthropicClient)
        self.test_app.dependency_overrides[_get_anthropic_client] = lambda: (
            self.anthropic
        )
        self.addCleanup(
            self.test_app.dependency_overrides.pop, _get_anthropic_client
        )

    async def suggest(self, description: str) -> httpx.Response:
        return await self.client.post(
            self.url('subject'), json={'description': description}
        )

    async def test_uses_the_model_answer(self) -> None:
        self.anthropic.complete_json = mock.AsyncMock(
            return_value=CompletionResult(
                data=tickets_api.TicketSubject(
                    subject='Handle a null owner team in the deployments list'
                ),
                degraded=False,
            )
        )
        response = await self.suggest('The deployments list returns 500.')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'subject': 'Handle a null owner team in the deployments list',
                'degraded': False,
            },
        )
        call = self.anthropic.complete_json.call_args
        self.assertEqual(call.args[0], 'The deployments list returns 500.')
        # Not seeded in the test graph: the packaged prompt.
        self.assertTrue(
            call.kwargs['system'].startswith(
                system_prompts.TICKET_SUBJECT.text()
            )
        )
        self.assertIn('JSON object', call.kwargs['system'])

    async def test_sends_only_the_start_of_a_long_description(self) -> None:
        self.anthropic.complete_json = mock.AsyncMock(
            return_value=CompletionResult(
                data=tickets_api.TicketSubject(subject='Build the map site'),
                degraded=False,
            )
        )
        response = await self.suggest('Build it\n' + 'x' * 30_000)
        self.assertEqual(response.status_code, 200, response.text)
        sent = self.anthropic.complete_json.call_args.args[0]
        self.assertEqual(len(sent), tickets_api.SUBJECT_INPUT_LENGTH)

    async def test_falls_back_to_the_first_line(self) -> None:
        async def degraded(
            *_args: typing.Any, fallback: typing.Any, **_kwargs: typing.Any
        ) -> CompletionResult[typing.Any]:
            return CompletionResult(data=fallback, degraded=True)

        self.anthropic.complete_json = mock.AsyncMock(side_effect=degraded)
        response = await self.suggest('Rotate the key\nIt expires soon.')
        self.assertEqual(
            response.json(), {'subject': 'Rotate the key', 'degraded': True}
        )

    async def test_no_model_reads_no_prompt(self) -> None:
        self.anthropic.available = False
        with mock.patch.object(system_prompts, 'load_system_prompt') as load:
            response = await self.suggest('Rotate the key\nIt expires.')
        self.assertEqual(
            response.json(), {'subject': 'Rotate the key', 'degraded': True}
        )
        load.assert_not_called()
        self.anthropic.complete_json.assert_not_called()

    async def test_needs_create(self) -> None:
        self.permissions.discard('ticket:create')
        response = await self.suggest('x')
        self.assertEqual(response.status_code, 403)

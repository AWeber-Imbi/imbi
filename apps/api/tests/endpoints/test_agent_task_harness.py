"""Tests for the harness-facing agent task endpoints (ADR 0020).

These run against the live Postgres that ``root:services`` boots, like
:mod:`apps.api.tests.endpoints.test_agent_tasks`. The caller is the
service account of the agent, unless a test says otherwise.
"""

import datetime
import decimal
import typing
import unittest
import uuid
from unittest import mock

import httpx
import orjson
from psycopg.types import json as pg_json

from apps.api.tests.endpoints import test_agent_tasks
from imbi.api import agent_requests, model_calls, models, scoring, tickets
from imbi.api.auth import permissions
from imbi.api.endpoints import ticket_harness
from imbi.api.graph_sql import props_template
from imbi.api.tickets import sweeper
from imbi.common import valkey
from imbi.common.llm import resolve as llm_resolve


def new_id() -> str:
    """Return a new event id."""
    return str(uuid.uuid4())


class HarnessTestCase(test_agent_tasks.AgentTaskTestCase):
    """Fixtures: an agent, its task ``T-1``, and its service account."""

    agent_settings: typing.ClassVar[dict[str, typing.Any]] = {
        'task_budget': '1'
    }

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.agent_id = await self.make_agent(settings=self.agent_settings)
        self.task = (await self.create_task()).json()
        self.user_auth = self.test_app.dependency_overrides[
            permissions.get_current_user
        ]
        (account,) = await self.service_accounts(self.agent_id)
        self.account = models.ServiceAccount(
            id=account['id'], slug=account['slug'], display_name='Triage Bot'
        )
        self.act_as(self.account)

    def act_as(self, account: models.ServiceAccount) -> None:
        """Authenticate as ``account``, with no permissions."""

        async def service_account() -> permissions.AuthContext:
            return permissions.AuthContext(
                service_account=account, auth_method='client_credentials'
            )

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            service_account
        )

    def act_as_user(self) -> None:
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            self.user_auth
        )

    async def post(
        self, path: str, body: typing.Any = None, short_id: str = 'T-1'
    ) -> httpx.Response:
        return await self.client.post(
            self.url(f'{short_id}/{path}'), json=body
        )

    async def open_session(
        self, key: str = 's-1', short_id: str = 'T-1'
    ) -> dict[str, typing.Any]:
        response = await self.post(
            'sessions',
            {'session_key': key, 'harness_instance': 'h-1'},
            short_id,
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def as_user(
        self, method: str, path: str, **kwargs: typing.Any
    ) -> httpx.Response:
        """Make one request as the person who owns the task."""
        self.act_as_user()
        try:
            return await self.client.request(method, self.url(path), **kwargs)
        finally:
            self.act_as(self.account)

    async def events(
        self, short_id: str = 'T-1'
    ) -> list[dict[str, typing.Any]]:
        response = await self.as_user('GET', f'{short_id}/events')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def task_row(self, short_id: str = 'T-1') -> dict[str, typing.Any]:
        task = await self.store.get(self.org, short_id)
        assert task is not None
        return task

    async def make_model(
        self,
        slug: str,
        model_id: str,
        org: str | None = None,
        *,
        provider: str | None = None,
        **prices: typing.Any,
    ) -> str:
        """Add a model to the catalog of ``org`` (default: the task's);
        return its id. ``provider`` is the id of its AI provider."""
        org = org or self.org
        props: dict[str, typing.Any] = {
            'id': f'{org}-{slug}',
            'org_id': org,
            'slug': slug,
            'name': slug,
            'model_id': model_id,
            'input_cost_per_million': '3',
            'output_cost_per_million': '15',
            'cache_read_cost_per_million': '0.3',
            'cache_write_cost_per_million': '3.75',
        }
        props.update(prices)
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org_id}}})'
            f' CREATE (m:AIModel {props_template(props)})'
            ' CREATE (m)-[:BELONGS_TO]->(o) RETURN m.id AS id',
            props,
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (m:AIModel {{id: {id}}}) DETACH DELETE m RETURN 1 AS ok',
            {'id': props['id']},
            ['ok'],
        )
        if provider is not None:
            await self.graph.execute(
                'MATCH (m:AIModel {{id: {id}}}), (p:AIProvider {{id: {p}}})'
                ' CREATE (m)-[:SERVED_BY]->(p) RETURN m.id AS id',
                {'id': props['id'], 'p': provider},
                ['id'],
            )
        return str(props['id'])

    async def make_provider(
        self,
        slug: str,
        driver: str = 'anthropic',
        org: str | None = None,
        **props: typing.Any,
    ) -> str:
        """Add an AI provider to the catalog of ``org`` (default: the
        task's); return its id."""
        org = org or self.org
        values: dict[str, typing.Any] = {
            'id': f'{org}-{slug}',
            'org_id': org,
            'slug': slug,
            'name': slug,
            'driver': driver,
            'enabled': True,
            **props,
        }
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org_id}}})'
            f' CREATE (p:AIProvider {props_template(values)})'
            ' CREATE (p)-[:BELONGS_TO]->(o) RETURN p.id AS id',
            values,
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (p:AIProvider {{id: {id}}}) DETACH DELETE p RETURN 1 AS ok',
            {'id': values['id']},
            ['ok'],
        )
        return str(values['id'])

    async def set_org_default(
        self, model: str | None, org: str | None = None
    ) -> None:
        """Make ``model`` the default model of ``org`` (default: the
        task's); ``None`` removes the default."""
        org = org or self.org
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})-[d:USES_DEFAULT_MODEL]->()'
            ' DELETE d RETURN 1 AS ok',
            {'org': org},
            ['ok'],
        )
        if model is not None:
            await self.graph.execute(
                'MATCH (o:Organization {{id: {org}}}),'
                ' (m:AIModel {{id: {model}}})'
                ' CREATE (o)-[:USES_DEFAULT_MODEL]->(m) RETURN 1 AS ok',
                {'org': org, 'model': model},
                ['ok'],
            )


class AccessTests(HarnessTestCase):
    async def routes(self) -> list[tuple[str, typing.Any]]:
        session_id = str(uuid.uuid4())
        return [
            ('sessions', {'session_key': 'k'}),
            (f'sessions/{session_id}/heartbeat', None),
            (f'sessions/{session_id}/close', {'reason': 'done'}),
            ('events', {'events': [{'event_id': new_id(), 'type': 'turn'}]}),
            ('usage', {'idempotency_key': 'u', 'model_id': 'm'}),
            ('requests', {'kind': 'feedback', 'title': 'Which one?'}),
            ('outcome', {'outcome': 'done_acted'}),
        ]

    async def test_people_are_refused(self) -> None:
        self.act_as_user()
        for path, body in await self.routes():
            with self.subTest(path=path):
                response = await self.post(path, body)
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(
                    response.json()['detail']['error'], 'agent_task_forbidden'
                )

    async def test_other_agent_is_refused(self) -> None:
        other_id = await self.make_agent('other', name='Other Bot')
        self.act_as_user()
        response = await self.create_task(agent_slug='other')
        self.assertEqual(response.status_code, 201, response.text)
        (account,) = await self.service_accounts(other_id)
        self.act_as(
            models.ServiceAccount(
                id=account['id'], slug=account['slug'], display_name='Other'
            )
        )
        for path, body in await self.routes():
            with self.subTest(path=path):
                response = await self.post(path, body)
                self.assertEqual(response.status_code, 403, response.text)
        # It can work its own task.
        response = await self.post('sessions', {'session_key': 'k'}, 'T-2')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual((await self.task_row())['last_seq'], 1)

    async def test_service_account_needs_membership(self) -> None:
        await self.graph.execute(
            'MATCH (s:ServiceAccount {{id: {id}}})-[m:MEMBER_OF]->()'
            ' DELETE m RETURN 1 AS ok',
            {'id': self.account.id},
            ['ok'],
        )
        response = await self.post('sessions', {'session_key': 'k'})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'organization_forbidden'
        )

    async def test_own_service_account_reads_its_task(self) -> None:
        response = await self.client.get(self.url('T-1'))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['id'], self.task['id'])
        response = await self.client.get(self.url('T-1/events'))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [e['type'] for e in response.json()], ['ticket.created']
        )
        # It still cannot list the tasks of the organization.
        response = await self.client.get(self.url())
        self.assertEqual(response.status_code, 403, response.text)

    async def test_others_need_the_read_permission(self) -> None:
        other_id = await self.make_agent('other', name='Other Bot')
        self.act_as_user()
        await self.create_task(agent_slug='other')
        (account,) = await self.service_accounts(other_id)
        self.act_as(
            models.ServiceAccount(
                id=account['id'], slug=account['slug'], display_name='Other'
            )
        )
        for path in ('T-1', 'T-1/events'):
            with self.subTest(path=path):
                response = await self.client.get(self.url(path))
                self.assertEqual(response.status_code, 403, response.text)
        self.act_as_user()
        self.permissions = set(test_agent_tasks.ALL_PERMISSIONS) - {
            'ticket:read'
        }
        for path in ('T-1', 'T-1/events'):
            with self.subTest(path=path):
                response = await self.client.get(self.url(path))
                self.assertEqual(response.status_code, 403, response.text)
                self.assertIn('ticket:read', response.text)

    async def test_unknown_task_is_404(self) -> None:
        response = await self.post('sessions', {'session_key': 'k'}, 'T-9')
        self.assertEqual(response.status_code, 404, response.text)


class SessionTests(HarnessTestCase):
    async def test_open_is_idempotent_and_starts_the_task(self) -> None:
        first = await self.open_session()
        self.assertEqual(first['session']['session_key'], 's-1')
        self.assertEqual(first['session']['harness_instance'], 'h-1')
        self.assertEqual(first['task']['status'], 'running')
        self.assertEqual(first['task']['last_seq'], 3)
        repeat = await self.post('sessions', {'session_key': 's-1'})
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()['session'], first['session'])
        second = await self.open_session('s-2')
        self.assertNotEqual(second['session']['id'], first['session']['id'])
        events = await self.events()
        self.assertEqual(
            [e['type'] for e in events],
            [
                'ticket.created',
                'session.opened',
                'state.changed',
                'session.opened',
            ],
        )
        opened = events[1]
        self.assertEqual(opened['actor_kind'], 'agent')
        self.assertEqual(opened['actor_id'], self.agent_id)
        self.assertEqual(opened['channel'], 'harness')
        self.assertEqual(opened['session_id'], first['session']['id'])
        self.assertEqual(
            events[2]['payload'],
            {'from': 'queued', 'to': 'running', 'reason': 'session_opened'},
        )

    async def test_open_refuses_closed_and_cancelled_tasks(self) -> None:
        await self.open_session()
        response = await self.as_user('POST', 'T-1/cancel')
        self.assertEqual(response.json()['control'], 'cancel')
        response = await self.post('sessions', {'session_key': 's-2'})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'task_cancelled')
        await self.post('outcome', {'outcome': 'done_acted'})
        response = await self.post('sessions', {'session_key': 's-1'})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'task_closed')

    async def test_heartbeat_returns_control_seq_and_budget(self) -> None:
        session = (await self.open_session())['session']
        path = f'sessions/{session["id"]}/heartbeat'
        response = await self.post(path)
        self.assertEqual(response.status_code, 200, response.text)
        state = response.json()
        self.assertEqual(state['control'], 'run')
        self.assertEqual(state['status'], 'running')
        self.assertEqual(state['last_seq'], 3)
        self.assertEqual(float(state['budget_remaining']), 1)
        await self.as_user('POST', 'T-1/pause')
        state = (await self.post(path)).json()
        self.assertEqual(state['control'], 'pause')
        self.assertEqual(state['last_seq'], 4)
        sessions = await self.sessions()
        self.assertIsNotNone(sessions[0]['heartbeat_at'])

    async def test_resume_runs_a_paused_task_with_a_session(self) -> None:
        await self.as_user('POST', 'T-1/pause')
        self.assertEqual((await self.task_row())['status'], 'paused')
        await self.open_session()
        self.assertEqual((await self.task_row())['status'], 'paused')
        response = await self.as_user('POST', 'T-1/resume')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'running')
        changed = [
            e for e in await self.events() if e['type'] == 'state.changed'
        ]
        self.assertEqual(
            changed[-1]['payload'],
            {'from': 'paused', 'to': 'running', 'reason': 'control_changed'},
        )

    async def test_cancel_reason_tells_if_a_session_was_open(self) -> None:
        session = (await self.open_session())['session']
        await self.as_user('POST', 'T-1/cancel')
        path = f'sessions/{session["id"]}/close'
        response = await self.post(path, {'reason': 'cancelled'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['outcome'], 'cancelled_by_human')
        self.assertEqual(
            response.json()['outcome_reason'],
            tickets.store.CANCELLED_WITH_SESSION,
        )

    async def test_cancel_with_a_reason_keeps_it(self) -> None:
        """A system cancel (an ended step) names its cause, with and
        without an open session."""
        actor = tickets.Actor('system', 'imbi-workflows-reconciler', 'api')
        session = (await self.open_session())['session']
        await self.store.set_control(
            self.org, 'T-1', 'cancel', actor, tickets.store.STEP_ENDED
        )
        path = f'sessions/{session["id"]}/close'
        response = await self.post(path, {'reason': 'cancelled'})
        self.assertEqual(
            response.json()['outcome_reason'], tickets.store.STEP_ENDED
        )
        self.act_as_user()
        await self.create_task()
        task = await self.store.set_control(
            self.org, 'T-2', 'cancel', actor, tickets.store.STEP_ENDED
        )
        self.assertEqual(task['status'], 'closed')
        self.assertEqual(task['outcome_reason'], tickets.store.STEP_ENDED)

    async def test_heartbeat_needs_an_open_session(self) -> None:
        session = (await self.open_session())['session']
        response = await self.post(f'sessions/{uuid.uuid4()}/heartbeat')
        self.assertEqual(response.status_code, 404, response.text)
        await self.post(f'sessions/{session["id"]}/close', {'reason': 'x'})
        response = await self.post(f'sessions/{session["id"]}/heartbeat')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'session_closed')

    async def test_close_follows_the_control_value(self) -> None:
        cases = [
            (None, 'queued', None),
            ('pause', 'paused', None),
            ('cancel', 'closed', 'cancelled_by_human'),
        ]
        for index, (action, status, outcome) in enumerate(cases, start=1):
            with self.subTest(action=action):
                short_id = f'T-{index}'
                if index > 1:
                    self.act_as_user()
                    await self.create_task()
                    self.act_as(self.account)
                session = (await self.open_session(short_id=short_id))[
                    'session'
                ]
                if action:
                    await self.as_user('POST', f'{short_id}/{action}')
                path = f'sessions/{session["id"]}/close'
                response = await self.post(path, {'reason': 'done'}, short_id)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()['status'], status)
                self.assertEqual(response.json()['outcome'], outcome)
                closed = [
                    e
                    for e in await self.events(short_id)
                    if e['type'] == 'session.closed'
                ]
                self.assertEqual(len(closed), 1)
                self.assertEqual(closed[0]['payload']['reason'], 'done')
        # Closing a closed session changes nothing.
        last_seq = (await self.task_row())['last_seq']
        sessions = await self.sessions()
        response = await self.post(
            f'sessions/{sessions[0]["id"]}/close', {'reason': 'again'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['last_seq'], last_seq)

    async def sessions(
        self, short_id: str = 'T-1'
    ) -> list[dict[str, typing.Any]]:
        task = await self.task_row(short_id)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT id, heartbeat_at FROM tickets.sessions'
                ' WHERE ticket_id = %s ORDER BY opened_at',
                (task['id'],),
            )
            return [
                {'id': str(row[0]), 'heartbeat_at': row[1]}
                for row in await cursor.fetchall()
            ]


class TimeoutTests(HarnessTestCase):
    agent_settings: typing.ClassVar[dict[str, typing.Any]] = {
        'task_timeout_seconds': 60
    }

    async def test_heartbeat_closes_a_task_past_its_timeout(self) -> None:
        await self.without_review()
        session = (await self.open_session())['session']
        path = f'sessions/{session["id"]}/heartbeat'
        self.assertEqual((await self.post(path)).json()['status'], 'running')
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.sessions'
                " SET opened_at = NOW() - INTERVAL '2 minutes'"
                ' WHERE id = %s',
                (uuid.UUID(session['id']),),
            )
        response = await self.post(path)
        self.assertEqual(response.status_code, 200, response.text)
        state = response.json()
        self.assertEqual(state['status'], 'closed')
        self.assertEqual(state['outcome'], 'exceeded_ceiling')
        self.assertEqual(state['outcome_reason'], 'task_timeout')
        events = await self.events()
        self.assertEqual(
            [e['type'] for e in events[-3:]],
            ['session.closed', 'state.changed', 'outcome.set'],
        )
        self.assertEqual(events[-1]['actor_kind'], 'system')
        response = await self.post(path)
        self.assertEqual(response.status_code, 409, response.text)


class ConcurrencyTests(HarnessTestCase):
    agent_settings: typing.ClassVar[dict[str, typing.Any]] = {
        'max_concurrent_tasks': 1
    }

    async def test_open_sessions_are_capped_per_agent(self) -> None:
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        session = (await self.open_session())['session']
        response = await self.post('sessions', {'session_key': 'b'}, 'T-2')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'concurrency_limit'
        )
        # A repeat of an open session is not a new session.
        response = await self.post('sessions', {'session_key': 's-1'})
        self.assertEqual(response.status_code, 200, response.text)
        # A new session on a running task is not a new concurrent task.
        response = await self.post('sessions', {'session_key': 's-2'})
        self.assertEqual(response.status_code, 201, response.text)
        await self.post(
            f'sessions/{response.json()["session"]["id"]}/close',
            {'reason': 'x'},
        )
        await self.post(f'sessions/{session["id"]}/close', {'reason': 'x'})
        response = await self.post('sessions', {'session_key': 'b'}, 'T-2')
        self.assertEqual(response.status_code, 201, response.text)

    async def make_child(self, child: str, parent: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets AS c'
                ' SET chain_id = COALESCE(p.chain_id, p.id),'
                " parent_id = p.id, origin_kind = 'ticket'"
                ' FROM tickets.tickets AS p'
                ' WHERE p.short_id = %s AND c.short_id = %s'
                ' AND p.organization_id = c.organization_id',
                (parent, child),
            )

    async def test_a_child_of_the_same_agent_gets_a_place(self) -> None:
        # A parent that waits for its child keeps its session open. A
        # child of the same agent, in the parent's chain, still opens
        # its session; a task of another chain does not.
        self.act_as_user()
        await self.create_task()
        await self.create_task()
        self.act_as(self.account)
        await self.open_session()
        await self.make_child('T-2', 'T-1')
        response = await self.post('sessions', {'session_key': 'c'}, 'T-2')
        self.assertEqual(response.status_code, 201, response.text)
        # The child holds the place, but a new session on the running
        # parent (a harness restart) is not a new concurrent task.
        response = await self.post('sessions', {'session_key': 'e'}, 'T-1')
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.post('sessions', {'session_key': 'd'}, 'T-3')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'concurrency_limit'
        )

    async def test_a_workflow_step_under_a_running_parent_counts_it(
        self,
    ) -> None:
        # The task of an agent step with parent_ticket is under the
        # parent, but the parent does not wait for it: the parent's
        # session holds its place.
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        await self.open_session()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets AS c SET parent_id = p.id,'
                ' origin = c.origin || %s FROM tickets.tickets AS p'
                " WHERE p.short_id = 'T-1' AND c.short_id = 'T-2'"
                ' AND p.organization_id = c.organization_id',
                (pg_json.Jsonb({'workflow_run_id': str(uuid.uuid4())}),),
            )
        response = await self.post('sessions', {'session_key': 'b'}, 'T-2')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'concurrency_limit'
        )

    async def test_a_swarm_project_run_under_its_planner_counts_it(
        self,
    ) -> None:
        # A swarm planner does not wait for its project runs: the
        # planner's open session holds its place.
        self.act_as_user()
        await self.create_task()
        await self.create_task()
        self.act_as(self.account)
        await self.open_session()
        await self.make_child('T-2', 'T-1')
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET origin_kind = 'swarm_run'"
                " WHERE short_id = 'T-2'"
            )
        response = await self.post('sessions', {'session_key': 'b'}, 'T-2')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'concurrency_limit'
        )

    async def test_siblings_of_one_chain_count(self) -> None:
        # Ancestors hold no place, but siblings and their descendants
        # do: one chain cannot pass max_concurrent_tasks.
        self.act_as_user()
        for _ in range(3):
            await self.create_task()
        self.act_as(self.account)
        await self.open_session()
        for child in ('T-2', 'T-3'):
            await self.make_child(child, 'T-1')
        await self.make_child('T-4', 'T-2')
        response = await self.post('sessions', {'session_key': 'b'}, 'T-2')
        self.assertEqual(response.status_code, 201, response.text)
        # A grandchild waits for no place that its ancestors hold.
        response = await self.post('sessions', {'session_key': 'c'}, 'T-4')
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.post('sessions', {'session_key': 'd'}, 'T-3')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'concurrency_limit'
        )


class EventTests(HarnessTestCase):
    async def test_nul_in_a_payload_becomes_a_replacement_char(
        self,
    ) -> None:
        session = (await self.open_session())['session']
        payload = {'body\x00': 'a\x00b', 'kept': '\\u0000', 'x': '\\\x00'}
        response = await self.post(
            'events',
            {
                'session_id': session['id'],
                'events': [
                    {'event_id': new_id(), 'type': 'turn', 'payload': payload}
                ],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()['written'][0]['payload'],
            {'body�': 'a�b', 'kept': '\\u0000', 'x': '\\�'},
        )

    async def test_input_seq_is_kept_in_the_payload(self) -> None:
        session = (await self.open_session())['session']
        keyed = {'body': 'Looking.', 'kind': 'thinking', 'input_seq': 3}
        old = {'body': 'Done.', 'kind': 'text'}
        response = await self.post(
            'events',
            {
                'session_id': session['id'],
                'events': [
                    {'event_id': new_id(), 'type': 'turn', 'payload': keyed},
                    {'event_id': new_id(), 'type': 'turn', 'payload': old},
                ],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        written = response.json()['written']
        self.assertEqual([e['payload'] for e in written], [keyed, old])
        self.assertEqual(written, (await self.events())[-2:])

    async def test_harness_events_are_written_in_order(self) -> None:
        session = (await self.open_session())['session']
        at = '2026-10-07T12:00:00.123456+00:00'
        response = await self.post(
            'events',
            {
                'session_id': session['id'],
                'events': [
                    {
                        'event_id': new_id(),
                        'type': 'turn',
                        'payload': {'body': 'Looking.'},
                    },
                    {
                        'event_id': new_id(),
                        'type': 'tool.called',
                        'actor_kind': 'subagent',
                        'actor_id': 'helper',
                        'at': at,
                        'payload': {
                            'tool': 'github.search',
                            'mutating': False,
                        },
                    },
                    {
                        'event_id': new_id(),
                        'type': 'phase.changed',
                        'payload': {'phase': 'triage'},
                    },
                    {
                        'event_id': new_id(),
                        'type': 'todos.updated',
                        'payload': {'todos': []},
                    },
                    {
                        'event_id': new_id(),
                        'type': 'check.reported',
                        'schema_version': 2,
                        # Only Imbi says that a check got no result.
                        'payload': {
                            'name': 'tests',
                            'verdict': 'fail',
                            'timed_out': True,
                        },
                    },
                ],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        written = response.json()['written']
        self.assertEqual(response.json()['duplicates'], [])
        self.assertEqual([e['seq'] for e in written], [4, 5, 6, 7, 8])
        self.assertEqual(written, (await self.events())[3:])
        self.assertEqual(
            written[-1]['payload'], {'name': 'tests', 'verdict': 'fail'}
        )
        self.assertTrue(all(e['session_id'] == session['id'] for e in written))
        self.assertEqual(written[0]['actor_id'], self.agent_id)
        self.assertEqual(written[1]['actor_kind'], 'subagent')
        self.assertEqual(written[1]['actor_id'], 'helper')
        self.assertEqual(
            datetime.datetime.fromisoformat(written[1]['at']),
            datetime.datetime.fromisoformat(at),
        )
        self.assertEqual(written[4]['schema_version'], 2)
        self.assertEqual((await self.task_row())['phase'], 'triage')

    async def test_a_batch_sent_again_writes_nothing(self) -> None:
        batch = {
            'events': [
                {'event_id': new_id(), 'type': 'turn'},
                {
                    'event_id': new_id(),
                    'type': 'phase.changed',
                    'payload': {'phase': 'one'},
                },
            ]
        }
        response = await self.post('events', batch)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            [e['seq'] for e in response.json()['written']], [2, 3]
        )
        response = await self.post('events', batch)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['written'], [])
        self.assertEqual(
            response.json()['duplicates'],
            [e['event_id'] for e in batch['events']],
        )
        self.assertEqual((await self.task_row())['last_seq'], 3)

        # New and duplicate ids mixed: only the new ones, in order, with
        # no gap in seq. A repeat inside one batch is a duplicate too.
        first, second = new_id(), new_id()
        response = await self.post(
            'events',
            {
                'events': [
                    {'event_id': first, 'type': 'turn', 'payload': {'n': 1}},
                    batch['events'][0],
                    {
                        'event_id': second,
                        'type': 'phase.changed',
                        'payload': {'phase': 'two'},
                    },
                    {'event_id': first, 'type': 'turn', 'payload': {'n': 2}},
                ]
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(
            [(e['seq'], e['event_id']) for e in body['written']],
            [(4, first), (5, second)],
        )
        self.assertEqual(body['written'][0]['payload'], {'n': 1})
        self.assertEqual(
            body['duplicates'], [batch['events'][0]['event_id'], first]
        )
        task = await self.task_row()
        self.assertEqual(task['last_seq'], 5)
        self.assertEqual(task['phase'], 'two')
        self.assertEqual(
            [e['seq'] for e in await self.events()], [1, 2, 3, 4, 5]
        )

    async def test_event_id_of_another_task_is_a_conflict(self) -> None:
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        event_id = new_id()
        body = {'events': [{'event_id': event_id, 'type': 'turn'}]}
        response = await self.post('events', body, 'T-2')
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.post('events', body)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'event_id_conflict'
        )
        self.assertEqual((await self.task_row())['last_seq'], 1)

    async def test_imbi_event_types_are_refused(self) -> None:
        for event_type in (
            'ticket.created',
            'state.changed',
            'control.changed',
            'owner.changed',
            'session.opened',
            'session.closed',
            'usage.reported',
            'request.opened',
            'request.resolved',
            'request.expired',
            'outcome.set',
            'something.else',
        ):
            with self.subTest(event_type=event_type):
                response = await self.post(
                    'events',
                    {'events': [{'event_id': new_id(), 'type': event_type}]},
                )
                self.assertEqual(response.status_code, 422, response.text)
        for body in (
            {'events': []},
            {'events': [{'type': 'turn'}]},
            {
                'events': [
                    {
                        'event_id': new_id(),
                        'type': 'phase.changed',
                        'payload': {},
                    }
                ]
            },
            {
                'events': [
                    {
                        'event_id': new_id(),
                        'type': 'turn',
                        'actor_kind': 'human',
                    }
                ]
            },
            {
                'events': [
                    {
                        'event_id': new_id(),
                        'type': 'turn',
                        'at': '2026-10-07T12:00:00',
                    }
                ]
            },
        ):
            with self.subTest(body=body):
                response = await self.post('events', body)
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual((await self.task_row())['last_seq'], 1)

    async def test_payload_size_is_capped(self) -> None:
        big = 'x' * ticket_harness.MAX_PAYLOAD_BYTES
        response = await self.post(
            'events',
            {
                'events': [
                    {
                        'event_id': new_id(),
                        'type': 'turn',
                        'payload': {'body': 'fits'},
                    },
                    {
                        'event_id': new_id(),
                        'type': 'todos.updated',
                        'payload': {'body': big},
                    },
                ]
            },
        )
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'payload_too_large'
        )
        self.assertEqual((await self.task_row())['last_seq'], 1)

    async def test_session_must_be_open(self) -> None:
        session = (await self.open_session())['session']
        await self.post(f'sessions/{session["id"]}/close', {'reason': 'x'})
        response = await self.post(
            'events',
            {
                'session_id': session['id'],
                'events': [{'event_id': new_id(), 'type': 'turn'}],
            },
        )
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.post(
            'events',
            {
                'session_id': str(uuid.uuid4()),
                'events': [{'event_id': new_id(), 'type': 'turn'}],
            },
        )
        self.assertEqual(response.status_code, 404, response.text)


class RequestTests(HarnessTestCase):
    async def test_request_blocks_the_task(self) -> None:
        session = (await self.open_session())['session']
        expires = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
            hours=1
        )
        response = await self.post(
            'requests',
            {
                'kind': 'approval',
                'title': 'Merge the fix?',
                'why': 'The build is red.',
                'options': ['merge', 'wait'],
                'artifacts': [{'name': 'diff', 'digest': 'sha256:ab'}],
                'artifact_digests': ['sha256:ab'],
                'expires_at': expires.isoformat(),
                'session_id': session['id'],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(body['task']['status'], 'blocked')
        self.assertEqual(body['request']['status'], 'open')
        self.assertEqual(body['request']['artifact_digests'], ['sha256:ab'])
        events = await self.events()
        self.assertEqual(
            [e['type'] for e in events[-2:]],
            ['request.opened', 'state.changed'],
        )
        opened = events[-2]['payload']
        self.assertEqual(opened['request_id'], body['request']['id'])
        self.assertEqual(opened['kind'], 'approval')
        self.assertEqual(opened['options'], ['merge', 'wait'])
        # A new session does not unblock a task with an open request.
        response = await self.post('sessions', {'session_key': 's-2'})
        self.assertEqual(response.json()['task']['status'], 'blocked')

    async def test_new_request_goes_to_the_slack_stream(self) -> None:
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}}) SET a.slack_channel = {channel}'
            ' RETURN a.id AS id',
            {'id': self.agent_id, 'channel': '#ops'},
            ['id'],
        )
        client = mock.AsyncMock()
        overrides = self.test_app.dependency_overrides
        overrides[scoring._inject_optional_client] = lambda: client
        self.addCleanup(overrides.pop, scoring._inject_optional_client)
        body = {
            'kind': 'feedback',
            'title': 'Which branch?',
            'options': ['main', 'dev'],
            'request_key': 'k',
        }
        response = await self.post('requests', body)
        self.assertEqual(response.status_code, 201, response.text)
        # A repeat with the same key is not posted again.
        self.assertEqual((await self.post('requests', body)).status_code, 200)
        client.xadd.assert_awaited_once()
        stream, fields = client.xadd.await_args.args
        self.assertEqual(stream, valkey.TICKET_REQUESTS_STREAM)
        entry = orjson.loads(fields['request'])
        self.assertEqual(entry['request_id'], response.json()['request']['id'])
        self.assertEqual(entry['short_id'], 'T-1')
        self.assertEqual(entry['slack_channel'], '#ops')
        self.assertEqual(entry['agent_name'], 'Triage Bot')
        self.assertEqual(entry['options'], ['main', 'dev'])
        self.assertEqual(entry['recipient'], (await self.task_row())['owner'])
        self.assertNotIn('escalation', entry)
        # The agent has no response SLA, so the request never escalates.
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT escalate_at, escalation FROM tickets.requests'
            )
            self.assertEqual(await cursor.fetchall(), [(None, None)])

    async def test_request_of_an_agent_owned_ticket_has_no_recipient(
        self,
    ) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("UPDATE tickets.tickets SET owner = 'agent-x'")
        client = mock.AsyncMock()
        overrides = self.test_app.dependency_overrides
        overrides[scoring._inject_optional_client] = lambda: client
        self.addCleanup(overrides.pop, scoring._inject_optional_client)
        response = await self.post(
            'requests', {'kind': 'feedback', 'title': 'Which branch?'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        entry = orjson.loads(client.xadd.await_args.args[1]['request'])
        self.assertIsNone(entry['recipient'])

    async def test_hand_off_of_an_agent_owned_ticket_is_unassigned(
        self,
    ) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("UPDATE tickets.tickets SET owner = 'agent-x'")
        session = (await self.open_session())['session']
        response = await self.post(
            f'sessions/{session["id"]}/hand-off', {'note': 'Decide.'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.task_row()
        self.assertEqual(
            (task['assignee_kind'], task['assignee'], task['status']),
            ('person', None, 'open'),
        )

    async def test_resume_keeps_a_task_with_an_open_request_blocked(
        self,
    ) -> None:
        session = (await self.open_session())['session']
        response = await self.post(
            'requests',
            {
                'kind': 'feedback',
                'title': 'Which repo?',
                'session_id': session['id'],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        await self.post(f'sessions/{session["id"]}/close', {'reason': 'x'})
        response = await self.as_user('POST', 'T-1/pause')
        self.assertEqual(response.json()['status'], 'paused')
        response = await self.as_user('POST', 'T-1/resume')
        self.assertEqual(response.json()['status'], 'blocked')
        response = await self.post('sessions', {'session_key': 's-2'})
        self.assertEqual(response.json()['task']['status'], 'blocked')

    async def test_request_is_validated(self) -> None:
        past = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            hours=1
        )
        for body in (
            {'kind': 'approval', 'title': 'No digests'},
            {
                'kind': 'feedback',
                'title': 'Late',
                'expires_at': past.isoformat(),
            },
            {'kind': 'other', 'title': 'Kind'},
            {'kind': 'feedback', 'title': ''},
        ):
            with self.subTest(body=body):
                response = await self.post('requests', body)
                self.assertEqual(response.status_code, 422, response.text)
        response = await self.post(
            'requests',
            {
                'kind': 'feedback',
                'title': 'Big',
                'options': ['x' * ticket_harness.MAX_PAYLOAD_BYTES],
            },
        )
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual((await self.task_row())['status'], 'queued')


class EscalationTests(HarnessTestCase):
    agent_settings: typing.ClassVar[dict[str, typing.Any]] = {
        'task_budget': '1',
        'response_sla': '2h',
    }

    async def test_overdue_request_goes_to_the_channel_once(self) -> None:
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}}) SET a.slack_channel = {channel}'
            ' RETURN a.id AS id',
            {'id': self.agent_id, 'channel': '#ops'},
            ['id'],
        )
        response = await self.post(
            'requests', {'kind': 'feedback', 'title': 'Which branch?'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT escalate_at - opened_at, escalation'
                ' FROM tickets.requests'
            )
            ((delay, escalation),) = await cursor.fetchall()
        self.assertEqual(delay, datetime.timedelta(hours=2))
        self.assertEqual(escalation['slack_channel'], '#ops')
        client = mock.AsyncMock()
        with mock.patch.object(
            sweeper.valkey, 'get_client', return_value=client
        ):
            result = sweeper.SweepResult()
            await sweeper._escalate_requests(self.store, result)
            # Not due yet.
            client.xadd.assert_not_awaited()
            async with self.pool.connection() as conn:
                await conn.execute(
                    'UPDATE tickets.requests SET escalate_at = NOW()'
                    " - interval '1 second'"
                )
            await sweeper._escalate_requests(self.store, result)
            await sweeper._escalate_requests(self.store, result)
        client.xadd.assert_awaited_once()
        entry = orjson.loads(client.xadd.await_args.args[1]['request'])
        self.assertTrue(entry['escalation'])
        self.assertEqual(entry['slack_channel'], '#ops')
        self.assertEqual(entry['short_id'], 'T-1')
        self.assertEqual(entry['title'], 'Which branch?')
        self.assertEqual(entry['request_id'], response.json()['request']['id'])
        self.assertEqual(result.escalated_requests, 1)

    async def test_closed_ticket_does_not_escalate(self) -> None:
        response = await self.post(
            'requests', {'kind': 'feedback', 'title': 'Which branch?'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.requests SET escalate_at = NOW()'
                " - interval '1 second'"
            )
            await conn.execute("UPDATE tickets.tickets SET status = 'closed'")
        client = mock.AsyncMock()
        with mock.patch.object(
            sweeper.valkey, 'get_client', return_value=client
        ):
            await sweeper._escalate_requests(self.store, sweeper.SweepResult())
        client.xadd.assert_not_awaited()

    async def test_agent_team_slug_is_the_default_channel(self) -> None:
        # An empty channel is the same as no channel.
        for channel in (None, ''):
            with self.subTest(channel=channel):
                slug = f'ops-{uuid.uuid4().hex[:8]}'
                await self.graph.execute(
                    'MATCH (a:Agent {{id: {id}}})-[r:OWNED_BY]->(:Team)'
                    ' DELETE r RETURN a.id AS id',
                    {'id': self.agent_id},
                    ['id'],
                )
                await self.graph.execute(
                    'MATCH (a:Agent {{id: {id}}})'
                    ' CREATE (a)-[:OWNED_BY]->'
                    '(:Team {{slug: {slug}, slack_channel: {channel}}})'
                    ' RETURN a.id AS id',
                    {'id': self.agent_id, 'slug': slug, 'channel': channel},
                    ['id'],
                )
                response = await self.post(
                    'requests', {'kind': 'feedback', 'title': 'Which branch?'}
                )
                self.assertEqual(response.status_code, 201, response.text)
                async with self.pool.connection() as conn:
                    cursor = await conn.execute(
                        'SELECT escalation FROM tickets.requests'
                        ' ORDER BY opened_at DESC LIMIT 1'
                    )
                    ((escalation,),) = await cursor.fetchall()
                self.assertEqual(escalation['slack_channel'], slug)
                self.assertEqual(escalation['agent_name'], 'Triage Bot')


class RequestRoutingTests(unittest.IsolatedAsyncioTestCase):
    """The escalation channel: project team, agent, then agent team."""

    async def route(self, **row: typing.Any) -> str | None:
        db = mock.AsyncMock()
        db.execute.return_value = [{'settings': '{}', **row}]
        task = {'agent_id': 'a', 'short_id': 'T-1', 'projects': []}
        sla, routing = await agent_requests.request_routing(db, 'acme', task)
        self.assertIsNone(sla)
        self.assertEqual(routing['org_slug'], 'acme')
        return routing['slack_channel']

    async def test_order(self) -> None:
        row = {
            'name': 'Bot',
            'slack_channel': 'agent-chan',
            'agent_team_channel': 'agents',
            'project_team_channel': 'web-chan',
        }
        self.assertEqual(await self.route(**row), 'web-chan')
        row['project_team_channel'] = None
        self.assertEqual(await self.route(**row), 'agent-chan')
        row['slack_channel'] = None
        self.assertEqual(await self.route(**row), 'agents')

    async def test_bad_settings_keep_the_channel(self) -> None:
        channel = await self.route(settings='{', slack_channel='agent-chan')
        self.assertEqual(channel, 'agent-chan')

    async def test_graph_failure_routes_to_the_person_only(self) -> None:
        db = mock.AsyncMock()
        db.execute.side_effect = RuntimeError('graph down')
        task = {'agent_id': 'a', 'short_id': 'T-1', 'projects': []}
        sla, routing = await agent_requests.request_routing(db, 'acme', task)
        self.assertIsNone(sla)
        self.assertIsNone(routing['slack_channel'])


class OutcomeTests(HarnessTestCase):
    async def set_output_schema(self, schema: dict[str, typing.Any]) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET output_schema = %s WHERE id = %s',
                (pg_json.Jsonb(schema), uuid.UUID(self.task['id'])),
            )

    async def test_outcome_keeps_the_structured_output(self) -> None:
        await self.set_output_schema({'type': 'object'})
        await self.open_session()
        response = await self.post(
            'outcome',
            {'outcome': 'done_acted', 'structured_output': {'n': 1}},
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.task_row()
        self.assertEqual(task['structured_output'], {'n': 1})

    async def test_outcome_refuses_a_bad_structured_output(self) -> None:
        await self.open_session()
        response = await self.post(
            'outcome', {'outcome': 'done_acted', 'structured_output': {}}
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'invalid_structured_output'
        )
        await self.set_output_schema(
            {
                'type': 'object',
                'properties': {'n': {'type': 'integer'}},
                'required': ['n'],
            }
        )
        response = await self.post(
            'outcome',
            {'outcome': 'done_acted', 'structured_output': {'n': 'one'}},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'invalid_structured_output'
        )
        big = 'x' * ticket_harness.MAX_STRUCTURED_OUTPUT_BYTES
        response = await self.post(
            'outcome',
            {'outcome': 'done_acted', 'structured_output': {'n': 1, 's': big}},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'invalid_structured_output'
        )
        # The Kelvin sign casefolds to 'k' but takes 3 bytes, so the
        # enum match makes this output larger than the limit.
        await self.set_output_schema(
            {
                'type': 'object',
                'properties': {
                    'n': {'type': 'integer'},
                    'tags': {
                        'type': 'array',
                        'items': {'type': 'string', 'enum': ['\u212a']},
                    },
                },
                'required': ['n'],
            }
        )
        response = await self.post(
            'outcome',
            {
                'outcome': 'done_acted',
                'structured_output': {'n': 1, 'tags': ['k'] * 60000},
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'invalid_structured_output'
        )
        response = await self.post(
            'outcome',
            {'outcome': 'done_acted', 'structured_output': {'n': 2**64}},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'invalid_structured_output'
        )
        task = await self.task_row()
        self.assertNotEqual(task['status'], 'closed')
        self.assertIsNone(task['structured_output'])

    async def test_outcome_matches_the_enum_case(self) -> None:
        await self.set_output_schema(
            {
                'type': 'object',
                'properties': {
                    'level': {'type': 'string', 'enum': ['High', 'Low']},
                    'tags': {
                        'type': 'array',
                        'items': {'type': 'string', 'enum': ['Bug']},
                    },
                },
                'required': ['level'],
                'additionalProperties': False,
            }
        )
        await self.open_session()
        response = await self.post(
            'outcome',
            {
                'outcome': 'done_acted',
                'structured_output': {'level': 'medium'},
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.post(
            'outcome',
            {
                'outcome': 'done_acted',
                'structured_output': {'level': 'HIGH', 'tags': ['bug']},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.task_row()
        self.assertEqual(
            task['structured_output'], {'level': 'High', 'tags': ['Bug']}
        )

    async def test_outcome_closes_the_task_and_sessions(self) -> None:
        await self.without_review()
        await self.open_session()
        await self.open_session('s-2')
        response = await self.post(
            'outcome', {'outcome': 'failed_external', 'reason': 'github_down'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        state = response.json()
        self.assertEqual(state['status'], 'closed')
        self.assertEqual(state['outcome'], 'failed_external')
        self.assertEqual(state['outcome_reason'], 'github_down')
        events = await self.events()
        self.assertEqual(
            [e['type'] for e in events[-4:]],
            [
                'session.closed',
                'session.closed',
                'state.changed',
                'outcome.set',
            ],
        )
        self.assertEqual(
            events[-1]['payload'],
            {'outcome': 'failed_external', 'reason': 'github_down'},
        )
        task = await self.task_row()
        self.assertIsNotNone(task['closed_at'])
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM tickets.sessions'
                ' WHERE ticket_id = %s AND closed_at IS NULL',
                (task['id'],),
            )
            self.assertEqual(await cursor.fetchone(), (0,))

    async def test_outcome_is_validated(self) -> None:
        for body in (
            {'outcome': 'failed_external'},
            {'outcome': 'failed_external', 'reason': ''},
            {'outcome': 'failed_external', 'reason': 'Not A Slug'},
            {'outcome': 'done'},
        ):
            with self.subTest(body=body):
                response = await self.post('outcome', body)
                self.assertEqual(response.status_code, 422, response.text)
        response = await self.post('outcome', {'outcome': 'done_acted'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['outcome_reason'])

    async def test_closed_task_refuses_everything(self) -> None:
        await self.without_review()
        session = (await self.open_session())['session']
        await self.post('outcome', {'outcome': 'done_acted'})
        last_seq = (await self.task_row())['last_seq']
        for path, body in (
            ('sessions', {'session_key': 's-2'}),
            (f'sessions/{session["id"]}/heartbeat', None),
            (f'sessions/{session["id"]}/close', {'reason': 'x'}),
            ('events', {'events': [{'event_id': new_id(), 'type': 'turn'}]}),
            ('usage', {'idempotency_key': 'u', 'model_id': 'm'}),
            ('requests', {'kind': 'feedback', 'title': 'Hello?'}),
            ('outcome', {'outcome': 'done_acted'}),
        ):
            with self.subTest(path=path):
                response = await self.post(path, body)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(
                    response.json()['detail']['error'], 'task_closed'
                )
        self.assertEqual((await self.task_row())['last_seq'], last_seq)


class UsageTests(HarnessTestCase):
    agent_settings: typing.ClassVar[dict[str, typing.Any]] = {
        'task_budget': '0.03'
    }

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.slug = f'opus-{uuid.uuid4().hex[:8]}'
        self.model_id = f'claude-test-{uuid.uuid4().hex[:8]}'
        await self.make_model(self.slug, self.model_id)

    async def report(self, key: str, **body: typing.Any) -> httpx.Response:
        payload: dict[str, typing.Any] = {
            'idempotency_key': key,
            'model_id': self.slug,
            'tokens_in': 1000,
            'tokens_out': 500,
            'cache_read_tokens': 10000,
            'cache_write_tokens': 2000,
        }
        payload.update(body)
        return await self.post('usage', payload)

    async def ledger(self) -> list[dict[str, typing.Any]]:
        return await self.store.ledger((await self.task_row())['id'])

    async def test_1h_cache_writes_use_the_1h_price(self) -> None:
        await self.make_model(
            'm-1h', 'm-1h-id', cache_write_1h_cost_per_million='6'
        )
        response = await self.report(
            'u-1', model_id='m-1h', cache_write_1h_tokens=1500
        )
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        # 1000 * 3 + 500 * 15 + 10000 * 0.3 + 500 * 3.75 + 1500 * 6.
        self.assertEqual(
            decimal.Decimal(body['cost']), decimal.Decimal('0.024375')
        )
        self.assertEqual(body['cache_write_1h_tokens'], 1500)
        self.assertEqual(
            decimal.Decimal(body['cache_write_1h_cost_per_million']),
            decimal.Decimal(6),
        )
        self.assertEqual((await self.task_row())['cache_write_tokens'], 2000)

    async def test_1h_cache_writes_without_a_1h_price(self) -> None:
        response = await self.report('u-1', cache_write_1h_tokens=1500)
        self.assertEqual(response.status_code, 201, response.text)
        # Every write falls back to the 5m price, so the budget still
        # sees the cost: 1000 * 3 + 500 * 15 + 10000 * 0.3 + 2000 * 3.75.
        self.assertEqual(
            decimal.Decimal(response.json()['cost']), decimal.Decimal('0.021')
        )

    async def test_1h_cache_writes_above_cache_writes(self) -> None:
        response = await self.report('u-1', cache_write_1h_tokens=2001)
        self.assertEqual(response.status_code, 422, response.text)

    async def test_usage_is_priced_from_the_catalog(self) -> None:
        session = (await self.open_session())['session']
        response = await self.report('u-1', session_id=session['id'])
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        # 1000 * 3 + 500 * 15 + 10000 * 0.3 + 2000 * 3.75, per million.
        self.assertEqual(
            decimal.Decimal(body['cost']), decimal.Decimal('0.021')
        )
        self.assertEqual(
            decimal.Decimal(body['cache_read_cost_per_million']),
            decimal.Decimal('0.3'),
        )
        self.assertEqual(
            decimal.Decimal(body['cache_write_cost_per_million']),
            decimal.Decimal('3.75'),
        )
        self.assertEqual(body['task']['status'], 'running')
        self.assertEqual(
            decimal.Decimal(body['task']['budget_remaining']),
            decimal.Decimal('0.009'),
        )
        task = await self.task_row()
        self.assertEqual(task['tokens_in'], 1000)
        self.assertEqual(task['tokens_out'], 500)
        self.assertEqual(task['cache_read_tokens'], 10000)
        self.assertEqual(task['cache_write_tokens'], 2000)
        self.assertEqual(task['cost_total'], decimal.Decimal('0.021'))
        (row,) = await self.ledger()
        self.assertEqual(row['input_cost_per_million'], 3)
        self.assertEqual(str(row['session_id']), session['id'])
        event = (await self.events())[-1]
        self.assertEqual(event['type'], 'usage.reported')
        self.assertEqual(event['payload']['report_id'], body['id'])
        self.assertEqual(event['payload']['cost'], '0.021000')
        self.assertEqual(event['payload']['budget_remaining'], '0.009000')
        # The provider model id finds the same catalog entry.
        response = await self.report(
            'u-2',
            model_id=self.model_id,
            tokens_in=1,
            tokens_out=None,
            cache_read_tokens=None,
            cache_write_tokens=None,
        )
        self.assertEqual(response.json()['input_cost_per_million'], '3.000000')

    async def add_model_call(
        self, ai_model_id: str, cost: str, *, last_month: bool = False
    ) -> None:
        """Add a prompt run of the model to ``ai_runtime``, now or in
        the last second of the previous month (UTC)."""
        pool = tickets.create_pool()
        await pool.open()
        try:
            async with pool.connection() as conn:
                await conn.execute(
                    'INSERT INTO ai_runtime.ai_model_calls (id,'
                    ' organization_id, principal, origin, prompt_ref,'
                    ' content_sha256, model, model_id, ai_model_id, driver,'
                    ' system, messages, cost_usd, started_at) VALUES (%s,'
                    " %s, 'p', 'preview', 'r', 'x', 'm', 'm', %s,"
                    " 'anthropic', '', '[]', %s, CASE WHEN %s THEN"
                    " date_trunc('month', NOW() AT TIME ZONE 'UTC')"
                    " AT TIME ZONE 'UTC' - interval '1 second'"
                    ' ELSE NOW() END)',
                    (uuid.uuid4(), self.org, ai_model_id, cost, last_month),
                )
        finally:
            await pool.close()
        self.addAsyncCleanup(self._delete_model_calls)

    async def _delete_model_calls(self) -> None:
        pool = tickets.create_pool()
        await pool.open()
        try:
            async with pool.connection() as conn:
                await conn.execute(
                    'DELETE FROM ai_runtime.ai_model_calls'
                    ' WHERE organization_id = %s',
                    (self.org,),
                )
        finally:
            await pool.close()

    async def month_spend(self, ai_model_id: str) -> decimal.Decimal | None:
        async with self.store._pool.connection() as conn:
            spend = await llm_resolve.month_spend(conn, [ai_model_id])
        return spend.get(ai_model_id)

    async def test_spend_cap_closes_the_task(self) -> None:
        await self.without_review()
        await model_calls.initialize()
        under = f'under-{uuid.uuid4().hex[:8]}'
        await self.make_model(under, under, monthly_spend_cap='1')
        response = await self.report(
            'u-0',
            model_id=under,
            tokens_out=None,
            cache_read_tokens=None,
            cache_write_tokens=None,
        )
        self.assertNotEqual(response.json()['task']['status'], 'closed')
        slug = f'capped-{uuid.uuid4().hex[:8]}'
        await self.make_model(slug, slug, monthly_spend_cap='0.025')
        ai_model_id = f'{self.org}-{slug}'
        await self.add_model_call(ai_model_id, '0.01')
        # The last second of the previous month (UTC) is not counted.
        await self.add_model_call(ai_model_id, '100', last_month=True)
        self.assertEqual(
            await self.month_spend(ai_model_id), decimal.Decimal('0.01')
        )
        response = await self.report('u-1', model_id=slug)
        self.assertEqual(response.status_code, 201, response.text)
        state = response.json()['task']
        self.assertEqual(state['status'], 'closed')
        self.assertEqual(state['outcome'], 'exceeded_ceiling')
        self.assertEqual(state['outcome_reason'], 'spend_cap')
        # The spend counts the prompt run and the agent report.
        self.assertEqual(
            await self.month_spend(ai_model_id), decimal.Decimal('0.031')
        )
        self.assertEqual(
            [row['ai_model_id'] for row in await self.ledger()],
            [f'{self.org}-{under}', ai_model_id],
        )
        # A delete of the ticket does not lower the spend of the model.
        async with self.store._pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET log_archived_at = NOW()'
                ' WHERE organization_id = %s',
                (self.org,),
            )
        await self.store.delete(self.org, 'T-1', ticket_harness._SYSTEM)
        self.assertEqual(
            await self.month_spend(ai_model_id), decimal.Decimal('0.031')
        )

    async def test_a_shared_model_id_is_not_charged_to_a_model(self) -> None:
        # Two providers serve the same vendor id: the report does not
        # tell which model made the call.
        shared = f'shared-{uuid.uuid4().hex[:8]}'
        await self.make_model(f'{shared}-a', shared, monthly_spend_cap='0')
        await self.make_model(f'{shared}-b', shared, monthly_spend_cap='0')
        response = await self.report('u-1', model_id=shared)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertNotEqual(response.json()['task']['status'], 'closed')
        (row,) = await self.ledger()
        self.assertIsNone(row['ai_model_id'])
        self.assertEqual(row['input_cost_per_million'], 3)

    async def test_a_model_of_another_org_has_no_price(self) -> None:
        await self.make_model('other-only', 'other-only-id', self.other_org)
        response = await self.report('u-1', model_id='other-only')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIsNone(response.json()['cost'])

    async def pin(self, ai_model_id: str, ai_provider_id: str) -> None:
        async with self.store._pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET ai_model_id = %s,'
                ' ai_provider_id = %s WHERE id = %s',
                (ai_model_id, ai_provider_id, uuid.UUID(self.task['id'])),
            )

    async def test_a_pinned_task_is_priced_from_its_provider(self) -> None:
        # Two providers serve the same provider model id at other prices.
        # Without the pin, the slug order would choose 'a-cheap'.
        cheap = await self.make_provider('cheap')
        pinned = await self.make_provider('pinned')
        await self.make_model(
            'a-cheap',
            'claude-shared',
            provider=cheap,
            output_cost_per_million='1',
        )
        # The same provider has another model with that id. Without the
        # model pin, the slug order would choose 'a-same-provider'.
        await self.make_model(
            'a-same-provider',
            'claude-shared',
            provider=pinned,
            output_cost_per_million='2',
        )
        ai_model_id = await self.make_model(
            'b-pinned', 'claude-shared', provider=pinned
        )
        await self.pin(ai_model_id, pinned)
        response = await self.report('u-1', model_id='claude-shared')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            decimal.Decimal(response.json()['cost']), decimal.Decimal('0.021')
        )
        (row,) = await self.ledger()
        self.assertEqual(row['ai_model_id'], ai_model_id)

    async def test_a_pinned_task_does_not_price_other_providers(
        self,
    ) -> None:
        other = await self.make_provider('other')
        await self.pin('gone', await self.make_provider('pinned'))
        await self.make_model('elsewhere', 'claude-elsewhere', provider=other)
        response = await self.report('u-1', model_id='claude-elsewhere')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIsNone(response.json()['cost'])

    async def test_a_pinned_model_keeps_its_price_after_a_model_id_edit(
        self,
    ) -> None:
        pinned = await self.make_provider('pinned')
        ai_model_id = await self.make_model(
            'renamed', 'claude-before', provider=pinned
        )
        # A model of the provider with another name is not used.
        await self.make_model('other', 'claude-other', provider=pinned)
        await self.pin(ai_model_id, pinned)
        # An operator changes the provider model id while the task runs.
        await self.graph.execute(
            'MATCH (m:AIModel {{id: {id}}}) SET m.model_id = {model_id}'
            ' RETURN m.id AS id',
            {'id': ai_model_id, 'model_id': 'claude-after'},
            ['id'],
        )
        response = await self.report('u-1', model_id='claude-before')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIsNotNone(response.json()['cost'])
        (row,) = await self.ledger()
        self.assertEqual(row['ai_model_id'], ai_model_id)
        # Another model of the provider keeps its own price.
        response = await self.report('u-2', model_id='claude-other')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            [row['ai_model_id'] for row in await self.ledger()],
            [ai_model_id, f'{self.org}-other'],
        )

    async def test_message_id_goes_on_the_event_only(self) -> None:
        response = await self.report('u-1', message_id='msg_01abc')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertNotIn('message_id', response.json())
        (row,) = await self.ledger()
        self.assertNotIn('message_id', row)
        event = (await self.events())[-1]
        self.assertEqual(event['type'], 'usage.reported')
        self.assertEqual(event['payload']['message_id'], 'msg_01abc')

    async def test_report_without_message_id_writes_the_same_event(
        self,
    ) -> None:
        response = await self.report('u-1')
        self.assertEqual(response.status_code, 201, response.text)
        event = (await self.events())[-1]
        self.assertEqual(event['type'], 'usage.reported')
        self.assertEqual(
            set(event['payload']),
            {
                'report_id',
                'model_id',
                'tokens_in',
                'tokens_out',
                'cache_read_tokens',
                'cache_write_tokens',
                'cache_write_1h_tokens',
                'cost',
                'budget_remaining',
            },
        )

    async def test_message_id_is_checked(self) -> None:
        for message_id in ('', 'm' * 201, 5):
            with self.subTest(message_id=message_id):
                response = await self.report('u-1', message_id=message_id)
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(await self.ledger(), [])

    async def test_repeat_key_returns_the_first_report(self) -> None:
        first = await self.report('u-1')
        last_seq = (await self.task_row())['last_seq']
        repeat = await self.report('u-1', tokens_in=999999)
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json(), first.json())
        self.assertEqual(len(await self.ledger()), 1)
        task = await self.task_row()
        self.assertEqual(task['last_seq'], last_seq)
        self.assertEqual(task['tokens_in'], 1000)

    async def test_unmeasured_and_unknown_are_recorded(self) -> None:
        response = await self.post(
            'usage', {'idempotency_key': 'u-1', 'model_id': self.slug}
        )
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertIsNone(body['tokens_in'])
        self.assertIsNone(body['cost'])
        self.assertEqual(body['input_cost_per_million'], '3.000000')
        response = await self.report('u-2', model_id='no-such-model')
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(body['tokens_in'], 1000)
        self.assertIsNone(body['cost'])
        self.assertIsNone(body['input_cost_per_million'])
        self.assertIsNone(body['cache_write_cost_per_million'])
        rows = await self.ledger()
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[0]['tokens_in'])
        task = await self.task_row()
        self.assertEqual(task['tokens_in'], 1000)
        self.assertEqual(task['cost_total'], 0)

    async def test_missing_cache_price_makes_the_cost_unknown(self) -> None:
        slug = f'nocache-{uuid.uuid4().hex[:8]}'
        await self.make_model(slug, slug, cache_read_cost_per_million=None)
        response = await self.report('u-1', model_id=slug)
        self.assertIsNone(response.json()['cost'])
        response = await self.report('u-2', model_id=slug, cache_read_tokens=0)
        self.assertEqual(
            decimal.Decimal(response.json()['cost']), decimal.Decimal('0.018')
        )

    async def test_budget_sends_a_person_ticket_to_review(self) -> None:
        await self.open_session()
        await self.report('u-1')
        state = (await self.report('u-2')).json()['task']
        # A person made T-1: the owner reviews it, and the harness stops.
        self.assertEqual(state['status'], 'needs_review')
        self.assertIsNone(state['outcome'])
        self.assertEqual(
            (await self.events())[-1]['payload'],
            {
                'from': 'running',
                'to': 'needs_review',
                'reason': 'review_requested',
                'outcome': 'exceeded_ceiling',
            },
        )

    async def test_budget_closes_the_task(self) -> None:
        await self.without_review()
        await self.open_session()
        first = await self.report('u-1')
        self.assertEqual(first.json()['task']['status'], 'running')
        second = await self.report('u-2')
        self.assertEqual(second.status_code, 201, second.text)
        state = second.json()['task']
        self.assertEqual(state['status'], 'closed')
        self.assertEqual(state['outcome'], 'exceeded_ceiling')
        self.assertEqual(state['outcome_reason'], 'budget')
        self.assertEqual(
            decimal.Decimal(state['budget_remaining']),
            decimal.Decimal('-0.012'),
        )
        events = await self.events()
        self.assertEqual(
            [e['type'] for e in events[-4:]],
            [
                'usage.reported',
                'session.closed',
                'state.changed',
                'outcome.set',
            ],
        )
        # The repeat of the report that closed the task still answers.
        repeat = await self.report('u-2')
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()['id'], second.json()['id'])
        response = await self.report('u-3')
        self.assertEqual(response.status_code, 409, response.text)

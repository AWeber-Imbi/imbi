"""Tests for the engine-only route of the create_ticket step."""

import typing
import unittest
import uuid
from unittest import mock

import httpx
import orjson
import pydantic
from psycopg.types import json as pg_json

from apps.api.tests.endpoints import test_workflow_runs
from imbi.api import harness, lifespans, models, tickets, workflows
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import tickets as ticket_routes
from imbi.api.endpoints import workflow_runs
from imbi.api.tickets import handoffs
from imbi.api.tickets import store as ticket_rows
from imbi.common.workflows.registry import create_ticket as create_step


class CreateTicketTestCase(test_workflow_runs.WorkflowRunTestCase):
    """A run of a workflow with a running create_ticket step ``make``.

    The admin activated the workflow. The plain user is a member who
    cannot make tickets.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        suffix = uuid.uuid4().hex[:8]
        self.admin = f'admin-{suffix}@example.com'
        self.plain = f'plain-{suffix}@example.com'
        self.agent = f'agent-{suffix}'
        self.off = f'off-{suffix}'
        self.nodes = [self.admin, self.plain, self.agent, self.off]
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}})
            CREATE (u:User {{id: {admin}, email: {admin},
                             display_name: 'Admin', is_active: true,
                             is_admin: true}})
            CREATE (u)-[:MEMBER_OF {{role: 'admin'}}]->(o)
            CREATE (p:User {{id: {plain}, email: {plain},
                             display_name: 'Plain', is_active: true}})
            CREATE (p)-[:MEMBER_OF {{role: 'no-such-role'}}]->(o)
            CREATE (a:Agent {{id: {agent}, slug: {agent}, name: 'Fixer',
                              enabled: true, settings: '{{"task_budget": 5}}',
                              version: 1, org_id: {org}}})
            CREATE (a)-[:BELONGS_TO]->(o)
            CREATE (d:Agent {{id: {off}, slug: {off}, name: 'Off',
                              enabled: false, settings: '{{}}',
                              version: 1, org_id: {org}}})
            CREATE (d)-[:BELONGS_TO]->(o)
            RETURN o.id AS id
            """,
            {
                'org': self.org,
                'admin': self.admin,
                'plain': self.plain,
                'agent': self.agent,
                'off': self.off,
            },
            ['id'],
        )
        await tickets.initialize()
        await harness.initialize()
        self.task_pool = tickets.create_pool()
        await self.task_pool.open()
        self.tasks = tickets.TicketStore(self.task_pool)
        self.addAsyncCleanup(self._cleanup_tasks)
        engine = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
        )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = lambda: engine
        overrides[organizations.member_org_id] = lambda: self.org
        overrides[tickets._inject_store] = lambda: self.tasks
        self.slug = f'make-{uuid.uuid4().hex[:8]}'
        await self.store.create(
            self.org,
            self.slug,
            workflows.Definition(
                name='Nightly',
                description='',
                owner_team_id=self.team,
                graph={
                    'nodes': [
                        test_workflow_runs._node('start', 'manual'),
                        test_workflow_runs._node('make', 'create_ticket'),
                    ],
                    'edges': [
                        {'source': 'start', 'port': 0, 'target': 'make'}
                    ],
                },
                settings={},
                validation={'issues': []},
                author=self.email,
            ),
        )
        await self.store.activate(self.org, self.slug, 1, self.admin, [])
        workflow = await self.store.get(self.org, self.slug)
        assert workflow is not None
        self.workflow_id = str(workflow['id'])
        await self.new_run()

    async def _cleanup_tasks(self) -> None:
        await self.graph.execute(
            """
            MATCH (n) WHERE n.id IN {ids}
            OPTIONAL MATCH (n)-[:ACTS_AS]->(s:ServiceAccount)
            DETACH DELETE s, n
            RETURN 1 AS ok
            """,
            {'ids': self.nodes},
            ['ok'],
        )
        async with self.task_pool.connection() as conn:
            for table in (
                'ticket_dependencies',
                'ticket_projects',
                'tickets',
                'initiatives',
                'ticket_id_sequences',
            ):
                await conn.execute(
                    f'DELETE FROM tickets.{table} WHERE organization_id = %s',
                    (self.org,),
                )
        await self.task_pool.close()

    async def new_run(
        self,
        origin_kind: str = 'human',
        origin_id: str | None = None,
        origin: dict[str, typing.Any] | None = None,
    ) -> None:
        workflow = await self.store.get(self.org, self.slug)
        assert workflow is not None
        run, _ = await self.runs.create(
            workflows.NewRun(
                organization_id=self.org,
                workflow_id=workflow['id'],
                version=1,
                trigger_node_id='start',
                origin_kind=origin_kind,
                origin_id=origin_id or self.admin,
                origin=origin or {'kind': 'human', 'user': self.admin},
                idempotency_key=None,
                payload={},
                concurrency_key=None,
                activated_by=self.admin,
            )
        )
        self.run_id = str(run['id'])
        self.step_url = (
            f'{self.base}/{self.slug}/runs/{self.run_id}'
            '/steps/make/create-ticket'
        )

    async def make(self, **params: typing.Any) -> httpx.Response:
        """Write the running step with ``params`` and call the route."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.step_runs'
                " WHERE run_id = %s AND node_id = 'make'",
                (self.run_id,),
            )
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, input) VALUES (%s,'
                " 'make', 'make', 'create_ticket', 'Make', 'running', %s)",
                (
                    self.run_id,
                    pg_json.Jsonb(
                        {'title': 'Audit', 'description': 'Look.', **params}
                    ),
                ),
            )
        return await self.client.post(self.step_url)

    async def count(self) -> int:
        async with self.task_pool.connection() as conn:
            cur = await conn.execute(
                'SELECT COUNT(*) FROM tickets.tickets'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            row = await cur.fetchone()
        return row[0] if row else 0

    async def ticket(self, short_id: str) -> dict[str, typing.Any]:
        task = await self.tasks.get(self.org, short_id)
        assert task is not None
        return task

    def assert_refused(
        self, response: httpx.Response, status: int, code: str
    ) -> None:
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()['detail']['error'], code)

    async def test_defaults_to_a_person_ticket_of_the_owner(self) -> None:
        response = await self.make()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        task = await self.ticket(body['task_id'])
        self.assertEqual(
            (
                task['status'],
                task['owner'],
                task['assignee_kind'],
                task['assignee'],
                task['type'],
                task['priority'],
            ),
            ('open', self.admin, 'person', self.admin, 'task', 'normal'),
        )
        self.assertEqual(task['idempotency_key'], f'{self.run_id}:make')
        # The origin of the run, and the step that made it: not the
        # ticket of a step.
        self.assertEqual(
            (task['origin_kind'], task['origin_id']), ('human', self.admin)
        )
        self.assertEqual(
            task['origin'],
            {
                'kind': 'human',
                'user': self.admin,
                'created_by_run': self.run_id,
                'created_by_node': 'make',
                'created_by_workflow': self.workflow_id,
            },
        )
        self.assertIsNone(ticket_rows.workflow_step_origin(task))
        self.assertEqual(
            body,
            {
                'task_id': task['short_id'],
                'status': 'open',
                'description': 'Look.',
                'owner': self.admin,
                'assignee_kind': 'person',
                'assignee': self.admin,
                'stage': None,
                'error': None,
                'message': None,
                'title': 'Audit',
                'url': None,
                'project': None,
                'agent': None,
                'cost_usd': 0.0,
                'type': 'task',
                'priority': 'normal',
                'due_date': None,
                'labels': [],
                'roles': {},
                'team': None,
                'custom_fields': {},
                'project_types': [],
                'initiative': None,
            },
        )
        events = await self.tasks.events(task['id'], 0, 10)
        self.assertEqual(events[0]['type'], 'ticket.created')
        self.assertEqual(events[0]['actor_id'], 'imbi-workflows')

    async def test_unassigned(self) -> None:
        response = await self.make(unassigned=True)
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.ticket(response.json()['task_id'])
        self.assertEqual(
            (task['assignee_kind'], task['assignee'], task['status']),
            ('person', None, 'open'),
        )
        # The workflow editor refuses unassigned with an assignee.
        with self.assertRaises(pydantic.ValidationError):
            create_step.Params(
                title='t', description='d', unassigned=True, agent_id='a1'
            )

    async def test_fields_and_a_person_assignee(self) -> None:
        response = await self.make(
            title='Audit T-5',
            owner=self.plain,
            assignee=self.email,
            type='bug',
            priority='high',
            labels=['Nightly'],
            due_date='2026-12-31',
            project=self.project,
            roles={'reviewer': self.admin},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        task = await self.ticket(body['task_id'])
        self.assertEqual(
            (task['owner'], task['assignee'], task['title']),
            (self.plain, self.email, 'Audit T-5'),
        )
        self.assertEqual(
            (body['type'], body['priority'], body['labels']),
            ('bug', 'high', ['nightly']),
        )
        self.assertEqual(body['due_date'], '2026-12-31')
        self.assertEqual(body['project'], self.project)
        self.assertEqual(body['roles'], {'reviewer': self.admin})

    async def test_agent_assignee(self) -> None:
        response = await self.make(agent_id=self.agent)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        task = await self.ticket(body['task_id'])
        self.assertEqual(
            (task['status'], task['assignee_kind'], task['agent_id']),
            ('queued', 'agent', self.agent),
        )
        self.assertEqual(task['owner'], self.admin)
        self.assertEqual(
            (body['assignee_kind'], body['assignee'], body['agent']),
            ('agent', None, self.agent),
        )

    async def test_agent_ticket_goes_to_its_owner_for_review(self) -> None:
        # A schedule run: a ticket of the schedule closes on its outcome,
        # a ticket that the step made goes back to its owner.
        await self.new_run(
            'schedule',
            'sched-1',
            {'kind': 'schedule', 'scheduled_task_id': 's'},
        )
        response = await self.make(agent_id=self.agent)
        self.assertEqual(response.status_code, 200, response.text)
        short_id = response.json()['task_id']
        await self.tasks.set_outcome(
            self.org,
            short_id,
            'done_acted',
            'Opened a PR',
            tickets.Actor('agent', self.agent, 'harness'),
        )
        task = await self.ticket(short_id)
        self.assertEqual(
            (task['status'], task['assignee_kind'], task['assignee']),
            ('needs_review', 'person', self.admin),
        )
        self.assertIsNone(task['closed_at'])

    async def test_agent_owns_its_ticket_and_the_team_reviews_it(
        self,
    ) -> None:
        account = await self.agent_account(self.agent)
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}}) SET a.slack_channel = {channel}'
            ' RETURN a.id AS id',
            {'id': self.agent, 'channel': '#ops'},
            ['id'],
        )
        await self.new_run(
            'schedule',
            'sched-1',
            {'kind': 'schedule', 'scheduled_task_id': 's'},
        )
        # A ticket for a person keeps the activator as its owner.
        person = await self.make()
        self.assertEqual(person.json()['owner'], self.admin)
        response = await self.make(agent_id=self.agent, idempotency_key='a')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['owner'], account)
        short_id = response.json()['task_id']
        # An owner that the step names wins.
        named = await self.make(
            agent_id=self.agent, owner=self.admin, idempotency_key='b'
        )
        self.assertEqual(named.json()['owner'], self.admin)
        with mock.patch.object(ticket_rows.handoffs, 'schedule') as schedule:
            await self.tasks.set_outcome(
                self.org,
                short_id,
                'done_acted',
                'Opened a PR',
                tickets.Actor('agent', self.agent, 'harness'),
            )
        task = await self.ticket(short_id)
        self.assertEqual(
            (task['status'], task['assignee_kind'], task['assignee']),
            ('needs_review', 'person', None),
        )
        # The team is told in the channel of the agent.
        client = mock.AsyncMock()
        row, events = schedule.await_args.args
        with (
            mock.patch.object(lifespans, 'get_graph', return_value=self.graph),
            mock.patch.object(
                handoffs.valkey, 'get_client', return_value=client
            ),
        ):
            await handoffs.schedule(row, events)
            value = orjson.loads(client.eval.await_args.args[7])
            self.assertEqual(
                await handoffs._send(self.tasks, client, value), 1
            )
        entry = orjson.loads(client.xadd.await_args.args[1]['request'])
        self.assertEqual(
            {
                k: entry[k]
                for k in ('recipient', 'slack_channel', 'review', 'note')
            },
            {
                'recipient': None,
                'slack_channel': '#ops',
                'review': True,
                'note': 'Opened a PR',
            },
        )

    async def test_ticket_names_the_run_that_made_it(self) -> None:
        response = await self.make()
        task = await self.ticket(response.json()['task_id'])
        run = await self.tasks.workflow_run(self.org, task)
        assert run is not None
        self.assertEqual(
            (str(run['id']), run['workflow_slug'], run['workflow_name']),
            (self.run_id, self.slug, 'Nightly'),
        )
        self.assertIsNone(
            await self.tasks.workflow_run(self.org, {'origin': {}})
        )
        self.assertIsNone(await self.tasks.workflow_run('other', task))

    async def test_repeat_makes_no_second_ticket(self) -> None:
        first = await self.make()
        again = await self.make()
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json(), first.json())
        self.assertEqual(await self.count(), 1)
        # Another run makes its own ticket with the default key.
        await self.new_run()
        other = await self.make()
        self.assertNotEqual(other.json()['task_id'], first.json()['task_id'])
        # A custom key returns the ticket of the workflow, in any run.
        keyed = await self.make(idempotency_key='nightly-2026-12-01')
        await self.new_run()
        repeat = await self.make(
            idempotency_key='nightly-2026-12-01', title='Changed'
        )
        self.assertEqual(repeat.json()['task_id'], keyed.json()['task_id'])
        self.assertEqual(repeat.json()['title'], 'Audit')
        self.assertEqual(await self.count(), 3)

    async def test_key_of_a_ticket_the_workflow_did_not_make(self) -> None:
        # The person of the run made a ticket with the key first.
        await self.tasks.create(
            tickets.NewTask(
                organization_id=self.org,
                agent_id=None,
                agent_version=None,
                prompt_version=None,
                service_account_id=None,
                title='Mine',
                description='Mine.',
                origin_kind='human',
                origin_id=self.admin,
                origin={'kind': 'human', 'user': self.admin},
                idempotency_key='shared',
                owner=self.admin,
                budget=None,
                assignee_kind='person',
                assignee=self.admin,
            ),
            tickets.Actor('human', self.admin, 'web'),
            {},
        )
        response = await self.make(idempotency_key='shared')
        self.assert_refused(response, 409, 'task_key_conflict')
        self.assertEqual(await self.count(), 1)

    async def test_refusals(self) -> None:
        cases: list[tuple[dict[str, typing.Any], int, str]] = [
            ({'owner': 'nobody@example.com'}, 422, 'owner_not_member'),
            ({'assignee': 'nobody@example.com'}, 422, 'assignee_not_member'),
            ({'agent_id': 'no-such-agent'}, 422, 'agent_not_found'),
            ({'agent_id': self.off}, 409, 'agent_disabled'),
            # The owner of an agent ticket must be able to make tickets.
            (
                {'agent_id': self.agent, 'owner': self.plain},
                409,
                'owner_forbidden',
            ),
            ({'project': 'no-such-project'}, 422, 'project_not_found'),
            ({'roles': {'qa': 'nobody@example.com'}}, 422, 'role_not_member'),
            ({'due_date': '2026-02-30'}, 422, 'invalid_due_date'),
            ({'roles': {'': self.admin}}, 422, 'invalid_params'),
        ]
        for params, status, code in cases:
            with self.subTest(code=code):
                self.assert_refused(await self.make(**params), status, code)
        self.assertEqual(await self.count(), 0)

    async def test_the_ticket_joins_an_initiative(self) -> None:
        async with self.task_pool.connection() as conn:
            for key, status in (('CSL', 'active'), ('OLD', 'done')):
                await conn.execute(
                    'INSERT INTO tickets.initiatives (id, organization_id,'
                    ' key, name, description, level, kind, status, assignees,'
                    ' roles, guidance, approval, created_by) VALUES (%s, %s,'
                    " %s, %s, '', 'medium', 'stream', %s, '[]', '{}', '',"
                    " '{}',"
                    ' %s)',
                    (
                        uuid.uuid4(),
                        self.org,
                        key,
                        key,
                        status,
                        self.admin,
                    ),
                )
        response = await self.make(initiative='csl')
        self.assertEqual(response.status_code, 200, response.text)
        ticket = await self.ticket(response.json()['task_id'])
        self.assertEqual(ticket['initiative']['key'], 'CSL')
        await self.new_run()
        for key, status, code in (
            ('OLD', 409, 'initiative_closed'),
            ('NOPE', 422, 'initiative_not_found'),
        ):
            with self.subTest(key):
                self.assert_refused(
                    await self.make(initiative=key), status, code
                )

    async def test_activator_without_ticket_create_is_refused(self) -> None:
        with mock.patch.object(
            ticket_routes, 'may_create', return_value=False
        ):
            response = await self.make()
        self.assert_refused(response, 403, 'owner_forbidden')
        self.assertEqual(await self.count(), 0)

    async def test_custom_fields_are_checked_by_the_blueprints(self) -> None:
        label = f'stage-{uuid.uuid4().hex[:8]}'
        bp = models.Blueprint(
            name=f'Stage {label}',
            type='Ticket',
            filter={'label': [label]},
            json_schema=models.Schema.model_validate(
                {
                    'type': 'object',
                    'properties': {
                        'stage': {'type': 'string', 'enum': ['triage', 'live']}
                    },
                    'required': ['stage'],
                }
            ),
        )
        await self.graph.create(bp)
        self.nodes.append(bp.id)
        missing = await self.make(labels=[label])
        self.assert_refused(missing, 422, 'custom_fields_invalid')
        bad = await self.make(labels=[label], custom_fields={'stage': 'x'})
        self.assert_refused(bad, 422, 'custom_fields_invalid')
        response = await self.make(
            labels=[label], custom_fields={'stage': 'triage'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['stage'], 'triage')
        task = await self.ticket(response.json()['task_id'])
        self.assertEqual(task['custom_fields'], {'stage': 'triage'})

    async def test_gating_prerequisite_holds_an_agent_ticket(self) -> None:
        first = await self.make(idempotency_key='release')
        self.assertEqual(first.status_code, 200, first.text)
        release = first.json()['task_id']
        response = await self.make(
            agent_id=self.agent,
            idempotency_key='follow-up',
            requires=[{'ticket': release}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['status'], 'held')
        task = await self.ticket(body['task_id'])
        relations = await self.tasks.relations(task)
        self.assertEqual(
            [(r['short_id'], r['gates']) for r in relations['requires']],
            [(release, True)],
        )
        await self.tasks.set_outcome(
            self.org,
            release,
            'done_acted',
            'Released',
            tickets.Actor('user', self.admin, 'api'),
        )
        task = await self.ticket(body['task_id'])
        self.assertEqual(task['status'], 'queued')

    async def test_non_gating_prerequisite_is_a_link(self) -> None:
        first = await self.make(idempotency_key='release')
        release = first.json()['task_id']
        response = await self.make(
            agent_id=self.agent,
            idempotency_key='follow-up',
            requires=[{'ticket': release, 'gates': False}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['status'], 'queued')
        relations = await self.tasks.relations(
            await self.ticket(body['task_id'])
        )
        self.assertEqual(
            [(r['short_id'], r['gates']) for r in relations['requires']],
            [(release, False)],
        )

    async def test_unknown_prerequisite_is_refused(self) -> None:
        response = await self.make(
            agent_id=self.agent, requires=[{'ticket': 'T-999999'}]
        )
        self.assert_refused(response, 422, 'prerequisite_not_found')
        self.assertEqual(await self.count(), 0)

    async def test_run_end_does_not_cancel_the_ticket(self) -> None:
        response = await self.make(agent_id=self.agent)
        short_id = response.json()['task_id']
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE workflow_runtime.step_runs SET status = 'succeeded'"
                " WHERE run_id = %s AND node_id = 'make'",
                (self.run_id,),
            )
            await conn.execute(
                "UPDATE workflow_runtime.runs SET status = 'succeeded',"
                ' closed_at = NOW() WHERE id = %s',
                (self.run_id,),
            )
        orphans = await self.runs.orphan_agent_tasks()
        self.assertNotIn(
            (self.org, short_id),
            [(t['organization_id'], t['short_id']) for t in orphans],
        )
        task = await self.ticket(short_id)
        self.assertEqual((task['status'], task['control']), ('queued', 'run'))

    async def test_refuses_another_step_type(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, input) VALUES (%s,'
                " 'make', 'make', 'wait', 'Make', 'running', '{}')",
                (self.run_id,),
            )
        response = await self.client.post(self.step_url)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self.count(), 0)


class CreateTicketRedactionTestCase(unittest.TestCase):
    def test_step_hides_its_input_and_output(self) -> None:
        auth = permissions.AuthContext(
            user=None, auth_method='jwt', permissions=set()
        )
        run = workflow_runs._run_for(
            auth,
            {'origin_kind': 'manual', 'error': None, 'payload': {}},
            [
                {
                    'node_type': 'create_ticket',
                    'input': {'title': 'Secret'},
                    'output': {'title': 'Secret'},
                    'error': None,
                }
            ],
        )
        self.assertIsNone(run['steps'][0]['input'])
        self.assertIsNone(run['steps'][0]['output'])


class CreatedByWorkflowTestCase(unittest.TestCase):
    def test_created_by_workflow(self) -> None:
        self.assertIsNone(ticket_rows.created_by_workflow({'origin': None}))
        self.assertEqual(
            ticket_rows.created_by_workflow(
                {'origin': {'created_by_workflow': 'w1'}}
            ),
            'w1',
        )

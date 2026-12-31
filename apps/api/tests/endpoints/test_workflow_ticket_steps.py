"""Tests for the engine-only routes of the get_ticket and update_ticket
steps, and the reads and writes behind them."""

import datetime
import json
import re
import typing
import uuid
from unittest import mock

import httpx
from psycopg.types import json as pg_json

from apps.api.tests import support
from apps.api.tests.endpoints import test_workflow_runs
from imbi.api import harness, models, tickets
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import pull_requests as pr_endpoints
from imbi.api.endpoints import workflow_runs
from imbi.api.tickets import handoffs
from imbi.api.workflows import ticket_steps
from imbi.common import clickhouse, iggy
from imbi.common import deployments as deployment_nodes
from imbi.common.clickhouse import client as ch_client
from imbi.common.models import PullRequestRecord

MERGED_AT = datetime.datetime(2026, 1, 30, 15, 0, tzinfo=datetime.UTC)


def _pr(number: int, **values: typing.Any) -> dict[str, typing.Any]:
    """A ClickHouse ``pull_requests`` row."""
    return {
        'project_id': 'p1',
        'pr_number': number,
        'url': f'https://github.com/example/app/pull/{number}',
        'state': 'open',
        'draft': False,
        'merged': False,
        'merged_at': None,
        **values,
    }


class TicketStepTestCase(test_workflow_runs.WorkflowRunTestCase):
    """A run with a running step of ``step_type``, and a ticket."""

    step_type = 'get_ticket'
    route = 'get-ticket'

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        url = await self._workflow()
        self.slug = url.rsplit('/', 1)[1]
        response = await self.client.post(
            f'{url}/runs', json={'inputs': {'version': '1'}}
        )
        self.run_id = response.json()['id']
        self.step_url = f'{url}/runs/{self.run_id}/steps/step/{self.route}'
        engine = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-workflows', display_name='Imbi Workflows'
            ),
            auth_method='client_credentials',
        )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = lambda: engine
        overrides[organizations.member_org_id] = lambda: self.org
        await tickets.initialize()
        await harness.initialize()
        self.task_pool = tickets.create_pool()
        await self.task_pool.open()
        self.tasks = tickets.TicketStore(self.task_pool)
        self.addAsyncCleanup(self._cleanup_tasks)
        overrides[tickets._inject_store] = lambda: self.tasks
        suffix = uuid.uuid4().hex[:10]
        self.tester = f'tester-{suffix}@example.com'
        self.lead = f'lead-{suffix}@example.com'
        self.people = [self.tester, self.lead]
        for email in self.people:
            await self.graph.execute(
                'MATCH (o:Organization {{id: {org}}})'
                ' CREATE (u:User {{id: {email}, email: {email},'
                " display_name: 'P', is_active: true}})"
                " CREATE (u)-[:MEMBER_OF {{role: 'developer'}}]->(o)"
                ' RETURN u.id AS id',
                {'org': self.org, 'email': email},
                ['id'],
            )
        self.nodes: list[str] = list(self.people)
        self.addAsyncCleanup(self._cleanup_people)

    async def deployed_in(
        self, project: str, envs: list[tuple[str, int, bool]]
    ) -> list[str]:
        """Deploy ``project`` to new environments of
        ``(name, sort_order, terminal)``, creating the project when it
        does not exist. Return the environment slugs, made unique per
        test.
        """
        suffix = uuid.uuid4().hex[:6]
        await self.graph.execute(
            'MERGE (p:Project {{id: {project}}})'
            ' SET p.slug = {project}, p.name = {project}'
            ' RETURN p.id AS id',
            {'project': project},
            ['id'],
        )
        self.nodes.append(project)
        slugs: list[str] = []
        for name, sort_order, terminal in envs:
            slug = f'{name}-{suffix}'
            await self.graph.execute(
                'MATCH (p:Project {{id: {project}}})'
                ' CREATE (e:Environment {{id: {slug}, slug: {slug},'
                ' name: {slug}, sort_order: {sort_order},'
                ' terminal: {terminal}}})'
                ' CREATE (p)-[:DEPLOYED_IN]->(e)'
                ' RETURN e.id AS id',
                {
                    'project': project,
                    'slug': slug,
                    'sort_order': sort_order,
                    'terminal': terminal,
                },
                ['id'],
            )
            self.nodes.append(slug)
            slugs.append(slug)
        return slugs

    async def _cleanup_people(self) -> None:
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': self.nodes},
            ['ok'],
        )

    async def _cleanup_tasks(self) -> None:
        async with self.task_pool.connection() as conn:
            for table in ('ticket_projects', 'tickets', 'ticket_id_sequences'):
                await conn.execute(
                    f'DELETE FROM tickets.{table} WHERE organization_id = %s',
                    (self.org,),
                )
        await self.task_pool.close()

    async def ticket(self, **values: typing.Any) -> dict[str, typing.Any]:
        fields: dict[str, typing.Any] = {
            'organization_id': self.org,
            'agent_id': None,
            'agent_version': None,
            'prompt_version': None,
            'service_account_id': None,
            'title': 'Ship it',
            'description': 'Ship the thing.',
            'origin_kind': 'human',
            'origin_id': self.email,
            'origin': {'kind': 'human'},
            'idempotency_key': None,
            'owner': self.email,
            'budget': None,
            'assignee_kind': 'person',
            'assignee': self.email,
            **values,
        }
        task, _ = await self.tasks.create(
            tickets.NewTask(**fields),
            tickets.Actor('human', self.email, 'web'),
            {},
        )
        return task

    async def step(self, params: dict[str, typing.Any]) -> None:
        """Write the running step of the run with ``params``."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflow_runtime.step_runs'
                " WHERE run_id = %s AND node_id = 'step'",
                (self.run_id,),
            )
            await conn.execute(
                'INSERT INTO workflow_runtime.step_runs (run_id, node_id,'
                ' node_key, node_type, title, status, input)'
                " VALUES (%s, 'step', 'step', %s, 'Step', 'running', %s)",
                (
                    self.run_id,
                    self.step_type,
                    pg_json.Jsonb(params),
                ),
            )

    async def post(self, key: str | None = None) -> httpx.Response:
        # Keys stay between tests, so each call has its own.
        return await self.client.post(
            self.step_url,
            headers={
                'Idempotency-Key': f'{self.run_id}:{key or uuid.uuid4().hex}'
            },
        )


class GetTicketTestCase(TicketStepTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.rows: list[dict[str, typing.Any]] = []
        self.query = mock.AsyncMock(side_effect=lambda *_a, **_k: self.rows)
        patcher = mock.patch.object(clickhouse, 'query', self.query)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_reads_the_ticket(self) -> None:
        task = await self.ticket(
            labels=['api'],
            roles={'tester': self.tester},
            custom_fields={'stage': 'in_review'},
        )
        await self.step({'ticket': task['short_id']})
        response = await self.post()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['task_id'], task['short_id'])
        self.assertEqual(body['status'], 'open')
        self.assertEqual(body['stage'], 'in_review')
        self.assertEqual(body['owner'], self.email)
        self.assertEqual(body['assignee'], self.email)
        self.assertEqual(body['assignee_kind'], 'person')
        self.assertEqual(body['origin_kind'], 'human')
        self.assertEqual(body['roles'], {'tester': self.tester})
        self.assertEqual(body['labels'], ['api'])
        self.assertEqual(body['description'], 'Ship the thing.')
        self.assertFalse(body['session_open'])
        self.assertIsNone(body['workflow_run_status'])
        self.assertEqual(body['pull_requests'], [])

    async def _run_status(self, status: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET status = %s WHERE id = %s',
                (status, self.run_id),
            )

    async def test_reads_the_status_of_its_workflow_run(self) -> None:
        task = await self.ticket(
            origin={'kind': 'human', 'workflow_run_id': self.run_id},
        )
        await self.step({'ticket': task['short_id']})
        for status in ('running', 'failed'):
            await self._run_status(status)
            response = await self.post()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['workflow_run_status'], status)

    async def test_unknown_workflow_run_has_no_status(self) -> None:
        for run_id in (str(uuid.uuid4()), 'not-a-run'):
            task = await self.ticket(
                origin={'kind': 'human', 'workflow_run_id': run_id},
            )
            await self.step({'ticket': task['short_id']})
            response = await self.post()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIsNone(response.json()['workflow_run_status'])

    async def test_reads_the_project_types(self) -> None:
        suffix = uuid.uuid4().hex[:8]
        project, kind = f'project-{suffix}', f'library-{suffix}'
        await self.graph.execute(
            'CREATE (p:Project {{id: {project}, slug: {project},'
            ' name: {project}}})'
            ' CREATE (pt:ProjectType {{id: {kind}, slug: {kind},'
            ' name: {kind}}})'
            ' CREATE (p)-[:TYPE]->(pt)'
            ' RETURN p.id AS id',
            {'project': project, 'kind': kind},
            ['id'],
        )
        self.nodes += [project, kind]
        task = await self.ticket(projects=[(project, project)])
        await self.step({'ticket': task['short_id']})
        body = (await self.post()).json()
        self.assertEqual(body['project'], project)
        self.assertEqual(body['project_types'], [kind])

    async def test_no_project_has_no_project_types(self) -> None:
        task = await self.ticket()
        await self.step({'ticket': task['short_id']})
        self.assertEqual((await self.post()).json()['project_types'], [])

    async def test_pull_requests_of_descendants(self) -> None:
        parent = await self.ticket()
        child = await self.ticket(parent=parent['short_id'])
        grandchild = await self.ticket(parent=child['short_id'])
        url = 'https://github.com/example/app/pull/7'
        actor = tickets.Actor('human', self.email, 'web')
        # A reference to the same URL on the parent does not hide it.
        await self.tasks.add_link(
            self.org, parent['short_id'], tickets.Link(url + '/'), actor
        )
        await self.tasks.add_link(
            self.org,
            grandchild['short_id'],
            tickets.Link(url, kind='pull_request'),
            actor,
        )
        self.rows = [_pr(7, merged=True, state='closed', merged_at=MERGED_AT)]
        await self.step({'ticket': parent['short_id']})
        response = await self.post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [(p['url'], p['state']) for p in response.json()['pull_requests']],
            [(url, 'merged')],
        )
        _, params = self.query.call_args.args
        self.assertEqual(params['urls'], [url])

    async def test_pull_requests_from_links_and_keys(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        await self.tasks.add_link(
            self.org,
            short_id,
            tickets.Link(
                'https://github.com/example/app/pull/1/',
                kind='pull_request',
            ),
            actor,
        )
        await self.tasks.add_link(
            self.org,
            short_id,
            tickets.Link('https://github.com/other/lib/pull/4', 'Lib'),
            actor,
        )
        await self.tasks.add_link(
            self.org,
            short_id,
            tickets.Link(
                'https://github.com/other/lib/pull/5', kind='pull_request'
            ),
            actor,
        )
        self.rows = [
            _pr(
                1,
                merged=True,
                state='closed',
                merged_at=MERGED_AT,
                merge_sha='a' * 40,
            ),
            _pr(2, draft=True),
            _pr(3, state='closed'),
        ]
        with mock.patch.object(
            ticket_steps,
            '_environments',
            mock.AsyncMock(
                return_value={
                    'https://github.com/example/app/pull/1': ['testing']
                }
            ),
        ):
            await self.step({'ticket': short_id})
            response = await self.post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()['pull_requests'],
            [
                {
                    'url': 'https://github.com/example/app/pull/1',
                    'repo': 'example/app',
                    'number': 1,
                    'state': 'merged',
                    'merged_at': MERGED_AT.isoformat(),
                    'merge_sha': 'a' * 40,
                    'environments': ['testing'],
                    'project_environments': [],
                },
                {
                    'url': 'https://github.com/other/lib/pull/5',
                    'repo': 'other/lib',
                    'number': 5,
                    'state': None,
                    'merged_at': None,
                    'merge_sha': None,
                    'environments': [],
                    'project_environments': [],
                },
                *(
                    {
                        'url': f'https://github.com/example/app/pull/{n}',
                        'repo': 'example/app',
                        'number': n,
                        'state': state,
                        'merged_at': None,
                        'merge_sha': None,
                        'environments': [],
                        'project_environments': [],
                    }
                    for n, state in ((2, 'draft'), (3, 'closed'))
                ),
            ],
        )
        sql, params = self.query.call_args.args
        self.assertIn('ORDER BY lower(url) IN {urls:Array(String)} DESC', sql)
        self.assertIn('OR match(head_ref, {pattern:String})', sql)
        self.assertEqual(
            sorted(params['urls']),
            [
                'https://github.com/example/app/pull/1',
                'https://github.com/other/lib/pull/5',
            ],
        )
        self.assertEqual(params['pattern'], ticket_steps.key_pattern(short_id))
        self.assertEqual(
            self.query.call_args.kwargs['project_ids'], [(self.project,)]
        )

    async def test_pull_request_has_its_project_environment_chain(
        self,
    ) -> None:
        # Created out of order: the chain follows sort_order.
        production, testing, staging = await self.deployed_in(
            self.project,
            [
                ('production', 30, True),
                ('testing', 10, False),
                ('staging', 20, False),
            ],
        )
        task = await self.ticket()
        self.rows = [_pr(1, project_id=self.project, state='open')]
        await self.step({'ticket': task['short_id']})
        response = await self.post()
        self.assertEqual(response.status_code, 200, response.text)
        [pr] = response.json()['pull_requests']
        self.assertEqual(
            pr['project_environments'],
            [
                {'slug': testing, 'terminal': False},
                {'slug': staging, 'terminal': False},
                {'slug': production, 'terminal': True},
            ],
        )

    async def test_queries_only_the_links_it_returns(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        total = ticket_steps.MAX_PULL_REQUESTS + 5
        urls = [
            f'https://github.com/example/app/pull/{n}'
            for n in range(1, total + 1)
        ]
        # The same pull request again, before the limit, is not a
        # second link: it does not push a link out of the response.
        for url in [urls[0], urls[0] + '/', *urls[1:]]:
            await self.tasks.add_link(
                self.org,
                short_id,
                tickets.Link(url, kind='pull_request'),
                actor,
            )
        await self.step({'ticket': short_id})
        response = await self.post()
        self.assertEqual(response.status_code, 200, response.text)
        returned = [pr['url'] for pr in response.json()['pull_requests']]
        self.assertEqual(returned, urls[: ticket_steps.MAX_PULL_REQUESTS])
        _sql, params = self.query.call_args.args
        self.assertEqual(len(params['urls']), ticket_steps.MAX_PULL_REQUESTS)
        self.assertEqual(sorted(params['urls']), sorted(returned))

    async def test_not_found(self) -> None:
        await self.step({'ticket': 'T-999999'})
        response = await self.post()
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'ticket_not_found'
        )

    async def test_clickhouse_down_is_retried(self) -> None:
        task = await self.ticket()
        self.query.side_effect = RuntimeError('down')
        await self.step({'ticket': task['short_id']})
        response = await self.post()
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'pull_requests_unavailable'
        )
        self.assertTrue(response.json()['detail']['retry'])

    async def test_refuses_another_step_type(self) -> None:
        await self.step({'ticket': 'T-1'})
        self.step_url = self.step_url.replace('get-ticket', 'update-ticket')
        response = await self.post()
        self.assertEqual(response.status_code, 409, response.text)


class GetTicketClickhouseTestCase(TicketStepTestCase):
    """``get_ticket`` against a live ClickHouse."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # ``Clickhouse`` is a process-wide singleton bound to the loop
        # that opened it, so take a private instance for this test.
        self._previous = ch_client.Clickhouse._instance
        ch_client.Clickhouse._instance = None
        self.addAsyncCleanup(self._restore_clickhouse)
        await clickhouse.initialize()
        await clickhouse.setup_schema()

    async def _restore_clickhouse(self) -> None:
        await clickhouse.aclose()
        ch_client.Clickhouse._instance = self._previous

    async def test_shared_repository_rows_do_not_fill_the_limit(
        self,
    ) -> None:
        # A second project of the organization with the same repository
        # has its own row of each pull request.
        other = f'{self.project}-fork'
        await self.graph.execute(
            'MATCH (t:Team {{id: {team}}})'
            ' CREATE (p:Project {{id: {project}, slug: {project},'
            " name: 'Fork'}})-[:OWNED_BY]->(t)"
            ' RETURN p.id AS id',
            {'team': self.team, 'project': other},
            ['id'],
        )
        self.nodes.append(other)
        repo = f'https://github.com/live-{uuid.uuid4().hex[:8]}/app'
        task = await self.ticket()
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        for n in (1, 2):
            await self.tasks.add_link(
                self.org,
                short_id,
                tickets.Link(f'{repo}/pull/{n}', kind='pull_request'),
                actor,
            )
        start = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        records = [
            PullRequestRecord(
                project_id=project,
                pr_id=f'{project}-{n}',
                pr_number=n,
                title='Seeded',
                url=f'{repo}/pull/{n}',
                state='open',
                author='octocat',
                draft=False,
                merged=False,
                # The rows of pull request 1 sort first.
                created_at=start + datetime.timedelta(days=n),
                updated_at=start + datetime.timedelta(days=n),
                # Not on the row that the query keeps.
                merge_commit_sha='a' * 40 if project == other else '',
            )
            for n, project in (
                (1, self.project),
                (1, other),
                (2, self.project),
            )
        ]
        with support.sink_to_clickhouse():
            await iggy.publish('pull_requests', 'github', records)
        await self.step({'ticket': short_id})
        with (
            mock.patch.object(ticket_steps, 'MAX_PULL_REQUESTS', 2),
            mock.patch.object(
                ticket_steps,
                '_environments',
                wraps=ticket_steps._environments,
            ) as environments,
        ):
            response = await self.post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [
                (pr['url'], pr['state'])
                for pr in response.json()['pull_requests']
            ],
            [(f'{repo}/pull/1', 'open'), (f'{repo}/pull/2', 'open')],
        )
        self.assertEqual(
            [pr['merge_sha'] for pr in response.json()['pull_requests']],
            ['a' * 40, None],
        )
        # The environments read every project of each pull request.
        _, rows = environments.await_args.args
        self.assertEqual(
            [sorted(row['project_ids']) for row in rows],
            [sorted([self.project, other]), [self.project]],
        )


class KeyPatternTestCase(TicketStepTestCase):
    async def test_matches_only_the_key(self) -> None:
        pattern = re.compile(ticket_steps.key_pattern('T-12'))
        for text in ('T-12: fix', 'feature/t-12-fix', '[T-012] x', 'T-12'):
            self.assertTrue(pattern.search(text), text)
        for text in ('T-123: fix', 'XT-12', 'T-1', 'T-12a'):
            self.assertFalse(pattern.search(text), text)

    async def test_environments_after_the_merge(self) -> None:
        def state(slug: str, started: datetime.datetime) -> typing.Any:
            node = mock.Mock(started_at=started)
            return deployment_nodes.EnvironmentReleaseState(
                'p1', {'slug': slug}, node, node
            )

        states = [
            state('testing', MERGED_AT + datetime.timedelta(hours=1)),
            state('production', MERGED_AT - datetime.timedelta(hours=1)),
        ]
        with mock.patch.object(
            deployment_nodes,
            'current_and_latest_from_state',
            mock.AsyncMock(return_value=states),
        ):
            reached = await ticket_steps._environments(
                self.graph,
                [
                    _pr(1, merged=True, merged_at=MERGED_AT),
                    _pr(2),
                ],
            )
        self.assertEqual(
            reached, {'https://github.com/example/app/pull/1': ['testing']}
        )

    async def test_environments_of_each_project_of_a_repository(
        self,
    ) -> None:
        def state(
            project: str, slug: str
        ) -> deployment_nodes.EnvironmentReleaseState:
            node = mock.Mock(
                started_at=MERGED_AT + datetime.timedelta(hours=1)
            )
            return deployment_nodes.EnvironmentReleaseState(
                project, {'slug': slug}, node, node
            )

        load = mock.AsyncMock(
            return_value=[state('p1', 'testing'), state('p2', 'production')]
        )
        with mock.patch.object(
            deployment_nodes, 'current_and_latest_from_state', load
        ):
            reached = await ticket_steps._environments(
                self.graph,
                [
                    _pr(
                        1,
                        merged=True,
                        merged_at=MERGED_AT,
                        project_ids=['p1', 'p2'],
                    )
                ],
            )
        self.assertEqual(
            reached,
            {
                'https://github.com/example/app/pull/1': [
                    'production',
                    'testing',
                ]
            },
        )
        _, projects = load.await_args.args
        self.assertEqual(projects, ['p1', 'p2'])

    async def test_project_environments_union_of_projects(self) -> None:
        suffix = uuid.uuid4().hex[:6]
        apis, config = f'apis-{suffix}', f'config-{suffix}'
        testing, production = await self.deployed_in(
            apis, [('testing', 10, False), ('production', 30, True)]
        )
        infrastructure, shared = await self.deployed_in(
            config, [('infrastructure', 20, True), ('shared', 30, True)]
        )
        # Both projects deploy to the shared environment: it is listed
        # once.
        await self.graph.execute(
            'MATCH (p:Project {{id: {project}}}),'
            ' (e:Environment {{id: {env}}})'
            ' CREATE (p)-[:DEPLOYED_IN]->(e) RETURN e.id AS id',
            {'project': apis, 'env': shared},
            ['id'],
        )
        with mock.patch.object(
            self.graph, 'execute', wraps=self.graph.execute
        ) as execute:
            chains = await ticket_steps._project_environments(
                self.graph,
                [
                    _pr(1, project_id=apis, project_ids=[apis, config]),
                    _pr(2, project_id=config),
                ],
            )
        # One query for every project of the pull requests.
        self.assertEqual(execute.await_count, 1)
        self.assertEqual(
            chains,
            {
                'https://github.com/example/app/pull/1': [
                    {'slug': testing, 'terminal': False},
                    {'slug': infrastructure, 'terminal': True},
                    {'slug': production, 'terminal': True},
                    {'slug': shared, 'terminal': True},
                ],
                'https://github.com/example/app/pull/2': [
                    {'slug': infrastructure, 'terminal': True},
                    {'slug': shared, 'terminal': True},
                ],
            },
        )

    async def test_project_environments_empty_without_environments(
        self,
    ) -> None:
        bare = f'bare-{uuid.uuid4().hex[:6]}'
        await self.deployed_in(bare, [])
        chains = await ticket_steps._project_environments(
            self.graph, [_pr(1, project_id=bare)]
        )
        self.assertEqual(chains, {'https://github.com/example/app/pull/1': []})
        self.assertEqual(
            await ticket_steps._project_environments(self.graph, []), {}
        )


class UpdateTicketTestCase(TicketStepTestCase):
    step_type = 'update_ticket'
    route = 'update-ticket'

    async def update(
        self, params: dict[str, typing.Any], key: str | None = None
    ) -> httpx.Response:
        await self.step(params)
        return await self.post(key)

    async def get(self, short_id: str) -> dict[str, typing.Any]:
        task = await self.tasks.get(self.org, short_id)
        assert task is not None
        return task

    async def events(self, short_id: str) -> list[dict[str, typing.Any]]:
        task = await self.get(short_id)
        return await self.tasks.events(task['id'], 0, 1000)

    async def stage_blueprint(self, label: str) -> None:
        bp = models.Blueprint(
            name=f'Stage {label}',
            type='Ticket',
            filter={'label': [label]},
            json_schema=models.Schema.model_validate(
                {
                    'type': 'object',
                    'properties': {'stage': {'type': 'string'}},
                }
            ),
        )
        await self.graph.create(bp)
        self.nodes.append(bp.id)

    async def test_fields(self) -> None:
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        task = await self.ticket(
            labels=[label, 'old'],
            roles={'tester': self.lead},
            due_date=datetime.date(2026, 1, 1),
        )
        short_id = task['short_id']
        response = await self.update(
            {
                'ticket': short_id,
                'stage': 'in_review',
                'labels_add': ['New One'],
                'labels_remove': ['old'],
                'roles': {'Product Owner': self.lead, 'tester': self.tester},
                'due_date': '2026-02-03',
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'task_id': short_id,
                'stage': 'in_review',
                'custom_fields': {'stage': 'in_review'},
                'assignee': self.email,
                'assignee_kind': 'person',
                'roles': {'tester': self.tester, 'product-owner': self.lead},
                'labels': [label, 'new-one'],
                'initiative': None,
                'changed': True,
                'handed_off': None,
                'stage_refused': False,
                'status': 'open',
                'status_refused': False,
                'error': None,
            },
        )
        task = await self.get(short_id)
        self.assertEqual(task['due_date'], datetime.date(2026, 2, 3))
        changes = {
            e['type']: e
            for e in await self.events(short_id)
            if e['type'].endswith('.changed')
        }
        self.assertEqual(
            set(changes),
            {
                'labels.changed',
                'roles.changed',
                'due_date.changed',
                'custom_fields.changed',
            },
        )
        labels = changes['labels.changed']
        self.assertEqual(
            (labels['actor_kind'], labels['actor_id']),
            ('system', 'imbi-workflows'),
        )
        # "" clears the due date. A repeat changes nothing.
        response = await self.update({'ticket': short_id, 'due_date': ''})
        self.assertTrue(response.json()['changed'])
        self.assertIsNone((await self.get(short_id))['due_date'])
        response = await self.update({'ticket': short_id, 'due_date': ''})
        self.assertFalse(response.json()['changed'])

    async def role_events(self, short_id: str) -> list[dict[str, typing.Any]]:
        return [
            e
            for e in await self.events(short_id)
            if e['type'] == 'roles.changed'
        ]

    async def test_null_clears_a_role(self) -> None:
        task = await self.ticket(
            roles={'tester': self.tester, 'product-owner': self.lead}
        )
        short_id = task['short_id']
        response = await self.update(
            {'ticket': short_id, 'roles': {'Tester': None}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body['changed'])
        self.assertEqual(body['roles'], {'product-owner': self.lead})
        self.assertEqual(
            (await self.get(short_id))['roles'], {'product-owner': self.lead}
        )
        [event] = await self.role_events(short_id)
        self.assertEqual(
            event['payload'],
            {
                'from': {'tester': self.tester, 'product-owner': self.lead},
                'to': {'product-owner': self.lead},
            },
        )

    async def test_null_on_an_unset_role_changes_nothing(self) -> None:
        task = await self.ticket(roles={'product-owner': self.lead})
        short_id = task['short_id']
        response = await self.update(
            {'ticket': short_id, 'roles': {'tester': None}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body['changed'])
        self.assertEqual(body['roles'], {'product-owner': self.lead})
        self.assertEqual(await self.role_events(short_id), [])

    async def test_set_and_clear_roles_in_one_step(self) -> None:
        task = await self.ticket(roles={'tester': self.tester})
        short_id = task['short_id']
        response = await self.update(
            {
                'ticket': short_id,
                'roles': {'tester': None, 'product-owner': self.lead},
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()['roles'], {'product-owner': self.lead}
        )
        [event] = await self.role_events(short_id)
        self.assertEqual(
            event['payload'],
            {
                'from': {'tester': self.tester},
                'to': {'product-owner': self.lead},
            },
        )

    async def test_stage_from_guards_the_move(self) -> None:
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        task = await self.ticket(labels=[label])
        short_id = task['short_id']
        # No stage yet: "" matches it.
        for stage, stage_from, expected, refused in (
            ('building', ['planned'], None, True),
            ('building', ['', 'planned'], 'building', False),
            ('planned', ['planned'], 'building', True),
            ('done', ['building', 'testing'], 'done', False),
        ):
            response = await self.update(
                {
                    'ticket': short_id,
                    'stage': stage,
                    'stage_from': stage_from,
                }
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body['stage'], expected, stage)
            self.assertEqual(body['stage_refused'], refused, stage)
            self.assertEqual(body['changed'], not refused, stage)

    async def test_stage_starts_a_fields_changed_run(self) -> None:
        """A stage that an ``update_ticket`` step sets writes the
        ``fields_outbox`` row of ``ticket_fields_changed``; a comment of
        the step writes none of ``ticket_commented``."""
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        task = await self.ticket(labels=[label])
        with mock.patch.object(
            tickets.store, '_fields_filter', mock.AsyncMock(return_value=True)
        ):
            response = await self.update(
                {'ticket': task['short_id'], 'stage': 'implementing'}
            )
        self.assertEqual(response.status_code, 200, response.text)
        [row] = await self.tasks.field_changes(task['id'])
        self.assertEqual(
            row['changes'],
            [{'field': 'stage', 'from': None, 'to': 'implementing'}],
        )
        # A workflow made the write: its runs count in the lineage cap.
        self.assertFalse(row['by_person'])

    async def test_labels_start_a_labels_changed_run(self) -> None:
        """Labels that an ``update_ticket`` step adds and removes write
        the ``labels`` of a ``fields_outbox`` row, as a person's write
        does."""
        task = await self.ticket(labels=['old'])
        with mock.patch.object(
            tickets.store, '_labels_filter', mock.AsyncMock(return_value=True)
        ):
            response = await self.update(
                {
                    'ticket': task['short_id'],
                    'labels_add': ['Ticket Flow'],
                    'labels_remove': ['old'],
                }
            )
        self.assertEqual(response.status_code, 200, response.text)
        [row] = await self.tasks.field_changes(task['id'])
        self.assertEqual(
            (row['changes'], row['labels']),
            ([], {'added': ['ticket-flow'], 'removed': ['old']}),
        )

    async def test_type(self) -> None:
        """The blueprints of the new type check the stage that the same
        step sets."""
        label = f'type-{uuid.uuid4().hex[:8]}'
        bp = models.Blueprint(
            name=f'Type {label}',
            type='Ticket',
            filter={'label': [label], 'ticket_type': ['feature']},
            json_schema=models.Schema.model_validate(
                {
                    'type': 'object',
                    'properties': {'stage': {'type': 'string'}},
                }
            ),
        )
        await self.graph.create(bp)
        self.nodes.append(bp.id)
        task = await self.ticket(labels=[label])
        self.assertEqual(task['type'], 'task')
        params = {'ticket': task['short_id'], 'stage': 'analysis'}
        response = await self.update(params)
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.update({**params, 'type': 'feature'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['stage'], 'analysis')
        self.assertEqual((await self.get(task['short_id']))['type'], 'feature')
        [event] = [
            e
            for e in await self.events(task['short_id'])
            if e['type'] == 'type.changed'
        ]
        self.assertEqual(event['payload'], {'from': 'task', 'to': 'feature'})

    async def test_stage_needs_a_blueprint(self) -> None:
        task = await self.ticket()
        response = await self.update(
            {'ticket': task['short_id'], 'stage': 'done'}
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'custom_fields_invalid'
        )

    async def custom_blueprint(self, label: str) -> None:
        bp = models.Blueprint(
            name=f'Design {label}',
            type='Ticket',
            filter={'label': [label]},
            json_schema=models.Schema.model_validate(
                {
                    'type': 'object',
                    'properties': {
                        'stage': {'type': 'string'},
                        'design': {'type': 'string'},
                    },
                }
            ),
        )
        await self.graph.create(bp)
        self.nodes.append(bp.id)

    async def test_custom_fields(self) -> None:
        label = f'design-{uuid.uuid4().hex[:8]}'
        await self.custom_blueprint(label)
        task = await self.ticket(
            labels=[label], custom_fields={'stage': 'analysis'}
        )
        short_id = task['short_id']
        response = await self.update(
            {
                'ticket': short_id,
                'stage': 'implementing',
                'custom_fields': {'design': 'Add a retry.'},
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body['changed'])
        self.assertEqual(body['stage'], 'implementing')
        self.assertEqual(
            body['custom_fields'],
            {'stage': 'implementing', 'design': 'Add a retry.'},
        )
        # A repeat changes nothing; null clears the field.
        response = await self.update(
            {'ticket': short_id, 'custom_fields': {'design': 'Add a retry.'}}
        )
        self.assertFalse(response.json()['changed'])
        response = await self.update(
            {'ticket': short_id, 'custom_fields': {'design': None}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['custom_fields'].get('design'))
        self.assertEqual(response.json()['stage'], 'implementing')

    async def test_stage_refused_changes_nothing(self) -> None:
        label = f'design-{uuid.uuid4().hex[:8]}'
        await self.custom_blueprint(label)
        task = await self.ticket(
            labels=[label], custom_fields={'stage': 'review'}
        )
        short_id = task['short_id']
        before = await self.events(short_id)
        response = await self.update(
            {
                'ticket': short_id,
                'stage': 'implementing',
                'stage_from': ['analysis'],
                'custom_fields': {'design': 'Add a retry.'},
                'labels_add': ['refused'],
                'comment': 'Designed.',
                'hand_off': {'email': self.email},
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body['stage_refused'])
        self.assertFalse(body['changed'])
        self.assertEqual(body['custom_fields'], {'stage': 'review'})
        self.assertIsNone(body['handed_off'])
        # No field, label, comment, or hand-off event.
        self.assertEqual(await self.events(short_id), before)
        after = await self.get(short_id)
        self.assertEqual(after['custom_fields'], {'stage': 'review'})

    async def test_stage_refused_without_a_stage(self) -> None:
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        task = await self.ticket(
            labels=[label], custom_fields={'stage': 'building'}
        )
        short_id = task['short_id']
        before = await self.events(short_id)
        response = await self.update(
            {'ticket': short_id, 'stage_from': ['planned'], 'comment': 'Hi'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['stage_refused'])
        self.assertEqual(await self.events(short_id), before)
        response = await self.update(
            {'ticket': short_id, 'stage_from': ['building'], 'comment': 'Hi'}
        )
        self.assertFalse(response.json()['stage_refused'])
        self.assertTrue(response.json()['changed'])

    async def test_stage_refused_skips_checking_the_changes(self) -> None:
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        task = await self.ticket(
            labels=[label], custom_fields={'stage': 'building'}
        )
        response = await self.update(
            {
                'ticket': task['short_id'],
                'stage': 'done',
                'stage_from': ['planned'],
                'due_date': 'soon',
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['stage_refused'])

    async def test_custom_field_needs_a_blueprint(self) -> None:
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        task = await self.ticket(labels=[label])
        response = await self.update(
            {'ticket': task['short_id'], 'custom_fields': {'design': 'x'}}
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'custom_fields_invalid'
        )

    async def test_comment_once_per_key(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        params = {
            'ticket': short_id,
            'comment': 'PR merged',
            'comment_key': 'merged:1',
        }
        response = await self.update(params)
        self.assertTrue(response.json()['changed'])
        response = await self.update(params)
        self.assertEqual(response.status_code, 200, response.text)
        turns = [e for e in await self.events(short_id) if e['type'] == 'turn']
        self.assertEqual(len(turns), 1)
        self.assertEqual(
            turns[0]['payload'],
            {'body': 'PR merged', 'comment_key': 'merged:1'},
        )
        self.assertEqual(turns[0]['actor_kind'], 'system')
        self.assertFalse(response.json()['changed'])
        # A workflow comment starts no ticket_commented run.
        async with self.task_pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM tickets.comment_outbox'
                ' WHERE ticket_id = %s',
                (task['id'],),
            )
            row = await cursor.fetchone()
        self.assertEqual(row[0] if row else None, 0)

    async def test_comment_key_defaults_to_the_step(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        first = await self.update({'ticket': short_id, 'comment': 'Hi'})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertTrue(first.json()['changed'])
        # Another call of the same step, with a new idempotency key.
        second = await self.post()
        self.assertEqual(second.status_code, 200, second.text)
        self.assertFalse(second.json()['changed'])
        turns = [e for e in await self.events(short_id) if e['type'] == 'turn']
        self.assertEqual(len(turns), 1)
        self.assertEqual(
            turns[0]['payload']['comment_key'], f'{self.run_id}:step'
        )

    async def test_repeat_returns_the_first_result(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        params = {'ticket': short_id, 'labels_add': ['one']}
        first = await self.update(params, key='same')
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual((await self.get(short_id))['labels'], ['one'])
        await self.tasks.set_fields(
            self.org,
            short_id,
            {'labels': []},
            tickets.Actor('human', self.email, 'web'),
        )
        second = await self.post('same')
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json(), first.json())
        self.assertEqual((await self.get(short_id))['labels'], [])

    async def test_refusal_after_a_write_is_kept(self) -> None:
        task = await self.ticket(assignee=self.lead)
        short_id = task['short_id']
        params = {
            'ticket': short_id,
            'labels_add': ['one'],
            'hand_off': {'email': self.tester},
        }
        with mock.patch.object(
            self.tasks,
            'hand_off_changed',
            mock.AsyncMock(side_effect=tickets.SessionOpen(short_id)),
        ):
            first = await self.update(params, key='partial')
        self.assertEqual(first.status_code, 200, first.text)
        body = first.json()
        self.assertEqual(body['error'], 'session_open')
        self.assertIs(body['handed_off'], False)
        self.assertTrue(body['changed'])
        self.assertEqual(body['labels'], ['one'])
        # A repeat with the key gets the same result and writes nothing.
        await self.tasks.set_fields(
            self.org,
            short_id,
            {'labels': []},
            tickets.Actor('human', self.email, 'web'),
        )
        second = await self.post('partial')
        self.assertEqual(second.json(), body)
        self.assertEqual((await self.get(short_id))['labels'], [])

    async def test_refusal_before_a_write_is_an_error(self) -> None:
        task = await self.ticket(assignee=self.lead)
        with mock.patch.object(
            self.tasks,
            'hand_off_changed',
            mock.AsyncMock(side_effect=tickets.SessionOpen(task['short_id'])),
        ):
            response = await self.update(
                {
                    'ticket': task['short_id'],
                    'hand_off': {'email': self.tester},
                }
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'session_open')

    async def test_stale_labels_are_refused(self) -> None:
        task = await self.ticket(labels=['base'])
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        real = self.tasks.set_fields_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another writer adds a label after the step read the ticket.
            await real(
                self.org, short_id, {'labels': ['base', 'urgent']}, actor
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'set_fields_changed', racing):
            response = await self.update(
                {'ticket': short_id, 'labels_add': ['qa']}
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_changed')
        self.assertEqual(
            (await self.get(short_id))['labels'], ['base', 'urgent']
        )

    async def _race_stage(
        self, moved_to: str, stage_from: list[str]
    ) -> tuple[str, httpx.Response]:
        """Move a ``building`` ticket to ``moved_to`` after the step
        read it, and return the ticket and the step response."""
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        task = await self.ticket(labels=[label])
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        real = self.tasks.set_fields_changed
        await real(
            self.org, short_id, {'custom_fields': {'stage': 'building'}}, actor
        )

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            await real(
                self.org,
                short_id,
                {'custom_fields': {'stage': moved_to}},
                actor,
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'set_fields_changed', racing):
            response = await self.update(
                {'ticket': short_id, 'stage': 'done', 'stage_from': stage_from}
            )
        return short_id, response

    async def test_stage_moved_within_stage_from_is_applied(self) -> None:
        short_id, response = await self._race_stage(
            'testing', ['building', 'testing']
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['stage'], 'done')
        self.assertTrue(response.json()['changed'])

    async def test_stage_moved_outside_stage_from_is_refused(self) -> None:
        short_id, response = await self._race_stage('released', ['building'])
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_changed')
        task = await self.get(short_id)
        self.assertEqual(task['custom_fields']['stage'], 'released')

    async def test_reopen_checks_the_labels_that_the_plan_read(self) -> None:
        task = await self.ticket(labels=['base'])
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        await self.tasks.set_person_status(
            self.org, short_id, 'closed', actor, outcome='done_acted'
        )
        real = self.tasks.reopen

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another writer reopens, changes the labels, and closes
            # again before the step reopens the ticket.
            await real(
                self.org,
                short_id,
                'Again',
                actor,
                tickets.HandOff('person', assignee=self.email),
            )
            await self.tasks.set_fields(
                self.org, short_id, {'labels': ['base', 'urgent']}, actor
            )
            await self.tasks.set_person_status(
                self.org, short_id, 'closed', actor, outcome='done_acted'
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'reopen', racing):
            response = await self.update(
                {'ticket': short_id, 'reopen': True, 'labels_add': ['qa']}
            )
        # The reopen committed, so the refusal is the step result.
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['error'], 'ticket_changed')
        self.assertTrue(body['changed'])
        self.assertEqual(
            (await self.get(short_id))['labels'], ['base', 'urgent']
        )

    def _reopen_racing(
        self, short_id: str, changes: dict[str, typing.Any]
    ) -> typing.Any:
        """Return a ``reopen`` that first lets another writer reopen
        the ticket, write ``changes``, and close it again."""
        actor = tickets.Actor('human', self.email, 'web')
        real = self.tasks.reopen

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            await real(
                self.org,
                short_id,
                'Again',
                actor,
                tickets.HandOff('person', assignee=self.email),
            )
            await self.tasks.set_fields(self.org, short_id, changes, actor)
            await self.tasks.set_person_status(
                self.org, short_id, 'closed', actor, outcome='done_acted'
            )
            return await real(*args, **kw)

        return racing

    async def test_refusal_after_a_reopen_hand_off_is_handed_off(
        self,
    ) -> None:
        task = await self.ticket(labels=['base'])
        short_id = task['short_id']
        await self.tasks.set_person_status(
            self.org,
            short_id,
            'closed',
            tickets.Actor('human', self.email, 'web'),
            outcome='done_acted',
        )
        racing = self._reopen_racing(short_id, {'labels': ['base', 'urgent']})
        with mock.patch.object(self.tasks, 'reopen', racing):
            response = await self.update(
                {
                    'ticket': short_id,
                    'reopen': True,
                    'labels_add': ['qa'],
                    'hand_off': {'email': self.tester},
                }
            )
        # The reopen gave the ticket to the target before the field
        # write was refused.
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['error'], 'ticket_changed')
        self.assertIs(body['handed_off'], True)
        self.assertEqual(body['assignee'], self.tester)

    async def test_stage_moved_before_the_reopen_is_kept(self) -> None:
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        task = await self.ticket(
            labels=[label], custom_fields={'stage': 'building'}
        )
        short_id = task['short_id']
        await self.tasks.set_person_status(
            self.org,
            short_id,
            'closed',
            tickets.Actor('human', self.email, 'web'),
            outcome='done_acted',
        )
        racing = self._reopen_racing(
            short_id, {'custom_fields': {'stage': 'released'}}
        )
        with mock.patch.object(self.tasks, 'reopen', racing):
            response = await self.update(
                {
                    'ticket': short_id,
                    'reopen': True,
                    'stage': 'done',
                    'stage_from': ['building'],
                }
            )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['error'], 'ticket_changed')
        self.assertTrue(body['changed'])
        task = await self.get(short_id)
        self.assertEqual(task['custom_fields']['stage'], 'released')

    async def test_stage_after_a_label_change_is_refused(self) -> None:
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        task = await self.ticket(
            labels=[label], custom_fields={'stage': 'building'}
        )
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        real = self.tasks.set_fields_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another writer adds a label after the step checked the
            # stage against the blueprints of the labels it read.
            await real(
                self.org, short_id, {'labels': [label, 'urgent']}, actor
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'set_fields_changed', racing):
            response = await self.update({'ticket': short_id, 'stage': 'done'})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_changed')
        task = await self.get(short_id)
        self.assertEqual(task['custom_fields']['stage'], 'building')

    async def test_closed_ticket_to_its_assignee_is_refused(self) -> None:
        task = await self.ticket(assignee=self.tester)
        short_id = task['short_id']
        await self.tasks.set_person_status(
            self.org,
            short_id,
            'closed',
            tickets.Actor('human', self.email, 'web'),
            outcome='done_acted',
        )
        response = await self.update(
            {'ticket': short_id, 'hand_off': {'email': self.tester}}
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_closed')

    async def test_changed_comes_from_the_locked_fields(self) -> None:
        task = await self.ticket(due_date=datetime.date(2026, 1, 1))
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        real = self.tasks.set_fields_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another writer moves the due date; the step puts it back.
            await real(
                self.org,
                short_id,
                {'due_date': datetime.date(2026, 5, 5)},
                actor,
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'set_fields_changed', racing):
            response = await self.update(
                {'ticket': short_id, 'due_date': '2026-01-01'}
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['changed'])
        self.assertEqual(
            (await self.get(short_id))['due_date'], datetime.date(2026, 1, 1)
        )

    async def test_changed_comes_from_the_locked_comment(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        real = self.tasks.reply_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another run of the step writes the same key first.
            await real(*args, **kw)
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'reply_changed', racing):
            response = await self.update(
                {
                    'ticket': short_id,
                    'comment': 'PR merged',
                    'comment_key': 'merged:race',
                }
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()['changed'])
        turns = [e for e in await self.events(short_id) if e['type'] == 'turn']
        self.assertEqual(len(turns), 1)

    async def test_joins_an_initiative(self) -> None:
        await self.make_initiative(self.tasks, {'tester': self.tester})
        table = [
            {
                'stage': stage,
                'exit': 'finished',
                'holder': {
                    'agent': None,
                    'team': None,
                    'owner_team': False,
                    'roles': ['tester'],
                },
                'approver': {'agent': None, 'role': None},
            }
            for stage in ('analysis', 'implementing')
        ]
        async with self.tasks._pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.initiatives SET stages = %s'
                ' WHERE organization_id = %s',
                (pg_json.Jsonb(table), self.org),
            )
        task = await self.ticket(assignee=self.lead)
        params = {'ticket': task['short_id'], 'initiative': 'leads'}
        with mock.patch.object(
            tickets.store, '_fields_filter', mock.AsyncMock(return_value=True)
        ):
            response = await self.update(params)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            (body['initiative'], body['stage'], body['assignee']),
            ('LEADS', 'analysis', self.tester),
        )
        self.assertTrue(body['changed'])
        # The workflows of the first stage start.
        [row] = await self.tasks.field_changes(task['id'])
        self.assertEqual(
            row['changes'],
            [{'field': 'stage', 'from': None, 'to': 'analysis'}],
        )
        # It is there already.
        body = (await self.update(params)).json()
        self.assertFalse(body['changed'])
        self.assertEqual(body['initiative'], 'LEADS')

    async def test_does_not_leave_an_initiative(self) -> None:
        await self.make_initiative(self.tasks, {})
        task = await self.ticket(initiative='LEADS')
        async with self.tasks._pool.connection() as conn:
            for key, status in (('SDLC', 'active'), ('OLD', 'done')):
                await conn.execute(
                    'INSERT INTO tickets.initiatives (id, organization_id,'
                    ' key, name, description, level, kind, status,'
                    ' assignees, roles, guidance, approval, created_by)'
                    " VALUES (%s, %s, %s, %s, '', 'medium', 'stream', %s,"
                    " '[]', '{}', '', '{}', %s)",
                    (uuid.uuid4(), self.org, key, key, status, self.email),
                )
        for key, code in (
            ('SDLC', 'other_initiative'),
            ('OLD', 'initiative_closed'),
            ('NOPE', 'initiative_not_found'),
        ):
            with self.subTest(key):
                response = await self.update(
                    {'ticket': task['short_id'], 'initiative': key}
                )
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()['detail']['error'], code)
        row = await self.get(task['short_id'])
        self.assertEqual(row['initiative']['key'], 'LEADS')

    async def test_the_join_rechecks_stage_from(self) -> None:
        await self.make_initiative(self.tasks, {})
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        short_id = (await self.ticket(labels=[label]))['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        real = self.tasks.join_initiative

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            await self.tasks.set_fields_changed(
                self.org,
                short_id,
                {'custom_fields': {'stage': 'released'}},
                actor,
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'join_initiative', racing):
            response = await self.update(
                {
                    'ticket': short_id,
                    'initiative': 'LEADS',
                    'stage_from': [''],
                }
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_changed')
        self.assertIsNone((await self.get(short_id))['initiative'])

    async def test_a_subticket_follows_its_parent(self) -> None:
        await self.make_initiative(self.tasks, {})
        parent = await self.ticket()
        child = await self.ticket(parent=parent['short_id'])
        response = await self.update(
            {'ticket': child['short_id'], 'initiative': 'LEADS'}
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'follows_parent')
        response = await self.update(
            {'ticket': parent['short_id'], 'initiative': 'LEADS'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        row = await self.get(child['short_id'])
        self.assertEqual(row['initiative']['key'], 'LEADS')

    async def test_hand_off_to_a_role_of_the_initiative(self) -> None:
        await self.make_initiative(
            self.tasks, {'tester': self.tester, 'qa': self.tester}
        )
        task = await self.ticket(initiative='LEADS', roles={'qa': self.lead})
        response = await self.update(
            {'ticket': task['short_id'], 'hand_off': {'roles': ['tester']}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['assignee'], self.tester)
        self.assertEqual(
            response.json()['roles'],
            {'tester': self.tester, 'qa': self.lead},
        )
        # A role that the ticket sets wins.
        response = await self.update(
            {'ticket': task['short_id'], 'hand_off': {'roles': ['qa']}}
        )
        self.assertEqual(response.json()['assignee'], self.lead)

    async def test_hand_off_rechecks_a_role_of_the_initiative(self) -> None:
        await self.make_initiative(self.tasks, {'tester': self.tester})
        task = await self.ticket(initiative='LEADS')
        short_id = task['short_id']
        real = self.tasks.hand_off_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # The ticket leaves the initiative that gave it the role.
            await self.tasks.set_initiative(
                self.org,
                short_id,
                None,
                tickets.Actor('human', self.email, 'web'),
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'hand_off_changed', racing):
            response = await self.update(
                {'ticket': short_id, 'hand_off': {'roles': ['tester']}}
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'roles_changed')
        self.assertEqual((await self.get(short_id))['assignee'], self.email)

    async def test_hand_off_rechecks_the_role(self) -> None:
        task = await self.ticket(roles={'tester': self.tester})
        short_id = task['short_id']
        real = self.tasks.hand_off_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            await self.tasks.set_fields(
                self.org,
                short_id,
                {'roles': {'tester': self.lead}},
                tickets.Actor('human', self.email, 'web'),
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'hand_off_changed', racing):
            response = await self.update(
                {'ticket': short_id, 'hand_off': {'roles': ['tester']}}
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'roles_changed')
        self.assertEqual((await self.get(short_id))['assignee'], self.email)

    async def test_hand_off_from_an_empty_role_rechecks_it(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        real = self.tasks.hand_off_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another writer fills the role that the step found empty.
            await self.tasks.set_fields(
                self.org,
                short_id,
                {'roles': {'tester': self.tester}},
                tickets.Actor('human', self.email, 'web'),
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'hand_off_changed', racing):
            response = await self.update(
                {
                    'ticket': short_id,
                    'hand_off': {'roles': ['tester'], 'email': self.lead},
                }
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'roles_changed')
        self.assertEqual((await self.get(short_id))['assignee'], self.email)

    async def test_reopen_waits_for_the_role_it_sets(self) -> None:
        task = await self.ticket(roles={'tester': self.lead})
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        await self.tasks.set_person_status(
            self.org, short_id, 'closed', actor, outcome='done_acted'
        )
        real = self.tasks.set_fields_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another writer changes the roles after the reopen.
            await real(self.org, short_id, {'roles': {'qa': self.lead}}, actor)
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'set_fields_changed', racing):
            response = await self.update(
                {
                    'ticket': short_id,
                    'reopen': True,
                    'roles': {'tester': self.tester},
                    'hand_off': {'roles': ['tester']},
                }
            )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        # The role write was refused, so the tester never got the
        # ticket: the reopen kept its person.
        self.assertEqual(body['error'], 'roles_changed')
        self.assertIs(body['handed_off'], False)
        task = await self.get(short_id)
        self.assertEqual(task['status'], 'open')
        self.assertEqual(task['assignee'], self.email)

    async def test_reopen_hands_off_a_role_it_sets(self) -> None:
        task = await self.ticket(roles={'tester': self.lead})
        short_id = task['short_id']
        await self.tasks.set_person_status(
            self.org,
            short_id,
            'closed',
            tickets.Actor('human', self.email, 'web'),
            outcome='done_acted',
        )
        response = await self.update(
            {
                'ticket': short_id,
                'reopen': True,
                'roles': {'tester': self.tester},
                'hand_off': {'roles': ['tester']},
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIsNone(body['error'])
        self.assertIs(body['handed_off'], True)
        self.assertEqual(body['assignee'], self.tester)

    async def test_reopen_hand_off_is_not_written_again(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        await self.tasks.set_person_status(
            self.org, short_id, 'closed', actor, outcome='done_acted'
        )
        real = self.tasks.reopen

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            row = await real(*args, **kw)
            # Another writer gives the ticket to someone else next.
            await self.tasks.hand_off(
                self.org,
                short_id,
                tickets.HandOff('person', assignee=self.lead),
                actor,
            )
            return row

        with mock.patch.object(self.tasks, 'reopen', racing):
            response = await self.update(
                {
                    'ticket': short_id,
                    'reopen': True,
                    'hand_off': {'email': self.tester},
                }
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIs(response.json()['handed_off'], True)
        self.assertEqual((await self.get(short_id))['assignee'], self.lead)

    def test_reopen_to_an_agent_needs_a_person_ticket(self) -> None:
        planned = {
            'assignee_kind': 'person',
            'assignee': self.email,
            'agent_id': None,
        }
        target = ticket_steps._Target(
            tickets.HandOff('agent', agent_id='a1'), from_role=False
        )
        check = ticket_steps._reopen_check(planned, target)
        assert check is not None
        self.assertTrue(check(planned))
        self.assertFalse(
            check(
                {'assignee_kind': 'agent', 'assignee': None, 'agent_id': 'a2'}
            )
        )
        person = ticket_steps._Target(
            tickets.HandOff('person', assignee=self.tester), from_role=False
        )
        self.assertIsNone(ticket_steps._reopen_check(planned, person))

    async def roles_target(
        self, read: dict[str, str], roles: dict[str, str]
    ) -> ticket_steps._Target:
        task = {
            'short_id': 'T-1',
            'owner': self.email,
            'assignee_kind': 'person',
            'roles': read,
        }
        target = await ticket_steps._target(
            self.graph,
            self.org,
            task,
            roles,
            ticket_steps.update_step.HandOff(
                roles=['tester', 'reviewer'], fallback_owner=False
            ),
        )
        assert target is not None
        return target

    async def test_fallback_unassigned(self) -> None:
        task = {
            'short_id': 'T-1',
            'owner': self.email,
            'assignee_kind': 'person',
            'roles': {},
        }
        spec = ticket_steps.update_step.HandOff(
            roles=['tester'], fallback_owner=False, fallback_unassigned=True
        )
        target = await ticket_steps._target(
            self.graph, self.org, task, {}, spec
        )
        assert target is not None
        self.assertEqual(
            (target.to.assignee_kind, target.to.assignee), ('person', None)
        )

    async def test_later_role_change_keeps_the_target(self) -> None:
        # The tester chose the target; the reviewer was not read.
        target = await self.roles_target(
            {'tester': self.lead},
            {'tester': self.lead, 'reviewer': self.tester},
        )
        self.assertEqual(target.to.assignee, self.lead)
        self.assertFalse(target.roles_changed)

    async def test_earlier_empty_role_change_is_a_change(self) -> None:
        # The tester was empty when read, so the reviewer was read too.
        target = await self.roles_target(
            {'reviewer': self.lead}, {'tester': self.tester}
        )
        self.assertEqual(target.to.assignee, self.tester)
        self.assertTrue(target.roles_changed)
        target = await self.roles_target({}, {'reviewer': self.tester})
        self.assertTrue(target.roles_changed)

    async def test_agent_hand_off_records_the_owner(self) -> None:
        task = {
            'short_id': 'T-1',
            'owner': self.email,
            'assignee_kind': 'person',
            'roles': {},
        }
        with (
            mock.patch.object(
                ticket_steps.ticket_routes,
                'may_create',
                mock.AsyncMock(return_value=True),
            ),
            mock.patch.object(
                ticket_steps.ticket_routes,
                'agent_assignee',
                mock.AsyncMock(
                    return_value=tickets.HandOff('agent', agent_id='a1')
                ),
            ),
        ):
            target = await ticket_steps._target(
                self.graph,
                self.org,
                task,
                {},
                ticket_steps.update_step.HandOff(
                    agent_id='a1', fallback_owner=False
                ),
            )
        assert target is not None
        self.assertEqual(target.owner, self.email)
        check = ticket_steps._owner_check(target)
        assert check is not None
        self.assertTrue(check({'owner': self.email}))
        # The owner changed after the check of ``may_create``.
        self.assertFalse(check({'owner': self.tester}))

    def test_reopen_keeping_an_agent_checks_the_owner(self) -> None:
        agent = {'assignee_kind': 'agent', 'owner': self.email}
        check = ticket_steps._kept_owner_check(agent)
        assert check is not None
        self.assertTrue(check({'owner': self.email}))
        self.assertFalse(check({'owner': self.tester}))
        person = {'assignee_kind': 'person', 'owner': self.email}
        self.assertIsNone(ticket_steps._kept_owner_check(person))

    async def apply_to_the_agent(
        self, check: typing.Any
    ) -> tuple[ticket_steps._Progress, mock.AsyncMock, mock.AsyncMock]:
        """Hand a person ticket to agent ``a1`` while its label write
        returns a row that ``a1`` has already. ``check`` is the result
        of the locked check that follows."""
        person = {
            'short_id': 'T-1',
            'status': 'open',
            'assignee_kind': 'person',
            'assignee': self.email,
            'agent_id': None,
            'roles': {},
            'labels': [],
        }
        agent = {
            **person,
            'assignee_kind': 'agent',
            'assignee': None,
            'agent_id': 'a1',
            'labels': ['x'],
        }
        set_fields = mock.AsyncMock(side_effect=[(agent, True), check])
        hand_off = mock.AsyncMock(return_value=(agent, True))
        tasks = mock.Mock(
            set_fields_changed=set_fields, hand_off_changed=hand_off
        )
        caller = ticket_steps.Caller(
            self.graph,
            tasks,
            self.org,
            self.slug,
            tickets.Actor('system', 'workflows', 'api'),
        )
        progress = ticket_steps._Progress(person)
        await ticket_steps._apply(
            caller,
            ticket_steps.update_step.Params(ticket='T-1'),
            ticket_steps._Plan({'labels': ['x']}, None, {}),
            ticket_steps._Target(
                tickets.HandOff('agent', agent_id='a1'),
                from_role=False,
                owner=self.email,
            ),
            progress,
            reason='Reopened',
            comment_key='key',
        )
        return progress, set_fields, hand_off

    async def test_same_agent_is_checked_under_the_lock(self) -> None:
        progress, set_fields, hand_off = await self.apply_to_the_agent(
            ({'agent_id': 'a1'}, False)
        )
        self.assertTrue(progress.handed_off)
        hand_off.assert_not_awaited()
        _, _, changes, _ = set_fields.await_args.args
        self.assertEqual(changes, {})
        check = set_fields.await_args.kwargs['check']
        agent = {'assignee_kind': 'agent', 'agent_id': 'a1'}
        self.assertTrue(check({**agent, 'owner': self.email}))
        # The owner that chose the agent no longer owns the ticket.
        self.assertFalse(check({**agent, 'owner': self.tester}))
        self.assertFalse(
            check(
                {
                    'assignee_kind': 'person',
                    'assignee': self.email,
                    'agent_id': None,
                    'owner': self.email,
                }
            )
        )

    async def test_same_agent_with_another_owner_is_refused(self) -> None:
        # The owner changed after the label write: the hand-off that
        # follows the failed check refuses it under its owner check.
        _, _, hand_off = await self.apply_to_the_agent(
            tickets.TaskChanged('T-1')
        )
        check = hand_off.await_args.kwargs['check']
        self.assertFalse(check({'owner': self.tester}))
        self.assertTrue(check({'owner': self.email}))

    async def test_same_agent_given_back_is_handed_off(self) -> None:
        # A writer gave the ticket back to a person after the label
        # write.
        progress, _, hand_off = await self.apply_to_the_agent(
            tickets.TaskChanged('T-1')
        )
        self.assertTrue(progress.handed_off)
        hand_off.assert_awaited_once()

    async def test_hand_off_first_filled_role(self) -> None:
        task = await self.ticket(roles={'product-owner': self.lead})
        short_id = task['short_id']
        response = await self.update(
            {
                'ticket': short_id,
                'roles': {'tester': self.tester},
                'hand_off': {
                    'roles': ['qa', 'Tester', 'product-owner'],
                    'note': 'Please test',
                    'notify': False,
                },
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['assignee'], self.tester)
        self.assertTrue(body['handed_off'])
        [changed] = [
            e
            for e in await self.events(short_id)
            if e['type'] == 'assignee.changed'
        ]
        self.assertEqual(
            changed['payload'],
            {
                'from': self.email,
                'to': self.tester,
                'note': 'Please test',
                'notify': False,
            },
        )

    async def test_hand_off_skips_a_cleared_role(self) -> None:
        task = await self.ticket(
            roles={'tester': self.tester, 'product-owner': self.lead}
        )
        short_id = task['short_id']
        response = await self.update(
            {
                'ticket': short_id,
                'roles': {'tester': None},
                'hand_off': {'roles': ['tester', 'product-owner']},
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['assignee'], self.lead)
        self.assertTrue(body['handed_off'])
        self.assertEqual(body['roles'], {'product-owner': self.lead})

    async def test_same_assignee_rechecks_the_role(self) -> None:
        task = await self.ticket(
            assignee=self.tester, roles={'tester': self.tester}
        )
        short_id = task['short_id']
        real = self.tasks.set_fields_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            if 'labels' in args[2]:
                await real(
                    self.org,
                    short_id,
                    {'roles': {'tester': self.lead}},
                    tickets.Actor('human', self.email, 'web'),
                )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'set_fields_changed', racing):
            response = await self.update(
                {
                    'ticket': short_id,
                    'labels_add': ['x'],
                    'hand_off': {'roles': ['tester']},
                }
            )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['error'], 'roles_changed')
        self.assertIs(body['handed_off'], False)

    async def test_same_assignee_checks_the_locked_assignee(self) -> None:
        task = await self.ticket(assignee=self.tester)
        short_id = task['short_id']
        real = self.tasks.hand_off_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another writer gives the ticket to someone else first.
            await real(
                self.org,
                short_id,
                tickets.HandOff('person', assignee=self.lead),
                tickets.Actor('human', self.email, 'web'),
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'hand_off_changed', racing):
            response = await self.update(
                {'ticket': short_id, 'hand_off': {'email': self.tester}}
            )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['assignee'], self.tester)
        self.assertTrue(body['handed_off'])
        # The step read the target as the assignee, but its write gave
        # the ticket back from the other writer.
        self.assertTrue(body['changed'])

    async def test_changed_comes_from_the_locked_assignee(self) -> None:
        task = await self.ticket(assignee=self.lead)
        short_id = task['short_id']
        real = self.tasks.hand_off_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another writer gives the ticket to the target first.
            await real(
                self.org,
                short_id,
                tickets.HandOff('person', assignee=self.tester),
                tickets.Actor('human', self.email, 'web'),
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'hand_off_changed', racing):
            response = await self.update(
                {'ticket': short_id, 'hand_off': {'email': self.tester}}
            )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['assignee'], self.tester)
        self.assertTrue(body['handed_off'])
        # The step's own write found the target there and wrote nothing.
        self.assertFalse(body['changed'])
        changes = [
            e
            for e in await self.events(short_id)
            if e['type'] == 'assignee.changed'
        ]
        self.assertEqual(len(changes), 1)

    async def owner_changes_before_the_hand_off(
        self, short_id: str, hand_off: dict[str, typing.Any]
    ) -> httpx.Response:
        real = self.tasks.hand_off_changed

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another writer gives the ticket a new owner first.
            await self.tasks.set_owner(
                self.org,
                short_id,
                self.tester,
                tickets.Actor('human', self.email, 'web'),
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'hand_off_changed', racing):
            return await self.update(
                {'ticket': short_id, 'hand_off': hand_off}
            )

    async def test_owner_hand_off_rechecks_the_owner(self) -> None:
        task = await self.ticket(assignee=self.lead)
        short_id = task['short_id']
        # No role has a person, so the owner gets the ticket.
        response = await self.owner_changes_before_the_hand_off(
            short_id, {'roles': ['tester']}
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_changed')
        self.assertEqual((await self.get(short_id))['assignee'], self.lead)

    async def test_email_hand_off_ignores_the_owner(self) -> None:
        task = await self.ticket(assignee=self.lead)
        short_id = task['short_id']
        response = await self.owner_changes_before_the_hand_off(
            short_id, {'email': self.lead, 'fallback_owner': True}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['handed_off'])
        self.assertEqual((await self.get(short_id))['owner'], self.tester)

    async def test_closed_ticket_repeats_a_recorded_comment(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        actor = tickets.Actor('system', 'workflows', 'api')
        _, wrote = await self.tasks.reply_changed(
            self.org, short_id, 'Merged', actor, comment_key='merged:1'
        )
        self.assertTrue(wrote)
        await self.tasks.set_person_status(
            self.org,
            short_id,
            'closed',
            tickets.Actor('human', self.email, 'web'),
            outcome='done_acted',
        )
        # A repeat that missed the key before the close is not refused.
        row, wrote = await self.tasks.reply_changed(
            self.org, short_id, 'Merged', actor, comment_key='merged:1'
        )
        self.assertFalse(wrote)
        self.assertEqual(row['status'], 'closed')
        with self.assertRaises(tickets.TaskClosed):
            await self.tasks.reply_changed(
                self.org, short_id, 'Again', actor, comment_key='merged:2'
            )

    async def test_reopen_keeps_the_assignee_it_read(self) -> None:
        task = await self.ticket(assignee=self.tester)
        short_id = task['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        await self.tasks.set_person_status(
            self.org, short_id, 'closed', actor, outcome='done_acted'
        )
        real = self.tasks.reopen

        async def racing(*args: typing.Any, **kw: typing.Any) -> typing.Any:
            # Another writer reopens for someone else and closes again.
            await real(
                self.org,
                short_id,
                'Again',
                actor,
                tickets.HandOff('person', assignee=self.lead),
            )
            await self.tasks.set_person_status(
                self.org, short_id, 'closed', actor, outcome='done_acted'
            )
            return await real(*args, **kw)

        with mock.patch.object(self.tasks, 'reopen', racing):
            response = await self.update({'ticket': short_id, 'reopen': True})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_changed')
        self.assertEqual((await self.get(short_id))['assignee'], self.lead)

    async def test_hand_off_email_then_owner(self) -> None:
        task = await self.ticket(assignee=self.lead)
        short_id = task['short_id']
        response = await self.update(
            {
                'ticket': short_id,
                'hand_off': {'roles': ['tester'], 'email': self.tester},
            }
        )
        self.assertEqual(response.json()['assignee'], self.tester)
        response = await self.update(
            {'ticket': short_id, 'hand_off': {'roles': ['tester']}}
        )
        self.assertEqual(response.json()['assignee'], self.email)
        [_, changed] = [
            e
            for e in await self.events(short_id)
            if e['type'] == 'assignee.changed'
        ]
        self.assertNotIn('notify', changed['payload'])

    async def hand_off_to_the_holder(
        self, hand_off: dict[str, typing.Any]
    ) -> tuple[str, httpx.Response, mock.AsyncMock]:
        """Hand the owner's own ticket to the owner, with a Valkey that
        records what the handoff schedule writes."""
        task = await self.ticket()
        client = mock.AsyncMock()
        with mock.patch.object(
            handoffs.valkey, 'get_client', return_value=client
        ):
            response = await self.update(
                {
                    'ticket': task['short_id'],
                    'hand_off': {'fallback_owner': True, **hand_off},
                }
            )
        self.assertEqual(response.status_code, 200, response.text)
        return task['short_id'], response, client

    async def test_hand_off_to_the_holder_with_a_note_tells_them(
        self,
    ) -> None:
        short_id, response, client = await self.hand_off_to_the_holder(
            {'note': 'The PR is ready for review.'}
        )
        body = response.json()
        self.assertTrue(body['handed_off'])
        self.assertTrue(body['changed'])
        self.assertEqual(body['assignee'], self.email)
        task = await self.get(short_id)
        self.assertEqual(task['status'], 'open')
        [handed] = [
            e for e in await self.events(short_id) if e['type'] == 'handed_off'
        ]
        holder = {'kind': 'person', 'assignee': self.email}
        self.assertEqual(
            handed['payload'],
            {
                'from': holder,
                'to': holder,
                'note': 'The PR is ready for review.',
            },
        )
        client.eval.assert_awaited_once()
        entry = json.loads(client.eval.await_args.args[7])
        self.assertEqual(entry['recipient'], self.email)
        self.assertEqual(entry['note'], 'The PR is ready for review.')
        self.assertEqual(entry['seq'], handed['seq'])

    async def test_hand_off_to_the_holder_without_a_note_writes_nothing(
        self,
    ) -> None:
        short_id, response, client = await self.hand_off_to_the_holder({})
        self.assertTrue(response.json()['handed_off'])
        self.assertFalse(response.json()['changed'])
        types = [e['type'] for e in await self.events(short_id)]
        self.assertNotIn('handed_off', types)
        self.assertNotIn('assignee.changed', types)
        client.eval.assert_not_awaited()

    async def test_hand_off_to_the_holder_without_notify_writes_nothing(
        self,
    ) -> None:
        short_id, response, client = await self.hand_off_to_the_holder(
            {'note': 'Merged.', 'notify': False}
        )
        self.assertTrue(response.json()['handed_off'])
        self.assertFalse(response.json()['changed'])
        types = [e['type'] for e in await self.events(short_id)]
        self.assertNotIn('handed_off', types)
        client.eval.assert_not_awaited()

    async def test_hand_off_nobody(self) -> None:
        task = await self.ticket(assignee=self.lead)
        response = await self.update(
            {
                'ticket': task['short_id'],
                'labels_add': ['x'],
                'hand_off': {'roles': ['tester'], 'fallback_owner': False},
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIs(body['handed_off'], False)
        self.assertEqual(body['assignee'], self.lead)
        self.assertEqual(body['labels'], ['x'])

    async def test_hand_off_github_login(self) -> None:
        task = await self.ticket()
        with mock.patch.object(
            pr_endpoints,
            'person_for_login',
            mock.AsyncMock(return_value=self.tester),
        ) as found:
            response = await self.update(
                {
                    'ticket': task['short_id'],
                    'hand_off': {'github_login': 'Octo'},
                }
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['assignee'], self.tester)
        self.assertEqual(found.call_args.args[2], 'Octo')

    async def test_hand_off_github_login_of_a_former_member(self) -> None:
        task = await self.ticket(assignee=self.lead)
        with mock.patch.object(
            pr_endpoints,
            'person_for_login',
            mock.AsyncMock(return_value='gone@example.com'),
        ):
            response = await self.update(
                {
                    'ticket': task['short_id'],
                    'hand_off': {'github_login': 'gone'},
                }
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['assignee'], self.email)

    async def test_person_for_login(self) -> None:
        integration = f'gh-{uuid.uuid4().hex[:8]}'
        connection = f'ic-{uuid.uuid4().hex[:8]}'
        self.nodes += [integration, connection]
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}}), (u:User {{id: {email}}})'
            ' CREATE (i:Integration {{id: {integration},'
            " plugin: 'github'}})-[:BELONGS_TO]->(o)"
            ' CREATE (u)-[:HAS_IDENTITY]->(:IdentityConnection'
            " {{id: {connection}, status: 'active',"
            ' integration_id: {integration}, metadata: {metadata}}})'
            ' RETURN 1 AS ok',
            {
                'org': self.org,
                'email': self.tester,
                'integration': integration,
                'connection': connection,
                'metadata': json.dumps({'login': 'Octo'}),
            },
            ['ok'],
        )
        self.assertEqual(
            await pr_endpoints.person_for_login(self.graph, self.org, 'octo'),
            self.tester,
        )
        self.assertIsNone(
            await pr_endpoints.person_for_login(self.graph, self.org, 'x')
        )

    async def test_hand_off_person_not_in_org(self) -> None:
        task = await self.ticket()
        response = await self.update(
            {
                'ticket': task['short_id'],
                'hand_off': {'email': 'out@example.com'},
            }
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'assignee_not_member'
        )

    async def test_agent_ticket_cannot_go_to_an_agent(self) -> None:
        task = await self.ticket(
            agent_id='agent-1',
            agent_version=1,
            prompt_version=1,
            service_account_id='sa-1',
            assignee_kind='agent',
            assignee=None,
        )
        response = await self.update(
            {'ticket': task['short_id'], 'hand_off': {'agent_id': 'a2'}}
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'agent_ticket')

    async def test_closed_ticket(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        await self.tasks.set_person_status(
            self.org,
            short_id,
            'closed',
            tickets.Actor('human', self.email, 'web'),
            outcome='done_acted',
        )
        response = await self.update({'ticket': short_id, 'comment': 'Hi'})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'ticket_closed')
        response = await self.update(
            {
                'ticket': short_id,
                'reopen': True,
                'comment': 'Back again',
                'hand_off': {'email': self.tester, 'note': 'Test it'},
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.get(short_id)
        self.assertEqual(task['status'], 'open')
        self.assertEqual(task['assignee'], self.tester)
        self.assertTrue(response.json()['handed_off'])
        reopened = [
            e for e in await self.events(short_id) if e['type'] == 'reopened'
        ]
        self.assertEqual(
            reopened[0]['payload']['reason'],
            f'Reopened by workflow {self.slug}',
        )
        self.assertEqual(reopened[0]['payload']['note'], 'Test it')

    async def test_not_found(self) -> None:
        response = await self.update({'ticket': 'T-999999', 'comment': 'x'})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'ticket_not_found'
        )

    async def test_invalid_due_date(self) -> None:
        task = await self.ticket()
        response = await self.update(
            {'ticket': task['short_id'], 'due_date': 'soon'}
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'invalid_due_date'
        )

    async def test_role_person_not_in_org(self) -> None:
        task = await self.ticket()
        response = await self.update(
            {
                'ticket': task['short_id'],
                'roles': {'tester': 'out@example.com'},
            }
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()['detail']['error'], 'role_not_member')

    async def test_status(self) -> None:
        """The step moves a person ticket through the person
        statuses, as the workflow service account, and the change
        writes the ``trigger_outbox`` row of ``ticket_state_changed``.
        The current status changes nothing."""
        task = await self.ticket()
        short_id = task['short_id']
        with mock.patch.object(
            tickets.store, '_outbox_filter', mock.AsyncMock(return_value=True)
        ):
            for status, changed in (
                ('in_progress', True),
                ('in_progress', False),
                ('needs_review', True),
                ('needs_review', False),
                ('in_progress', True),
            ):
                before = await self.events(short_id)
                response = await self.update(
                    {'ticket': short_id, 'status': status}
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body['status'], status)
                self.assertEqual(body['changed'], changed, status)
                self.assertFalse(body['status_refused'])
                after = await self.events(short_id)
                self.assertEqual(len(after), len(before) + changed, status)
        review = [
            e
            for e in await self.events(short_id)
            if e['type'] == 'state.changed'
            and e['payload']['to'] == 'needs_review'
        ]
        self.assertEqual(len(review), 1)
        self.assertEqual(review[0]['payload']['reason'], 'review_requested')
        self.assertEqual(
            (review[0]['actor_kind'], review[0]['actor_id']),
            ('system', 'imbi-workflows'),
        )
        rows = await self.tasks.state_changes(task['id'])
        self.assertEqual(
            [(r['from_state'], r['to_state']) for r in rows],
            [
                ('open', 'in_progress'),
                ('in_progress', 'needs_review'),
                ('needs_review', 'in_progress'),
            ],
        )
        # A workflow made the change: its runs count in the lineage cap.
        self.assertFalse(any(r['by_person'] for r in rows))
        self.assertIsNone(rows[1]['outcome'])

    async def test_status_changed_reads_the_locked_write(self) -> None:
        """Another writer that sets the status after the step read the
        ticket, and before its status write, leaves the step with
        ``changed`` false: the write, not the earlier read, says."""
        task = await self.ticket()
        short_id = task['short_id']
        real = self.tasks.set_person_status_changed

        async def first_another_writer(
            *args: typing.Any, **kwargs: typing.Any
        ) -> typing.Any:
            await real(args[0], args[1], 'in_progress', args[3])
            return await real(*args, **kwargs)

        with mock.patch.object(
            self.tasks,
            'set_person_status_changed',
            side_effect=first_another_writer,
        ):
            response = await self.update(
                {'ticket': short_id, 'status': 'in_progress'}
            )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['status'], 'in_progress')
        self.assertFalse(body['changed'])

    async def test_status_refused(self) -> None:
        """An agent ticket, a closed ticket, or a blocked ticket refuses
        the status without failing the step; the other changes stand."""
        agent = await self.ticket(
            agent_id='agent-1',
            agent_version=1,
            prompt_version=1,
            service_account_id='sa-1',
            assignee_kind='agent',
            assignee=None,
        )
        blocked = await self.ticket()
        await self.tasks.set_person_status(
            self.org,
            blocked['short_id'],
            'blocked',
            tickets.Actor('human', self.email, 'web'),
            reason='Waiting',
        )
        closed = await self.ticket()
        await self.tasks.set_person_status(
            self.org,
            closed['short_id'],
            'closed',
            tickets.Actor('human', self.email, 'web'),
            outcome='done_acted',
        )
        for task, labels, changed in (
            (agent, ['x'], True),
            (blocked, ['x'], True),
            (closed, [], False),
        ):
            short_id = task['short_id']
            with self.subTest(short_id):
                before = (await self.get(short_id))['status']
                response = await self.update(
                    {
                        'ticket': short_id,
                        'labels_add': labels,
                        'status': 'needs_review',
                    }
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertTrue(body['status_refused'])
                self.assertEqual(body['status'], before)
                self.assertEqual(body['changed'], changed)
                self.assertEqual(body['labels'], labels)
                self.assertEqual((await self.get(short_id))['status'], before)

    async def test_stage_refused_keeps_the_status(self) -> None:
        label = f'stage-{uuid.uuid4().hex[:8]}'
        await self.stage_blueprint(label)
        task = await self.ticket(
            labels=[label], custom_fields={'stage': 'building'}
        )
        short_id = task['short_id']
        before = await self.events(short_id)
        response = await self.update(
            {
                'ticket': short_id,
                'stage': 'reviewing',
                'stage_from': ['planned'],
                'status': 'needs_review',
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body['stage_refused'])
        self.assertFalse(body['status_refused'])
        self.assertEqual(body['status'], 'open')
        self.assertEqual(await self.events(short_id), before)
        response = await self.update(
            {
                'ticket': short_id,
                'stage': 'reviewing',
                'stage_from': ['building'],
                'status': 'needs_review',
            }
        )
        body = response.json()
        self.assertEqual(
            (body['stage'], body['status']), ('reviewing', 'needs_review')
        )

    async def test_status_after_a_hand_off(self) -> None:
        """The status comes after the hand-off, so the ``open`` of a
        hand-off from an agent to a person does not undo it."""
        task = await self.ticket(
            agent_id='agent-1',
            agent_version=1,
            prompt_version=1,
            service_account_id='sa-1',
            assignee_kind='agent',
            assignee=None,
        )
        short_id = task['short_id']
        response = await self.update(
            {
                'ticket': short_id,
                'hand_off': {'email': self.tester},
                'status': 'needs_review',
            }
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body['handed_off'])
        self.assertFalse(body['status_refused'])
        self.assertEqual(
            (body['assignee'], body['status']), (self.tester, 'needs_review')
        )
        moves = [
            (e['payload']['from'], e['payload']['to'])
            for e in await self.events(short_id)
            if e['type'] == 'state.changed'
        ]
        self.assertEqual(
            moves[-2:], [('queued', 'open'), ('open', 'needs_review')]
        )


class RunRedactionTestCase(TicketStepTestCase):
    async def test_ticket_steps_hide_their_output(self) -> None:
        auth = permissions.AuthContext(
            user=None, auth_method='jwt', permissions=set()
        )
        for step_type in ('get_ticket', 'update_ticket'):
            run = workflow_runs._run_for(
                auth,
                {
                    'origin_kind': 'manual',
                    'error': None,
                    'payload': {},
                },
                [
                    {
                        'node_type': step_type,
                        'input': {'ticket': 'T-1'},
                        'output': {'title': 'Secret'},
                        'error': None,
                    }
                ],
            )
            self.assertIsNone(run['steps'][0]['output'], step_type)


class TicketFailureNoticeTestCase(TicketStepTestCase):
    """The ticket failure notice: a comment on the ticket that started a
    run that failed or timed out (``notify_ticket_on_failure``)."""

    FAILED_STEP: typing.ClassVar[dict[str, typing.Any]] = {
        'node_key': 'check',
        'title': 'Check the stage',
        'node_type': 'condition',
        'attempt': 1,
        'error': 'timeout: the expression took too long',
        'output': None,
    }

    async def _workflow(self, **kwargs: typing.Any) -> str:
        kwargs.setdefault('settings', {'notify_ticket_on_failure': True})
        return await super()._workflow(**kwargs)

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.url = (
            f'{self.base}/{self.slug}/runs/{self.run_id}/ticket-failure-notice'
        )
        self.addAsyncCleanup(self._forget, str(self.run_id))
        patcher = mock.patch.object(
            workflow_runs.api_settings, 'get_server_config'
        )
        self.config = patcher.start().return_value
        self.config.ui_url = None
        self.addCleanup(patcher.stop)

    async def stop(
        self,
        task: dict[str, typing.Any],
        status: str = 'failed',
        failed_step: dict[str, typing.Any] | None = None,
        origin_kind: str = 'ticket_state_changed',
    ) -> None:
        """Close the run as ``status``, as if ``task`` started it."""
        step = self.FAILED_STEP if failed_step is None else failed_step
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflow_runtime.runs SET status = %s,'
                " error = 'timeout', failed_step = %s, origin_kind = %s,"
                ' origin_id = %s, origin = %s WHERE id = %s',
                (
                    status,
                    pg_json.Jsonb(step),
                    origin_kind,
                    str(task['id']),
                    pg_json.Jsonb(
                        {'kind': origin_kind, 'task_id': task['short_id']}
                    ),
                    self.run_id,
                ),
            )

    async def notice(self, key: str | None = None) -> httpx.Response:
        # Keys stay between tests, so each call has its own.
        return await self.client.post(
            self.url,
            headers={
                'Idempotency-Key': f'{self.run_id}:{key or uuid.uuid4().hex}'
            },
        )

    async def turns(self, short_id: str) -> list[dict[str, typing.Any]]:
        task = await self.tasks.get(self.org, short_id)
        assert task is not None
        events = await self.tasks.events(task['id'], 0, 1000)
        return [e for e in events if e['type'] == 'turn']

    async def test_failed_run_comments_once(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        await self.stop(task)
        # A comment filter that lets the org start ticket_commented
        # runs, so only the actor keeps the comment out of the outbox.
        with mock.patch.object(
            tickets.store,
            '_comment_filter',
            mock.AsyncMock(return_value=True),
        ):
            first = await self.notice('k')
            again = await self.notice('k')
            other = await self.notice()
        for response in (first, again, other):
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                response.json(), {'ticket': short_id, 'commented': True}
            )
        turns = await self.turns(short_id)
        self.assertEqual(len(turns), 1)
        self.assertEqual(
            turns[0]['payload'],
            {
                'body': 'Workflow Deploy guard failed at step Check the'
                ' stage (timeout). The run will not do anything more for'
                ' this ticket, so retry the run or take the next step on'
                ' the ticket yourself.',
                'comment_key': f'{self.run_id}/failure-notice',
            },
        )
        self.assertEqual(turns[0]['actor_kind'], 'system')
        # A workflow comment starts no ticket_commented run.
        async with self.task_pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM tickets.comment_outbox'
                ' WHERE ticket_id = %s',
                (task['id'],),
            )
            row = await cursor.fetchone()
        self.assertEqual(row[0] if row else None, 0)

    async def test_step_key_when_no_title(self) -> None:
        task = await self.ticket()
        await self.stop(task, failed_step={**self.FAILED_STEP, 'title': ''})
        response = await self.notice()
        self.assertEqual(response.status_code, 200, response.text)
        [turn] = await self.turns(task['short_id'])
        self.assertTrue(
            turn['payload']['body'].startswith(
                'Workflow Deploy guard failed at step check (timeout).'
            )
        )

    async def test_timed_out_run(self) -> None:
        task = await self.ticket()
        await self.stop(task, status='timed_out', failed_step={})
        self.config.ui_url = 'https://imbi.example.com'
        response = await self.notice()
        self.assertEqual(response.status_code, 200, response.text)
        [turn] = await self.turns(task['short_id'])
        self.assertEqual(
            turn['payload']['body'],
            'Workflow Deploy guard stopped: the run passed its max run'
            ' time. The run will not do anything more for this ticket, so'
            ' retry the run or take the next step on the ticket yourself.'
            '\n\nRun: https://imbi.example.com/agents/workflows/'
            f'{self.slug}/runs/{self.run_id}',
        )

    async def test_closed_ticket_gets_no_comment(self) -> None:
        task = await self.ticket()
        short_id = task['short_id']
        await self.tasks.set_person_status(
            self.org,
            short_id,
            'closed',
            tickets.Actor('human', self.email, 'web'),
            outcome='done_acted',
        )
        await self.stop(task)
        response = await self.notice()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(), {'ticket': short_id, 'commented': False}
        )
        self.assertEqual(await self.turns(short_id), [])

    async def test_run_that_did_not_fail_is_refused(self) -> None:
        task = await self.ticket()
        await self.stop(task, status='succeeded')
        response = await self.notice()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self.turns(task['short_id']), [])

    async def test_setting_off_is_refused(self) -> None:
        task = await self.ticket()
        await self.stop(task)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflows.workflow_versions AS v'
                " SET settings = v.settings - 'notify_ticket_on_failure'"
                ' FROM workflow_runtime.runs AS r'
                ' WHERE r.id = %s AND v.workflow_id = r.workflow_id'
                ' AND v.version = r.version',
                (self.run_id,),
            )
        response = await self.notice()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self.turns(task['short_id']), [])

    async def test_run_not_started_by_a_ticket_is_refused(self) -> None:
        task = await self.ticket()
        await self.stop(task, origin_kind='human')
        response = await self.notice()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self.turns(task['short_id']), [])


class ReportCheckTestCase(TicketStepTestCase):
    step_type = 'report_check'
    route = 'report-check'

    async def test_writes_the_check(self) -> None:
        task = await self.ticket()
        await self.step(
            {
                'ticket': task['short_id'],
                'name': 'error-rate',
                'verdict': 'fail',
                'value': '4.2',
                'sha': 'ABCDEF1',
                'environment': 'production',
            }
        )
        response = await self.post('once')
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['task_id'], task['short_id'])
        # A repeat with the key writes nothing.
        again = await self.post('once')
        self.assertEqual(again.json(), body)
        events = [
            e
            for e in await self.tasks.events(task['id'], 0, 1000)
            if e['type'] == 'check.reported'
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(str(events[0]['event_id']), body['event_id'])
        self.assertEqual(events[0]['actor_id'], 'imbi-workflows')
        self.assertEqual(
            events[0]['payload'],
            {
                'name': 'error-rate',
                'verdict': 'fail',
                'value': '4.2',
                'sha': 'abcdef1',
                'environment': 'production',
            },
        )

    async def test_refusals(self) -> None:
        await self.step({'ticket': 'T-999999', 'name': 'x', 'verdict': 'pass'})
        response = await self.post()
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'ticket_not_found'
        )
        task = await self.ticket()
        # A rendered reference that is not a verdict.
        await self.step(
            {'ticket': task['short_id'], 'name': 'x', 'verdict': 'maybe'}
        )
        response = await self.post()
        self.assertEqual(response.status_code, 422, response.text)

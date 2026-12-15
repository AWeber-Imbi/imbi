"""Tests for the workflow definition endpoints (ADR 0021).

These run against the live Postgres that ``root:services`` boots: the
graph for the organization and the team, and the ``workflows`` schema
for definitions. Each test makes its own organization.
"""

import datetime
import typing
import uuid
from unittest import mock

import httpx
import orjson

from apps.api.tests import secret_support, support
from imbi.api import models, secret_broker, swarms, workflows
from imbi.api.auth import permissions
from imbi.api.endpoints import prompts
from imbi.api.endpoints import workflows as workflows_endpoints
from imbi.api.llm import prompted
from imbi.common import graph
from imbi.common.auth import permissions as common_permissions
from imbi.common.llm import AnthropicClient, CompletionResult
from imbi.common.prompts import system as system_prompts
from imbi.common.workflows import graph as wf
from imbi.common.workflows import script_runner

ALL_PERMISSIONS = frozenset(
    {
        'workflow:read',
        'workflow:create',
        'workflow:write',
        'workflow:delete',
        'project:deployment:write',
    }
)


def _node(
    node_id: str, step: str, params: dict[str, typing.Any] | None = None
) -> dict[str, typing.Any]:
    return {
        'id': node_id,
        'key': node_id,
        'type': step,
        'title': node_id.title(),
        'position': {'x': 0, 'y': 0},
        'params': params or {},
    }


def _decide(model_id: str) -> dict[str, typing.Any]:
    """A manual trigger, then a model decision on ``model_id``."""
    return {
        'nodes': [
            _node('start', 'manual'),
            _node(
                'x',
                'model_decision',
                {
                    'model_id': model_id,
                    'prompt': 'Ship it?',
                    'branches': ['yes', 'no'],
                },
            ),
        ],
        'edges': [{'source': 'start', 'port': 0, 'target': 'x'}],
    }


DEPLOY_GRAPH = {
    'nodes': [
        _node('start', 'manual'),
        _node(
            'ship',
            'deploy',
            {
                'project_id': '{{ trigger.project }}',
                'environment': 'staging',
                'version': '{{ trigger.version }}',
            },
        ),
    ],
    'edges': [{'source': 'start', 'port': 0, 'target': 'ship'}],
}


def _sized(size: int) -> dict[str, typing.Any]:
    """:data:`DEPLOY_GRAPH`, padded to ``size`` bytes of graph JSON."""
    nodes = [dict(node) for node in DEPLOY_GRAPH['nodes']]
    body = {**DEPLOY_GRAPH, 'nodes': nodes}
    used = len(wf.Graph.model_validate(body).model_dump_json().encode())
    nodes[1]['title'] += 'x' * (size - used)
    return body


class WorkflowTestCase(support.InternalServiceTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        suffix = uuid.uuid4().hex[:10]
        self.org = f'wf-{suffix}'
        self.team = f'team-{suffix}'
        self.email = f'dev-{suffix}@example.com'
        # Resources in the org, and the same kinds in a foreign org.
        self.team2 = f'team2-{suffix}'
        self.project = f'proj-{suffix}'
        self.webhook = f'hook-{suffix}'
        self.member = f'member-{suffix}'
        self.foreign = {
            'org': f'wf-foreign-{suffix}',
            'team': f'fteam-{suffix}',
            'project': f'fproj-{suffix}',
            'webhook': f'fhook-{suffix}',
            'user': f'fuser-{suffix}',
        }
        self.base = f'/organizations/{self.org}/workflows'

        await graph.initialize()
        await workflows.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.pool = workflows.create_pool()
        await self.pool.open()
        self.store = workflows.WorkflowStore(self.pool)
        self.addAsyncCleanup(self._cleanup)

        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (t:Team {{id: {team}, slug: {team}, name: 'Ops'}})
            CREATE (t)-[:BELONGS_TO]->(o)
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'Dev', is_active: true}})
            CREATE (u)-[:MEMBER_OF {{role: 'developer'}}]->(o)
            CREATE (u)-[:MEMBER_OF]->(t)
            CREATE (t2:Team {{id: {team2}, slug: {team2}, name: 'Dev'}})
            CREATE (t2)-[:BELONGS_TO]->(o)
            CREATE (p:Project {{id: {project}, slug: {project}, name: 'P'}})
            CREATE (p)-[:OWNED_BY]->(t)
            CREATE (w:Webhook {{id: {webhook}, name: 'W'}})
            CREATE (w)-[:BELONGS_TO]->(o)
            CREATE (m:User {{id: {member}, email: {member}}})
            CREATE (m)-[:MEMBER_OF {{role: 'developer'}}]->(o)
            CREATE (fo:Organization {{id: {f_org}, slug: {f_org}}})
            CREATE (ft:Team {{id: {f_team}, slug: {f_team}}})
            CREATE (ft)-[:BELONGS_TO]->(fo)
            CREATE (fp:Project {{id: {f_project}, slug: {f_project}}})
            CREATE (fp)-[:OWNED_BY]->(ft)
            CREATE (fw:Webhook {{id: {f_webhook}}})
            CREATE (fw)-[:BELONGS_TO]->(fo)
            CREATE (fu:User {{id: {f_user}, email: {f_user}}})
            CREATE (fu)-[:MEMBER_OF {{role: 'developer'}}]->(fo)
            RETURN o.id AS id
            """,
            {
                'org': self.org,
                'team': self.team,
                'email': self.email,
                'team2': self.team2,
                'project': self.project,
                'webhook': self.webhook,
                'member': self.member,
            }
            | {f'f_{k}': v for k, v in self.foreign.items()},
            ['id'],
        )

        self.permissions = set(ALL_PERMISSIONS)
        self.user = user = models.User(
            id=self.email,
            email=self.email,
            display_name='Dev',
            is_active=True,
            is_admin=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        async def current_user() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=user,
                session_id='test-session',
                auth_method='jwt',
                permissions=set(self.permissions),
            )

        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: self.graph
        overrides[workflows._inject_store] = lambda: self.store
        # Activation and delete read the Secret Grants of the workflow.
        await secret_broker.initialize()
        self.secret_store = secret_broker.store.SecretStore(self.pool)
        overrides[secret_broker._inject_store] = lambda: self.secret_store
        # Activation reads the swarm store for a run_swarm step.
        overrides[swarms._inject_store] = lambda: swarms.SwarmStore(self.pool)
        overrides[workflows.run_store] = lambda: workflows.RunStore(self.pool)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )

    async def _cleanup(self) -> None:
        await self.client.aclose()
        await self.graph.execute(
            """
            MATCH (n) WHERE n.id IN {ids}
            DETACH DELETE n
            RETURN 1 AS ok
            """,
            {
                'ids': [
                    self.org,
                    self.team,
                    self.email,
                    self.team2,
                    self.project,
                    self.webhook,
                    self.member,
                    *self.foreign.values(),
                ]
            },
            ['ok'],
        )
        await secret_support.delete_secrets(self.pool, self.org)
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflows.workflows WHERE organization_id = %s',
                (self.org,),
            )
        await self.pool.close()
        await self.graph.close()

    async def _create(self, **body: typing.Any) -> httpx.Response:
        return await self.client.post(
            self.base + '/',
            json={'name': 'Deploy guard', 'owner_team_slug': self.team} | body,
        )

    async def _act_as_scheduler(self) -> None:
        """Authenticate as imbi-scheduler for a task that the user is
        accountable for, with the permissions of the test (#1338)."""
        role = f'wf-{self.org}'
        await self.grant_role(
            role,
            'workflow:write',
            '(:User {{email: {email}}})',
            email=self.email,
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (r:Role {{slug: {role}}}) DETACH DELETE r RETURN 1 AS ok',
            {'role': role},
            ['ok'],
        )
        await self.act_as_internal_service(
            common_permissions.SCHEDULER_ACCOUNT, self.permissions, self.email
        )

    async def test_star_and_unstar(self) -> None:
        self.assertEqual((await self._create()).status_code, 201)
        star = self.base + '/deploy-guard/star'

        async def starred() -> bool:
            (row,) = (await self.client.get(self.base + '/')).json()
            return bool(row['starred'])

        self.assertFalse(await starred())
        for _ in range(2):  # Idempotent.
            self.assertEqual((await self.client.put(star)).status_code, 204)
        self.assertTrue(await starred())
        for _ in range(2):
            self.assertEqual((await self.client.delete(star)).status_code, 204)
        self.assertFalse(await starred())

    async def test_star_unknown_workflow_is_404(self) -> None:
        response = await self.client.put(self.base + '/missing/star')
        self.assertEqual(response.status_code, 404)

    async def test_create_save_and_versions(self) -> None:
        response = await self._create()
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(body['slug'], 'deploy-guard')
        self.assertEqual(body['status'], 'draft')
        self.assertEqual(body['owner_team_slug'], self.team)
        self.assertEqual(body['latest_version'], 1)
        self.assertIsNone(body['active_version'])
        self.assertEqual(body['agent_ids'], [])
        self.assertEqual(
            {i['code'] for i in body['version']['validation']['issues']},
            {'no_trigger'},
        )

        response = await self._create()
        self.assertEqual(response.status_code, 409)

        response = await self.client.put(
            f'{self.base}/deploy-guard',
            json={
                'name': 'Deploy guard',
                'description': 'Guards deploys',
                'owner_team_slug': self.team,
                'graph': DEPLOY_GRAPH,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['latest_version'], 2)
        self.assertEqual(body['trigger_types'], ['manual'])
        self.assertEqual(body['version']['validation'], {'issues': []})
        self.assertEqual(body['version']['created_by'], self.email)

        response = await self.client.get(self.base + '/')
        self.assertEqual(
            [w['slug'] for w in response.json()], ['deploy-guard']
        )
        self.assertEqual(response.json()[0]['created_by'], self.email)

        response = await self.client.get(f'{self.base}/deploy-guard/versions')
        self.assertEqual([v['version'] for v in response.json()], [2, 1])
        response = await self.client.get(
            f'{self.base}/deploy-guard/versions/1'
        )
        self.assertEqual(response.json()['graph'], {'nodes': [], 'edges': []})
        response = await self.client.get(
            f'{self.base}/deploy-guard/versions/9'
        )
        self.assertEqual(response.status_code, 404)

    def _model(self, text: str, degraded: bool = False) -> mock.MagicMock:
        """Answer each description call with ``text``."""
        client = mock.MagicMock(spec=AnthropicClient)
        client.available = True
        client.complete_json = mock.AsyncMock(
            return_value=CompletionResult(
                data=prompted.Description(description=text),
                degraded=degraded,
            )
        )
        support.use_anthropic(self.test_app, client)
        return client

    async def _save_graph(self, graph_body: dict[str, typing.Any]) -> str:
        response = await self.client.put(
            f'{self.base}/deploy-guard',
            json={
                'name': 'Deploy guard',
                'owner_team_slug': self.team,
                'graph': graph_body,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return typing.cast(str, response.json()['description'])

    async def test_description(self) -> None:
        model = self._model('Deploys a project to staging.')
        # No steps: no model call.
        response = await self._create()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['description'], '')
        model.complete_json.assert_not_awaited()

        self.assertEqual(
            await self._save_graph(DEPLOY_GRAPH),
            'Deploys a project to staging.',
        )
        call = model.complete_json.call_args
        self.assertEqual(
            orjson.loads(call.args[0]),
            {
                'name': 'Deploy guard',
                'steps': [
                    {'key': 'start', 'title': 'Start', 'type': 'Manual run'},
                    {'key': 'ship', 'title': 'Ship', 'type': 'Deploy'},
                ],
                'connections': ['start:0 -> ship'],
            },
        )
        # Not seeded in the test graph: the packaged prompt.
        self.assertTrue(
            call.kwargs['system'].startswith(
                system_prompts.WORKFLOW_DESCRIPTION.text()
            )
        )

        # Moving a step keeps the description without a model call.
        model.complete_json.reset_mock()
        moved = orjson.loads(orjson.dumps(DEPLOY_GRAPH))
        moved['nodes'][1]['position'] = {'x': 200, 'y': 40}
        self.assertEqual(
            await self._save_graph(moved), 'Deploys a project to staging.'
        )
        model.complete_json.assert_not_awaited()

        # No answer: the description is kept.
        model = self._model('', degraded=True)
        moved['nodes'][1]['title'] = 'Ship it'
        self.assertEqual(
            await self._save_graph(moved), 'Deploys a project to staging.'
        )
        model.complete_json.assert_awaited_once()

    async def test_description_names_agents(self) -> None:
        model = self._model('Runs Fixer.')
        agent = f'agent-{uuid.uuid4().hex[:8]}'
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}})
            CREATE (a:Agent {{id: {agent}, slug: {agent}, name: 'Fixer'}})
            CREATE (a)-[:BELONGS_TO]->(o)
            RETURN a.id AS id
            """,
            {'org': self.org, 'agent': agent},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (a:Agent {{id: {id}}}) DETACH DELETE a RETURN 1 AS ok',
            {'id': agent},
            ['ok'],
        )
        response = await self._create(
            graph={
                'nodes': [
                    _node('start', 'manual'),
                    _node(
                        'fix',
                        'agent',
                        {'agent_id': agent, 'instruction': 'Fix it.'},
                    ),
                ],
                'edges': [{'source': 'start', 'port': 0, 'target': 'fix'}],
            }
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['description'], 'Runs Fixer.')
        sent = orjson.loads(model.complete_json.call_args.args[0])
        self.assertEqual(sent['steps'][1]['agent'], 'Fixer')

    async def test_save_at_graph_byte_limit(self) -> None:
        response = await self._create()
        self.assertEqual(response.status_code, 201, response.text)
        path = f'{self.base}/deploy-guard'
        body = {'name': 'Deploy guard', 'owner_team_slug': self.team}

        response = await self.client.put(
            path, json=body | {'graph': _sized(256 * 1024)}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['latest_version'], 2)
        self.assertEqual(
            response.json()['version']['validation'], {'issues': []}
        )

        response = await self.client.put(
            path, json=body | {'graph': _sized(256 * 1024 + 1)}
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            [i['code'] for i in response.json()['detail']],
            ['graph_too_large'],
        )
        response = await self.client.get(path)
        self.assertEqual(response.json()['latest_version'], 2)

    async def test_create_with_empty_derived_slug(self) -> None:
        response = await self._create(name='!!!')
        self.assertEqual(response.status_code, 422, response.text)
        response = await self._create(name='!!!', slug='bangs')
        self.assertEqual(response.status_code, 201, response.text)

    async def test_create_with_unknown_team(self) -> None:
        response = await self._create(owner_team_slug='nope')
        self.assertEqual(response.status_code, 422)

    async def test_owner_team_name_and_tags(self) -> None:
        tag_id = f'tag-{uuid.uuid4().hex[:8]}'
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}})
            CREATE (t:Tag {{id: {id}, slug: 'ops', name: 'Ops',
                            color: '#3B82F6'}})
            CREATE (t)-[:BELONGS_TO]->(o)
            RETURN t.id AS id
            """,
            {'org': self.org, 'id': tag_id},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (t:Tag {{id: {id}}}) DETACH DELETE t RETURN 1 AS ok',
            {'id': tag_id},
            ['ok'],
        )

        response = await self._create(tags=['nope'])
        self.assertEqual(response.status_code, 422, response.text)

        response = await self._create(tags=['ops', 'ops'])
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(body['owner_team_name'], 'Ops')
        self.assertEqual(
            body['tags'], [{'name': 'Ops', 'slug': 'ops', 'color': '#3B82F6'}]
        )

        response = await self.client.get(self.base + '/')
        self.assertEqual(response.json()[0]['tags'][0]['slug'], 'ops')
        self.assertEqual(response.json()[0]['owner_team_name'], 'Ops')

        path = f'{self.base}/deploy-guard'
        body = {'name': 'Deploy guard', 'owner_team_slug': self.team}
        response = await self.client.put(path, json=body)
        self.assertEqual(response.json()['tags'][0]['slug'], 'ops')

        response = await self.client.put(path, json=body | {'tags': []})
        self.assertEqual(response.json()['tags'], [])

    async def test_validate(self) -> None:
        graph_body = {
            'nodes': [
                _node('start', 'manual'),
                _node('x', 'carrier_pigeon'),
                _node('a', 'wait', {'duration': '{{ ghost.out }}'}),
                _node('b', 'wait', {'duration': '1m'}),
            ],
            'edges': [
                {'source': 'start', 'port': 0, 'target': 'a'},
                {'source': 'a', 'port': 0, 'target': 'b'},
                {'source': 'b', 'port': 0, 'target': 'a'},
                {'source': 'b', 'port': 0, 'target': 'start'},
            ],
        }
        response = await self.client.post(
            f'{self.base}/anything/validate', json={'graph': graph_body}
        )
        self.assertEqual(response.status_code, 200, response.text)
        codes = {i['code'] for i in response.json()['issues']}
        self.assertTrue(
            {
                'unknown_type',
                'cycle',
                'unknown_reference',
                'edge_into_trigger',
            }
            <= codes,
            codes,
        )
        response = await self.client.get(self.base + '/')
        self.assertEqual(response.json(), [])

    async def test_activate_and_pause(self) -> None:
        await self._create(graph=DEPLOY_GRAPH)
        response = await self.client.post(f'{self.base}/deploy-guard/pause')
        self.assertEqual(response.status_code, 409)

        response = await self.client.post(f'{self.base}/deploy-guard/activate')
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['status'], 'active')
        self.assertEqual(body['active_version'], 1)
        self.assertEqual(body['activated_by'], self.email)
        self.assertIsNotNone(body['activated_at'])

        # A save does not change the active version.
        response = await self.client.put(
            f'{self.base}/deploy-guard',
            json={'name': 'Deploy guard', 'owner_team_slug': self.team},
        )
        self.assertEqual(response.json()['active_version'], 1)
        self.assertEqual(response.json()['latest_version'], 2)
        # The list reads the trigger types of both versions.
        (row,) = (await self.client.get(self.base + '/')).json()
        self.assertEqual(row['trigger_types'], [])
        self.assertEqual(row['active_trigger_types'], ['manual'])

        # Version 2 has no trigger, so it cannot be activated.
        response = await self.client.post(
            f'{self.base}/deploy-guard/activate', json={'version': 2}
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()['detail']['error'], 'validation_failed'
        )

        response = await self.client.post(f'{self.base}/deploy-guard/pause')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'paused')

    async def test_list_filters_by_agent_of_active_version(self) -> None:
        suffix = uuid.uuid4().hex[:8]
        fixer, writer = f'fixer-id-{suffix}', f'writer-id-{suffix}'
        # Activating an agent step needs it.
        self.permissions.add('ticket:create')
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}})
            CREATE (a:Agent {{id: {fixer}, slug: {fixer_slug},
                              name: 'Fixer'}})
            CREATE (a)-[:BELONGS_TO]->(o)
            CREATE (b:Agent {{id: {writer}, slug: {writer_slug},
                              name: 'Writer'}})
            CREATE (b)-[:BELONGS_TO]->(o)
            RETURN a.id AS id
            """,
            {
                'org': self.org,
                'fixer': fixer,
                'fixer_slug': f'fixer-{suffix}',
                'writer': writer,
                'writer_slug': f'writer-{suffix}',
            },
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (a:Agent) WHERE a.id IN {ids} DETACH DELETE a'
            ' RETURN 1 AS ok',
            {'ids': [fixer, writer]},
            ['ok'],
        )

        def uses(agent_id: str) -> dict[str, typing.Any]:
            return {
                'nodes': [
                    _node('start', 'manual'),
                    _node(
                        'fix',
                        'agent',
                        {'agent_id': agent_id, 'instruction': 'Fix it.'},
                    ),
                ],
                'edges': [{'source': 'start', 'port': 0, 'target': 'fix'}],
            }

        async def make(name: str, agent_id: str, activate: bool) -> str:
            response = await self._create(name=name, graph=uses(agent_id))
            self.assertEqual(response.status_code, 201, response.text)
            slug = str(response.json()['slug'])
            if activate:
                response = await self.client.post(
                    f'{self.base}/{slug}/activate'
                )
                self.assertEqual(response.status_code, 200, response.text)
            return slug

        active = await make('Active fixer', fixer, True)
        paused = await make('Paused fixer', fixer, True)
        response = await self.client.post(f'{self.base}/{paused}/pause')
        self.assertEqual(response.status_code, 200, response.text)
        # A draft has no active version.
        await make('Draft fixer', fixer, False)
        # Version 1 used Fixer; the active version 2 uses Writer.
        moved = await make('Moved', fixer, True)
        response = await self.client.put(
            f'{self.base}/{moved}',
            json={
                'name': 'Moved',
                'owner_team_slug': self.team,
                'graph': uses(writer),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.post(
            f'{self.base}/{moved}/activate', json={'version': 2}
        )
        self.assertEqual(response.status_code, 200, response.text)
        # The latest version, not the active one, uses Writer here.
        response = await self.client.put(
            f'{self.base}/{active}',
            json={
                'name': 'Active fixer',
                'owner_team_slug': self.team,
                'graph': uses(writer),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

        async def listed(ref: str) -> dict[str, str]:
            response = await self.client.get(
                self.base + '/', params={'agent': ref}
            )
            self.assertEqual(response.status_code, 200, response.text)
            return {w['slug']: w['status'] for w in response.json()}

        for ref in (fixer, f'fixer-{suffix}'):
            self.assertEqual(
                await listed(ref), {active: 'active', paused: 'paused'}
            )
        self.assertEqual(await listed(writer), {moved: 'active'})
        self.assertEqual(await listed('missing'), {})
        self.assertEqual(
            len((await self.client.get(self.base + '/')).json()), 4
        )

    async def test_activate_allows_a_condition_type_mismatch(self) -> None:
        check = _node(
            'check',
            'condition',
            {
                'conditions': [
                    {
                        'a': '{{ ship.status }}',
                        'operator': 'greater_than',
                        'b': '5',
                    }
                ]
            },
        )
        response = await self._create(
            graph={
                'nodes': [*DEPLOY_GRAPH['nodes'], check],
                'edges': [
                    *DEPLOY_GRAPH['edges'],
                    {'source': 'ship', 'port': 0, 'target': 'check'},
                ],
            }
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            [
                i['code']
                for i in response.json()['version']['validation']['issues']
            ],
            ['condition_type_mismatch'],
        )
        response = await self.client.post(f'{self.base}/deploy-guard/activate')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'active')

    async def test_scheduled_activation_records_the_accountable(
        self,
    ) -> None:
        """A scheduled task activates as its accountable principal, not
        as the scheduler; a task that only the scheduler is accountable
        for cannot activate (#1303)."""
        await self._create(graph=DEPLOY_GRAPH)
        activate = f'{self.base}/deploy-guard/activate'
        await self.act_as_internal_service(
            common_permissions.SCHEDULER_ACCOUNT,
            self.permissions,
        )
        response = await self.client.post(activate)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'internal_accountable'
        )
        # The accountable principal must be a member with a role.
        await self._act_as_scheduler()
        response = await self.client.post(activate)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['activated_by'], self.email)

    async def test_activate_needs_step_permissions(self) -> None:
        await self._create(graph=DEPLOY_GRAPH)
        self.permissions.discard('project:deployment:write')
        response = await self.client.post(
            f'{self.base}/deploy-guard/activate', json={'version': 1}
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail'],
            {
                'error': 'missing_permissions',
                'permissions': ['project:deployment:write'],
            },
        )
        response = await self.client.get(f'{self.base}/deploy-guard')
        self.assertEqual(response.json()['status'], 'draft')

    async def test_delete(self) -> None:
        await self._create()
        response = await self.client.delete(f'{self.base}/deploy-guard')
        self.assertEqual(response.status_code, 204)
        response = await self.client.get(f'{self.base}/deploy-guard')
        self.assertEqual(response.status_code, 404)
        response = await self.client.delete(f'{self.base}/deploy-guard')
        self.assertEqual(response.status_code, 404)

    async def test_delete_removes_the_workflow_from_grants(self) -> None:
        body = (await self._create()).json()
        binding = await secret_support.add_http_binding(
            self.secret_store, self.org, 'secret://prod/github', grantable=True
        )
        grant = await self.secret_store.create(
            'grants',
            self.org,
            {
                'agent_ids': ['agent-x'],
                'workflow_ids': [body['id']],
                'project_ids': [],
                'binding_ids': [binding['id']],
                'purposes': ['github_read'],
                'delivery_modes': ['http_header'],
                'max_ttl_seconds': 900,
                'created_by': 'test',
            },
        )
        response = await self.client.delete(f'{self.base}/deploy-guard')
        self.assertEqual(response.status_code, 204)
        kept = await self.secret_store.get('grants', self.org, grant['id'])
        assert kept is not None
        self.assertEqual(
            (kept['agent_ids'], kept['workflow_ids']), (['agent-x'], [])
        )

    async def test_permission_required(self) -> None:
        self.permissions.discard('workflow:create')
        response = await self._create()
        self.assertEqual(response.status_code, 403)

    async def test_step_types(self) -> None:
        response = await self.client.get(
            f'/organizations/{self.org}/workflow-step-types/'
        )
        self.assertEqual(response.status_code, 200)
        types = {s['type']: s for s in response.json()}
        self.assertEqual(types['deploy']['ports'], ['Succeeded', 'Failed'])
        self.assertIsNone(types['model_decision']['ports'])
        self.assertEqual(types['condition']['ports'], ['True', 'False'])
        self.assertEqual(types['condition']['category'], 'logic')
        self.assertTrue(types['manual']['trigger'])

    async def _resource_issues(
        self, step: str, params: dict[str, typing.Any]
    ) -> list[str]:
        response = await self.client.post(
            f'{self.base}/anything/validate',
            json={
                'graph': {
                    'nodes': [
                        _node('start', 'manual'),
                        _node('x', step, params),
                    ],
                    'edges': [{'source': 'start', 'port': 0, 'target': 'x'}],
                }
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return [
            i['message']
            for i in response.json()['issues']
            if i['code'] == 'resource_not_in_organization'
        ]

    async def test_project_must_be_in_org(self) -> None:
        deployed = {'environment': 'staging', 'version': '1'}
        released = {
            'from_environment': 'testing',
            'environment': 'staging',
            'commit': 'abc1234',
        }
        for project, expected in (
            (self.project, 0),
            ('{{ trigger.project }}', 0),
            (self.foreign['project'], 1),
            ('missing', 1),
        ):
            for step, params in (
                ('deploy', deployed),
                ('rollback', deployed),
                ('release', released),
            ):
                issues = await self._resource_issues(
                    step, {**params, 'project_id': project}
                )
                self.assertEqual(len(issues), expected, (step, project))

    async def test_deployment_trigger_projects_must_be_in_org(self) -> None:
        for step in ('deployment_recorded', 'release_recorded'):
            issues = await self._resource_issues(
                step,
                {'projects': [self.project, self.foreign['project']]},
            )
            self.assertEqual(len(issues), 1, step)
            self.assertIn(self.foreign['project'], issues[0])

    async def test_deployment_trigger_projects_not_a_list(self) -> None:
        """A bad value is a param issue, not a server error."""
        self.assertEqual(
            await self._resource_issues(
                'deployment_recorded', {'projects': 42}
            ),
            [],
        )

    async def test_webhook_must_be_in_org(self) -> None:
        for webhook, expected in (
            (self.webhook, 0),
            (self.foreign['webhook'], 1),
        ):
            issues = await self._resource_issues(
                'webhook', {'webhook_id': webhook}
            )
            self.assertEqual(len(issues), expected, webhook)

    async def test_email_team_must_be_in_org(self) -> None:
        issues = await self._resource_issues(
            'email',
            {
                'subject': 's',
                'body': 'b',
                'to': [
                    {'kind': 'team', 'id': self.team2},
                    {'kind': 'team', 'id': self.foreign['team']},
                ],
            },
        )
        self.assertEqual(len(issues), 1)
        self.assertIn(self.foreign['team'], issues[0])

    async def test_email_user_must_be_org_member(self) -> None:
        issues = await self._resource_issues(
            'email',
            {
                'subject': 's',
                'body': 'b',
                'to': [
                    {'kind': 'user', 'id': self.member},
                    {'kind': 'user', 'id': self.foreign['user']},
                    {'kind': 'user', 'id': '{{ trigger.user }}'},
                ],
            },
        )
        self.assertEqual(len(issues), 1)
        self.assertIn(self.foreign['user'], issues[0])

    async def _join(self, team: str) -> None:
        await self.graph.execute(
            """
            MATCH (u:User {{id: {email}}}), (t:Team {{id: {team}}})
            CREATE (u)-[:MEMBER_OF]->(t)
            RETURN t.id AS id
            """,
            {'email': self.email, 'team': team},
            ['id'],
        )

    async def _leave_team(self) -> None:
        await self.graph.execute(
            """
            MATCH (:User {{id: {email}}})-[r:MEMBER_OF]->(:Team {{id: {team}}})
            DELETE r
            RETURN 1 AS ok
            """,
            {'email': self.email, 'team': self.team},
            ['ok'],
        )

    async def test_delete_without_delete_permission(self) -> None:
        await self._create()
        self.permissions.discard('workflow:delete')
        url = f'{self.base}/deploy-guard'
        await self._leave_team()
        response = await self.client.delete(url)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'owner_team_forbidden'
        )
        await self._join(self.team)
        response = await self.client.delete(url)
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.delete(url)
        self.assertEqual(response.status_code, 404, response.text)

    async def test_delete_with_only_delete_permission(self) -> None:
        await self._create()
        self.permissions.discard('workflow:write')
        await self._leave_team()
        response = await self.client.delete(f'{self.base}/deploy-guard')
        self.assertEqual(response.status_code, 204, response.text)

    async def test_delete_conflicts_when_owner_team_changed(self) -> None:
        await self._create()
        self.permissions.discard('workflow:delete')
        await self._join(self.team2)
        await self._leave_team()
        real_get = self.store.get

        async def stale_get(org_id: str, slug: str) -> dict[str, typing.Any]:
            # The owner team as it was before someone else changed it.
            row = await real_get(org_id, slug)
            assert row is not None
            return row | {'owner_team_id': self.team2}

        url = f'{self.base}/deploy-guard'
        with mock.patch.object(self.store, 'get', side_effect=stale_get):
            response = await self.client.delete(url)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'conflict')
        response = await self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_create_needs_owner_team_member_or_admin(self) -> None:
        response = await self._create(owner_team_slug=self.team2)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'owner_team_forbidden'
        )
        self.user.is_admin = True
        response = await self._create(owner_team_slug=self.team2)
        self.assertEqual(response.status_code, 201, response.text)

    async def test_owner_team_change_needs_member_or_admin(self) -> None:
        await self._create()
        await self._leave_team()
        body = {'name': 'Deploy guard', 'owner_team_slug': self.team2}
        url = f'{self.base}/deploy-guard'
        response = await self.client.put(url, json=body)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'owner_team_forbidden'
        )

        # A save that keeps the owner team needs no membership.
        response = await self.client.put(
            url, json=body | {'owner_team_slug': self.team}
        )
        self.assertEqual(response.status_code, 200, response.text)

        await self.graph.execute(
            """
            MATCH (u:User {{id: {email}}}), (t:Team {{id: {team}}})
            CREATE (u)-[:MEMBER_OF]->(t)
            RETURN t.id AS id
            """,
            {'email': self.email, 'team': self.team},
            ['id'],
        )
        response = await self.client.put(url, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['owner_team_slug'], self.team2)

        # An admin can move it back without being a member of team2.
        self.user.is_admin = True
        response = await self.client.put(
            url, json=body | {'owner_team_slug': self.team}
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_save_conflicts_when_owner_team_changed(self) -> None:
        await self._create()
        real_get = self.store.get

        async def stale_get(org_id: str, slug: str) -> dict[str, typing.Any]:
            # The owner team as it was before someone else changed it.
            row = await real_get(org_id, slug)
            assert row is not None
            return row | {'owner_team_id': self.team2}

        with mock.patch.object(self.store, 'get', side_effect=stale_get):
            self.user.is_admin = True
            response = await self.client.put(
                f'{self.base}/deploy-guard',
                json={'name': 'Renamed', 'owner_team_slug': self.team},
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'conflict')
        response = await self.client.get(f'{self.base}/deploy-guard')
        self.assertEqual(response.json()['name'], 'Deploy guard')
        self.assertEqual(response.json()['latest_version'], 1)

    async def _set_org_slug(self, slug: str) -> None:
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            ' SET o.slug = {slug} RETURN o.id AS id',
            {'org': self.org, 'slug': slug},
            ['id'],
        )

    async def test_save_conflicts_when_org_renamed(self) -> None:
        # #780: a rename that commits after the checks of a save moves
        # the prompt references that the save checked.
        self.addAsyncCleanup(self._set_org_slug, self.org)
        await self._create()
        real_get = self.store.get

        async def renaming_get(
            org_id: str, slug: str
        ) -> dict[str, typing.Any] | None:
            row = await real_get(org_id, slug)
            await self._set_org_slug(f'{self.org}-new')
            return row

        with mock.patch.object(self.store, 'get', side_effect=renaming_get):
            response = await self.client.put(
                f'{self.base}/deploy-guard',
                json={'name': 'Renamed', 'owner_team_slug': self.team},
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('renamed', response.json()['detail']['message'])
        await self._set_org_slug(self.org)
        response = await self.client.get(f'{self.base}/deploy-guard')
        self.assertEqual(response.json()['latest_version'], 1)

    async def test_delete_conflicts_when_org_renamed(self) -> None:
        # #829: a rename that commits after the org lookup of a delete
        # would leave the prompts of the workflow unarchived.
        self.addAsyncCleanup(self._set_org_slug, self.org)
        await self._create()
        real_delete = self.store.delete

        async def renaming_delete(
            *args: typing.Any, **kwargs: typing.Any
        ) -> str:
            await self._set_org_slug(f'{self.org}-new')
            return await real_delete(*args, **kwargs)

        with mock.patch.object(
            self.store, 'delete', side_effect=renaming_delete
        ):
            response = await self.client.delete(f'{self.base}/deploy-guard')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('renamed', response.json()['detail']['message'])
        await self._set_org_slug(self.org)
        response = await self.client.get(f'{self.base}/deploy-guard')
        self.assertEqual(response.status_code, 200)

    async def test_create_conflicts_when_org_renamed(self) -> None:
        # #780: the slug check runs on the connection of the create.
        self.addAsyncCleanup(self._set_org_slug, self.org)
        real_check = workflows_endpoints._check_llm_call

        async def renaming_check(*args: typing.Any) -> None:
            await real_check(*args)
            await self._set_org_slug(f'{self.org}-new')

        with mock.patch.object(
            workflows_endpoints, '_check_llm_call', renaming_check
        ):
            response = await self._create()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('renamed', response.json()['detail']['message'])
        await self._set_org_slug(self.org)
        response = await self.client.get(f'{self.base}/deploy-guard')
        self.assertEqual(response.status_code, 404)

    async def _codes(
        self, step: str, params: dict[str, typing.Any]
    ) -> set[str]:
        response = await self.client.post(
            f'{self.base}/anything/validate',
            json={
                'graph': {
                    'nodes': [
                        _node('start', 'manual'),
                        _node('x', step, params),
                    ],
                    'edges': [{'source': 'start', 'port': 0, 'target': 'x'}],
                }
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return {i['code'] for i in response.json()['issues']}

    async def test_resource_id_templates_must_be_plain_references(
        self,
    ) -> None:
        params = {'environment': 'staging', 'version': '1'}
        for value in (
            "{{ 'x' }}",
            f"{{{{ '{self.foreign['project']}' }}}}",
            'a{{ trigger.p }}',
            '{{ trigger.p | lower }}',
            '{{ trigger }}',
            f'{self.foreign["project"]}{{# #}}',
            '{% if true %}x{% endif %}',
        ):
            codes = await self._codes(
                'deploy', {**params, 'project_id': value}
            )
            self.assertIn('invalid_reference', codes, value)
        codes = await self._codes(
            'deploy', {**params, 'project_id': '{{ trigger.project }}'}
        )
        self.assertNotIn('invalid_reference', codes)
        codes = await self._codes(
            'email',
            {
                'subject': 's',
                'body': 'b',
                'to': [{'kind': 'team', 'id': "{{ 'x' }}"}],
            },
        )
        self.assertIn('invalid_reference', codes)

    async def test_webhook_id_must_be_literal(self) -> None:
        codes = await self._codes(
            'webhook', {'webhook_id': '{{ trigger.webhook }}'}
        )
        self.assertIn('invalid_reference', codes)
        codes = await self._codes('webhook', {'webhook_id': self.webhook})
        self.assertNotIn('invalid_reference', codes)

    async def test_agent_must_be_in_org_and_literal(self) -> None:
        agent, foreign = (f'agent-{uuid.uuid4().hex[:8]}' for _ in range(2))
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}}),
                  (fo:Organization {{id: {f_org}}})
            CREATE (a:Agent {{id: {agent}, slug: {agent}}})
            CREATE (a)-[:BELONGS_TO]->(o)
            CREATE (fa:Agent {{id: {foreign}, slug: {foreign}}})
            CREATE (fa)-[:BELONGS_TO]->(fo)
            RETURN a.id AS id
            """,
            {
                'org': self.org,
                'f_org': self.foreign['org'],
                'agent': agent,
                'foreign': foreign,
            },
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (a:Agent) WHERE a.id IN {ids} DETACH DELETE a'
            ' RETURN 1 AS ok',
            {'ids': [agent, foreign]},
            ['ok'],
        )
        for agent_id, project, expected in (
            (agent, self.project, 0),
            (foreign, None, 1),
            (agent, self.foreign['project'], 1),
        ):
            issues = await self._resource_issues(
                'agent',
                {
                    'agent_id': agent_id,
                    'instruction': 'Look.',
                    'project_id': project,
                },
            )
            self.assertEqual(len(issues), expected, (agent_id, project))
        # A task completed trigger filters on an agent of the org only.
        for agent_id, expected in ((agent, 0), (foreign, 1)):
            issues = await self._resource_issues(
                'ticket_state_changed', {'agent_id': agent_id}
            )
            self.assertEqual(len(issues), expected, agent_id)
        codes = await self._codes(
            'ticket_state_changed', {'agent_id': '{{ trigger.agent }}'}
        )
        self.assertIn('invalid_reference', codes)
        # The hand-off agent of an update_ticket step: a literal id of
        # the org only.
        for agent_id, expected in ((agent, 0), (foreign, 1)):
            issues = await self._resource_issues(
                'update_ticket',
                {'ticket': 'T-1', 'hand_off': {'agent_id': agent_id}},
            )
            self.assertEqual(len(issues), expected, agent_id)
        codes = await self._codes(
            'update_ticket',
            {'ticket': 'T-1', 'hand_off': {'agent_id': '{{ trigger.a }}'}},
        )
        self.assertIn('invalid_reference', codes)
        # The agent of a create_ticket step too. Its project is an id
        # of the org, or a reference.
        ticket = {'title': 'T', 'description': 'D'}
        for params, expected in (
            ({'agent_id': agent, 'project': self.project}, 0),
            ({'agent_id': foreign}, 1),
            ({'project': self.foreign['project']}, 1),
        ):
            issues = await self._resource_issues(
                'create_ticket', {**ticket, **params}
            )
            self.assertEqual(len(issues), expected, params)
        codes = await self._codes(
            'create_ticket', {**ticket, 'agent_id': '{{ trigger.a }}'}
        )
        self.assertIn('invalid_reference', codes)
        codes = await self._codes(
            'create_ticket', {**ticket, 'project': '{{ trigger.project }}'}
        )
        self.assertNotIn('invalid_reference', codes)
        # Run input must not choose the agent. The project can be one
        # plain reference, such as an earlier step's output, and no more.
        for params in (
            {'agent_id': '{{ trigger.agent }}'},
            {'agent_id': agent, 'project_id': '{{ trigger.payload.p | x }}'},
            {'agent_id': agent, 'project_id': 'p-{{ review.result.p }}'},
        ):
            codes = await self._codes('agent', {**params, 'instruction': 'x'})
            self.assertIn('invalid_reference', codes, params)
        for project in (
            '{{ review.result.project }}',
            '{{ trigger.payload.p }}',
        ):
            codes = await self._codes(
                'agent',
                {'agent_id': agent, 'project_id': project, 'instruction': 'x'},
            )
            self.assertNotIn('invalid_reference', codes, project)
        # The webhook's project comes from the run's origin, so it is
        # allowed, but only when every trigger is a webhook.
        hooked = {
            'agent_id': agent,
            'instruction': 'x',
            'project_id': '{{ trigger.project }}',
        }
        codes = await self._codes('agent', hooked)
        self.assertNotIn('invalid_reference', codes)
        self.assertIn('trigger_project_needs_webhook', codes)
        response = await self.client.post(
            f'{self.base}/anything/validate',
            json={
                'graph': {
                    'nodes': [
                        _node(
                            'start', 'webhook', {'webhook_id': self.webhook}
                        ),
                        _node('x', 'agent', hooked),
                    ],
                    'edges': [{'source': 'start', 'port': 0, 'target': 'x'}],
                }
            },
        )
        self.assertEqual(response.json()['issues'], [], response.text)

        graph_ = {
            'nodes': [
                _node('start', 'manual'),
                _node('x', 'agent', {'agent_id': agent, 'instruction': 'x'}),
            ],
            'edges': [{'source': 'start', 'port': 0, 'target': 'x'}],
        }
        response = await self._create(graph=graph_)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['agent_ids'], [agent])
        self.assertEqual(await self.store.agent_references(self.org, agent), 1)
        self.assertEqual(
            await self.store.agent_references(self.org, foreign), 0
        )
        # A ticket_state_changed trigger that names the agent also uses it.
        response = await self._create(
            name='Task chain',
            graph={
                'nodes': [
                    _node('start', 'ticket_state_changed', {'agent_id': agent})
                ],
                'edges': [],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(await self.store.agent_references(self.org, agent), 2)
        # So does the hand-off of an update_ticket step.
        response = await self._create(
            name='Hand to agent',
            graph={
                'nodes': [
                    _node('start', 'manual'),
                    _node(
                        'x',
                        'update_ticket',
                        {'ticket': 'T-1', 'hand_off': {'agent_id': agent}},
                    ),
                ],
                'edges': [{'source': 'start', 'port': 0, 'target': 'x'}],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(await self.store.agent_references(self.org, agent), 3)
        # And the agent of a create_ticket step.
        response = await self._create(
            name='Make for agent',
            graph={
                'nodes': [
                    _node('start', 'manual'),
                    _node(
                        'x',
                        'create_ticket',
                        {'title': 'T', 'description': 'D', 'agent_id': agent},
                    ),
                ],
                'edges': [{'source': 'start', 'port': 0, 'target': 'x'}],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(await self.store.agent_references(self.org, agent), 4)

    async def _models(self) -> dict[str, str]:
        """Create AI models in the org and one in the foreign org."""
        suffix = uuid.uuid4().hex[:10]
        ids = {
            'decision': f'dec-{suffix}',
            'disabled': f'off-{suffix}',
            'generative': f'gen-{suffix}',
            'foreign': f'fdec-{suffix}',
            # The slug of the ``decision`` model.
            'slug': f'jev-{suffix}',
        }
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}}),
                  (fo:Organization {{id: {f_org}}})
            CREATE (d:AIModel {{id: {decision}, slug: {slug},
                                model_type: 'decision', enabled: true}})
            CREATE (d)-[:BELONGS_TO]->(o)
            CREATE (x:AIModel {{id: {disabled}, slug: {disabled},
                                model_type: 'decision', enabled: false}})
            CREATE (x)-[:BELONGS_TO]->(o)
            CREATE (g:AIModel {{id: {generative}, slug: {generative},
                                model_type: 'generative', enabled: true}})
            CREATE (g)-[:BELONGS_TO]->(o)
            CREATE (f:AIModel {{id: {foreign}, slug: {foreign},
                                model_type: 'decision', enabled: true}})
            CREATE (f)-[:BELONGS_TO]->(fo)
            RETURN d.id AS id
            """,
            {'org': self.org, 'f_org': self.foreign['org'], **ids},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (m:AIModel) WHERE m.id IN {ids} DETACH DELETE m'
            ' RETURN 1 AS ok',
            {'ids': [v for k, v in ids.items() if k != 'slug']},
            ['ok'],
        )
        return ids

    async def test_model_decision_model_must_be_usable(self) -> None:
        ids = await self._models()
        model_codes = {
            'model_not_found',
            'model_disabled',
            'model_not_decision',
        }
        for model_id, expected in (
            (ids['decision'], set[str]()),
            (ids['slug'], set[str]()),
            ('{{ trigger.model }}', set[str]()),
            ('missing', {'model_not_found'}),
            (ids['foreign'], {'model_not_found'}),
            (ids['disabled'], {'model_disabled'}),
            (ids['generative'], {'model_not_decision'}),
        ):
            codes = await self._codes(
                'model_decision',
                {
                    'model_id': model_id,
                    'prompt': 'Ship it?',
                    'branches': ['yes', 'no'],
                },
            )
            self.assertEqual(codes & model_codes, expected, model_id)

    async def test_activation_refuses_a_missing_model(self) -> None:
        response = await self._create(graph=_decide('missing'))
        self.assertEqual(response.status_code, 201, response.text)
        issues = response.json()['version']['validation']['issues']
        self.assertIn('model_not_found', {i['code'] for i in issues})
        slug = response.json()['slug']
        response = await self.client.post(f'{self.base}/{slug}/activate')
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn(
            'model_not_found',
            {i['code'] for i in response.json()['detail']['issues']},
        )

    async def test_model_references(self) -> None:
        ids = await self._models()
        names = [ids['decision'], ids['slug']]
        self.assertEqual(
            await self.store.model_references(self.org, names), []
        )
        # One step names the model by id, the other by slug.
        response = await self._create(
            name='Guard B', graph=_decide(ids['decision'])
        )
        self.assertEqual(response.status_code, 201, response.text)
        guard_b = response.json()['slug']
        response = await self._create(
            name='Guard A', graph=_decide(ids['slug'])
        )
        self.assertEqual(response.status_code, 201, response.text)
        guard_a = response.json()['slug']
        self.assertEqual(
            await self.store.model_references(self.org, names),
            sorted([guard_a, guard_b]),
        )
        self.assertEqual(
            await self.store.model_references(self.foreign['org'], names),
            [],
        )
        # A save that drops the step frees the model: the old version
        # is neither latest nor active, and no run pins it.
        response = await self.client.put(
            f'{self.base}/{guard_b}',
            json={
                'name': 'Guard B',
                'owner_team_slug': self.team,
                'graph': {'nodes': [_node('start', 'manual')], 'edges': []},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            await self.store.model_references(self.org, names), [guard_a]
        )


class ScriptPreviewTestCase(WorkflowTestCase):
    """``POST .../workflows/script-preview`` in the real sandbox."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        runner = await self.enterAsyncContext(
            script_runner.open_runner(
                processes=1, max_memory=16 * 1024 * 1024, max_seconds=2.0
            )
        )
        self.runner: script_runner.Runner | None = runner
        self.test_app.dependency_overrides[
            workflows_endpoints._script_runner
        ] = lambda: self.runner

    async def _preview(self, **body: typing.Any) -> httpx.Response:
        return await self.client.post(
            f'{self.base}/script-preview',
            json={
                'code': "{'count': n * 2}",
                'inputs': {'n': 3},
                'output_fields': [{'name': 'count', 'type': 'integer'}],
            }
            | body,
        )

    async def test_result(self) -> None:
        response = await self._preview(
            code="print('hi')\n{'count': n, 'branch': 'b'}",
            branches=['a', 'b'],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'output': {
                    'result': {'count': 3},
                    'branch': 'b',
                    'stdout': 'hi\n',
                },
                'port': 1,
                'error': None,
                'message': None,
            },
        )

    async def test_script_error_is_a_result(self) -> None:
        response = await self._preview(code="raise ValueError('nope')")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'output': None,
                'port': None,
                'error': 'script_error',
                'message': 'ValueError: nope',
            },
        )

    async def test_invalid_params(self) -> None:
        response = await self._preview(inputs={'lambda': 1})
        self.assertEqual(response.status_code, 422, response.text)

    async def test_needs_workflow_write(self) -> None:
        self.permissions.discard('workflow:write')
        response = await self._preview()
        self.assertEqual(response.status_code, 403, response.text)

    async def test_no_sandbox(self) -> None:
        self.runner = None
        response = await self._preview()
        self.assertEqual(response.status_code, 503, response.text)


class LLMCallStepTestCase(WorkflowTestCase):
    """The CMS prompt of an LLM Call step: checked on save, archived
    when the node or the workflow goes."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        suffix = uuid.uuid4().hex[:8]
        self.provider = f'prov-{suffix}'
        self.structured = f'chat-s-{suffix}'
        self.plain = f'chat-p-{suffix}'
        self.completion = f'text-c-{suffix}'
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}})
            CREATE (p:AIProvider {{id: {provider}, slug: {provider},
                                   name: 'P', driver: 'anthropic',
                                   enabled: true, org_id: {org}}})
            CREATE (s:AIModel {{id: {structured}, slug: {structured},
                                name: 'S', model_id: 's',
                                model_type: 'generative', enabled: true,
                                supports_structured_output: true,
                                org_id: {org}}})
            CREATE (m:AIModel {{id: {plain}, slug: {plain}, name: 'M',
                                model_id: 'm', model_type: 'generative',
                                enabled: true,
                                supports_structured_output: false,
                                org_id: {org}}})
            CREATE (c:AIModel {{id: {completion}, slug: {completion},
                                name: 'C', model_id: 'c',
                                model_type: 'generative', kind: 'completion',
                                enabled: true,
                                supports_structured_output: false,
                                org_id: {org}}})
            CREATE (s)-[:SERVED_BY]->(p)
            CREATE (m)-[:SERVED_BY]->(p)
            CREATE (c)-[:SERVED_BY]->(p)
            CREATE (p)-[:BELONGS_TO]->(o)
            CREATE (s)-[:BELONGS_TO]->(o)
            CREATE (m)-[:BELONGS_TO]->(o)
            CREATE (c)-[:BELONGS_TO]->(o)
            RETURN p.id AS id
            """,
            {
                'org': self.org,
                'provider': self.provider,
                'structured': self.structured,
                'plain': self.plain,
                'completion': self.completion,
            },
            ['id'],
        )
        self.addAsyncCleanup(self._cleanup_prompts)
        await self._prompt('sum', self.structured)
        await self._prompt('plain', self.plain)
        await self._prompt('ask', self.plain)
        await self._prompt('text', self.completion)

    async def _cleanup_prompts(self) -> None:
        await self.graph.execute(
            """
            MATCH (p:Prompt {{namespace: 'workflows'}})
            WHERE p.slug STARTS WITH {prefix}
            OPTIONAL MATCH (v:PromptVersion)-[:VERSION_OF]->(p)
            DETACH DELETE v, p
            RETURN 1 AS ok
            """,
            {'prefix': f'{self.org}.'},
            ['ok'],
        )
        await self.graph.execute(
            """
            MATCH (n) WHERE n.id IN {ids}
            DETACH DELETE n
            RETURN 1 AS ok
            """,
            {
                'ids': [
                    self.provider,
                    self.structured,
                    self.plain,
                    self.completion,
                ]
            },
            ['ok'],
        )

    def _ref(self, key: str) -> str:
        return f'workflows/{self.org}.deploy-guard.{key}'

    async def _prompt(self, key: str, model: str) -> None:
        await prompts.insert_prompt(
            self.graph,
            prompts.PromptCreate(
                namespace='workflows',
                name=key,
                slug=self._ref(key).partition('/')[2],
                version=prompts.PromptVersionCreate(
                    system='Summarize {{ diff }}.',
                    model=model,
                    variable_schema={'diff': {'type': 'any'}},
                ),
            ),
            self.email,
            label_first_version=True,
        )

    def _graph(self, **nodes: dict[str, typing.Any]) -> dict[str, typing.Any]:
        return {
            'nodes': [
                _node('start', 'manual'),
                *(
                    _node(
                        key,
                        'llm_call',
                        {'prompt_ref': self._ref(key), 'prompt_version': 1}
                        | params,
                    )
                    for key, params in nodes.items()
                ),
            ],
            'edges': [
                {'source': 'start', 'port': 0, 'target': key} for key in nodes
            ],
        }

    async def _archived(self, key: str) -> bool:
        records = await self.graph.execute(
            """
            MATCH (p:Prompt {{namespace: 'workflows', slug: {slug}}})
            RETURN p.archived_at AS at
            """,
            {'slug': self._ref(key).partition('/')[2]},
            ['at'],
        )
        return graph.parse_agtype(records[0]['at']) is not None

    async def test_model_missing_from_the_catalog_is_refused(self) -> None:
        await self.graph.execute(
            """
            MATCH (m:AIModel {{id: {id}}})
            DETACH DELETE m
            RETURN 1 AS ok
            """,
            {'id': self.plain},
            ['ok'],
        )
        response = await self._create(graph=self._graph(plain={}))
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('is not in the catalog', response.json()['detail'])

    async def test_save_checks(self) -> None:
        fields = [{'name': 'risk', 'type': 'string'}]
        for nodes, message in (
            (
                {'sum': {'prompt_ref': f'workflows/{self.org}.other.sum'}},
                'the prompt must be',
            ),
            ({'sum': {'prompt_version': 9}}, 'no version 9'),
            ({'gone': {}}, 'not found'),
            ({'plain': {'output_fields': fields}}, 'structured output'),
            ({'text': {}}, 'is a completion model; choose a chat model'),
        ):
            with self.subTest(message):
                response = await self._create(graph=self._graph(**nodes))
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn(message, response.json()['detail'])
        # A shorter timeout can retry with a new key while the first
        # model call still runs.
        short = self._graph(sum={})
        short['nodes'][1]['timeout_seconds'] = 189
        response = await self._create(graph=short)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('at least 190 seconds', response.json()['detail'])
        response = await self._create(
            graph=self._graph(sum={'output_fields': fields}, plain={})
        )
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.client.put(
            f'{self.base}/deploy-guard',
            json={
                'name': 'Deploy guard',
                'owner_team_slug': self.team,
                'graph': self._graph(plain={'output_fields': fields}),
            },
        )
        self.assertEqual(response.status_code, 422, response.text)

    async def _restrict(self, model: str, *teams: str) -> None:
        """Make ``model`` restricted to ``teams``."""
        await self.graph.execute(
            """
            MATCH (m:AIModel {{id: {model}}})
            SET m.access_scope = 'restricted'
            WITH m
            MATCH (t:Team) WHERE t.id IN {teams}
            CREATE (m)-[:ALLOWED_FOR]->(t)
            RETURN m.id AS id
            """,
            {'model': model, 'teams': list(teams)},
            ['id'],
        )

    async def test_restricted_model_needs_an_allowed_saver(self) -> None:
        response = await self._create()
        self.assertEqual(response.status_code, 201, response.text)
        await self._leave_team()
        # The owner team is allowed; the saver is not a member of it.
        await self._restrict(self.plain, self.team)
        body = {
            'name': 'Deploy guard',
            'owner_team_slug': self.team,
            'graph': self._graph(plain={}),
        }
        url = f'{self.base}/deploy-guard'
        response = await self.client.put(url, json=body)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'model_not_allowed'
        )
        self.user.is_admin = True
        response = await self.client.put(url, json=body)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_restricted_model_needs_an_allowed_owner_team(
        self,
    ) -> None:
        # The saver is allowed through team2; the owner team is not.
        await self._restrict(self.plain, self.team2)
        await self._join(self.team2)
        response = await self._create(graph=self._graph(plain={}))
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'model_not_allowed'
        )
        # An admin cannot pin it for that owner team either.
        self.user.is_admin = True
        response = await self._create(graph=self._graph(plain={}))
        self.assertEqual(response.status_code, 403, response.text)
        self.user.is_admin = False
        await self._restrict(self.plain, self.team)
        response = await self._create(graph=self._graph(plain={}))
        self.assertEqual(response.status_code, 201, response.text)

    async def test_create_with_llm_call_needs_workflow_write(self) -> None:
        # The editor pins the prompts with an update after the create.
        self.permissions.discard('workflow:write')
        response = await self._create(graph=self._graph(sum={}))
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('workflow:write', response.json()['detail'])
        response = await self._create(
            graph={'nodes': [_node('start', 'manual')], 'edges': []}
        )
        self.assertEqual(response.status_code, 201, response.text)

    async def test_unpinned_node_is_only_a_validation_issue(self) -> None:
        # The editor creates a new workflow before it writes the prompts.
        for params in ({}, {'prompt_ref': self._ref('sum')}):
            with self.subTest(params=params):
                response = await self._create(
                    slug=f'new-{len(params)}',
                    graph={
                        'nodes': [
                            _node('start', 'manual'),
                            _node('sum', 'llm_call', params),
                        ],
                        'edges': [
                            {'source': 'start', 'port': 0, 'target': 'sum'}
                        ],
                    },
                )
                self.assertEqual(response.status_code, 201, response.text)
                issues = response.json()['version']['validation']['issues']
                self.assertIn('sum', {i.get('node_id') for i in issues})

    async def test_removed_node_and_deleted_workflow_archive(self) -> None:
        response = await self._create(graph=self._graph(sum={}, plain={}))
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.client.put(
            f'{self.base}/deploy-guard',
            json={
                'name': 'Deploy guard',
                'owner_team_slug': self.team,
                'graph': self._graph(sum={}),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(await self._archived('plain'))
        self.assertFalse(await self._archived('sum'))
        # Not a node of the workflow: a save archives what an earlier
        # save left.
        self.assertTrue(await self._archived('ask'))
        # A save of a graph that uses an archived prompt restores it.
        response = await self.client.put(
            f'{self.base}/deploy-guard',
            json={
                'name': 'Deploy guard',
                'owner_team_slug': self.team,
                'graph': self._graph(sum={}, plain={}),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(await self._archived('plain'))
        response = await self.client.delete(f'{self.base}/deploy-guard')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertTrue(await self._archived('sum'))

    async def test_failed_archive_rolls_back_the_delete(self) -> None:
        response = await self._create(graph=self._graph(sum={}))
        self.assertEqual(response.status_code, 201, response.text)
        with (
            mock.patch.object(
                workflows_endpoints,
                '_archive_prompts',
                mock.AsyncMock(side_effect=RuntimeError('graph down')),
            ),
            self.assertRaises(RuntimeError),
        ):
            await self.client.delete(f'{self.base}/deploy-guard')
        response = await self.client.get(f'{self.base}/deploy-guard')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(await self._archived('sum'))

    async def test_failed_write_after_archive_keeps_the_prompts(
        self,
    ) -> None:
        """The archive commits only with the workflow write (#783)."""
        response = await self._create(graph=self._graph(sum={}, plain={}))
        self.assertEqual(response.status_code, 201, response.text)
        archive = workflows_endpoints._archive_prompts

        class ArchivedError(Exception):
            """Raised only after the archive completes."""

        async def archive_then_fail(*args: typing.Any) -> None:
            await archive(*args)
            raise ArchivedError

        body = {
            'name': 'Deploy guard',
            'owner_team_slug': self.team,
            'graph': self._graph(sum={}),
        }
        url = f'{self.base}/deploy-guard'
        with mock.patch.object(
            workflows_endpoints, '_archive_prompts', archive_then_fail
        ):
            with self.assertRaises(ArchivedError):
                await self.client.put(url, json=body)
            self.assertFalse(await self._archived('plain'))
            with self.assertRaises(ArchivedError):
                await self.client.delete(url)
            self.assertFalse(await self._archived('sum'))
        response = await self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['latest_version'], 1)


class RunWorkflowActivationTestCase(WorkflowTestCase):
    """Activation checks the target of each ``run_workflow`` step."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions.add('workflow:run')

    async def _target(
        self,
        name: str = 'Target',
        *,
        triggers: tuple[str, ...] = ('start',),
        team: str | None = None,
        who: str = 'owner_team',
        activate: bool = True,
    ) -> str:
        nodes = [
            _node(
                trigger,
                'manual',
                {'inputs': [{'name': 'count', 'type': 'number'}], 'who': who},
            )
            for trigger in triggers
        ]
        response = await self._create(
            name=name,
            owner_team_slug=team or self.team,
            graph={'nodes': nodes, 'edges': []},
        )
        self.assertEqual(response.status_code, 201, response.text)
        slug = str(response.json()['slug'])
        if activate:
            response = await self.client.post(f'{self.base}/{slug}/activate')
            self.assertEqual(response.status_code, 200, response.text)
        return slug

    async def _activate_parent(
        self, *, scheduled: bool = False, **params: typing.Any
    ) -> httpx.Response:
        """Save a parent whose ``go`` step has ``params`` and activate
        it, as a scheduled task of the user when ``scheduled``."""
        response = await self._create(
            name='Parent',
            graph={
                'nodes': [
                    _node('start', 'manual'),
                    _node(
                        'go',
                        'run_workflow',
                        {'inputs': {'count': '{{ trigger.n }}'}} | params,
                    ),
                ],
                'edges': [{'source': 'start', 'port': 0, 'target': 'go'}],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        if scheduled:
            await self._act_as_scheduler()
        return await self.client.post(f'{self.base}/parent/activate')

    def _assert_issue(self, response: httpx.Response, code: str) -> None:
        self.assertEqual(response.status_code, 422, response.text)
        detail = response.json()['detail']
        self.assertEqual(detail['error'], 'validation_failed')
        self.assertEqual(
            [(i['code'], i['node_id']) for i in detail['issues']],
            [(code, 'go')],
        )

    async def test_active_target_with_matching_inputs_activates(self) -> None:
        target = await self._target()
        response = await self._activate_parent(workflow=target)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_missing_target_is_refused(self) -> None:
        response = await self._activate_parent(workflow='no-such')
        self._assert_issue(response, 'workflow_not_found')

    async def test_draft_target_is_refused(self) -> None:
        target = await self._target(activate=False)
        response = await self._activate_parent(workflow=target)
        self._assert_issue(response, 'workflow_not_active')

    async def test_paused_target_is_refused(self) -> None:
        target = await self._target()
        response = await self.client.post(f'{self.base}/{target}/pause')
        self.assertEqual(response.status_code, 200, response.text)
        response = await self._activate_parent(workflow=target)
        self._assert_issue(response, 'workflow_not_active')

    async def test_target_without_a_manual_trigger_is_refused(self) -> None:
        self.permissions.add('webhook:update')
        response = await self._create(
            name='Hooked',
            graph={
                'nodes': [
                    _node('start', 'webhook', {'webhook_id': self.webhook})
                ],
                'edges': [],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        target = str(response.json()['slug'])
        response = await self.client.post(f'{self.base}/{target}/activate')
        self.assertEqual(response.status_code, 200, response.text)
        response = await self._activate_parent(workflow=target)
        self._assert_issue(response, 'no_manual_trigger')

    async def test_activator_without_workflow_run_is_refused(self) -> None:
        target = await self._target()
        self.permissions.discard('workflow:run')
        response = await self._activate_parent(workflow=target)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail'],
            {'error': 'missing_permissions', 'permissions': ['workflow:run']},
        )

    async def test_two_manual_triggers_need_a_name(self) -> None:
        target = await self._target(triggers=('one', 'two'))
        response = await self._activate_parent(workflow=target)
        self._assert_issue(response, 'no_manual_trigger')

    async def test_named_manual_trigger_must_exist(self) -> None:
        target = await self._target(triggers=('one', 'two'))
        response = await self._activate_parent(
            workflow=target, trigger='three'
        )
        self._assert_issue(response, 'no_manual_trigger')

    async def test_named_manual_trigger_activates(self) -> None:
        target = await self._target(triggers=('one', 'two'))
        response = await self._activate_parent(workflow=target, trigger='two')
        self.assertEqual(response.status_code, 200, response.text)

    async def test_workflow_cannot_start_itself(self) -> None:
        response = await self._activate_parent(workflow='parent')
        self._assert_issue(response, 'workflow_is_self')

    async def test_other_input_names_are_refused(self) -> None:
        target = await self._target()
        response = await self._activate_parent(
            workflow=target, inputs={'total': 1}
        )
        self._assert_issue(response, 'invalid_inputs')

    async def test_inputs_that_are_not_a_mapping_are_invalid(self) -> None:
        target = await self._target()
        response = await self._activate_parent(workflow=target, inputs=1)
        self._assert_issue(response, 'invalid_param')

    async def _other_team_target(self) -> str:
        """Return an active target of a team the caller is not in."""
        self.user.is_admin = True
        target = await self._target(team=self.team2)
        self.user.is_admin = False
        return target

    async def test_activator_outside_who_is_refused(self) -> None:
        target = await self._other_team_target()
        response = await self._activate_parent(workflow=target)
        self._assert_issue(response, 'forbidden')

    async def test_admin_activator_passes_who(self) -> None:
        target = await self._other_team_target()
        self.user.is_admin = True
        response = await self._activate_parent(workflow=target)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_scheduled_activator_passes_who(self) -> None:
        """``who`` applies to the accountable person, not to the
        scheduler (#1338)."""
        target = await self._target()
        response = await self._activate_parent(workflow=target, scheduled=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['activated_by'], self.email)

    async def test_scheduled_activator_outside_who_is_refused(self) -> None:
        target = await self._other_team_target()
        response = await self._activate_parent(workflow=target, scheduled=True)
        self._assert_issue(response, 'forbidden')

    async def test_scheduled_admin_activator_passes_who(self) -> None:
        """The admin flag is the accountable person's, as in the
        engine, not the scheduler's."""
        target = await self._other_team_target()
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}}) SET u.is_admin = true'
            ' RETURN 1 AS ok',
            {'email': self.email},
            ['ok'],
        )
        response = await self._activate_parent(workflow=target, scheduled=True)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_admin_caller_does_not_make_the_activator_admin(
        self,
    ) -> None:
        target = await self._other_team_target()
        self.user.is_admin = True
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            lambda: permissions.AuthContext(
                user=self.user,
                session_id='test-session',
                auth_method='jwt',
                permissions=set(self.permissions),
                accountable=self.member,
            )
        )
        response = await self._activate_parent(workflow=target)
        self._assert_issue(response, 'forbidden')


class HttpSecretActivationTestCase(WorkflowTestCase):
    """The activator of an HTTP request step with secrets must be able
    to grant them to the workflow."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions.add('secret_grant:write')

    async def _binding(self, *, grantable: bool, org: str = '') -> None:
        org = org or self.org
        await secret_support.add_http_binding(
            self.secret_store, org, 'secret://prod/github', grantable=grantable
        )
        if org != self.org:
            self.addAsyncCleanup(secret_support.delete_secrets, self.pool, org)

    async def _activate(
        self, *, team_member: bool = True, scheduled: bool = False
    ) -> httpx.Response:
        graph_ = {
            'nodes': [
                _node('start', 'manual'),
                _node(
                    'fetch',
                    'http',
                    {
                        'url': 'https://api.example.com/',
                        'secrets': {
                            'github': {
                                'reference': 'secret://prod/github#token',
                                'purpose': 'github_read',
                            }
                        },
                        'auth': 'github',
                    },
                ),
            ],
            'edges': [{'source': 'start', 'port': 0, 'target': 'fetch'}],
        }
        response = await self._create(name='Fetch', graph=graph_)
        self.assertEqual(response.status_code, 201, response.text)
        if not team_member:
            await self.graph.execute(
                """
                MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)
                DELETE m
                RETURN 1 AS ok
                """,
                {'email': self.email},
                ['ok'],
            )
        if scheduled:
            await self._act_as_scheduler()
        return await self.client.post(f'{self.base}/fetch/activate')

    def _assert_forbidden(self, response: httpx.Response) -> None:
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'secret_grant_forbidden'
        )

    async def test_binding_that_is_not_grantable(self) -> None:
        await self._binding(grantable=False)
        self._assert_forbidden(await self._activate())

    async def test_missing_binding(self) -> None:
        self._assert_forbidden(await self._activate())

    async def test_binding_of_another_org_does_not_count(self) -> None:
        await self._binding(grantable=True, org=self.foreign['org'])
        self._assert_forbidden(await self._activate())

    async def test_grantable_binding_and_owner_team_member(self) -> None:
        await self._binding(grantable=True)
        response = await self._activate()
        self.assertEqual(response.status_code, 200, response.text)

    async def test_grantable_binding_needs_owner_team(self) -> None:
        await self._binding(grantable=True)
        self._assert_forbidden(await self._activate(team_member=False))

    async def test_scheduled_owner_team_member(self) -> None:
        """The owner team check applies to the accountable person, not
        to the scheduler (#1338)."""
        await self._binding(grantable=True)
        response = await self._activate(scheduled=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['activated_by'], self.email)

    async def test_scheduled_needs_owner_team(self) -> None:
        await self._binding(grantable=True)
        self._assert_forbidden(
            await self._activate(team_member=False, scheduled=True)
        )

    async def test_binding_writer(self) -> None:
        await self._binding(grantable=False)
        self.permissions.add('secret_binding:write')
        response = await self._activate(team_member=False)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_needs_secret_grant_write(self) -> None:
        await self._binding(grantable=True)
        self.permissions.discard('secret_grant:write')
        self._assert_forbidden(await self._activate())
        self.permissions.add('secret_binding:write')
        self._assert_forbidden(
            await self.client.post(f'{self.base}/fetch/activate')
        )

    async def test_wildcard_is_not_a_permission(self) -> None:
        await self._binding(grantable=False)
        self.permissions -= {'secret_grant:write'}
        self.permissions |= {'*', 'secret_grant:*', 'secret_binding:*'}
        self._assert_forbidden(await self._activate())

    async def test_admin(self) -> None:
        self.permissions.clear()
        self.user.is_admin = True
        response = await self._activate(team_member=False)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_owner_change_during_the_check_is_a_conflict(self) -> None:
        await self._binding(grantable=True)

        async def owner_changes(*_: typing.Any) -> bool:
            async with self.pool.connection() as conn:
                await conn.execute(
                    "UPDATE workflows.workflows SET owner_team_id = 'other'"
                    " WHERE organization_id = %s AND slug = 'fetch'",
                    (self.org,),
                )
            return True

        with mock.patch.object(
            workflows_endpoints.secrets_api,
            'may_grant_to_workflow',
            owner_changes,
        ):
            response = await self._activate()
        self.assertEqual(response.status_code, 409, response.text)
        workflow = await self.store.get(self.org, 'fetch')
        assert workflow is not None
        self.assertEqual(workflow['status'], 'draft')

    async def test_recreated_during_the_check_is_a_conflict(self) -> None:
        await self._binding(grantable=True)

        async def recreated(*_: typing.Any) -> bool:
            checked = await self.store.get(self.org, 'fetch')
            assert checked is not None
            await self.store.delete(self.org, 'fetch')
            await self.store.create(
                self.org,
                'fetch',
                workflows.Definition(
                    name=checked['name'],
                    description=checked['description'],
                    owner_team_id=checked['owner_team_id'],
                    graph=checked['graph'],
                    settings=checked['settings'],
                    validation=checked['validation'],
                    author=self.email,
                ),
            )
            return True

        with mock.patch.object(
            workflows_endpoints.secrets_api,
            'may_grant_to_workflow',
            recreated,
        ):
            response = await self._activate()
        self.assertEqual(response.status_code, 409, response.text)
        workflow = await self.store.get(self.org, 'fetch')
        assert workflow is not None
        self.assertEqual(workflow['status'], 'draft')

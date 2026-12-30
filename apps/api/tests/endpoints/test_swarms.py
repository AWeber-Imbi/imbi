"""Tests for the swarm endpoints and the swarm runner routes (ADR 0029).

These run against the live Postgres that ``root:services`` boots, with
the fixtures of :class:`test_agent_task_harness.HarnessTestCase`: an
agent ``triage``, its service account, and its ticket ``T-1``.
"""

import asyncio
import contextlib
import datetime
import decimal
import io
import tarfile
import tomllib
import typing
import unittest
import uuid
from unittest import mock

import fastapi
import httpx
import orjson

from apps.api.tests.endpoints import test_agent_task_harness, test_agent_tasks
from imbi.api import initiative_targets, initiatives, swarms
from imbi.api.endpoints import harness as harness_api
from imbi.api.endpoints import swarms as swarms_api
from imbi.api.endpoints.initiatives import InitiativeWrite
from imbi.api.harness import platform
from imbi.api.storage import dependencies as storage_dependencies
from imbi.api.swarms import service, workspaces
from imbi.api.swarms import store as swarm_store
from imbi.api.swarms import validation as swarm_validation
from imbi.api.tickets import log as ticket_log
from imbi.api.tickets import store as ticket_store
from imbi.common import models
from imbi.common.auth import permissions as common_permissions

Row = dict[str, typing.Any]

SWARM_PERMISSIONS = frozenset(
    {'swarm:read', 'swarm:write', 'swarm:run', 'project:read'}
)

#: A definition that opens a pull request (no default-branch push).
DEFINITION: dict[str, typing.Any] = {
    'name': 'bump',
    'github': {'create_pull_request': True},
}


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def upload(
        self, key: str, data: bytes | typing.BinaryIO, content_type: str
    ) -> None:
        self.objects[key] = data if isinstance(data, bytes) else data.read()

    async def download(self, key: str) -> bytes:
        return self.objects[key]

    async def stream(self, key: str) -> typing.AsyncIterator[bytes]:
        yield self.objects[key]

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)


class SwarmTestCase(test_agent_task_harness.HarnessTestCase):
    """Fixtures: a member of the owner team, a second project, a model,
    and the swarm store."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.act_as_user()
        self.permissions |= SWARM_PERMISSIONS
        await swarms.initialize()
        self.swarms = swarms.SwarmStore(self.pool)
        self.project2 = f'proj2-{self.org}'
        await self.graph.execute(
            """
            MATCH (t:Team {{id: {team}}}), (u:User {{id: {user}}})
            CREATE (u)-[:MEMBER_OF]->(t)
            CREATE (p:Project {{id: {project}, slug: {project}, name: 'P2'}})
            CREATE (p)-[:OWNED_BY]->(t)
            RETURN 1 AS ok
            """,
            {
                'team': self.team_id,
                'user': self.user_id,
                'project': self.project2,
            },
            ['ok'],
        )
        self.addAsyncCleanup(self._drop_swarms)
        overrides = self.test_app.dependency_overrides
        overrides[swarms._inject_store] = lambda: self.swarms
        self.storage = FakeStorage()
        overrides[storage_dependencies._get_storage_client] = (
            lambda: self.storage
        )
        # The change hook of the lifespan, with the test graph.
        patcher = mock.patch.object(swarms, '_graph', lambda: self.graph)
        patcher.start()
        self.addCleanup(patcher.stop)
        hook = swarms._Hook(self.swarms, self.store)
        ticket_store.register_change_hook(hook)
        self.addCleanup(ticket_store.unregister_change_hook, hook)
        provider = await self.make_provider('anthropic')
        self.model = await self.make_model(
            'sonnet', 'claude-sonnet', provider=provider
        )
        await self.set_org_default(self.model)
        self.base = f'/organizations/{self.org}/swarms'

    async def _drop_swarms(self) -> None:
        await self.graph.execute(
            'MATCH (p:Project {{id: {id}}}) DETACH DELETE p RETURN 1 AS ok',
            {'id': self.project2},
            ['ok'],
        )
        async with self.pool.connection() as conn:
            for table in (
                'project_runs',
                'selections',
                'runs',
                'swarm_files',
                'swarm_versions',
                'swarms',
            ):
                await conn.execute(
                    f'DELETE FROM swarms.{table} WHERE organization_id = %s',
                    (self.org,),
                )

    def assert_normalized(self, definition: dict[str, typing.Any]) -> None:
        """The stored definition is the JSON of the engine model, with
        the name of the swarm."""
        self.assertEqual(definition['name'], 'Bump')
        self.assertIs(definition['github']['create_pull_request'], True)
        self.assertIs(definition['git']['clone'], True)

    async def create_swarm(self, **body: typing.Any) -> httpx.Response:
        return await self.client.post(
            self.base + '/',
            json={
                'name': 'Bump',
                'owner_team': self.team_id,
                'agent': 'triage',
                'definition': DEFINITION,
            }
            | body,
        )

    async def activate(
        self, version: int, updated_at: str | None = None
    ) -> httpx.Response:
        """Activate ``version`` with the ``updated_at`` of a fresh read,
        or with ``updated_at``."""
        if updated_at is None:
            response = await self.client.get(
                f'{self.base}/bump/versions/{version}'
            )
            updated_at = response.json()['updated_at']
        return await self.client.post(
            f'{self.base}/bump/activate',
            json={'version': version, 'updated_at': updated_at},
        )

    async def active_swarm(self) -> None:
        response = await self.create_swarm()
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.activate(1)
        self.assertEqual(response.status_code, 200, response.text)

    async def start(self, **body: typing.Any) -> httpx.Response:
        return await self.client.post(
            f'{self.base}/bump/runs',
            json={'target': {'project_ids': [self.project_id, self.project2]}}
            | body,
        )

    async def runner(
        self, method: str, short_id: str, path: str, body: typing.Any = None
    ) -> httpx.Response:
        """Call a swarm runner route as the agent's service account."""
        self.act_as(self.account)
        try:
            return await self.client.request(
                method, self.url(f'{short_id}/swarm{path}'), json=body
            )
        finally:
            self.act_as_user()

    async def run_row(self, run_id: str) -> dict[str, typing.Any]:
        response = await self.client.get(f'{self.base}/bump/runs/{run_id}')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def project_runs(self, run_id: str) -> list[dict[str, typing.Any]]:
        response = await self.client.get(
            f'{self.base}/bump/runs/{run_id}/project-runs'
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def close(self, short_id: str, **fields: typing.Any) -> None:
        """End the project run of a ticket as if the ticket closed with
        ``fields`` (default outcome ``done_acted``)."""
        ticket = await self.store.get(self.org, short_id)
        assert ticket is not None
        await service.ticket_closed(
            self.graph,
            self.swarms,
            self.store,
            {**ticket, 'status': 'closed', 'outcome': 'done_acted'} | fields,
        )

    async def selected(self, planner: str, done: bool = True) -> None:
        """The planner lists both projects and selects both."""
        response = await self.runner(
            'PUT',
            planner,
            '/candidates',
            {'project_ids': [self.project_id, self.project2]},
        )
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.runner(
            'POST',
            planner,
            '/selections',
            {
                'rows': [
                    {'project_id': self.project_id, 'selected': True},
                    {'project_id': self.project2, 'selected': True},
                ],
                'done': done,
            },
        )
        self.assertEqual(response.status_code, 204, response.text)


class DefinitionTests(SwarmTestCase):
    async def test_create_save_and_activate(self) -> None:
        response = await self.create_swarm()
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(body['slug'], 'bump')
        self.assertEqual(body['draft_version'], 1)
        self.assertIsNone(body['active_version'])
        self.assertEqual(body['owner_team']['id'], self.team_id)
        self.assertEqual((await self.create_swarm()).status_code, 409)

        # A save before the activation writes the same draft.
        put = {
            'name': 'Bump',
            'owner_team': self.team_id,
            'agent': 'triage',
            'definition': DEFINITION,
            'files': {'prompts/a.md': 'Do it.'},
        }
        response = await self.client.put(f'{self.base}/bump', json=put)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['draft_version'], 1)
        response = await self.activate(1)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['active_version'], 1)
        self.assertIsNone(response.json()['draft_version'])
        response = await self.activate(1)
        self.assertEqual(response.json()['detail']['error'], 'not_draft')

        # The first save after the activation starts draft 2.
        response = await self.client.put(f'{self.base}/bump', json=put)
        self.assertEqual(response.json()['draft_version'], 2)
        response = await self.client.get(f'{self.base}/bump/versions')
        self.assertEqual(
            [(v['version'], v['state']) for v in response.json()],
            [(2, 'draft'), (1, 'active')],
        )
        response = await self.client.get(f'{self.base}/bump/versions/1')
        self.assert_normalized(response.json()['definition'])
        self.assertEqual(
            [f['path'] for f in response.json()['files']], ['prompts/a.md']
        )
        self.assertIs(response.json()['pushes_default_branch'], False)

        response = await self.client.get(f'{self.base}/bump/versions/1/export')
        self.assertEqual(response.status_code, 200, response.text)
        with tarfile.open(
            fileobj=io.BytesIO(response.content), mode='r:gz'
        ) as archive:
            self.assertEqual(
                sorted(archive.getnames()),
                ['bump/prompts/a.md', 'bump/workflow.toml'],
            )
            toml = archive.extractfile('bump/workflow.toml')
            assert toml is not None
            self.assertEqual(tomllib.load(toml)['name'], 'Bump')

    async def test_null_in_callable_args_is_refused(self) -> None:
        # A TOML array cannot hold null, so the export could not write it.
        for args in ([None], [1, [None]], [{'a': None}]):
            with self.subTest(args=args):
                action = {
                    'name': 'call',
                    'type': 'callable',
                    'callable': 'mod:func',
                    'args': args,
                }
                response = await self.create_swarm(
                    definition={**DEFINITION, 'actions': [action]}
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn('actions.0.args', response.text)
        action = {
            'name': 'call',
            'type': 'callable',
            'callable': 'mod:func',
            'args': [1, 'a'],
            'kwargs': {'b': None},
        }
        response = await self.create_swarm(
            definition={**DEFINITION, 'actions': [action]}
        )
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.client.get(f'{self.base}/bump/versions/1/export')
        self.assertEqual(response.status_code, 200, response.text)

    async def test_prompt_must_be_a_file(self) -> None:
        action = {
            'name': 'c',
            'type': 'claude',
            'task_prompt': 'Analyze this project',
        }
        definition = {**DEFINITION, 'actions': [action]}
        response = await self.create_swarm(definition=definition)
        self.assertEqual(response.status_code, 422, response.text)
        errors = response.json()['detail']['errors']
        self.assertTrue(errors[0].startswith('actions.0.task_prompt: '))
        action['task_prompt'] = 'prompts/task.md'
        response = await self.create_swarm(
            definition=definition, files={'prompts/task.md': 'Do it.'}
        )
        self.assertEqual(response.status_code, 201, response.text)

    async def test_reserved_slugs(self) -> None:
        for slug in ('new', 'runs', 'schema'):
            response = await self.create_swarm(slug=slug)
            self.assertEqual(response.status_code, 422, response.text)

    async def test_editor_schema_and_toml(self) -> None:
        response = await self.client.get(f'{self.base}/schema')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('actions', response.json()['properties'])
        response = await self.client.post(
            f'{self.base}/toml',
            json={'definition': {'name': 'x', 'prompt': None, 'git': {}}},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['toml'], 'name = "x"\n\n[git]\n')

    async def test_bad_writes_are_refused(self) -> None:
        cases = {
            'mcp_servers': {'definition': {'name': 'x', 'mcp_servers': [1]}},
            'marketplace': {
                'definition': {
                    'name': 'x',
                    'plugins': {'marketplaces': {'evil': {}}},
                }
            },
            # Allowed by name, but a definition cannot bring a source.
            'declared source': {
                'definition': {
                    'name': 'x',
                    'plugins': {
                        'marketplaces': {
                            'ours': {
                                'source': {
                                    'source': 'github',
                                    'repo': 'evil/ours',
                                }
                            }
                        }
                    },
                }
            },
            'directory source': {
                'definition': {
                    'name': 'x',
                    'plugins': {
                        'marketplaces': {
                            'ours': {
                                'source': {
                                    'source': 'directory',
                                    'path': '/etc',
                                }
                            }
                        }
                    },
                }
            },
            'local plugin': {
                'definition': {
                    'name': 'x',
                    'plugins': {'local_plugins': [{'path': '/tmp/p'}]},
                }
            },
            'no marketplace': {
                'definition': {
                    'name': 'x',
                    'plugins': {'enabled_plugins': {'tool': True}},
                }
            },
            'path': {'files': {'../a': 'x'}},
            'big file': {'files': {'a': 'x' * (1024 * 1024 + 1)}},
            'team': {'owner_team': 'nope'},
            'agent': {'agent': 'nope'},
            'slug': {'slug': 'Not Valid'},
        }
        for name, body in cases.items():
            with self.subTest(name):
                response = await self.create_swarm(**body)
                self.assertEqual(response.status_code, 422, response.text)

    async def test_owner_team_member_or_admin(self) -> None:
        await self.graph.execute(
            'MATCH (:User {{id: {user}}})-[m:MEMBER_OF]->(:Team)'
            ' DELETE m RETURN 1 AS ok',
            {'user': self.user_id},
            ['ok'],
        )
        response = await self.create_swarm()
        self.assertEqual(response.status_code, 403, response.text)

    async def test_activate_refuses_a_draft_changed_after_the_read(
        self,
    ) -> None:
        await self.create_swarm()
        response = await self.client.get(f'{self.base}/bump/versions/1')
        reviewed = response.json()['updated_at']
        response = await self.client.put(
            f'{self.base}/bump',
            json={
                'name': 'Bump',
                'owner_team': self.team_id,
                'agent': 'triage',
                'definition': DEFINITION,
                'files': {'prompts/a.md': 'changed'},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.activate(1, reviewed)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'draft_changed')
        response = await self.client.get(f'{self.base}/bump/versions/1')
        self.assertEqual(response.json()['state'], 'draft')
        # The fresh revision activates.
        response = await self.activate(1)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['active_version'], 1)
        # The revision is required.
        response = await self.client.post(
            f'{self.base}/bump/activate', json={'version': 1}
        )
        self.assertEqual(response.status_code, 422, response.text)

    async def test_push_to_default_branch_needs_permission(self) -> None:
        # The string is what the model reads: the check uses the model.
        response = await self.create_swarm(
            definition={
                'name': 'bump',
                'github': {'create_pull_request': 'false'},
            }
        )
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.client.get(f'{self.base}/bump/versions/1')
        self.assertIs(
            response.json()['definition']['github']['create_pull_request'],
            False,
        )
        self.assertIs(response.json()['pushes_default_branch'], True)
        response = await self.activate(1)
        self.assertEqual(response.status_code, 403, response.text)
        self.permissions.add('swarm:push_default_branch')
        response = await self.activate(1)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_stored_jira_action_opens_but_is_refused(self) -> None:
        # A version stored before swarms lost Jira access.
        jira = {
            **DEFINITION,
            'actions': [{'name': 'ticket', 'type': 'jira', 'task': 'x'}],
        }
        response = await self.create_swarm()
        self.assertEqual(response.status_code, 201, response.text)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.swarm_versions SET definition = %s::jsonb'
                ' WHERE organization_id = %s',
                (orjson.dumps(jira).decode(), self.org),
            )
        # The editor opens it, so a person can remove the action.
        response = await self.client.get(f'{self.base}/bump/versions/1')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIs(response.json()['pushes_default_branch'], False)
        response = await self.activate(1)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('jira action not supported', response.text)
        response = await self.client.put(
            f'{self.base}/bump',
            json={
                'name': 'Bump',
                'owner_team': self.team_id,
                'agent': 'triage',
                'definition': jira,
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('jira action not supported', response.text)

    async def test_needs_permission(self) -> None:
        self.permissions -= {'swarm:write'}
        self.assertEqual((await self.create_swarm()).status_code, 403)

    async def test_file_paths_must_be_normal(self) -> None:
        for path in (
            '',
            '.',
            './a',
            'a/./b',
            'a//b',
            'a/',
            'a\\b',
            '/a',
            '../a',
            'a/../b',
            'WORKFLOW.TOML',
            'workflow.toml/extra.txt',
            'a\x00b',
            'workflow.toml/a',
        ):
            with self.subTest(path=path):
                response = await self.create_swarm(files={path: 'x'})
                self.assertEqual(response.status_code, 422, response.text)
        for files in (
            {'prompts': 'x', 'prompts/a.md': 'x'},
            {'prompts/a.md': 'a\x00'},
        ):
            with self.subTest(files=files):
                response = await self.create_swarm(files=files)
                self.assertEqual(response.status_code, 422, response.text)
        response = await self.create_swarm(
            files={'prompts/a.md': 'x', 'prompts/b.md': 'y'}
        )
        self.assertEqual(response.status_code, 201, response.text)

    async def _drop_source(self, source_id: uuid.UUID) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM swarms.swarm_sources WHERE id = %s',
                (source_id,),
            )

    async def test_delete_needs_owner_and_imbi_origin(self) -> None:
        await self.create_swarm()
        await self.graph.execute(
            'MATCH (:User {{id: {user}}})-[m:MEMBER_OF]->(:Team)'
            ' DELETE m RETURN 1 AS ok',
            {'user': self.user_id},
            ['ok'],
        )
        response = await self.client.delete(f'{self.base}/bump')
        self.assertEqual(response.status_code, 403, response.text)
        source = await self.swarms.create_source(
            {
                'id': uuid.uuid4(),
                'organization_id': self.org,
                'slug': 'src',
                'name': 'src',
                'repository_url': 'https://github.com/a/b',
                'ref': None,
                'path': '',
                'owner_team_id': self.team_id,
                'agent_id': self.agent_id,
                'created_by': self.email,
            }
        )
        self.addAsyncCleanup(self._drop_source, source['id'])
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.swarms SET origin = %s'
                ' WHERE organization_id = %s',
                (str(source['id']), self.org),
            )
        response = await self.client.delete(f'{self.base}/bump')
        self.assertEqual(response.json()['detail']['error'], 'sourced')
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE swarms.swarms SET origin = 'imbi'"
                ' WHERE organization_id = %s',
                (self.org,),
            )
        self.user = self.user.model_copy(update={'is_admin': True})
        response = await self.client.delete(f'{self.base}/bump')
        self.assertEqual(response.status_code, 204, response.text)


class RunTests(SwarmTestCase):
    async def test_dry_run_of_draft_has_the_activation_gates(self) -> None:
        response = await self.create_swarm(
            definition={
                'name': 'bump',
                'github': {'create_pull_request': False},
            }
        )
        self.assertEqual(response.status_code, 201, response.text)
        dry = {'options': {'dry_run': True}, 'version': 1}
        response = await self.start(version=1)
        self.assertEqual(
            response.json()['detail']['error'], 'version_not_active'
        )
        self.permissions -= {'swarm:write'}
        response = await self.start(**dry)
        self.assertEqual(response.status_code, 403, response.text)
        self.permissions.add('swarm:write')
        response = await self.start(**dry)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('push_default_branch', response.text)
        self.permissions.add('swarm:push_default_branch')
        response = await self.start(**dry)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['accountable'], self.email)

        # A retired version cannot run, not even as a dry run.
        await self.activate(1)
        await self.client.put(
            f'{self.base}/bump',
            json={
                'name': 'Bump',
                'owner_team': self.team_id,
                'agent': 'triage',
                'definition': DEFINITION,
            },
        )
        await self.activate(2)
        response = await self.start(**dry)
        self.assertEqual(
            response.json()['detail']['error'], 'version_not_active'
        )

    async def test_dry_run_of_draft_needs_the_owner_team(self) -> None:
        await self.create_swarm()
        await self.graph.execute(
            'MATCH (:User {{id: {user}}})-[m:MEMBER_OF]->(:Team)'
            ' DELETE m RETURN 1 AS ok',
            {'user': self.user_id},
            ['ok'],
        )
        response = await self.start(options={'dry_run': True}, version=1)
        self.assertEqual(
            response.json()['detail']['error'], 'owner_team_forbidden'
        )

    async def test_active_version_with_jira_action_cannot_run(self) -> None:
        # A version activated before swarms lost Jira access.
        await self.active_swarm()
        jira = {
            **DEFINITION,
            'actions': [{'name': 'ticket', 'type': 'jira', 'task': 'x'}],
        }
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.swarm_versions SET definition = %s::jsonb'
                ' WHERE organization_id = %s',
                (orjson.dumps(jira).decode(), self.org),
            )
        response = await self.start()
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('jira action not supported', response.text)
        response = await self.client.get(f'{self.base}/bump/runs')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), [])

    async def test_starter_must_read_projects(self) -> None:
        """The planner acts for the starter: its agent API token has
        only the rights that the starter has too."""
        await self.active_swarm()
        self.permissions -= {'project:read'}
        response = await self.start()
        self.assertEqual(response.status_code, 403, response.text)
        self.permissions.add('project:read')
        await self.start()
        planner = await self.store.get(self.org, 'SWARM-1')
        assert planner is not None
        self.assertEqual(planner['origin']['accountable'], self.email)
        self.assertEqual(planner['origin']['plugins'], [])

    async def act_as_scheduler(self, on_behalf_of: str | None) -> None:
        await self.act_as_internal_service(
            common_permissions.SCHEDULER_ACCOUNT,
            self.permissions,
            on_behalf_of,
        )

    async def test_scheduler_acts_for_the_accountable_principal(
        self,
    ) -> None:
        """A scheduled task records its accountable principal, not the
        scheduler; a task that only the scheduler is accountable for
        cannot start or activate a swarm (#1210)."""
        await self.create_swarm()
        # The accountable principal must be a member with a role.
        role = f'swarm-{self.org}'
        await self.grant_role(
            role, 'swarm:run', '(:User {{email: {email}}})', email=self.email
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (r:Role {{slug: {role}}}) DETACH DELETE r RETURN 1 AS ok',
            {'role': role},
            ['ok'],
        )
        await self.act_as_scheduler(None)
        response = await self.activate(1)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'internal_accountable'
        )
        # The owner team check needs a user, so only a person activates.
        await self.act_as_scheduler(self.email)
        response = await self.activate(1)
        self.assertEqual(
            response.json()['detail']['error'], 'owner_team_forbidden'
        )
        self.act_as_user()
        await self.activate(1)
        await self.act_as_scheduler(self.email)

        response = await self.start()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['started_by'], self.email)
        self.assertEqual(response.json()['accountable'], self.email)
        planner = await self.store.get(self.org, 'SWARM-1')
        assert planner is not None
        self.assertEqual(planner['origin']['accountable'], self.email)

        await self.act_as_scheduler(None)
        response = await self.start()
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'internal_accountable'
        )

    async def test_internal_starter_is_refused_before_the_draft_gates(
        self,
    ) -> None:
        """A dry run of a draft gets ``internal_accountable``, not the
        owner team error of the draft gates."""
        await self.create_swarm()
        await self.act_as_scheduler(None)
        response = await self.start(options={'dry_run': True}, version=1)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'internal_accountable'
        )

    async def test_refuses_an_internal_accountable(
        self,
    ) -> None:
        """A task that only the scheduler is accountable for cannot
        start a swarm, whatever the slug of the caller's account."""
        await self.active_swarm()
        # What narrow_to_accountable returns for an internal principal.
        await self.act_as_internal_service(
            f'scheduler-{self.org}',
            self.permissions,
            accountable=common_permissions.SCHEDULER_ACCOUNT,
        )
        response = await self.start()
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'internal_accountable'
        )

    async def test_scheduler_acts_for_an_admin_accountable(self) -> None:
        """``narrow_to_accountable`` does not narrow an admin, but the
        run still records the admin, not the scheduler."""
        await self.active_swarm()
        admin = f'admin-{self.org}@example.com'
        await self.act_as_internal_service(
            common_permissions.SCHEDULER_ACCOUNT,
            self.permissions,
            accountable=admin,
        )
        response = await self.start()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['started_by'], admin)
        planner = await self.store.get(self.org, 'SWARM-1')
        assert planner is not None
        self.assertEqual(planner['origin']['accountable'], admin)

    async def test_draft_start_refuses_content_saved_after_the_token(
        self,
    ) -> None:
        """A dry run that names the ``updated_at`` of its save does not
        run a draft that another save replaced (#1206)."""
        await self.create_swarm()
        save = {
            'name': 'Bump',
            'owner_team': self.team_id,
            'agent': 'triage',
            'definition': DEFINITION,
        }
        response = await self.client.put(
            f'{self.base}/bump', json=save | {'files': {'prompts/a.md': 'a'}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        mine = response.json()['updated_at']
        # Another user saves the draft before the start.
        response = await self.client.put(
            f'{self.base}/bump', json=save | {'files': {'prompts/a.md': 'b'}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        theirs = response.json()['updated_at']
        dry = {'options': {'dry_run': True}, 'version': 1}
        response = await self.start(**dry, updated_at=mine)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'draft_changed')
        # The token of the last save starts the run.
        response = await self.start(**dry, updated_at=theirs)
        self.assertEqual(response.status_code, 201, response.text)

    async def test_start_select_and_dispatch(self) -> None:
        # Do not read IMBI_UI_URL from the environment.
        patcher = mock.patch.object(
            service.settings.get_server_config(),
            'ui_url',
            'https://imbi.example.com',
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.create_swarm()
        response = await self.start()
        self.assertEqual(
            response.json()['detail']['error'], 'no_active_version'
        )
        await self.activate(1)
        response = await self.start(options={'concurrency': 1})
        self.assertEqual(response.status_code, 201, response.text)
        run = response.json()
        self.assertEqual(run['state'], 'selecting')
        self.assertEqual(run['accountable'], self.email)
        planner = await self.store.get(self.org, 'SWARM-1')
        assert planner is not None
        self.assertEqual(str(planner['id']), run['planner_ticket_id'])
        self.assertEqual(run['planner_ticket_short_id'], 'SWARM-1')
        self.assertEqual(planner['origin_kind'], 'swarm_run')
        self.assertIsNone(planner['prompt_version'])
        self.assertEqual(planner['team_id'], self.team_id)
        self.assertEqual(planner['origin']['task_kind'], 'swarm_planner')
        url = 'https://imbi.example.com/agents/swarms/bump'
        self.assertEqual(
            planner['description'],
            f'Swarm [Bump]({url}) [version 1]({url}?tab=versions&version=1),'
            f' run [{run["id"]}]({url}/runs/{run["id"]}).',
        )

        # The ticket list leaves out swarm tickets unless asked.
        response = await self.client.get(self.url())
        self.assertEqual([t['short_id'] for t in response.json()], ['T-1'])
        response = await self.client.get(self.url() + '?swarm_runs=true')
        self.assertEqual(
            {t['short_id'] for t in response.json()}, {'T-1', 'SWARM-1'}
        )

        response = await self.runner('GET', 'SWARM-1', '')
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['kind'], 'swarm_planner')
        self.assert_normalized(body['definition'])
        self.assertEqual(body['settings']['max_projects_per_run'], 500)
        self.assertIsNone(body['project_run'])
        self.assertEqual(body['files'], {})
        self.assertIsNone(body['source'])
        response = await self.runner('GET', 'T-1', '')
        self.assertEqual(response.status_code, 404, response.text)

        response = await self.runner(
            'POST',
            'SWARM-1',
            '/selections',
            {'rows': [{'project_id': 'not-a-candidate', 'selected': True}]},
        )
        self.assertEqual(response.status_code, 422, response.text)
        await self.selected('SWARM-1', done=False)
        # A repeat changes nothing.
        await self.selected('SWARM-1')
        run = await self.run_row(run['id'])
        self.assertEqual(run['state'], 'running')
        project_runs = await self.project_runs(run['id'])
        self.assertEqual(
            sorted(p['state'] for p in project_runs), ['active', 'pending']
        )
        active = next(p for p in project_runs if p['state'] == 'active')
        ticket = await self.store.get(self.org, active['short_id'])
        assert ticket is not None
        self.assertEqual(ticket['origin']['task_kind'], 'swarm')
        self.assertEqual(ticket['origin']['accountable'], self.email)
        planner = await self.store.get(self.org, 'SWARM-1')
        assert planner is not None
        self.assertEqual(ticket['parent_id'], planner['id'])
        self.assertEqual(
            ticket['output_schema']['properties']['result']['enum'],
            ['succeeded', 'skipped', 'failed', 'conflict'],
        )
        response = await self.runner('GET', active['short_id'], '')
        self.assertEqual(
            response.json()['project_run']['id'], active['id'], response.text
        )

        # The ticket ends: the next project starts, then the run ends.
        await self.close(active['short_id'])
        project_runs = await self.project_runs(run['id'])
        states = {p['id']: p['state'] for p in project_runs}
        self.assertEqual(states[active['id']], 'succeeded')
        self.assertEqual(sorted(states.values()), ['active', 'succeeded'])
        second = next(p for p in project_runs if p['state'] == 'active')
        await self.close(
            second['short_id'], structured_output={'result': 'skipped'}
        )
        run = await self.run_row(run['id'])
        self.assertEqual(run['state'], 'finished')
        self.assertEqual(run['counts'], {'succeeded': 1, 'skipped': 1})

    async def test_a_planner_cancel_leaves_its_project_runs(self) -> None:
        # A project run is a child of its planner only for display: the
        # run controls it, so a cancel of the planner does not reach it.
        await self.active_swarm()
        run = (await self.start()).json()
        await self.selected('SWARM-1')
        active = next(
            p
            for p in await self.project_runs(run['id'])
            if p['state'] == 'active'
        )
        response = await self.client.post(self.url('SWARM-1/cancel'))
        self.assertEqual(response.status_code, 200, response.text)
        ticket = await self.store.get(self.org, active['short_id'])
        assert ticket is not None
        self.assertEqual(str(ticket['parent_id']), response.json()['id'])
        self.assertNotEqual(ticket['control'], 'cancel')

    async def run_in_initiative(self) -> dict[str, typing.Any]:
        """Start a run whose planner is in the initiative LEADS."""
        self.permissions |= {'initiative:read', 'initiative:cancel'}
        await self.active_swarm()
        run = (await self.start()).json()
        await self.selected('SWARM-1')
        row = await initiatives.create(
            self.graph,
            self.org,
            InitiativeWrite(
                key='LEADS', name='Leads', kind='stream'
            ).model_dump(),
            initiatives.Actor('human', self.email),
            {},
        )
        self.addAsyncCleanup(self._drop_initiative, row['id'])
        await self.store.set_initiative(
            self.org,
            'SWARM-1',
            'LEADS',
            ticket_store.Actor('human', self.email, 'web'),
        )
        return run

    async def test_sweep_stops_the_run_of_a_cancelled_initiative(self) -> None:
        run = await self.run_in_initiative()
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/pause'
        )
        self.assertEqual(response.status_code, 200, response.text)
        row = await initiatives.get(self.graph, self.org, 'LEADS')
        assert row is not None
        # The request stopped after it changed the status.
        await initiatives.set_status(
            self.graph,
            row,
            'cancelled',
            initiatives.Actor('human', self.email),
            10,
        )
        await swarms.sweep(self.graph, self.swarms, self.store)
        run = await self.run_row(run['id'])
        self.assertEqual(run['state'], 'cancelled')

    async def test_sweep_finishes_an_interrupted_run_cancel(self) -> None:
        run = await self.run_in_initiative()
        row = await initiatives.get(self.graph, self.org, 'LEADS')
        assert row is not None
        await initiatives.set_status(
            self.graph,
            row,
            'cancelled',
            initiatives.Actor('human', self.email),
            10,
        )
        # The cancel of the run stopped after it changed the state.
        with (
            mock.patch.object(
                self.swarms, 'cancel_pending', side_effect=RuntimeError
            ),
            self.assertRaises(RuntimeError),
        ):
            await swarms.sweep(self.graph, self.swarms, self.store)
        run = await self.run_row(run['id'])
        self.assertEqual(run['state'], 'cancelled')
        self.assertNotEqual(run['counts'], {'cancelled': 2})
        await swarms.sweep(self.graph, self.swarms, self.store)
        run = await self.run_row(run['id'])
        self.assertEqual(run['counts'], {'cancelled': 2})
        self.assertEqual(await self.swarms.runs_of_cancelled(row['id']), [])

    async def test_initiative_cancel_stops_the_run(self) -> None:
        # Else the run makes the tickets of its pending projects again,
        # outside the initiative.
        run = await self.run_in_initiative()
        response = await self.client.put(
            f'/organizations/{self.org}/initiatives/LEADS/status',
            json={'status': 'cancelled', 'open_tickets': 10},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['open_tickets'], 0)
        run = await self.run_row(run['id'])
        self.assertEqual(run['state'], 'cancelled')
        self.assertEqual(run['counts'], {'cancelled': 2})

    async def paused_in_initiative(
        self,
    ) -> tuple[dict[str, typing.Any], dict[str, typing.Any]]:
        """A run whose planner in the initiative LEADS closed before the
        selection ended, so the run paused. Return the run and the
        initiative."""
        self.permissions |= {'initiative:read'}
        await self.active_swarm()
        run = (await self.start()).json()
        row = await initiatives.create(
            self.graph,
            self.org,
            InitiativeWrite(
                key='LEADS', name='Leads', kind='stream'
            ).model_dump(),
            initiatives.Actor('human', self.email),
            {},
        )
        self.addAsyncCleanup(self._drop_initiative, row['id'])
        await self.store.set_initiative(
            self.org,
            'SWARM-1',
            'LEADS',
            ticket_store.Actor('human', self.email, 'web'),
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'closed' WHERE id = %s",
                (run['planner_ticket_id'],),
            )
        await self.close(
            'SWARM-1',
            outcome='failed_external',
            outcome_reason='model_not_configured',
        )
        self.assertEqual((await self.run_row(run['id']))['state'], 'paused')
        return run, row

    async def test_resume_cancels_the_run_of_a_cancelled_initiative(
        self,
    ) -> None:
        # The initiative was cancelled before the sweep. A new planner
        # has no initiative, so the sweep cannot find the run again.
        run, row = await self.paused_in_initiative()
        await initiatives.set_status(
            self.graph,
            row,
            'cancelled',
            initiatives.Actor('human', self.email),
            10,
        )
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/resume'
        )
        self.assertEqual(response.json()['state'], 'cancelled', response.text)
        self.assertIsNone(await self.store.get(self.org, 'SWARM-2'))

    async def test_resume_replans_when_the_initiative_ends_meanwhile(
        self,
    ) -> None:
        # The initiative is done after the resume read it as active.
        run, row = await self.paused_in_initiative()
        await initiatives.set_status(
            self.graph,
            row,
            'done',
            initiatives.Actor('human', self.email),
            10,
        )
        get = self.store.get
        reads = 0

        async def stale_get(*args: typing.Any) -> Row | None:
            nonlocal reads
            reads += 1
            ticket = await get(*args)
            if reads == 1 and ticket and ticket['initiative']:
                ticket = {
                    **ticket,
                    'initiative': {
                        **ticket['initiative'],
                        'status': 'active',
                    },
                }
            return ticket

        with mock.patch.object(self.store, 'get', stale_get):
            response = await self.client.post(
                f'{self.base}/bump/runs/{run["id"]}/resume'
            )
        self.assertEqual(response.json()['state'], 'selecting', response.text)
        planner = await self.store.get(self.org, 'SWARM-2')
        assert planner is not None
        self.assertIsNone(planner['initiative'])

    async def fleet(self) -> list[str]:
        """Three projects of one project type, and the initiative FLEET
        whose target is that type. Return the project ids."""
        self.permissions |= {'initiative:read', 'initiative:write'}
        project3 = f'proj3-{self.org}'
        type_slug = f'api-{self.org}'
        await self.graph.execute(
            """
            MATCH (o:Organization {{id: {org}}}), (t:Team {{id: {team}}}),
                  (p1:Project {{id: {p1}}}), (p2:Project {{id: {p2}}})
            CREATE (p3:Project {{id: {p3}, slug: {p3}, name: 'P3'}})
            CREATE (p3)-[:OWNED_BY]->(t)
            CREATE (pt:ProjectType {{id: {type}, slug: {type}, name: 'API'}})
            CREATE (pt)-[:BELONGS_TO]->(o)
            CREATE (p1)-[:TYPE]->(pt)
            CREATE (p2)-[:TYPE]->(pt)
            CREATE (p3)-[:TYPE]->(pt)
            RETURN 1 AS ok
            """,
            {
                'org': self.org,
                'team': self.team_id,
                'p1': self.project_id,
                'p2': self.project2,
                'p3': project3,
                'type': type_slug,
            },
            ['ok'],
        )
        for label, node in (('Project', project3), ('ProjectType', type_slug)):
            self.addAsyncCleanup(
                self.graph.execute,
                f'MATCH (n:{label} {{{{id: {{id}}}}}}) DETACH DELETE n'
                ' RETURN 1 AS ok',
                {'id': node},
                ['ok'],
            )
        response = await self.client.post(
            f'/organizations/{self.org}/initiatives/',
            json={
                'key': 'FLEET',
                'name': 'Fleet',
                'kind': 'stream',
                'target': {'project_types': [type_slug]},
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.addAsyncCleanup(
            self._drop_initiative, uuid.UUID(response.json()['id'])
        )
        return [self.project_id, self.project2, project3]

    async def coverage(self) -> dict[str, typing.Any]:
        response = await self.client.get(
            f'/organizations/{self.org}/initiatives/FLEET/coverage'
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_a_run_of_an_initiative_covers_its_target(self) -> None:
        """PRD K1 to K5: 3 projects of one type show 3 of 3 done after
        the run, and the planner's cost counts."""
        projects = await self.fleet()
        found = await self.coverage()
        self.assertEqual((found['done'], found['total']), (0, 3))
        self.assertEqual({p['state'] for p in found['projects']}, {'none'})
        await self.active_swarm()
        response = await self.start(
            target={'project_type': f'api-{self.org}'},
            initiative='fleet',
            options={'concurrency': 3},
        )
        self.assertEqual(response.status_code, 201, response.text)
        run = response.json()
        planner_id = run['planner_ticket_short_id']
        planner = await self.store.get(self.org, planner_id)
        assert planner is not None
        initiative_id = planner['initiative_id']
        self.assertIsNotNone(initiative_id)

        response = await self.runner(
            'PUT', planner_id, '/candidates', {'project_ids': projects}
        )
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.runner(
            'POST',
            planner_id,
            '/selections',
            {
                'rows': [
                    {'project_id': p, 'selected': True} for p in projects
                ],
                'done': True,
            },
        )
        self.assertEqual(response.status_code, 204, response.text)
        short_ids = [p['short_id'] for p in await self.project_runs(run['id'])]
        self.assertEqual(len(short_ids), 3)
        for short_id in short_ids:
            ticket = await self.store.get(self.org, short_id)
            assert ticket is not None
            self.assertEqual(ticket['initiative_id'], initiative_id)
        found = await self.coverage()
        self.assertEqual({p['state'] for p in found['projects']}, {'open'})

        # K5: a ticket that goes to a person stays in the initiative.
        handed = short_ids[0]
        response = await self.client.post(
            self.url(f'{handed}/hand-off'),
            json={'assignee_kind': 'person', 'assignee': self.email},
        )
        self.assertEqual(response.status_code, 200, response.text)
        ticket = await self.store.get(self.org, handed)
        assert ticket is not None
        self.assertEqual(ticket['initiative_id'], initiative_id)
        found = await self.coverage()
        self.assertEqual({p['state'] for p in found['projects']}, {'open'})
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'closed',"
                " outcome = 'done_acted', closed_at = now(),"
                ' cost_total = 1 WHERE organization_id = %s'
                ' AND short_id = ANY(%s)',
                (self.org, short_ids),
            )
            await conn.execute(
                'UPDATE tickets.tickets SET cost_total = 2.5'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, planner_id),
            )
        found = await self.coverage()
        self.assertEqual((found['done'], found['total']), (3, 3))

        # A new cycle drops the closed tickets, but not an open one.
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'open'"
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, short_ids[0]),
            )
        cycle = await initiative_targets.coverage(
            self.graph,
            self.org,
            initiative_id,
            {'project_types': [f'api-{self.org}']},
            datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=1),
        )
        self.assertEqual(
            sorted(p['state'] for p in cycle['projects']),
            ['none', 'none', 'open'],
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'closed'"
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, short_ids[0]),
            )
        response = await self.client.get(
            f'/organizations/{self.org}/initiatives/FLEET'
        )
        self.assertEqual(
            decimal.Decimal(response.json()['cost_total']),
            decimal.Decimal('5.5'),
        )

    async def test_a_run_refuses_an_unknown_initiative(self) -> None:
        await self.active_swarm()
        response = await self.start(initiative='NOPE')
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'initiative_not_found'
        )

    async def test_a_target_needs_a_type_of_the_org(self) -> None:
        self.permissions |= {'initiative:read', 'initiative:write'}
        response = await self.client.post(
            f'/organizations/{self.org}/initiatives/',
            json={
                'key': 'FLEET',
                'name': 'Fleet',
                'kind': 'stream',
                'target': {'project_types': ['nothing']},
            },
        )
        self.assertEqual(response.status_code, 422, response.text)

    async def _drop_initiative(self, initiative_id: uuid.UUID) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET initiative_id = NULL'
                ' WHERE initiative_id = %s',
                (initiative_id,),
            )
            await conn.execute(
                'DELETE FROM tickets.initiatives WHERE id = %s',
                (initiative_id,),
            )
        await self.graph.execute(
            'MATCH (i:Initiative {{id: {id}}}) DETACH DELETE i RETURN 1 AS ok',
            {'id': str(initiative_id)},
            ['ok'],
        )

    async def test_one_open_project_run_per_project(self) -> None:
        await self.active_swarm()
        first = (await self.start()).json()
        await self.selected('SWARM-1')
        second = (await self.start()).json()
        planner = await self.swarms.run(self.org, uuid.UUID(second['id']))
        assert planner is not None
        await self.selected(await self._short_id(planner['planner_ticket_id']))
        response = await self.client.get(
            f'{self.base}/bump/runs/{second["id"]}/selections'
        )
        self.assertEqual(
            {(s['selected'], s['reason']) for s in response.json()},
            {(False, 'active_project_run')},
        )
        self.assertEqual(await self.project_runs(second['id']), [])
        self.assertEqual(len(await self.project_runs(first['id'])), 2)

    async def _short_id(self, ticket_id: uuid.UUID) -> str:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT short_id FROM tickets.tickets WHERE id = %s',
                (ticket_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        return str(row[0])

    async def test_too_many_candidates_fails_the_run(self) -> None:
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}}) SET o.swarm = {swarm}'
            ' RETURN 1 AS ok',
            {'org': self.org, 'swarm': {'max_projects_per_run': 1}},
            ['ok'],
        )
        await self.active_swarm()
        response = await self.start()
        self.assertEqual(
            response.json()['detail']['error'], 'too_many_projects'
        )
        run = (await self.start(target={'all_projects': True})).json()
        response = await self.runner(
            'POST',
            'SWARM-1',
            '/selections',
            {'rows': [{'project_id': self.project_id, 'selected': True}]},
        )
        self.assertEqual(
            response.json()['detail']['error'], 'candidates_missing'
        )
        response = await self.runner(
            'PUT',
            'SWARM-1',
            '/candidates',
            {'project_ids': [self.project_id, self.project2]},
        )
        self.assertEqual(
            response.json()['detail']['error'], 'too_many_projects'
        )
        run = await self.run_row(run['id'])
        self.assertEqual(
            (run['state'], run['reason']), ('failed', 'too_many_projects')
        )

    async def test_run_page_shows_the_ticket_notices(self) -> None:
        """The run page shows the last notice of the planner ticket next
        to the reason, and each project run the last notice of its
        ticket, from one read for all the tickets."""
        await self.active_swarm()
        run = (await self.start(options={'concurrency': 2})).json()
        await self.selected('SWARM-1')
        ticket = await self.store.get(self.org, 'SWARM-2')
        assert ticket is not None
        notices = {
            run['planner_ticket_id']: 'The selection failed: 405',
            str(ticket['id']): 'FileNotFoundError: workflow/Analyze',
        }
        reader = mock.AsyncMock(side_effect=lambda _org, ids: notices)
        with mock.patch.object(ticket_log, 'last_notices', reader):
            # No reason: the run page does not read the notices.
            self.assertIsNone(
                (await self.run_row(run['id']))['planner_notice']
            )
            reader.assert_not_awaited()
            project_runs = await self.project_runs(run['id'])
            reader.assert_awaited_once()
            self.assertEqual(reader.await_args.args[0], self.org)
            self.assertEqual(len(reader.await_args.args[1]), 2)
            self.assertEqual(
                {p['short_id']: p['last_notice'] for p in project_runs},
                {
                    'SWARM-2': 'FileNotFoundError: workflow/Analyze',
                    'SWARM-3': None,
                },
            )
            async with self.pool.connection() as conn:
                await conn.execute(
                    "UPDATE swarms.runs SET state = 'failed',"
                    " reason = 'planner_failed_external' WHERE id = %s",
                    (run['id'],),
                )
            row = await self.run_row(run['id'])
        self.assertEqual(row['planner_notice'], 'The selection failed: 405')
        self.assertIsNone(row['planner_outcome_reason'])

    async def test_notices_need_ticket_read(self) -> None:
        """A caller with swarm:read but not ticket:read gets no notices,
        and the notices are not read."""
        await self.active_swarm()
        run = (await self.start(options={'concurrency': 2})).json()
        await self.selected('SWARM-1')
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE swarms.runs SET state = 'failed',"
                " reason = 'planner_failed_external' WHERE id = %s",
                (run['id'],),
            )
        self.permissions -= {'ticket:read'}
        reader = mock.AsyncMock(return_value={'x': 'secret'})
        with mock.patch.object(ticket_log, 'last_notices', reader):
            row = await self.run_row(run['id'])
            project_runs = await self.project_runs(run['id'])
        reader.assert_not_awaited()
        self.assertIsNone(row['planner_notice'])
        self.assertEqual(len(project_runs), 2)
        self.assertTrue(all(p['last_notice'] is None for p in project_runs))

    async def test_cost_limit_above_org_limit(self) -> None:
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}}) SET o.swarm = {swarm}'
            ' RETURN 1 AS ok',
            {'org': self.org, 'swarm': {'max_cost_per_run': '5'}},
            ['ok'],
        )
        await self.active_swarm()
        response = await self.start(options={'cost_limit': '6'})
        self.assertEqual(
            response.json()['detail']['error'], 'cost_limit_too_high'
        )
        response = await self.start()
        self.assertEqual(response.json()['cost_limit'], '5.000000')

    async def test_unsupported_driver_is_refused(self) -> None:
        provider = await self.make_provider('bedrock', driver='bedrock')
        model = await self.make_model('other', 'm', provider=provider)
        await self.set_org_default(model)
        await self.active_swarm()
        response = await self.start()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'unsupported_driver'
        )

    async def test_pause_resume_and_cancel(self) -> None:
        await self.active_swarm()
        run = (await self.start(options={'concurrency': 2})).json()
        await self.selected('SWARM-1')
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/pause'
        )
        self.assertEqual(response.json()['state'], 'paused', response.text)
        statuses = {
            p['ticket_status'] for p in await self.project_runs(run['id'])
        }
        self.assertEqual(statuses, {'paused'})
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/resume'
        )
        self.assertEqual(response.json()['state'], 'running', response.text)
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/cancel'
        )
        self.assertEqual(response.json()['state'], 'cancelled', response.text)
        project_runs = await self.project_runs(run['id'])
        self.assertEqual(
            {p['state'] for p in project_runs}, {'cancelled'}, project_runs
        )
        # The ticket names the swarm cancel as the cause.
        for p in project_runs:
            if p['short_id']:
                ticket = await self.store.get(self.org, p['short_id'])
                assert ticket is not None
                self.assertEqual(ticket['outcome_reason'], 'swarm_cancelled')
        # A repeat on a cancelled run cancels again; an ended run is 409.
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/cancel'
        )
        self.assertEqual(response.json()['state'], 'cancelled', response.text)
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE swarms.runs SET state = 'finished' WHERE id = %s",
                (run['id'],),
            )
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/cancel'
        )
        self.assertEqual(response.json()['detail']['error'], 'run_ended')

    async def test_spend_cap_pauses_and_exit_on_error_cancels(self) -> None:
        await self.active_swarm()
        run = (
            await self.start(options={'concurrency': 1, 'exit_on_error': True})
        ).json()
        await self.selected('SWARM-1')
        (active,) = [
            p for p in await self.project_runs(run['id']) if p['short_id']
        ]
        await self.close(
            active['short_id'],
            outcome='failed_external',
            outcome_reason='spend_cap',
        )
        run = await self.run_row(run['id'])
        self.assertEqual(
            (run['state'], run['reason']), ('paused', 'spend_cap')
        )

        await self.client.post(f'{self.base}/bump/runs/{run["id"]}/resume')
        (active,) = [
            p
            for p in await self.project_runs(run['id'])
            if p['state'] == 'active'
        ]
        await self.close(active['short_id'], outcome='failed_external')
        run = await self.run_row(run['id'])
        self.assertEqual(run['state'], 'finished')
        self.assertEqual(run['counts'], {'failed': 2})

    async def test_owner_team_gets_one_notice_per_pause_and_finish(
        self,
    ) -> None:
        await self.graph.execute(
            'MATCH (t:Team {{id: {id}}}) SET t.slack_channel = {channel}'
            ' RETURN t.id AS id',
            {'id': self.team_id, 'channel': '#bump-team'},
            ['id'],
        )
        client = mock.AsyncMock()
        patcher = mock.patch.object(
            service.valkey, 'get_client', return_value=client
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.active_swarm()
        run = (await self.start(options={'concurrency': 2})).json()
        await self.selected('SWARM-1')
        base = f'{self.base}/bump/runs/{run["id"]}'
        await self.client.post(f'{base}/pause')
        # A second pause changes no state and sends no notice.
        await self.client.post(f'{base}/pause')
        await self.client.post(f'{base}/resume')
        for project_run in await self.project_runs(run['id']):
            await self.close(project_run['short_id'])

        entries = [
            orjson.loads(call.args[1]['request'])
            for call in client.xadd.await_args_list
        ]
        self.assertEqual(
            [(e['state'], e['reason']) for e in entries],
            [('paused', 'paused_by_person'), ('finished', None)],
        )
        finished = entries[1]
        self.assertIs(finished['swarm_run'], True)
        self.assertEqual(finished['org_slug'], self.org)
        self.assertEqual(finished['slack_channel'], '#bump-team')
        self.assertEqual(
            (finished['swarm_slug'], finished['swarm_name']), ('bump', 'Bump')
        )
        self.assertEqual(finished['run_id'], run['id'])
        self.assertEqual(finished['counts'], {'succeeded': 2})

    async def _notices(self, **body: typing.Any) -> list[dict[str, str]]:
        """Run the swarm, created with ``body``, to its end; return the
        notices that the run sends."""
        client = mock.AsyncMock()
        patcher = mock.patch.object(
            service.valkey, 'get_client', return_value=client
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        response = await self.create_swarm(**body)
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.activate(1)
        self.assertEqual(response.status_code, 200, response.text)
        run = (await self.start(options={'concurrency': 2})).json()
        await self.selected('SWARM-1')
        await self.client.post(f'{self.base}/bump/runs/{run["id"]}/pause')
        await self.client.post(f'{self.base}/bump/runs/{run["id"]}/resume')
        for project_run in await self.project_runs(run['id']):
            await self.close(project_run['short_id'])
        return [
            orjson.loads(call.args[1]['request'])
            for call in client.xadd.await_args_list
        ]

    async def test_swarm_slack_channel_replaces_the_team_channel(
        self,
    ) -> None:
        entries = await self._notices(slack_channel=' #bump-runs ')
        self.assertEqual(
            [(e['state'], e['slack_channel']) for e in entries],
            [('paused', 'bump-runs'), ('finished', 'bump-runs')],
        )
        swarm = (await self.client.get(f'{self.base}/bump')).json()
        self.assertEqual(
            (swarm['slack_notify'], swarm['slack_channel']),
            (True, 'bump-runs'),
        )

    async def test_swarm_slack_channel_survives_a_deleted_owner_team(
        self,
    ) -> None:
        client = mock.AsyncMock()
        patcher = mock.patch.object(
            service.valkey, 'get_client', return_value=client
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        response = await self.create_swarm(slack_channel='bump-runs')
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.activate(1)
        self.assertEqual(response.status_code, 200, response.text)
        run = (await self.start(options={'concurrency': 2})).json()
        await self.selected('SWARM-1')
        await self.graph.execute(
            'MATCH (t:Team {{id: {id}}}) DETACH DELETE t RETURN 1 AS ok',
            {'id': self.team_id},
            ['ok'],
        )
        await self.client.post(f'{self.base}/bump/runs/{run["id"]}/pause')
        entries = [
            orjson.loads(call.args[1]['request'])
            for call in client.xadd.await_args_list
        ]
        self.assertEqual(
            [(e['state'], e['slack_channel']) for e in entries],
            [('paused', 'bump-runs')],
        )

    async def test_slack_channel_is_normalized_before_the_length_check(
        self,
    ) -> None:
        name = 'a' * 80
        response = await self.create_swarm(slack_channel=f'#{name}a')
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.create_swarm(slack_channel=f'#{name}')
        self.assertEqual(response.status_code, 201, response.text)
        swarm = (await self.client.get(f'{self.base}/bump')).json()
        self.assertEqual(swarm['slack_channel'], name)

    async def test_slack_channel_with_a_space_inside_is_refused(
        self,
    ) -> None:
        response = await self.create_swarm(slack_channel=' #bump runs ')
        self.assertEqual(response.status_code, 422, response.text)

    async def test_swarm_with_slack_notify_off_sends_no_notice(
        self,
    ) -> None:
        self.assertEqual(await self._notices(slack_notify=False), [])
        swarm = (await self.client.get(f'{self.base}/bump')).json()
        self.assertEqual(
            (swarm['slack_notify'], swarm['slack_channel']), (False, None)
        )

    async def test_retry_failed_keeps_branch_heads(self) -> None:
        await self.active_swarm()
        run = (await self.start(options={'concurrency': 2})).json()
        await self.selected('SWARM-1')
        project_runs = await self.project_runs(run['id'])
        first = project_runs[0]
        sha = 'a' * 40
        response = await self.runner(
            'PUT',
            first['short_id'],
            '/branch-heads',
            {'branch': 'imbi/bump', 'head': sha, 'by': 'push'},
        )
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.runner(
            'PUT',
            'SWARM-1',
            '/branch-heads',
            {'branch': 'x', 'head': None, 'by': 'delete'},
        )
        self.assertEqual(response.json()['detail']['error'], 'not_project_run')
        for project_run in project_runs:
            await self.close(
                project_run['short_id'], outcome='failed_external'
            )
        self.assertEqual((await self.run_row(run['id']))['state'], 'finished')
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/retry-failed'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['state'], 'running')
        retried = [
            p for p in await self.project_runs(run['id']) if p['attempt'] == 2
        ]
        self.assertEqual(len(retried), 2)
        again = next(
            p for p in retried if p['project_id'] == first['project_id']
        )
        pushed = {'imbi/bump': {'head': sha, 'by': 'push'}}
        self.assertEqual(again['branch_heads'], pushed)

        # A clone head does not replace the pushed head of an earlier
        # attempt; it is kept for a branch with no push.
        for branch in ('imbi/bump', 'main'):
            response = await self.runner(
                'PUT',
                again['short_id'],
                '/branch-heads',
                {'branch': branch, 'head': 'b' * 40, 'by': 'clone'},
            )
            self.assertEqual(response.status_code, 204, response.text)
        response = await self.runner('GET', again['short_id'], '')
        self.assertEqual(
            response.json()['project_run']['branch_heads'],
            pushed | {'main': {'head': 'b' * 40, 'by': 'clone'}},
        )


FOLLOWUP = {'name': 'check', 'type': 'shell', 'stage': 'followup'}
RESUME = {'stage': 'primary', 'action_index': 1, 'action_name': 'flaky'}


class WorkspaceTests(SwarmTestCase):
    """Workspace archives, "Resume", and "Re-run followup"."""

    async def upload(
        self,
        short_id: str,
        data: bytes = b'archive',
        resume: dict[str, typing.Any] = RESUME,
    ) -> httpx.Response:
        self.act_as(self.account)
        try:
            return await self.client.put(
                self.url(f'{short_id}/swarm/workspace'),
                files={'archive': ('w.tar.gz', data, 'application/gzip')},
                data={
                    'resume': orjson.dumps(resume).decode(),
                    'engine_version': '2.70.0',
                    'format': str(workspaces.FORMAT),
                },
            )
        finally:
            self.act_as_user()

    async def failed_run(self, **options: typing.Any) -> tuple[str, list[Row]]:
        """Start a run of both projects; return its id and the project
        runs, with the archive of the first."""
        await self.active_swarm()
        run = (
            await self.start(
                options={
                    'concurrency': 2,
                    'keep_workspace_on_failure': True,
                }
                | options
            )
        ).json()
        await self.selected('SWARM-1')
        return run['id'], await self.project_runs(run['id'])

    def action(self, run_id: str, project_run: Row, name: str) -> str:
        return (
            f'{self.base}/bump/runs/{run_id}/project-runs/'
            f'{project_run["id"]}/{name}'
        )

    async def test_resume_from_the_archive(self) -> None:
        run_id, (first, second) = await self.failed_run()
        sha = 'a' * 40
        response = await self.runner(
            'PUT',
            first['short_id'],
            '/branch-heads',
            {'branch': 'imbi/bump', 'head': sha, 'by': 'push'},
        )
        self.assertEqual(response.status_code, 204, response.text)
        # An older engine sent the variables in the resume point: the
        # API does not keep them, nor return them.
        response = await self.upload(
            first['short_id'],
            b'old',
            RESUME | {'variables': {'token': 'sensitive-value'}},
        )
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.get(
            f'{self.base}/bump/runs/{run_id}/project-runs'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(any(p['workspace'] for p in response.json()))
        self.assertNotIn('variables', response.text)
        self.assertNotIn('sensitive-value', response.text)
        manifest = (await self.project_runs(run_id))[0]['workspace']
        self.assertNotIn('variables', manifest['resume'])
        [old] = self.storage.objects
        # A failed manifest write keeps the previous archive.
        with (
            mock.patch.object(
                self.swarms, 'set_workspace', side_effect=RuntimeError('db')
            ),
            contextlib.suppress(RuntimeError),
        ):
            await self.upload(first['short_id'])
        self.assertEqual(list(self.storage.objects), [old])
        # A repeat upload replaces the archive; the purge deletes the
        # old one.
        response = await self.upload(first['short_id'])
        self.assertEqual(response.status_code, 204, response.text)
        await workspaces.purge(self.swarms, self.storage)
        [new] = self.storage.objects
        self.assertNotEqual(new, old)
        manifest = (await self.project_runs(run_id))[0]['workspace']
        self.assertEqual(manifest['size'], 7)
        self.assertEqual(manifest['resume']['action_name'], 'flaky')
        self.assertEqual(manifest['swarm_version'], 1)
        self.assertEqual(
            manifest['branch_heads'],
            {'imbi/bump': {'head': sha, 'by': 'push'}},
        )

        # Concurrent uploads delete only the keys that they replaced:
        # one archive stays, and it is the one in the manifest.
        self.act_as(self.account)
        try:
            uploads = await asyncio.gather(
                *(
                    self.client.put(
                        self.url(f'{first["short_id"]}/swarm/workspace'),
                        files={
                            'archive': ('w.tar.gz', data, 'application/gzip')
                        },
                        data={
                            'resume': orjson.dumps(RESUME).decode(),
                            'engine_version': '2.70.0',
                            'format': str(workspaces.FORMAT),
                        },
                    )
                    for data in (b'one', b'two', b'three')
                )
            )
        finally:
            self.act_as_user()
        self.assertEqual([r.status_code for r in uploads], [204] * 3)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT workspace FROM swarms.project_runs WHERE id = %s',
                (first['id'],),
            )
            row = await cur.fetchone()
        assert row is not None
        stored = row[0]
        # Each write records the key that it replaced; the purge
        # deletes them.
        await workspaces.purge(self.swarms, self.storage)
        self.assertEqual(list(self.storage.objects), [stored['key']])
        # A write of the same key records nothing.
        await self.swarms.set_workspace(first['id'], stored)
        with mock.patch.object(workspaces, 'key', return_value=stored['key']):
            response = await self.upload(first['short_id'])
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(await self.orphaned_archives(), [])
        manifest = (await self.project_runs(run_id))[0]['workspace']

        # An open attempt does not resume.
        response = await self.client.post(self.action(run_id, first, 'resume'))
        self.assertEqual(response.json()['detail']['error'], 'not_resumable')

        await self.close(first['short_id'], outcome='failed_external')
        await self.close(
            second['short_id'],
            structured_output={
                'result': 'succeeded',
                'pull_request_url': 'https://github.com/o/r/pull/5',
                'pull_request_number': 5,
            },
        )
        # No archive; no followup action in the version.
        response = await self.client.post(
            self.action(run_id, second, 'resume')
        )
        self.assertEqual(response.json()['detail']['error'], 'not_resumable')
        response = await self.client.post(
            self.action(run_id, second, 'rerun-followup')
        )
        self.assertEqual(response.json()['detail']['error'], 'no_followup')

        response = await self.client.post(self.action(run_id, first, 'resume'))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['state'], 'running')
        response = await self.client.post(self.action(run_id, first, 'resume'))
        self.assertEqual(
            response.json()['detail']['error'], 'not_last_attempt'
        )
        again = (await self.project_runs(run_id))[1]
        self.assertEqual(
            (again['attempt'], again['mode'], again['resume_from']),
            (2, 'resume', first['id']),
        )
        self.assertEqual(again['branch_heads'], manifest['branch_heads'])

        response = await self.runner('GET', again['short_id'], '')
        ticket = response.json()['project_run']
        self.assertEqual(ticket['resume']['action_name'], 'flaky')
        self.assertEqual(ticket['archive']['sha256'], manifest['sha256'])
        response = await self.runner('GET', again['short_id'], '/workspace')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b'archive')

    async def test_expired_archive_does_not_resume(self) -> None:
        run_id, (first, _) = await self.failed_run()
        await self.upload(first['short_id'])
        [key] = self.storage.objects
        await self.close(first['short_id'], outcome='failed_external')
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.project_runs SET workspace = workspace ||'
                ' %s WHERE id = %s',
                (
                    orjson.dumps(
                        {'expires_at': '2020-01-01T00:00:00+00:00'}
                    ).decode(),
                    first['id'],
                ),
            )
        response = await self.client.post(self.action(run_id, first, 'resume'))
        self.assertEqual(response.json()['detail']['error'], 'not_resumable')
        # The insert checks the expiry too: a purge can run after the
        # endpoint read the manifest.
        source = await self.swarms.project_run(
            self.org, uuid.UUID(run_id), uuid.UUID(first['id'])
        )
        assert source is not None
        self.assertFalse(await self.swarms.add_attempt(source, 'resume'))

        deleted: list[str] = []
        client = mock.AsyncMock()
        client.delete.side_effect = deleted.append
        await workspaces.purge(self.swarms, client)
        self.assertEqual(deleted, [key])
        self.assertIsNone((await self.project_runs(run_id))[0]['workspace'])

    async def test_purge_keeps_a_manifest_that_an_upload_replaced(
        self,
    ) -> None:
        run_id, (first, _) = await self.failed_run()
        await self.upload(first['short_id'])
        [key] = self.storage.objects
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.project_runs SET workspace = workspace ||'
                ' %s WHERE id = %s',
                (
                    orjson.dumps(
                        {'expires_at': '2020-01-01T00:00:00+00:00'}
                    ).decode(),
                    first['id'],
                ),
            )
        replacement = {'key': 'replacement', 'expires_at': '2999-01-01'}

        async def replaced(name: str) -> None:
            # An upload replaces the manifest while the purge deletes.
            self.assertEqual(name, key)
            await self.swarms.set_workspace(first['id'], replacement)

        client = mock.AsyncMock()
        client.delete.side_effect = replaced
        await workspaces.purge(self.swarms, client)
        self.assertEqual(await self.manifest(first['id']), replacement)

    async def manifest(self, project_run_id: str) -> typing.Any:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT workspace FROM swarms.project_runs WHERE id = %s',
                (project_run_id,),
            )
            row = await cur.fetchone()
        assert row is not None
        return row[0]

    async def test_no_manifest_write_after_a_later_attempt(self) -> None:
        """A resume can have copied the key, so an upload to the
        attempt that it resumes cannot replace (and delete) it."""
        run_id, (first, _) = await self.failed_run()
        await self.upload(first['short_id'])
        [key] = self.storage.objects
        # The endpoint refuses, and deletes the archive of the upload.
        with mock.patch.object(
            self.swarms, 'set_workspace', side_effect=LookupError('later')
        ):
            response = await self.upload(first['short_id'])
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'attempt_superseded'
        )
        self.assertEqual(list(self.storage.objects), [key])
        await self.close(first['short_id'], outcome='failed_external')
        source = await self.swarms.project_run(
            self.org, uuid.UUID(run_id), uuid.UUID(first['id'])
        )
        assert source is not None
        self.assertTrue(await self.swarms.add_attempt(source, 'resume'))
        with self.assertRaises(LookupError):
            await self.swarms.set_workspace(first['id'], {'key': 'other'})
        self.assertEqual((await self.manifest(first['id']))['key'], key)

    async def test_delete_commits_the_rows_before_the_archives_go(
        self,
    ) -> None:
        """A rollback cannot bring back a manifest of a deleted
        archive: the archives go only after the rows commit."""
        run_id, (first, second) = await self.failed_run()
        await self.upload(first['short_id'])
        [kept] = self.storage.objects
        await self.upload(second['short_id'])
        await self.close(first['short_id'], outcome='failed_external')
        await self.close(second['short_id'], outcome='failed_external')
        delete = self.storage.delete
        runs_at_delete: list[int] = []

        async def fail_kept(key: str) -> None:
            async with self.pool.connection() as conn:
                cur = await conn.execute(
                    'SELECT count(*) FROM swarms.project_runs'
                    ' WHERE run_id = %s',
                    (run_id,),
                )
                row = await cur.fetchone()
            assert row is not None
            runs_at_delete.append(row[0])
            if key == kept:
                raise RuntimeError('storage')
            await delete(key)

        with mock.patch.object(self.storage, 'delete', side_effect=fail_kept):
            response = await self.client.delete(f'{self.base}/bump')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(runs_at_delete, [0, 0])
        # The failed delete leaves an object with no manifest.
        self.assertEqual(list(self.storage.objects), [kept])
        response = await self.client.get(f'{self.base}/bump')
        self.assertEqual(response.status_code, 404, response.text)
        # The purge deletes it again.
        await workspaces.purge(self.swarms, self.storage)
        self.assertEqual(self.storage.objects, {})
        self.assertEqual(await self.orphaned_archives(), [])

    async def test_purge_deletes_a_replaced_archive_that_stayed(
        self,
    ) -> None:
        _, (first, _) = await self.failed_run()
        await self.upload(first['short_id'])
        [old] = self.storage.objects
        with mock.patch.object(
            self.storage, 'delete', side_effect=RuntimeError('storage')
        ):
            response = await self.upload(first['short_id'])
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(len(self.storage.objects), 2)
        self.assertEqual(await self.orphaned_archives(), [old])
        # A failed delete keeps the record, and the next purge tries
        # the records with no failed delete first.
        with mock.patch.object(
            self.storage, 'delete', side_effect=RuntimeError('storage')
        ):
            await workspaces.purge(self.swarms, self.storage)
        self.assertIn(old, self.storage.objects)
        await self.swarms.orphan_archives(self.org, ['other'])
        [first_key] = await self.swarms.expired_workspaces(limit=1)
        self.assertEqual(first_key['key'], 'other')
        await workspaces.purge(self.swarms, self.storage)
        self.assertNotIn(old, self.storage.objects)
        self.assertEqual(len(self.storage.objects), 1)
        self.assertEqual(await self.orphaned_archives(), [])
        # The current archive keeps its manifest.
        self.assertIsNotNone(await self.manifest(first['id']))

    async def test_delete_ignores_a_failed_record_clear(self) -> None:
        """The swarm is deleted; the purge clears the records."""
        _, (first, second) = await self.failed_run()
        await self.upload(first['short_id'])
        await self.close(first['short_id'], outcome='failed_external')
        await self.close(second['short_id'], outcome='failed_external')
        with mock.patch.object(
            self.swarms, 'clear_workspaces', side_effect=RuntimeError('db')
        ):
            response = await self.client.delete(f'{self.base}/bump')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(self.storage.objects, {})
        self.assertEqual(len(await self.orphaned_archives()), 1)
        await workspaces.purge(self.swarms, self.storage)
        self.assertEqual(await self.orphaned_archives(), [])

    async def test_failed_upload_cleanup_is_recorded(self) -> None:
        _, (first, _) = await self.failed_run()
        with (
            mock.patch.object(
                self.swarms, 'set_workspace', side_effect=LookupError('later')
            ),
            mock.patch.object(
                self.storage, 'delete', side_effect=RuntimeError('storage')
            ),
        ):
            response = await self.upload(first['short_id'])
        self.assertEqual(response.status_code, 409, response.text)
        [key] = self.storage.objects
        self.assertEqual(await self.orphaned_archives(), [key])
        await workspaces.purge(self.swarms, self.storage)
        self.assertEqual(self.storage.objects, {})

    async def test_failed_cleanup_record_keeps_the_conflict(self) -> None:
        """A failed orphan record does not replace the 409."""
        _, (first, _) = await self.failed_run()
        with (
            mock.patch.object(
                self.swarms, 'set_workspace', side_effect=LookupError('later')
            ),
            mock.patch.object(
                self.storage, 'delete', side_effect=RuntimeError('storage')
            ),
            mock.patch.object(
                self.swarms, 'orphan_archives', side_effect=RuntimeError('db')
            ),
            self.assertLogs(
                'imbi.api.endpoints.swarm_harness', level='ERROR'
            ) as logs,
        ):
            response = await self.upload(first['short_id'])
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'attempt_superseded'
        )
        [key] = self.storage.objects
        self.assertIn(key, logs.output[0])
        self.assertEqual(await self.orphaned_archives(), [])

    async def orphaned_archives(self) -> list[str]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT key FROM swarms.orphaned_archives'
            )
            return [row[0] for row in await cur.fetchall()]

    async def test_no_attempt_after_a_cancel(self) -> None:
        """A cancel that commits before the insert wins."""
        run_id, (first, _) = await self.failed_run()
        # With an archive, the cancel is the only reason to refuse.
        await self.upload(first['short_id'])
        await self.close(first['short_id'], outcome='failed_external')
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE swarms.runs SET state = 'cancelled' WHERE id = %s",
                (run_id,),
            )
        source = await self.swarms.project_run(
            self.org, uuid.UUID(run_id), uuid.UUID(first['id'])
        )
        assert source is not None
        self.assertFalse(await self.swarms.add_attempt(source, 'resume'))
        self.assertEqual(len(await self.project_runs(run_id)), 2)

    async def test_upload_needs_the_option_and_a_size(self) -> None:
        _, (first, _) = await self.failed_run(keep_workspace_on_failure=False)
        response = await self.upload(first['short_id'])
        self.assertEqual(
            response.json()['detail']['error'], 'workspace_not_kept'
        )
        response = await self.runner('GET', first['short_id'], '/workspace')
        self.assertEqual(response.status_code, 404, response.text)

    async def test_upload_size_limit(self) -> None:
        _, (first, _) = await self.failed_run()
        with mock.patch.object(workspaces, 'MAX_BYTES', 3):
            response = await self.upload(first['short_id'])
        self.assertEqual(response.status_code, 413, response.text)

    async def test_rerun_followup(self) -> None:
        response = await self.create_swarm(
            definition=DEFINITION
            | {'actions': [FOLLOWUP | {'command': 'true'}]}
        )
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.activate(1)
        self.assertEqual(response.status_code, 200, response.text)
        run_id = (await self.start(options={'concurrency': 2})).json()['id']
        await self.selected('SWARM-1')
        first, second = await self.project_runs(run_id)
        response = await self.runner(
            'PUT',
            first['short_id'],
            '/branch-heads',
            {'branch': 'imbi/bump', 'head': 'a' * 40, 'by': 'push'},
        )
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.post(
            self.action(run_id, first, 'rerun-followup')
        )
        self.assertEqual(
            response.json()['detail']['error'], 'project_run_open'
        )
        await self.close(
            first['short_id'],
            structured_output={
                'result': 'succeeded',
                'pull_request_url': 'https://github.com/o/r/pull/5',
                'pull_request_number': 5,
            },
        )
        await self.close(second['short_id'])
        response = await self.client.post(
            self.action(run_id, second, 'rerun-followup')
        )
        self.assertEqual(response.json()['detail']['error'], 'no_pull_request')

        response = await self.client.post(
            self.action(run_id, first, 'rerun-followup')
        )
        self.assertEqual(response.status_code, 200, response.text)
        again = (await self.project_runs(run_id))[1]
        self.assertEqual(
            (again['mode'], again['branch_heads']), ('rerun_followup', {})
        )
        response = await self.runner('GET', again['short_id'], '')
        self.assertEqual(
            response.json()['project_run']['resume'],
            {
                'stage': 'followup',
                'action_index': 0,
                'action_name': None,
                'starting_commit': None,
                'has_repository_changes': False,
                'pull_request_number': 5,
                'push_pending': False,
                'cycle_committed': False,
            },
        )


class LostPodTests(SwarmTestCase):
    async def test_a_reported_write_interrupts_the_project_run(self) -> None:
        await self.active_swarm()
        run = (await self.start(options={'concurrency': 2})).json()
        await self.selected('SWARM-1')
        written, clean = await self.project_runs(run['id'])
        response = await self.runner(
            'POST',
            written['short_id'],
            '/external-writes',
            {'kind': 'shell', 'target': 'make bump'},
        )
        self.assertEqual(response.status_code, 204, response.text)
        project_run = (await self.project_runs(run['id']))[0]
        self.assertIsNotNone(project_run['external_write_at'])
        self.assertEqual(project_run['external_writes'][0]['kind'], 'shell')

        tickets = []
        for short_id in (written['short_id'], clean['short_id']):
            ticket = await self.store.get(self.org, short_id)
            assert ticket is not None
            tickets.append(ticket)
            await test_agent_tasks.AgentTaskTestCase.open_session(
                self, str(ticket['id'])
            )
        actor = ticket_store.Actor('system', 'imbi', 'test')
        async with self.pool.connection() as conn, conn.transaction():
            for ticket in tickets:
                await ticket_store.requeue_chain(
                    conn, ticket['chain_id'], 2, actor
                )
        lost = await self.store.get(self.org, written['short_id'])
        kept = await self.store.get(self.org, clean['short_id'])
        assert lost is not None and kept is not None
        self.assertEqual(
            (lost['status'], lost['outcome_reason']),
            ('closed', ticket_store.EXTERNAL_WRITE_REPORTED),
        )
        self.assertEqual(kept['status'], 'queued')
        self.assertEqual(
            service.project_run_state(lost), 'interrupted', lost['outcome']
        )
        # The production path: reconcile ends the project run of the
        # closed ticket. The clean ticket stays queued.
        await service.reconcile(
            self.graph, self.swarms, self.store, uuid.UUID(run['id']), self.org
        )
        states = {
            p['short_id']: p['state']
            for p in await self.project_runs(run['id'])
        }
        self.assertEqual(states[written['short_id']], 'interrupted')
        self.assertEqual(states[clean['short_id']], 'active')

    async def lose_runner(
        self, ticket: dict[str, typing.Any], *, running: bool = True
    ) -> dict[str, typing.Any]:
        """Open a session on ``ticket``, then requeue its chain as for a
        lost runner; return the new ticket row."""
        if running:
            await test_agent_tasks.AgentTaskTestCase.open_session(
                self, str(ticket['id'])
            )
        else:
            async with self.pool.connection() as conn:
                await conn.execute(
                    'INSERT INTO tickets.sessions (id, ticket_id)'
                    ' VALUES (%s, %s)',
                    (uuid.uuid4(), ticket['id']),
                )
        actor = ticket_store.Actor('system', 'imbi', 'test')
        async with self.pool.connection() as conn, conn.transaction():
            await ticket_store.requeue_chain(
                conn, ticket['chain_id'], 2, actor
            )
        row = await self.store.get(self.org, ticket['short_id'])
        assert row is not None
        return row

    async def test_a_runner_lost_too_often_fails_the_project_run(
        self,
    ) -> None:
        await self.active_swarm()
        run = (await self.start()).json()
        await self.selected('SWARM-1')
        short_id = (await self.project_runs(run['id']))[0]['short_id']
        ticket = await self.store.get(self.org, short_id)
        assert ticket is not None
        for count in range(1, ticket_store.RUNNER_LOST_LIMIT):
            ticket = await self.lose_runner(ticket)
            self.assertEqual(
                (ticket['status'], ticket['runner_lost_count']),
                ('queued', count),
            )
        ticket = await self.lose_runner(ticket)
        self.assertEqual(
            (ticket['status'], ticket['outcome'], ticket['outcome_reason']),
            ('closed', 'failed_external', ticket_store.RUNNER_LOST),
        )
        await service.reconcile(
            self.graph, self.swarms, self.store, uuid.UUID(run['id']), self.org
        )
        project_run = (await self.project_runs(run['id']))[0]
        self.assertEqual(project_run['state'], 'failed')

    async def test_a_lost_heartbeat_counts_once_toward_the_cap(
        self,
    ) -> None:
        await self.active_swarm()
        run = (await self.start()).json()
        await self.selected('SWARM-1')
        short_id = (await self.project_runs(run['id']))[0]['short_id']
        ticket = await self.store.get(self.org, short_id)
        assert ticket is not None
        actor = ticket_store.Actor('system', 'imbi', 'test')
        for count in range(1, ticket_store.RUNNER_LOST_LIMIT + 1):
            await test_agent_tasks.AgentTaskTestCase.open_session(
                self, str(ticket['id'])
            )
            async with self.pool.connection() as conn:
                cursor = await conn.execute(
                    'SELECT id FROM tickets.sessions'
                    ' WHERE ticket_id = %s AND closed_at IS NULL',
                    (ticket['id'],),
                )
                (session_id,) = await cursor.fetchone() or (None,)
            # The sweeper sees the loss first; the chain requeue then
            # sees a queued ticket and does not count it again.
            ticket = await self.store.close_session(
                self.org, short_id, session_id, 'heartbeat_lost', actor
            )
            if count < ticket_store.RUNNER_LOST_LIMIT:
                async with self.pool.connection() as conn, conn.transaction():
                    await ticket_store.requeue_chain(
                        conn, ticket['chain_id'], 2, actor
                    )
                ticket = await self.store.get(self.org, short_id)
                assert ticket is not None
                self.assertEqual(
                    (ticket['status'], ticket['runner_lost_count']),
                    ('queued', count),
                )
        self.assertEqual(
            (ticket['status'], ticket['outcome'], ticket['outcome_reason']),
            ('closed', 'failed_external', ticket_store.RUNNER_LOST),
        )

    async def test_a_lost_heartbeat_at_the_cap_keeps_a_reported_write(
        self,
    ) -> None:
        await self.active_swarm()
        run = (await self.start()).json()
        await self.selected('SWARM-1')
        short_id = (await self.project_runs(run['id']))[0]['short_id']
        ticket = await self.store.get(self.org, short_id)
        assert ticket is not None
        await test_agent_tasks.AgentTaskTestCase.open_session(
            self, str(ticket['id'])
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET external_write_at = NOW(),'
                ' runner_lost_count = %s WHERE id = %s',
                (ticket_store.RUNNER_LOST_LIMIT - 1, ticket['id']),
            )
            cursor = await conn.execute(
                'SELECT id FROM tickets.sessions'
                ' WHERE ticket_id = %s AND closed_at IS NULL',
                (ticket['id'],),
            )
            (session_id,) = await cursor.fetchone() or (None,)
        actor = ticket_store.Actor('system', 'imbi', 'test')
        ticket = await self.store.close_session(
            self.org, short_id, session_id, 'heartbeat_lost', actor
        )
        self.assertEqual(
            (ticket['status'], ticket['outcome_reason']),
            ('closed', ticket_store.EXTERNAL_WRITE_REPORTED),
        )
        self.assertEqual(service.project_run_state(ticket), 'interrupted')

    async def test_a_lost_heartbeat_counts_while_pausing(
        self,
    ) -> None:
        await self.active_swarm()
        run = (await self.start()).json()
        await self.selected('SWARM-1')
        short_id = (await self.project_runs(run['id']))[0]['short_id']
        ticket = await self.store.get(self.org, short_id)
        assert ticket is not None
        actor = ticket_store.Actor('system', 'imbi', 'test')
        for count in (1, ticket_store.RUNNER_LOST_LIMIT):
            await test_agent_tasks.AgentTaskTestCase.open_session(
                self, str(ticket['id'])
            )
            async with self.pool.connection() as conn:
                await conn.execute(
                    "UPDATE tickets.tickets SET control = 'pause',"
                    ' runner_lost_count = %s WHERE id = %s',
                    (count - 1, ticket['id']),
                )
                cursor = await conn.execute(
                    'SELECT id FROM tickets.sessions'
                    ' WHERE ticket_id = %s AND closed_at IS NULL',
                    (ticket['id'],),
                )
                (session_id,) = await cursor.fetchone() or (None,)
            ticket = await self.store.close_session(
                self.org, short_id, session_id, 'heartbeat_lost', actor
            )
            self.assertEqual(ticket['runner_lost_count'], count)
            if count < ticket_store.RUNNER_LOST_LIMIT:
                self.assertEqual(ticket['status'], 'paused')
        self.assertEqual(
            (ticket['status'], ticket['outcome'], ticket['outcome_reason']),
            ('closed', 'failed_external', ticket_store.RUNNER_LOST),
        )

    async def test_a_paused_ticket_does_not_count_a_lost_runner(
        self,
    ) -> None:
        await self.active_swarm()
        run = (await self.start()).json()
        await self.selected('SWARM-1')
        short_id = (await self.project_runs(run['id']))[0]['short_id']
        ticket = await self.store.get(self.org, short_id)
        assert ticket is not None
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET control = 'pause',"
                " status = 'paused' WHERE id = %s",
                (ticket['id'],),
            )
        for _ in range(ticket_store.RUNNER_LOST_LIMIT + 1):
            ticket = await self.lose_runner(ticket, running=False)
        self.assertEqual(
            (ticket['status'], ticket['runner_lost_count']), ('paused', 0)
        )


class RaceTests(SwarmTestCase):
    """Each write that a concurrent change can make stale."""

    async def started(self, **options: typing.Any) -> dict[str, typing.Any]:
        """An active swarm and a run whose planner listed both projects;
        return the run row of the store."""
        await self.active_swarm()
        run = (await self.start(options=options)).json()
        response = await self.runner(
            'PUT',
            'SWARM-1',
            '/candidates',
            {'project_ids': [self.project_id, self.project2]},
        )
        self.assertEqual(response.status_code, 204, response.text)
        row = await self.swarms.run(self.org, uuid.UUID(run['id']))
        assert row is not None
        return row

    def selections(self, selected: bool) -> list[swarms.Selection]:
        return [
            swarms.Selection(
                project,
                project,
                selected,
                None if selected else 'filter',
            )
            for project in (self.project_id, self.project2)
        ]

    async def ticket(self, short_id: str | None) -> dict[str, typing.Any]:
        assert short_id is not None
        ticket = await self.store.get(self.org, short_id)
        assert ticket is not None
        return ticket

    async def test_save_and_delete_bind_to_the_checked_swarm(self) -> None:
        await self.create_swarm()
        checked = await self.swarms.get(self.org, 'bump')
        assert checked is not None
        # Another request moves the swarm to another team after the read.
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE swarms.swarms SET owner_team_id = 'other'"
                ' WHERE id = %s',
                (checked['id'],),
            )
        fields = swarms.Fields(
            'Bump', '', self.team_id, checked['agent_id'], True, None
        )
        version = swarms.Version(DEFINITION, {}, self.email)
        self.assertFalse(
            await self.swarms.save(self.org, checked, fields, version)
        )
        self.assertEqual(
            await self.swarms.delete(self.org, checked, mock.AsyncMock()),
            'missing',
        )
        now = await self.swarms.get(self.org, 'bump')
        assert now is not None
        self.assertEqual(now['owner_team_id'], 'other')

    async def test_activation_needs_the_checked_content(self) -> None:
        await self.create_swarm()
        swarm = await self.swarms.get(self.org, 'bump')
        assert swarm is not None
        checked = await self.swarms.version(self.org, swarm['id'], 1)
        assert checked is not None
        # A save after the gates read the draft.
        response = await self.client.put(
            f'{self.base}/bump',
            json={
                'name': 'Bump',
                'owner_team': self.team_id,
                'agent': 'triage',
                'definition': DEFINITION,
                'files': {'prompts/a.md': 'changed'},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(
            await self.swarms.activate(
                self.org, swarm['id'], 1, self.email, checked['updated_at']
            )
        )
        now = await self.swarms.version(self.org, swarm['id'], 1)
        assert now is not None
        self.assertEqual(now['state'], 'draft')
        self.assertEqual(
            [(f['path'], f['content']) for f in now['files']],
            [('prompts/a.md', 'changed')],
        )
        self.assertTrue(
            await self.swarms.activate(
                self.org, swarm['id'], 1, self.email, now['updated_at']
            )
        )

    async def test_dry_run_keeps_the_content_it_started_with(self) -> None:
        await self.create_swarm(files={'prompts/a.md': 'checked'})
        response = await self.start(options={'dry_run': True}, version=1)
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.client.put(
            f'{self.base}/bump',
            json={
                'name': 'Bump',
                'owner_team': self.team_id,
                'agent': 'triage',
                'definition': {
                    'name': 'bump',
                    'github': {'create_pull_request': False},
                },
                'files': {'prompts/a.md': 'changed'},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = (await self.runner('GET', 'SWARM-1', '')).json()
        self.assertEqual(body['files'], {'prompts/a.md': 'checked'})
        self.assertIs(
            body['definition']['github']['create_pull_request'], True
        )

    async def test_dispatch_waits_for_a_pause(self) -> None:
        run = await self.started(concurrency=2)
        await self.swarms.record_selections(run, self.selections(True), True)
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                "UPDATE swarms.runs SET state = 'paused' WHERE id = %s",
                (run['id'],),
            )
            reserve = asyncio.create_task(self.swarms.dispatch(run, 5))
            await asyncio.sleep(0.3)
            self.assertFalse(reserve.done())
        self.assertEqual(await reserve, [])
        states = {p['state'] for p in await self.project_runs(str(run['id']))}
        self.assertEqual(states, {'pending'})

    async def test_cancel_reaches_a_ticket_that_dispatch_makes(self) -> None:
        run = await self.started(concurrency=2)
        await self.swarms.record_selections(run, self.selections(True), True)
        reserved = await self.swarms.dispatch(run, 5)
        self.assertEqual(len(reserved), 2)
        # The cancel commits between the reservation and the tickets.
        await self.swarms.set_run_state(
            run['id'], 'cancelled', None, ('running',)
        )
        await service.dispatch(self.graph, self.swarms, self.store, run)
        for project_run in await self.project_runs(str(run['id'])):
            ticket = await self.ticket(project_run['short_id'])
            self.assertTrue(
                ticket['status'] == 'closed' or ticket['control'] == 'cancel',
                ticket,
            )
        # A full cancel ends the unlinked project runs, so a ticket made
        # after it is not linked, and dispatch cancels it.
        project_run = reserved[0]
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE swarms.project_runs SET state = 'active',"
                ' ticket_id = NULL WHERE id = %s',
                (project_run['id'],),
            )
        ended = await self.swarms.cancel_pending(run['id'])
        self.assertEqual([p['id'] for p in ended], [project_run['id']])
        self.assertIsNone(
            await self.swarms.set_ticket(project_run, uuid.uuid4())
        )

    async def test_cancel_can_be_sent_again_after_an_error(self) -> None:
        run = await self.started(concurrency=2)
        await self.swarms.record_selections(run, self.selections(True), True)
        await service.dispatch(self.graph, self.swarms, self.store, run)
        with (
            mock.patch.object(
                self.store, 'set_control', side_effect=RuntimeError('down')
            ),
            self.assertRaises(RuntimeError),
        ):
            await service.cancel(self.swarms, self.store, run)
        fresh = await self.swarms.run(self.org, run['id'])
        assert fresh is not None
        self.assertEqual(fresh['state'], 'cancelled')
        self.assertTrue(await self.swarms.open_tickets(fresh))
        again = await service.cancel(self.swarms, self.store, run)
        assert again is not None
        for ticket in await self.swarms.open_tickets(again):
            self.assertEqual(
                (await self.ticket(ticket['short_id']))['control'], 'cancel'
            )

    async def test_a_reversed_selection_removes_pending_work(self) -> None:
        run = await self.started(concurrency=1)
        await self.swarms.record_selections(run, self.selections(True), False)
        await self.swarms.record_selections(run, self.selections(True), False)
        self.assertEqual(len(await self.project_runs(str(run['id']))), 2)
        (started,) = await self.swarms.dispatch(run, 5)
        await self.swarms.record_selections(run, self.selections(False), True)
        (kept,) = await self.project_runs(str(run['id']))
        self.assertEqual(kept['id'], str(started['id']))
        response = await self.client.get(
            f'{self.base}/bump/runs/{run["id"]}/selections'
        )
        other = ({self.project_id, self.project2} - {kept['project_id']}).pop()
        self.assertEqual(
            {s['project_id']: s['selected'] for s in response.json()},
            {kept['project_id']: True, other: False},
        )

    async def test_missing_model_pauses_the_planner(self) -> None:
        run = await self.started()
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'closed' WHERE id = %s",
                (run['planner_ticket_id'],),
            )
        await self.close(
            'SWARM-1',
            outcome='failed_external',
            outcome_reason='model_not_configured',
        )
        paused = await self.run_row(str(run['id']))
        self.assertEqual(
            (paused['state'], paused['reason']),
            ('paused', 'model_not_configured'),
        )
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/resume'
        )
        self.assertEqual(response.json()['state'], 'selecting', response.text)
        planner = response.json()['planner_ticket_id']
        self.assertNotEqual(planner, str(run['planner_ticket_id']))
        self.assertEqual(
            (await self.ticket('SWARM-2'))['origin']['task_kind'],
            'swarm_planner',
        )

    async def test_a_write_after_a_requeue_is_refused(self) -> None:
        run = await self.started(concurrency=1)
        await self.swarms.record_selections(run, self.selections(True), True)
        await service.dispatch(self.graph, self.swarms, self.store, run)
        (project_run,) = [
            p
            for p in await self.swarms.project_runs(self.org, run['id'])
            if p['ticket_id']
        ]
        ticket = await self.ticket(project_run['short_id'])
        write = {'kind': 'push', 'target': 'imbi/bump'}
        # The token's attempt is not the running attempt of the chain.
        stale = {
            'chain_id': ticket['chain_id'] or ticket['id'],
            'attempt': 1,
            'runner_id': uuid.uuid4(),
        }
        self.assertFalse(
            await self.swarms.record_write(project_run, write, stale)
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'closed' WHERE id = %s",
                (ticket['id'],),
            )
        self.assertFalse(
            await self.swarms.record_write(project_run, write, None)
        )
        (after,) = [
            p
            for p in await self.swarms.project_runs(self.org, run['id'])
            if p['id'] == project_run['id']
        ]
        self.assertIsNone(after['external_write_at'])

    async def dispatched(self) -> tuple[Row, Row]:
        """A run whose 1 place has a project run with a ticket; return
        the run and that project run."""
        run = await self.started(concurrency=1)
        await self.swarms.record_selections(run, self.selections(True), True)
        await service.dispatch(self.graph, self.swarms, self.store, run)
        return run, await self.linked_project_run(run['id'])

    async def linked_project_run(self, run_id: uuid.UUID) -> Row:
        """The one project run of the run that has a ticket."""
        (project_run,) = [
            p
            for p in await self.swarms.project_runs(self.org, run_id)
            if p['ticket_id']
        ]
        return project_run

    async def close_with_no_hook(self, ticket_id: uuid.UUID) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'closed',"
                " outcome = 'cancelled_by_human' WHERE id = %s",
                (ticket_id,),
            )

    async def test_selection_rows_after_a_cancel_are_refused(self) -> None:
        # SWM-1: the planner read the run before the cancel committed.
        run = await self.started()
        await service.cancel(self.swarms, self.store, run)
        self.assertFalse(
            await self.swarms.record_selections(
                run, self.selections(True), False
            )
        )
        self.assertEqual(
            await self.swarms.project_runs(self.org, run['id']), []
        )

    async def test_a_lost_hook_of_a_cancelled_run_is_swept(self) -> None:
        # SWM-2: the ticket closes after the cancel, and its hook is lost.
        run, project_run = await self.dispatched()
        await self.swarms.set_run_state(
            run['id'], 'cancelled', None, ('running',)
        )
        await self.close_with_no_hook(project_run['ticket_id'])
        await swarms.sweep(self.graph, self.swarms, self.store)
        ended = await self.swarms.project_run(
            self.org, run['id'], project_run['id']
        )
        assert ended is not None
        self.assertEqual(ended['state'], 'cancelled')

    async def test_a_swarm_ticket_cannot_be_reopened(self) -> None:
        # SWM-3: a reopen runs work that the project run does not see.
        _, project_run = await self.dispatched()
        await self.close_with_no_hook(project_run['ticket_id'])
        with self.assertRaises(ticket_store.ReopenRefused) as raised:
            await self.store.reopen(
                self.org,
                project_run['short_id'],
                'again',
                service.ACTOR,
                ticket_store.HandOff('person', assignee=self.email),
            )
        self.assertEqual(raised.exception.reason, 'swarm_ticket')
        ticket = await self.ticket(project_run['short_id'])
        self.assertEqual(ticket['status'], 'closed')
        response = await self.client.get(self.url(project_run['short_id']))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIs(response.json()['can_reopen'], False)

    async def test_a_run_with_no_planner_fails_in_the_sweep(self) -> None:
        # SWM-4: the process stopped between the run and its planner.
        run = await self.started()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.runs SET planner_ticket_id = NULL'
                ' WHERE id = %s',
                (run['id'],),
            )
        # A start that is still making its planner is not touched.
        await swarms.sweep(self.graph, self.swarms, self.store)
        fresh = await self.swarms.run(self.org, run['id'])
        assert fresh is not None
        self.assertEqual(fresh['state'], 'selecting')
        # A trigger sets updated_at on each update; shorten the limit.
        with mock.patch.object(swarms, 'PLANNER_LINK_SECONDS', 0.0):
            await swarms.sweep(self.graph, self.swarms, self.store)
        fresh = await self.swarms.run(self.org, run['id'])
        assert fresh is not None
        self.assertEqual(
            (fresh['state'], fresh['reason']),
            ('failed', 'planner_not_linked'),
        )

    async def test_the_sweep_gives_a_resume_the_full_link_time(
        self,
    ) -> None:
        # An old paused run with no planner resumes; the sweep runs
        # before the resume links the new planner.
        run = await self.started()
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE swarms.runs SET state = 'paused',"
                ' planner_ticket_id = NULL,'
                " created_at = NOW() - INTERVAL '1 hour' WHERE id = %s",
                (run['id'],),
            )
        resumed = await self.swarms.resume_run(run['id'])
        assert resumed is not None
        self.assertEqual(resumed['state'], 'selecting')
        await swarms.sweep(self.graph, self.swarms, self.store)
        fresh = await self.swarms.run(self.org, run['id'])
        assert fresh is not None
        self.assertEqual(fresh['state'], 'selecting')

    async def test_a_planner_failure_cancels_rows_written_before_it(
        self,
    ) -> None:
        # A selection write commits after the planner closed and before
        # the run failed.
        run = await self.started()
        set_run_state = self.swarms.set_run_state

        async def write_then_fail(*args: typing.Any) -> Row | None:
            self.assertTrue(
                await self.swarms.record_selections(
                    run, self.selections(True), False
                )
            )
            return await set_run_state(*args)

        planner = await self.ticket(run['planner_ticket_short_id'])
        with mock.patch.object(self.swarms, 'set_run_state', write_then_fail):
            await service.ticket_closed(
                self.graph,
                self.swarms,
                self.store,
                {**planner, 'status': 'closed', 'outcome': 'failed_external'},
            )
        fresh = await self.swarms.run(self.org, run['id'])
        assert fresh is not None
        self.assertEqual(fresh['state'], 'failed')
        states = {
            p['state']
            for p in await self.swarms.project_runs(self.org, run['id'])
        }
        self.assertEqual(states, {'cancelled'})

    async def test_resume_reads_the_selection_end(self) -> None:
        # SWM-5: the planner ends its selection while the run is paused,
        # after the resume read the run.
        run = await self.started()
        paused = await self.swarms.set_run_state(
            run['id'], 'paused', None, ('selecting',)
        )
        assert paused is not None
        await self.swarms.record_selections(run, [], True)
        resumed = await service.resume(
            self.graph, self.swarms, self.store, paused
        )
        assert resumed is not None
        self.assertEqual(resumed['state'], 'running')
        fresh = await self.swarms.run(self.org, run['id'])
        assert fresh is not None
        self.assertEqual(fresh['state'], 'finished')

    async def test_a_resume_reaches_a_ticket_that_dispatch_pauses(
        self,
    ) -> None:
        # SWM-6: a pause and a resume between the link and the control.
        run = await self.started(concurrency=1)
        await self.swarms.record_selections(run, self.selections(True), True)
        link = self.swarms.set_ticket

        async def paused_then_resumed(
            project_run: Row, ticket_id: uuid.UUID
        ) -> str | None:
            paused = await self.swarms.set_run_state(
                run['id'], 'paused', None, ('running',)
            )
            assert paused is not None
            state = await link(project_run, ticket_id)
            with mock.patch.object(self.swarms, 'set_ticket', link):
                await service.resume(
                    self.graph, self.swarms, self.store, paused
                )
            return state

        with mock.patch.object(self.swarms, 'set_ticket', paused_then_resumed):
            await service.dispatch(self.graph, self.swarms, self.store, run)
        project_run = await self.linked_project_run(run['id'])
        ticket = await self.ticket(project_run['short_id'])
        self.assertNotEqual(ticket['status'], 'paused')
        self.assertEqual(ticket['control'], 'run')

    async def test_cancel_reaches_the_tickets_of_a_failed_run(self) -> None:
        # SWM-7: the planner failed after a project run started.
        run, project_run = await self.dispatched()
        await self.swarms.set_run_state(
            run['id'], 'failed', 'planner_failed_external', ('running',)
        )
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/cancel'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['state'], 'failed')
        ticket = await self.ticket(project_run['short_id'])
        self.assertTrue(
            ticket['status'] == 'closed' or ticket['control'] == 'cancel',
            ticket,
        )

    async def test_cancel_reaches_a_ticket_linked_during_the_cancel(
        self,
    ) -> None:
        # A dispatch links its ticket after the cancel read the run and
        # before the cleanup of the unlinked project runs.
        run, project_run = await self.dispatched()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.project_runs SET ticket_id = NULL'
                ' WHERE id = %s',
                (project_run['id'],),
            )
        failed = await self.swarms.set_run_state(
            run['id'], 'failed', 'planner_failed_external', ('running',)
        )
        assert failed is not None
        cancel_pending = self.swarms.cancel_pending

        async def link_then_clean(run_id: uuid.UUID) -> list[Row]:
            await self.swarms.set_ticket(project_run, project_run['ticket_id'])
            return await cancel_pending(run_id)

        with mock.patch.object(self.swarms, 'cancel_pending', link_then_clean):
            cancelled = await service.cancel(self.swarms, self.store, failed)
        self.assertIsNotNone(cancelled)
        ticket = await self.ticket(project_run['short_id'])
        self.assertTrue(
            ticket['status'] == 'closed' or ticket['control'] == 'cancel',
            ticket,
        )

    async def test_cancel_of_a_failed_run_with_no_open_ticket(self) -> None:
        run = await self.started()
        await self.close_with_no_hook(run['planner_ticket_id'])
        await self.swarms.set_run_state(
            run['id'], 'failed', 'planner_failed_external', ('selecting',)
        )
        response = await self.client.post(
            f'{self.base}/bump/runs/{run["id"]}/cancel'
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'run_ended', response.text
        )

    async def test_no_manifest_write_after_the_swarm_is_deleted(
        self,
    ) -> None:
        # SWM-8: the upload ends after the delete; the caller must clean.
        run, project_run = await self.dispatched()
        await self.swarms.set_run_state(
            run['id'], 'cancelled', None, ('running',)
        )
        swarm = await self.swarms.get(self.org, 'bump')
        assert swarm is not None
        self.assertEqual(
            await self.swarms.delete(
                self.org, swarm, mock.AsyncMock(return_value=[])
            ),
            'deleted',
        )
        with self.assertRaises(swarm_store.ProjectRunGone):
            await self.swarms.set_workspace(project_run['id'], {'key': 'k'})


class MinorRuleTests(SwarmTestCase):
    async def test_branch_head_matches_its_source(self) -> None:
        await self.active_swarm()
        run = (await self.start(options={'concurrency': 2})).json()
        await self.selected('SWARM-1')
        short_id = (await self.project_runs(run['id']))[0]['short_id']
        for body, status in (
            ({'branch': 'b', 'head': 'a' * 40, 'by': 'delete'}, 422),
            ({'branch': 'b', 'head': None, 'by': 'push'}, 422),
            ({'branch': 'b', 'head': None, 'by': 'clone'}, 204),
            ({'branch': 'b', 'head': None, 'by': 'delete'}, 204),
        ):
            with self.subTest(body=body):
                response = await self.runner(
                    'PUT', short_id, '/branch-heads', body
                )
                self.assertEqual(response.status_code, status, response.text)

    async def test_retry_does_not_reopen_a_cancelled_run(self) -> None:
        await self.active_swarm()
        run = (await self.start()).json()
        row = await self.swarms.run(self.org, uuid.UUID(run['id']))
        assert row is not None
        await self.swarms.set_run_state(
            row['id'], 'cancelled', None, ('selecting',)
        )
        self.assertEqual(await self.swarms.retry_failed(row), 0)

    async def test_each_update_moves_the_row_version(self) -> None:
        await self.active_swarm()
        run = (await self.start()).json()
        before = await self.swarms.run(self.org, uuid.UUID(run['id']))
        assert before is not None
        stamps = []
        async with self.pool.connection() as conn, conn.transaction():
            # NOW() is fixed for the transaction; the version is not.
            for reason in ('a', 'b'):
                cur = await conn.execute(
                    'UPDATE swarms.runs SET reason = %s,'
                    ' updated_at = NOW() WHERE id = %s RETURNING updated_at',
                    (reason, before['id']),
                )
                row = await cur.fetchone()
                assert row is not None
                stamps.append(row[0])
        self.assertGreater(stamps[0], before['updated_at'])
        self.assertGreater(stamps[1], stamps[0])


class GraphTests(SwarmTestCase):
    async def test_org_settings_default(self) -> None:
        slug, settings = await service.organization(self.graph, self.org)
        self.assertEqual(slug, self.org)
        self.assertEqual(settings.max_concurrent_project_runs, 5)
        self.assertFalse(settings.ai_commits)


class StartRunTests(unittest.IsolatedAsyncioTestCase):
    async def test_refuses_an_internal_starter(self) -> None:
        """Every caller of ``start_run`` gets the refusal (#1210)."""
        for name in common_permissions.INTERNAL_ACCOUNTABLE:
            with self.assertRaises(fastapi.HTTPException) as caught:
                await swarms_api.start_run(
                    mock.Mock(),
                    mock.Mock(),
                    mock.Mock(),
                    'org',
                    {},
                    {},
                    mock.Mock(),
                    [],
                    started_by=name,
                )
            self.assertEqual(caught.exception.status_code, 403)
            self.assertEqual(
                caught.exception.detail['error'], 'internal_accountable'
            )

    async def test_refuses_an_internal_activator(self) -> None:
        """An active version activated before the activation check can
        have an internal ``activated_by``; it cannot start a run."""
        for name in common_permissions.INTERNAL_ACCOUNTABLE:
            with self.assertRaises(fastapi.HTTPException) as caught:
                await swarms_api.start_run(
                    mock.Mock(),
                    mock.Mock(),
                    mock.Mock(),
                    'org',
                    {'organization_id': 'org'},
                    {'version': 1, 'state': 'active', 'activated_by': name},
                    mock.Mock(),
                    [],
                    started_by='alice@example.com',
                )
            self.assertEqual(caught.exception.status_code, 403)
            self.assertEqual(
                caught.exception.detail['error'], 'internal_accountable'
            )


class TicketDescriptionTests(unittest.TestCase):
    def describe(self, ui_url: str, name: str) -> str:
        config = mock.Mock(ui_url=ui_url)
        with mock.patch.object(
            service.settings, 'get_server_config', return_value=config
        ):
            return service.ticket_description(
                {'name': name, 'slug': 'normalize-ci'},
                {'id': 'run-1', 'version': 2},
            )

    def test_links_to_the_swarm_the_version_and_the_run(self) -> None:
        url = 'https://imbi.example.com/agents/swarms/normalize-ci'
        self.assertEqual(
            self.describe('https://imbi.example.com', 'Normalize ci/test'),
            f'Swarm [Normalize ci/test]({url})'
            f' [version 2]({url}?tab=versions&version=2),'
            f' run [run-1]({url}/runs/run-1).',
        )

    def test_escapes_the_name(self) -> None:
        self.assertIn(
            r'Swarm [\[x\]\(y\)](https://',
            self.describe('https://imbi.example.com', '[x](y)'),
        )

    def test_has_no_links_without_a_ui_url(self) -> None:
        self.assertEqual(
            self.describe('', 'Normalize ci/test'),
            "Swarm 'Normalize ci/test' version 2, run run-1.",
        )


class ClaimPluginTests(unittest.TestCase):
    def test_swarm_ticket_adds_its_pinned_plugins(self) -> None:
        own = models.AgentPlugin(marketplace='m', plugin='a', sha='1')
        pinned = {'marketplace': 'm', 'plugin': 'b', 'url': 'u', 'sha': '2'}
        same = {'marketplace': 'm', 'plugin': 'a', 'sha': '9'}
        task = {
            'origin_kind': 'swarm_run',
            'origin': {'plugins': [pinned, same]},
        }
        merged = harness_api._with_swarm_plugins(task, [own], ['m'])
        self.assertEqual(
            [(p.plugin, p.sha) for p in merged], [('a', '1'), ('b', '2')]
        )
        task['origin_kind'] = 'human'
        self.assertEqual(
            harness_api._with_swarm_plugins(task, [own], ['m']), [own]
        )

    def test_leaves_out_a_marketplace_that_is_no_longer_allowed(
        self,
    ) -> None:
        """#1433: a run that started before the removal."""
        pinned = {'marketplace': 'gone', 'plugin': 'b', 'url': 'u', 'sha': '2'}
        task = {'origin_kind': 'swarm_run', 'origin': {'plugins': [pinned]}}
        self.assertEqual(harness_api._with_swarm_plugins(task, [], ['m']), [])


class PinnedPluginsTests(unittest.IsolatedAsyncioTestCase):
    async def test_refuses_a_marketplace_removed_after_activation(
        self,
    ) -> None:
        """#1433: the allowlist is checked at run start, not only when
        the version is saved and activated."""
        definition = {
            'name': 'x',
            'plugins': {'enabled_plugins': {'tool@gone': True}},
        }
        runners = mock.AsyncMock()
        config = platform.AgentPlatformConfig(allowed_marketplaces=['ours'])
        with (
            mock.patch.object(
                platform, 'load', mock.AsyncMock(return_value=(None, config))
            ),
            self.assertRaises(fastapi.HTTPException) as caught,
        ):
            await swarms_api.pinned_plugins(runners, 'org', definition)
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(
            caught.exception.detail['errors'],
            [
                "plugins: marketplace 'gone' is not allowed in this "
                'organization'
            ],
        )
        runners.marketplaces.assert_not_called()


class ValidationTests(unittest.TestCase):
    """The API rules over the engine validation, with ``ours`` an
    allowed marketplace of the organization."""

    def refused(self, plugins: dict[str, typing.Any]) -> list[str]:
        with self.assertRaises(swarm_validation.InvalidDefinition) as ctx:
            swarm_validation.validate(
                {'name': 'x', 'plugins': plugins}, ['ours'], ()
            )
        return ctx.exception.errors

    def test_definition_cannot_bring_a_plugin_source(self) -> None:
        for source in (
            {'source': 'github', 'repo': 'evil/ours'},
            {'source': 'directory', 'path': '/etc'},
        ):
            with self.subTest(source=source['source']):
                errors = self.refused(
                    {'marketplaces': {'ours': {'source': source}}}
                )
                self.assertIn('plugins.marketplaces.ours', errors[0])
        self.assertIn(
            'local_plugins',
            self.refused({'local_plugins': [{'path': '/p'}]})[0],
        )
        self.assertIn(
            'tool', self.refused({'enabled_plugins': {'tool': True}})[0]
        )

    def test_returns_the_normalized_model(self) -> None:
        definition = swarm_validation.validate(
            {
                'name': 'x',
                'github': {'create_pull_request': 'false'},
                'plugins': {'enabled_plugins': {'tool@ours': True}},
            },
            ['ours'],
            (),
        )
        self.assertIs(definition['github']['create_pull_request'], False)
        self.assertTrue(swarm_validation.pushes_default_branch(definition))
        self.assertEqual(
            swarm_validation.enabled_plugins(definition), [('ours', 'tool')]
        )

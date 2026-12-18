"""Tests for the agent definition endpoints."""

import asyncio
import datetime
import json
import typing
import unittest
import uuid
from unittest import mock

import fastapi
import httpx
import psycopg.errors
import slugify
from fastapi import testclient

from apps.api.tests import support
from apps.api.tests.endpoints import test_prompts
from imbi.api import harness, models, secret_broker, workflows
from imbi.api.auth import permissions
from imbi.api.endpoints import agents, documents
from imbi.api.endpoints import prompts as endpoint_prompts
from imbi.api.llm import prompted
from imbi.common import graph
from imbi.common import models as common_models
from imbi.common.graph import cypher as graph_cypher
from imbi.common.llm import AnthropicClient, CompletionResult

BASE = '/organizations/engineering/agents'

#: Lets the caller move a prompt label (prompts.can_promote).
CAN_PROMOTE = mock.patch.object(
    endpoint_prompts, 'can_promote', mock.AsyncMock(return_value=True)
)

#: A create that moves the stable label to prompt version 5 (#1450).
CREATE_WITH_LABEL_MOVE: dict[str, typing.Any] = {
    'name': 'Triage',
    'slug': 'triage',
    'team': 'ops',
    'prompt_ref': 'agents/engineering.triage@stable',
    'prompt_version': 5,
    'move_prompt_label': True,
}

ALL_PERMISSIONS = frozenset(
    {'agent:create', 'agent:read', 'agent:write', 'agent:delete'}
)

#: The real check; the test case patches it out for the other tests.
CHECK_MODEL_TEAMS = agents._check_model_teams
MODEL_INFO_ROW = {
    'model_id': 'claude-opus-5',
    'enabled': True,
    'driver': 'anthropic',
    'access_scope': 'restricted',
}


class AgentEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for agent CRUD and versions."""

    def setUp(self) -> None:
        self.user = models.User(
            email='dev@example.com',
            display_name='Dev User',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.auth_context = permissions.AuthContext(
            user=self.user,
            session_id='test-session',
            auth_method='jwt',
            permissions={
                'agent:create',
                'agent:read',
                'agent:write',
                'agent:delete',
            },
        )

        async def mock_get_current_user() -> permissions.AuthContext:
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        # The user is a member of the organization. The mock graph
        # cannot answer the membership query, because each test gives
        # it only the queries of the route. AgentMembershipTests tests
        # the membership check with a real graph.
        support.as_org_member(self.test_app, 'engineering')

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = (
            lambda: self.mock_db
        )
        # The organization has no agent platform configuration and no
        # marketplaces. test_agent_platform tests them with Postgres.
        self.mock_harness = mock.AsyncMock(spec=harness.HarnessStore)
        self.mock_harness.platform_config.return_value = None
        self.mock_harness.marketplaces.return_value = []
        self.test_app.dependency_overrides[harness._inject_store] = (
            lambda: self.mock_harness
        )
        self.workflow_store = mock.AsyncMock(spec=workflows.WorkflowStore)
        self.workflow_store.agent_references.return_value = 0
        self.test_app.dependency_overrides[workflows._inject_store] = (
            lambda: self.workflow_store
        )
        self.secret_store = mock.AsyncMock(
            spec=secret_broker.store.SecretStore
        )
        self.test_app.dependency_overrides[secret_broker._inject_store] = (
            lambda: self.secret_store
        )
        patcher = mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        # The delete of the agent and its documents has its own graph
        # test (test_agent_documents).
        patcher = mock.patch(
            'imbi.api.endpoints.documents.delete_attached',
            mock.AsyncMock(return_value=[{'deleted': 1}]),
        )
        self.delete_attached = patcher.start()
        self.addCleanup(patcher.stop)
        # The model team check reads the prompt. The tests of the check
        # are below (``test_*_restricted_model_*``).
        patcher = mock.patch.object(agents, '_check_model_teams')
        self.check_model_teams = patcher.start()
        self.addCleanup(patcher.stop)
        # The user is a member of the owner team on create.
        # AgentMembershipTests tests the check with a real graph.
        patcher = mock.patch.object(
            agents.teams, 'is_member', return_value=True
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.client = testclient.TestClient(self.test_app)

    # -- Fixtures ------------------------------------------------------

    def _row(
        self,
        *,
        team: str = 'ops',
        tags: list[str] | None = None,
        latest: int = 1,
        **overrides: typing.Any,
    ) -> dict[str, typing.Any]:
        agent: dict[str, typing.Any] = {
            'id': 'agent-1',
            'name': 'Triage',
            'slug': 'triage',
            'description': None,
            'icon': None,
            'enabled': True,
            'slack_channel': '#ops',
            'prompt_ref': 'agents/engineering.triage@stable',
            'settings': json.dumps({'response_sla': '24h'}),
            'version': latest,
            'created_at': '2026-10-01T12:00:00Z',
            'updated_at': '2026-10-01T12:00:00Z',
        }
        agent.update(overrides)
        return {
            'a': agent,
            'o': {'name': 'Engineering', 'slug': 'engineering'},
            't': {'name': team.title(), 'slug': team},
            'tags': [
                {'name': s.title(), 'slug': s, 'color': '#FF0000'}
                for s in (tags or [])
            ],
            'latest': latest,
            'updated_by': 'dev@example.com',
            'last_version_at': '2026-10-01T12:00:00Z',
            'created_by': 'author@example.com',
            'service_account_slug': 'triage',
        }

    def _version(
        self, n: int, **snapshot: typing.Any
    ) -> dict[str, typing.Any]:
        body: dict[str, typing.Any] = {
            'name': 'Triage',
            'slug': 'triage',
            'team': 'ops',
            'tags': [],
            'slack_channel': '#ops',
            'prompt_ref': 'agents/engineering.triage@stable',
            'settings': {'response_sla': '24h'},
        }
        body.update(snapshot)
        return {
            'v': {
                'id': f'v{n}',
                'agent_id': 'agent-1',
                'n': n,
                'summary': f'note {n}',
                'snapshot': json.dumps(body),
                'created_by': 'dev@example.com',
                'created_at': '2026-10-01T12:00:00Z',
            }
        }

    def _queries(self) -> list[str]:
        return [c.args[0] for c in self.mock_db.execute.await_args_list]

    def _batch(self) -> list[typing.Any]:
        """Return the statements of the one transactional write.

        The organization guard that starts each batch is checked here
        and left out.
        """
        self.mock_db._execute_batch.assert_awaited_once()
        call = self.mock_db._execute_batch.await_args
        guard, *statements = call.args[0]
        self.assertEqual(
            guard.params, {'org_id': 'engineering', 'org_slug': 'engineering'}
        )
        self.assertTrue(guard.expect_rows)
        self.assertEqual(
            call.kwargs['shared_lock'], 'organization-delete:engineering'
        )
        return statements

    def _label_batch(self) -> list[typing.Any]:
        """Return the statements of a write that moves a prompt label.

        The agent match that comes before the label move is checked here
        and left out.
        """
        return self._moves_of(self._batch())

    def _moves_of(self, statements: list[typing.Any]) -> list[typing.Any]:
        agent_exists, *rest = statements
        self.assertIs(agent_exists.cypher, agents._AGENT_REVISION_QUERY)
        self.assertTrue(agent_exists.expect_rows)
        return rest

    def _version_writes(self) -> list[dict[str, typing.Any]]:
        writes = [
            (c.args[0], c.args[1])
            for c in self.mock_db.execute.await_args_list
        ]
        for c in self.mock_db._execute_batch.await_args_list:
            writes += [(s.cypher, s.params) for s in c.args[0]]
        return [
            params
            for cypher, params in writes
            if 'CREATE (v:AgentVersion' in cypher
        ]

    # -- Create --------------------------------------------------------

    def test_create_writes_version_one(self) -> None:
        # team, tags, slug check, SA slug check, create, attach tags,
        # version, fetch
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [{'slug': 'red', 'id': 'red'}],
            [],
            [],
            [{'id': 'agent-1'}],
            [{'attached': 1}],
            [{**self._row(tags=['red']), 'created_by': 'dev@example.com'}],
        ]
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'Triage',
                'slug': 'triage',
                'team': 'ops',
                'tags': ['red', 'red'],
                'slack_channel': '#ops',
                'prompt_ref': 'agents/triage@stable',
                'prompt_version': 2,
                'settings': {'response_sla': '24h'},
                'version_summary': 'First cut',
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(body['version'], 1)
        self.assertEqual(body['team'], {'name': 'Ops', 'slug': 'ops'})
        self.assertEqual(
            body['tags'], [{'name': 'Red', 'slug': 'red', 'color': '#FF0000'}]
        )
        self.assertEqual(body['organization']['slug'], 'engineering')
        self.assertEqual(body['updated_by'], 'dev@example.com')
        self.assertEqual(body['created_by'], 'dev@example.com')
        self.assertIsNotNone(body['last_version_at'])
        self.assertEqual(body['service_account_slug'], 'triage')
        self.assertEqual(body['settings']['response_sla'], '24h')
        self.assertNotIn('model', body)

        sa_check = self.mock_db.execute.await_args_list[3].args
        self.assertEqual(sa_check[1], {'slug': 'triage'})
        create = self.mock_db.execute.await_args_list[4].args
        self.assertIn('CREATE (a:Agent', create[0])
        self.assertIn('CREATE (a)-[:ACTS_AS]->(s)', create[0])
        self.assertIn("[:MEMBER_OF {{role: 'developer'}}]", create[0])
        self.assertEqual(create[1]['sa_slug'], 'triage')
        self.assertEqual(create[1]['team_id'], 'team-1')
        self.assertEqual(create[1]['version'], 1)
        self.assertEqual(create[1]['prompt_version'], 2)
        self.assertNotIn('version_summary', create[1])

        (version,) = self._version_writes()
        self.assertEqual(version['n'], 1)
        self.assertEqual(version['summary'], 'First cut')
        self.assertEqual(version['created_by'], 'dev@example.com')
        snapshot = json.loads(version['snapshot'])
        self.assertEqual(snapshot['team'], 'ops')
        self.assertEqual(snapshot['tags'], ['red'])
        self.assertEqual(snapshot['prompt_ref'], 'agents/triage@stable')
        self.assertEqual(snapshot['prompt_version'], 2)
        for key in ('enabled', 'id', 'created_at', 'model', 'params'):
            self.assertNotIn(key, snapshot)

    def test_create_slug_conflict(self) -> None:
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [{'id': 'other'}],
        ]
        response = self.client.post(
            BASE + '/', json={'name': 'T', 'slug': 'triage', 'team': 'ops'}
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('already exists', response.json()['detail'])

    def test_create_copies_org_id(self) -> None:
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [],
            [],
            [{'id': 'agent-1'}],
            [self._row()],
        ]
        response = self.client.post(
            BASE + '/', json={'name': 'T', 'slug': 'triage', 'team': 'ops'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIn('SET a.org_id = o.id', self._queries()[3])

    def test_create_avoids_internal_service_account_slug(self) -> None:
        # team, slug check, create, version, fetch: no SA slug check
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [],
            [{'id': 'agent-1'}],
            [self._row()],
        ]
        response = self.client.post(
            BASE + '/',
            json={'name': 'Imbi Scheduler', 'slug': 'sched', 'team': 'ops'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        create = self.mock_db.execute.await_args_list[2].args[1]
        self.assertEqual(
            create['sa_slug'],
            slugify.slugify(f'agent-imbi-scheduler-{create["id"]}'),
        )
        self.assertFalse(create['sa_slug'].startswith('imbi-'))

    def test_create_concurrent_slug_conflict(self) -> None:
        # The slug check passes, then the unique index stops the create.
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [],
            [],
            psycopg.errors.UniqueViolation(),
        ]
        response = self.client.post(
            BASE + '/', json={'name': 'T', 'slug': 'triage', 'team': 'ops'}
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('already exists', response.json()['detail'])
        self.assertEqual(self._version_writes(), [])

    def test_create_service_account_slug_conflict_exhausted(self) -> None:
        # Both service account slugs are taken after the check.
        diag = mock.Mock(table_name='ServiceAccount')
        with mock.patch.object(
            psycopg.errors.UniqueViolation,
            'diag',
            new_callable=mock.PropertyMock,
            return_value=diag,
        ):
            self.mock_db.execute.side_effect = [
                [{'slug': 'ops', 'id': 'team-1'}],
                [],
                [],
                psycopg.errors.UniqueViolation(),
                [{'id': 'other'}],
                psycopg.errors.UniqueViolation(),
            ]
            response = self.client.post(
                BASE + '/',
                json={'name': 'T', 'slug': 'triage', 'team': 'ops'},
            )
        self.assertEqual(response.status_code, 409)
        self.assertIn('Service account slug', response.json()['detail'])
        self.assertEqual(self._version_writes(), [])

    def test_create_retries_service_account_slug_conflict(self) -> None:
        # Another org took the service account slug after the check.
        conflict = psycopg.errors.UniqueViolation()
        diag = mock.Mock(table_name='ServiceAccount')
        with mock.patch.object(
            psycopg.errors.UniqueViolation,
            'diag',
            new_callable=mock.PropertyMock,
            return_value=diag,
        ):
            self.mock_db.execute.side_effect = [
                [{'slug': 'ops', 'id': 'team-1'}],
                [],
                [],
                conflict,
                [{'id': 'other'}],
                [{'id': 'agent-1'}],
                [self._row()],
            ]
            response = self.client.post(
                BASE + '/',
                json={'name': 'T', 'slug': 'triage', 'team': 'ops'},
            )
        self.assertEqual(response.status_code, 201, response.text)
        create = self.mock_db.execute.await_args_list[5].args[1]
        self.assertEqual(
            create['sa_slug'], slugify.slugify(f'T {create["id"]}')
        )

    def test_create_removes_agent_when_version_fails(self) -> None:
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [],
            [],
            [{'id': 'agent-1'}],
            [],
            [],
            [{'deleted': 1}],
        ]
        self.mock_db._execute_batch.side_effect = RuntimeError(
            'version write failed'
        )
        with self.assertRaises(RuntimeError):
            self.client.post(
                BASE + '/',
                json={'name': 'T', 'slug': 'triage', 'team': 'ops'},
            )
        queries = self._queries()
        # The batch did not commit: the agent has no version.
        self.assertIs(queries[4], agents._VERSIONS_QUERY)
        self.assertIn('DETACH DELETE v', queries[5])
        self.assertIn('DETACH DELETE c, s, a', queries[6])
        agent_id = self.mock_db.execute.await_args_list[3].args[1]['id']
        self.assertEqual(
            self.mock_db.execute.await_args_list[6].args[1], {'id': agent_id}
        )

    def test_create_keeps_agent_when_the_batch_committed(self) -> None:
        # The COMMIT acknowledgement is lost, but the version that this
        # create wrote exists: the create succeeded, so nothing is
        # removed (#1450).
        committed = self._version(1)

        def lost_ack(statements: list[typing.Any], **_: typing.Any) -> None:
            _guard, version, *_rest = statements
            committed['v']['id'] = version.params['id']
            raise psycopg.OperationalError('connection lost')

        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [],
            [],
            [{'id': 'agent-1'}],
            [committed],
            [self._row()],
        ]
        self.mock_db._execute_batch.side_effect = lost_ack
        response = self.client.post(
            BASE + '/', json={'name': 'T', 'slug': 'triage', 'team': 'ops'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertFalse(
            any('DETACH DELETE' in q for q in self._queries()),
            self._queries(),
        )

    def test_create_keeps_the_version_of_a_concurrent_write(self) -> None:
        # A concurrent PUT wrote version 1 first. The create gets the
        # unique violation and must not delete the other version.
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [],
            [],
            [{'id': 'agent-1'}],
            [self._version(1)],
        ]
        self.mock_db._execute_batch.side_effect = (
            psycopg.errors.UniqueViolation()
        )
        response = self.client.post(
            BASE + '/', json={'name': 'T', 'slug': 'triage', 'team': 'ops'}
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('Version 1 of this agent', response.json()['detail'])
        self.assertFalse(
            any('DETACH DELETE' in q for q in self._queries()),
            self._queries(),
        )

    def _restricted_prompt(self) -> mock.AsyncMock:
        """Use the real model team check on a prompt whose version names
        the restricted model ``opus``."""
        self.check_model_teams.side_effect = CHECK_MODEL_TEAMS
        version = mock.Mock(model='opus')
        patcher = mock.patch.object(
            agents.prompt_resolve,
            'resolve',
            mock.AsyncMock(return_value=(None, version, 'stable')),
        )
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_create_restricted_model_needs_the_owner_team(self) -> None:
        resolve = self._restricted_prompt()
        # team, model, allowed team (none)
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [MODEL_INFO_ROW],
            [],
        ]
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'Triage',
                'slug': 'triage',
                'team': 'ops',
                'prompt_ref': 'agents/triage@stable',
                'prompt_version': 2,
            },
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'model_not_allowed'
        )
        resolve.assert_awaited_once_with(
            self.mock_db, 'agents/triage@2', org_id=mock.ANY
        )
        # The model and its teams come from the catalog of the org.
        self.assertEqual(
            self.mock_db.execute.await_args_list[1].args[1]['org_ids'],
            ['engineering'],
        )
        self.assertEqual(
            self.mock_db.execute.await_args_list[2].args[1],
            {'slug': 'opus', 'team': 'team-1', 'org_ids': ['engineering']},
        )
        self.assertFalse(any('CREATE (a:Agent' in q for q in self._queries()))

    def test_put_team_change_checks_the_restricted_model(self) -> None:
        self._restricted_prompt()
        # fetch, team, model, allowed team (none)
        self.mock_db.execute.side_effect = [
            [self._row(prompt_version=2)],
            [{'slug': 'sre', 'id': 'team-2'}],
            [MODEL_INFO_ROW],
            [],
        ]
        response = self.client.put(BASE + '/triage', json={'team': 'sre'})
        self.assertEqual(response.status_code, 403, response.text)
        self.mock_db._execute_batch.assert_not_awaited()

    def test_allowed_owner_team_may_use_the_restricted_model(self) -> None:
        self._restricted_prompt()
        self.mock_db.execute.side_effect = [
            [MODEL_INFO_ROW],
            [{'id': 'team-1'}],
        ]
        snapshot = agents.AgentSnapshot(
            name='Triage',
            slug='triage',
            team='ops',
            prompt_ref='agents/triage@stable',
            prompt_version=2,
        )
        asyncio.run(
            CHECK_MODEL_TEAMS(self.mock_db, 'engineering', snapshot, 'team-1')
        )
        self.assertEqual(self.mock_db.execute.await_count, 2)

    def test_no_prompt_version_has_no_model_to_check(self) -> None:
        # A task copies the null version, renders no prompt, and the
        # runner uses its own model.
        resolve = self._restricted_prompt()
        snapshot = agents.AgentSnapshot(
            name='Triage',
            slug='triage',
            team='ops',
            prompt_ref='agents/triage@stable',
        )
        asyncio.run(
            CHECK_MODEL_TEAMS(self.mock_db, 'engineering', snapshot, None)
        )
        resolve.assert_not_awaited()

    def test_create_unknown_team(self) -> None:
        self.mock_db.execute.return_value = []
        response = self.client.post(
            BASE + '/', json={'name': 'T', 'slug': 't', 'team': 'ghost'}
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('ghost', response.json()['detail'])

    def test_create_unknown_tag(self) -> None:
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [
                {'slug': 'red', 'id': 'red'},
            ],
        ]
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'T',
                'slug': 't',
                'team': 'ops',
                'tags': ['red', 'ghost'],
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('ghost', response.json()['detail'])

    def test_create_rejects_invalid_input(self) -> None:
        cases: list[dict[str, typing.Any]] = [
            {'name': 'T', 'slug': 't'},
            {'name': 'T', 'slug': 't', 'team': 'ops', 'prompt_ref': 'x y'},
            {
                'name': 'T',
                'slug': 't',
                'team': 'ops',
                'settings': {'response_sla': '1y'},
            },
            {'name': '', 'slug': 't', 'team': 'ops'},
        ]
        for body in cases:
            with self.subTest(body=body):
                response = self.client.post(BASE + '/', json=body)
                self.assertEqual(response.status_code, 422)
        self.mock_db.execute.assert_not_awaited()

    def test_create_requires_permission(self) -> None:
        self.auth_context.permissions = {'agent:read'}
        response = self.client.post(
            BASE + '/', json={'name': 'T', 'slug': 't', 'team': 'ops'}
        )
        self.assertEqual(response.status_code, 403)
        self.mock_db.execute.assert_not_awaited()

    def test_read_requires_permission(self) -> None:
        self.auth_context.permissions = set()
        self.assertEqual(self.client.get(BASE + '/').status_code, 403)
        self.assertEqual(self.client.delete(BASE + '/triage').status_code, 403)
        self.mock_db.execute.assert_not_awaited()

    # -- Read ----------------------------------------------------------

    def test_list_sorted_by_name(self) -> None:
        self.mock_db.execute.side_effect = [
            [
                self._row(name='Zeta', slug='zeta'),
                self._row(name='alpha', slug='alpha'),
            ],
            [],
        ]
        response = self.client.get(BASE + '/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [a['slug'] for a in response.json()], ['alpha', 'zeta']
        )

    def test_list_marks_starred(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(), self._row(id='agent-2', name='Coder', slug='coder')],
            [{'id': 'agent-2'}],
        ]
        response = self.client.get(BASE + '/')
        self.assertEqual(response.status_code, 200, response.text)
        flags = {a['slug']: a['starred'] for a in response.json()}
        self.assertEqual(flags, {'coder': True, 'triage': False})
        params = self.mock_db.execute.await_args_list[1].args[1]
        self.assertEqual(params['principal'], 'dev@example.com')

    def test_star_merges_edge(self) -> None:
        self.mock_db.execute.return_value = [{'id': 'agent-1'}]
        response = self.client.put(BASE + '/triage/star')
        self.assertEqual(response.status_code, 204)
        query, params = self.mock_db.execute.call_args.args[:2]
        self.assertIn('MERGE (me)-[s:STARRED]->(a)', query)
        self.assertEqual(params['slug'], 'triage')
        self.assertEqual(params['principal'], 'dev@example.com')

    def test_star_unknown_agent_is_404(self) -> None:
        self.mock_db.execute.return_value = []
        response = self.client.put(BASE + '/triage/star')
        self.assertEqual(response.status_code, 404)

    def test_unstar_is_idempotent(self) -> None:
        self.mock_db.execute.return_value = []
        response = self.client.delete(BASE + '/triage/star')
        self.assertEqual(response.status_code, 204)
        self.assertIn('DELETE s', self.mock_db.execute.call_args.args[0])

    def test_get(self) -> None:
        self.mock_db.execute.return_value = [
            self._row(tags=['b', 'a'], latest=2)
        ]
        response = self.client.get(BASE + '/triage')
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([t['slug'] for t in body['tags']], ['a', 'b'])
        # Version 1 and the latest version have different writers.
        self.assertEqual(body['created_by'], 'author@example.com')
        self.assertEqual(body['updated_by'], 'dev@example.com')
        self.assertEqual(
            body['prompt_ref'], 'agents/engineering.triage@stable'
        )

    def test_get_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        self.assertEqual(self.client.get(BASE + '/nope').status_code, 404)

    # -- Update --------------------------------------------------------

    def test_put_change_writes_new_version(self) -> None:
        # fetch, batch (version, set), fetch
        self.mock_db.execute.side_effect = [
            [self._row(latest=3)],
            [self._row(latest=4, slack_channel='#triage')],
        ]
        response = self.client.put(
            BASE + '/triage',
            json={'slack_channel': '#triage', 'version_summary': 'Move'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['version'], 4)
        (version,) = self._version_writes()
        self.assertEqual(version['n'], 4)
        self.assertEqual(version['summary'], 'Move')
        snapshot = json.loads(version['snapshot'])
        self.assertEqual(snapshot['slack_channel'], '#triage')
        statements = self._batch()
        self.assertEqual(len(statements), 2)
        set_params = statements[1].params
        self.assertEqual(set_params['version'], 4)
        self.assertEqual(set_params['slack_channel'], '#triage')

    def test_put_prompt_version_writes_new_version(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=4)],
            [self._row(latest=4, prompt_version=5)],
        ]
        response = self.client.put(
            BASE + '/triage', json={'prompt_version': 5}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['prompt_version'], 5)
        (version,) = self._version_writes()
        self.assertEqual(json.loads(version['snapshot'])['prompt_version'], 5)
        self.assertEqual(self._batch()[1].params['prompt_version'], 5)

    def test_put_same_prompt_version_writes_nothing(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=4)],
        ]
        response = self.client.put(
            BASE + '/triage', json={'prompt_version': 4}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.mock_db._execute_batch.assert_not_awaited()

    def test_put_rejects_zero_prompt_version(self) -> None:
        response = self.client.put(
            BASE + '/triage', json={'prompt_version': 0}
        )
        self.assertEqual(response.status_code, 422)

    def test_put_no_change_writes_nothing(self) -> None:
        self.mock_db.execute.return_value = [self._row()]
        response = self.client.put(
            BASE + '/triage',
            json={
                'name': 'Triage',
                'settings': {'response_sla': '24h'},
                'version_summary': 'ignored',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_db.execute.await_count, 1)
        self.assertEqual(self._version_writes(), [])

    def test_put_enabled_only_writes_no_version(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row()],
            [self._row(enabled=False)],
        ]
        response = self.client.put(BASE + '/triage', json={'enabled': False})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['enabled'])
        self.assertEqual(self._version_writes(), [])
        (set_stmt,) = self._batch()
        set_params = set_stmt.params
        self.assertEqual(
            set(set_params), {'enabled', 'updated_at', 'agent_id'}
        )

    def test_put_team_and_tags_change(self) -> None:
        # fetch, team, tags, batch (version, team x2, tags x2, set), fetch
        self.mock_db.execute.side_effect = [
            [self._row(tags=['red'])],
            [{'slug': 'dev', 'id': 'team-2'}],
            [{'slug': 'blue', 'id': 'blue'}],
            [self._row(team='dev', tags=['blue'], latest=2)],
        ]
        response = self.client.put(
            BASE + '/triage', json={'team': 'dev', 'tags': ['blue']}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['team']['slug'], 'dev')
        snapshot = json.loads(self._version_writes()[0]['snapshot'])
        self.assertEqual(snapshot['team'], 'dev')
        self.assertEqual(snapshot['tags'], ['blue'])
        # The version, the edges, and the properties are one
        # transaction, so a failed edge write keeps the old state.
        statements = self._batch()
        self.assertEqual(len(statements), 6)
        self.assertIn('CREATE (v:AgentVersion', statements[0].cypher)
        self.assertIn('OWNED_BY', statements[1].cypher)
        self.assertEqual(statements[2].params['team_id'], 'team-2')
        self.assertIn('TAGGED_WITH', statements[3].cypher)
        self.assertEqual(statements[4].params['tag_slugs'], ['blue'])
        self.assertIn('SET', statements[5].cypher)

    def test_team_change_needs_the_owner_team(self) -> None:
        # The owner team may delete the agent and grant it secrets, so
        # agent:write alone does not move it to another team.
        self.auth_context.permissions = {'agent:read', 'agent:write'}
        # fetch, owned agents (none)
        self.mock_db.execute.side_effect = [[self._row()], []]
        response = self.client.put(BASE + '/triage', json={'team': 'dev'})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'owner_team_forbidden'
        )
        self.assertEqual(self._version_writes(), [])

        # A member of the current owner team can move it.
        self.mock_db.execute.side_effect = [
            [self._row()],
            [{'id': 'agent-1'}],
            [{'slug': 'dev', 'id': 'team-2'}],
            [self._row(team='dev', latest=2)],
        ]
        response = self.client.put(BASE + '/triage', json={'team': 'dev'})
        self.assertEqual(response.status_code, 200, response.text)

    def test_put_deleted_agent_is_not_found(self) -> None:
        # fetch, batch (matches nothing), fetch (agent is gone)
        self.mock_db.execute.side_effect = [[self._row()], []]
        response = self.client.put(BASE + '/triage', json={'name': 'New'})
        self.assertEqual(response.status_code, 404)
        self.mock_db._execute_batch.assert_awaited_once()

    def test_put_unknown_team(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row()],
            [],
        ]
        response = self.client.put(BASE + '/triage', json={'team': 'ghost'})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self._version_writes(), [])

    def test_put_slug_conflict(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row()],
            [{'id': 'other'}],
        ]
        response = self.client.put(BASE + '/triage', json={'slug': 'taken'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self._version_writes(), [])

    def test_put_concurrent_version_conflict(self) -> None:
        self.mock_db.execute.side_effect = [[self._row()]]
        self.mock_db._execute_batch.side_effect = (
            psycopg.errors.UniqueViolation()
        )
        response = self.client.put(BASE + '/triage', json={'name': 'New'})
        self.assertEqual(response.status_code, 409)
        self.assertIn('Version 2', response.json()['detail'])
        # The transaction rolls back, and nothing else is written.
        self.assertEqual(self.mock_db.execute.await_count, 1)

    def test_put_concurrent_slug_conflict(self) -> None:
        # fetch, slug check, batch (unique violation)
        self.mock_db.execute.side_effect = [[self._row(tags=['red'])], []]
        self.mock_db._execute_batch.side_effect = (
            psycopg.errors.UniqueViolation()
        )
        response = self.client.put(
            BASE + '/triage', json={'slug': 'taken', 'tags': []}
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn('already exists', response.json()['detail'])
        # The transaction rolls back, so no clean-up write is needed.
        self.assertEqual(self.mock_db.execute.await_count, 2)

    def test_put_after_org_rename_conflicts(self) -> None:
        # #780: the organization was renamed after the read, so the
        # guard at the start of the batch matches nothing.
        self.mock_db.execute.side_effect = [[self._row()]]
        self.mock_db._execute_batch.side_effect = (
            graph.StatementMatchedNothing(agents._ORG_SLUG_GUARD_QUERY)
        )
        response = self.client.put(BASE + '/triage', json={'name': 'New'})
        self.assertEqual(response.status_code, 409)
        self.assertIn('was renamed', response.json()['detail'])
        self.assertEqual(self.mock_db.execute.await_count, 1)

    def test_put_write_failure_propagates(self) -> None:
        self.mock_db.execute.side_effect = [[self._row()]]
        self.mock_db._execute_batch.side_effect = psycopg.errors.InternalError(
            'Entity failed to be updated'
        )
        with self.assertRaises(psycopg.errors.InternalError):
            self.client.put(BASE + '/triage', json={'name': 'New'})
        # The transaction rolls back, so no clean-up write is needed.
        self.assertEqual(self.mock_db.execute.await_count, 1)

    def test_put_null_name_rejected(self) -> None:
        self.mock_db.execute.return_value = [self._row()]
        response = self.client.put(BASE + '/triage', json={'name': None})
        self.assertEqual(response.status_code, 422)

    def test_put_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        response = self.client.put(BASE + '/nope', json={'name': 'X'})
        self.assertEqual(response.status_code, 404)

    # -- Patch ---------------------------------------------------------

    def test_patch_change_writes_new_version(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row()],
            [self._row(latest=2, prompt_ref='agents/triage@canary')],
        ]
        response = self.client.patch(
            BASE + '/triage',
            json=[
                {
                    'op': 'replace',
                    'path': '/prompt_ref',
                    'value': 'agents/triage@canary',
                },
                {
                    'op': 'replace',
                    'path': '/version_summary',
                    'value': 'Canary',
                },
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(version['n'], 2)
        self.assertEqual(version['summary'], 'Canary')

    def test_patch_rejects_prompt_of_other_org(self) -> None:
        # An org rename moves only the references of its own agents.
        self.mock_db.execute.side_effect = [[self._row()]]
        response = self.client.patch(
            BASE + '/triage',
            json=[
                {
                    'op': 'replace',
                    'path': '/prompt_ref',
                    'value': 'agents/acme.bot@3',
                }
            ],
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('agents/acme.bot', response.json()['detail'])
        self.assertEqual(self._version_writes(), [])

    def test_create_rejects_prompt_of_other_org(self) -> None:
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'Triage',
                'slug': 'triage',
                'team': 'ops',
                'prompt_ref': 'agents/acme.bot@stable',
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('agents/acme.bot', response.json()['detail'])
        self.mock_db.execute.assert_not_awaited()

    def test_create_rejects_workflow_prompt_of_other_org(self) -> None:
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'Triage',
                'slug': 'triage',
                'team': 'ops',
                'prompt_ref': 'workflows/acme.summarize@stable',
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('workflows/acme.summarize', response.json()['detail'])
        self.mock_db.execute.assert_not_awaited()

    def test_patch_enabled_only_writes_no_version(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row()],
            [self._row(enabled=False)],
        ]
        response = self.client.patch(
            BASE + '/triage',
            json=[{'op': 'replace', 'path': '/enabled', 'value': False}],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._version_writes(), [])

    def test_patch_no_change_writes_nothing(self) -> None:
        self.mock_db.execute.return_value = [self._row()]
        response = self.client.patch(
            BASE + '/triage',
            json=[{'op': 'replace', 'path': '/name', 'value': 'Triage'}],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mock_db.execute.await_count, 1)

    def test_patch_invalid_values_rejected(self) -> None:
        for op in (
            {'op': 'replace', 'path': '/name', 'value': ''},
            {'op': 'replace', 'path': '/prompt_ref', 'value': 'bad ref'},
            {'op': 'replace', 'path': '/settings/response_sla', 'value': 1},
        ):
            with self.subTest(op=op):
                self.mock_db.execute.reset_mock()
                self.mock_db.execute.return_value = [self._row()]
                response = self.client.patch(BASE + '/triage', json=[op])
                self.assertEqual(response.status_code, 400)

    def test_patch_readonly_path_rejected(self) -> None:
        self.mock_db.execute.return_value = [self._row()]
        response = self.client.patch(
            BASE + '/triage',
            json=[{'op': 'replace', 'path': '/version', 'value': 9}],
        )
        self.assertEqual(response.status_code, 400)

    # -- Delete --------------------------------------------------------

    def test_delete_removes_documents_versions_then_agent(self) -> None:
        # id, other agents
        self.mock_db.execute.side_effect = [[{'id': 'agent-1'}], []]
        response = self.client.delete(BASE + '/triage')
        self.assertEqual(response.status_code, 204)
        # The deletes run in one transaction.
        self.delete_attached.assert_awaited_once()
        _db, target, params, query, _columns, lock_key = (
            self.delete_attached.await_args.args
        )
        self.assertEqual(
            lock_key,
            documents.attachment_lock_key('agent', 'agent-1'),
        )
        (versions,) = self.delete_attached.await_args.kwargs['before']
        self.assertIn('target:Agent', target)
        self.assertIn('DETACH DELETE v', versions)
        self.assertIn('DETACH DELETE c, s, a', query)
        self.assertEqual(params, {'id': 'agent-1'})
        self.secret_store.remove_agent.assert_awaited_once_with(
            'engineering', 'agent-1', mock.ANY
        )

    def test_delete_used_in_workflows_conflicts(self) -> None:
        self.mock_db.execute.side_effect = [[{'id': 'agent-1'}], []]
        for used, text in ((1, '1 workflow.'), (3, '3 workflows.')):
            self.workflow_store.agent_references.return_value = used
            response = self.client.delete(BASE + '/triage')
            self.assertEqual(response.status_code, 409)
            self.assertIn(f'used in {text}', response.json()['detail'])
            self.mock_db.execute.side_effect = [[{'id': 'agent-1'}], []]
        self.workflow_store.agent_references.assert_awaited_with(
            'engineering', 'agent-1'
        )
        self.delete_attached.assert_not_awaited()
        self.secret_store.remove_agent.assert_not_awaited()

    def test_delete_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        self.assertEqual(self.client.delete(BASE + '/nope').status_code, 404)

    def test_delete_by_owner_team_member(self) -> None:
        self.auth_context.permissions = {'agent:read', 'agent:write'}
        # id, owned agents, other agents
        self.mock_db.execute.side_effect = [
            [{'id': 'agent-1'}],
            [{'id': 'agent-1'}],
            [],
        ]
        response = self.client.delete(BASE + '/triage')
        self.assertEqual(response.status_code, 204)
        owned = self.mock_db.execute.await_args_list[1]
        self.assertIn('OWNED_BY', owned.args[0])
        self.assertEqual(
            owned.args[1],
            {
                'email': 'dev@example.com',
                'org_id': 'engineering',
                'ids': ['agent-1'],
            },
        )
        self.delete_attached.assert_awaited_once()

    def test_delete_with_only_delete_permission(self) -> None:
        self.auth_context.permissions = {'agent:read', 'agent:delete'}
        # id, other agents
        self.mock_db.execute.side_effect = [[{'id': 'agent-1'}], []]
        response = self.client.delete(BASE + '/triage')
        self.assertEqual(response.status_code, 204)
        self.delete_attached.assert_awaited_once()

    def test_delete_by_other_team_is_forbidden(self) -> None:
        self.auth_context.permissions = {'agent:read', 'agent:write'}
        # id, owned agents
        self.mock_db.execute.side_effect = [[{'id': 'agent-1'}], []]
        response = self.client.delete(BASE + '/triage')
        self.assertEqual(response.status_code, 403)
        self.delete_attached.assert_not_awaited()
        self.secret_store.remove_agent.assert_not_awaited()

    # -- Versions ------------------------------------------------------

    def test_list_versions_newest_first(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=3)],
            [self._version(1), self._version(3), self._version(2)],
        ]
        response = self.client.get(BASE + '/triage/versions')
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([v['n'] for v in body], [3, 2, 1])
        self.assertEqual(body[0]['snapshot']['team'], 'ops')

    def test_get_version(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row()],
            [self._version(1)],
        ]
        response = self.client.get(BASE + '/triage/versions/1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['summary'], 'note 1')

    def test_get_version_not_found(self) -> None:
        self.mock_db.execute.side_effect = [[self._row()], []]
        response = self.client.get(BASE + '/triage/versions/9')
        self.assertEqual(response.status_code, 404)

    def test_restore_writes_new_version(self) -> None:
        # fetch, version, batch (version write, set), fetch
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, slack_channel='#new')],
            [self._version(1)],
            [self._row(latest=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['version'], 4)
        (version,) = self._version_writes()
        self.assertEqual(version['n'], 4)
        self.assertEqual(version['summary'], 'Restored v1')
        self.assertEqual(
            json.loads(version['snapshot'])['slack_channel'], '#ops'
        )
        set_params = self._batch()[1].params
        self.assertEqual(set_params['slack_channel'], '#ops')
        # The restore does not change enabled, so it does not write it.
        self.assertNotIn('enabled', set_params)

    def test_restore_same_config_writes_nothing(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=2)],
            [self._version(1)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._version_writes(), [])

    def test_restore_missing_team(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=2)],
            [self._version(1, team='gone')],
            [],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self._version_writes(), [])

    def test_restore_checks_memory(self) -> None:
        self.auth_context.permissions = {'agent:read', 'agent:write'}
        self.mock_db.execute.side_effect = [
            [self._row(latest=2)],
            [self._version(1, settings={'memory': {'enabled': True}})],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('memory:read', response.text)
        self.assertEqual(self._version_writes(), [])

    def test_create_checks_memory(self) -> None:
        self.auth_context.permissions = {'agent:create'}
        self.mock_db.execute.side_effect = [[{'slug': 'ops', 'id': 'team-1'}]]
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'T',
                'slug': 'triage',
                'team': 'ops',
                'settings': {'memory': {'enabled': True}},
            },
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('memory:read', response.text)
        self.assertEqual(self._version_writes(), [])

    def test_put_checks_memory(self) -> None:
        self.auth_context.permissions = {'agent:read', 'agent:write'}
        self.mock_db.execute.side_effect = [[self._row()]]
        response = self.client.put(
            BASE + '/triage',
            json={'settings': {'memory': {'enabled': True}}},
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('memory:read', response.text)
        self.mock_db._execute_batch.assert_not_awaited()

    def test_patch_checks_memory(self) -> None:
        self.auth_context.permissions = {'agent:read', 'agent:write'}
        self.mock_db.execute.side_effect = [[self._row()]]
        response = self.client.patch(
            BASE + '/triage',
            json=[
                {
                    'op': 'replace',
                    'path': '/settings',
                    'value': {'memory': {'enabled': True}},
                }
            ],
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('memory:read', response.text)
        self.mock_db._execute_batch.assert_not_awaited()

    def test_put_kept_memory_needs_no_memory_permission(self) -> None:
        self.auth_context.permissions = {'agent:read', 'agent:write'}
        settings = json.dumps({'memory': {'enabled': True}})
        self.mock_db.execute.side_effect = [
            [self._row(settings=settings)],
            [self._row(latest=2, settings=settings, name='New')],
        ]
        response = self.client.put(BASE + '/triage', json={'name': 'New'})
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(version['n'], 2)

    def test_restore_requires_write(self) -> None:
        self.auth_context.permissions = {'agent:read'}
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 403)

    # -- Restore with the prompt ---------------------------------------

    def _prompt(self, stable: int) -> list[dict[str, typing.Any]]:
        return test_prompts.prompt_row(
            latest=6,
            namespace='agents',
            slug='engineering.triage',
            labels=json.dumps([test_prompts.label('stable', stable)]),
        )

    def _allow_promote(self) -> None:
        self.auth_context.permissions = {
            *self.auth_context.permissions,
            'prompt:promote',
        }

    def test_restore_moves_prompt_label(self) -> None:
        self._allow_promote()
        # fetch, version, prompt, prompt version, batch, fetch
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, slack_channel='#new', prompt_version=5)],
            [self._version(1, prompt_version=4)],
            self._prompt(stable=5),
            test_prompts.version_row(4),
            [self._row(latest=4, prompt_version=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['prompt_version'], 4)
        label_move, version_write, agent_set = self._label_batch()
        self.assertTrue(label_move.expect_rows)
        self.assertEqual(label_move.params['id'], 'prm-1')
        (label,) = json.loads(label_move.params['labels'])
        self.assertEqual(label['name'], 'stable')
        self.assertEqual(label['version'], 4)
        self.assertEqual(label['updated_by'], 'dev@example.com')
        self.assertIn('CREATE (v:AgentVersion', version_write.cypher)
        self.assertEqual(
            json.loads(version_write.params['snapshot'])['prompt_version'], 4
        )
        self.assertEqual(agent_set.params['prompt_version'], 4)

    def test_restore_moves_named_label(self) -> None:
        self._allow_promote()
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=5)],
            [
                self._version(
                    1,
                    prompt_ref='agents/engineering.triage@beta',
                    prompt_version=4,
                )
            ],
            self._prompt(stable=5),
            test_prompts.version_row(4),
            [self._row(latest=4, prompt_version=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        labels = json.loads(self._label_batch()[0].params['labels'])
        self.assertEqual(
            sorted((lb['name'], lb['version']) for lb in labels),
            [('beta', 4), ('stable', 5)],
        )

    def test_restore_label_only_when_config_is_same(self) -> None:
        self._allow_promote()
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=4)],
            [self._version(1, prompt_version=4)],
            self._prompt(stable=5),
            test_prompts.version_row(4),
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        (label_move,) = self._label_batch()
        self.assertTrue(label_move.expect_rows)
        self.assertEqual(self._version_writes(), [])

    def test_restore_label_already_at_version(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, slack_channel='#new', prompt_version=4)],
            [self._version(1, prompt_version=4)],
            self._prompt(stable=4),
            test_prompts.version_row(4),
            [self._row(latest=4, prompt_version=4)],
        ]
        # No prompt:promote is needed when the label does not move.
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self._batch()), 2)

    def test_restore_pinned_ref_moves_no_label(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, slack_channel='#new')],
            [self._version(1, prompt_ref='agents/triage@3', prompt_version=3)],
            [self._row(latest=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self._batch()), 2)

    def test_restore_missing_prompt_version_conflicts(self) -> None:
        self._allow_promote()
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, slack_channel='#new', prompt_version=5)],
            [self._version(1, prompt_version=4)],
            self._prompt(stable=5),
            [],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('no version 4', response.json()['detail'])
        self.mock_db._execute_batch.assert_not_awaited()

    def test_restore_missing_prompt_conflicts(self) -> None:
        self._allow_promote()
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, slack_channel='#new', prompt_version=5)],
            [self._version(1, prompt_version=4)],
            [],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 409, response.text)
        self.mock_db._execute_batch.assert_not_awaited()

    def test_restore_label_move_needs_only_agent_write(self) -> None:
        # The agent's own prompt is part of the agent: agent:write moves
        # its label without prompt:promote.
        self.assertNotIn('prompt:promote', self.auth_context.permissions)
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, slack_channel='#new', prompt_version=5)],
            [self._version(1, prompt_version=4)],
            self._prompt(stable=5),
            test_prompts.version_row(4),
            [self._row(latest=4, prompt_version=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        (label,) = json.loads(self._label_batch()[0].params['labels'])
        self.assertEqual(label['version'], 4)

    def test_restore_prompt_changed_conflicts(self) -> None:
        self._allow_promote()
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, slack_channel='#new', prompt_version=5)],
            [self._version(1, prompt_version=4)],
            self._prompt(stable=5),
            test_prompts.version_row(4),
        ]
        self.mock_db._execute_batch.side_effect = (
            graph.StatementMatchedNothing('labels')
        )
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('prompt changed', response.json()['detail'])

    def test_restore_shared_prompt_conflicts(self) -> None:
        # The agent uses the shared prompt now, but it is not in the
        # agents namespace, so a restore must not move its label.
        self._allow_promote()
        ref = 'imbi-assistant/system@stable'
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_ref=ref, prompt_version=5)],
            [self._version(1, prompt_ref=ref, prompt_version=4)],
            self._prompt(stable=5),
            test_prompts.version_row(4),
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('imbi-assistant/system', response.json()['detail'])
        self.mock_db._execute_batch.assert_not_awaited()
        self.assertEqual(self._version_writes(), [])

    def test_restore_other_agent_prompt_conflicts(self) -> None:
        self._allow_promote()
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=5)],
            [
                self._version(
                    1, prompt_ref='agents/other@stable', prompt_version=4
                )
            ],
            self._prompt(stable=5),
            test_prompts.version_row(4),
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('agents/other', response.json()['detail'])
        self.mock_db._execute_batch.assert_not_awaited()
        self.assertEqual(self._version_writes(), [])

    def test_restore_agent_without_prompt_conflicts(self) -> None:
        self._allow_promote()
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_ref=None)],
            [self._version(1, prompt_version=4)],
            self._prompt(stable=5),
            test_prompts.version_row(4),
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 409, response.text)
        self.mock_db._execute_batch.assert_not_awaited()

    def test_restore_shared_prompt_label_in_place(self) -> None:
        # No label moves, so the restore of the rest goes on.
        ref = 'imbi-assistant/system@stable'
        self.mock_db.execute.side_effect = [
            [
                self._row(
                    latest=3,
                    slack_channel='#new',
                    prompt_ref=ref,
                    prompt_version=4,
                )
            ],
            [self._version(1, prompt_ref=ref, prompt_version=4)],
            self._prompt(stable=4),
            test_prompts.version_row(4),
            [self._row(latest=4, prompt_ref=ref, prompt_version=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self._batch()), 2)

    def test_restore_moves_label_with_other_selector(self) -> None:
        # The same prompt with another label is the agent's own prompt.
        self._allow_promote()
        self.mock_db.execute.side_effect = [
            [
                self._row(
                    latest=3,
                    prompt_ref='agents/engineering.triage@beta',
                    prompt_version=5,
                )
            ],
            [self._version(1, prompt_version=4)],
            self._prompt(stable=5),
            test_prompts.version_row(4),
            [self._row(latest=4, prompt_version=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        (label,) = json.loads(self._label_batch()[0].params['labels'])
        self.assertEqual((label['name'], label['version']), ('stable', 4))

    def test_restore_cross_org_prompt_conflicts(self) -> None:
        # The agent uses the prompt of another organization now. The
        # restore rejects it before it reads the prompt, so the
        # response does not tell if the prompt exists.
        self._allow_promote()
        ref = 'agents/other.triage@stable'
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_ref=ref, prompt_version=5)],
            [self._version(1, prompt_ref=ref, prompt_version=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 409, response.text)
        detail = response.json()['detail']
        self.assertIn('agents/other.triage', detail)
        self.assertIn("'engineering' organization", detail)
        self.assertEqual(self.mock_db.execute.await_count, 2)
        self.mock_db._execute_batch.assert_not_awaited()
        self.assertEqual(self._version_writes(), [])

    def test_restore_cross_org_workflow_prompt_conflicts(self) -> None:
        # workflows/ prompts are org-scoped too.
        self._allow_promote()
        ref = 'workflows/other.summarize@stable'
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_ref=ref, prompt_version=5)],
            [self._version(1, prompt_ref=ref, prompt_version=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('workflows/other.summarize', response.json()['detail'])
        self.assertEqual(self.mock_db.execute.await_count, 2)
        self.mock_db._execute_batch.assert_not_awaited()
        self.assertEqual(self._version_writes(), [])

    def test_restore_legacy_prompt_conflicts(self) -> None:
        self._allow_promote()
        ref = 'agents/triage@stable'
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_ref=ref, prompt_version=5)],
            [self._version(1, prompt_ref=ref, prompt_version=4)],
            self._prompt(stable=5),
            test_prompts.version_row(4),
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 409, response.text)
        detail = response.json()['detail']
        self.assertIn('not scoped to this organization', detail)
        self.assertIn('save the system prompt', detail)
        self.assertIn('agents/engineering.triage', detail)
        self.mock_db._execute_batch.assert_not_awaited()

    def test_restore_legacy_prompt_label_in_place(self) -> None:
        # No label moves, so the org-scope check does not apply.
        ref = 'agents/triage@stable'
        self.mock_db.execute.side_effect = [
            [
                self._row(
                    latest=3,
                    slack_channel='#new',
                    prompt_ref=ref,
                    prompt_version=4,
                )
            ],
            [self._version(1, prompt_ref=ref, prompt_version=4)],
            self._prompt(stable=4),
            test_prompts.version_row(4),
            [self._row(latest=4, prompt_ref=ref, prompt_version=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self._batch()), 2)

    # -- Save with a label move (#1450) ---------------------------------

    def _own_prompt(self, stable: int) -> list[dict[str, typing.Any]]:
        row = self._prompt(stable)
        row[0]['p']['org_id'] = 'engineering'
        return row

    @CAN_PROMOTE
    def test_put_moves_label_with_the_agent(self) -> None:
        # fetch, prompt, prompt version, batch, fetch
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=4)],
            self._own_prompt(stable=4),
            test_prompts.version_row(5),
            [self._row(latest=4, prompt_version=5)],
        ]
        response = self.client.put(
            BASE + '/triage',
            json={'prompt_version': 5, 'move_prompt_label': True},
        )
        self.assertEqual(response.status_code, 200, response.text)
        label_move, version_write, agent_set = self._label_batch()
        self.assertTrue(label_move.expect_rows)
        (label,) = json.loads(label_move.params['labels'])
        self.assertEqual((label['name'], label['version']), ('stable', 5))
        self.assertIn('CREATE (v:AgentVersion', version_write.cypher)
        self.assertEqual(agent_set.params['prompt_version'], 5)

    @CAN_PROMOTE
    def test_refused_agent_write_moves_no_label(self) -> None:
        # The agent write is refused after the label move is built:
        # nothing is written, so stable stays where it was.
        self.auth_context.permissions = {'agent:read', 'agent:write'}
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=4)],
            self._own_prompt(stable=4),
            test_prompts.version_row(5),
            [],
        ]
        response = self.client.put(
            BASE + '/triage',
            json={
                'prompt_version': 5,
                'team': 'dev',
                'move_prompt_label': True,
            },
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.mock_db._execute_batch.assert_not_awaited()
        self.assertFalse(
            any('SET p.labels' in q for q in self._queries()), self._queries()
        )

    @CAN_PROMOTE
    def test_put_keeps_a_prompt_guard_when_label_is_in_place(self) -> None:
        # stable is already at 5. The batch still writes the labels with
        # the check on the prompt, so a concurrent label move gives 409.
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=4)],
            self._own_prompt(stable=5),
            test_prompts.version_row(5),
        ]
        self.mock_db._execute_batch.side_effect = (
            graph.StatementMatchedNothing('labels')
        )
        response = self.client.put(
            BASE + '/triage',
            json={'prompt_version': 5, 'move_prompt_label': True},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('prompt changed', response.json()['detail'])
        label_guard = self._label_batch()[0]
        self.assertTrue(label_guard.expect_rows)
        (label,) = json.loads(label_guard.params['labels'])
        self.assertEqual(label['version'], 5)

    @CAN_PROMOTE
    def test_changed_agent_moves_no_label(self) -> None:
        # A label-only save from a stale read: another save wrote agent
        # version 4 after this request read version 3. The agent match
        # at version 3 finds nothing, and the batch rolls back with 409.
        # A delete during the request gives the same result.
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=4)],
            self._own_prompt(stable=5),
            test_prompts.version_row(4),
        ]
        self.mock_db._execute_batch.side_effect = (
            graph.StatementMatchedNothing(agents._AGENT_REVISION_QUERY)
        )
        response = self.client.put(
            BASE + '/triage',
            json={'prompt_version': 4, 'move_prompt_label': True},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('changed or deleted', response.json()['detail'])
        agent_guard, label_move = self._batch()
        self.assertEqual(
            agent_guard.params,
            {
                'agent_id': 'agent-1',
                'version': 3,
                'prompt_ref': 'agents/engineering.triage@stable',
                'prompt_version': 4,
            },
        )
        self.assertIn('SET p.labels', label_move.cypher)

    def test_put_label_move_needs_promote(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=4)]
        ]
        with mock.patch.object(
            endpoint_prompts, 'can_promote', return_value=False
        ):
            response = self.client.put(
                BASE + '/triage',
                json={'prompt_version': 5, 'move_prompt_label': True},
            )
        self.assertEqual(response.status_code, 403, response.text)
        self.mock_db._execute_batch.assert_not_awaited()

    @CAN_PROMOTE
    def test_put_label_move_of_default_prompt_is_refused(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, prompt_version=4)],
            self._prompt(stable=4),
            test_prompts.version_row(5),
        ]
        response = self.client.put(
            BASE + '/triage',
            json={'prompt_version': 5, 'move_prompt_label': True},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.mock_db._execute_batch.assert_not_awaited()

    @CAN_PROMOTE
    def test_create_moves_label_with_version_one(self) -> None:
        # team, slug check, prompt, prompt version, SA slug check,
        # create, fetch
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [],
            self._own_prompt(stable=4),
            test_prompts.version_row(5),
            [],
            [{'id': 'agent-1'}],
            [self._row(prompt_version=5)],
        ]
        response = self.client.post(BASE + '/', json=CREATE_WITH_LABEL_MOVE)
        self.assertEqual(response.status_code, 201, response.text)
        version_write, *moves = self._batch()
        (label_move,) = self._moves_of(moves)
        self.assertIn('CREATE (v:AgentVersion', version_write.cypher)
        (label,) = json.loads(label_move.params['labels'])
        self.assertEqual(label['version'], 5)

    @CAN_PROMOTE
    def test_create_removes_agent_when_prompt_changed(self) -> None:
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [],
            self._own_prompt(stable=4),
            test_prompts.version_row(5),
            [],
            [{'id': 'agent-1'}],
            [],
            [],
            [{'deleted': 1}],
        ]
        self.mock_db._execute_batch.side_effect = (
            graph.StatementMatchedNothing('labels')
        )
        response = self.client.post(BASE + '/', json=CREATE_WITH_LABEL_MOVE)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('prompt changed', response.json()['detail'])
        self.assertIn('DETACH DELETE c, s, a', self._queries()[-1])

    @CAN_PROMOTE
    def test_create_duplicate_version_conflicts(self) -> None:
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [],
            self._own_prompt(stable=4),
            test_prompts.version_row(5),
            [],
            [{'id': 'agent-1'}],
            [],
            [],
            [{'deleted': 1}],
        ]
        self.mock_db._execute_batch.side_effect = (
            psycopg.errors.UniqueViolation()
        )
        response = self.client.post(BASE + '/', json=CREATE_WITH_LABEL_MOVE)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('Version 1 of this agent', response.json()['detail'])
        self.assertIn('DETACH DELETE c, s, a', self._queries()[-1])

    # -- Tools ---------------------------------------------------------

    _TOOLS: typing.ClassVar[dict[str, typing.Any]] = {
        'github.read_file': {},
        'imbi.update_project': {
            'approval': True,
            'environments': ['staging', 'production'],
            'rate_limit': {'count': 6, 'per': 'hour'},
        },
    }

    _STORED_TOOLS: typing.ClassVar[dict[str, typing.Any]] = {
        'github.read_file': {
            'approval': False,
            'environments': None,
            'rate_limit': None,
        },
        'imbi.update_project': {
            'approval': True,
            'environments': ['production', 'staging'],
            'rate_limit': {'count': 6, 'per': 'hour'},
        },
    }

    def _env_rows(self, **found: bool) -> list[dict[str, typing.Any]]:
        return [{'env_slug': s, 'found': f} for s, f in found.items()]

    def test_get_returns_tools(self) -> None:
        self.mock_db.execute.return_value = [
            self._row(tools=json.dumps(self._STORED_TOOLS))
        ]
        body = self.client.get(BASE + '/triage').json()
        self.assertEqual(body['tools'], self._STORED_TOOLS)

    def test_get_agent_without_tools(self) -> None:
        self.mock_db.execute.return_value = [self._row()]
        self.assertEqual(self.client.get(BASE + '/triage').json()['tools'], {})

    def test_create_with_tools(self) -> None:
        # team, environments, slug check, SA slug check, create, version, fetch
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            self._env_rows(production=True, staging=True),
            [],
            [],
            [{'id': 'agent-1'}],
            [self._row(tools=json.dumps(self._STORED_TOOLS))],
        ]
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'Triage',
                'slug': 'triage',
                'team': 'ops',
                'tools': self._TOOLS,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        env_query = self.mock_db.execute.await_args_list[1].args
        self.assertEqual(env_query[1]['slugs'], ['production', 'staging'])
        create = self.mock_db.execute.await_args_list[4].args
        self.assertEqual(json.loads(create[1]['tools']), self._STORED_TOOLS)
        (version,) = self._version_writes()
        snapshot = json.loads(version['snapshot'])
        self.assertEqual(snapshot['tools'], self._STORED_TOOLS)

    def test_create_unknown_environment(self) -> None:
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            self._env_rows(production=True, staging=False),
        ]
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'T',
                'slug': 't',
                'team': 'ops',
                'tools': self._TOOLS,
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('staging', response.json()['detail'])
        self.assertEqual(self._version_writes(), [])

    def test_create_rejects_invalid_tools(self) -> None:
        for tools in (
            {'no_server': {}},
            {'github.read_file': {'environments': []}},
            {'github.read_file': {'rate_limit': {'count': 0, 'per': 'day'}}},
            {'github.read_file': {'rate_limit': {'count': 1, 'per': 'week'}}},
        ):
            with self.subTest(tools=tools):
                response = self.client.post(
                    BASE + '/',
                    json={
                        'name': 'T',
                        'slug': 't',
                        'team': 'ops',
                        'tools': tools,
                    },
                )
                self.assertEqual(response.status_code, 422)
        self.mock_db.execute.assert_not_awaited()

    def test_create_with_builtin_tools(self) -> None:
        tools = {
            'builtin.Skill': {},
            'builtin.Agent': {'approval': True},
        }
        stored = {
            key: {'approval': False, 'environments': None, 'rate_limit': None}
            | config
            for key, config in tools.items()
        }
        # team, slug check, SA slug check, create, version, fetch
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [],
            [],
            [{'id': 'agent-1'}],
            [self._row(tools=json.dumps(stored))],
        ]
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'Triage',
                'slug': 'triage',
                'team': 'ops',
                'tools': tools,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['tools'], stored)
        (version,) = self._version_writes()
        self.assertEqual(json.loads(version['snapshot'])['tools'], stored)

    def test_put_builtin_tool(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=2)],
            [self._row(latest=3)],
        ]
        response = self.client.put(
            BASE + '/triage', json={'tools': {'builtin.Skill': {}}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(
            list(json.loads(version['snapshot'])['tools']),
            ['builtin.Skill'],
        )

    def test_unknown_builtin_tool_is_refused(self) -> None:
        # The other built-in tools come from the organization.
        # create: team; put: fetch
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            [self._row(latest=2)],
        ]
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'T',
                'slug': 't',
                'team': 'ops',
                'tools': {'builtin.Bash': {}},
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('builtin.Bash', response.text)
        response = self.client.put(
            BASE + '/triage', json={'tools': {'builtin.Task': {}}}
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self._version_writes(), [])

    def test_stored_unknown_builtin_tool_allows_other_edits(self) -> None:
        # An agent saved before the check keeps its tools on a rename.
        stored = {'builtin.Bash': {}}
        self.mock_db.execute.side_effect = [
            [self._row(latest=2, tools=json.dumps(stored))],
            [self._row(latest=3, name='Renamed')],
        ]
        response = self.client.put(BASE + '/triage', json={'name': 'Renamed'})
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(
            list(json.loads(version['snapshot'])['tools']), ['builtin.Bash']
        )

    def test_restore_unknown_builtin_tool_is_refused(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=3)],
            [self._version(1, tools={'builtin.Bash': {}})],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 422)
        self.assertIn('builtin.Bash', response.text)
        self.assertEqual(self._version_writes(), [])

    def test_tool_keys_are_not_checked(self) -> None:
        # A tool without environments needs no query. The key does not
        # have to be in the catalog.
        self.mock_db.execute.side_effect = [
            [self._row(latest=2)],
            [self._row(latest=3)],
        ]
        response = self.client.put(
            BASE + '/triage', json={'tools': {'offline.some_tool': {}}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(
            list(json.loads(version['snapshot'])['tools']),
            ['offline.some_tool'],
        )

    def test_put_tools_writes_new_version(self) -> None:
        # fetch, environments, batch (version, set), fetch
        self.mock_db.execute.side_effect = [
            [self._row(latest=2)],
            self._env_rows(production=True, staging=True),
            [self._row(latest=3, tools=json.dumps(self._STORED_TOOLS))],
        ]
        response = self.client.put(
            BASE + '/triage',
            json={'tools': self._TOOLS, 'version_summary': 'Changed tools'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['tools'], self._STORED_TOOLS)
        (version,) = self._version_writes()
        self.assertEqual(version['summary'], 'Changed tools')
        self.assertEqual(
            json.loads(version['snapshot'])['tools'], self._STORED_TOOLS
        )
        set_params = self._batch()[1].params
        self.assertEqual(json.loads(set_params['tools']), self._STORED_TOOLS)

    def test_put_same_tools_writes_nothing(self) -> None:
        self.mock_db.execute.return_value = [
            self._row(tools=json.dumps(self._STORED_TOOLS))
        ]
        response = self.client.put(
            BASE + '/triage', json={'tools': self._TOOLS}
        )
        self.assertEqual(response.status_code, 200, response.text)
        # No environment query and no write.
        self.assertEqual(self.mock_db.execute.await_count, 1)
        self.mock_db._execute_batch.assert_not_awaited()

    def test_put_unknown_environment(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row()],
            self._env_rows(production=False, staging=True),
        ]
        response = self.client.put(
            BASE + '/triage', json={'tools': self._TOOLS}
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('production', response.json()['detail'])
        self.mock_db._execute_batch.assert_not_awaited()

    def test_patch_tool(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(tools=json.dumps(self._STORED_TOOLS))],
            self._env_rows(production=True, staging=True),
            [self._row(latest=2)],
        ]
        response = self.client.patch(
            BASE + '/triage',
            json=[
                {
                    'op': 'replace',
                    'path': '/tools/imbi.update_project/approval',
                    'value': False,
                },
                {'op': 'remove', 'path': '/tools/github.read_file'},
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        tools = json.loads(self._version_writes()[0]['snapshot'])['tools']
        self.assertEqual(list(tools), ['imbi.update_project'])
        self.assertFalse(tools['imbi.update_project']['approval'])

    def test_restore_restores_tools(self) -> None:
        # fetch, version, environments, batch, fetch
        self.mock_db.execute.side_effect = [
            [self._row(latest=3)],
            [self._version(1, tools=self._STORED_TOOLS)],
            self._env_rows(production=True, staging=True),
            [self._row(latest=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        set_params = self._batch()[1].params
        self.assertEqual(json.loads(set_params['tools']), self._STORED_TOOLS)

    def test_restore_old_version_clears_tools(self) -> None:
        # Version 1 was written before tools existed.
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, tools=json.dumps(self._STORED_TOOLS))],
            [self._version(1)],
            [self._row(latest=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(json.loads(self._batch()[1].params['tools']), {})

    def test_restore_missing_environment(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row(latest=3)],
            [self._version(1, tools=self._STORED_TOOLS)],
            self._env_rows(production=False, staging=True),
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self._version_writes(), [])

    def test_version_snapshot_has_tools(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._row()],
            [self._version(2, tools=self._STORED_TOOLS)],
        ]
        body = self.client.get(BASE + '/triage/versions/2').json()
        self.assertEqual(body['snapshot']['tools'], self._STORED_TOOLS)

    # -- Tool catalog --------------------------------------------------

    def test_tool_catalog(self) -> None:
        from imbi.api import agent_tools, scoring

        valkey_client = mock.AsyncMock()
        self.test_app.dependency_overrides[scoring._inject_optional_client] = (
            lambda: valkey_client
        )
        self.addCleanup(
            self.test_app.dependency_overrides.pop,
            scoring._inject_optional_client,
        )
        catalog = agent_tools.AgentToolCatalog(
            error='timeout',
            generated_at=datetime.datetime(2026, 10, 6, tzinfo=datetime.UTC),
        )
        with mock.patch.object(
            agent_tools, 'get_catalog', return_value=catalog
        ) as get_catalog:
            response = self.client.get(BASE + '/tool-catalog?refresh=true')
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['tools'], [])
        self.assertEqual(body['error'], 'timeout')
        self.assertEqual(
            [t['key'] for t in body['builtin_tools']],
            ['builtin.Agent', 'builtin.Skill'],
        )
        args = get_catalog.await_args
        self.assertIs(args.args[0], valkey_client)
        self.assertTrue(args.kwargs['refresh'])
        # The OpenAPI document of this app is the source of Imbi tools.
        self.assertIn('paths', args.args[1]())

    def test_tool_catalog_requires_read(self) -> None:
        self.auth_context.permissions = set()
        response = self.client.get(BASE + '/tool-catalog')
        self.assertEqual(response.status_code, 403)

    def test_tool_catalog_refresh_requires_write(self) -> None:
        from imbi.api import agent_tools

        self.auth_context.permissions = {'agent:read'}
        catalog = agent_tools.AgentToolCatalog(
            generated_at=datetime.datetime(2026, 10, 6, tzinfo=datetime.UTC),
        )
        with mock.patch.object(
            agent_tools, 'get_catalog', return_value=catalog
        ) as get_catalog:
            response = self.client.get(BASE + '/tool-catalog?refresh=true')
            self.assertEqual(response.status_code, 403, response.text)
            get_catalog.assert_not_awaited()
            # A read without refresh uses the kept catalog.
            response = self.client.get(BASE + '/tool-catalog')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(get_catalog.await_args.kwargs['refresh'])
            # An admin can refresh without agent:write.
            self.user.is_admin = True
            response = self.client.get(BASE + '/tool-catalog?refresh=true')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(get_catalog.await_args.kwargs['refresh'])

    # -- Subagents -----------------------------------------------------

    def _target(
        self, agent_id: str, **props: typing.Any
    ) -> dict[str, typing.Any]:
        """Return the stored properties of a subagent target."""
        target: dict[str, typing.Any] = {
            'id': agent_id,
            'name': agent_id.title(),
            'slug': agent_id,
            'icon': None,
            'version': 2,
            'tools': json.dumps({'github.read_file': {}, 'imbi.search': {}}),
        }
        target.update(props)
        return target

    def _found(
        self, *ids: str, missing: tuple[str, ...] = ()
    ) -> list[dict[str, typing.Any]]:
        rows = [{'agent_id': i, 's': self._target(i)} for i in ids]
        rows += [{'agent_id': i, 's': None} for i in missing]
        return rows

    def test_get_resolves_subagents(self) -> None:
        stored = [
            {'agent_id': 'writer', 'instructions': 'Keep it short.'},
            {'agent_id': 'gone', 'instructions': ''},
            {'agent_id': 'coder', 'instructions': ''},
        ]
        self.mock_db.execute.side_effect = [
            [self._row(subagents=json.dumps(stored))],
            self._found('writer', 'coder', missing=('gone',)),
        ]
        response = self.client.get(BASE + '/triage')
        self.assertEqual(response.status_code, 200, response.text)
        # The order is kept. A target that is gone is not shown.
        self.assertEqual(
            response.json()['subagents'],
            [
                {
                    'agent_id': 'writer',
                    'slug': 'writer',
                    'name': 'Writer',
                    'icon': None,
                    'version': 2,
                    'tool_count': 2,
                    'instructions': 'Keep it short.',
                },
                {
                    'agent_id': 'coder',
                    'slug': 'coder',
                    'name': 'Coder',
                    'icon': None,
                    'version': 2,
                    'tool_count': 2,
                    'instructions': '',
                },
            ],
        )
        query = self.mock_db.execute.await_args_list[1].args
        self.assertEqual(query[1]['ids'], ['coder', 'gone', 'writer'])
        self.assertEqual(query[1]['org_slug'], 'engineering')

    def test_get_without_subagents_needs_no_query(self) -> None:
        self.mock_db.execute.return_value = [self._row()]
        body = self.client.get(BASE + '/triage').json()
        self.assertEqual(body['subagents'], [])
        self.assertEqual(self.mock_db.execute.await_count, 1)

    def test_list_resolves_subagents_from_the_list(self) -> None:
        stored = [{'agent_id': 'agent-2', 'instructions': 'Fix it.'}]
        self.mock_db.execute.side_effect = [
            [
                self._row(subagents=json.dumps(stored)),
                self._row(
                    id='agent-2',
                    name='Coder',
                    slug='coder',
                    tools=json.dumps({'github.read_file': {}}),
                    latest=5,
                ),
            ],
            [],
        ]
        response = self.client.get(BASE + '/')
        self.assertEqual(response.status_code, 200, response.text)
        triage = response.json()[1]
        self.assertEqual(triage['slug'], 'triage')
        self.assertEqual(
            triage['subagents'],
            [
                {
                    'agent_id': 'agent-2',
                    'slug': 'coder',
                    'name': 'Coder',
                    'icon': None,
                    'version': 5,
                    'tool_count': 1,
                    'instructions': 'Fix it.',
                }
            ],
        )
        # The list and the caller's stars; no subagent query.
        self.assertEqual(self.mock_db.execute.await_count, 2)

    def test_list_filters_by_subagent(self) -> None:
        writer = [{'agent_id': 'agent-3'}]
        rows = [
            self._row(subagents=json.dumps(writer)),
            self._row(
                id='agent-2',
                name='Coder',
                slug='coder',
                subagents=json.dumps([{'agent_id': 'agent-1'}, *writer]),
            ),
            self._row(id='agent-3', name='Writer', slug='writer'),
        ]
        for ref, expected in (
            ('writer', ['coder', 'triage']),
            ('agent-3', ['coder', 'triage']),
            ('triage', ['coder']),
            ('coder', []),
            ('missing', []),
        ):
            self.mock_db.execute.reset_mock()
            self.mock_db.execute.side_effect = [rows, []]
            response = self.client.get(BASE + '/', params={'subagent': ref})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                [a['slug'] for a in response.json()], expected, ref
            )
            # The list and the caller's stars, as without the filter.
            self.assertEqual(self.mock_db.execute.await_count, 2)
        # A kept agent still resolves its subagents from the whole list.
        self.mock_db.execute.side_effect = [rows, []]
        (coder,) = self.client.get(
            BASE + '/', params={'subagent': 'triage'}
        ).json()
        self.assertEqual(
            [s['slug'] for s in coder['subagents']], ['triage', 'writer']
        )

    def test_create_with_subagents(self) -> None:
        # team, subagents, slug check, SA slug check, create, version, fetch
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            self._found('writer', 'coder'),
            [],
            [],
            [{'id': 'agent-1'}],
            [self._row()],
        ]
        subagents = [
            {'agent_id': 'writer', 'instructions': 'Short.'},
            {'agent_id': 'coder'},
        ]
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'Triage',
                'slug': 'triage',
                'team': 'ops',
                'subagents': subagents,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        expected = [
            {'agent_id': 'writer', 'instructions': 'Short.'},
            {'agent_id': 'coder', 'instructions': ''},
        ]
        create = self.mock_db.execute.await_args_list[4].args
        self.assertEqual(json.loads(create[1]['subagents']), expected)
        (version,) = self._version_writes()
        self.assertEqual(
            json.loads(version['snapshot'])['subagents'], expected
        )

    def test_create_unknown_subagent(self) -> None:
        self.mock_db.execute.side_effect = [
            [{'slug': 'ops', 'id': 'team-1'}],
            self._found('writer', missing=('other-org',)),
        ]
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'T',
                'slug': 't',
                'team': 'ops',
                'subagents': [
                    {'agent_id': 'writer'},
                    {'agent_id': 'other-org'},
                ],
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('other-org', response.json()['detail'])
        self.assertEqual(self._version_writes(), [])

    def test_create_duplicate_subagent(self) -> None:
        response = self.client.post(
            BASE + '/',
            json={
                'name': 'T',
                'slug': 't',
                'team': 'ops',
                'subagents': [
                    {'agent_id': 'y'},
                    {'agent_id': 'x'},
                    {'agent_id': 'z'},
                    {'agent_id': 'x'},
                    {'agent_id': 'y'},
                    {'agent_id': 'y'},
                ],
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("Duplicate subagent id(s): ['x', 'y']", response.text)
        self.mock_db.execute.assert_not_awaited()

    def test_put_duplicate_subagent(self) -> None:
        self.mock_db.execute.return_value = [self._row()]
        response = self.client.put(
            BASE + '/triage',
            json={'subagents': [{'agent_id': 'x'}, {'agent_id': 'x'}]},
        )
        self.assertEqual(response.status_code, 422)
        self.mock_db._execute_batch.assert_not_awaited()

    def test_put_self_as_subagent(self) -> None:
        # An agent can delegate to itself; the harness caps the depth.
        # fetch, subagents, batch (version, set), fetch
        self.mock_db.execute.side_effect = [
            [self._row(latest=2)],
            self._found('agent-1'),
            [self._row(latest=3)],
        ]
        response = self.client.put(
            BASE + '/triage',
            json={'subagents': [{'agent_id': 'agent-1'}]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(
            json.loads(version['snapshot'])['subagents'],
            [{'agent_id': 'agent-1', 'instructions': ''}],
        )

    def test_put_subagents_writes_new_version(self) -> None:
        # fetch, subagents, batch (version, set), fetch
        self.mock_db.execute.side_effect = [
            [self._row(latest=2)],
            self._found('writer'),
            [self._row(latest=3)],
        ]
        subagents = [{'agent_id': 'writer', 'instructions': 'Short.'}]
        response = self.client.put(
            BASE + '/triage',
            json={
                'subagents': subagents,
                'version_summary': 'Changed subagents',
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(version['n'], 3)
        self.assertEqual(version['summary'], 'Changed subagents')
        self.assertEqual(
            json.loads(version['snapshot'])['subagents'], subagents
        )
        set_params = self._batch()[1].params
        self.assertEqual(json.loads(set_params['subagents']), subagents)

    def test_put_same_subagents_writes_nothing(self) -> None:
        stored = [{'agent_id': 'writer', 'instructions': ''}]
        self.mock_db.execute.side_effect = [
            [self._row(subagents=json.dumps(stored))],
            self._found('writer'),
        ]
        response = self.client.put(
            BASE + '/triage', json={'subagents': [{'agent_id': 'writer'}]}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.mock_db._execute_batch.assert_not_awaited()
        self.assertEqual(self._version_writes(), [])

    def test_put_subagent_order_is_a_change(self) -> None:
        stored = [
            {'agent_id': 'writer', 'instructions': ''},
            {'agent_id': 'coder', 'instructions': ''},
        ]
        self.mock_db.execute.side_effect = [
            [self._row(subagents=json.dumps(stored))],
            self._found('writer', 'coder'),
            self._found('writer', 'coder'),
            [self._row(latest=2)],
        ]
        response = self.client.put(
            BASE + '/triage',
            json={'subagents': list(reversed(stored))},
        )
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(
            [
                s['agent_id']
                for s in json.loads(version['snapshot'])['subagents']
            ],
            ['coder', 'writer'],
        )

    def test_patch_subagent_instructions(self) -> None:
        stored = [{'agent_id': 'writer', 'instructions': ''}]
        self.mock_db.execute.side_effect = [
            [self._row(subagents=json.dumps(stored))],
            self._found('writer'),
            self._found('writer'),
            [self._row(latest=2)],
        ]
        response = self.client.patch(
            BASE + '/triage',
            json=[
                {
                    'op': 'replace',
                    'path': '/subagents/0/instructions',
                    'value': 'Be brief.',
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(
            json.loads(version['snapshot'])['subagents'],
            [{'agent_id': 'writer', 'instructions': 'Be brief.'}],
        )

    def test_restore_restores_subagents(self) -> None:
        subagents = [{'agent_id': 'writer', 'instructions': 'Short.'}]
        # fetch, version, restore check, validate, batch, fetch
        self.mock_db.execute.side_effect = [
            [self._row(latest=3)],
            [self._version(1, subagents=subagents)],
            self._found('writer'),
            self._found('writer'),
            [self._row(latest=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(version['summary'], 'Restored v1')
        set_params = self._batch()[1].params
        self.assertEqual(json.loads(set_params['subagents']), subagents)

    def test_restore_drops_missing_subagents(self) -> None:
        subagents = [
            {'agent_id': 'gone', 'instructions': ''},
            {'agent_id': 'writer', 'instructions': 'Short.'},
        ]
        self.mock_db.execute.side_effect = [
            [self._row(latest=3)],
            [self._version(1, subagents=subagents)],
            self._found('writer', missing=('gone',)),
            self._found('writer'),
            [self._row(latest=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        (version,) = self._version_writes()
        self.assertEqual(
            version['summary'], 'Restored v1; dropped 1 missing subagent'
        )
        self.assertEqual(
            json.loads(version['snapshot'])['subagents'], subagents[1:]
        )

    def test_restore_drops_all_missing_subagents(self) -> None:
        subagents = [{'agent_id': 'a', 'instructions': ''}, {'agent_id': 'b'}]
        # The slack channel differs, so a version is written.
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, slack_channel='#new')],
            [self._version(1, subagents=subagents)],
            self._found(missing=('a', 'b')),
            [self._row(latest=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            self._version_writes()[0]['summary'],
            'Restored v1; dropped 2 missing subagents',
        )

    def test_restore_old_version_clears_subagents(self) -> None:
        stored = [{'agent_id': 'writer', 'instructions': ''}]
        self.mock_db.execute.side_effect = [
            [self._row(latest=3, subagents=json.dumps(stored))],
            self._found('writer'),
            [self._version(1)],
            [self._row(latest=4)],
        ]
        response = self.client.post(BASE + '/triage/versions/1/restore')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(json.loads(self._batch()[1].params['subagents']), [])

    def test_delete_delegated_to_conflicts(self) -> None:
        self.mock_db.execute.side_effect = [
            [{'id': 'agent-1'}],
            [
                {
                    'name': 'Ops Lead',
                    'slug': 'ops-lead',
                    'subagents': json.dumps(
                        [{'agent_id': 'agent-1', 'instructions': ''}]
                    ),
                },
                {
                    'name': 'Writer',
                    'slug': 'writer',
                    'subagents': json.dumps(
                        [{'agent_id': 'agent-9', 'instructions': ''}]
                    ),
                },
                {'name': 'Coder', 'slug': 'coder', 'subagents': None},
            ],
        ]
        response = self.client.delete(BASE + '/triage')
        self.assertEqual(response.status_code, 409)
        detail = response.json()['detail']
        self.assertIn('Ops Lead (ops-lead)', detail)
        self.assertNotIn('writer', detail)
        self.delete_attached.assert_not_awaited()
        query = self.mock_db.execute.await_args_list[1].args
        self.assertEqual(
            query[1], {'org_slug': 'engineering', 'id': 'agent-1'}
        )


class AgentMembershipTests(support.SharedAppAsyncTestCase):
    """The organization membership check, with a real graph.

    The user is a member of ``org``, not of ``other_org``, and has all
    the ``agent:*`` permissions. ``other_org`` has the agent ``triage``.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        suffix = uuid.uuid4().hex[:10]
        self.org = f'am-{suffix}'
        self.other_org = f'am-other-{suffix}'
        self.team = f'team-{suffix}'
        self.other_team = f'team-other-{suffix}'
        self.foreign_team = f'team-foreign-{suffix}'
        self.email = f'dev-{suffix}@example.com'

        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (x:Organization {{id: {other}, slug: {other},
                                     name: {other}}})
            CREATE (t:Team {{id: {team}, slug: {team}, name: 'Ops'}})
            CREATE (t)-[:BELONGS_TO]->(o)
            CREATE (y:Team {{id: {other_team}, slug: {other_team},
                             name: 'Ops'}})
            CREATE (y)-[:BELONGS_TO]->(x)
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'Dev User', is_active: true}})
            CREATE (u)-[:MEMBER_OF {{role: 'developer'}}]->(o)
            CREATE (u)-[:MEMBER_OF {{role: 'developer'}}]->(x)
            CREATE (u)-[:MEMBER_OF]->(t)
            CREATE (u)-[:MEMBER_OF]->(y)
            CREATE (z:Team {{id: {foreign_team}, slug: {foreign_team},
                             name: 'Dev'}})
            CREATE (z)-[:BELONGS_TO]->(o)
            RETURN o.id AS id
            """,
            {
                'org': self.org,
                'other': self.other_org,
                'team': self.team,
                'other_team': self.other_team,
                'foreign_team': self.foreign_team,
                'email': self.email,
            },
            ['id'],
        )

        self.user = user = models.User(
            id=self.email,
            email=self.email,
            display_name='Dev User',
            is_active=True,
            is_admin=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        async def current_user() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=user,
                session_id='test-session',
                auth_method='jwt',
                permissions=set(ALL_PERMISSIONS),
            )

        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: self.graph
        store = mock.AsyncMock(spec=harness.HarnessStore)
        store.platform_config.return_value = None
        overrides[harness._inject_store] = lambda: store
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )

        # Make the agent of other_org as a member, then end the
        # membership.
        response = await self.client.post(
            self.url(org=self.other_org),
            json={'name': 'Triage', 'slug': 'triage', 'team': self.other_team},
        )
        self.assertEqual(response.status_code, 201, response.text)
        await self.graph.execute(
            """
            MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->
                  (:Organization {{slug: {other}}})
            DELETE m
            RETURN 1 AS ok
            """,
            {'email': self.email, 'other': self.other_org},
            ['ok'],
        )

    async def _cleanup(self) -> None:
        await self.client.aclose()
        for org in (self.org, self.other_org):
            await self.graph.execute(
                """
                MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{slug: {org}}})
                OPTIONAL MATCH (a)-[:ACTS_AS]->(s:ServiceAccount)
                OPTIONAL MATCH (v:AgentVersion)-[:VERSION_OF]->(a)
                DETACH DELETE v, s, a
                RETURN 1 AS ok
                """,
                {'org': org},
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
                    self.org,
                    self.other_org,
                    self.team,
                    self.other_team,
                    self.foreign_team,
                    self.email,
                ]
            },
            ['ok'],
        )
        await self.graph.close()

    def url(self, path: str = '', org: str | None = None) -> str:
        return f'/organizations/{org or self.org}/agents/{path}'

    async def agents(self, org: str) -> list[dict[str, typing.Any]]:
        """Return the name and version of each agent in ``org``."""
        records = await self.graph.execute(
            """
            MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{slug: {org}}})
            RETURN a.slug AS slug, a.name AS name, a.version AS version
            """,
            {'org': org},
            ['slug', 'name', 'version'],
        )
        return [
            {k: graph.parse_agtype(v) for k, v in record.items()}
            for record in records
        ]

    async def test_non_member_is_refused_on_every_route(self) -> None:
        before = await self.agents(self.other_org)
        self.assertEqual(
            before, [{'slug': 'triage', 'name': 'Triage', 'version': 1}]
        )
        agent = {'name': 'Pwned', 'slug': 'triage', 'team': self.other_team}
        cases: list[tuple[str, str, typing.Any]] = [
            ('POST', '', {**agent, 'slug': 'pwned'}),
            ('GET', '', None),
            ('GET', 'tool-catalog', None),
            ('GET', 'tool-catalog?refresh=true', None),
            ('GET', 'triage', None),
            ('PUT', 'triage', agent),
            (
                'PATCH',
                'triage',
                [{'op': 'replace', 'path': '/name', 'value': 'Pwned'}],
            ),
            ('DELETE', 'triage', None),
            ('GET', 'triage/versions', None),
            ('GET', 'triage/versions/1', None),
            ('POST', 'triage/versions/1/restore', None),
        ]
        for method, path, body in cases:
            with self.subTest(method=method, path=path):
                response = await self.client.request(
                    method, self.url(path, org=self.other_org), json=body
                )
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(
                    response.json()['detail']['error'],
                    'organization_forbidden',
                )
        self.assertEqual(await self.agents(self.other_org), before)

    async def test_label_move_guard_locks_the_agent(self) -> None:
        # The agent match before a label move holds the row lock until
        # the batch commits, so a concurrent delete waits (#1450).
        rows = await self.graph.execute(
            'MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{slug: {org}}})'
            ' RETURN a.id AS id',
            {'org': self.other_org},
            ['id'],
        )
        agent_id = str(graph.parse_agtype(rows[0]['id']))
        deletes: list[asyncio.Task[typing.Any]] = []

        read = agents.AgentSnapshot(
            name='Triage', slug='triage', team=self.other_team
        )
        guard, _ = agents._label_moves(
            agent_id, 1, read, graph_cypher.Statement('', {})
        )

        async def work(execute: typing.Any) -> None:
            found = await execute(guard.cypher, guard.params, ['id'])
            self.assertTrue(found)
            deletes.append(
                asyncio.create_task(
                    self.graph.execute(
                        agents._DELETE_AGENT_QUERY,
                        {'id': agent_id},
                        ['deleted'],
                    )
                )
            )
            await asyncio.sleep(0.5)
            self.assertFalse(deletes[0].done())

        await self.graph.locked(f'test-agent-lock-{agent_id}', work)
        await deletes[0]

    async def test_label_move_guard_needs_the_read_version(self) -> None:
        # The agent of other_org is at version 1. A batch that read
        # another version matches no row and rolls back (#1450).
        rows = await self.graph.execute(
            'MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{slug: {org}}})'
            ' RETURN a.id AS id',
            {'org': self.other_org},
            ['id'],
        )
        agent_id = str(graph.parse_agtype(rows[0]['id']))
        unused = graph_cypher.Statement('', {})
        read = agents.AgentSnapshot(
            name='Triage', slug='triage', team=self.other_team
        )
        stale, _ = agents._label_moves(agent_id, 2, read, unused)
        with self.assertRaises(graph.StatementMatchedNothing):
            await self.graph._execute_batch([stale])
        current, _ = agents._label_moves(agent_id, 1, read, unused)
        await self.graph._execute_batch([current])

        # Another save changes the prompt version but keeps version 1, as
        # in the gap of a create. The stale read matches no row.
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}}) SET a.prompt_ref = {ref},'
            ' a.prompt_version = 6 RETURN a.id AS id',
            {'id': agent_id, 'ref': 'agents/x.triage@stable'},
            ['id'],
        )
        stale, _ = agents._label_moves(agent_id, 1, read, unused)
        with self.assertRaises(graph.StatementMatchedNothing):
            await self.graph._execute_batch([stale])

    async def test_member_is_allowed(self) -> None:
        response = await self.client.post(
            self.url(),
            json={'name': 'Triage', 'slug': 'triage', 'team': self.team},
        )
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.client.get(self.url('triage'))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['organization']['slug'], self.org)

    async def test_create_needs_owner_team_member_or_admin(self) -> None:
        # A non-member could make an agent that they cannot delete.
        body = {'name': 'Triage', 'slug': 'triage', 'team': self.foreign_team}
        response = await self.client.post(self.url(), json=body)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'owner_team_forbidden'
        )
        self.assertEqual(await self.agents(self.org), [])
        self.user.is_admin = True
        response = await self.client.post(self.url(), json=body)
        self.assertEqual(response.status_code, 201, response.text)

    async def test_move_needs_target_team_member_or_admin(self) -> None:
        # The same hole as on create: the caller could move the agent to
        # a team that they are not in, and then not delete it.
        response = await self.client.post(
            self.url(),
            json={'name': 'Triage', 'slug': 'triage', 'team': self.team},
        )
        self.assertEqual(response.status_code, 201, response.text)
        patch = [
            {'op': 'replace', 'path': '/team', 'value': self.foreign_team}
        ]
        response = await self.client.patch(self.url('triage'), json=patch)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'owner_team_forbidden'
        )
        self.user.is_admin = True
        response = await self.client.patch(self.url('triage'), json=patch)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['team']['slug'], self.foreign_team)

    async def test_created_by_is_first_version_writer(self) -> None:
        response = await self.client.post(
            self.url(),
            json={'name': 'Triage', 'slug': 'triage', 'team': self.team},
        )
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.client.patch(
            self.url('triage'),
            json=[{'op': 'replace', 'path': '/name', 'value': 'Triage 2'}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        # Give version 1 a different writer than version 2.
        await self.graph.execute(
            """
            MATCH (v:AgentVersion {{n: 1}})-[:VERSION_OF]->(a:Agent)
                  -[:BELONGS_TO]->(:Organization {{slug: {org}}})
            SET v.created_by = 'author@example.com'
            RETURN v.n AS n
            """,
            {'org': self.org},
            ['n'],
        )
        response = await self.client.get(self.url('triage'))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['version'], 2)
        self.assertEqual(body['created_by'], 'author@example.com')
        self.assertEqual(body['updated_by'], self.email)

    async def test_unknown_organization_is_not_found(self) -> None:
        response = await self.client.get(self.url(org='no-such-org'))
        self.assertEqual(response.status_code, 404, response.text)

    async def test_service_account_needs_membership(self) -> None:
        account = models.ServiceAccount(
            slug=f'sa-{self.org}', display_name='Robot'
        )

        async def service_account() -> permissions.AuthContext:
            return permissions.AuthContext(
                service_account=account,
                auth_method='client_credentials',
                permissions=set(ALL_PERMISSIONS),
            )

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            service_account
        )
        response = await self.client.get(self.url())
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'organization_forbidden'
        )


class EnsureServiceAccountTests(unittest.IsolatedAsyncioTestCase):
    """Tests for :func:`agents.ensure_service_account`."""

    async def test_slug_conflict_on_every_attempt_is_409(self) -> None:
        db = mock.AsyncMock()
        conflict = psycopg.errors.UniqueViolation()
        # Fast path read, then per attempt: read, slug check, create.
        db.execute.side_effect = [[]] + [
            [],
            [{'id': 'other'}],
            conflict,
        ] * 3

        async def locked(_key: str, work: typing.Any) -> typing.Any:
            return await work(db.execute)

        db.locked.side_effect = locked
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await agents.ensure_service_account(db, 'agent-1', 'Triage')
        self.assertEqual(ctx.exception.status_code, 409)


class DescribeTests(unittest.IsolatedAsyncioTestCase):
    """Tests for :func:`agents._describe`."""

    def setUp(self) -> None:
        self.db = mock.AsyncMock()
        self.anthropic = mock.MagicMock(spec=AnthropicClient)
        self.anthropic.available = True
        self.auth = mock.MagicMock()
        self.current = agents.AgentSnapshot(
            name='Triage',
            slug='triage',
            description='Sorts new tickets.',
            team='ops',
            prompt_ref='agents/engineering.triage@stable',
            prompt_version=2,
        )
        prompt = mock.MagicMock()
        patchers = [
            mock.patch.object(
                agents.prompt_resolve,
                'fetch_prompt',
                mock.AsyncMock(return_value=(prompt, 2)),
            ),
            mock.patch.object(
                agents.prompt_resolve,
                'fetch_version',
                mock.AsyncMock(
                    return_value=mock.MagicMock(system='Sort tickets.')
                ),
            ),
            mock.patch.object(
                agents,
                '_find_subagents',
                mock.AsyncMock(return_value={'a-2': {'name': 'Fixer'}}),
            ),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(agents.prompted, 'complete')
        self.complete = patcher.start()
        self.addCleanup(patcher.stop)
        self.answer('Sorts tickets with Fixer.')

    def answer(self, text: str, degraded: bool = False) -> None:
        self.complete.return_value = CompletionResult(
            data=prompted.Description(description=text), degraded=degraded
        )

    async def describe(
        self, target: agents.AgentSnapshot, current: typing.Any = None
    ) -> str | None:
        return await agents._describe(
            self.db,
            self.anthropic,
            'org-1',
            'engineering',
            target,
            current,
            self.auth,
        )

    async def test_unchanged_keeps_description(self) -> None:
        # A change to a field that the description does not read.
        target = self.current.model_copy(update={'icon': 'bot'})
        self.assertEqual(
            await self.describe(target, self.current), 'Sorts new tickets.'
        )
        self.complete.assert_not_awaited()

    async def test_change_writes_description(self) -> None:
        target = self.current.model_copy(
            update={
                'description': 'Sent by the client.',
                'prompt_version': 3,
                'tools': {
                    'imbi.list_projects': common_models.AgentToolConfig()
                },
                'subagents': [
                    common_models.AgentSubagent(
                        agent_id='a-2', instructions='Fix.'
                    ),
                    common_models.AgentSubagent(agent_id='gone'),
                ],
            }
        )
        self.assertEqual(
            await self.describe(target, self.current),
            'Sorts tickets with Fixer.',
        )
        sent = json.loads(self.complete.call_args.args[3])
        self.assertEqual(
            sent,
            {
                'name': 'Triage',
                'system_prompt': 'Sort tickets.',
                'tools': ['imbi.list_projects'],
                'subagents': [{'name': 'Fixer', 'instructions': 'Fix.'}],
            },
        )

    async def test_empty_description_is_filled(self) -> None:
        current = self.current.model_copy(update={'description': None})
        self.assertEqual(
            await self.describe(current, current), 'Sorts tickets with Fixer.'
        )

    async def test_no_answer_keeps_description(self) -> None:
        self.answer('', degraded=True)
        target = self.current.model_copy(update={'name': 'Sorter'})
        self.assertEqual(
            await self.describe(target, self.current), 'Sorts new tickets.'
        )
        self.anthropic.available = False
        self.assertEqual(
            await self.describe(target, self.current), 'Sorts new tickets.'
        )

    async def test_create_ignores_sent_description(self) -> None:
        self.anthropic.available = False
        target = self.current.model_copy(update={'description': 'Sent.'})
        self.assertIsNone(await self.describe(target))

    async def test_nothing_to_describe(self) -> None:
        target = agents.AgentSnapshot(name='Empty', slug='empty', team='ops')
        self.assertIsNone(await self.describe(target))
        self.complete.assert_not_awaited()

    async def test_apply_fills_empty_description(self) -> None:
        existing = {
            'id': 'agent-1',
            'name': 'Triage',
            'slug': 'triage',
            'team': {'slug': 'ops'},
            'prompt_ref': 'agents/engineering.triage@stable',
            'prompt_version': 2,
            'enabled': True,
            '_latest': 2,
        }
        with (
            mock.patch.object(agents, '_execute') as execute,
            mock.patch.object(agents, '_fetch_agent') as fetch,
        ):
            await agents._apply(
                self.db,
                'org-1',
                'engineering',
                existing,
                agents._snapshot_of(existing),
                True,
                None,
                self.auth,
                anthropic=self.anthropic,
            )
        fetch.assert_awaited_once()
        _db, _org, _slug, _statements, n, target, _current = (
            execute.await_args.args
        )
        self.assertEqual(n, 3)
        self.assertEqual(target.description, 'Sorts tickets with Fixer.')

    async def test_apply_no_answer_skips_write(self) -> None:
        # No description and no other change: nothing is written, so a
        # concurrent disable is not overwritten with a stale enabled.
        self.answer('', degraded=True)
        existing = {
            'id': 'agent-1',
            'name': 'Triage',
            'slug': 'triage',
            'team': {'slug': 'ops'},
            'prompt_ref': 'agents/engineering.triage@stable',
            'prompt_version': 2,
            'enabled': True,
            '_latest': 2,
        }
        with mock.patch.object(agents, '_execute') as execute:
            result = await agents._apply(
                self.db,
                'org-1',
                'engineering',
                existing,
                agents._snapshot_of(existing),
                True,
                None,
                self.auth,
                anthropic=self.anthropic,
            )
        self.assertIs(result, existing)
        execute.assert_not_awaited()


class CheckMemoryTests(unittest.TestCase):
    def _auth(self, *held: str) -> permissions.AuthContext:
        return permissions.AuthContext(
            user=None,
            session_id='s',
            auth_method='jwt',
            permissions=set(held),
        )

    def _settings(self, **memory: typing.Any) -> common_models.AgentSettings:
        return common_models.AgentSettings.model_validate({'memory': memory})

    def test_memory_needs_permissions(self) -> None:
        off = self._settings()
        on = self._settings(enabled=True)
        wide = self._settings(enabled=True, read=['org/'], write=['projects/'])
        for auth, new, old, needed in (
            (self._auth(), on, off, 'memory:read'),
            (self._auth('memory:read'), wide, on, 'memory:write'),
            # A write folder is also a read folder.
            (
                self._auth('memory:write'),
                self._settings(enabled=True, write=['projects/']),
                on,
                'memory:read',
            ),
        ):
            with self.assertRaises(fastapi.HTTPException) as ctx:
                agents._check_memory(auth, new, old)
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertIn(needed, str(ctx.exception.detail))
        # Kept folders and turning memory off need nothing.
        agents._check_memory(self._auth(), wide, wide)
        agents._check_memory(self._auth(), off, wide)
        agents._check_memory(
            self._auth('memory:read', 'memory:write'), wide, None
        )

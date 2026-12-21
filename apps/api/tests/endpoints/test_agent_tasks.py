"""Tests for the agent task endpoints and the agent service accounts.

These run against the live Postgres that ``root:services`` boots: the
graph for organizations, agents, and service accounts, and the
``tickets`` schema for task state. Each test makes its own
organizations, so tests do not share task counters.

The caller is a member of ``org`` and ``other_org``, and not of
``foreign_org``.
"""

import asyncio
import datetime
import decimal
import json
import typing
import unittest
import uuid
from unittest import mock

import fastapi
import httpx
import slugify
from psycopg import sql
from psycopg.types import json as pg_json

from apps.api.tests import support
from imbi.api import (
    harness,
    models,
    preferences,
    secret_broker,
    swarms,
    tickets,
    workflows,
)
from imbi.api.auth import permissions
from imbi.api.endpoints import agents
from imbi.api.endpoints import tickets as tickets_api
from imbi.api.graph_sql import props_template
from imbi.api.harness import auth as harness_auth
from imbi.api.workflows import ticket_trigger
from imbi.common import graph
from imbi.common import models as imbi_models

ALL_PERMISSIONS = frozenset(
    {
        'agent:create',
        'agent:delete',
        'ticket:read',
        'ticket:create',
        'ticket:manage',
        'ticket:resolve',
        'ticket:check',
        'ticket:delete',
    }
)


class AgentTaskTestCase(support.InternalServiceTestCase):
    """Fixtures: two organizations, a team, a project, and a member."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        suffix = uuid.uuid4().hex[:10]
        self.org = f'at-{suffix}'
        self.other_org = f'at-other-{suffix}'
        self.foreign_org = f'at-foreign-{suffix}'
        self.team_id = f'team-{suffix}'
        # No 't-' in the slug, so that q='t-3' matches only T-3
        self.project_id = f'proj-{suffix}'
        self.member = f'member-{suffix}@example.com'
        self.email = f'dev-{suffix}@example.com'
        self.user_id = f'dev-{suffix}'

        await graph.initialize()
        await tickets.initialize()
        await harness.initialize()
        # The task delete reads secrets.resolutions.
        await secret_broker.initialize()
        # The run grouping of the task list reads workflow_runtime.runs.
        await workflows.initialize()
        # A lost runner reads swarms.project_runs (ADR 0029).
        await swarms.initialize()
        # The PM agent reads the availability of people (PRD G3).
        await preferences.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.pool = tickets.create_pool()
        await self.pool.open()
        self.store = tickets.TicketStore(self.pool)
        self.harness = harness.HarnessStore(self.pool)
        self.addAsyncCleanup(self._cleanup)

        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org},
                                     name: {org}}})
            CREATE (x:Organization {{id: {other}, slug: {other},
                                     name: {other}}})
            CREATE (f:Organization {{id: {foreign}, slug: {foreign},
                                     name: {foreign}}})
            CREATE (t:Team {{id: {team}, slug: {team}, name: 'Ops'}})
            CREATE (t)-[:BELONGS_TO]->(o)
            CREATE (p:Project {{id: {project}, slug: {project},
                                name: 'Billing'}})
            CREATE (p)-[:OWNED_BY]->(t)
            CREATE (u:User {{id: {member}, email: {member},
                             display_name: 'Member', is_active: true}})
            CREATE (u)-[:MEMBER_OF {{role: 'developer'}}]->(o)
            CREATE (d:User {{id: {user_id}, email: {email},
                             display_name: 'Dev User', is_active: true}})
            CREATE (d)-[:MEMBER_OF {{role: 'developer'}}]->(o)
            CREATE (d)-[:MEMBER_OF {{role: 'developer'}}]->(x)
            RETURN o.id AS id
            """,
            {
                'org': self.org,
                'other': self.other_org,
                'foreign': self.foreign_org,
                'team': self.team_id,
                'project': self.project_id,
                'member': self.member,
                'user_id': self.user_id,
                'email': self.email,
            },
            ['id'],
        )

        self.permissions = set(ALL_PERMISSIONS)
        self.user = models.User(
            id=self.user_id,
            email=self.email,
            display_name='Dev User',
            is_active=True,
            is_admin=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.auth_method: typing.Literal['jwt', 'api_key'] = 'jwt'

        async def current_user() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=self.user,
                session_id='test-session',
                auth_method=self.auth_method,
                permissions=set(self.permissions),
            )

        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: self.graph
        overrides[tickets._inject_store] = lambda: self.store
        overrides[harness._inject_store] = lambda: self.harness

        async def harness_caller(
            request: fastapi.Request,
            db: graph.Pool,
            store: harness.Store,
            credentials: harness_auth.Credentials,
        ) -> harness_auth.HarnessCaller:
            # A real agent token takes the real path; anything else is
            # the caller of the get_current_user override.
            if credentials and harness.tokens.is_agent_token(
                credentials.credentials
            ):
                return await harness_auth.harness_caller(
                    request, db, store, credentials
                )
            return harness_auth.HarnessCaller(
                await overrides[permissions.get_current_user]()
            )

        overrides[harness_auth.harness_caller] = harness_caller
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )

    async def join_team(self) -> None:
        """Make the caller a member of the team, as an agent create
        needs."""
        await self.graph.execute(
            """
            MATCH (u:User {{id: {user_id}}}), (t:Team {{id: {team}}})
            CREATE (u)-[:MEMBER_OF]->(t)
            RETURN t.id AS id
            """,
            {'user_id': self.user_id, 'team': self.team_id},
            ['id'],
        )

    async def without_review(self) -> None:
        """Close agent tickets on every outcome for the rest of the test.
        A person made the test tickets, so they would go to their owner
        as ``needs_review`` instead."""
        patcher = mock.patch.object(
            tickets.store, '_needs_review', return_value=False
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _cleanup(self) -> None:
        await self.client.aclose()
        for org in (self.org, self.other_org, self.foreign_org):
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
                    self.foreign_org,
                    self.team_id,
                    self.project_id,
                    self.member,
                    self.user_id,
                ]
            },
            ['ok'],
        )
        async with self.pool.connection() as conn:
            # The relation keys RESTRICT the delete of a task.
            for table in ('ticket_dependencies', 'ticket_projects'):
                await conn.execute(
                    sql.SQL(
                        'DELETE FROM {} WHERE organization_id = ANY(%s)'
                    ).format(sql.Identifier('tickets', table)),
                    ([self.org, self.other_org, self.foreign_org],),
                )
            await conn.execute(
                'DELETE FROM tickets.tickets WHERE organization_id = ANY(%s)',
                ([self.org, self.other_org, self.foreign_org],),
            )
            await conn.execute(
                'DELETE FROM tickets.ticket_id_sequences'
                ' WHERE organization_id = ANY(%s)',
                ([self.org, self.other_org, self.foreign_org],),
            )
        await self.pool.close()
        await self.graph.close()

    # -- Fixtures ------------------------------------------------------

    async def act_as_service_account(self, *, member: bool) -> None:
        """Authenticate as a service account, a member of ``org`` or not."""
        account = models.ServiceAccount(
            slug=f'sa-{self.org}', display_name='Robot'
        )
        if member:
            await self.graph.execute(
                """
                MATCH (o:Organization {{slug: {org}}})
                CREATE (s:ServiceAccount {{id: {slug}, slug: {slug}}})
                CREATE (s)-[:MEMBER_OF]->(o)
                RETURN s.slug AS slug
                """,
                {'org': self.org, 'slug': account.slug},
                ['slug'],
            )
            self.addAsyncCleanup(
                self.graph.execute,
                'MATCH (s:ServiceAccount {{slug: {slug}}}) DETACH DELETE s'
                ' RETURN 1 AS ok',
                {'slug': account.slug},
                ['ok'],
            )

        async def service_account() -> permissions.AuthContext:
            return permissions.AuthContext(
                service_account=account,
                auth_method='client_credentials',
                permissions=set(self.permissions),
            )

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            service_account
        )

    async def make_agent(
        self,
        slug: str = 'triage',
        *,
        org: str | None = None,
        name: str = 'Triage Bot',
        enabled: bool = True,
        settings: dict[str, typing.Any] | None = None,
        version: int = 3,
        prompt_version: int | None = 7,
    ) -> str:
        """Make an agent node without a service account; return its id.

        An agent made like this is the same as one made before agents
        had service accounts.
        """
        org = org or self.org
        agent_id = f'{slug}-{uuid.uuid4().hex[:8]}'
        props: dict[str, typing.Any] = {
            'id': agent_id,
            'slug': slug,
            'name': name,
            'enabled': enabled,
            'settings': json.dumps(settings or {}),
            'version': version,
            'prompt_version': prompt_version,
            'org_id': org,
            'created_at': '2026-10-07T12:00:00+00:00',
        }
        await self.graph.execute(
            'MATCH (o:Organization {{slug: {org_slug}}})'
            f' CREATE (a:Agent {props_template(props)})'
            ' CREATE (a)-[:BELONGS_TO]->(o)'
            ' RETURN a.id AS id',
            {**props, 'org_slug': org},
            ['id'],
        )
        return agent_id

    async def service_accounts(self, agent_id: str) -> list[dict[str, str]]:
        """Return the service accounts that the agent acts as."""
        records = await self.graph.execute(
            """
            MATCH (:Agent {{id: {id}}})-[:ACTS_AS]->(s:ServiceAccount)
            OPTIONAL MATCH (s)-[m:MEMBER_OF]->(o:Organization)
            RETURN s.id AS id, s.slug AS slug, o.slug AS org, m.role AS role
            """,
            {'id': agent_id},
            ['id', 'slug', 'org', 'role'],
        )
        return [
            {k: graph.parse_agtype(v) for k, v in record.items()}
            for record in records
        ]

    #: The tickets path (ADR 0028). :class:`OldPathTests` uses the old.
    prefix = 'tickets'

    def url(self, path: str = '', org: str | None = None) -> str:
        return f'/organizations/{org or self.org}/{self.prefix}/{path}'

    async def create_task(
        self, org: str | None = None, **body: typing.Any
    ) -> httpx.Response:
        payload: dict[str, typing.Any] = {
            'agent_slug': 'triage',
            'title': 'Look at the build',
            'description': 'Find why the build fails.',
        }
        payload.update(body)
        return await self.client.post(self.url(org=org), json=payload)

    async def delegate(
        self, parent: dict[str, typing.Any]
    ) -> dict[str, typing.Any]:
        child, _ = await self.store.create(
            tickets.NewTask(
                organization_id=self.org,
                agent_id=parent['agent_id'],
                agent_version=1,
                prompt_version=None,
                service_account_id=parent['service_account_id'],
                title='Sub task',
                description='Delegated.',
                origin_kind='task',
                origin_id=str(parent['id']),
                origin={'kind': 'task', 'task_id': str(parent['id'])},
                idempotency_key=None,
                owner=self.email,
                budget=None,
            ),
            tickets.Actor('agent', parent['agent_id'], 'harness'),
            {},
        )
        return child

    async def open_session(self, task_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO tickets.sessions (id, ticket_id) VALUES (%s, %s)',
                (uuid.uuid4(), uuid.UUID(task_id)),
            )
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'running' WHERE id = %s",
                (uuid.UUID(task_id),),
            )

    async def bind(
        self, kind: str = ticket_trigger.KIND, **params: typing.Any
    ) -> None:
        """Activate a workflow of the org with a ``kind`` trigger
        (``ticket_state_changed``, ``ticket_commented``,
        ``ticket_fields_changed``, or ``ticket_labels_changed``), and
        register its outbox filter."""
        await workflows.initialize()
        filters = {
            ticket_trigger.KIND: (
                '_outbox_filter',
                ticket_trigger.has_bindings,
            ),
            ticket_trigger.COMMENT_KIND: (
                '_comment_filter',
                ticket_trigger.has_comment_bindings,
            ),
            ticket_trigger.FIELDS_KIND: (
                '_fields_filter',
                ticket_trigger.has_fields_bindings,
            ),
            ticket_trigger.LABELS_KIND: (
                '_labels_filter',
                ticket_trigger.has_labels_bindings,
            ),
        }
        filter_patch = mock.patch.object(tickets.store, *filters[kind])
        filter_patch.start()
        self.addCleanup(filter_patch.stop)
        definitions = workflows.WorkflowStore(self.pool)
        await definitions.create(
            self.org,
            'follow-up',
            workflows.Definition(
                name='Follow up',
                description='',
                owner_team_id='team',
                graph={'nodes': [], 'edges': []},
                settings={},
                validation={'issues': []},
                author='ops@example.com',
            ),
        )
        await definitions.activate(
            self.org,
            'follow-up',
            1,
            'ops@example.com',
            [workflows.Trigger('start', kind, params)],
        )

        async def cleanup() -> None:
            async with self.pool.connection() as conn:
                for table in ('trigger_bindings', 'workflows'):
                    await conn.execute(
                        f'DELETE FROM workflows.{table}'
                        ' WHERE organization_id = %s',
                        (self.org,),
                    )

        self.addAsyncCleanup(cleanup)

    async def event_types(self, short_id: str) -> list[str]:
        response = await self.client.get(self.url(f'{short_id}/events'))
        self.assertEqual(response.status_code, 200, response.text)
        return [event['type'] for event in response.json()]


class CreateTaskTests(AgentTaskTestCase):
    async def test_create_pins_versions_and_writes_event(self) -> None:
        agent_id = await self.make_agent(settings={'task_budget': '5'})
        response = await self.create_task(project_ids=[self.project_id])
        self.assertEqual(response.status_code, 201, response.text)
        task = response.json()
        self.assertEqual(task['short_id'], 'T-1')
        self.assertEqual(task['agent_id'], agent_id)
        self.assertEqual(task['agent_version'], 3)
        self.assertEqual(task['prompt_version'], 7)
        self.assertEqual(
            task['projects'],
            [{'project_id': self.project_id, 'project_slug': self.project_id}],
        )
        self.assertEqual(task['status'], 'queued')
        self.assertEqual(task['control'], 'run')
        self.assertEqual(task['owner'], self.email)
        self.assertEqual(task['origin'], {'kind': 'human', 'user': self.email})
        self.assertEqual(decimal.Decimal(task['budget']), 5)
        self.assertEqual(task['last_seq'], 1)

        response = await self.client.get(self.url('T-1/events'))
        (event,) = response.json()
        self.assertEqual(event['seq'], 1)
        self.assertEqual(event['type'], 'ticket.created')
        self.assertEqual(event['actor_kind'], 'human')
        self.assertEqual(event['actor_id'], self.email)
        self.assertEqual(event['channel'], 'web')
        self.assertEqual(event['payload']['agent_version'], 3)
        self.assertEqual(event['payload']['prompt_version'], 7)
        self.assertEqual(event['payload']['budget'], '5')
        self.assertEqual(event['payload']['title'], 'Look at the build')

    async def test_api_key_caller_writes_api_channel(self) -> None:
        await self.make_agent()
        self.auth_method = 'api_key'
        response = await self.create_task()
        self.assertEqual(response.status_code, 201, response.text)
        events = (await self.client.get(self.url('T-1/events'))).json()
        self.assertEqual(events[0]['channel'], 'api')

    async def test_slackbot_token_writes_slack_channel(self) -> None:
        await self.make_agent()
        await self.make_agent(org=self.foreign_org)

        async def slack_user() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=self.user,
                session_id='test-session',
                auth_method='jwt',
                channel='slack',
                permissions=set(self.permissions),
            )

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            slack_user
        )
        response = await self.create_task()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()['origin'], {'kind': 'human', 'user': self.email}
        )
        events = (await self.client.get(self.url('T-1/events'))).json()
        self.assertEqual(events[0]['actor_id'], self.email)
        self.assertEqual(events[0]['channel'], 'slack')
        # The bot cannot make a task in an org the user is not in.
        response = await self.create_task(org=self.foreign_org)
        self.assertEqual(response.status_code, 403, response.text)

    async def test_budget_can_be_lowered_not_raised(self) -> None:
        await self.make_agent(settings={'task_budget': '5'})
        response = await self.create_task(budget='2.5')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(decimal.Decimal(response.json()['budget']), 2.5)
        response = await self.create_task(budget='10')
        self.assertEqual(response.status_code, 422, response.text)

    async def test_no_agent_budget_means_no_task_budget(self) -> None:
        await self.make_agent()
        response = await self.create_task()
        self.assertIsNone(response.json()['budget'])
        response = await self.create_task(budget='3')
        self.assertEqual(decimal.Decimal(response.json()['budget']), 3)

    async def test_budget_out_of_column_range_is_422(self) -> None:
        await self.make_agent()
        for budget in ('1000000000', '0.0000001'):
            response = await self.create_task(budget=budget)
            self.assertEqual(response.status_code, 422, budget)

    async def test_disabled_agent_is_refused(self) -> None:
        await self.make_agent(enabled=False)
        response = await self.create_task()
        self.assertEqual(response.status_code, 409, response.text)

    async def test_legacy_project_id_is_one_project(self) -> None:
        await self.make_agent()
        response = await self.create_task(project_id=self.project_id)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            [p['project_id'] for p in response.json()['projects']],
            [self.project_id],
        )
        response = await self.create_task(
            project_id=self.project_id, project_ids=[self.project_id]
        )
        self.assertEqual(response.status_code, 422, response.text)

    async def test_unknown_agent_or_project_is_refused(self) -> None:
        await self.make_agent()
        response = await self.create_task(agent_slug='nope')
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.create_task(project_ids=['nope'])
        self.assertEqual(response.status_code, 422, response.text)

    async def test_unknown_org_is_404(self) -> None:
        response = await self.create_task(org='no-such-org')
        self.assertEqual(response.status_code, 404, response.text)

    async def test_idempotent_repeat_returns_first_task(self) -> None:
        await self.make_agent()
        await self.make_agent(org=self.other_org)
        first = await self.create_task(idempotency_key='k-1')
        self.assertEqual(first.status_code, 201, first.text)
        repeat = await self.create_task(idempotency_key='k-1', title='Other')
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()['id'], first.json()['id'])
        self.assertEqual(repeat.json()['title'], 'Look at the build')
        # The key is per organization.
        other = await self.create_task(self.other_org, idempotency_key='k-1')
        self.assertEqual(other.status_code, 201, other.text)
        self.assertNotEqual(other.json()['id'], first.json()['id'])
        # The repeat took no short id.
        response = await self.create_task()
        self.assertEqual(response.json()['short_id'], 'T-2')

    async def test_workflow_step_key_is_refused(self) -> None:
        await self.make_agent()
        key = f'{uuid.uuid4()}:ask'
        response = await self.create_task(idempotency_key=key)
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.post(
            self.url(),
            json={
                'agent_slug': 'triage',
                'title': 'T',
                'description': 'D',
            },
            headers={'Idempotency-Key': key},
        )
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.create_task(idempotency_key='ask:1')
        self.assertEqual(response.status_code, 201, response.text)

    async def test_idempotency_key_is_per_principal(self) -> None:
        await self.make_agent()
        mine = await self.create_task(idempotency_key='shared')
        self.user = models.User(
            id=self.member,
            email=self.member,
            display_name='Member',
            is_active=True,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        theirs = await self.create_task(idempotency_key='shared')
        self.assertEqual(theirs.status_code, 201, theirs.text)
        self.assertNotEqual(theirs.json()['id'], mine.json()['id'])
        self.assertEqual(theirs.json()['owner'], self.member)
        repeat = await self.create_task(idempotency_key='shared')
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()['id'], theirs.json()['id'])

    async def test_short_ids_count_per_organization(self) -> None:
        await self.make_agent()
        await self.make_agent(org=self.other_org)
        ids = [(await self.create_task()).json()['short_id'] for _ in '12']
        other = (await self.create_task(self.other_org)).json()['short_id']
        self.assertEqual(ids, ['T-1', 'T-2'])
        self.assertEqual(other, 'T-1')

    async def test_service_account_cannot_create(self) -> None:
        await self.make_agent()
        await self.act_as_service_account(member=True)
        response = await self.create_task()
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('requires user authentication', response.text)
        response = await self.client.get(self.url())
        self.assertEqual(response.status_code, 200, response.text)


class TriggerOriginTests(AgentTaskTestCase):
    """Tasks that the scheduler and the gateway make (P6, CC9).

    ``creator`` holds ``ticket:create`` through a role of this
    test; ``bystander`` is a member with a role that grants nothing.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.make_agent()
        suffix = uuid.uuid4().hex[:10]
        self.creator = f'creator-{suffix}@example.com'
        self.bystander = f'bystander-{suffix}@example.com'
        self.webhook_id = f'wh-{suffix}'
        self.other_webhook_id = f'wh-other-{suffix}'
        self.unset_webhook_id = f'wh-unset-{suffix}'
        grants, nothing = f'at-grants-{suffix}', f'at-nothing-{suffix}'
        await self.graph.execute(
            """
            MATCH (o:Organization {{slug: {org}}})
            MATCH (x:Organization {{slug: {other}}})
            MERGE (p:Permission {{name: 'ticket:create'}})
            CREATE (g:Role {{slug: {grants}, name: {grants}}})
            CREATE (n:Role {{slug: {nothing}, name: {nothing}}})
            CREATE (g)-[:GRANTS]->(p)
            CREATE (c:User {{id: {creator}, email: {creator},
                             display_name: 'Creator', is_active: true,
                             is_admin: false}})
            CREATE (b:User {{id: {bystander}, email: {bystander},
                             display_name: 'Bystander', is_active: true,
                             is_admin: false}})
            CREATE (c)-[:MEMBER_OF {{role: {grants}}}]->(o)
            CREATE (c)-[:MEMBER_OF {{role: {grants}}}]->(x)
            CREATE (b)-[:MEMBER_OF {{role: {nothing}}}]->(o)
            CREATE (w:Webhook {{id: {wh}, slug: {wh}, name: {wh},
                                created_by: {creator}}})
            CREATE (w)-[:BELONGS_TO]->(o)
            CREATE (v:Webhook {{id: {wh_other}, slug: {wh_other},
                                name: {wh_other}, created_by: {creator}}})
            CREATE (v)-[:BELONGS_TO]->(x)
            CREATE (u:Webhook {{id: {wh_unset}, slug: {wh_unset},
                                name: {wh_unset}}})
            CREATE (u)-[:BELONGS_TO]->(o)
            RETURN o.id AS id
            """,
            {
                'org': self.org,
                'other': self.other_org,
                'grants': grants,
                'nothing': nothing,
                'creator': self.creator,
                'bystander': self.bystander,
                'wh': self.webhook_id,
                'wh_other': self.other_webhook_id,
                'wh_unset': self.unset_webhook_id,
            },
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (n) WHERE n.slug IN {slugs} OR n.email IN {emails}'
            ' DETACH DELETE n RETURN 1 AS ok',
            {
                'slugs': [
                    grants,
                    nothing,
                    self.webhook_id,
                    self.other_webhook_id,
                    self.unset_webhook_id,
                ],
                'emails': [self.creator, self.bystander],
            },
            ['ok'],
        )

    def schedule(
        self,
        task_id: str = 'st-1',
        accountable: str | None = None,
        org: str | None = '',
        key: str | None = None,
    ) -> dict[str, str]:
        """Return the headers that the scheduler sends for a run."""
        headers = {
            'X-Imbi-Scheduled-Task': task_id,
            'X-Imbi-Scheduled-Task-Accountable': accountable or self.creator,
        }
        if org is not None:
            headers['X-Imbi-Scheduled-Task-Org'] = org or self.org
        if key is not None:
            headers['Idempotency-Key'] = key
        return headers

    def delivery(
        self, webhook_id: str | None = None, delivery_id: str = 'd-1'
    ) -> dict[str, str]:
        """Return the headers that the gateway sends for a delivery."""
        return {
            'X-Imbi-Webhook': webhook_id or self.webhook_id,
            'X-Imbi-Delivery': delivery_id,
        }

    async def post(
        self, headers: dict[str, str], **body: typing.Any
    ) -> httpx.Response:
        payload: dict[str, typing.Any] = {
            'agent_slug': 'triage',
            'title': 'Nightly audit',
            'description': 'Audit the dependencies.',
        }
        payload.update(body)
        return await self.client.post(
            self.url(), json=payload, headers=headers
        )

    def assert_refused(self, response: httpx.Response, error: str) -> None:
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()['detail']['error'], error)

    async def test_schedule_run_makes_one_task(self) -> None:
        await self.act_as_internal_service('imbi-scheduler')
        first = await self.post(self.schedule(key='run-1'))
        self.assertEqual(first.status_code, 201, first.text)
        task = first.json()
        origin = {'kind': 'schedule', 'scheduled_task_id': 'st-1'}
        self.assertLessEqual(origin.items(), task['origin'].items())
        self.assertEqual(task['idempotency_key'], 'run-1')
        # The person who made the scheduler task owns the agent task.
        self.assertEqual(task['owner'], self.creator)
        # No dispatch yet (D2): the task waits.
        self.assertEqual(task['status'], 'queued')

        # A retry of the same run returns the first task.
        repeat = await self.post(self.schedule(key='run-1'), title='Other')
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()['id'], task['id'])
        # The next run, and the same key from another schedule, are new.
        for headers in (
            self.schedule(key='run-2'),
            self.schedule('st-2', key='run-1'),
        ):
            response = await self.post(headers)
            self.assertEqual(response.status_code, 201, response.text)
            self.assertNotEqual(response.json()['id'], task['id'])

        (event,) = (await self.client.get(self.url('T-1/events'))).json()
        self.assertEqual(event['type'], 'ticket.created')
        self.assertEqual(event['actor_kind'], 'system')
        self.assertEqual(event['actor_id'], 'imbi-scheduler')
        self.assertEqual(event['payload']['origin'], origin)

    async def test_schedule_accountable_needs_agent_task_create(
        self,
    ) -> None:
        """The person who last changed the scheduler task must qualify.

        When a second person patches the target of the scheduler task,
        the scheduler sends that person as accountable, so a patch by a
        member who cannot make agent tasks makes runs that are refused.
        """
        await self.act_as_internal_service('imbi-scheduler')
        # A member whose role does not grant it, a service account, and
        # a person who is not in the org.
        for accountable in (
            self.bystander,
            'imbi-scheduler',
            'stranger@example.com',
        ):
            with self.subTest(accountable=accountable):
                response = await self.post(
                    self.schedule(accountable=accountable)
                )
                self.assert_refused(response, 'owner_forbidden')

    async def test_schedule_must_be_in_the_org(self) -> None:
        await self.act_as_internal_service('imbi-scheduler')
        for org in (self.other_org, None):
            with self.subTest(org=org):
                response = await self.post(self.schedule(org=org))
                self.assert_refused(response, 'origin_forbidden')

    async def test_body_cannot_name_the_owner(self) -> None:
        """An ``owner`` in the body does not change the owner."""
        await self.act_as_internal_service('imbi-scheduler')
        response = await self.post(self.schedule(), owner=self.bystander)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['owner'], self.creator)

    async def test_webhook_delivery_makes_one_task(self) -> None:
        await self.act_as_internal_service('imbi-gateway')
        first = await self.post(self.delivery(), idempotency_key='d-1/triage')
        self.assertEqual(first.status_code, 201, first.text)
        task = first.json()
        origin = {
            'kind': 'webhook',
            'webhook_id': self.webhook_id,
            'delivery_id': 'd-1',
        }
        self.assertLessEqual(origin.items(), task['origin'].items())
        # The person who last set the rules of the webhook owns it.
        self.assertEqual(task['owner'], self.creator)
        self.assertEqual(task['status'], 'queued')
        repeat = await self.post(self.delivery(), idempotency_key='d-1/triage')
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()['id'], task['id'])
        (event,) = (await self.client.get(self.url('T-1/events'))).json()
        self.assertEqual(event['payload']['origin'], origin)
        self.assertEqual(event['actor_id'], 'imbi-gateway')

    async def test_webhook_must_be_in_the_org(self) -> None:
        await self.act_as_internal_service('imbi-gateway')
        response = await self.post(self.delivery(self.other_webhook_id))
        self.assert_refused(response, 'origin_forbidden')
        response = await self.post(self.delivery('no-such-webhook'))
        self.assertEqual(response.status_code, 422, response.text)

    async def test_webhook_needs_a_person_who_can_create(self) -> None:
        await self.act_as_internal_service('imbi-gateway')
        with self.assertLogs('imbi.api.endpoints.tickets', 'WARNING'):
            response = await self.post(self.delivery(self.unset_webhook_id))
        self.assert_refused(response, 'owner_forbidden')
        await self.graph.execute(
            'MATCH (w:Webhook {{id: {id}}}) SET w.created_by = {email}'
            ' RETURN w.id AS id',
            {'id': self.webhook_id, 'email': self.bystander},
            ['id'],
        )
        response = await self.post(self.delivery())
        self.assert_refused(response, 'owner_forbidden')

    async def test_service_names_its_origin(self) -> None:
        await self.act_as_internal_service('imbi-scheduler')
        response = await self.post({})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('X-Imbi-Scheduled-Task', response.text)
        # A webhook origin from the scheduler is not a schedule origin.
        response = await self.post(self.delivery())
        self.assertEqual(response.status_code, 422, response.text)

    async def test_person_cannot_name_an_origin(self) -> None:
        for headers in (
            self.schedule(),
            {'X-Imbi-Scheduled-Task-Accountable': self.creator},
            self.delivery(),
        ):
            with self.subTest(headers=headers):
                response = await self.post(headers)
                self.assert_refused(response, 'origin_forbidden')
        response = await self.post({}, owner=self.member)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['origin']['kind'], 'human')
        self.assertEqual(response.json()['owner'], self.email)

    async def test_origin_does_not_change(self) -> None:
        await self.act_as_internal_service('imbi-scheduler')
        created = await self.post(self.schedule())
        self.assertEqual(created.status_code, 201, created.text)
        await self.store.set_owner(
            self.org,
            'T-1',
            self.email,
            tickets.Actor('human', self.email, 'web'),
        )
        task = await self.store.get(self.org, 'T-1')
        assert task is not None
        self.assertEqual(task['owner'], self.email)
        self.assertEqual(
            task['origin'], {'kind': 'schedule', 'scheduled_task_id': 'st-1'}
        )


class ReadTaskTests(AgentTaskTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.make_agent()
        await self.make_agent('deploy', name='Deployer')
        await self.make_agent(org=self.other_org)
        await self.create_task(title='Fix the build')
        await self.create_task(
            agent_slug='deploy', title='Ship it', project_ids=[self.project_id]
        )
        await self.create_task(title='Rotate keys')

    async def list_tasks(self, **params: typing.Any) -> list[typing.Any]:
        response = await self.client.get(self.url(), params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return typing.cast('list[typing.Any]', response.json())

    async def list_ids(self, **params: typing.Any) -> list[str]:
        return [task['short_id'] for task in await self.list_tasks(**params)]

    async def test_get_by_short_id(self) -> None:
        response = await self.client.get(self.url('t-2'))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['title'], 'Ship it')
        response = await self.client.get(self.url('T-99'))
        self.assertEqual(response.status_code, 404, response.text)

    async def test_list_is_newest_first(self) -> None:
        self.assertEqual(await self.list_ids(), ['T-3', 'T-2', 'T-1'])

    async def test_list_pages_with_cursor(self) -> None:
        response = await self.client.get(self.url(), params={'limit': 2})
        self.assertEqual(
            [t['short_id'] for t in response.json()], ['T-3', 'T-2']
        )
        next_link = response.links['next']['url']
        response = await self.client.get(next_link)
        self.assertEqual([t['short_id'] for t in response.json()], ['T-1'])
        self.assertNotIn('next', response.links)
        response = await self.client.get(self.url(), params={'cursor': 'x'})
        self.assertEqual(response.status_code, 400, response.text)

    async def test_text_query(self) -> None:
        self.assertEqual(await self.list_ids(q='BUILD'), ['T-1'])
        self.assertEqual(await self.list_ids(q='t-3'), ['T-3'])
        self.assertEqual(await self.list_ids(q='deployer'), ['T-2'])
        self.assertEqual(await self.list_ids(q=self.project_id), ['T-2'])
        self.assertEqual(await self.list_ids(q='%'), [])

    async def test_project_filter(self) -> None:
        self.assertEqual(
            await self.list_ids(project_id=self.project_id), ['T-2']
        )
        self.assertEqual(await self.list_ids(project_id='unknown'), [])
        counts = await self.client.get(
            self.url('counts'), params={'project_id': self.project_id}
        )
        self.assertEqual(sum(counts.json().values()), 1, counts.text)
        for short_id, status in (('T-2', 200), ('T-1', 404)):
            response = await self.client.get(
                self.url(f'{short_id}/position'),
                params={'project_id': self.project_id},
            )
            self.assertEqual(response.status_code, status, response.text)

    async def test_text_query_highlights(self) -> None:
        def highlights() -> typing.Any:
            return [task['highlights'] for task in found]

        found = await self.list_tasks(q='BUILD')
        self.assertEqual(
            highlights(),
            [
                [
                    {
                        'field': 'title',
                        'id': None,
                        'parts': [
                            {'text': 'Fix the ', 'match': False},
                            {'text': 'build', 'match': True},
                        ],
                    }
                ]
            ],
        )
        found = await self.list_tasks(q='deployer')
        self.assertEqual(
            highlights(),
            [
                [
                    {
                        'field': 'agent',
                        'id': found[0]['agent_id'],
                        'parts': [{'text': 'Deployer', 'match': True}],
                    }
                ]
            ],
        )
        found = await self.list_tasks(q=self.project_id)
        self.assertEqual(
            highlights(),
            [
                [
                    {
                        'field': 'project',
                        'id': self.project_id,
                        'parts': [{'text': self.project_id, 'match': True}],
                    }
                ]
            ],
        )
        found = await self.list_tasks(q='t')
        self.assertEqual(
            found[0]['highlights'][0],
            {
                'field': 'short_id',
                'id': None,
                'parts': [
                    {'text': 'T', 'match': True},
                    {'text': '-3', 'match': False},
                ],
            },
        )
        found = await self.list_tasks()
        self.assertEqual(highlights(), [[], [], []])

    async def test_project_icons(self) -> None:
        async def icons() -> list[typing.Any]:
            return [task['project_icons'] for task in await self.list_tasks()]

        self.assertEqual(await icons(), [{}, {}, {}])
        type_id = f'type-{self.project_id}'
        await self.graph.execute(
            'MATCH (p:Project {{id: {project}}})'
            ' CREATE (t:ProjectType {{id: {type}, slug: {type},'
            ' icon: {icon}}})'
            ' CREATE (p)-[:TYPE]->(t)'
            ' RETURN t.id AS id',
            {'project': self.project_id, 'type': type_id, 'icon': 'server'},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (t:ProjectType {{id: {id}}}) DETACH DELETE t'
            ' RETURN 1 AS ok',
            {'id': type_id},
            ['ok'],
        )
        self.assertEqual(await icons(), [{}, {self.project_id: 'server'}, {}])
        await self.graph.execute(
            'MATCH (p:Project {{id: {project}}}) SET p.icon = {icon}'
            ' RETURN p.id AS id',
            {'project': self.project_id, 'icon': 'si-github'},
            ['id'],
        )
        self.assertEqual(
            await icons(), [{}, {self.project_id: 'si-github'}, {}]
        )

    async def test_filters(self) -> None:
        await self.client.post(self.url('T-1/pause'))
        await self.client.post(self.url('T-2/cancel'))
        self.assertEqual(
            await self.list_ids(status=['paused', 'closed']), ['T-2', 'T-1']
        )
        self.assertEqual(await self.list_ids(status='queued'), ['T-3'])
        deploy = (await self.client.get(self.url('T-2'))).json()['agent_id']
        self.assertEqual(await self.list_ids(agent_id=deploy), ['T-2'])
        await self.client.post(
            self.url('T-3/reassign'), json={'owner': self.member}
        )
        self.assertEqual(await self.list_ids(owner=self.member), ['T-3'])
        self.assertEqual(await self.list_ids(mine='true'), ['T-2', 'T-1'])
        builder = (await self.client.get(self.url('T-1'))).json()['agent_id']
        self.assertEqual(
            await self.list_ids(agent_id=[deploy, builder]),
            ['T-3', 'T-2', 'T-1'],
        )
        self.assertEqual(
            await self.list_ids(owner=[self.member, self.email]),
            ['T-3', 'T-2', 'T-1'],
        )
        self.assertEqual(
            await self.list_ids(assignee=self.member, mine='true'),
            ['T-3', 'T-2', 'T-1'],
        )
        self.assertEqual(
            await self.list_ids(owner=self.member, agent_id=deploy), []
        )

    async def test_assignee_is_who_has_the_ticket(self) -> None:
        """A person ticket that the caller made for another person is
        theirs; an agent ticket is its owner's."""
        response = await self.client.post(
            self.url(),
            json={
                'assignee_kind': 'person',
                'assignee': self.member,
                'title': 'Review it',
                'description': 'Review the report.',
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            (await self.list_ids(owner=self.email))[:1], ['IMBI-1']
        )
        self.assertEqual(
            await self.list_ids(mine='true'), ['T-3', 'T-2', 'T-1']
        )
        self.assertEqual(
            await self.list_ids(assignee=self.member.upper()), ['IMBI-1']
        )
        counts = await self.client.get(
            self.url('counts'), params={'assignee': self.member}
        )
        self.assertEqual(sum(counts.json().values()), 1, counts.text)

    async def test_involved_and_handed_off(self) -> None:
        """``involved``: the caller owns the ticket or is its person
        assignee. ``handed_off``: the caller owns it and an agent or a
        different person has it."""
        for assignee in (self.member, self.email):
            response = await self.client.post(
                self.url(),
                json={
                    'assignee_kind': 'person',
                    'assignee': assignee,
                    'title': 'Review it',
                    'description': 'Review the report.',
                },
            )
            self.assertEqual(response.status_code, 201, response.text)
        # IMBI-2: the member owns it, the caller has it.
        for short_id in ('T-3', 'IMBI-2'):
            response = await self.client.post(
                self.url(f'{short_id}/reassign'), json={'owner': self.member}
            )
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            await self.list_ids(involved='true'),
            ['IMBI-2', 'IMBI-1', 'T-2', 'T-1'],
        )
        self.assertEqual(
            await self.list_ids(handed_off='true'), ['IMBI-1', 'T-2', 'T-1']
        )
        # The queued group also has held tickets.
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'held'"
                " WHERE organization_id = %s AND short_id = 'T-1'",
                (self.org,),
            )
        self.assertEqual(
            await self.list_ids(involved='true', group='queued'),
            ['T-2', 'IMBI-1', 'IMBI-2', 'T-1'],
        )
        for params, total in (
            ({'involved': 'true'}, 4),
            ({'handed_off': 'true'}, 3),
        ):
            response = await self.client.get(self.url('counts'), params=params)
            self.assertEqual(sum(response.json().values()), total, params)
        response = await self.client.get(
            self.url('T-2/position'), params={'handed_off': 'true'}
        )
        self.assertEqual(response.json(), {'group': 'queued', 'index': 0})
        for short_id, params in (
            ('T-3', {'involved': 'true'}),
            ('IMBI-2', {'handed_off': 'true'}),
        ):
            response = await self.client.get(
                self.url(f'{short_id}/position'), params=params
            )
            self.assertEqual(response.status_code, 404, short_id)

    async def test_projects(self) -> None:
        response = await self.client.get(self.url('T-2'))
        self.assertEqual(
            response.json()['projects'],
            [{'project_id': self.project_id, 'project_slug': self.project_id}],
        )
        response = await self.client.get(self.url('T-1'))
        self.assertEqual(response.json()['projects'], [])

    async def open_request(
        self,
        short_id: str,
        title: str,
        expires_at: datetime.datetime | None = None,
    ) -> None:
        await self.store.open_request(
            self.org,
            short_id,
            tickets.NewRequest(
                kind='feedback',
                title=title,
                why=None,
                options=None,
                artifacts=None,
                artifact_digests=None,
                expires_at=expires_at,
                session_id=None,
            ),
            tickets.Actor('agent', 'triage', 'harness'),
        )

    async def waiting(self) -> tuple[int, dict[str, str | None]]:
        """Return the waiting count and ``blocked_since`` by short id."""
        response = await self.client.get(self.url('waiting'))
        self.assertEqual(response.status_code, 200, response.text)
        tasks = (await self.client.get(self.url())).json()
        return response.json()['count'], {
            t['short_id']: t['blocked_since'] for t in tasks
        }

    async def test_blocked_since_and_waiting_count(self) -> None:
        self.assertEqual((await self.waiting())[0], 0)
        await self.open_request('T-3', 'First')
        await self.open_request('T-1', 'Second')
        await self.open_request('T-3', 'Third')
        count, since = await self.waiting()
        # Each open request of a ticket of the caller counts.
        self.assertEqual(count, 3)
        self.assertIsNone(since['T-2'])
        assert since['T-1'] is not None and since['T-3'] is not None
        self.assertLess(since['T-3'], since['T-1'])
        response = await self.client.get(self.url('waiting', self.other_org))
        self.assertEqual(
            response.json(),
            {'count': 0, 'requests': [], 'assigned': [], 'held': []},
        )

    async def test_paused_task_with_open_request_still_waits(self) -> None:
        await self.open_request('T-1', 'Ask')
        response = await self.client.post(
            self.url('T-1/reply'), json={'body': 'Wait.', 'hold': True}
        )
        self.assertEqual(response.json()['status'], 'paused')
        count, since = await self.waiting()
        self.assertEqual(count, 1)
        self.assertIsNotNone(since['T-1'])

    async def test_closed_task_and_expired_request_do_not_wait(self) -> None:
        await self.open_request('T-1', 'Ask')
        await self.client.post(self.url('T-1/cancel'))
        past = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            minutes=1
        )
        await self.open_request('T-2', 'Too late', expires_at=past)
        count, since = await self.waiting()
        self.assertEqual(count, 0)
        self.assertIsNone(since['T-1'])
        self.assertIsNone(since['T-2'])

    async def counts(self, **params: typing.Any) -> dict[str, int]:
        response = await self.client.get(self.url('counts'), params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return typing.cast('dict[str, int]', response.json())

    async def test_groups_count_and_page_in_inbox_order(self) -> None:
        await self.create_task(title='Draft notes')
        await self.create_task(title='Review notes')
        await self.open_request('T-1', 'First')
        await self.open_request('T-5', 'Second')
        await self.client.post(self.url('T-2/pause'))
        await self.client.post(self.url('T-3/cancel'))
        self.assertEqual(
            await self.counts(),
            {'input': 2, 'running': 0, 'paused': 1, 'queued': 1, 'closed': 1},
        )
        self.assertEqual(await self.list_ids(group='input'), ['T-1', 'T-5'])
        self.assertEqual(
            await self.list_ids(group='input', offset=1, limit=1), ['T-5']
        )
        self.assertEqual(await self.list_ids(group='paused'), ['T-2'])
        self.assertEqual(await self.list_ids(group='queued'), ['T-4'])
        self.assertEqual(await self.list_ids(group='closed'), ['T-3'])
        self.assertEqual(await self.list_ids(status='blocked'), ['T-5', 'T-1'])
        self.assertEqual(
            await self.counts(status='blocked'),
            {'input': 2, 'running': 0, 'paused': 0, 'queued': 0, 'closed': 0},
        )
        self.assertEqual((await self.counts(q='deployer'))['paused'], 1)
        self.assertEqual(sum((await self.counts(q='deployer')).values()), 1)
        response = await self.client.get(
            self.url(), params={'group': 'input', 'cursor': 'x'}
        )
        self.assertEqual(response.status_code, 400, response.text)
        response = await self.client.get(self.url(), params={'offset': 1})
        self.assertEqual(response.status_code, 400, response.text)
        response = await self.client.get(
            self.url(), params={'group': 'input', 'limit': 1}
        )
        self.assertNotIn('cursor=', response.headers.get('Link', ''))
        for short_id, where in [
            ('T-1', {'group': 'input', 'index': 0}),
            ('t-5', {'group': 'input', 'index': 1}),
            ('T-3', {'group': 'closed', 'index': 0}),
            ('T-4', {'group': 'queued', 'index': 0}),
        ]:
            response = await self.client.get(self.url(f'{short_id}/position'))
            self.assertEqual(response.json(), where, short_id)
        response = await self.client.get(
            self.url('T-5/position'), params={'status': 'running'}
        )
        self.assertEqual(response.status_code, 404, response.text)

    async def test_reads_the_statuses_of_a_later_release(self) -> None:
        # Release A+1 reads what P1 to P4 write (ADR 0028). The open
        # and in progress tickets are person tickets.
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'held'"
                " WHERE organization_id = %s AND short_id = 'T-1'",
                (self.org,),
            )
            for short_id, status in [('T-2', 'open'), ('T-3', 'in_progress')]:
                await conn.execute(
                    'UPDATE tickets.tickets SET status = %s,'
                    " assignee_kind = 'person', assignee = owner,"
                    ' agent_id = NULL, agent_version = NULL,'
                    ' service_account_id = NULL'
                    ' WHERE organization_id = %s AND short_id = %s',
                    (status, self.org, short_id),
                )
        response = await self.client.get(self.url('T-3'))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'in_progress')
        self.assertEqual(await self.list_ids(group='queued'), ['T-2', 'T-1'])
        self.assertEqual(await self.list_ids(group='running'), ['T-3'])
        self.assertEqual(await self.list_ids(status='held'), ['T-1'])

    async def test_events_page_by_seq(self) -> None:
        await self.client.post(self.url('T-1/pause'))
        await self.client.post(self.url('T-1/resume'))
        response = await self.client.get(
            self.url('T-1/events'), params={'after_seq': 2, 'limit': 2}
        )
        self.assertEqual(response.status_code, 200, response.text)
        events = response.json()
        self.assertEqual([e['seq'] for e in events], [3, 4])
        self.assertEqual(
            [e['type'] for e in events], ['state.changed', 'control.changed']
        )
        response = await self.client.get(
            self.url('T-1/events'), params={'after_seq': 5}
        )
        self.assertEqual(response.json(), [])

    async def test_org_isolation(self) -> None:
        other = (await self.create_task(self.other_org)).json()
        self.assertEqual(other['short_id'], 'T-1')
        response = await self.client.get(self.url(org=self.other_org))
        self.assertEqual([t['id'] for t in response.json()], [other['id']])
        response = await self.client.get(self.url('T-2', org=self.other_org))
        self.assertEqual(response.status_code, 404, response.text)
        response = await self.client.post(
            self.url('T-2/cancel', org=self.other_org)
        )
        self.assertEqual(response.status_code, 404, response.text)
        response = await self.client.get(self.url('T-1'))
        self.assertNotEqual(response.json()['id'], other['id'])


class ControlTests(AgentTaskTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.make_agent()
        self.task = (await self.create_task()).json()

    async def post(self, action: str, **body: typing.Any) -> httpx.Response:
        return await self.client.post(
            self.url(f'T-1/{action}'), json=body or None
        )

    async def test_pause_and_resume_without_session(self) -> None:
        response = await self.post('pause')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['control'], 'pause')
        self.assertEqual(response.json()['status'], 'paused')
        response = await self.post('pause')
        self.assertEqual(response.json()['last_seq'], 3)
        response = await self.post('resume')
        self.assertEqual(response.json()['control'], 'run')
        self.assertEqual(response.json()['status'], 'queued')
        self.assertEqual(
            await self.event_types('T-1'),
            [
                'ticket.created',
                'control.changed',
                'state.changed',
                'control.changed',
                'state.changed',
            ],
        )
        events = (await self.client.get(self.url('T-1/events'))).json()
        self.assertEqual(
            events[1]['payload'],
            {'from': 'run', 'to': 'pause', 'actor': self.email},
        )
        self.assertEqual(
            events[2]['payload'],
            {'from': 'queued', 'to': 'paused', 'reason': 'control_changed'},
        )

    async def test_cancel_without_session_closes(self) -> None:
        response = await self.post('cancel')
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        self.assertEqual(task['status'], 'closed')
        self.assertEqual(task['control'], 'cancel')
        self.assertEqual(task['outcome'], 'cancelled_by_human')
        self.assertEqual(
            task['outcome_reason'], tickets.store.CANCELLED_WITHOUT_SESSION
        )
        self.assertIsNotNone(task['closed_at'])
        self.assertEqual(
            await self.event_types('T-1'),
            [
                'ticket.created',
                'control.changed',
                'state.changed',
                'outcome.set',
            ],
        )

    async def test_open_session_changes_only_control(self) -> None:
        await self.open_session(self.task['id'])
        response = await self.post('pause')
        self.assertEqual(response.json()['control'], 'pause')
        self.assertEqual(response.json()['status'], 'running')
        response = await self.post('cancel')
        self.assertEqual(response.json()['control'], 'cancel')
        self.assertEqual(response.json()['status'], 'running')
        self.assertIsNone(response.json()['outcome'])
        # A cancel waits for the harness; nothing undoes it.
        for action in ('pause', 'resume'):
            response = await self.post(action)
            self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            await self.event_types('T-1'),
            ['ticket.created', 'control.changed', 'control.changed'],
        )

    async def changes(self, task_id: str) -> list[tuple[str | None, str]]:
        return [
            (c['from_state'], c['to_state'])
            for c in await self.store.state_changes(uuid.UUID(task_id))
        ]

    async def test_change_without_binding_writes_no_outbox_row(self) -> None:
        await workflows.initialize()
        await self.post('pause')
        with mock.patch.object(
            tickets.store, '_outbox_filter', ticket_trigger.has_bindings
        ):
            await self.post('cancel')
        self.assertEqual(await self.changes(self.task['id']), [])

    async def test_status_change_writes_a_trigger_outbox_row(self) -> None:
        """The change transaction writes the row, so a change hook that
        does not run still leaves the change for the sweep. A write
        that does not change the status writes none."""
        await self.bind(states=['paused'])
        with mock.patch.object(tickets.store, '_change_hooks', []):
            await self.post('pause')
            await self.post('reassign', owner=self.member)
            await self.post('resume')
            await self.post('cancel')
        # Every change of an org with a binding; the trigger matches.
        self.assertEqual(
            await self.changes(self.task['id']),
            [('queued', 'paused'), ('paused', 'queued'), ('queued', 'closed')],
        )
        self.assertIn(
            self.task['id'],
            {str(r['id']) for r in await self.store.pending_triggers()},
        )
        rows = await self.store.state_changes(uuid.UUID(self.task['id']))
        # A person made each change: its runs pass the lineage cap.
        self.assertEqual({r['by_person'] for r in rows}, {True})
        await self.store.triggers_started([r['id'] for r in rows])
        self.assertEqual(await self.changes(self.task['id']), [])

    async def test_system_change_is_not_by_person(self) -> None:
        """A change by the system, such as a workflow step, counts in
        the lineage cap."""
        await self.bind(states=['paused'])
        with mock.patch.object(tickets.store, '_change_hooks', []):
            await self.store.set_control(
                self.org,
                'T-1',
                'pause',
                tickets.Actor('system', 'workflows', 'api'),
            )
        [row] = await self.store.state_changes(uuid.UUID(self.task['id']))
        self.assertFalse(row['by_person'])

    async def test_outbox_row_is_not_older_than_its_binding(self) -> None:
        """A workflow activated after the change transaction starts,
        but before its outbox insert, still matches the row."""
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute('SELECT 1')
            await self.bind()
            task = {
                'id': uuid.UUID(self.task['id']),
                'organization_id': self.org,
                'status': 'paused',
                'outcome': None,
                'agent_id': None,
                'assignee_kind': 'agent',
                'assignee': None,
            }
            before = {**task, 'status': 'queued'}
            self.assertTrue(
                await tickets.store._write_outbox(conn, task, before, False)
            )
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT bool_and(o.created_at >= w.activated_at)'
                ' FROM tickets.trigger_outbox AS o, workflows.workflows AS w'
                ' WHERE o.ticket_id = %s AND w.organization_id = %s',
                (uuid.UUID(self.task['id']), self.org),
            )
            self.assertEqual(await cursor.fetchone(), (True,))

    async def test_creation_writes_a_trigger_outbox_row(self) -> None:
        await self.bind(states=['created'])
        with mock.patch.object(tickets.store, '_change_hooks', []):
            task = (await self.create_task()).json()
        self.assertEqual(await self.changes(task['id']), [(None, 'queued')])

    async def test_change_hook_gets_the_ticket(self) -> None:
        hook = mock.AsyncMock()
        with mock.patch.object(tickets.store, '_change_hooks', [hook]):
            await self.post('reassign', owner=self.member)
            hook.assert_not_called()
            await self.post('pause')
        [call] = hook.await_args_list
        self.assertEqual(call.args[0]['status'], 'paused')
        self.assertFalse(call.args[1])  # no outbox filter, no row

    async def test_closed_task_refuses_changes(self) -> None:
        await self.post('cancel')
        for action in ('pause', 'resume', 'cancel'):
            response = await self.post(action)
            self.assertEqual(response.status_code, 409, response.text)
        response = await self.post('reassign', owner=self.member)
        self.assertEqual(response.status_code, 409, response.text)

    async def test_reassign(self) -> None:
        response = await self.post('reassign', owner=self.member)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['owner'], self.member)
        events = (await self.client.get(self.url('T-1/events'))).json()
        self.assertEqual(events[-1]['type'], 'owner.changed')
        self.assertEqual(
            events[-1]['payload'], {'from': self.email, 'to': self.member}
        )
        response = await self.post('reassign', owner='stranger@example.com')
        self.assertEqual(response.status_code, 422, response.text)

    async def test_priority(self) -> None:
        self.assertEqual(self.task['priority'], 'normal')
        response = await self.post('priority', priority='urgent')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['priority'], 'urgent')
        events = (await self.client.get(self.url('T-1/events'))).json()
        self.assertEqual(events[-1]['type'], 'priority.changed')
        self.assertEqual(
            events[-1]['payload'], {'from': 'normal', 'to': 'urgent'}
        )
        response = await self.post('priority', priority='critical')
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.create_task(priority='low')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['priority'], 'low')
        await self.post('cancel')
        response = await self.post('priority', priority='high')
        self.assertEqual(response.status_code, 409, response.text)

    async def test_unknown_task_is_404(self) -> None:
        response = await self.client.post(self.url('T-9/pause'))
        self.assertEqual(response.status_code, 404, response.text)
        response = await self.client.post(
            self.url('T-9/reassign'), json={'owner': self.member}
        )
        self.assertEqual(response.status_code, 404, response.text)


class AcknowledgeTests(AgentTaskTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.make_agent()
        await self.create_task()

    async def acknowledge(self, short_id: str = 'T-1') -> httpx.Response:
        return await self.client.post(self.url(f'{short_id}/acknowledge'))

    async def test_open_task_is_refused(self) -> None:
        response = await self.acknowledge()
        self.assertEqual(response.status_code, 409, response.text)

    async def test_unknown_task_is_404(self) -> None:
        response = await self.acknowledge('T-9')
        self.assertEqual(response.status_code, 404, response.text)

    async def test_closed_task_keeps_first_acknowledgement(self) -> None:
        await self.client.post(self.url('T-1/cancel'))
        response = await self.acknowledge('t-1')
        self.assertEqual(response.status_code, 200, response.text)
        first = response.json()
        self.assertEqual(first['acknowledged_by'], self.email)
        self.assertIsNotNone(first['acknowledged_at'])
        response = await self.acknowledge()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()['acknowledged_at'], first['acknowledged_at']
        )
        self.assertEqual(first['last_seq'], response.json()['last_seq'])

    async def test_service_account_is_refused(self) -> None:
        await self.client.post(self.url('T-1/cancel'))
        await self.act_as_service_account(member=True)
        response = await self.acknowledge()
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('requires user authentication', response.text)


class RetryTests(AgentTaskTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.without_review()
        await self.make_agent()
        await self.create_task(project_ids=[self.project_id], priority='high')

    async def fail(
        self, turn: str | None = 'I could not read\nthe secret.'
    ) -> None:
        """Close T-1 as failed, after an agent turn."""
        actor = tickets.Actor('agent', 'triage', 'harness')
        if turn is not None:
            await self.store.append_events(
                self.org,
                'T-1',
                [
                    tickets.NewEvent(
                        event_id=uuid.uuid4(),
                        type='turn',
                        payload={'body': turn},
                        actor=actor,
                    )
                ],
                None,
            )
        await self.store.set_outcome(
            self.org, 'T-1', 'failed_external', 'secret_refused', actor
        )

    async def retry(self, **body: typing.Any) -> httpx.Response:
        return await self.client.post(self.url('T-1/retry'), json=body)

    async def test_open_task_is_refused(self) -> None:
        response = await self.retry()
        self.assertEqual(response.status_code, 409, response.text)

    async def test_unknown_task_is_404(self) -> None:
        response = await self.client.post(self.url('T-9/retry'), json={})
        self.assertEqual(response.status_code, 404, response.text)

    async def test_copy_has_the_previous_attempt_and_note(self) -> None:
        await self.fail()
        response = await self.retry(note='Use the new token.')
        self.assertEqual(response.status_code, 201, response.text)
        task = response.json()
        self.assertEqual(task['short_id'], 'T-2')
        self.assertEqual(task['title'], 'Look at the build')
        self.assertEqual(task['priority'], 'high')
        self.assertEqual(
            [p['project_id'] for p in task['projects']], [self.project_id]
        )
        self.assertEqual(task['origin']['kind'], 'human')
        self.assertEqual(
            task['description'],
            'Find why the build fails.\n\n---\n\n## Previous attempt\n\n'
            'This task retries T-1, which closed as `failed_external`: '
            'secret_refused.\n\nThe last message from the agent:\n\n'
            '> I could not read\n> the secret.\n\n'
            f'## Note from {self.email}\n\nUse the new token.',
        )
        original = await self.store.get(self.org, 'T-1')
        assert original is not None
        self.assertEqual(original['status'], 'closed')

    async def test_copy_keeps_team_and_custom_fields(self) -> None:
        # A required field with no default: a copy without the value,
        # the type, or the labels would get 422.
        label = f'retry-{self.team_id}'
        bp = imbi_models.Blueprint(
            name=f'Retry {label}',
            type='Ticket',
            filter={'ticket_type': ['bug'], 'label': [label]},
            json_schema=imbi_models.Schema.model_validate(
                {
                    'type': 'object',
                    'properties': {'severity': {'type': 'string'}},
                    'required': ['severity'],
                }
            ),
        )
        await self.graph.create(bp)
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (b:Blueprint {{id: {id}}}) DETACH DELETE b RETURN 1 AS ok',
            {'id': bp.id},
            ['ok'],
        )
        response = await self.create_task(
            type='bug',
            labels=[label],
            team=self.team_id,
            custom_fields={'severity': 'sev1'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        short_id = response.json()['short_id']
        await self.store.set_outcome(
            self.org,
            short_id,
            'failed_external',
            'secret_refused',
            tickets.Actor('agent', 'triage', 'harness'),
        )
        response = await self.client.post(
            self.url(f'{short_id}/retry'), json={}
        )
        self.assertEqual(response.status_code, 201, response.text)
        task = response.json()
        self.assertEqual(task['type'], 'bug')
        self.assertEqual(task['labels'], [label])
        self.assertEqual(task['team']['slug'], self.team_id)
        self.assertEqual(task['custom_fields'], {'severity': 'sev1'})

    async def test_copy_drops_a_hidden_value(self) -> None:
        # No blueprint declares ``gone`` now: a copy with it would get
        # 422 that the person cannot fix.
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET custom_fields = %s'
                " WHERE organization_id = %s AND short_id = 'T-1'",
                (json.dumps({'gone': 'x'}), self.org),
            )
        await self.fail()
        response = await self.retry()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['custom_fields'], {})

    async def test_repeat_with_key_returns_first_copy(self) -> None:
        await self.fail(turn=None)
        first = await self.retry(idempotency_key='retry-1')
        self.assertEqual(first.status_code, 201, first.text)
        self.assertNotIn('last message', first.json()['description'])
        again = await self.retry(idempotency_key='retry-1')
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()['id'], first.json()['id'])

    async def test_repeat_with_key_skips_the_log_read(self) -> None:
        await self.fail()
        first = await self.retry(idempotency_key='retry-1')
        self.assertEqual(first.status_code, 201, first.text)
        failing = mock.AsyncMock(side_effect=RuntimeError('ClickHouse down'))
        with mock.patch.object(self.store, 'last_agent_turn', failing):
            again = await self.retry(idempotency_key='retry-1')
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()['id'], first.json()['id'])
        failing.assert_not_awaited()

    async def test_archived_log_reads_clickhouse(self) -> None:
        await self.fail(turn=None)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET log_archived_at = NOW()'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, 'T-1'),
            )
        with mock.patch.object(
            tickets.log,
            'last_archived_agent_turn',
            mock.AsyncMock(return_value='From the archive.'),
        ):
            response = await self.retry()
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIn('> From the archive.', response.json()['description'])

    async def test_service_account_is_refused(self) -> None:
        await self.fail()
        await self.act_as_service_account(member=True)
        response = await self.retry()
        self.assertEqual(response.status_code, 403, response.text)

    async def test_workflow_step_task_is_refused(self) -> None:
        run_id = str(uuid.uuid4())
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET origin = origin || %s'
                ' WHERE organization_id = %s AND short_id = %s',
                (
                    pg_json.Jsonb(
                        {'workflow_run_id': run_id, 'node_key': 'fixup'}
                    ),
                    self.org,
                    'T-1',
                ),
            )
        await self.fail()
        response = await self.retry(note='Try again.')
        self.assertEqual(response.status_code, 409, response.text)
        detail = response.json()['detail']
        self.assertEqual(detail['error'], 'workflow_step_task')
        self.assertEqual(detail['workflow_run_id'], run_id)
        self.assertEqual(detail['node_key'], 'fixup')
        self.assertIn('Start a new run', detail['message'])
        self.assertIsNone(await self.store.get(self.org, 'T-2'))


class DeleteTests(AgentTaskTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.make_agent()
        self.task = (await self.create_task()).json()

    async def cancel(self, short_id: str) -> None:
        response = await self.client.post(self.url(f'{short_id}/cancel'))
        self.assertEqual(response.status_code, 200, response.text)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET log_archived_at = NOW()'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, short_id),
            )
            # As if the ticket_state_changed trigger started its runs.
            await conn.execute(
                'DELETE FROM tickets.trigger_outbox WHERE ticket_id ='
                ' (SELECT id FROM tickets.tickets'
                '  WHERE organization_id = %s AND short_id = %s)',
                (self.org, short_id),
            )

    async def test_unarchived_task_is_refused(self) -> None:
        response = await self.client.post(self.url('T-1/cancel'))
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.delete(self.url('T-1'))
        self.assertEqual(response.status_code, 409, response.text)

    async def test_open_task_is_refused(self) -> None:
        response = await self.client.delete(self.url('T-1'))
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.client.get(self.url('T-1'))
        self.assertEqual(response.status_code, 200, response.text)

    async def test_closed_task_is_deleted_with_its_relations(self) -> None:
        await self.create_task()
        response = await self.client.put(self.url('T-2/requires/T-1'))
        self.assertEqual(response.status_code, 204, response.text)
        await self.cancel('T-1')
        response = await self.client.delete(self.url('t-1'))
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.get(self.url('T-1'))
        self.assertEqual(response.status_code, 404, response.text)
        response = await self.client.get(self.url('T-2/relations'))
        self.assertEqual(response.json()['requires'], [])
        listed = (await self.client.get(self.url())).json()
        self.assertEqual([t['short_id'] for t in listed], ['T-2'])

    async def test_open_child_is_refused(self) -> None:
        child = (await self.create_task()).json()
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET origin_kind = 'task',"
                ' origin_id = %s WHERE id = %s',
                (self.task['id'], uuid.UUID(child['id'])),
            )
        await self.cancel('T-1')
        response = await self.client.delete(self.url('T-1'))
        self.assertEqual(response.status_code, 409, response.text)

    async def test_closed_child_of_open_chain_is_refused(self) -> None:
        child = (await self.create_task()).json()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET chain_id = %s WHERE id = %s',
                (uuid.UUID(self.task['id']), uuid.UUID(child['id'])),
            )
        await self.cancel('T-2')
        response = await self.client.delete(self.url('T-2'))
        self.assertEqual(response.status_code, 409, response.text)

    async def test_closed_child_of_open_legacy_root_is_refused(self) -> None:
        child = (await self.create_task()).json()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET chain_id = NULL WHERE id = %s',
                (uuid.UUID(self.task['id']),),
            )
            await conn.execute(
                'UPDATE tickets.tickets SET chain_id = %s WHERE id = %s',
                (uuid.UUID(self.task['id']), uuid.UUID(child['id'])),
            )
        await self.cancel('T-2')
        response = await self.client.delete(self.url('T-2'))
        self.assertEqual(response.status_code, 409, response.text)

    async def test_fencing_chain_is_refused(self) -> None:
        await self.cancel('T-1')
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO harness.chains'
                ' (root_ticket_id, organization_id, state)'
                " VALUES (%s, %s, 'fencing')",
                (uuid.UUID(self.task['id']), self.org),
            )
        response = await self.client.delete(self.url('T-1'))
        self.assertEqual(response.status_code, 409, response.text)

    async def test_root_with_pending_chain_trigger_is_refused(self) -> None:
        """The trigger reads its depth from the root, so the root stays
        while a closed chain task still has a trigger_outbox row."""
        child = (await self.create_task()).json()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET chain_id = %s WHERE id = %s',
                (uuid.UUID(self.task['id']), uuid.UUID(child['id'])),
            )
        await self.cancel('T-1')
        await self.cancel('T-2')
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO tickets.trigger_outbox (ticket_id) VALUES (%s)',
                (uuid.UUID(child['id']),),
            )
        response = await self.client.delete(self.url('T-1'))
        self.assertEqual(response.status_code, 409, response.text)
        rows = await self.store.state_changes(uuid.UUID(child['id']))
        await self.store.triggers_started([r['id'] for r in rows])
        response = await self.client.delete(self.url('T-1'))
        self.assertEqual(response.status_code, 204, response.text)

    async def test_root_with_pending_chain_comment_is_refused(self) -> None:
        """A comment run reads its depth from the root too, so the root
        stays while a closed chain task still has a comment_outbox
        row."""
        child = (await self.create_task()).json()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET chain_id = %s WHERE id = %s',
                (uuid.UUID(self.task['id']), uuid.UUID(child['id'])),
            )
        await self.cancel('T-1')
        await self.cancel('T-2')
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO tickets.comment_outbox'
                ' (ticket_id, seq, status, body, author, channel)'
                " VALUES (%s, 1, 'closed', 'x', 'a@example.com', 'web')",
                (uuid.UUID(child['id']),),
            )
        response = await self.client.delete(self.url('T-1'))
        self.assertEqual(response.status_code, 409, response.text)
        rows = await self.store.comments(uuid.UUID(child['id']))
        await self.store.comments_started([r['id'] for r in rows])
        response = await self.client.delete(self.url('T-1'))
        self.assertEqual(response.status_code, 204, response.text)

    async def test_root_with_pending_chain_field_change_is_refused(
        self,
    ) -> None:
        """A custom field change run reads its depth from the root too,
        so the root stays while a closed chain task still has a
        fields_outbox row."""
        child = (await self.create_task()).json()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET chain_id = %s WHERE id = %s',
                (uuid.UUID(self.task['id']), uuid.UUID(child['id'])),
            )
        await self.cancel('T-1')
        await self.cancel('T-2')
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO tickets.fields_outbox'
                " (ticket_id, status, changes) VALUES (%s, 'open', '[]')",
                (uuid.UUID(child['id']),),
            )
        response = await self.client.delete(self.url('T-1'))
        self.assertEqual(response.status_code, 409, response.text)
        rows = await self.store.field_changes(uuid.UUID(child['id']))
        await self.store.field_changes_started([r['id'] for r in rows])
        response = await self.client.delete(self.url('T-1'))
        self.assertEqual(response.status_code, 204, response.text)

    async def test_unknown_task_is_404(self) -> None:
        response = await self.client.delete(self.url('T-9'))
        self.assertEqual(response.status_code, 404, response.text)


class PermissionTests(AgentTaskTestCase):
    async def test_each_endpoint_needs_its_permission(self) -> None:
        await self.make_agent()
        await self.create_task()
        cases: list[tuple[str, str, str, dict[str, typing.Any] | None]] = [
            (
                'ticket:create',
                'POST',
                '',
                {'agent_slug': 'triage', 'title': 'x', 'description': 'y'},
            ),
            ('ticket:read', 'GET', '', None),
            ('ticket:read', 'GET', 'waiting', None),
            ('ticket:read', 'GET', 'counts', None),
            ('ticket:read', 'GET', 'T-1/position', None),
            ('ticket:read', 'GET', 'T-1', None),
            ('ticket:read', 'GET', 'T-1/events', None),
            ('ticket:manage', 'POST', 'T-1/pause', None),
            ('ticket:manage', 'POST', 'T-1/resume', None),
            ('ticket:manage', 'POST', 'T-1/cancel', None),
            (
                'ticket:manage',
                'POST',
                'T-1/reassign',
                {'owner': self.member},
            ),
            ('ticket:manage', 'POST', 'T-1/reply', {'body': 'Hi.'}),
            (
                'ticket:check',
                'POST',
                'T-1/checks',
                {'name': 'smoke', 'verdict': 'pass'},
            ),
            ('ticket:manage', 'POST', 'T-1/acknowledge', None),
            ('ticket:create', 'POST', 'T-1/retry', {}),
            ('ticket:read', 'POST', 'T-1/retry', {}),
            ('ticket:delete', 'DELETE', 'T-1', None),
            (
                'ticket:resolve',
                'POST',
                f'T-1/requests/{uuid.uuid4()}/resolve',
                {'status': 'answered', 'answer': 'yes'},
            ),
        ]
        for permission, method, path, body in cases:
            with self.subTest(permission=permission, path=path):
                self.permissions = set(ALL_PERMISSIONS) - {permission}
                response = await self.client.request(
                    method, self.url(path), json=body
                )
                self.assertEqual(response.status_code, 403, response.text)
                self.assertIn(permission, response.text)


class TicketPermissionTests(AgentTaskTestCase):
    async def test_old_names_pass_the_ticket_checks(self) -> None:
        """ADR 0028: an ``agent_task:*`` name, in a scope or in a custom
        role before ``setup-permissions`` runs, passes the check of its
        ``ticket:*`` name."""
        await self.make_agent()
        self.permissions = {
            name.replace('ticket:', 'agent_task:') for name in ALL_PERMISSIONS
        }
        response = await self.create_task()
        self.assertEqual(response.status_code, 201, response.text)
        for method, path in (
            ('GET', ''),
            ('GET', 'T-1'),
            ('POST', 'T-1/pause'),
            ('POST', 'T-1/cancel'),
            ('DELETE', 'T-1'),
        ):
            with self.subTest(path=path):
                response = await self.client.request(method, self.url(path))
                self.assertNotEqual(response.status_code, 403, response.text)


class OldPathTests(AgentTaskTestCase):
    """The release after B removes the routes at ``/agent-tasks`` (ADR
    0028)."""

    prefix = 'agent-tasks'

    async def test_old_path_is_gone(self) -> None:
        await self.make_agent()
        response = await self.create_task()
        self.assertEqual(response.status_code, 404, response.text)


class ServiceAccountTests(AgentTaskTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.join_team()

    async def create_agent(self, slug: str) -> dict[str, typing.Any]:
        response = await self.client.post(
            f'/organizations/{self.org}/agents/',
            json={'name': slug.title(), 'slug': slug, 'team': self.team_id},
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def test_agent_create_makes_service_account(self) -> None:
        agent = await self.create_agent('triage')
        (account,) = await self.service_accounts(agent['id'])
        self.assertEqual(account['slug'], 'triage')
        self.assertEqual(account['org'], self.org)
        self.assertEqual(account['role'], 'developer')

    async def test_service_account_slug_taken(self) -> None:
        slug = f'triage-{self.org}'
        await self.graph.execute(
            'CREATE (s:ServiceAccount {{id: {id}, slug: {slug}}})',
            {'id': f'other-{self.org}', 'slug': slug},
            [],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (s:ServiceAccount {{id: {id}}}) DETACH DELETE s'
            ' RETURN 1 AS ok',
            {'id': f'other-{self.org}'},
            ['ok'],
        )
        agent = await self.create_agent(slug)
        (account,) = await self.service_accounts(agent['id'])
        self.assertEqual(
            account['slug'], slugify.slugify(f'{slug} {agent["id"]}')
        )

    async def test_service_account_slug_of_empty_name_slug(self) -> None:
        response = await self.client.post(
            f'/organizations/{self.org}/agents/',
            json={'name': '!!!', 'slug': 'bang', 'team': self.team_id},
        )
        self.assertEqual(response.status_code, 201, response.text)
        agent = response.json()
        (account,) = await self.service_accounts(agent['id'])
        self.assertEqual(account['slug'], slugify.slugify(agent['id']))

    async def test_duplicate_gets_its_own_service_account(self) -> None:
        first = await self.create_agent('triage')
        copy = await self.create_agent('triage-copy')
        (one,) = await self.service_accounts(first['id'])
        (two,) = await self.service_accounts(copy['id'])
        self.assertNotEqual(one['id'], two['id'])

    async def test_agent_delete_removes_service_account(self) -> None:
        await workflows.initialize()
        self.test_app.dependency_overrides[workflows._inject_store] = (
            lambda: workflows.WorkflowStore(self.pool)
        )
        secrets = mock.AsyncMock(spec=secret_broker.store.SecretStore)
        self.test_app.dependency_overrides[secret_broker._inject_store] = (
            lambda: secrets
        )
        agent = await self.create_agent('triage')
        (account,) = await self.service_accounts(agent['id'])
        response = await self.client.delete(
            f'/organizations/{self.org}/agents/triage'
        )
        self.assertEqual(response.status_code, 204, response.text)
        records = await self.graph.execute(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) RETURN s.id AS id',
            {'slug': account['slug']},
            ['id'],
        )
        self.assertEqual(records, [])

    async def test_task_create_ensures_service_account(self) -> None:
        agent_id = await self.make_agent()
        self.assertEqual(await self.service_accounts(agent_id), [])
        first = (await self.create_task()).json()
        (account,) = await self.service_accounts(agent_id)
        self.assertEqual(account['org'], self.org)
        self.assertEqual(first['service_account_id'], account['id'])
        second = (await self.create_task()).json()
        self.assertEqual(second['service_account_id'], account['id'])
        self.assertEqual(len(await self.service_accounts(agent_id)), 1)

    async def test_concurrent_ensure_makes_one_service_account(
        self,
    ) -> None:
        agent_id = await self.make_agent()
        # Other names, as when a start races a rename: the slugs do
        # not collide, so only the lock stops a second account.
        ids = await asyncio.gather(
            *(
                agents.ensure_service_account(
                    self.graph, agent_id, f'Triage {i}'
                )
                for i in range(5)
            )
        )
        (account,) = await self.service_accounts(agent_id)
        self.assertEqual(set(ids), {account['id']})

    async def test_agent_shows_its_first_service_account(self) -> None:
        # A rename race can give an agent two accounts. The agent shows
        # the account it acts as, the first made, not the lowest slug.
        agent = await self.create_agent('triage')
        await self.graph.execute(
            """
            MATCH (a:Agent {{id: {id}}})
            CREATE (a)-[:ACTS_AS]->(:ServiceAccount {{
                id: {sa_id}, slug: {slug},
                created_at: '2000-01-01T00:00:00+00:00'}})
            """,
            {'id': agent['id'], 'sa_id': f'old-{self.org}', 'slug': 'zz-old'},
            [],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (s:ServiceAccount {{id: {id}}}) DETACH DELETE s'
            ' RETURN 1 AS ok',
            {'id': f'old-{self.org}'},
            ['ok'],
        )
        (record,) = await self.graph.execute(
            agents._GET_QUERY,
            {'slug': 'triage', 'org_slug': self.org},
            agents._COLUMNS,
        )
        self.assertEqual(
            graph.parse_agtype(record['service_account_slug']), 'zz-old'
        )

    async def test_task_keeps_service_account_of_agent(self) -> None:
        agent = await self.create_agent('triage')
        (account,) = await self.service_accounts(agent['id'])
        task = (await self.create_task()).json()
        self.assertEqual(task['service_account_id'], account['id'])


class StoreTests(AgentTaskTestCase):
    def new_task(self, key: str | None) -> tickets.NewTask:
        return tickets.NewTask(
            organization_id=self.org,
            agent_id='agent-1',
            agent_version=1,
            prompt_version=None,
            service_account_id='sa-1',
            title='Race',
            description='Two requests with one key.',
            origin_kind='human',
            origin_id=self.user_id,
            origin={'kind': 'human', 'user': self.email},
            idempotency_key=key,
            owner=self.email,
            budget=None,
        )

    async def test_key_collision_returns_first_task(self) -> None:
        # The endpoint checks the key first. Two concurrent requests can
        # both pass that check; the unique index stops the second.
        actor = tickets.Actor('human', self.email, 'api')
        first, created = await self.store.create(self.new_task('k'), actor, {})
        self.assertTrue(created)
        second, created = await self.store.create(
            self.new_task('k'), actor, {}
        )
        self.assertFalse(created)
        self.assertEqual(second['id'], first['id'])
        third, _ = await self.store.create(self.new_task(None), actor, {})
        self.assertEqual(third['short_id'], 'T-2')


class FieldsOutboxTests(AgentTaskTestCase):
    """The ``fields_outbox`` rows of ``ticket_fields_changed``."""

    def new_task(self, **values: typing.Any) -> tickets.NewTask:
        return tickets.NewTask(
            organization_id=self.org,
            agent_id=None,
            agent_version=None,
            prompt_version=None,
            service_account_id=None,
            title='Stage it',
            description='Move it through the stages.',
            origin_kind='human',
            origin_id=self.user_id,
            origin={'kind': 'human', 'user': self.email},
            idempotency_key=None,
            owner=self.email,
            budget=None,
            assignee_kind='person',
            assignee=self.email,
            **values,
        )

    @property
    def actor(self) -> tickets.Actor:
        return tickets.Actor('human', self.email, 'web')

    async def rows(self, task: dict[str, typing.Any]) -> list[typing.Any]:
        return [
            (r['status'], r['changes'])
            for r in await self.store.field_changes(task['id'])
        ]

    async def test_field_change_writes_one_row(self) -> None:
        """One write is one row, with each changed field, by name; a
        cleared field goes to ``None``."""
        await self.bind(ticket_trigger.FIELDS_KIND)
        hook = mock.AsyncMock()
        with mock.patch.object(tickets.store, '_change_hooks', [hook]):
            task, _ = await self.store.create(
                self.new_task(custom_fields={'stage': 'triage', 'sev': 2}),
                self.actor,
                {},
            )
            await self.store.set_fields(
                self.org,
                task['short_id'],
                {'custom_fields': {'stage': 'implementing', 'sev': None}},
                self.actor,
            )
        self.assertEqual(
            await self.rows(task),
            [
                (
                    'open',
                    [
                        {'field': 'sev', 'from': None, 'to': 2},
                        {'field': 'stage', 'from': None, 'to': 'triage'},
                    ],
                ),
                (
                    'open',
                    [
                        {'field': 'sev', 'from': 2, 'to': None},
                        {
                            'field': 'stage',
                            'from': 'triage',
                            'to': 'implementing',
                        },
                    ],
                ),
            ],
        )
        # The hook runs for the field change, which changed no status.
        self.assertEqual(
            [call.args[1] for call in hook.await_args_list], [True, True]
        )
        self.assertEqual(
            [
                r['by_person']
                for r in await self.store.field_changes(task['id'])
            ],
            [True, True],
        )
        self.assertIn(
            task['id'], {r['id'] for r in await self.store.pending_triggers()}
        )

    async def test_no_field_change_writes_no_row(self) -> None:
        """A create without custom fields, a write of the same value,
        and a write of other fields write none."""
        await self.bind(ticket_trigger.FIELDS_KIND)
        task, _ = await self.store.create(self.new_task(), self.actor, {})
        await self.store.set_fields(
            self.org,
            task['short_id'],
            {'custom_fields': {'stage': 'triage'}},
            self.actor,
        )
        rows = await self.store.field_changes(task['id'])
        await self.store.field_changes_started([r['id'] for r in rows])
        for changes in (
            {'custom_fields': {'stage': 'triage'}},
            {'custom_fields': {'other': None}},
            {'labels': ['api']},
        ):
            await self.store.set_fields(
                self.org, task['short_id'], changes, self.actor
            )
        self.assertEqual(await self.rows(task), [])

    async def test_true_is_a_change_from_one(self) -> None:
        """``1`` and ``True`` are equal in Python, not as field values."""
        await self.bind(ticket_trigger.FIELDS_KIND)
        task, _ = await self.store.create(
            self.new_task(custom_fields={'flag': 1, 'tags': [0]}),
            self.actor,
            {},
        )
        rows = await self.store.field_changes(task['id'])
        await self.store.field_changes_started([r['id'] for r in rows])
        row, changed = await self.store.set_fields_changed(
            self.org,
            task['short_id'],
            {'custom_fields': {'flag': True, 'tags': [False]}},
            self.actor,
        )
        self.assertTrue(changed)
        self.assertEqual(row['custom_fields'], {'flag': True, 'tags': [False]})
        self.assertEqual(
            await self.rows(task),
            [
                (
                    'open',
                    [
                        {'field': 'flag', 'from': 1, 'to': True},
                        {'field': 'tags', 'from': [0], 'to': [False]},
                    ],
                )
            ],
        )

    async def test_without_a_fields_binding_writes_no_row(self) -> None:
        await self.bind()
        task, _ = await self.store.create(
            self.new_task(custom_fields={'stage': 'triage'}), self.actor, {}
        )
        await self.store.set_fields(
            self.org,
            task['short_id'],
            {'custom_fields': {'stage': 'implementing'}},
            self.actor,
        )
        self.assertEqual(await self.rows(task), [])


class LabelsOutboxTests(AgentTaskTestCase):
    """The ``labels`` of ``fields_outbox`` rows, for
    ``ticket_labels_changed``."""

    new_task = FieldsOutboxTests.new_task
    actor = FieldsOutboxTests.actor

    async def rows(self, task: dict[str, typing.Any]) -> list[typing.Any]:
        return [
            (r['status'], r['changes'], r['labels'])
            for r in await self.store.field_changes(task['id'])
        ]

    async def test_label_change_writes_one_row(self) -> None:
        """A create writes no row; a write that adds and removes labels
        writes one, with what it added and removed."""
        await self.bind(ticket_trigger.LABELS_KIND)
        hook = mock.AsyncMock()
        with mock.patch.object(tickets.store, '_change_hooks', [hook]):
            task, _ = await self.store.create(
                self.new_task(labels=['api', 'old']), self.actor, {}
            )
            self.assertEqual(await self.rows(task), [])
            await self.store.set_fields(
                self.org,
                task['short_id'],
                {'labels': ['api', 'ticket-flow']},
                self.actor,
            )
        self.assertEqual(
            await self.rows(task),
            [('open', [], {'added': ['ticket-flow'], 'removed': ['old']})],
        )
        # The hook runs for the label change, which changed no status.
        self.assertEqual(
            [call.args[1] for call in hook.await_args_list], [False, True]
        )

    async def test_no_label_change_writes_no_row(self) -> None:
        """The same labels, in another order, and a change of custom
        fields alone write none."""
        await self.bind(ticket_trigger.LABELS_KIND)
        task, _ = await self.store.create(
            self.new_task(labels=['a', 'b']), self.actor, {}
        )
        for changes in (
            {'labels': ['a', 'b']},
            {'labels': ['b', 'a']},
            {'custom_fields': {'stage': 'triage'}},
        ):
            await self.store.set_fields(
                self.org, task['short_id'], changes, self.actor
            )
        self.assertEqual(await self.rows(task), [])

    async def test_without_a_labels_binding_writes_no_row(self) -> None:
        await self.bind(ticket_trigger.FIELDS_KIND)
        task, _ = await self.store.create(self.new_task(), self.actor, {})
        await self.store.set_fields(
            self.org, task['short_id'], {'labels': ['api']}, self.actor
        )
        self.assertEqual(await self.rows(task), [])

    async def test_one_write_of_both_writes_one_row(self) -> None:
        await self.bind(ticket_trigger.LABELS_KIND)
        fields_filter = mock.patch.object(
            tickets.store, '_fields_filter', mock.AsyncMock(return_value=True)
        )
        fields_filter.start()
        self.addCleanup(fields_filter.stop)
        task, _ = await self.store.create(self.new_task(), self.actor, {})
        await self.store.set_fields(
            self.org,
            task['short_id'],
            {'labels': ['api'], 'custom_fields': {'stage': 'triage'}},
            self.actor,
        )
        self.assertEqual(
            await self.rows(task),
            [
                (
                    'open',
                    [{'field': 'stage', 'from': None, 'to': 'triage'}],
                    {'added': ['api'], 'removed': []},
                )
            ],
        )


class MembershipTests(AgentTaskTestCase):
    async def test_non_member_is_refused_on_every_route(self) -> None:
        await self.make_agent(org=self.foreign_org)
        await self.store.create(
            tickets.NewTask(
                organization_id=self.foreign_org,
                agent_id='agent-1',
                agent_version=1,
                prompt_version=None,
                service_account_id='sa-1',
                title='Secret',
                description='Not for other orgs.',
                origin_kind='human',
                origin_id='someone',
                origin={'kind': 'human', 'user': 'someone@example.com'},
                idempotency_key=None,
                owner='someone@example.com',
                budget=None,
            ),
            tickets.Actor('human', 'someone@example.com', 'web'),
            {},
        )
        cases: list[tuple[str, str, dict[str, typing.Any] | None]] = [
            (
                'POST',
                '',
                {'agent_slug': 'triage', 'title': 'x', 'description': 'y'},
            ),
            ('GET', '', None),
            ('GET', 'waiting', None),
            ('GET', 'counts', None),
            ('GET', 'T-1/position', None),
            ('GET', 'T-1', None),
            ('GET', 'T-1/events', None),
            ('POST', 'T-1/pause', None),
            ('POST', 'T-1/resume', None),
            ('POST', 'T-1/cancel', None),
            ('POST', 'T-1/reassign', {'owner': self.member}),
            ('POST', 'T-1/reply', {'body': 'Hi.'}),
            ('POST', 'T-1/acknowledge', None),
            ('POST', 'T-1/retry', {}),
            (
                'POST',
                f'T-1/requests/{uuid.uuid4()}/resolve',
                {'status': 'answered', 'answer': 'yes'},
            ),
        ]
        for method, path, body in cases:
            with self.subTest(method=method, path=path):
                response = await self.client.request(
                    method, self.url(path, org=self.foreign_org), json=body
                )
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(
                    response.json()['detail']['error'],
                    'organization_forbidden',
                )
        task = await self.store.get(self.foreign_org, 'T-1')
        assert task is not None
        self.assertEqual(task['control'], 'run')
        self.assertEqual(task['last_seq'], 1)

    async def test_service_account_needs_membership(self) -> None:
        await self.act_as_service_account(member=False)
        response = await self.client.get(self.url())
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'organization_forbidden'
        )


class MayCreateTestCase(unittest.IsolatedAsyncioTestCase):
    """The create permission of an owner comes from the target org only."""

    async def test_reads_permissions_of_the_target_org(self) -> None:
        db = mock.AsyncMock()
        db.execute.return_value = [{'is_admin': 'false', 'is_active': 'true'}]
        with mock.patch.object(
            tickets_api.common_permissions,
            'load_principal_permissions',
            mock.AsyncMock(return_value=set()),
        ) as load:
            allowed = await tickets_api.may_create(db, 'b', 'a@example.com')
        self.assertFalse(allowed)
        self.assertEqual(load.await_args.kwargs, {'org_slug': 'b'})

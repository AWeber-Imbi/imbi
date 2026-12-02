"""Reads across organizations (issue #414).

The user is a member of ``org`` and ``other_org``, not of
``foreign_org``.
"""

import json
import typing
import uuid
from unittest import mock

import httpx

from apps.api.tests.endpoints import test_agent_tasks
from imbi.api import (
    conversation_orgs,
    mcp_server_orgs,
    model_calls,
    secret_broker,
    tickets,
)
from imbi.api.auth import permissions
from imbi.api.endpoints import plugin_edges
from imbi.api.identity import repository as identity_repository
from imbi.api.storage.dependencies import _get_storage_client
from imbi.common import graph

STAMP = '2026-10-15T00:00:00+00:00'
# A fixed window that contains STAMP, so the default rolling window
# does not make the tests fail as time goes by.
WINDOW = 'since=2026-10-01T00:00:00Z&until=2026-11-01T00:00:00Z'


class CrossOrgTestCase(test_agent_tasks.AgentTaskTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.made: list[str] = []
        self.addAsyncCleanup(self._drop_made)

    async def _drop_made(self) -> None:
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': self.made},
            ['ok'],
        )

    async def node(self, cypher: str, **params: typing.Any) -> None:
        """Run a CREATE; ``params['id']`` is deleted after the test."""
        self.made.append(params['id'])
        await self.graph.execute(cypher, params, ['ok'])

    def get(
        self, path: str, **kw: typing.Any
    ) -> typing.Awaitable[httpx.Response]:
        return self.client.get(path, **kw)


class UserDocumentTests(CrossOrgTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= {
            'document:create',
            'document:read',
            'document:write',
        }
        for target in ('record_created',):
            patcher = mock.patch(
                f'imbi.api.endpoints.documents._document_history.{target}',
                mock.AsyncMock(),
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch(
            'imbi.api.endpoints.documents._search_index.index',
            mock.AsyncMock(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def create(self, org: str) -> str:
        response = await self.client.post(
            f'/organizations/{org}/users/{self.email}/documents/',
            json={'title': f'Notes in {org}', 'content': 'x'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        document = str(response.json()['id'])
        self.made.append(document)
        return document

    async def test_only_the_organization_it_was_made_in(self) -> None:
        document = await self.create(self.org)
        own = await self.get(f'/organizations/{self.org}/documents/{document}')
        self.assertEqual(own.status_code, 200, own.text)
        # The user is a member of other_org too: still not shown there.
        other = await self.get(
            f'/organizations/{self.other_org}/documents/{document}'
        )
        self.assertEqual(other.status_code, 404, other.text)
        listed = await self.get(
            f'/organizations/{self.other_org}/users/{self.email}/documents/'
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertNotIn(document, {d['id'] for d in listed.json()['data']})
        patched = await self.client.patch(
            f'/organizations/{self.other_org}/documents/{document}',
            json=[{'op': 'replace', 'path': '/title', 'value': 'Taken'}],
        )
        self.assertEqual(patched.status_code, 404, patched.text)
        comments = await self.get(
            f'/organizations/{self.other_org}/documents/{document}/comments'
        )
        self.assertEqual(comments.status_code, 404, comments.text)


class PromptTests(CrossOrgTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= {'prompt:read'}
        for org in (self.org, self.foreign_org):
            await self.node(
                'MATCH (o:Organization {{slug: {org}}})'
                ' CREATE (p:Prompt {{id: {id}, name: {slug}, slug: {slug},'
                ' namespace: "agents", type: "core_system",'
                ' default_label: "stable", labels: "[]", org_id: o.id,'
                ' created_at: {stamp}, updated_at: {stamp}}})'
                '-[:BELONGS_TO]->(o) RETURN 1 AS ok',
                id=f'prm-{org}',
                org=org,
                slug=f'{org}.bot',
                stamp=STAMP,
            )

    async def test_agents_prompts_of_member_organizations_only(self) -> None:
        base = f'/organizations/{self.org}/prompts'
        own = await self.get(f'{base}/agents/{self.org}.bot')
        self.assertEqual(own.status_code, 200, own.text)
        for path in (
            f'{base}/agents/{self.foreign_org}.bot',
            f'{base}/agents/{self.foreign_org}.bot/versions',
            f'{base}/agents/{self.foreign_org}.bot/versions/1',
        ):
            with self.subTest(path=path):
                response = await self.get(path)
                self.assertEqual(response.status_code, 404, response.text)
        resolved = await self.get(
            f'{base}/resolve',
            params={'ref': f'agents/{self.foreign_org}.bot@stable'},
        )
        self.assertEqual(resolved.status_code, 404, resolved.text)
        foreign = await self.get(
            f'/organizations/{self.foreign_org}/prompts'
            f'/agents/{self.foreign_org}.bot'
        )
        self.assertEqual(foreign.status_code, 403, foreign.text)

    async def test_default_routes_serve_no_org_prompt(self) -> None:
        # Not for a platform admin either: an organization's prompt is
        # read only on its org route.
        self.user.is_admin = True
        response = await self.get(f'/prompts/agents/{self.org}.bot')
        self.assertEqual(response.status_code, 404, response.text)
        listed = await self.get('/prompts/', params={'namespace': 'agents'})
        slugs = {p['slug'] for p in listed.json()}
        self.assertNotIn(f'{self.org}.bot', slugs)
        self.assertNotIn(f'{self.foreign_org}.bot', slugs)


class AIModelTests(CrossOrgTestCase):
    """The AI catalog is per organization (ADR 0018)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # The list reads the month-to-date spend.
        await model_calls.initialize()
        await tickets.initialize()
        self.permissions |= {'ai_model:read', 'ai_model:update'}
        self.foreign_team = f'team-foreign-{self.org}'
        await self.node(
            'MATCH (o:Organization {{slug: {org}}})'
            ' CREATE (t:Team {{id: {id}, slug: {id}, name: "Foreign"}})'
            '-[:BELONGS_TO]->(o) RETURN 1 AS ok',
            id=self.foreign_team,
            org=self.foreign_org,
        )
        self.model = await self.catalog(self.org)

    async def catalog(self, org: str) -> str:
        """Add a provider and a restricted model (same slugs in every
        org) to ``org``; return the model id."""
        provider, model = f'prv-{org}', f'mdl-{org}'
        await self.node(
            'MATCH (o:Organization {{slug: {org}}})'
            ' CREATE (p:AIProvider {{id: {id}, name: "Anthropic",'
            ' slug: "anthropic", driver: "anthropic", enabled: true,'
            ' org_id: o.id}})-[:BELONGS_TO]->(o) RETURN 1 AS ok',
            id=provider,
            org=org,
        )
        await self.node(
            'MATCH (o:Organization {{slug: {org}}}),'
            ' (p:AIProvider {{id: {provider}}}), (t:Team {{id: {team}}})'
            ' CREATE (m:AIModel {{id: {id}, name: "Chat", slug: "chat",'
            ' model_id: "claude-x", access_scope: "restricted",'
            ' org_id: o.id}})-[:SERVED_BY]->(p)'
            ' CREATE (m)-[:BELONGS_TO]->(o) CREATE (m)-[:ALLOWED_FOR]->(t)'
            ' RETURN 1 AS ok',
            id=model,
            org=org,
            provider=provider,
            team=self.team_id,
        )
        return model

    async def test_a_model_is_found_only_in_its_organization(self) -> None:
        own = await self.get(
            f'/organizations/{self.org}/ai-models/{self.model}'
        )
        self.assertEqual(own.status_code, 200, own.text)
        self.assertEqual(
            {t['id'] for t in own.json()['allowed_teams']}, {self.team_id}
        )
        # The user is a member of other_org too: still not found there.
        other = await self.get(
            f'/organizations/{self.other_org}/ai-models/{self.model}'
        )
        self.assertEqual(other.status_code, 404, other.text)
        listed = await self.get(f'/organizations/{self.other_org}/ai-models/')
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertNotIn(self.model, {m['id'] for m in listed.json()})
        patched = await self.client.patch(
            f'/organizations/{self.other_org}/ai-models/{self.model}',
            json=[{'op': 'replace', 'path': '/name', 'value': 'Taken'}],
        )
        self.assertEqual(patched.status_code, 404, patched.text)
        foreign = await self.get(
            f'/organizations/{self.foreign_org}/ai-models/'
        )
        self.assertEqual(foreign.status_code, 403, foreign.text)

    async def test_the_same_slug_in_two_organizations(self) -> None:
        other = await self.catalog(self.other_org)
        for org, model in ((self.org, self.model), (self.other_org, other)):
            listed = await self.get(f'/organizations/{org}/ai-models/')
            self.assertEqual(
                [m['id'] for m in listed.json() if m['slug'] == 'chat'],
                [model],
            )

    async def test_a_team_of_another_organization_is_refused(self) -> None:
        response = await self.client.patch(
            f'/organizations/{self.org}/ai-models/{self.model}',
            json=[
                {
                    'op': 'replace',
                    'path': '/allowed_team_ids',
                    'value': [self.foreign_team],
                }
            ],
        )
        self.assertEqual(response.status_code, 422, response.text)


class PluginEdgeTargetTests(CrossOrgTestCase):
    async def test_target_without_or_in_the_organization(self) -> None:
        account = f'aws-{self.org}'
        await self.node(
            'CREATE (a:AwsAccount {{id: {id}}}) RETURN 1 AS ok', id=account
        )
        foreign_team = f'team-x-{self.org}'
        await self.node(
            'MATCH (o:Organization {{slug: {org}}})'
            ' CREATE (t:Team {{id: {id}, slug: {id}, name: "X"}})'
            '-[:BELONGS_TO]->(o) RETURN 1 AS ok',
            id=foreign_team,
            org=self.foreign_org,
        )
        cases = (
            ('AwsAccount', account, True),
            ('Team', self.team_id, True),
            ('Project', self.project_id, True),
            ('Team', foreign_team, False),
        )
        for label, target, expected in cases:
            with self.subTest(label=label, target=target):
                self.assertEqual(
                    await plugin_edges._target_in_org(
                        self.graph, label, target, self.org
                    ),
                    expected,
                )


class MCPServerTests(CrossOrgTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # No secret references here: the store is never read.
        self.test_app.dependency_overrides[secret_broker._inject_store] = (
            lambda: mock.AsyncMock()
        )
        self.permissions |= {
            'mcp_server:create',
            'mcp_server:delete',
            'mcp_server:read',
            'mcp_server:update',
        }

    async def create(self, org: str, slug: str) -> str:
        response = await self.client.post(
            f'/organizations/{org}/mcp-servers/',
            json={'name': slug, 'slug': slug, 'url': 'https://mcp.test'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        server = str(response.json()['id'])
        self.made.append(server)
        return server

    async def test_only_the_organization_it_was_made_in(self) -> None:
        slug = f'mcp-{self.org}'
        server = await self.create(self.org, slug)
        base = f'/organizations/{self.other_org}/mcp-servers'
        own = await self.get(f'/organizations/{self.org}/mcp-servers/{server}')
        self.assertEqual(own.status_code, 200, own.text)
        other = await self.get(f'{base}/{server}')
        self.assertEqual(other.status_code, 404, other.text)
        listed = await self.get(f'{base}/')
        self.assertNotIn(server, {s['id'] for s in listed.json()})
        patched = await self.client.patch(
            f'{base}/{server}', json={'name': 'Taken'}
        )
        self.assertEqual(patched.status_code, 404, patched.text)
        deleted = await self.client.delete(f'{base}/{server}')
        self.assertEqual(deleted.status_code, 404, deleted.text)
        # Slugs are unique per organization, not across the install.
        await self.create(self.other_org, slug)
        again = await self.client.post(
            f'/organizations/{self.org}/mcp-servers/',
            json={'name': slug, 'slug': slug, 'url': 'https://mcp.test'},
        )
        self.assertEqual(again.status_code, 409, again.text)

    async def test_backfill_link(self) -> None:
        server = f'mcp-legacy-{self.org}'
        await self.node(
            'CREATE (s:MCPServer {{id: {id}, slug: {id}, name: {id},'
            ' url: "https://mcp.test", enabled: true}}) RETURN 1 AS ok',
            id=server,
        )
        # The test graph has many organizations: the server stays.
        with self.assertLogs('imbi.api.mcp_server_orgs', 'WARNING') as logs:
            await mcp_server_orgs.backfill(self.graph)
        self.assertTrue(any(server in line for line in logs.output))
        records = await self.graph.execute(
            'MATCH (o:Organization {{slug: {slug}}}) RETURN o.id AS id',
            {'slug': self.org},
            ['id'],
        )
        org_id = json.loads(str(records[0]['id']))
        await self.graph.execute(
            mcp_server_orgs._LINK, {'org': org_id}, ['id']
        )
        listed = await self.get(f'/organizations/{self.org}/mcp-servers/')
        self.assertIn(server, {s['id'] for s in listed.json()})


class ConversationBackfillTests(CrossOrgTestCase):
    async def conversation(self, email: str) -> str:
        conversation = f'conv-{uuid.uuid4().hex[:10]}'
        await self.node(
            'CREATE (c:Conversation {{id: {id}, user_email: {email},'
            ' model: "m", is_archived: false, created_at: {stamp},'
            ' updated_at: {stamp}}}) RETURN 1 AS ok',
            id=conversation,
            email=email,
            stamp=STAMP,
        )
        return conversation

    async def org_of(self, conversation: str) -> str | None:
        records = await self.graph.execute(
            'MATCH (c:Conversation {{id: {id}}}) RETURN c.org_id AS org',
            {'id': conversation},
            ['org'],
        )
        org = graph.parse_agtype(records[0]['org'])
        return None if org is None else str(org)

    async def test_rules(self) -> None:
        single = await self.conversation(self.member)
        # self.email is in two organizations: the first by slug wins.
        two = await self.conversation(self.email)
        nobody = await self.conversation(f'nobody-{self.org}@example.com')
        with self.assertLogs('imbi.api.conversation_orgs', 'INFO') as logs:
            await conversation_orgs.backfill(self.graph)
        self.assertEqual(await self.org_of(single), self.org)
        self.assertEqual(await self.org_of(two), min(self.org, self.other_org))
        self.assertIsNone(await self.org_of(nobody))
        self.assertTrue(any('nobody-' in line for line in logs.output))


class UserActivityTests(CrossOrgTestCase):
    """The user is in ``org`` and ``other_org``: profile activity shows
    no row of ``foreign_org``, and no upload without an org."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= {'user:read'}
        self.foreign_project = f'{self.project_id}-foreign'
        await self.node(
            'MATCH (o:Organization {{slug: {org}}})'
            ' CREATE (t:Team {{id: {id}, slug: {id}, name: "Ext"}})'
            '-[:BELONGS_TO]->(o)'
            ' CREATE (:Project {{id: {project}, slug: {project},'
            ' name: "Ext"}})-[:OWNED_BY]->(t) RETURN 1 AS ok',
            id=f'{self.team_id}-foreign',
            org=self.foreign_org,
            project=self.foreign_project,
        )
        self.made.append(self.foreign_project)
        for project, release in (
            (self.project_id, 'rel-own'),
            (self.foreign_project, 'rel-foreign'),
        ):
            await self.node(
                'MATCH (p:Project {{id: {project}}})'
                ' CREATE (p)-[:HAS_RELEASE]->(:Release {{id: {id},'
                ' tag: {id}, created_by: {email}, created_at: {stamp}}})'
                ' RETURN 1 AS ok',
                id=release,
                project=project,
                email=self.email,
                stamp=STAMP,
            )
        for org, conversation in (
            (self.org, 'conv-own'),
            (self.foreign_org, 'conv-foreign'),
        ):
            await self.node(
                'CREATE (:Conversation {{id: {id}, user_email: {email},'
                ' org_id: {org}, title: {id}, model: "m",'
                ' created_at: {stamp}, updated_at: {stamp}}}) RETURN 1 AS ok',
                id=conversation,
                email=self.email,
                org=org,
                stamp=STAMP,
            )
        await self.node(
            'CREATE (:Upload {{id: {id}, filename: "secret.pdf",'
            ' uploaded_by: {email}, created_at: {stamp}}}) RETURN 1 AS ok',
            id=f'upl-{self.org}',
            email=self.email,
            stamp=STAMP,
        )
        for org, upload in (
            (self.org, 'upl-own'),
            (self.foreign_org, 'upl-foreign'),
        ):
            await self.node(
                'CREATE (:Upload {{id: {id}, org_id: {org},'
                ' filename: "icon.png", uploaded_by: {email},'
                ' created_at: {stamp}}}) RETURN 1 AS ok',
                id=upload,
                org=org,
                email=self.email,
                stamp=STAMP,
            )
        await self.node(
            'MATCH (u:User {{email: {email}}})'
            ' CREATE (u)-[:HAS_IDENTITY]->(:IdentityConnection'
            ' {{id: {id}, subject: {id}}}) RETURN 1 AS ok',
            id=f'subject-{self.org}',
            email=self.email,
        )
        patcher = mock.patch(
            'imbi.common.clickhouse.query', mock.AsyncMock(return_value=[])
        )
        self.query = patcher.start()
        self.addCleanup(patcher.stop)

    def assert_events_scoped(self) -> None:
        """Every ``events`` read filters on the caller's orgs only."""
        calls = [
            call
            for call in self.query.call_args_list
            if 'FROM events' in call.args[0]
        ]
        self.assertTrue(calls)
        for call in calls:
            self.assertIn(
                'organization_id IN {org_ids:Array(String)}', call.args[0]
            )
            self.assertEqual(
                {self.org, self.other_org}, set(call.args[1]['org_ids'])
            )

    async def test_activity(self) -> None:
        response = await self.get(f'/users/{self.email}/activity')
        self.assertEqual(response.status_code, 200, response.text)
        ids = {row['id'] for row in response.json()['data']}
        self.assertIn('rel-own', ids)
        self.assertIn('conv-own', ids)
        self.assertNotIn('rel-foreign', ids)
        self.assertNotIn('conv-foreign', ids)
        self.assertNotIn(f'upl-{self.org}', ids)
        self.assertIn('upl-own', ids)
        self.assertNotIn('upl-foreign', ids)
        self.assert_events_scoped()

    async def test_contributions(self) -> None:
        response = await self.get(
            f'/users/{self.email}/contributions?{WINDOW}'
        )
        self.assertEqual(response.status_code, 200, response.text)
        sources: dict[str, int] = {}
        for bucket in response.json()['buckets']:
            for source, count in bucket['by_source'].items():
                sources[source] = sources.get(source, 0) + count
        self.assertEqual(
            {'release': 1, 'upload': 1, 'conversation': 1}, sources
        )
        self.assert_events_scoped()

    async def test_projects_touched(self) -> None:
        response = await self.get(f'/users/{self.email}/stats?{WINDOW}')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(1, response.json()['projects_touched'])
        self.assert_events_scoped()


class UploadTests(CrossOrgTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= {'upload:create', 'upload:delete', 'upload:read'}
        self.storage = mock.AsyncMock()
        self.storage.download.return_value = b'png'
        self.test_app.dependency_overrides[_get_storage_client] = (
            lambda: self.storage
        )
        # The file routes also accept the access cookie.
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user_cookie_fallback] = overrides[
            permissions.get_current_user
        ]
        for target, value in (
            ('validation.validate_upload', None),
            ('thumbnails.can_thumbnail', False),
        ):
            patcher = mock.patch(
                f'imbi.api.endpoints.uploads.{target}', return_value=value
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    async def create(self, org: str) -> httpx.Response:
        return await self.client.post(
            f'/organizations/{org}/uploads/',
            files={'file': ('icon.png', b'png', 'image/png')},
        )

    async def test_only_the_organization_it_was_made_in(self) -> None:
        response = await self.create(self.org)
        self.assertEqual(response.status_code, 201, response.text)
        upload = str(response.json()['id'])
        self.made.append(upload)
        self.assertEqual(
            self.storage.upload.call_args.args[0],
            f'organizations/{self.org}/uploads/{upload}/icon.png',
        )
        own = f'/organizations/{self.org}/uploads'
        self.assertEqual((await self.get(f'{own}/{upload}')).status_code, 200)
        listed = await self.get(f'{own}/')
        self.assertIn(upload, {u['id'] for u in listed.json()})

        # The user is a member of other_org too: still not found there.
        other = f'/organizations/{self.other_org}/uploads'
        for path in (f'{other}/{upload}', f'{other}/{upload}/meta'):
            response = await self.get(path)
            self.assertEqual(response.status_code, 404, path)
        listed = await self.get(f'{other}/')
        self.assertNotIn(upload, {u['id'] for u in listed.json()})
        deleted = await self.client.delete(f'{other}/{upload}')
        self.assertEqual(deleted.status_code, 404, deleted.text)
        self.storage.delete_many.assert_not_called()
        deleted = await self.client.delete(f'{own}/{upload}')
        self.assertEqual(deleted.status_code, 204, deleted.text)

    async def test_not_a_member(self) -> None:
        response = await self.create(self.foreign_org)
        self.assertEqual(response.status_code, 403, response.text)
        self.storage.upload.assert_not_called()
        foreign = f'/organizations/{self.foreign_org}/uploads'
        for path in (
            f'{foreign}/',
            f'{foreign}/u1',
            f'{foreign}/u1/thumbnail',
        ):
            response = await self.get(path)
            self.assertEqual(response.status_code, 403, path)


class IntegrationSlugAttributionTests(CrossOrgTestCase):
    """A webhook resolves only through the Integration that owns it."""

    async def connect(self, integration: str, user: str) -> None:
        self.made.append(user)
        await self.node(
            'CREATE (:User {{id: {user}}})-[:HAS_IDENTITY]->'
            '(:IdentityConnection {{id: {id}, subject: "42",'
            ' integration_id: {integration}, status: "active"}})'
            ' RETURN 1 AS ok',
            id=f'conn-{user}',
            user=user,
            integration=integration,
        )

    async def test_the_organization_integration_wins(self) -> None:
        slug = f'gh-{uuid.uuid4().hex[:8]}'
        own, shared = f'{slug}-own', f'{slug}-shared'
        await self.node(
            'CREATE (:Integration {{id: {id}, slug: {slug}, org_id: {org}}})'
            ' RETURN 1 AS ok',
            id=own,
            slug=slug,
            org=self.org,
        )
        await self.node(
            'CREATE (:Integration {{id: {id}, slug: {slug},'
            ' used_as_login: true}}) RETURN 1 AS ok',
            id=shared,
            slug=slug,
        )
        await self.connect(shared, f'{slug}-login-user')

        def find(org_id: str) -> typing.Awaitable[str | None]:
            return identity_repository.find_user_by_integration_slug(
                self.graph, slug, '42', org_id
            )

        # The organization's Integration has no connection for the
        # subject: the login provider must not attribute the webhook.
        self.assertIsNone(await find(self.org))
        # Another organization has no Integration with the slug.
        self.assertEqual(await find(self.other_org), f'{slug}-login-user')

        await self.connect(own, f'{slug}-org-user')
        self.assertEqual(await find(self.org), f'{slug}-org-user')

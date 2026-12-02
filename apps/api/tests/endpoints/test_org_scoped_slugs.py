"""Team, LinkDefinition, Webhook, and Integration slugs are unique per
organization, against the real graph."""

import typing
import unittest
import uuid
from collections import abc
from unittest import mock

import fastapi

from imbi.api.domain import models
from imbi.api.endpoints import (
    integrations,
    link_definitions,
    teams,
    webhooks,
)
from imbi.common import graph


class OrgScopedSlugsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        suffix = uuid.uuid4().hex[:10]
        self.orgs = [f'slug-a-{suffix}', f'slug-b-{suffix}']
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self.graph.close)
        self.addAsyncCleanup(self._cleanup)
        for org in self.orgs:
            await self._run(
                'CREATE (:Organization {{id: {org}, slug: {org},'
                ' name: {org}}}) RETURN 1 AS ok',
                org=org,
            )
        self.request = mock.Mock()
        self.request.app.url_path_for.return_value = '/x'
        self.auth = mock.Mock(principal_name='tester', service_account=None)

    async def _run(
        self, query: str, **params: typing.Any
    ) -> list[dict[str, typing.Any]]:
        return await self.graph.execute(query, params, ['ok'])

    async def _cleanup(self) -> None:
        await self._run(
            'MATCH (n)-[:BELONGS_TO]->(o:Organization) WHERE o.id IN {ids}'
            ' DETACH DELETE n RETURN 1 AS ok',
            ids=self.orgs,
        )
        await self._run(
            'MATCH (o:Organization) WHERE o.id IN {ids}'
            ' DETACH DELETE o RETURN 1 AS ok',
            ids=self.orgs,
        )

    async def _assert_per_org(
        self,
        create: abc.Callable[[str], abc.Awaitable[None]],
        get: abc.Callable[[str], abc.Awaitable[str]],
    ) -> None:
        """Both orgs can use the slug, one org cannot use it twice, and
        a lookup in an org returns the node of that org."""
        await create(self.orgs[0])
        await create(self.orgs[1])
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await create(self.orgs[0])
        self.assertEqual(ctx.exception.status_code, 409)
        for org in self.orgs:
            self.assertEqual(await get(org), org)

    async def test_team(self) -> None:
        async def create(org: str) -> None:
            await teams.create_team(
                org,
                {'name': 'Ops', 'slug': 'ops'},
                self.request,
                self.graph,
                self.auth,
            )

        async def get(org: str) -> str:
            team = await teams.get_team(
                org, 'ops', self.request, self.graph, self.auth
            )
            self.assertEqual(team['org_id'], org)
            return str(team['organization']['slug'])

        await self._assert_per_org(create, get)

    async def test_link_definition(self) -> None:
        async def create(org: str) -> None:
            await link_definitions.create_link_definition(
                org,
                link_definitions.LinkDefinitionCreate(
                    name='Repo', slug='repo'
                ),
                self.graph,
                self.auth,
            )

        async def get(org: str) -> str:
            link = await link_definitions.get_link_definition(
                org, 'repo', self.graph, self.auth
            )
            return str(link['organization']['slug'])

        await self._assert_per_org(create, get)

    async def test_webhook(self) -> None:
        async def create(org: str) -> None:
            await webhooks.create_webhook(
                org,
                models.WebhookCreate(name='Deploys'),
                self.graph,
                self.auth,
            )

        async def get(org: str) -> str:
            webhook = await webhooks.get_webhook(
                org, 'deploys', self.graph, self.auth
            )
            records = await self.graph.execute(
                'MATCH (w:Webhook {{id: {id}}}) RETURN w.org_id AS ok',
                {'id': webhook.id},
                ['ok'],
            )
            return str(graph.parse_agtype(records[0]['ok']))

        await self._assert_per_org(create, get)

    async def test_integration(self) -> None:
        plugin = mock.Mock()
        plugin.manifest.capabilities = []
        plugin.manifest.credentials = []
        plugin.manifest.icon = None
        self.enterContext(
            mock.patch.object(integrations, 'get_plugin', return_value=plugin)
        )

        async def create(org: str) -> None:
            await integrations.create_integration(
                org,
                models.IntegrationCreate(
                    plugin='github', name='GitHub', slug='github-com'
                ),
                self.graph,
                self.auth,
            )

        async def get(org: str) -> str:
            integration = await integrations.get_integration(
                org, 'github-com', self.graph, self.auth
            )
            assert integration.organization is not None
            return str(integration.organization['slug'])

        await self._assert_per_org(create, get)

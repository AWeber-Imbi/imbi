"""Tests for the secrets broker management endpoints (ADR 0022, P1).

These run against the live Postgres that ``root:services`` boots: the
graph for the organization and its member, and the ``secrets`` schema.
Each test makes its own organization.
"""

import datetime
import typing
import uuid
from unittest import mock

import httpx

from apps.api.tests import secret_support, support
from imbi.api import models, secret_broker, workflows
from imbi.api.auth import permissions
from imbi.api.secret_broker import audit, identity, providers, store
from imbi.common import clickhouse, graph, relational
from imbi.common.clickhouse import client as ch_client

ALL_PERMISSIONS = frozenset(
    {
        'secret_provider:read',
        'secret_provider:write',
        'secret_binding:read',
        'secret_binding:write',
        'secret_grant:read',
        'secret_grant:write',
        'secret_resolution:read',
        'secret_resolution:manage',
        'secret_audit:read',
    }
)


class SecretEndpointTestCase(
    secret_support.SecretCase, support.SharedAppAsyncTestCase
):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.email = f'admin-{self.org}@example.com'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'Admin', is_active: true}})
            CREATE (u)-[:MEMBER_OF {{role: 'admin'}}]->(o)
            RETURN o.id AS id
            """,
            {'org': self.org, 'email': self.email},
            ['id'],
        )
        #: The graph nodes that teardown deletes.
        self.node_ids = [self.org, self.email]
        self.permissions = set(ALL_PERMISSIONS)
        user = models.User(
            id=self.email,
            email=self.email,
            display_name='Admin',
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
        overrides[secret_broker._inject_store] = lambda: self.store
        overrides[secret_broker.get_broker] = lambda: self.broker
        await workflows.initialize()
        self.workflows = workflows.WorkflowStore(self.pool)
        overrides[workflows._inject_store] = lambda: self.workflows
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )
        self.base = f'/organizations/{self.org}'
        # No AWS here: the role probe has its own tests.
        self.check_config = mock.AsyncMock()
        patcher = mock.patch.object(
            providers.get('aws_secrets_manager'),
            'check_config',
            self.check_config,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': self.node_ids},
            ['ok'],
        )
        await self.graph.close()
        await super().asyncTearDown()

    async def _post(
        self, path: str, body: typing.Any = None
    ) -> httpx.Response:
        return await self.client.post(self.base + path, json=body)

    async def test_provider_crud(self) -> None:
        response = await self._post(
            '/secret-providers/',
            {
                'name': 'aws-prod',
                'type': 'aws_secrets_manager',
                'config': {
                    'region': 'us-east-1',
                    'role_arn': f'arn:aws:iam::123456789012:role/{self.org}',
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        provider = response.json()
        self.assertIn('static_retrieval', provider['capabilities'])
        self.assertNotIn('dynamic_issuance', provider['capabilities'])
        self.assertEqual(
            (await self.audit_events())[-1].type, 'secret_provider_created'
        )
        self.assertEqual((await self.audit_events())[-1].actor, self.email)

        response = await self._post(
            '/secret-providers/',
            {
                'name': 'aws-keys',
                'type': 'aws_secrets_manager',
                'config': {
                    'region': 'us-east-1',
                    'aws_secret_access_key': 'AKIA-should-not-echo',
                },
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertNotIn('AKIA-should-not-echo', response.text)
        response = await self._post(
            '/secret-providers/', {'name': 'v', 'type': 'vault'}
        )
        self.assertEqual(response.status_code, 422)
        response = await self._post(
            '/secret-providers/', {'name': 'aws-prod', 'type': 'fake'}
        )
        self.assertEqual(response.status_code, 409)

        url = f'/secret-providers/{provider["id"]}'
        response = await self.client.patch(
            self.base + url, json={'enabled': False}
        )
        self.assertFalse(response.json()['enabled'])
        response = await self.client.get(self.base + '/secret-providers/')
        self.assertEqual(
            {p['name'] for p in response.json()}, {'fake', 'aws-prod'}
        )
        response = await self.client.get(self.base + '/secret-providers/types')
        self.assertEqual(
            {t['type'] for t in response.json()},
            {'fake', 'aws_secrets_manager', 'github_app'},
        )
        types = {t['type']: t for t in response.json()}
        aws = types['aws_secrets_manager']
        self.assertEqual(aws['credential_classes'], ['static', 'rotated'])
        self.assertEqual(aws['locator_schema']['required'], ['secret_id'])
        self.assertEqual(
            aws['locator_schema']['properties']['secret_id']['title'],
            'Secret ID',
        )
        self.assertEqual(
            types['github_app']['credential_classes'], ['dynamic']
        )
        self.assertEqual(
            aws['config_schema']['required'], ['region', 'role_arn']
        )
        self.assertEqual(types['fake']['config_schema']['properties'], {})
        response = await self.client.delete(self.base + url)
        self.assertEqual(response.status_code, 204)

    async def test_role_without_external_id_is_refused(self) -> None:
        self.check_config.side_effect = providers.InvalidConfiguration(
            'The role trust policy must require sts:ExternalId',
            code='role_does_not_require_external_id',
        )
        response = await self._post(
            '/secret-providers/',
            {
                'name': 'aws',
                'type': 'aws_secrets_manager',
                'config': {
                    'region': 'us-east-1',
                    'role_arn': 'arn:aws:iam::123456789012:role/open',
                },
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()['detail']['error'],
            'role_does_not_require_external_id',
        )
        self.assertEqual(self.check_config.call_args.args[1], self.org)

    async def test_role_of_another_organization_is_refused(self) -> None:
        role = f'arn:aws:iam::123456789012:role/r-{uuid.uuid4().hex[:8]}'
        other_org = f'other-{uuid.uuid4().hex[:8]}'
        config = {'region': 'us-east-1', 'role_arn': role}
        other = await self.store.create(
            'providers',
            other_org,
            {
                'name': 'aws',
                'type': 'aws_secrets_manager',
                'config': config,
                'created_by': 'test',
            },
        )
        try:
            body = {
                'name': 'aws',
                'type': 'aws_secrets_manager',
                'config': config,
            }
            response = await self._post('/secret-providers/', body)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(
                response.json()['detail'],
                {
                    'error': 'role_arn_in_use',
                    'message': 'This role cannot be used',
                },
            )
            self.assertNotIn(other_org, response.text)
            # A role of its own is accepted, and the same organization
            # can use one role in two providers.
            mine = config | {'role_arn': role + '-mine'}
            for name in ('aws-1', 'aws-2'):
                response = await self._post(
                    '/secret-providers/', body | {'name': name, 'config': mine}
                )
                self.assertEqual(response.status_code, 201, response.text)
            # An update to the other organization's role is refused too.
            response = await self.client.patch(
                self.base + f'/secret-providers/{response.json()["id"]}',
                json={'config': config},
            )
            self.assertEqual(response.status_code, 409)
            with self.assertRaises(store.RoleInUse):
                await self.store.create(
                    'providers',
                    f'third-{uuid.uuid4().hex[:8]}',
                    {
                        'name': 'aws',
                        'type': 'aws_secrets_manager',
                        'config': mine,
                        'created_by': 'test',
                    },
                )
        finally:
            await self.store.delete('providers', other_org, other['id'])

    async def test_provider_test(self) -> None:
        response = await self._post(
            f'/secret-providers/{self.provider["id"]}/test'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'healthy')
        self.assertEqual(
            (await self.audit_events())[-1].type, 'secret_provider_tested'
        )
        response = await self.client.get(
            self.base + f'/secret-providers/{self.provider["id"]}'
        )
        self.assertEqual(response.json()['health_status'], 'healthy')

    async def test_workload_identity(self) -> None:
        path = self.base + '/workload-identity/'
        response = await self.client.get(path + 'types')
        self.assertIn('fake', [t['type'] for t in response.json()])
        # An exchanger without label and target_help gets defaults.
        legacy = mock.Mock(spec=['vendor'], vendor='legacy')
        with mock.patch.dict(
            identity.EXCHANGERS,
            {'fake': identity.FakeExchanger(), 'legacy': legacy},
        ):
            response = await self.client.get(path + 'exchangers')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(
            {
                'vendor': 'fake',
                'label': 'Fake (tests only)',
                'target_help': '{"service_account_id": "..."}',
            },
            response.json(),
        )
        self.assertIn(
            {'vendor': 'legacy', 'label': 'legacy', 'target_help': ''},
            response.json(),
        )
        self.assertEqual((await self.client.get(path)).status_code, 404)
        for body in (
            {'type': 'unknown'},
            {'type': 'fake', 'config': {'region': 'us-east-1'}},
        ):
            response = await self.client.put(path, json=body)
            self.assertEqual(response.status_code, 422, response.text)

        response = await self.client.put(path, json={'type': 'fake'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['updated_by'], self.email)
        self.assertEqual((await self.client.get(path)).json()['type'], 'fake')
        # A second write replaces the setting.
        response = await self.client.put(path, json={'type': 'fake'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [e.type for e in await self.audit_events()][-2:],
            ['workload_identity_updated', 'workload_identity_updated'],
        )

        self.permissions.discard('secret_provider:write')
        self.assertEqual((await self.client.delete(path)).status_code, 403)
        self.permissions.add('secret_provider:write')
        self.assertEqual((await self.client.delete(path)).status_code, 204)
        self.assertEqual((await self.client.delete(path)).status_code, 404)
        self.assertEqual(
            (await self.audit_events())[-1].type, 'workload_identity_deleted'
        )

    async def test_write_after_an_organization_delete_is_404(self) -> None:
        """A delete that commits after the endpoint found the organization,
        but before the write takes its lock, stops the write."""
        lock = relational.lock_organization_shared

        async def delete_then_lock(
            conn: typing.Any, organization_id: str
        ) -> None:
            async with self.pool.connection() as other:
                await relational.mark_organization_deleted(
                    other, organization_id
                )
            await lock(conn, organization_id)

        with mock.patch.object(
            relational, 'lock_organization_shared', delete_then_lock
        ):
            response = await self.client.put(
                self.base + '/workload-identity/', json={'type': 'fake'}
            )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertIsNone(await self.store.identity_source(self.org))

    async def test_binding_rules(self) -> None:
        body: dict[str, typing.Any] = {
            'reference': 'secret://production/pg/app',
            'provider_id': str(self.provider['id']),
            'credential_class': 'rotated',
            'locator': {'key': 'json'},
            'allowed_fields': ['token'],
            'allowed_delivery_modes': ['stdin'],
        }
        response = await self._post('/secret-bindings/', body)
        self.assertEqual(response.status_code, 201, response.text)
        binding = response.json()
        response = await self._post('/secret-bindings/', body)
        self.assertEqual(response.status_code, 409)
        for change in (
            {'reference': 'secret://production/pg/app#token'},
            {'reference': 'secret://Production/pg'},
            # Reserved for the model key (ADR 0022 amendment).
            {'reference': 'secret://imbi/model'},
            {'locator': {'key': 'x', 'arn': 'y'}},
            {'provider_id': str(uuid.uuid4())},
            {'allowed_delivery_modes': ['argument']},
            {'max_ttl_seconds': 7200},
        ):
            with self.subTest(change=change):
                response = await self._post(
                    '/secret-bindings/',
                    body | {'reference': 'secret://a/b'} | change,
                )
                self.assertEqual(response.status_code, 422, response.text)
        response = await self._post(
            f'/secret-bindings/{binding["id"]}/validate'
        )
        self.assertEqual(
            response.json(),
            {'valid': True, 'reason': None, 'metadata': {'exists': True}},
        )
        response = await self.client.patch(
            self.base + f'/secret-bindings/{binding["id"]}',
            json={'max_ttl_seconds': 60},
        )
        self.assertEqual(response.json()['max_ttl_seconds'], 60)

    async def mcp_server(self, server_id: str, **props: typing.Any) -> None:
        """An MCP server of the organization."""
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            ' CREATE (s:MCPServer {{id: {id}, slug: {id}, name: {id},'
            ' url: "https://mcp.test", enabled: true, org_id: {org},'
            ' auth_type: {auth_type}, static_header: {header},'
            ' static_value_ref: {ref}}})-[:BELONGS_TO]->(o)'
            ' RETURN s.id AS id',
            {
                'org': self.org,
                'id': server_id,
                'auth_type': props.get('auth_type', 'none'),
                'header': props.get('static_header'),
                'ref': props.get('static_value_ref'),
            },
            ['id'],
        )
        self.node_ids.append(server_id)

    async def test_mcp_server_usage(self) -> None:
        """Only servers of the organization can be listed."""
        server = f'srv-{self.org}'
        await self.mcp_server(server)
        body: dict[str, typing.Any] = {
            'reference': 'secret://production/mcp/token',
            'provider_id': str(self.provider['id']),
            'credential_class': 'static',
            'locator': {'key': 'plain'},
            'allowed_delivery_modes': ['stdin'],
        }
        response = await self._post(
            '/secret-bindings/',
            body | {'mcp_server_usage': {'servers': ['srv-unknown']}},
        )
        self.assertEqual(response.status_code, 422, response.text)
        response = await self._post(
            '/secret-bindings/',
            body | {'mcp_server_usage': {'servers': [server]}},
        )
        self.assertEqual(response.status_code, 201, response.text)
        binding = response.json()
        # The binding pins the server's URLs, auth type, and TLS check.
        self.assertEqual(
            binding['mcp_server_usage'],
            {
                'servers': [
                    {
                        'id': server,
                        'url': 'https://mcp.test/',
                        'token_url': None,
                        'auth_type': 'none',
                        'verify_ssl': True,
                    }
                ]
            },
        )
        response = await self.client.patch(
            self.base + f'/secret-bindings/{binding["id"]}',
            json={'mcp_server_usage': None},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['mcp_server_usage'])

    async def test_mcp_server_pins_are_kept(self) -> None:
        """A save keeps the pin of a listed server; only removing the
        server and adding it again pins its new URL."""
        server = f'srv-{self.org}'
        await self.mcp_server(server)
        response = await self._post(
            '/secret-bindings/',
            {
                'reference': 'secret://production/mcp/token',
                'provider_id': str(self.provider['id']),
                'credential_class': 'static',
                'locator': {'key': 'plain'},
                'allowed_delivery_modes': ['stdin'],
                'mcp_server_usage': {'servers': [server]},
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        url = self.base + f'/secret-bindings/{response.json()["id"]}'
        await self.graph.execute(
            'MATCH (s:MCPServer {{id: {id}}})'
            ' SET s.url = "https://moved.test" RETURN s.id AS id',
            {'id': server},
            ['id'],
        )

        def pinned(response: typing.Any) -> str:
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()['mcp_server_usage']['servers'][0]['url']

        for change in (
            {'description': 'changed'},
            {'mcp_server_usage': {'servers': [server]}},
        ):
            with self.subTest(change=change):
                response = await self.client.patch(url, json=change)
                self.assertEqual(pinned(response), 'https://mcp.test/')
        response = await self.client.patch(
            url, json={'mcp_server_usage': None}
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.patch(
            url, json={'mcp_server_usage': {'servers': [server]}}
        )
        self.assertEqual(pinned(response), 'https://moved.test/')

    async def test_mcp_usage_and_grants_exclude_each_other(self) -> None:
        """A grant cannot name a binding for MCP servers, and the server
        list of a granted binding does not change."""
        server = f'srv-{self.org}'
        await self.mcp_server(server)
        response = await self._post(
            '/secret-bindings/',
            {
                'reference': 'secret://production/mcp/token',
                'provider_id': str(self.provider['id']),
                'credential_class': 'static',
                'locator': {'key': 'plain'},
                'allowed_delivery_modes': ['stdin'],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        binding_id = response.json()['id']
        url = self.base + f'/secret-bindings/{binding_id}'
        grant = {
            'agent_ids': ['agent-x'],
            'binding_ids': [binding_id],
            'purposes': ['checkout'],
            'delivery_modes': ['stdin'],
        }
        response = await self._post('/secret-grants/', grant)
        self.assertEqual(response.status_code, 201, response.text)
        grant_url = self.base + f'/secret-grants/{response.json()["id"]}'
        response = await self.client.patch(
            url, json={'mcp_server_usage': {'servers': [server]}}
        )
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.client.delete(grant_url)
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.patch(
            url, json={'mcp_server_usage': {'servers': [server]}}
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self._post('/secret-grants/', grant)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('MCP servers', response.text)

    async def test_mcp_server_credentials(self) -> None:
        """A service account gets the value of a listed server; a user,
        or a server that the binding does not list, gets nothing."""
        server = f'srv-{self.org}'
        reference = 'secret://production/mcp/token'
        await self.mcp_server(
            server,
            auth_type='static',
            static_header='Authorization',
            static_value_ref=reference,
        )
        await self.add_binding(
            reference=reference,
            mcp_server_usage={
                'servers': [
                    {
                        'id': server,
                        'url': 'https://mcp.test/',
                        'token_url': None,
                        'auth_type': 'static',
                        'verify_ssl': True,
                    }
                ]
            },
        )
        path = f'/mcp-servers/{server}/credentials'
        dest = {
            'url': 'https://mcp.test/',
            'auth_type': 'static',
            'verify_ssl': True,
        }
        self.permissions.add('mcp_server:credential')
        # A user cannot read the value, even with the permission.
        response = await self.client.post(path, json=dest)
        self.assertEqual(response.status_code, 403, response.text)

        account = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-assistant', display_name='Imbi Assistant'
            ),
            auth_method='api_key',
            permissions={'mcp_server:credential'},
        )

        async def service() -> permissions.AuthContext:
            return account

        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = service
        # Another service account with the permission (an org admin can
        # give it the admin role) gets nothing.
        assert account.service_account is not None
        account.service_account.slug = 'org-admin-bot'
        response = await self.client.post(path, json=dest)
        self.assertEqual(response.status_code, 403, response.text)
        account.service_account.slug = 'imbi-assistant'
        response = await self.client.post(path, json=dest)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'static_value': secret_support.MATERIAL,
                'oauth_client_secret': None,
            },
        )
        self.assertEqual(response.headers['cache-control'], 'no-store')
        # A connection that uses other URLs than the saved ones.
        response = await self.client.post(
            path, json={**dest, 'url': 'https://moved.test/'}
        )
        self.assertEqual(response.status_code, 409, response.text)
        # A connection that does not check TLS, after the saved server
        # turned the check on.
        response = await self.client.post(
            path, json={**dest, 'verify_ssl': False}
        )
        self.assertEqual(response.status_code, 409, response.text)
        # A caller that leaves out the TLS check is refused.
        response = await self.client.post(path, json={'url': dest['url']})
        self.assertEqual(response.status_code, 422, response.text)
        # The binding no longer lists the server.
        await self.store.update(
            'bindings',
            self.org,
            (await self.store.binding_by_reference(self.org, reference))['id'],
            {'mcp_server_usage': {'servers': []}},
        )
        response = await self.client.post(path, json=dest)
        self.assertEqual(response.status_code, 403, response.text)
        account.permissions = set()
        response = await self.client.post(path, json=dest)
        self.assertEqual(response.status_code, 403, response.text)

    async def test_locator_check(self) -> None:
        """The check applies the save rules and stores no binding."""
        body = {
            'provider_id': str(self.provider['id']),
            'credential_class': 'static',
            'locator': {'key': 'json'},
        }
        bindings = self.base + '/secret-bindings/'
        before = (await self.client.get(bindings)).json()
        response = await self._post('/secret-bindings/locator-check', body)
        self.assertEqual(response.status_code, 204, response.text)
        for change in (
            {'locator': {'key': 'x', 'arn': 'y'}},
            {'provider_id': str(uuid.uuid4())},
        ):
            with self.subTest(change=change):
                response = await self._post(
                    '/secret-bindings/locator-check', body | change
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn('message', response.json()['detail'])
        self.assertEqual((await self.client.get(bindings)).json(), before)
        self.permissions.discard('secret_binding:write')
        response = await self._post('/secret-bindings/locator-check', body)
        self.assertEqual(response.status_code, 403)

    async def test_github_app_key_rules(self) -> None:
        """A github_app provider takes allowed hosts only, and its
        binding must name a provider key for the same host and App."""
        patcher = mock.patch.object(secret_broker, '_broker', self.broker)
        patcher.start()
        self.addCleanup(patcher.stop)
        response = await self._post(
            '/secret-providers/',
            {
                'name': 'evil',
                'type': 'github_app',
                'config': {'host': 'evil.example'},
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        response = await self._post(
            '/secret-providers/',
            {'name': 'gh', 'type': 'github_app', 'config': {}},
        )
        self.assertEqual(response.status_code, 201, response.text)
        provider_id = response.json()['id']
        key: dict[str, typing.Any] = {
            'reference': 'secret://production/gh/key',
            'provider_id': str(self.provider['id']),
            'credential_class': 'static',
            'locator': {'key': 'plain'},
            'allowed_delivery_modes': ['stdin'],
            'provider_key_usage': {'host': 'github.com', 'app_id': '7'},
        }
        for change in (
            {'provider_key_usage': {'host': 'evil.example', 'app_id': '7'}},
            {'credential_class': 'dynamic'},
        ):
            with self.subTest(change=change):
                response = await self._post('/secret-bindings/', key | change)
                self.assertEqual(response.status_code, 422, response.text)
        response = await self._post('/secret-bindings/', key)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()['provider_key_usage'],
            {'host': 'github.com', 'app_id': '7', 'consumers': []},
        )
        key_url = self.base + f'/secret-bindings/{response.json()["id"]}'
        app: dict[str, typing.Any] = {
            'reference': 'secret://production/gh/app',
            'provider_id': provider_id,
            'credential_class': 'dynamic',
            'allowed_delivery_modes': ['stdin'],
            'locator': {
                'app_id': '7',
                'installation_id': '42',
                'private_key': 'secret://production/gh/key',
            },
        }
        for locator, error in (
            # Any other static binding of the org is not a key.
            (
                {'private_key': 'secret://production/github/token'},
                'not_a_provider_key',
            ),
            ({'app_id': '8'}, 'provider_key_mismatch'),
        ):
            with self.subTest(locator=locator):
                response = await self._post(
                    '/secret-bindings/',
                    app | {'locator': app['locator'] | locator},
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()['detail']['error'], error)
        response = await self._post('/secret-bindings/', app)
        self.assertEqual(response.status_code, 201, response.text)
        usage = {'host': 'github.com', 'app_id': '7'}
        consumers = {'consumers': [response.json()['id']]}
        # A consumer must stay on the key's host and App id.
        for change in (
            {'host': 'aweber.ghe.com'},
            {'app_id': '8'},
            {'consumers': [str(self.binding['id'])]},
        ):
            with self.subTest(change=change):
                response = await self.client.patch(
                    key_url,
                    json={'provider_key_usage': usage | consumers | change},
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(
                    response.json()['detail']['error'],
                    'provider_key_mismatch',
                )
        response = await self.client.patch(
            key_url, json={'provider_key_usage': usage | consumers}
        )
        self.assertEqual(response.status_code, 200, response.text)
        # The key's host is github.com: the provider cannot move.
        response = await self.client.patch(
            self.base + f'/secret-providers/{provider_id}',
            json={'config': {'host': 'aweber.ghe.com'}},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'provider_key_mismatch'
        )

    async def test_github_app_binding_marks_its_key(self) -> None:
        """The first github_app binding of an unmarked key marks it for
        its host and App id and becomes a consumer. A check writes
        nothing, and a later binding cannot move the mark."""
        patcher = mock.patch.object(secret_broker, '_broker', self.broker)
        patcher.start()
        self.addCleanup(patcher.stop)
        response = await self._post(
            '/secret-providers/',
            {'name': 'gh', 'type': 'github_app', 'config': {}},
        )
        self.assertEqual(response.status_code, 201, response.text)
        provider_id = response.json()['id']
        response = await self._post(
            '/secret-bindings/',
            {
                'reference': 'secret://production/gh/key',
                'provider_id': str(self.provider['id']),
                'credential_class': 'static',
                'locator': {'key': 'plain'},
                'allowed_delivery_modes': ['stdin'],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        key_url = self.base + f'/secret-bindings/{response.json()["id"]}'
        app: dict[str, typing.Any] = {
            'reference': 'secret://production/gh/app',
            'provider_id': provider_id,
            'credential_class': 'dynamic',
            'allowed_delivery_modes': ['stdin'],
            'locator': {
                'app_id': '7',
                'private_key': 'secret://production/gh/key',
            },
        }
        check = {k: app[k] for k in ('provider_id', 'credential_class')}
        response = await self._post(
            '/secret-bindings/locator-check',
            check | {'locator': app['locator']},
        )
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.get(key_url)
        self.assertIsNone(response.json()['provider_key_usage'])
        response = await self._post('/secret-bindings/', app)
        self.assertEqual(response.status_code, 201, response.text)
        response_key = await self.client.get(key_url)
        self.assertEqual(
            response_key.json()['provider_key_usage'],
            {
                'host': 'github.com',
                'app_id': '7',
                'consumers': [response.json()['id']],
            },
        )
        response = await self._post(
            '/secret-bindings/',
            app
            | {
                'reference': 'secret://production/gh/other',
                'locator': app['locator'] | {'app_id': '8'},
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'provider_key_mismatch'
        )
        response = await self._post(
            '/secret-bindings/',
            app | {'reference': 'secret://production/gh/second'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        response_key = await self.client.get(key_url)
        self.assertEqual(
            len(response_key.json()['provider_key_usage']['consumers']), 2
        )

    async def test_provider_key_writes_are_atomic(self) -> None:
        """A second mark writes nothing, and each consumer append keeps
        the consumers that are already there."""
        key_id = self.binding['id']
        usage = {'host': 'github.com', 'app_id': '7', 'consumers': []}
        # A key that a grant names is not marked.
        self.assertIsNone(
            await self.store.mark_provider_key(self.org, key_id, usage)
        )
        await self.store.delete('grants', self.org, self.grant['id'])
        self.assertIsNotNone(
            await self.store.mark_provider_key(self.org, key_id, usage)
        )
        self.assertIsNone(
            await self.store.mark_provider_key(
                self.org, key_id, usage | {'app_id': '8'}
            )
        )
        first, second = uuid.uuid4(), uuid.uuid4()
        for consumer in (first, second, first):
            await self.store.add_provider_key_consumer(
                self.org, key_id, consumer, host='github.com', app_id='7'
            )
        self.assertIsNone(
            await self.store.add_provider_key_consumer(
                self.org, key_id, uuid.uuid4(), host='github.com', app_id='8'
            )
        )
        row = await self.store.get('bindings', self.org, key_id)
        assert row is not None
        self.assertEqual(
            row['provider_key_usage'],
            usage | {'consumers': [str(first), str(second)]},
        )

    async def test_patch_provider_key_mark(self) -> None:
        """A key stays static while marked; an explicit null clears the
        mark, and an omitted field keeps it."""
        response = await self._post(
            '/secret-bindings/',
            {
                'reference': 'secret://production/gh/key',
                'provider_id': str(self.provider['id']),
                'credential_class': 'static',
                'locator': {'key': 'plain'},
                'allowed_delivery_modes': ['stdin'],
                'provider_key_usage': {'host': 'github.com', 'app_id': '7'},
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        url = self.base + f'/secret-bindings/{response.json()["id"]}'
        response = await self.client.patch(
            url, json={'credential_class': 'dynamic'}
        )
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.patch(url, json={'max_ttl_seconds': 60})
        self.assertEqual(
            response.json()['provider_key_usage'],
            {'host': 'github.com', 'app_id': '7', 'consumers': []},
        )
        response = await self.client.patch(
            url, json={'provider_key_usage': None}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['provider_key_usage'])
        response = await self.client.get(url)
        self.assertIsNone(response.json()['provider_key_usage'])
        # Without the mark, the binding can become dynamic.
        response = await self.client.patch(
            url, json={'credential_class': 'dynamic'}
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_provider_key_and_grants_exclude_each_other(self) -> None:
        """A grant cannot name a marked key, and the mark of a granted
        binding does not change."""
        usage = {'host': 'github.com', 'app_id': '7'}
        response = await self._post(
            '/secret-bindings/',
            {
                'reference': 'secret://production/gh/key',
                'provider_id': str(self.provider['id']),
                'credential_class': 'static',
                'locator': {'key': 'plain'},
                'allowed_delivery_modes': ['stdin'],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        key_id = response.json()['id']
        url = self.base + f'/secret-bindings/{key_id}'
        grant = {
            'agent_ids': ['agent-x'],
            'binding_ids': [key_id],
            'purposes': ['checkout'],
            'delivery_modes': ['stdin'],
        }
        response = await self._post('/secret-grants/', grant)
        self.assertEqual(response.status_code, 201, response.text)
        grant_url = self.base + f'/secret-grants/{response.json()["id"]}'
        # An explicit null on an unmarked granted binding is a no-op.
        response = await self.client.patch(
            url, json={'provider_key_usage': None}
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.patch(
            url, json={'provider_key_usage': usage}
        )
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.client.get(url)
        self.assertIsNone(response.json()['provider_key_usage'])

        # A grant from before this check names a marked key.
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE secrets.bindings SET provider_key_usage ='
                ' %s::jsonb WHERE id = %s',
                ('{"host": "github.com", "app_id": "7"}', key_id),
            )
        response = await self.client.patch(
            url, json={'provider_key_usage': None}
        )
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.client.get(url)
        self.assertIsNotNone(response.json()['provider_key_usage'])

        response = await self._post('/secret-grants/', grant)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('provider key', response.text)
        response = await self.client.patch(
            self.base + f'/secret-grants/{self.grant["id"]}',
            json={'binding_ids': [key_id]},
        )
        self.assertEqual(response.status_code, 422, response.text)

        response = await self.client.delete(grant_url)
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.patch(
            url, json={'provider_key_usage': None}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['provider_key_usage'])

    async def test_dynamic_binding_needs_the_capability(self) -> None:
        response = await self._post(
            '/secret-providers/',
            {
                'name': 'aws',
                'type': 'aws_secrets_manager',
                'config': {
                    'region': 'us-east-1',
                    'role_arn': f'arn:aws:iam::123456789012:role/{self.org}',
                },
            },
        )
        response = await self._post(
            '/secret-bindings/',
            {
                'reference': 'secret://production/x',
                'provider_id': response.json()['id'],
                'credential_class': 'dynamic',
                'locator': {'secret_id': 'x'},
                'allowed_delivery_modes': ['stdin'],
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn('dynamic_issuance', response.text)

    async def test_deletion_rules(self) -> None:
        response = await self.client.delete(
            self.base + f'/secret-providers/{self.provider["id"]}'
        )
        self.assertEqual(response.status_code, 409)
        binding_url = self.base + f'/secret-bindings/{self.binding["id"]}'
        response = await self.client.delete(binding_url)
        self.assertEqual(response.status_code, 409)
        self.assertIn('grant', response.text)
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        response = await self.client.delete(
            self.base + f'/secret-grants/{self.grant["id"]}'
        )
        self.assertEqual(response.status_code, 204)
        response = await self.client.delete(binding_url)
        self.assertEqual(response.status_code, 409)
        self.assertIn('active resolution', response.text)
        await self.broker.release(
            created.resolution_id, reason='done', actor='test'
        )
        response = await self.client.delete(binding_url)
        self.assertEqual(response.status_code, 204)
        response = await self.client.delete(
            self.base + f'/secret-providers/{self.provider["id"]}'
        )
        self.assertEqual(response.status_code, 204)

    async def test_unrevoked_lease_blocks_binding_delete(self) -> None:
        await self.store.update(
            'bindings',
            self.org,
            self.binding['id'],
            {'credential_class': 'dynamic'},
        )
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )
        self.fake.fail_revoke = True
        await self.broker.release(
            created.resolution_id, reason='done', actor='test'
        )
        await self.store.delete('grants', self.org, self.grant['id'])
        url = self.base + f'/secret-bindings/{self.binding["id"]}'
        response = await self.client.delete(url)
        self.assertEqual(response.status_code, 409)
        self.assertIn('unrevoked provider lease', response.text)
        self.fake.fail_revoke = False
        await self.broker.revoke_provider_lease(
            self.org, created.resolution_id, 'test'
        )
        response = await self.client.delete(url)
        self.assertEqual(response.status_code, 204)

    async def test_evaluate_uses_the_create_constraints(self) -> None:
        request = {
            'agent_id': self.agent,
            'reference': 'secret://production/github/token',
            'purpose': 'github_write',
            'delivery_mode': 'environment',
            'delivery_target': 'GH_TOKEN',
        }
        for change in (
            {'ttl_seconds': 0},
            {'ttl_seconds': 99999},
            {'delivery_mode': 'argument'},
            {'purpose': 'Not A Purpose'},
            {'delivery_target': '../x'},
        ):
            with self.subTest(change=change):
                response = await self._post(
                    '/secret-grants/evaluate', request | change
                )
                self.assertEqual(response.status_code, 422, response.text)

    async def test_grants_and_evaluate(self) -> None:
        body = {
            'agent_ids': ['agent-x'],
            'binding_ids': [str(uuid.uuid4())],
            'purposes': ['checkout'],
            'delivery_modes': ['stdin'],
        }
        response = await self._post('/secret-grants/', body)
        self.assertEqual(response.status_code, 422)
        response = await self._post(
            '/secret-grants/',
            body | {'binding_ids': [str(self.binding['id'])]},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['project_ids'], [])

        request = {
            'agent_id': self.agent,
            'project_ids': [self.project],
            'reference': 'secret://production/github/token',
            'purpose': 'github_write',
            'delivery_mode': 'environment',
            'delivery_target': 'GH_TOKEN',
        }
        response = await self._post('/secret-grants/evaluate', request)
        self.assertEqual(
            response.json(),
            {
                'allowed': True,
                'error': None,
                'reason': None,
                'grant_id': str(self.grant['id']),
                'binding_id': str(self.binding['id']),
            },
        )
        response = await self._post(
            '/secret-grants/evaluate', request | {'agent_id': 'nobody'}
        )
        self.assertEqual(
            (response.json()['allowed'], response.json()['error']),
            (False, 'secret_access_denied'),
        )
        response = await self._post(
            '/secret-grants/evaluate', request | {'reference': 'bad'}
        )
        self.assertEqual(response.json()['error'], 'invalid_secret_reference')

    async def test_grants_without_binding_write_are_scoped(self) -> None:
        # #871: without secret_binding:write, a caller grants only
        # grantable bindings, to agents of a team that the caller is in.
        mine, theirs = f'mine-{self.org}', f'theirs-{self.org}'
        team, other = f'team-{self.org}', f'other-{self.org}'
        await self.graph.execute(
            """
            MATCH (u:User {{id: {email}}})
            CREATE (t:Team {{id: {team}}}), (x:Team {{id: {other}}})
            CREATE (u)-[:MEMBER_OF]->(t)
            CREATE (:Agent {{id: {mine}, org_id: {org}}})-[:OWNED_BY]->(t)
            CREATE (:Agent {{id: {theirs}, org_id: {org}}})-[:OWNED_BY]->(x)
            RETURN 1 AS ok
            """,
            {
                'email': self.email,
                'org': self.org,
                'team': team,
                'other': other,
                'mine': mine,
                'theirs': theirs,
            },
            ['ok'],
        )
        self.node_ids += [mine, theirs, team, other]
        grants = self.base + '/secret-grants'
        body = {
            'agent_ids': [mine],
            'binding_ids': [str(self.binding['id'])],
            'purposes': ['checkout'],
            'delivery_modes': ['stdin'],
        }
        response = await self._post(
            '/secret-grants/', body | {'agent_ids': [mine, theirs]}
        )
        self.assertEqual(response.status_code, 201, response.text)
        shared = response.json()['id']

        self.permissions.discard('secret_binding:write')
        response = await self._post('/secret-grants/', body)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'grant_binding_forbidden'
        )
        self.permissions.add('secret_binding:write')
        response = await self.client.patch(
            f'{self.base}/secret-bindings/{self.binding["id"]}',
            json={'grantable': True},
        )
        self.assertTrue(response.json()['grantable'], response.text)
        self.permissions.discard('secret_binding:write')

        for agent_ids in ([theirs], [mine, theirs]):
            response = await self._post(
                '/secret-grants/', body | {'agent_ids': agent_ids}
            )
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(
                response.json()['detail']['error'], 'grant_agent_forbidden'
            )
        response = await self._post('/secret-grants/', body)
        self.assertEqual(response.status_code, 201, response.text)
        own = response.json()['id']

        # A scoped change without binding_ids checks the stored
        # bindings and does not write them.
        response = await self.client.patch(
            f'{grants}/{own}', json={'description': 'Mine'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()['binding_ids'], [str(self.binding['id'])]
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE secrets.bindings SET grantable = FALSE WHERE id = %s',
                (self.binding['id'],),
            )
        with self.assertRaises(store.NotGrantable):
            await self.store.update(
                'grants',
                self.org,
                uuid.UUID(own),
                {'description': 'Mine again'},
                require_grantable=True,
            )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE secrets.bindings SET grantable = TRUE WHERE id = %s',
                (self.binding['id'],),
            )

        # The shared grant names an agent of another team.
        response = await self.client.patch(
            f'{grants}/{shared}', json={'enabled': False}
        )
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.delete(f'{grants}/{shared}')
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.delete(
            f'{grants}/{shared}/agents/{theirs}'
        )
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.delete(f'{grants}/{shared}/agents/{mine}')
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.get(f'{grants}/{shared}')
        self.assertEqual(response.json()['agent_ids'], [theirs])

        # A scoped write lands only while the grant names the agents
        # that the caller checked.
        grant_id = uuid.UUID(shared)
        self.assertIsNone(
            await self.store.update(
                'grants',
                self.org,
                grant_id,
                {'enabled': False},
                expect_agent_ids=[mine],
            )
        )
        self.assertFalse(
            await self.store.delete(
                'grants', self.org, grant_id, expect_agent_ids=[mine]
            )
        )
        self.assertIsNotNone(
            await self.store.update(
                'grants',
                self.org,
                grant_id,
                {'enabled': False},
                expect_agent_ids=[theirs],
            )
        )

        # The last agent goes, so the grant goes.
        response = await self.client.delete(f'{grants}/{own}/agents/{mine}')
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.get(f'{grants}/{own}')
        self.assertEqual(response.status_code, 404, response.text)
        response = await self.client.delete(f'{grants}/{own}/agents/{mine}')
        self.assertEqual(response.status_code, 404, response.text)

    async def _workflow(self, slug: str, team: str) -> str:
        await self.workflows.create(
            self.org,
            slug,
            workflows.Definition(
                name=slug,
                description='',
                owner_team_id=team,
                graph={'nodes': [], 'edges': []},
                settings={},
                validation={'issues': []},
                author=self.email,
            ),
        )
        row = await self.workflows.get(self.org, slug)
        assert row is not None
        self.addAsyncCleanup(self._delete_workflows)
        return str(row['id'])

    async def _delete_workflows(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflows.workflows WHERE organization_id = %s',
                (self.org,),
            )

    async def _workflow_grants(
        self, *, grantable: bool = True
    ) -> tuple[str, str, dict[str, typing.Any]]:
        """Two workflows, one of a team of the caller, and the body of a
        grant of an ``http_header`` binding."""
        team, other = f'team-{self.org}', f'other-{self.org}'
        await self.graph.execute(
            """
            MATCH (u:User {{id: {email}}})
            CREATE (t:Team {{id: {team}}}), (x:Team {{id: {other}}})
            CREATE (u)-[:MEMBER_OF]->(t)
            RETURN 1 AS ok
            """,
            {'email': self.email, 'team': team, 'other': other},
            ['ok'],
        )
        self.node_ids += [team, other]
        binding = await self.add_binding(
            reference='secret://production/github/http',
            allowed_delivery_modes=['http_header'],
            allowed_hosts=['api.github.com'],
            grantable=grantable,
        )
        return (
            await self._workflow('mine', team),
            await self._workflow('theirs', other),
            {
                'binding_ids': [str(binding['id'])],
                'purposes': ['github_read'],
                'delivery_modes': ['http_header'],
            },
        )

    async def _grant(self, body: dict[str, typing.Any]) -> str:
        response = await self._post('/secret-grants/', body)
        self.assertEqual(response.status_code, 201, response.text)
        return str(response.json()['id'])

    async def test_binding_allowed_hosts(self) -> None:
        body: dict[str, typing.Any] = {
            'reference': 'secret://production/github/hosts',
            'provider_id': str(self.provider['id']),
            'credential_class': 'static',
            'locator': {'key': 'plain'},
            'allowed_delivery_modes': ['http_header'],
        }
        response = await self._post('/secret-bindings/', body)
        self.assertEqual(response.status_code, 201, response.text)
        binding = response.json()
        self.assertEqual(binding['allowed_hosts'], [])
        url = self.base + f'/secret-bindings/{binding["id"]}'
        response = await self.client.patch(
            url, json={'allowed_hosts': ['api.github.com']}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['allowed_hosts'], ['api.github.com'])
        for host in ('API.github.com', 'a_b.com', 'https://x.com', ''):
            with self.subTest(host=host):
                response = await self.client.patch(
                    url, json={'allowed_hosts': [host]}
                )
                self.assertEqual(response.status_code, 422, response.text)

    async def test_workflow_grant_names_a_subject(self) -> None:
        mine, _, body = await self._workflow_grants()
        response = await self._post('/secret-grants/', body)
        self.assertEqual(response.status_code, 422, response.text)
        response = await self._post(
            '/secret-grants/', body | {'workflow_ids': [mine]}
        )
        self.assertEqual(response.status_code, 201, response.text)
        grant = response.json()
        self.assertEqual(
            (grant['agent_ids'], grant['workflow_ids']), ([], [mine])
        )
        response = await self.client.patch(
            f'{self.base}/secret-grants/{grant["id"]}',
            json={'workflow_ids': []},
        )
        self.assertEqual(response.status_code, 422, response.text)

    async def test_workflow_must_be_in_the_org(self) -> None:
        _, _, body = await self._workflow_grants()
        for workflow_ids in (['not-a-uuid'], [str(uuid.uuid4())]):
            with self.subTest(workflow_ids=workflow_ids):
                response = await self._post(
                    '/secret-grants/', body | {'workflow_ids': workflow_ids}
                )
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'unknown_workflow'
        )

    async def test_evaluate_a_workflow_request(self) -> None:
        mine, _, body = await self._workflow_grants()
        grant = await self._grant(body | {'workflow_ids': [mine]})
        request = {
            'workflow_id': mine,
            'reference': 'secret://production/github/http',
            'purpose': 'github_read',
            'delivery_mode': 'http_header',
            'delivery_target': 'api.github.com',
            'ttl_seconds': 60,
        }
        response = await self._post('/secret-grants/evaluate', request)
        self.assertEqual(response.json()['grant_id'], grant)
        response = await self._post(
            '/secret-grants/evaluate', request | {'agent_id': self.agent}
        )
        self.assertEqual(response.status_code, 422, response.text)
        long_host = f'{"a" * 63}.{"b" * 63}.com'
        response = await self._post(
            '/secret-grants/evaluate', request | {'delivery_target': long_host}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['allowed'], False)
        response = await self._post(
            '/secret-grants/evaluate',
            request | {'delivery_mode': 'file', 'delivery_target': long_host},
        )
        self.assertEqual(response.json()['error'], 'delivery_mode_not_allowed')

    async def test_scoped_caller_grants_to_own_workflows(self) -> None:
        mine, theirs, body = await self._workflow_grants()
        self.permissions.discard('secret_binding:write')
        for workflow_ids in ([theirs], [mine, theirs]):
            with self.subTest(workflow_ids=workflow_ids):
                response = await self._post(
                    '/secret-grants/', body | {'workflow_ids': workflow_ids}
                )
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(
                    response.json()['detail']['error'],
                    'grant_workflow_forbidden',
                )
        own = await self._grant(body | {'workflow_ids': [mine]})
        response = await self.client.patch(
            f'{self.base}/secret-grants/{own}',
            json={'workflow_ids': [mine, theirs]},
        )
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.delete(f'{self.base}/secret-grants/{own}')
        self.assertEqual(response.status_code, 204, response.text)

    async def test_scoped_caller_cannot_change_a_shared_grant(self) -> None:
        mine, theirs, body = await self._workflow_grants()
        shared = await self._grant(body | {'workflow_ids': [mine, theirs]})
        url = f'{self.base}/secret-grants/{shared}'
        self.permissions.discard('secret_binding:write')
        response = await self.client.patch(url, json={'workflow_ids': [mine]})
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.delete(url)
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.delete(f'{url}/workflows/{theirs}')
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.delete(f'{url}/workflows/{mine}')
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.get(url)
        self.assertEqual(response.json()['workflow_ids'], [theirs])

    async def test_scoped_write_refuses_a_changed_grant(self) -> None:
        mine, theirs, body = await self._workflow_grants()
        grant = await self._grant(body | {'workflow_ids': [mine]})
        self.permissions.discard('secret_binding:write')
        read = store.SecretStore.get

        async def read_then_share(
            secrets: store.SecretStore, *args: typing.Any
        ) -> store.Row | None:
            row = await read(secrets, *args)
            await secrets.update(
                'grants',
                self.org,
                uuid.UUID(grant),
                {'workflow_ids': [mine, theirs]},
            )
            return row

        with mock.patch.object(store.SecretStore, 'get', read_then_share):
            response = await self.client.patch(
                f'{self.base}/secret-grants/{grant}',
                json={'purposes': ['github_write']},
            )
        self.assertEqual(response.status_code, 409, response.text)
        row = await self.store.get('grants', self.org, uuid.UUID(grant))
        assert row is not None
        self.assertEqual(row['purposes'], ['github_read'])

    async def test_workflow_grant_needs_a_grantable_binding(self) -> None:
        mine, _, body = await self._workflow_grants(grantable=False)
        self.permissions.discard('secret_binding:write')
        response = await self._post(
            '/secret-grants/', body | {'workflow_ids': [mine]}
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'grant_binding_forbidden'
        )

    async def test_remove_grant_workflow(self) -> None:
        mine, theirs, body = await self._workflow_grants()
        grant = await self._grant(body | {'workflow_ids': [mine, theirs]})
        url = f'{self.base}/secret-grants/{grant}'
        response = await self.client.delete(f'{url}/workflows/{theirs}')
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.delete(f'{url}/workflows/{theirs}')
        self.assertEqual(response.status_code, 404, response.text)
        response = await self.client.delete(f'{url}/workflows/{mine}')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual((await self.client.get(url)).status_code, 404)

    async def test_retired_purpose_grant_is_refused(self) -> None:
        response = await self._post(
            '/secret-grants/',
            {
                'agent_ids': ['agent-x'],
                'binding_ids': [str(self.binding['id'])],
                'purposes': ['mcp_server'],
                'delivery_modes': ['file_descriptor'],
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()['detail']['error'], 'retired_purpose')

    async def test_setup_purpose_grant_is_file_descriptor_only(self) -> None:
        # The broker refuses these requests, so the grant could never
        # be used.
        body = {
            'agent_ids': ['agent-x'],
            'binding_ids': [str(self.binding['id'])],
            'purposes': ['model_inference'],
            'delivery_modes': ['environment'],
        }
        for change in (
            {},
            {'delivery_modes': ['file_descriptor', 'environment']},
            {'purposes': ['github_write', 'workspace_checkout']},
        ):
            with self.subTest(change=change):
                response = await self._post('/secret-grants/', body | change)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(
                    response.json()['detail']['error'],
                    'setup_purpose_file_descriptor_only',
                )
        response = await self._post(
            '/secret-grants/', body | {'delivery_modes': ['file_descriptor']}
        )
        self.assertEqual(response.status_code, 201, response.text)
        url = self.base + f'/secret-grants/{response.json()["id"]}'
        response = await self.client.patch(
            url, json={'delivery_modes': ['environment']}
        )
        self.assertEqual(response.status_code, 422, response.text)

        response = await self._post(
            '/secret-grants/',
            body | {'purposes': ['github_write']},
        )
        self.assertEqual(response.status_code, 201, response.text)
        url = self.base + f'/secret-grants/{response.json()["id"]}'
        response = await self.client.patch(
            url, json={'purposes': ['github_write', 'workspace_checkout']}
        )
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.patch(
            url, json={'purposes': ['github_write', 'npm']}
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_resolutions_never_show_handles_or_lease_ids(self) -> None:
        await self.store.update(
            'bindings',
            self.org,
            self.binding['id'],
            {'credential_class': 'dynamic'},
        )
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        responses = [
            await self.client.get(self.base + '/secret-resolutions/'),
            await self.client.get(
                self.base + f'/secret-resolutions/{created.resolution_id}'
            ),
            await self.client.get(
                self.base + '/secret-resolutions/',
                params={'state': 'active', 'task_id': str(self.task_id)},
            ),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 200, response.text)
            for value in (
                created.handle,
                row['lease_id'],
                secret_support.MATERIAL,
            ):
                self.assertNotIn(value, response.text)
            for key in ('handle', 'handle_hash', 'lease_id'):
                self.assertNotIn(f'"{key}"', response.text)
        detail = responses[1].json()
        self.assertEqual(detail['materialization_count'], 1)
        self.assertEqual(
            detail['provider_lease'],
            {
                'present': True,
                'revocation_state': 'pending',
                'revocation_reason': None,
                'revocation_attempted_at': None,
            },
        )

        url = self.base + f'/secret-resolutions/{created.resolution_id}'
        response = await self.client.post(url + '/release')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['state'], 'released')
        self.assertEqual(
            response.json()['provider_lease']['revocation_state'], 'succeeded'
        )
        self.assertEqual(
            response.json()['release_reason'], 'released_by_operator'
        )
        response = await self.client.post(url + '/revoke-provider-lease')
        self.assertEqual(response.status_code, 200)

        static = await self.broker.create_resolution(
            self.context(), self.request()
        )
        await self.store.update(
            'bindings',
            self.org,
            self.binding['id'],
            {'credential_class': 'static'},
        )
        response = await self.client.post(
            self.base
            + f'/secret-resolutions/{static.resolution_id}'
            + '/revoke-provider-lease'
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()['detail']['error'], 'provider_lease_not_revocable'
        )
        response = await self.client.post(
            self.base + f'/secret-resolutions/{uuid.uuid4()}/release'
        )
        self.assertEqual(response.status_code, 404)

    async def test_other_organizations_are_invisible(self) -> None:
        other_org = f'other-{uuid.uuid4().hex[:8]}'
        row = await self.store.create(
            'providers',
            other_org,
            {'name': 'x', 'type': 'fake', 'created_by': 'test'},
        )
        try:
            response = await self.client.get(
                self.base + f'/secret-providers/{row["id"]}'
            )
            self.assertEqual(response.status_code, 404)
            response = await self.client.delete(
                self.base + f'/secret-providers/{row["id"]}'
            )
            self.assertEqual(response.status_code, 404)
        finally:
            await self.store.delete('providers', other_org, row['id'])

    async def test_permissions(self) -> None:
        self.permissions = {'secret_provider:read'}
        checks = [
            ('get', '/secret-providers/'),
            ('post', '/secret-providers/'),
            ('get', '/secret-bindings/'),
            ('get', '/secret-grants/'),
            ('post', '/secret-grants/evaluate'),
            ('get', '/secret-resolutions/'),
            ('post', f'/secret-resolutions/{uuid.uuid4()}/release'),
            ('get', '/secret-audit-events/'),
        ]
        expected = [200, 403, 403, 403, 403, 403, 403, 403]
        found = [
            (
                await self.client.request(
                    method,
                    self.base + path,
                    json={'name': 'x', 'type': 'fake'}
                    if method == 'post'
                    else None,
                )
            ).status_code
            for method, path in checks
        ]
        self.assertEqual(found, expected)

    async def test_non_member_is_refused(self) -> None:
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}})-[m:MEMBER_OF]->()'
            ' DELETE m RETURN 1 AS ok',
            {'email': self.email},
            ['ok'],
        )
        response = await self.client.get(self.base + '/secret-providers/')
        self.assertEqual(response.status_code, 403)

    async def test_audit_paging_keeps_events_with_one_time(self) -> None:
        # The ClickHouse client is a process-wide singleton bound to the
        # loop that opened it, and each test has its own loop. Take a
        # private instance and give the old one back, as
        # test_component_facts does.
        previous = ch_client.Clickhouse._instance
        ch_client.Clickhouse._instance = None

        async def restore() -> None:
            await clickhouse.aclose()
            ch_client.Clickhouse._instance = previous

        self.addAsyncCleanup(restore)
        await clickhouse.initialize()
        await clickhouse.setup_schema()
        at = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        events = [
            audit.Event(
                organization_id=self.org,
                type='secret_materialized',
                at=at,
                event_id=f'{index:02d}-{uuid.uuid4()}',
            )
            for index in range(5)
        ]
        # Through the outbox, as the broker sweep publishes it.
        await audit.record(self.pool, events)
        with support.sink_to_clickhouse():
            await self.broker.flush_audit()
        found: list[str] = []
        cursor: dict[str, str] = {}
        for _ in range(4):
            response = await self.client.get(
                self.base + '/secret-audit-events/',
                params={'limit': 2} | cursor,
            )
            self.assertEqual(response.status_code, 200, response.text)
            page = response.json()
            if not page:
                break
            found += [e['event_id'] for e in page]
            cursor = {
                'before': page[-1]['at'],
                'before_event_id': page[-1]['event_id'],
            }
        self.assertEqual(found, sorted(e.event_id for e in events))

    async def test_audit_type_and_result_filters(self) -> None:
        """Repeated types match any of them; result matches one."""
        previous = ch_client.Clickhouse._instance
        ch_client.Clickhouse._instance = None

        async def restore() -> None:
            await clickhouse.aclose()
            ch_client.Clickhouse._instance = previous

        self.addAsyncCleanup(restore)
        await clickhouse.initialize()
        await clickhouse.setup_schema()
        events = [
            audit.Event(
                at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                organization_id=self.org,
                result=result,
                type=event_type,
            )
            for event_type, result in (
                ('secret_resolution_allowed', 'allowed'),
                ('secret_resolution_denied', 'denied'),
                ('secret_lease_revoked', 'succeeded'),
                ('secret_grant_created', 'succeeded'),
            )
        ]
        await audit.record(self.pool, events)
        with support.sink_to_clickhouse():
            await self.broker.flush_audit()

        async def types(params: dict[str, typing.Any]) -> set[str]:
            response = await self.client.get(
                self.base + '/secret-audit-events/', params=params
            )
            self.assertEqual(response.status_code, 200, response.text)
            return {e['type'] for e in response.json()}

        resolution = ['secret_resolution_allowed', 'secret_resolution_denied']
        self.assertEqual(await types({'type': resolution}), set(resolution))
        self.assertEqual(
            await types({'type': resolution, 'result': 'denied'}),
            {'secret_resolution_denied'},
        )
        self.assertEqual(len(await types({})), 4)
        response = await self.client.get(
            self.base + '/secret-audit-events/', params={'type': 'nope'}
        )
        self.assertEqual(response.status_code, 422)

    async def test_audit_events(self) -> None:
        event = audit.Event(
            organization_id=self.org, type='secret_materialized'
        )
        with mock.patch.object(
            clickhouse,
            'query',
            mock.AsyncMock(return_value=[event.model_dump()]),
        ) as query:
            response = await self.client.get(
                self.base + '/secret-audit-events/',
                params={'type': 'secret_materialized', 'limit': 5},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()[0]['event_id'], event.event_id)
        params = query.call_args.args[1]
        self.assertEqual(params['organization_id'], self.org)
        self.assertEqual(params['types'], ['secret_materialized'])
        self.assertEqual(params['result'], '')
        self.assertEqual(params['limit'], 5)
        with mock.patch.object(
            clickhouse, 'query', mock.AsyncMock(side_effect=OSError)
        ):
            response = await self.client.get(
                self.base + '/secret-audit-events/'
            )
        self.assertEqual(response.status_code, 503)


class AuditAtomicTestCase(SecretEndpointTestCase):
    """A management change and its audit row commit together."""

    async def test_outbox_failure_rolls_back_a_provider_create(
        self,
    ) -> None:
        with (
            mock.patch.object(
                audit, 'write', side_effect=RuntimeError('outbox down')
            ),
            self.assertRaises(RuntimeError),
        ):
            await self._post(
                '/secret-providers/',
                {'name': 'rolled-back', 'type': 'fake', 'config': {}},
            )
        names = [
            row['name']
            for row in await self.store.list_all('providers', self.org)
        ]
        self.assertNotIn('rolled-back', names)
        self.assertEqual(await self.audit_events(), [])

    async def test_outbox_failure_rolls_back_a_grant_update(self) -> None:
        with (
            mock.patch.object(
                audit, 'write', side_effect=RuntimeError('outbox down')
            ),
            self.assertRaises(RuntimeError),
        ):
            await self.client.patch(
                f'{self.base}/secret-grants/{self.grant["id"]}',
                json={'description': 'changed', 'enabled': False},
            )
        grant = await self.store.get('grants', self.org, self.grant['id'])
        assert grant is not None
        self.assertEqual((grant['description'], grant['enabled']), ('', True))

    async def test_change_and_event_commit_together(self) -> None:
        response = await self.client.patch(
            f'{self.base}/secret-grants/{self.grant["id"]}',
            json={'description': 'changed'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        (event,) = await self.audit_events()
        self.assertEqual(
            (event.type, event.grant_id, event.actor),
            ('secret_grant_updated', str(self.grant['id']), self.email),
        )

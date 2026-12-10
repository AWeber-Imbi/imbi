import base64
import hashlib
import hmac
import json
import time
import typing
import unittest.mock
from collections import abc

import celpy
import fastapi
import httpx
import nanoid
import pydantic
from cryptography import fernet

import imbi.gateway.app
from apps.gateway.tests import helpers
from imbi.common import graph, iggy, models
from imbi.common.auth.encryption import TokenEncryption
from imbi.common.graph import (
    _inject_graph,  # pyright: ignore[reportPrivateUsage]
    cypher,
)
from imbi.common.plugins import base as plugin_base
from imbi.common.plugins import registry as plugin_registry
from imbi.gateway import actions, notifications

if typing.TYPE_CHECKING:
    from collections import abc

_TOKEN = 'test-token'

#: A stub action that needs no project, for webhooks with no integration.
_ORG_THING = 'stub-nocreds#org_thing'

#: Captures ``run_action`` invocations across tests.
ACTION_CALLS: list[dict[str, object]] = []


async def stub_action(
    *,
    ctx: plugin_base.PluginContext,
    credentials: dict[str, str],
    external_identifier: str,
    action_config: StubActionConfig,
    event: object,
) -> None:
    ACTION_CALLS.append(
        {
            'ctx': ctx,
            'credentials': credentials,
            'external_identifier': external_identifier,
            'action_config': action_config,
            'event': event,
        }
    )


async def raising_action(
    *,
    ctx: plugin_base.PluginContext,
    credentials: dict[str, str],
    external_identifier: str,
    action_config: StubActionConfig,
    event: object,
) -> None:
    del ctx, credentials, external_identifier, action_config, event
    raise RuntimeError('test error')


async def timeout_action(
    *,
    ctx: plugin_base.PluginContext,
    credentials: dict[str, str],
    external_identifier: str,
    action_config: StubActionConfig,
    event: object,
) -> None:
    del ctx, credentials, external_identifier, action_config, event
    raise httpx.ReadTimeout('timed out')


class StubActionConfig(pydantic.BaseModel):
    label: str = 'default'


def _descriptor(
    name: str, callable_path: str, *, project_scoped: bool = True
) -> plugin_base.ActionDescriptor:
    return plugin_base.ActionDescriptor(
        name=name,
        label=name,
        callable=typing.cast('typing.Any', callable_path),
        config_model=typing.cast(
            'typing.Any',
            'apps.gateway.tests.test_notifications:StubActionConfig',
        ),
        project_scoped=project_scoped,
    )


class StubWebhookActions(plugin_base.WebhookActionsCapability):
    """webhook-actions catalog for the no-credentials stub plugin."""

    @classmethod
    def actions(cls) -> list[plugin_base.ActionDescriptor]:
        return [
            _descriptor(
                'do_thing', 'apps.gateway.tests.test_notifications:stub_action'
            ),
            _descriptor(
                'org_thing',
                'apps.gateway.tests.test_notifications:stub_action',
                project_scoped=False,
            ),
            _descriptor(
                'boom', 'apps.gateway.tests.test_notifications:raising_action'
            ),
            _descriptor(
                'unreachable',
                'apps.gateway.tests.test_notifications:timeout_action',
            ),
        ]

    @classmethod
    def signature(cls) -> plugin_base.WebhookSignature:
        return plugin_base.WebhookSignature(
            header='x-pagerduty-signature', prefix='v1=', secret='edge'
        )

    @classmethod
    def delivery_id(
        cls, headers: abc.Mapping[str, str], body: bytes
    ) -> str | None:
        return headers.get('x-stub-delivery')


class StubSignedWebhookActions(plugin_base.WebhookActionsCapability):
    """A remote that signs with the Webhook.secret, as GitHub does."""

    @classmethod
    def actions(cls) -> list[plugin_base.ActionDescriptor]:
        return []

    @classmethod
    def signature(cls) -> plugin_base.WebhookSignature:
        return plugin_base.WebhookSignature(
            header='x-hub-signature-256', prefix='sha256=', secret='webhook'
        )

    @classmethod
    def delivery_id(
        cls, headers: abc.Mapping[str, str], body: bytes
    ) -> str | None:
        return headers.get('x-github-delivery')


class StubStandardWebhookActions(plugin_base.WebhookActionsCapability):
    """A remote that signs per Standard Webhooks, as PostHog does."""

    @classmethod
    def actions(cls) -> list[plugin_base.ActionDescriptor]:
        return []

    @classmethod
    def signature(cls) -> plugin_base.WebhookSignature:
        return plugin_base.WebhookSignature(
            header='webhook-signature',
            prefix='v1,',
            secret='webhook',
            scheme='standard-webhooks',
        )


class StubCredsWebhookActions(plugin_base.WebhookActionsCapability):
    """webhook-actions catalog for the credential-requiring stub plugin."""

    @classmethod
    def actions(cls) -> list[plugin_base.ActionDescriptor]:
        return [
            _descriptor(
                'do_thing', 'apps.gateway.tests.test_notifications:stub_action'
            )
        ]


class StubNoCredsPlugin(plugin_base.Plugin):
    """Stub registered for tests that need a no-credentials plugin."""

    manifest = plugin_base.PluginManifest(
        slug='stub-nocreds',
        name='Stub (no credentials)',
        auth_type='none',
        credentials=[],
        capabilities=[
            plugin_base.Capability(
                kind='webhook-actions',
                label='Webhook actions',
                project_scoped=False,
                handler=StubWebhookActions,
            )
        ],
    )


class StubSignedPlugin(plugin_base.Plugin):
    """Stub registered for tests of the Webhook.secret signature."""

    manifest = plugin_base.PluginManifest(
        slug='stub-signed',
        name='Stub (signed with the webhook secret)',
        auth_type='none',
        capabilities=[
            plugin_base.Capability(
                kind='webhook-actions',
                label='Webhook actions',
                project_scoped=False,
                handler=StubSignedWebhookActions,
            )
        ],
    )


class StubStandardPlugin(plugin_base.Plugin):
    """Stub registered for tests of the Standard Webhooks signature."""

    manifest = plugin_base.PluginManifest(
        slug='stub-standard',
        name='Stub (Standard Webhooks)',
        auth_type='none',
        capabilities=[
            plugin_base.Capability(
                kind='webhook-actions',
                label='Webhook actions',
                project_scoped=False,
                handler=StubStandardWebhookActions,
            )
        ],
    )


class StubWithCredsPlugin(plugin_base.Plugin):
    """Stub registered for tests that exercise credential resolution."""

    manifest = plugin_base.PluginManifest(
        slug='stub-creds',
        name='Stub (with credentials)',
        credentials=[
            plugin_base.CredentialField(name='api_token', label='API Token')
        ],
        capabilities=[
            plugin_base.Capability(
                kind='webhook-actions',
                label='Webhook actions',
                project_scoped=False,
                handler=StubCredsWebhookActions,
            )
        ],
    )


class _StubIdentity(plugin_base.IdentityCapability):
    """Minimal identity handler; only exists so a plugin can declare a
    non-webhook-actions capability."""

    async def authorization_request(
        self,
        ctx: plugin_base.PluginContext,
        credentials: dict[str, str],
        redirect_uri: str,
        scopes: list[str] | None = None,
    ) -> plugin_base.AuthorizationRequest:
        del ctx, credentials, redirect_uri, scopes
        raise NotImplementedError

    async def exchange_code(
        self,
        ctx: plugin_base.PluginContext,
        credentials: dict[str, str],
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> tuple[plugin_base.IdentityProfile, plugin_base.IdentityCredentials]:
        del ctx, credentials, code, redirect_uri, code_verifier
        raise NotImplementedError

    async def refresh(
        self,
        ctx: plugin_base.PluginContext,
        credentials: dict[str, str],
        refresh_token: str,
    ) -> plugin_base.IdentityCredentials:
        del ctx, credentials, refresh_token
        raise NotImplementedError


class StubIdentityOnlyPlugin(plugin_base.Plugin):
    """Stub with only an identity capability (no webhook-actions)."""

    manifest = plugin_base.PluginManifest(
        slug='stub-identity-only',
        name='Stub (identity only)',
        auth_type='oauth2',
        capabilities=[
            plugin_base.Capability(
                kind='identity',
                label='Identity',
                project_scoped=False,
                default_enabled=False,
                handler=_StubIdentity,
            )
        ],
    )


def _install_stub_plugins() -> None:
    """Pre-populate the registry with stub plugins used across tests."""
    _registry: dict[str, plugin_registry.RegistryEntry] = (
        plugin_registry._registry  # pyright: ignore[reportPrivateUsage]
    )
    for cls in (
        StubNoCredsPlugin,
        StubSignedPlugin,
        StubStandardPlugin,
        StubWithCredsPlugin,
        StubIdentityOnlyPlugin,
    ):
        _registry[cls.manifest.slug] = plugin_registry.RegistryEntry(
            plugin_cls=cls,
            manifest=cls.manifest,
            package_name='tests',
            package_version='0.0.0',
        )


def _uninstall_stub_plugins() -> None:
    _registry: dict[str, plugin_registry.RegistryEntry] = (
        plugin_registry._registry  # pyright: ignore[reportPrivateUsage]
    )
    for slug in (
        'stub-nocreds',
        'stub-signed',
        'stub-standard',
        'stub-creds',
        'stub-identity-only',
    ):
        _registry.pop(slug, None)


#: Default per-capability state for a webhook-enabled Integration.
_WEBHOOK_ENABLED: dict[str, typing.Any] = {
    'webhook-actions': {'enabled': True}
}


class ProcessNotificationTests(helpers.TestCase):
    async def asyncSetUp(self) -> None:
        ACTION_CALLS.clear()

        self.org_id = nanoid.generate()
        self.org_slug = f'org-{self.org_id[:8]}'
        self.webhook_id = nanoid.generate()
        self.integration_slug = f'intg-{nanoid.generate()[:8]}'
        self.proj_id = nanoid.generate()
        self.ext_id = f'ext-{nanoid.generate()[:8]}'
        self.rule_ids: list[str] = []
        self.extra_project_ids: list[str] = []

        self.g = graph.Graph()
        await self.g.open()

        self._build_app()

        ts = '2024-01-01T00:00:00+00:00'

        await self.g.execute(
            'CREATE (n:Organization {{id: {id}, slug: {slug},'
            ' name: {name}, created_at: {ts}}}) RETURN n',
            {
                'id': self.org_id,
                'slug': self.org_slug,
                'name': 'Test Org',
                'ts': ts,
            },
            ['n'],
        )
        await self.g.execute(
            'CREATE (n:Webhook {{id: {id}, slug: {slug},'
            ' name: {name}, created_at: {ts}}}) RETURN n',
            {
                'id': self.webhook_id,
                'slug': f'wh-{self.webhook_id[:8]}',
                'name': 'Test Webhook',
                'ts': ts,
            },
            ['n'],
        )
        await self.g.execute(
            'MATCH (w:Webhook {{id: {wid}}}), (o:Organization {{id: {oid}}})'
            ' CREATE (w)-[:BELONGS_TO]->(o) RETURN w',
            {'wid': self.webhook_id, 'oid': self.org_id},
            ['w'],
        )
        await self.g.execute(
            'CREATE (n:Integration {{slug: {slug}, name: {name},'
            ' plugin: {plugin}, capabilities: {caps},'
            ' created_at: {ts}}}) RETURN n',
            {
                'slug': self.integration_slug,
                'name': 'Test Integration',
                'plugin': 'stub-nocreds',
                'caps': _WEBHOOK_ENABLED,
                'ts': ts,
            },
            ['n'],
        )
        await self.g.execute(
            'MATCH (intg:Integration {{slug: {islug}}}),'
            ' (o:Organization {{id: {oid}}})'
            ' CREATE (intg)-[:BELONGS_TO]->(o) RETURN intg',
            {'islug': self.integration_slug, 'oid': self.org_id},
            ['intg'],
        )
        await self.g.execute(
            'MATCH (w:Webhook {{id: {wid}}}),'
            ' (intg:Integration {{slug: {islug}}})'
            ' CREATE (w)-[:IMPLEMENTED_BY'
            ' {{identifier_selector: {sel}}}]->(intg)'
            ' RETURN w',
            {
                'wid': self.webhook_id,
                'islug': self.integration_slug,
                'sel': '/repo/id',
            },
            ['w'],
        )
        await self.g.execute(
            'CREATE (n:Project {{id: {id}, slug: {slug},'
            ' name: {name}, created_at: {ts}}}) RETURN n',
            {
                'id': self.proj_id,
                'slug': f'proj-{self.proj_id[:8]}',
                'name': 'Test Project',
                'ts': ts,
            },
            ['n'],
        )
        await self.g.execute(
            'MATCH (p:Project {{id: {pid}}}),'
            ' (intg:Integration {{slug: {islug}}})'
            ' CREATE (p)-[:EXISTS_IN {{identifier: {ext_id}}}]->(intg)'
            ' RETURN p',
            {
                'pid': self.proj_id,
                'islug': self.integration_slug,
                'ext_id': self.ext_id,
            },
            ['p'],
        )

    def _build_app(self) -> None:
        # create_app() calls plugin_registry.load_plugins() which wipes
        # the registry, so the stub plugins must be installed *after*
        # the app has been built.
        self.app = imbi.gateway.app.create_app()
        _install_stub_plugins()

        async def _override_graph() -> abc.AsyncIterator[graph.Graph]:
            yield self.g

        self.app.dependency_overrides[_inject_graph] = _override_graph

    async def asyncTearDown(self) -> None:
        for rule_id in self.rule_ids:
            await self.g.execute(
                'MATCH (n:WebhookRule {{id: {id}}})'
                ' DETACH DELETE n RETURN 1 AS r',
                {'id': rule_id},
                ['r'],
            )
        for project_id in self.extra_project_ids:
            await self.g.execute(
                'MATCH (n:Project {{id: {id}}}) DETACH DELETE n RETURN 1 AS r',
                {'id': project_id},
                ['r'],
            )
        await self.g.execute(
            'MATCH (n:Integration {{slug: {slug}}})'
            ' DETACH DELETE n RETURN 1 AS r',
            {'slug': self.integration_slug},
            ['r'],
        )
        for label, node_id in [
            ('Project', self.proj_id),
            ('Webhook', self.webhook_id),
            ('Organization', self.org_id),
        ]:
            await self.g.execute(
                f'MATCH (n:{label} {{{{id: {{id}}}}}})'
                ' DETACH DELETE n RETURN 1 AS r',
                {'id': node_id},
                ['r'],
            )
        await self.g.close()
        _uninstall_stub_plugins()

    async def _add_rule(
        self,
        *,
        handler: str = 'stub-nocreds#do_thing',
        filter_expression: str = 'true',
        ordinal: int = 1,
        handler_config: str = '{}',
    ) -> str:
        rule_id = nanoid.generate()
        self.rule_ids.append(rule_id)
        await self.g.execute(
            'CREATE (r:WebhookRule {{id: {id}, ordinal: {ord},'
            ' handler: {handler}, handler_config: {cfg},'
            ' filter_expression: {expr}}}) RETURN r',
            {
                'id': rule_id,
                'ord': ordinal,
                'handler': handler,
                'cfg': handler_config,
                'expr': filter_expression,
            },
            ['r'],
        )
        await self.g.execute(
            'MATCH (r:WebhookRule {{id: {rid}}}),'
            ' (w:Webhook {{id: {wid}}})'
            ' CREATE (r)-[:ACTIONS]->(w) RETURN r',
            {'rid': rule_id, 'wid': self.webhook_id},
            ['r'],
        )
        return rule_id

    async def _set_integration_plugin(self, plugin: str) -> None:
        await self.g.execute(
            'MATCH (n:Integration {{slug: {slug}}})'
            ' SET n.plugin = {plugin} RETURN n',
            {'slug': self.integration_slug, 'plugin': plugin},
            ['n'],
        )

    async def _set_integration_capabilities(
        self, capabilities: dict[str, typing.Any]
    ) -> None:
        await self.g.execute(
            'MATCH (n:Integration {{slug: {slug}}})'
            ' SET n.capabilities = {caps} RETURN n',
            {'slug': self.integration_slug, 'caps': capabilities},
            ['n'],
        )

    async def _set_integration_options(
        self, options: dict[str, typing.Any]
    ) -> None:
        await self.g.execute(
            'MATCH (n:Integration {{slug: {slug}}})'
            ' SET n.options = {opts} RETURN n',
            {'slug': self.integration_slug, 'opts': options},
            ['n'],
        )

    async def _set_integration_credentials(
        self, encrypted_credentials: dict[str, str]
    ) -> None:
        await self.g.execute(
            'MATCH (n:Integration {{slug: {slug}}})'
            ' SET n.encrypted_credentials = {creds} RETURN n',
            {'slug': self.integration_slug, 'creds': encrypted_credentials},
            ['n'],
        )

    async def _post(
        self,
        webhook_id: str,
        body: object,
        *,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url='http://test'
        ) as client:
            return await client.post(
                f'/notifications/{webhook_id}', json=body, headers=headers
            )

    async def _create_extra_project(self) -> str:
        project_id = nanoid.generate()
        self.extra_project_ids.append(project_id)
        ts = '2024-01-01T00:00:00+00:00'
        await self.g.execute(
            'CREATE (n:Project {{id: {id}, slug: {slug},'
            ' name: {name}, created_at: {ts}}}) RETURN n',
            {
                'id': project_id,
                'slug': f'proj-{project_id[:8]}',
                'name': 'Second Project',
                'ts': ts,
            },
            ['n'],
        )
        await self.g.execute(
            'MATCH (p:Project {{id: {pid}}}),'
            ' (intg:Integration {{slug: {islug}}})'
            ' CREATE (p)-[:EXISTS_IN {{identifier: {ext_id}}}]->(intg)'
            ' RETURN p',
            {
                'pid': project_id,
                'islug': self.integration_slug,
                'ext_id': self.ext_id,
            },
            ['p'],
        )
        return project_id

    async def test_no_webhook_found(self) -> None:
        with self.assertLogs(
            'imbi.gateway.notifications', level='WARNING'
        ) as cm:
            response = await self._post(nanoid.generate(), {})
        self.assertEqual(204, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(any('No records found' in line for line in cm.output))

    async def test_no_rules_empty_collect(self) -> None:
        body = {'repo': {'id': self.ext_id}}
        response = await self._post(self.webhook_id, body)
        self.assertEqual(204, response.status_code)
        self.assertEqual([], ACTION_CALLS)

    _FRONT_SIGNATURE: typing.ClassVar[dict[str, str]] = {
        'header': 'x-front-signature',
        'prefix': '',
        'scheme': 'hmac-hex',
        'algorithm': 'sha1',
        'encoding': 'base64',
        'secret': 'webhook',
    }

    async def _post_org(
        self,
        raw: bytes,
        headers: abc.Mapping[str, str | bytes],
        *,
        secret: str | None = None,
        signature: dict[str, str] | None = None,
        delivery_id_selector: str | None = None,
    ) -> httpx.Response:
        """Post ``raw`` to the webhook after its integration is removed."""
        await self.g.execute(
            'MATCH (w:Webhook {{id: {wid}}})-[i:IMPLEMENTED_BY]->()'
            ' DELETE i RETURN 1 AS r',
            {'wid': self.webhook_id},
            ['r'],
        )
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                await self.g.execute(
                    'MATCH (w:Webhook {{id: {wid}}})'
                    ' SET w.secret = {enc}, w.signature = {sig},'
                    ' w.delivery_id_selector = {sel} RETURN 1 AS r',
                    {
                        'wid': self.webhook_id,
                        'enc': None
                        if secret is None
                        else TokenEncryption.get_instance().encrypt(secret),
                        'sig': signature,
                        'sel': delivery_id_selector,
                    },
                    ['r'],
                )
                return await self._post_raw(raw, headers)
            finally:
                TokenEncryption.reset_instance()

    @staticmethod
    def _sign_front(secret: str, raw: bytes) -> dict[str, str]:
        digest = hmac.new(secret.encode(), raw, hashlib.sha1).digest()
        return {'X-Front-Signature': base64.b64encode(digest).decode()}

    async def test_org_webhook_runs_rules_once_without_project(self) -> None:
        await self._add_rule(handler=_ORG_THING)
        resp = await self._post_org(b'{"type": "tag"}', {})
        self.assertEqual(202, resp.status_code)
        self.assertEqual(1, len(ACTION_CALLS))
        ctx = typing.cast('plugin_base.PluginContext', ACTION_CALLS[0]['ctx'])
        self.assertEqual(
            ('', '', self.org_slug),
            (ctx.project_id, ctx.project_slug, ctx.org_slug),
        )
        event = typing.cast('dict[str, typing.Any]', ACTION_CALLS[0]['event'])
        self.assertIs(False, event['signature_verified'])
        self.assertEqual({'type': 'tag'}, event['payload'])

    async def test_org_webhook_verified_with_delivery_id(self) -> None:
        await self._add_rule(
            handler=_ORG_THING, filter_expression='payload.type == "tag"'
        )
        raw = json.dumps({'type': 'tag', 'id': 'evt_1'}).encode()
        resp = await self._post_org(
            raw,
            self._sign_front('frontsec', raw),
            secret='frontsec',
            signature=self._FRONT_SIGNATURE,
            delivery_id_selector='/id',
        )
        self.assertEqual(202, resp.status_code)
        event = typing.cast('dict[str, typing.Any]', ACTION_CALLS[0]['event'])
        self.assertIs(True, event['signature_verified'])
        self.assertEqual('evt_1', event['metadata']['delivery_id'])
        self.assertEqual(
            '[redacted]', event['metadata']['headers']['x-front-signature']
        )

    async def test_org_webhook_delivery_id_from_header(self) -> None:
        await self._add_rule(handler=_ORG_THING)
        resp = await self._post_org(
            b'{}', {'X-Request-Id': 'r-1'}, delivery_id_selector='x-request-id'
        )
        self.assertEqual(202, resp.status_code)
        event = typing.cast('dict[str, typing.Any]', ACTION_CALLS[0]['event'])
        self.assertEqual('r-1', event['metadata']['delivery_id'])

    async def test_org_webhook_delivery_id_skips_sensitive_header(
        self,
    ) -> None:
        await self._add_rule(handler=_ORG_THING)
        resp = await self._post_org(
            b'{}',
            {'Authorization': 'Bearer tok'},
            delivery_id_selector='Authorization',
        )
        self.assertEqual(202, resp.status_code)
        event = typing.cast('dict[str, typing.Any]', ACTION_CALLS[0]['event'])
        self.assertIsNone(event['metadata'].get('delivery_id'))

    async def test_org_webhook_wrong_signature_dropped(self) -> None:
        await self._add_rule(handler=_ORG_THING)
        raw = b'{"type": "tag"}'
        resp = await self._post_org(
            raw,
            self._sign_front('other', raw),
            secret='frontsec',
            signature=self._FRONT_SIGNATURE,
        )
        self.assertEqual(204, resp.status_code)
        self.assertEqual([], ACTION_CALLS)

    async def test_org_webhook_secret_without_signature_dropped(self) -> None:
        await self._add_rule(handler=_ORG_THING)
        with self.assertLogs(
            'imbi.gateway.notifications', level='WARNING'
        ) as cm:
            resp = await self._post_org(b'{}', {}, secret='frontsec')
        self.assertEqual(204, resp.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(
            any('both a signature and a secret' in line for line in cm.output)
        )

    async def test_org_webhook_skips_project_scoped_action(self) -> None:
        await self._add_rule()  # do_thing needs a project
        resp = await self._post_org(b'{}', {})
        self.assertEqual(202, resp.status_code)
        self.assertEqual([], ACTION_CALLS)

    async def test_org_webhook_creates_ticket_without_project(self) -> None:
        await self._add_rule(
            handler='gateway-actions#create_ticket',
            handler_config=json.dumps(
                {
                    'agent_slug': 'triage',
                    'title_expression': '"Look"',
                    'description_expression': 'payload.type',
                }
            ),
        )
        raw = json.dumps({'type': 'tag', 'id': 'evt_1'}).encode()
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'create_ticket',
                new_callable=unittest.mock.AsyncMock,
                return_value=httpx.Response(201),
            ) as mock_create,
        ):
            resp = await self._post_org(
                raw,
                self._sign_front('frontsec', raw),
                secret='frontsec',
                signature=self._FRONT_SIGNATURE,
                delivery_id_selector='/id',
            )
        self.assertEqual(202, resp.status_code)
        mock_create.assert_awaited_once()
        org_slug, webhook_id, delivery_id, body = mock_create.call_args.args
        self.assertEqual(
            (self.org_slug, self.webhook_id, 'evt_1'),
            (org_slug, webhook_id, delivery_id),
        )
        self.assertEqual([], body['project_ids'])
        self.assertEqual('evt_1:triage', body['idempotency_key'])

    async def test_all_conditions_false_no_handler_called(self) -> None:
        await self._add_rule(filter_expression='false')
        body = {'repo': {'id': self.ext_id}}
        with self.assertLogs(
            'imbi.gateway.notifications', level='DEBUG'
        ) as cm:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(204, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(any('no filter matches' in line for line in cm.output))

    async def test_integration_slug_of_other_org_does_not_match(self) -> None:
        # Integration slugs are unique per organization. A project of a
        # different organization, linked with the same identifier to an
        # Integration with the same slug, must not get the delivery.
        other_org = nanoid.generate()
        other_project = await self._create_extra_project()
        await self.g.execute(
            'CREATE (o:Organization {{id: {oid}, slug: {oid}}})'
            ' CREATE (i:Integration {{slug: {slug}, plugin: {plugin},'
            ' org_id: {oid}}})'
            '        -[:BELONGS_TO]->(o)'
            ' WITH i MATCH (p:Project {{id: {pid}}})-[e:EXISTS_IN]->()'
            ' DELETE e CREATE (p)-[:EXISTS_IN {{identifier: {ext}}}]->(i)'
            ' RETURN 1 AS r',
            {
                'oid': other_org,
                'slug': self.integration_slug,
                'plugin': 'stub-nocreds',
                'pid': other_project,
                'ext': self.ext_id,
            },
            ['r'],
        )
        await self._add_rule(filter_expression='true')
        response = await self._post(
            self.webhook_id, {'repo': {'id': self.ext_id}}
        )
        await self.g.execute(
            'MATCH (o:Organization {{id: {oid}}}) DETACH DELETE o'
            ' RETURN 1 AS r',
            {'oid': other_org},
            ['r'],
        )
        self.assertEqual(202, response.status_code)
        project_ids = [
            typing.cast('plugin_base.PluginContext', call['ctx']).project_id
            for call in ACTION_CALLS
        ]
        self.assertEqual([self.proj_id], project_ids)

    async def test_plugin_delivery_id_in_metadata(self) -> None:
        await self._add_rule(filter_expression='true')
        body = {'repo': {'id': self.ext_id}}
        await self._post(
            self.webhook_id, body, headers={'X-Stub-Delivery': 'd-42'}
        )
        await self._post(self.webhook_id, body)
        metadata = [
            typing.cast('dict[str, typing.Any]', call['event'])['metadata']
            for call in ACTION_CALLS
        ]
        self.assertEqual('d-42', metadata[0]['delivery_id'])
        self.assertNotIn('delivery_id', metadata[1])

    async def test_handler_called_when_condition_matches(self) -> None:
        await self._add_rule(filter_expression='true')
        body = {'repo': {'id': self.ext_id}}
        response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual(1, len(ACTION_CALLS))
        call = ACTION_CALLS[0]
        ctx = typing.cast('plugin_base.PluginContext', call['ctx'])
        self.assertEqual(self.org_slug, ctx.org_slug)
        self.assertEqual(self.proj_id, ctx.project_id)
        self.assertEqual(f'proj-{self.proj_id[:8]}', ctx.project_slug)
        self.assertEqual(self.integration_slug, ctx.integration_slug)
        event = typing.cast('dict[str, typing.Any]', call['event'])
        self.assertEqual(body, event['payload'])
        # No signing secret on the edge: nothing was verified.
        self.assertIs(False, event['signature_verified'])
        self.assertEqual({}, call['credentials'])
        self.assertEqual(self.ext_id, call['external_identifier'])
        self.assertIsNone(ctx.actor_user_id)

    async def test_body_over_limit_refused_before_dispatch(self) -> None:
        await self._add_rule(filter_expression='true')
        with self.override_environment(IMBI_GATEWAY_MAX_REQUEST_BODY_BYTES=64):
            self._build_app()
        body = {'repo': {'id': self.ext_id}, 'pad': 'x' * 64}
        response = await self._post(self.webhook_id, body)
        self.assertEqual(413, response.status_code)
        self.assertEqual(
            'payload_too_large', response.json()['detail']['error']
        )
        self.assertEqual([], ACTION_CALLS)

    async def test_body_under_limit_dispatched(self) -> None:
        await self._add_rule(filter_expression='true')
        with self.override_environment(
            IMBI_GATEWAY_MAX_REQUEST_BODY_BYTES=1024
        ):
            self._build_app()
        response = await self._post(
            self.webhook_id, {'repo': {'id': self.ext_id}}
        )
        self.assertEqual(202, response.status_code)
        self.assertEqual(1, len(ACTION_CALLS))

    async def test_webhook_actions_disabled_skips_dispatch(self) -> None:
        await self._set_integration_capabilities(
            {'webhook-actions': {'enabled': False}}
        )
        await self._add_rule(filter_expression='true')
        body = {'repo': {'id': self.ext_id}}
        with (
            unittest.mock.patch.object(
                iggy, 'publish', new=unittest.mock.AsyncMock()
            ) as mock_publish,
            self.assertLogs('imbi.gateway.notifications', level='DEBUG') as cm,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(204, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        # The delivery is still recorded (phase-1) even though no handler
        # runs, so PagerDuty-style event capture keeps working.
        mock_publish.assert_awaited_once()
        self.assertTrue(
            any(
                'webhook-actions capability disabled' in line
                for line in cm.output
            )
        )

    async def test_filter_matches_on_request_header(self) -> None:
        await self._add_rule(
            filter_expression='metadata.headers["x-github-event"] == "push"'
        )
        body = {'repo': {'id': self.ext_id}}
        response = await self._post(
            self.webhook_id, body, headers={'X-GitHub-Event': 'push'}
        )
        self.assertEqual(202, response.status_code)
        self.assertEqual(1, len(ACTION_CALLS))

    async def test_filter_skips_on_non_matching_header(self) -> None:
        await self._add_rule(
            filter_expression='metadata.headers["x-github-event"] == "push"'
        )
        body = {'repo': {'id': self.ext_id}}
        response = await self._post(
            self.webhook_id, body, headers={'X-GitHub-Event': 'deployment'}
        )
        self.assertEqual(204, response.status_code)
        self.assertEqual([], ACTION_CALLS)

    async def _set_edge_secret(self, secret: str) -> None:
        """Encrypt ``secret`` onto the project's EXISTS_IN edge."""
        enc = TokenEncryption.get_instance().encrypt(secret)
        await self.g.execute(
            'MATCH (:Project {{id: {pid}}})'
            '      -[ei:EXISTS_IN {{identifier: {ext_id}}}]->()'
            ' SET ei.webhook_secret_enc = {enc} RETURN 1 AS r',
            {'pid': self.proj_id, 'ext_id': self.ext_id, 'enc': enc},
            ['r'],
        )

    async def _set_project_edge_secret(
        self, project_id: str, secret: str
    ) -> None:
        """Encrypt ``secret`` onto a specific project's EXISTS_IN edge."""
        enc = TokenEncryption.get_instance().encrypt(secret)
        await self.g.execute(
            'MATCH (:Project {{id: {pid}}})'
            '      -[ei:EXISTS_IN {{identifier: {ext_id}}}]->()'
            ' SET ei.webhook_secret_enc = {enc} RETURN 1 AS r',
            {'pid': project_id, 'ext_id': self.ext_id, 'enc': enc},
            ['r'],
        )

    async def _post_raw(
        self, raw: bytes, headers: abc.Mapping[str, str | bytes]
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url='http://test'
        ) as client:
            return await client.post(
                f'/notifications/{self.webhook_id}',
                content=raw,
                headers={'content-type': 'application/json', **headers},
            )

    @staticmethod
    def _sign(secret: str, raw: bytes) -> str:
        digest = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return f'v1={digest}'

    async def test_valid_signature_accepted(self) -> None:
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                await self._set_edge_secret('whsec')
                await self._add_rule(filter_expression='true')
                raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
                resp = await self._post_raw(
                    raw, {'X-PagerDuty-Signature': self._sign('whsec', raw)}
                )
                self.assertEqual(202, resp.status_code)
                self.assertEqual(1, len(ACTION_CALLS))
                event = typing.cast(
                    'dict[str, typing.Any]', ACTION_CALLS[0]['event']
                )
                self.assertIs(True, event['signature_verified'])
            finally:
                TokenEncryption.reset_instance()

    async def test_multi_token_signature_accepted(self) -> None:
        # Comma-separated tokens (secret rotation) verify if any matches.
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                await self._set_edge_secret('whsec')
                await self._add_rule(filter_expression='true')
                raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
                header = f'v1=deadbeef,{self._sign("whsec", raw)}'
                resp = await self._post_raw(
                    raw, {'X-PagerDuty-Signature': header}
                )
                self.assertEqual(202, resp.status_code)
                self.assertEqual(1, len(ACTION_CALLS))
            finally:
                TokenEncryption.reset_instance()

    async def test_tampered_body_dropped(self) -> None:
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                await self._set_edge_secret('whsec')
                await self._add_rule(filter_expression='true')
                signed = json.dumps({'repo': {'id': self.ext_id}}).encode()
                sig = self._sign('whsec', signed)
                # Same id (so the project still resolves) but extra bytes,
                # so the signature no longer matches the delivered body.
                tampered = json.dumps(
                    {'repo': {'id': self.ext_id}, 'evil': True}
                ).encode()
                resp = await self._post_raw(
                    tampered, {'X-PagerDuty-Signature': sig}
                )
                self.assertEqual(204, resp.status_code)
                self.assertEqual([], ACTION_CALLS)
            finally:
                TokenEncryption.reset_instance()

    async def test_missing_signature_header_dropped(self) -> None:
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                await self._set_edge_secret('whsec')
                await self._add_rule(filter_expression='true')
                raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
                resp = await self._post_raw(raw, {})
                self.assertEqual(204, resp.status_code)
                self.assertEqual([], ACTION_CALLS)
            finally:
                TokenEncryption.reset_instance()

    async def test_undecryptable_secret_dropped(self) -> None:
        # A stored secret that isn't valid ciphertext fails closed
        # rather than 5xx-ing or letting the delivery through.
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                await self.g.execute(
                    'MATCH (:Project {{id: {pid}}})'
                    '      -[ei:EXISTS_IN {{identifier: {ext_id}}}]->()'
                    ' SET ei.webhook_secret_enc = {enc} RETURN 1 AS r',
                    {
                        'pid': self.proj_id,
                        'ext_id': self.ext_id,
                        'enc': 'not-valid-ciphertext',
                    },
                    ['r'],
                )
                await self._add_rule(filter_expression='true')
                raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
                resp = await self._post_raw(
                    raw, {'X-PagerDuty-Signature': 'v1=whatever'}
                )
                self.assertEqual(204, resp.status_code)
                self.assertEqual([], ACTION_CALLS)
            finally:
                TokenEncryption.reset_instance()

    async def test_multi_project_divergent_secret_fails_closed(self) -> None:
        # When external_id fans out to two projects with different
        # secrets, a signature valid for only one edge must not let the
        # delivery through: every secret-bearing edge has to verify, so
        # acceptance is not dependent on row order.
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                second_id = await self._create_extra_project()
                await self._set_edge_secret('whsec')
                await self._set_project_edge_secret(second_id, 'other-secret')
                await self._add_rule(filter_expression='true')
                raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
                # Signed only for the first project's secret.
                resp = await self._post_raw(
                    raw, {'X-PagerDuty-Signature': self._sign('whsec', raw)}
                )
                self.assertEqual(204, resp.status_code)
                self.assertEqual([], ACTION_CALLS)
            finally:
                TokenEncryption.reset_instance()

    async def test_multi_project_all_secrets_verify_accepted(self) -> None:
        # Same external_id, two projects, the request is signed with the
        # shared secret carried by every edge: the delivery is accepted
        # and fans out to both projects.
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                second_id = await self._create_extra_project()
                await self._set_edge_secret('whsec')
                await self._set_project_edge_secret(second_id, 'whsec')
                await self._add_rule(filter_expression='true')
                raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
                resp = await self._post_raw(
                    raw, {'X-PagerDuty-Signature': self._sign('whsec', raw)}
                )
                self.assertEqual(202, resp.status_code)
                self.assertEqual(2, len(ACTION_CALLS))
            finally:
                TokenEncryption.reset_instance()

    async def test_signature_verified_is_per_project(self) -> None:
        # One edge has a secret and one has none. The signature proves
        # the delivery only for the project whose edge has the secret.
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                second_id = await self._create_extra_project()
                await self._set_edge_secret('whsec')
                await self._add_rule(filter_expression='true')
                raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
                resp = await self._post_raw(
                    raw, {'X-PagerDuty-Signature': self._sign('whsec', raw)}
                )
                self.assertEqual(202, resp.status_code)
                verified = {
                    typing.cast(
                        'plugin_base.PluginContext', call['ctx']
                    ).project_id: typing.cast(
                        'dict[str, typing.Any]', call['event']
                    )['signature_verified']
                    for call in ACTION_CALLS
                }
                self.assertEqual(
                    {self.proj_id: True, second_id: False}, verified
                )
            finally:
                TokenEncryption.reset_instance()

    async def _post_github(
        self,
        secret: str | None,
        raw: bytes,
        headers: abc.Mapping[str, str | bytes],
        plugin: str = 'stub-signed',
    ) -> httpx.Response:
        """Post ``raw`` to the webhook with ``secret`` as its secret."""
        await self._set_integration_plugin(plugin)
        await self._add_rule(filter_expression='true')
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                if secret is not None:
                    await self.g.execute(
                        'MATCH (w:Webhook {{id: {wid}}})'
                        ' SET w.secret = {enc} RETURN 1 AS r',
                        {
                            'wid': self.webhook_id,
                            'enc': TokenEncryption.get_instance().encrypt(
                                secret
                            ),
                        },
                        ['r'],
                    )
                return await self._post_raw(raw, headers)
            finally:
                TokenEncryption.reset_instance()

    @staticmethod
    def _sign_github(secret: str, raw: bytes) -> str:
        digest = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return f'sha256={digest}'

    def _github_verified(self) -> object:
        event = typing.cast('dict[str, typing.Any]', ACTION_CALLS[0]['event'])
        return event['github_signature_verified']

    async def test_github_valid_signature_accepted(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        resp = await self._post_github(
            'ghsec',
            raw,
            {'X-Hub-Signature-256': self._sign_github('ghsec', raw)},
        )
        self.assertEqual(202, resp.status_code)
        self.assertEqual(1, len(ACTION_CALLS))
        self.assertIs(True, self._github_verified())

    async def test_github_wrong_signature_dropped(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        with self.assertLogs(
            'imbi.gateway.notifications', level='WARNING'
        ) as cm:
            resp = await self._post_github(
                'ghsec',
                raw,
                {'X-Hub-Signature-256': self._sign_github('other', raw)},
            )
        self.assertEqual(204, resp.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(
            any('verification failed' in line for line in cm.output)
        )

    async def test_github_missing_signature_dropped(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        resp = await self._post_github('ghsec', raw, {})
        self.assertEqual(204, resp.status_code)
        self.assertEqual([], ACTION_CALLS)

    async def test_github_tampered_body_dropped(self) -> None:
        signed = json.dumps({'repo': {'id': self.ext_id}}).encode()
        tampered = json.dumps(
            {'repo': {'id': self.ext_id}, 'extra': True}
        ).encode()
        resp = await self._post_github(
            'ghsec',
            tampered,
            {'X-Hub-Signature-256': self._sign_github('ghsec', signed)},
        )
        self.assertEqual(204, resp.status_code)
        self.assertEqual([], ACTION_CALLS)

    async def test_github_sha1_or_malformed_signature_dropped(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        sha1 = hmac.new(b'ghsec', raw, hashlib.sha1).hexdigest()
        sha256 = hmac.new(b'ghsec', raw, hashlib.sha256).hexdigest()
        for headers in (
            {'X-Hub-Signature': f'sha1={sha1}'},
            {'X-Hub-Signature-256': f'sha1={sha1}'},
            {'X-Hub-Signature-256': sha256},
            {'X-Hub-Signature-256': f'v1={sha256}'},
            {'X-Hub-Signature-256': 'sha256='},
            {'X-Hub-Signature-256': 'sha256=\xe9'.encode('latin-1')},
        ):
            with self.subTest(headers=headers):
                resp = await self._post_github('ghsec', raw, headers)
                self.assertEqual(204, resp.status_code)
                self.assertEqual([], ACTION_CALLS)

    async def test_github_no_secret_processed_unverified(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        with self.assertLogs(
            'imbi.gateway.notifications', level='WARNING'
        ) as cm:
            first = await self._post_github(None, raw, {})
            second = await self._post_raw(raw, {})
        self.assertEqual(202, first.status_code)
        self.assertEqual(202, second.status_code)
        self.assertIs(False, self._github_verified())
        # Logged once per webhook, not once per delivery.
        self.assertEqual(
            1, sum('Webhook has no secret' in o for o in cm.output)
        )

    async def test_unsigned_plugin_webhook_secret_not_checked(self) -> None:
        # Only a plugin with a ``webhook`` signature is checked against
        # Webhook.secret; stub-creds declares no signature.
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        resp = await self._post_github('ghsec', raw, {}, plugin='stub-creds')
        self.assertEqual(202, resp.status_code)
        self.assertIs(False, self._github_verified())

    async def test_signed_webhook_of_unloaded_plugin_dropped(self) -> None:
        # Without the plugin the signature is unknown: fail closed.
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        resp = await self._post_github(
            'ghsec',
            raw,
            {'X-Hub-Signature-256': self._sign_github('ghsec', raw)},
            plugin='not-installed',
        )
        self.assertEqual(204, resp.status_code)
        self.assertEqual([], ACTION_CALLS)

    async def test_plugin_signature_failure_dropped(self) -> None:
        # A plugin whose signature() raises: fail closed, no HTTP 500.
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        with (
            unittest.mock.patch.object(
                notifications,
                '_webhook_signature',
                side_effect=RuntimeError('boom'),
            ),
            self.assertLogs(notifications.LOGGER, level='ERROR'),
        ):
            resp = await self._post_github(
                'ghsec',
                raw,
                {'X-Hub-Signature-256': self._sign_github('ghsec', raw)},
            )
        self.assertEqual(204, resp.status_code)
        self.assertEqual([], ACTION_CALLS)

    # -- Standard Webhooks (PostHog) -------------------------------------

    _WHSEC_KEY = b'0123456789abcdef0123456789abcdef'
    _WHSEC = 'whsec_' + base64.b64encode(_WHSEC_KEY).decode()

    @classmethod
    def _sign_standard(
        cls,
        raw: bytes,
        *,
        key: bytes | None = None,
        message_id: str = 'msg_1',
        timestamp: str | None = None,
    ) -> dict[str, str]:
        """Return the three Standard Webhooks headers for ``raw``."""
        timestamp = timestamp or str(int(time.time()))
        signed = b'.'.join((message_id.encode(), timestamp.encode(), raw))
        digest = hmac.new(
            key or cls._WHSEC_KEY, signed, hashlib.sha256
        ).digest()
        return {
            'webhook-id': message_id,
            'webhook-timestamp': timestamp,
            'webhook-signature': 'v1,' + base64.b64encode(digest).decode(),
        }

    async def _post_standard(
        self,
        secret: str | None,
        raw: bytes,
        headers: abc.Mapping[str, str | bytes],
    ) -> httpx.Response:
        return await self._post_github(
            secret, raw, headers, plugin='stub-standard'
        )

    async def test_standard_valid_signature_accepted(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        resp = await self._post_standard(
            self._WHSEC, raw, self._sign_standard(raw)
        )
        self.assertEqual(202, resp.status_code)
        self.assertEqual(1, len(ACTION_CALLS))
        self.assertIs(True, self._github_verified())

    async def test_standard_secret_without_prefix_accepted(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        resp = await self._post_standard(
            self._WHSEC.removeprefix('whsec_'),
            raw,
            self._sign_standard(raw),
        )
        self.assertEqual(202, resp.status_code)
        self.assertEqual(1, len(ACTION_CALLS))

    async def test_standard_multi_token_accepted(self) -> None:
        # Space-separated tokens (secret rotation) verify if any matches.
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        headers = self._sign_standard(raw)
        headers['webhook-signature'] = (
            'v1,AAAA v2a,BBBB ' + headers['webhook-signature']
        )
        resp = await self._post_standard(self._WHSEC, raw, headers)
        self.assertEqual(202, resp.status_code)
        self.assertEqual(1, len(ACTION_CALLS))

    async def test_standard_wrong_key_dropped(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        with self.assertLogs(
            'imbi.gateway.notifications', level='WARNING'
        ) as cm:
            resp = await self._post_standard(
                self._WHSEC, raw, self._sign_standard(raw, key=b'other')
            )
        self.assertEqual(204, resp.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(
            any('verification failed' in line for line in cm.output)
        )

    async def test_standard_tampered_body_dropped(self) -> None:
        signed = json.dumps({'repo': {'id': self.ext_id}}).encode()
        tampered = json.dumps(
            {'repo': {'id': self.ext_id}, 'extra': True}
        ).encode()
        resp = await self._post_standard(
            self._WHSEC, tampered, self._sign_standard(signed)
        )
        self.assertEqual(204, resp.status_code)
        self.assertEqual([], ACTION_CALLS)

    async def test_standard_replayed_id_or_timestamp_dropped(self) -> None:
        # The id and timestamp are part of the signed content, so a
        # delivery whose headers changed after signing does not verify.
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        for changed in ('webhook-id', 'webhook-timestamp'):
            with self.subTest(changed=changed):
                ACTION_CALLS.clear()
                headers = self._sign_standard(raw)
                headers[changed] = (
                    'msg_2'
                    if changed == 'webhook-id'
                    else str(int(headers[changed]) + 1)
                )
                resp = await self._post_standard(self._WHSEC, raw, headers)
                self.assertEqual(204, resp.status_code)
                self.assertEqual([], ACTION_CALLS)

    async def test_standard_stale_timestamp_dropped(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        now = int(time.time())
        for name, stamp in (
            ('past', str(now - 3600)),
            ('future', str(now + 3600)),
            ('oversized', '9' * 400),
        ):
            with self.subTest(case=name):
                ACTION_CALLS.clear()
                with self.assertLogs(
                    'imbi.gateway.notifications', level='WARNING'
                ) as cm:
                    resp = await self._post_standard(
                        self._WHSEC,
                        raw,
                        self._sign_standard(raw, timestamp=stamp),
                    )
                self.assertEqual(204, resp.status_code)
                self.assertEqual([], ACTION_CALLS)
                self.assertTrue(any('tolerance' in line for line in cm.output))

    async def test_standard_malformed_headers_dropped(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        good = self._sign_standard(raw)
        cases: dict[str, dict[str, str]] = {
            'no id': {k: v for k, v in good.items() if k != 'webhook-id'},
            'no timestamp': {
                k: v for k, v in good.items() if k != 'webhook-timestamp'
            },
            'no signature': {
                k: v for k, v in good.items() if k != 'webhook-signature'
            },
            'non-integer timestamp': {**good, 'webhook-timestamp': 'now'},
            'hex token': {
                **good,
                'webhook-signature': 'v1,'
                + hmac.new(self._WHSEC_KEY, raw, hashlib.sha256).hexdigest(),
            },
        }
        for name, headers in cases.items():
            with self.subTest(case=name):
                ACTION_CALLS.clear()
                resp = await self._post_standard(self._WHSEC, raw, headers)
                self.assertEqual(204, resp.status_code)
                self.assertEqual([], ACTION_CALLS)

    async def test_standard_non_base64_secret_dropped(self) -> None:
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        with self.assertLogs(
            'imbi.gateway.notifications', level='WARNING'
        ) as cm:
            resp = await self._post_standard(
                'whsec_not*base64', raw, self._sign_standard(raw)
            )
        self.assertEqual(204, resp.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(any('not base64' in line for line in cm.output))

    async def _post_github_ticket(
        self, secret: str | None, action: str = 'create_ticket'
    ) -> unittest.mock.AsyncMock:
        """Post a GitHub delivery to a webhook with an ``action`` rule,
        signed with ``secret`` when the webhook has one."""
        await self._add_rule(
            handler=f'gateway-actions#{action}',
            handler_config=json.dumps(
                {
                    'agent_slug': 'triage',
                    'title_expression': '"Fix it"',
                    'description_expression': '"The check failed."',
                }
            ),
            ordinal=2,
        )
        raw = json.dumps({'repo': {'id': self.ext_id}}).encode()
        headers = {'X-GitHub-Delivery': 'd-1'}
        if secret is not None:
            headers['X-Hub-Signature-256'] = self._sign_github(secret, raw)
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'create_ticket',
                new_callable=unittest.mock.AsyncMock,
                return_value=httpx.Response(201),
            ) as mock_create,
        ):
            resp = await self._post_github(secret, raw, headers)
        self.assertEqual(202, resp.status_code)
        return mock_create

    async def test_github_verified_delivery_creates_ticket(self) -> None:
        # No secret on the EXISTS_IN edge: the GitHub HMAC check alone
        # makes the delivery verified for the project.
        mock_create = await self._post_github_ticket('ghsec')
        event = typing.cast('dict[str, typing.Any]', ACTION_CALLS[0]['event'])
        self.assertIs(True, event['signature_verified'])
        mock_create.assert_awaited_once()
        self.assertEqual(
            (self.org_slug, self.webhook_id, 'd-1'),
            mock_create.call_args.args[:3],
        )

    async def test_old_action_name_creates_ticket(self) -> None:
        # Saved rules name the action create_agent_task (before ADR 0028).
        mock_create = await self._post_github_ticket(
            'ghsec', 'create_agent_task'
        )
        mock_create.assert_awaited_once()

    async def test_github_no_secret_skips_ticket(self) -> None:
        with self.assertLogs('imbi.gateway.actions', level='WARNING') as cm:
            mock_create = await self._post_github_ticket(None)
        event = typing.cast('dict[str, typing.Any]', ACTION_CALLS[0]['event'])
        self.assertIs(False, event['signature_verified'])
        mock_create.assert_not_called()
        self.assertTrue(
            any('no verified signature' in line for line in cm.output)
        )

    async def test_filter_matches_on_resolved_event_type(self) -> None:
        await self._set_implemented_by(event_type_selector='x-github-event')
        await self._add_rule(filter_expression='type == "push"')
        body = {'repo': {'id': self.ext_id}}
        response = await self._post(
            self.webhook_id, body, headers={'X-GitHub-Event': 'push'}
        )
        self.assertEqual(202, response.status_code)
        self.assertEqual(1, len(ACTION_CALLS))

    async def test_filter_matches_on_payload_field(self) -> None:
        await self._add_rule(filter_expression='payload.action == "opened"')
        body = {'repo': {'id': self.ext_id}, 'action': 'opened'}
        response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual(1, len(ACTION_CALLS))

    async def test_integration_options_and_capability_options_reach_context(
        self,
    ) -> None:
        await self._set_integration_options(
            {'host': 'example.ghe.com', 'flavor': 'ghes'}
        )
        await self._set_integration_capabilities(
            {'webhook-actions': {'enabled': True, 'options': {'foo': 'bar'}}}
        )
        await self._add_rule(handler='stub-nocreds#do_thing')
        body = {'repo': {'id': self.ext_id}}
        response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual(1, len(ACTION_CALLS))
        ctx = typing.cast('plugin_base.PluginContext', ACTION_CALLS[0]['ctx'])
        self.assertEqual(
            {'host': 'example.ghe.com', 'flavor': 'ghes'},
            ctx.integration_options,
        )
        self.assertEqual({'foo': 'bar'}, ctx.capability_options)

    async def test_handler_called_for_each_matching_project(self) -> None:
        await self._add_rule(filter_expression='true')
        second_proj_id = await self._create_extra_project()
        body = {'repo': {'id': self.ext_id}}
        response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual(2, len(ACTION_CALLS))
        project_ids = {
            typing.cast('plugin_base.PluginContext', call['ctx']).project_id
            for call in ACTION_CALLS
        }
        self.assertEqual({self.proj_id, second_proj_id}, project_ids)

    async def test_verified_edge_wins_over_unverified_match(self) -> None:
        # A manual (unverified) link on a second project must not receive
        # deliveries once the real project's edge is verified.
        await self._add_rule(filter_expression='true')
        await self._create_extra_project()
        await self.g.execute(
            'MATCH (:Project {{id: {pid}}})'
            '      -[ei:EXISTS_IN {{identifier: {ext_id}}}]->()'
            ' SET ei.verified_identifier = {ext_id} RETURN 1 AS r',
            {'pid': self.proj_id, 'ext_id': self.ext_id},
            ['r'],
        )
        response = await self._post(
            self.webhook_id, {'repo': {'id': self.ext_id}}
        )
        self.assertEqual(202, response.status_code)
        self.assertEqual(
            [self.proj_id],
            [
                typing.cast('plugin_base.PluginContext', c['ctx']).project_id
                for c in ACTION_CALLS
            ],
        )

    async def test_project_id_squat_loses_to_verified_edge(self) -> None:
        # Grafana: a manual link on another project with this project's
        # ID as identifier must not get its deliveries once the plugin
        # writeback verified this project's edge.
        squatter = await self._create_extra_project()
        await self.g.execute(
            'MATCH (p:Project)-[ei:EXISTS_IN]->()'
            ' WHERE p.id IN [{pid}, {squatter}]'
            ' SET ei.identifier = {pid} RETURN 1 AS r',
            {'pid': self.proj_id, 'squatter': squatter},
            ['r'],
        )
        await self.g.execute(
            'MATCH (:Project {{id: {pid}}})-[ei:EXISTS_IN]->()'
            ' SET ei.verified_identifier = {pid} RETURN 1 AS r',
            {'pid': self.proj_id},
            ['r'],
        )
        await self._add_rule(filter_expression='true')
        response = await self._post(
            self.webhook_id, {'repo': {'id': self.proj_id}}
        )
        self.assertEqual(202, response.status_code)
        self.assertEqual(
            [self.proj_id],
            [
                typing.cast('plugin_base.PluginContext', c['ctx']).project_id
                for c in ACTION_CALLS
            ],
        )

    async def test_handlers_run_in_ordinal_order(self) -> None:
        # Ordering is load-bearing: ``add_deployment_event`` drops its
        # event when the release is missing, so it has to run after
        # ``create_release``, and ``publish_release`` after both.  The
        # rules are created out of order so a pass can't come for free
        # from insertion order.
        for ordinal in (3, 1, 2):
            await self._add_rule(
                handler_config=json.dumps({'label': f'rule-{ordinal}'}),
                ordinal=ordinal,
            )
        response = await self._post(
            self.webhook_id, {'repo': {'id': self.ext_id}}
        )
        self.assertEqual(202, response.status_code)
        labels = [
            typing.cast('StubActionConfig', call['action_config']).label
            for call in ACTION_CALLS
        ]
        self.assertEqual(['rule-1', 'rule-2', 'rule-3'], labels)

    async def test_project_not_found_for_external_id(self) -> None:
        await self._add_rule(filter_expression='true')
        body = {'repo': {'id': 'no-such-external-id'}}
        with self.assertLogs(
            'imbi.gateway.notifications', level='WARNING'
        ) as cm:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(204, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(any('no project found' in line for line in cm.output))

    async def test_project_id_does_not_match_without_edge_identifier(
        self,
    ) -> None:
        await self._add_rule(filter_expression='true')
        with self.assertLogs('imbi.gateway.notifications', level='WARNING'):
            response = await self._post(
                self.webhook_id, {'repo': {'id': self.proj_id}}
            )
        self.assertEqual(204, response.status_code)
        self.assertEqual([], ACTION_CALLS)

    async def test_unknown_plugin_slug_logs_error_and_skips(self) -> None:
        await self._add_rule(handler='no-such-plugin#do_thing')
        body = {'repo': {'id': self.ext_id}}
        with self.assertLogs(
            'imbi.gateway.notifications', level='ERROR'
        ) as cm:
            response = await self._post(self.webhook_id, body)
        # Dispatcher logs and skips the rule; events were recorded so 202.
        self.assertEqual(202, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(any('Unknown plugin' in line for line in cm.output))

    async def test_plugin_without_webhook_actions_logs_error_and_skips(
        self,
    ) -> None:
        # A rule whose plugin exposes no webhook-actions capability is
        # logged and skipped rather than dispatched.
        await self._add_rule(handler='stub-identity-only#do_thing')
        body = {'repo': {'id': self.ext_id}}
        with self.assertLogs(
            'imbi.gateway.notifications', level='ERROR'
        ) as cm:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(
            any(
                'exposes no webhook-actions capability' in line
                for line in cm.output
            )
        )

    async def test_unknown_action_name_logs_error_and_skips(self) -> None:
        await self._add_rule(handler='stub-nocreds#missing_action')
        body = {'repo': {'id': self.ext_id}}
        with self.assertLogs(
            'imbi.gateway.notifications', level='ERROR'
        ) as cm:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(
            any('does not expose action' in line for line in cm.output)
        )

    async def test_invalid_handler_string_skips_only_that_rule(self) -> None:
        # A handler that doesn't match the `#` shape fails WebhookRule
        # validation; that rule is skipped and the others still run.
        await self._add_rule(handler='does.not.exist.handler', ordinal=1)
        await self._add_rule(ordinal=2)
        body = {'repo': {'id': self.ext_id}}
        with self.assertLogs(
            'imbi.gateway.notifications', level='ERROR'
        ) as cm:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual(1, len(ACTION_CALLS))
        self.assertTrue(
            any('skipping invalid rule' in line for line in cm.output)
        )

    async def test_invalid_handler_config_logs_and_skips(self) -> None:
        await self._add_rule(handler_config='not valid json')
        body = {'repo': {'id': self.ext_id}}
        with self.assertLogs(
            'imbi.gateway.notifications', level='ERROR'
        ) as cm:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(
            any('Invalid handler_config' in line for line in cm.output)
        )

    async def test_plugin_requiring_credentials_skipped_when_missing(
        self,
    ) -> None:
        await self._set_integration_plugin('stub-creds')
        await self._add_rule(handler='stub-creds#do_thing')
        body = {'repo': {'id': self.ext_id}}
        with self.assertLogs(
            'imbi.gateway.notifications', level='WARNING'
        ) as cm:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(
            any(
                'requires credentials' in line and 'stub-creds' in line
                for line in cm.output
            )
        )

    async def test_plugin_actions_failure_logs_and_skips_rule(self) -> None:
        # If a plugin's ``actions()`` raises (third-party code we cannot
        # trust), the dispatcher logs and skips that rule instead of
        # aborting delivery for every sibling rule.
        def _boom(
            cls: type[StubWebhookActions],
        ) -> list[plugin_base.ActionDescriptor]:
            del cls
            raise RuntimeError('boom in actions()')

        await self._add_rule(handler='stub-nocreds#do_thing')
        body = {'repo': {'id': self.ext_id}}
        with (
            unittest.mock.patch.object(
                StubWebhookActions, 'actions', classmethod(_boom)
            ),
            self.assertLogs('imbi.gateway.notifications', level='ERROR') as cm,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        self.assertTrue(
            any(
                'raised while enumerating actions' in line
                and 'stub-nocreds' in line
                for line in cm.output
            )
        )

    async def test_plugin_with_credentials_receives_decrypted_blob(
        self,
    ) -> None:
        with self.override_environment(
            IMBI_AUTH_ENCRYPTION_KEY=fernet.Fernet.generate_key().decode()
        ):
            TokenEncryption.reset_instance()
            try:
                encryptor = TokenEncryption.get_instance()
                encrypted = encryptor.encrypt('s3cret')
                assert encrypted is not None
                await self._set_integration_plugin('stub-creds')
                await self._set_integration_credentials(
                    {'api_token': encrypted}
                )
                await self._add_rule(handler='stub-creds#do_thing')
                body = {'repo': {'id': self.ext_id}}
                response = await self._post(self.webhook_id, body)
                self.assertEqual(202, response.status_code)
                self.assertEqual(1, len(ACTION_CALLS))
                self.assertEqual(
                    {'api_token': 's3cret'}, ACTION_CALLS[0]['credentials']
                )
            finally:
                TokenEncryption.reset_instance()

    async def test_identifier_pointer_not_in_body(self) -> None:
        # Events such as installation_repositories have no repository;
        # that is "no match", not an error.
        with self.assertLogs(
            'imbi.gateway.notifications', level='DEBUG'
        ) as cm:
            response = await self._post(self.webhook_id, {})
        self.assertEqual(204, response.status_code)
        self.assertTrue(
            any(
                line.startswith('DEBUG:')
                and 'project identifier' in line
                and 'not in body' in line
                for line in cm.output
            )
        )
        self.assertFalse(any(line.startswith('ERROR:') for line in cm.output))

    async def test_webhook_in_multiple_orgs_fails(self) -> None:
        extra_org_id = nanoid.generate()
        ts = '2024-01-01T00:00:00+00:00'
        await self.g.execute(
            'CREATE (n:Organization {{id: {id}, slug: {slug},'
            ' name: {name}, created_at: {ts}}}) RETURN n',
            {
                'id': extra_org_id,
                'slug': f'extra-{extra_org_id[:8]}',
                'name': 'Extra Org',
                'ts': ts,
            },
            ['n'],
        )
        await self.g.execute(
            'MATCH (w:Webhook {{id: {wid}}}),'
            ' (o:Organization {{id: {oid}}})'
            ' CREATE (w)-[:BELONGS_TO]->(o) RETURN w',
            {'wid': self.webhook_id, 'oid': extra_org_id},
            ['w'],
        )
        try:
            body = {'repo': {'id': self.ext_id}}
            response = await self._post(self.webhook_id, body)
            self.assertEqual(500, response.status_code)
        finally:
            await self.g.execute(
                'MATCH (n:Organization {{id: {id}}})'
                ' DETACH DELETE n RETURN 1 AS r',
                {'id': extra_org_id},
                ['r'],
            )

    async def test_invalid_json_body_returns_unprocessable_content(
        self,
    ) -> None:
        await self._add_rule(filter_expression='true')
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url='http://test'
        ) as client:
            response = await client.post(
                f'/notifications/{self.webhook_id}',
                content=b'not valid json',
                headers={'content-type': 'application/json'},
            )
        self.assertEqual(422, response.status_code)

    async def _set_implemented_by(
        self,
        *,
        identifier_selector: str | None = '/repo/id',
        user_subject_selector: str | None = None,
        user_type_selector: str | None = None,
        identity_integration_slug: str | None = None,
        event_type_selector: str | None = None,
    ) -> None:
        """Replace the IMPLEMENTED_BY edge with one carrying given props."""
        await self.g.execute(
            'MATCH (w:Webhook {{id: {wid}}})-[i:IMPLEMENTED_BY]->()'
            ' DELETE i RETURN 1 AS r',
            {'wid': self.webhook_id},
            ['r'],
        )
        # Property names come from the model the gateway reads, so a
        # renamed field cannot pass here while the API writes another.
        edge = models.WebhookIntegrationEdge(
            identifier_selector=identifier_selector,
            user_subject_selector=user_subject_selector,
            user_type_selector=user_type_selector,
            identity_integration_slug=identity_integration_slug,
            event_type_selector=event_type_selector,
        ).model_dump()
        await self.g.execute(
            'MATCH (w:Webhook {{id: {wid}}}),'
            ' (intg:Integration {{slug: {islug}}})'
            f' CREATE (w)-[:IMPLEMENTED_BY {cypher._props_template(edge)}]'
            '->(intg) RETURN w',
            {
                'wid': self.webhook_id,
                'islug': self.integration_slug,
                **edge,
            },
            ['w'],
        )

    async def _enable_identity(self) -> None:
        """Point the Integration at a plugin with an identity capability.

        The real ``github`` plugin (loaded by the app) declares an
        identity capability, so the delivery Integration becomes its own
        identity source once the capability is enabled.
        """
        await self._set_integration_plugin('github')
        await self._set_integration_capabilities(
            {
                'webhook-actions': {'enabled': True},
                'identity': {'enabled': True},
            }
        )

    async def test_user_subject_selector_resolves_user(self) -> None:
        await self._add_rule(filter_expression='true')
        await self._enable_identity()
        await self._set_implemented_by(user_subject_selector='/sender/id')
        body = {'repo': {'id': self.ext_id}, 'sender': {'id': 12345}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(return_value='alice@example.com'),
            ) as mock_lookup,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        mock_lookup.assert_awaited_once_with(
            self.integration_slug, '12345', org_id=self.org_id
        )
        self.assertEqual(1, len(ACTION_CALLS))
        ctx = typing.cast('plugin_base.PluginContext', ACTION_CALLS[0]['ctx'])
        self.assertEqual('alice@example.com', ctx.actor_user_id)

    async def test_attributed_to_filter_matches_known_reviewer(self) -> None:
        # GitHub sends author_association NONE for a private org member
        # on review events. The documented sender check (#1465) is
        # attributed_to, so a rule on it must run for a linked user and
        # skip a sender that Imbi does not know.
        await self._add_rule(filter_expression="attributed_to != ''")
        await self._enable_identity()
        await self._set_implemented_by(user_subject_selector='/sender/id')
        body = {
            'repo': {'id': self.ext_id},
            'sender': {'id': 12345},
            'review': {'author_association': 'NONE'},
        }
        with self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN):
            for user_id, status, calls in (
                ('alice@example.com', 202, 1),
                (None, 204, 0),
            ):
                ACTION_CALLS.clear()
                with (
                    self.subTest(user_id=user_id),
                    unittest.mock.patch.object(
                        actions.ImbiClient,
                        'find_user_by_identity',
                        new=unittest.mock.AsyncMock(return_value=user_id),
                    ),
                ):
                    response = await self._post(self.webhook_id, body)
                    self.assertEqual(status, response.status_code)
                    self.assertEqual(calls, len(ACTION_CALLS))

    async def test_identity_edge_pin_overrides_integration(self) -> None:
        # An explicit identity slug on the IMPLEMENTED_BY edge is trusted
        # as-is, overriding the delivery Integration's own identity.
        await self._enable_identity()
        await self._add_rule(filter_expression='true')
        await self._set_implemented_by(
            user_subject_selector='/sender/id',
            identity_integration_slug='pinned-identity',
        )
        body = {'repo': {'id': self.ext_id}, 'sender': {'id': 12345}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(return_value='alice@example.com'),
            ) as mock_lookup,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        mock_lookup.assert_awaited_once_with(
            'pinned-identity', '12345', org_id=self.org_id
        )

    async def test_no_identifier_selector_fails_delivery(self) -> None:
        # An edge with no identifier_selector has no project to match.
        # The delivery fails, so the sender shows it, and no action runs.
        await self._add_rule(filter_expression='true')
        await self._set_implemented_by(identifier_selector=None)
        body = {'repo': {'id': self.ext_id}}
        with self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(500, response.status_code)
        self.assertEqual([], ACTION_CALLS)

    async def test_user_subject_selector_misses_returns_none(self) -> None:
        await self._add_rule(filter_expression='true')
        await self._enable_identity()
        await self._set_implemented_by(user_subject_selector='/sender/id')
        body = {'repo': {'id': self.ext_id}, 'sender': {'id': 99999}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(return_value=None),
            ),
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        ctx = typing.cast('plugin_base.PluginContext', ACTION_CALLS[0]['ctx'])
        self.assertIsNone(ctx.actor_user_id)

    async def test_user_subject_selector_unresolvable_pointer(self) -> None:
        await self._add_rule(filter_expression='true')
        await self._enable_identity()
        await self._set_implemented_by(user_subject_selector='/missing/path')
        body = {'repo': {'id': self.ext_id}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(),
            ) as mock_lookup,
            self.assertLogs('imbi.gateway.notifications', level='WARNING'),
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        mock_lookup.assert_not_awaited()
        ctx = typing.cast('plugin_base.PluginContext', ACTION_CALLS[0]['ctx'])
        self.assertIsNone(ctx.actor_user_id)

    async def test_user_subject_selector_resolves_to_empty_string(
        self,
    ) -> None:
        await self._add_rule(filter_expression='true')
        await self._enable_identity()
        await self._set_implemented_by(user_subject_selector='/sender/id')
        body = {'repo': {'id': self.ext_id}, 'sender': {'id': ''}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(),
            ) as mock_lookup,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        mock_lookup.assert_not_awaited()
        ctx = typing.cast('plugin_base.PluginContext', ACTION_CALLS[0]['ctx'])
        self.assertIsNone(ctx.actor_user_id)

    async def test_bot_sender_skips_identity_lookup(self) -> None:
        # A Bot actor (per user_type_selector) is never an Imbi user, so
        # the /users/by-identity lookup is skipped entirely.
        await self._add_rule(filter_expression='true')
        await self._enable_identity()
        await self._set_implemented_by(
            user_subject_selector='/sender/id',
            user_type_selector='/sender/type',
        )
        body = {
            'repo': {'id': self.ext_id},
            'sender': {'id': 12345, 'type': 'Bot'},
        }
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(),
            ) as mock_lookup,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        mock_lookup.assert_not_awaited()
        ctx = typing.cast('plugin_base.PluginContext', ACTION_CALLS[0]['ctx'])
        self.assertIsNone(ctx.actor_user_id)

    async def test_non_bot_sender_resolves_with_type_selector(self) -> None:
        # A non-bot type (e.g. "User") does not suppress the lookup; the
        # subject still resolves to an Imbi user.
        await self._add_rule(filter_expression='true')
        await self._enable_identity()
        await self._set_implemented_by(
            user_subject_selector='/sender/id',
            user_type_selector='/sender/type',
        )
        body = {
            'repo': {'id': self.ext_id},
            'sender': {'id': 12345, 'type': 'User'},
        }
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(return_value='alice@example.com'),
            ) as mock_lookup,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        mock_lookup.assert_awaited_once_with(
            self.integration_slug, '12345', org_id=self.org_id
        )
        ctx = typing.cast('plugin_base.PluginContext', ACTION_CALLS[0]['ctx'])
        self.assertEqual('alice@example.com', ctx.actor_user_id)

    async def test_unresolvable_type_selector_falls_through(self) -> None:
        # A user_type_selector that does not resolve is treated as
        # "not a bot", so attribution proceeds via the subject.
        await self._add_rule(filter_expression='true')
        await self._enable_identity()
        await self._set_implemented_by(
            user_subject_selector='/sender/id',
            user_type_selector='/sender/type',
        )
        body = {'repo': {'id': self.ext_id}, 'sender': {'id': 12345}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(return_value='alice@example.com'),
            ) as mock_lookup,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        mock_lookup.assert_awaited_once_with(
            self.integration_slug, '12345', org_id=self.org_id
        )

    async def test_no_identity_candidate_when_capability_disabled(
        self,
    ) -> None:
        # The Integration's plugin has an identity capability but it is
        # not enabled, so no ``/users/by-identity`` lookup is attempted.
        await self._add_rule(filter_expression='true')
        await self._set_integration_plugin('github')
        await self._set_implemented_by(user_subject_selector='/sender/id')
        body = {'repo': {'id': self.ext_id}, 'sender': {'id': 12345}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(),
            ) as mock_lookup,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        mock_lookup.assert_not_awaited()
        ctx = typing.cast('plugin_base.PluginContext', ACTION_CALLS[0]['ctx'])
        self.assertIsNone(ctx.actor_user_id)

    async def test_no_identity_candidate_when_plugin_lacks_capability(
        self,
    ) -> None:
        # The Integration's plugin (stub-nocreds) declares no identity
        # capability, so even a user_subject_selector yields no lookup.
        await self._add_rule(filter_expression='true')
        await self._set_integration_capabilities(
            {
                'webhook-actions': {'enabled': True},
                'identity': {'enabled': True},
            }
        )
        await self._set_implemented_by(user_subject_selector='/sender/id')
        body = {'repo': {'id': self.ext_id}, 'sender': {'id': 12345}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(),
            ) as mock_lookup,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        mock_lookup.assert_not_awaited()

    async def test_no_identity_candidate_when_plugin_not_loaded(self) -> None:
        # The Integration names a plugin that is not in the registry, so
        # identity resolution is skipped (logged at debug).
        await self._add_rule(filter_expression='true')
        await self._set_integration_plugin('ghost-plugin')
        await self._set_integration_capabilities(
            {
                'webhook-actions': {'enabled': True},
                'identity': {'enabled': True},
            }
        )
        await self._set_implemented_by(user_subject_selector='/sender/id')
        body = {'repo': {'id': self.ext_id}, 'sender': {'id': 12345}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(),
            ) as mock_lookup,
            self.assertLogs('imbi.gateway.notifications', level='DEBUG'),
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        mock_lookup.assert_not_awaited()

    async def test_identity_lookup_transport_error_is_unattributed(
        self,
    ) -> None:
        await self._add_rule(filter_expression='true')
        await self._enable_identity()
        await self._set_implemented_by(user_subject_selector='/sender/id')
        body = {'repo': {'id': self.ext_id}, 'sender': {'id': 12345}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(
                    side_effect=httpx.ConnectError('refused')
                ),
            ),
            self.assertLogs(
                'imbi.gateway.notifications', level='WARNING'
            ) as cm,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual(1, len(ACTION_CALLS))
        ctx = typing.cast('plugin_base.PluginContext', ACTION_CALLS[0]['ctx'])
        self.assertIsNone(ctx.actor_user_id)
        self.assertTrue(
            any(
                line.startswith('WARNING:') and 'Imbi API' in line
                for line in cm.output
            )
        )

    async def test_handler_transport_error_logs_warning(self) -> None:
        await self._add_rule(handler='stub-nocreds#unreachable')
        body = {'repo': {'id': self.ext_id}}
        with self.assertLogs(
            'imbi.gateway.notifications', level='WARNING'
        ) as cm:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        failures = [
            line for line in cm.output if 'Failure executing rule' in line
        ]
        self.assertEqual(1, len(failures))
        self.assertTrue(failures[0].startswith('WARNING:'))
        self.assertIn('ReadTimeout', failures[0])

    async def test_handler_exception_is_caught(self) -> None:
        await self._add_rule(handler='stub-nocreds#boom')
        body = {'repo': {'id': self.ext_id}}
        with self.assertLogs(
            'imbi.gateway.notifications', level='ERROR'
        ) as cm:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertTrue(
            any('Failure executing rule' in line for line in cm.output)
        )

    async def test_event_recorded_for_each_matching_project(self) -> None:
        await self._add_rule(filter_expression='true')
        await self._set_implemented_by(event_type_selector='x-github-event')
        second_proj_id = await self._create_extra_project()
        body = {'repo': {'id': self.ext_id}, 'action': 'opened'}
        with unittest.mock.patch.object(
            iggy, 'publish', new=unittest.mock.AsyncMock()
        ) as mock_publish:
            response = await self._post(
                self.webhook_id,
                body,
                headers={'X-GitHub-Event': 'deployment_status'},
            )
        self.assertEqual(202, response.status_code)
        # phase 1 (version=0) plus phase 2 (version=1).
        self.assertEqual(2, mock_publish.await_count)
        phase1_call, phase2_call = mock_publish.await_args_list
        phase1_stream, phase1_topic, phase1_events = phase1_call.args
        phase2_stream, phase2_topic, phase2_events = phase2_call.args
        self.assertEqual('events', phase1_stream)
        self.assertEqual('gateway', phase1_topic)
        self.assertEqual('events', phase2_stream)
        self.assertEqual('gateway', phase2_topic)
        expected_headers = {
            'producer': 'gateway',
            'webhook': self.webhook_id,
            'integration': self.integration_slug,
        }
        self.assertEqual(expected_headers, phase1_call.kwargs['headers'])
        self.assertEqual(expected_headers, phase2_call.kwargs['headers'])
        self.assertEqual(2, len(phase1_events))
        self.assertEqual(2, len(phase2_events))
        self.assertEqual(
            {self.proj_id, second_proj_id},
            {ev.project_id for ev in phase1_events},
        )
        for ev in phase1_events:
            self.assertEqual(0, ev.version)
            self.assertEqual([], ev.metadata['handlers'])
            # Top-level ``type`` is the event category — every gateway
            # row is a webhook delivery. The resolved per-source
            # event-type label lives in ``metadata.event_type``.
            self.assertEqual('webhook', ev.type)
            self.assertEqual(self.integration_slug, ev.integration)
            self.assertEqual('deployment_status', ev.metadata['event_type'])
            self.assertEqual(body, ev.payload)
            self.assertEqual(self.webhook_id, ev.metadata['webhook_id'])
            self.assertEqual(
                'deployment_status',
                ev.metadata['headers'].get('x-github-event'),
            )
        # phase 2 reuses the phase-1 ids per project and carries the
        # handler outcomes.
        phase1_by_pid = {ev.project_id: ev for ev in phase1_events}
        for ev in phase2_events:
            self.assertEqual(1, ev.version)
            self.assertEqual(phase1_by_pid[ev.project_id].id, ev.id)
            self.assertEqual(
                phase1_by_pid[ev.project_id].recorded_at, ev.recorded_at
            )
            handlers = ev.metadata['handlers']
            self.assertEqual(1, len(handlers))
            self.assertEqual('stub-nocreds#do_thing', handlers[0]['handler'])
            self.assertEqual('succeeded', handlers[0]['status'])
            self.assertIn('duration_ms', handlers[0])

    async def test_phase2_records_failed_handler_outcome(self) -> None:
        await self._add_rule(handler='stub-nocreds#boom')
        body = {'repo': {'id': self.ext_id}}
        with unittest.mock.patch.object(
            iggy, 'publish', new=unittest.mock.AsyncMock()
        ) as mock_publish:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual(2, mock_publish.await_count)
        *_, phase2_events = mock_publish.await_args_list[1].args
        handlers = phase2_events[0].metadata['handlers']
        self.assertEqual(1, len(handlers))
        self.assertEqual('stub-nocreds#boom', handlers[0]['handler'])
        self.assertEqual('failed', handlers[0]['status'])
        self.assertIn('RuntimeError', handlers[0]['error'])
        self.assertIn('test error', handlers[0]['error'])
        self.assertIn('duration_ms', handlers[0])

    async def test_phase2_records_skipped_when_handler_unresolvable(
        self,
    ) -> None:
        await self._add_rule(handler='stub-nocreds#nonexistent_action')
        body = {'repo': {'id': self.ext_id}}
        with unittest.mock.patch.object(
            iggy, 'publish', new=unittest.mock.AsyncMock()
        ) as mock_publish:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual(2, mock_publish.await_count)
        *_, phase2_events = mock_publish.await_args_list[1].args
        handlers = phase2_events[0].metadata['handlers']
        self.assertEqual(1, len(handlers))
        self.assertEqual('skipped', handlers[0]['status'])
        self.assertNotIn('duration_ms', handlers[0])

    async def test_phase2_not_recorded_when_filter_does_not_match(
        self,
    ) -> None:
        # filter='false' returns from process_notification before any
        # handler runs, so phase-2 disposition recording must be
        # skipped to avoid noisy empty publishes.
        await self._add_rule(filter_expression='false')
        body = {'repo': {'id': self.ext_id}}
        with unittest.mock.patch.object(
            iggy, 'publish', new=unittest.mock.AsyncMock()
        ) as mock_publish:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(204, response.status_code)
        mock_publish.assert_awaited_once()
        *_, events_arg = mock_publish.await_args_list[0].args
        self.assertEqual(0, events_arg[0].version)

    async def test_phase2_publish_failure_logs_and_does_not_500(self) -> None:
        await self._add_rule(filter_expression='true')
        body = {'repo': {'id': self.ext_id}}
        phase2_call = 2
        call_count = 0

        async def publish_side_effect(*_args: object, **_kw: object) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == phase2_call:
                raise RuntimeError('phase-2 boom')

        with (
            unittest.mock.patch.object(
                iggy,
                'publish',
                new=unittest.mock.AsyncMock(side_effect=publish_side_effect),
            ),
            self.assertLogs('imbi.gateway.notifications', level='ERROR') as cm,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual(1, len(ACTION_CALLS))
        self.assertEqual(2, call_count)
        self.assertTrue(
            any(
                'Failed to publish webhook event dispositions to Iggy' in line
                for line in cm.output
            )
        )

    async def test_event_recorded_when_filter_does_not_match(self) -> None:
        await self._add_rule(filter_expression='false')
        body = {'repo': {'id': self.ext_id}}
        with unittest.mock.patch.object(
            iggy, 'publish', new=unittest.mock.AsyncMock()
        ) as mock_publish:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(204, response.status_code)
        self.assertEqual([], ACTION_CALLS)
        mock_publish.assert_awaited_once()
        assert mock_publish.await_args is not None
        stream_arg, topic_arg, events_arg = mock_publish.await_args.args
        self.assertEqual('events', stream_arg)
        self.assertEqual('gateway', topic_arg)
        self.assertEqual(1, len(events_arg))
        self.assertEqual(self.proj_id, events_arg[0].project_id)

    async def test_no_event_when_no_project_matches(self) -> None:
        await self._add_rule(filter_expression='true')
        body = {'repo': {'id': 'no-such-external-id'}}
        with unittest.mock.patch.object(
            iggy, 'publish', new=unittest.mock.AsyncMock()
        ) as mock_publish:
            response = await self._post(self.webhook_id, body)
        self.assertEqual(204, response.status_code)
        mock_publish.assert_not_awaited()

    async def test_access_log_context_includes_user_id_and_event(self) -> None:
        await self._add_rule(filter_expression='true')
        await self._enable_identity()
        await self._set_implemented_by(
            user_subject_selector='/sender/id',
            event_type_selector='x-github-event',
        )
        body = {'repo': {'id': self.ext_id}, 'sender': {'id': 12345}}
        with (
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(return_value='alice@example.com'),
            ),
            unittest.mock.patch.object(
                iggy, 'publish', new=unittest.mock.AsyncMock()
            ),
            self.assertLogs('imbi.common.access', level='INFO') as cm,
        ):
            response = await self._post(
                self.webhook_id,
                body,
                headers={'X-GitHub-Event': 'pull_request'},
            )
        self.assertEqual(202, response.status_code)
        access_line = cm.records[0].getMessage()
        self.assertIn('user_id:alice@example.com', access_line)
        self.assertIn('event:pull_request', access_line)

    async def test_access_log_context_omitted_when_no_user_or_event(
        self,
    ) -> None:
        await self._add_rule(filter_expression='true')
        body = {'repo': {'id': self.ext_id}}
        with (
            unittest.mock.patch.object(
                iggy, 'publish', new=unittest.mock.AsyncMock()
            ),
            self.assertLogs('imbi.common.access', level='INFO') as cm,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        access_line = cm.records[0].getMessage()
        self.assertNotIn('user_id:', access_line)
        self.assertNotIn('event:', access_line)
        self.assertNotIn('(', access_line)

    async def test_access_log_context_includes_only_event_when_no_user(
        self,
    ) -> None:
        await self._add_rule(filter_expression='true')
        await self._set_implemented_by(event_type_selector='x-github-event')
        body = {'repo': {'id': self.ext_id}}
        with (
            unittest.mock.patch.object(
                iggy, 'publish', new=unittest.mock.AsyncMock()
            ),
            self.assertLogs('imbi.common.access', level='INFO') as cm,
        ):
            response = await self._post(
                self.webhook_id, body, headers={'X-GitHub-Event': 'ping'}
            )
        self.assertEqual(202, response.status_code)
        access_line = cm.records[0].getMessage()
        self.assertNotIn('user_id:', access_line)
        self.assertIn('event:ping', access_line)

    async def test_event_publish_failure_does_not_block_handlers(self) -> None:
        await self._add_rule(filter_expression='true')
        body = {'repo': {'id': self.ext_id}}
        with (
            unittest.mock.patch.object(
                iggy,
                'publish',
                new=unittest.mock.AsyncMock(side_effect=RuntimeError('boom')),
            ),
            self.assertLogs('imbi.gateway.notifications', level='ERROR') as cm,
        ):
            response = await self._post(self.webhook_id, body)
        self.assertEqual(202, response.status_code)
        self.assertEqual(1, len(ACTION_CALLS))
        self.assertTrue(
            any(
                'Failed to publish webhook events to Iggy' in line
                for line in cm.output
            )
        )


class WebhookRuleUnitTests(helpers.TestCase):
    _VALID_RULE: typing.ClassVar[dict[str, object]] = {
        'handler': 'stub-nocreds#do_thing',
        'ordinal': 1,
        'handler_config': '{}',
        'filter_expression': 'true',
    }

    def test_valid_handler_exposes_slug_and_action(self) -> None:
        rule = notifications.WebhookRule.model_validate(self._VALID_RULE)
        self.assertEqual('stub-nocreds', rule.plugin_slug)
        self.assertEqual('do_thing', rule.action_name)

    def test_handler_without_separator_rejected(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            notifications.WebhookRule.model_validate(
                {**self._VALID_RULE, 'handler': 'no-separator'}
            )

    def test_handler_with_empty_slug_rejected(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            notifications.WebhookRule.model_validate(
                {**self._VALID_RULE, 'handler': '#do_thing'}
            )

    def test_handler_with_empty_action_rejected(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            notifications.WebhookRule.model_validate(
                {**self._VALID_RULE, 'handler': 'stub-nocreds#'}
            )

    def test_handler_dotted_path_rejected(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            notifications.WebhookRule.model_validate(
                {
                    **self._VALID_RULE,
                    'handler': 'imbi.gateway.actions:update_project',
                }
            )

    def test_evaluate_condition_cel_error_returns_none(self) -> None:
        rule = notifications.WebhookRule.model_validate(self._VALID_RULE)
        with unittest.mock.patch.object(
            celpy, 'json_to_cel', side_effect=celpy.CELEvalError('test')
        ):
            self.assertIsNone(rule.evaluate_condition({}))

    def test_evaluate_condition_unexpected_exception_returns_none(
        self,
    ) -> None:
        rule = notifications.WebhookRule.model_validate(self._VALID_RULE)
        with unittest.mock.patch.object(
            celpy, 'json_to_cel', side_effect=TypeError('unexpected')
        ):
            self.assertIsNone(rule.evaluate_condition({}))


_set_access_log_context = (
    notifications._set_access_log_context  # pyright: ignore[reportPrivateUsage]
)


class SetAccessLogContextUnitTests(helpers.TestCase):
    """Unit tests for the `_set_access_log_context` helper."""

    def _make_request(
        self, initial: dict[str, str] | None = None
    ) -> fastapi.Request:
        scope: dict[str, typing.Any] = {'type': 'http', 'state': {}}
        if initial is not None:
            scope['state']['imbi_common_access_log'] = initial
        return fastapi.Request(scope)

    def test_sets_both_values_when_state_is_empty(self) -> None:
        request = self._make_request()
        _set_access_log_context(request, user_id='alice', event='ping')
        self.assertEqual(
            {'user_id': 'alice', 'event': 'ping'},
            request.state.imbi_common_access_log,
        )

    def test_merges_with_existing_context(self) -> None:
        request = self._make_request({'request_id': 'r-1'})
        _set_access_log_context(request, user_id='alice', event='ping')
        self.assertEqual(
            {'request_id': 'r-1', 'user_id': 'alice', 'event': 'ping'},
            request.state.imbi_common_access_log,
        )

    def test_existing_key_is_overwritten(self) -> None:
        request = self._make_request({'event': 'stale'})
        _set_access_log_context(request, user_id=None, event='fresh')
        self.assertEqual(
            {'event': 'fresh'}, request.state.imbi_common_access_log
        )

    def test_no_updates_leaves_state_untouched(self) -> None:
        request = self._make_request({'request_id': 'r-1'})
        _set_access_log_context(request, user_id=None, event='')
        self.assertEqual(
            {'request_id': 'r-1'}, request.state.imbi_common_access_log
        )

    def test_skips_empty_user_and_event(self) -> None:
        request = self._make_request()
        _set_access_log_context(request, user_id=None, event='')
        self.assertFalse(hasattr(request.state, 'imbi_common_access_log'))


_resolve_event_type = (
    notifications._resolve_event_type  # pyright: ignore[reportPrivateUsage]
)


class ResolveEventTypeUnitTests(helpers.TestCase):
    """Unit tests for the `_resolve_event_type` pure function."""

    def test_none_selector_returns_empty(self) -> None:
        self.assertEqual('', _resolve_event_type(None, {}, {}))

    def test_empty_selector_returns_empty(self) -> None:
        self.assertEqual('', _resolve_event_type('', {}, {}))

    def test_json_pointer_resolves(self) -> None:
        self.assertEqual(
            'opened', _resolve_event_type('/action', {'action': 'opened'}, {})
        )

    def test_json_pointer_miss_logs_and_returns_empty(self) -> None:
        with self.assertLogs(
            'imbi.gateway.notifications', level='WARNING'
        ) as cm:
            result = _resolve_event_type('/missing', {'action': 'opened'}, {})
        self.assertEqual('', result)
        self.assertTrue(any('failed to resolve' in line for line in cm.output))

    def test_json_pointer_resolves_to_none_returns_empty(self) -> None:
        self.assertEqual(
            '', _resolve_event_type('/action', {'action': None}, {})
        )

    def test_json_pointer_stringifies_non_string(self) -> None:
        self.assertEqual('42', _resolve_event_type('/n', {'n': 42}, {}))

    def test_header_present_uses_value(self) -> None:
        self.assertEqual(
            'deployment_status',
            _resolve_event_type(
                'x-github-event', {}, {'x-github-event': 'deployment_status'}
            ),
        )

    def test_header_absent_returns_literal_selector(self) -> None:
        self.assertEqual(
            'SonarQube Notification',
            _resolve_event_type('SonarQube Notification', {}, {}),
        )

    def test_header_empty_string_treated_as_absent(self) -> None:
        self.assertEqual(
            'x-github-event',
            _resolve_event_type('x-github-event', {}, {'x-github-event': ''}),
        )


_safe_headers = (
    notifications._safe_headers  # pyright: ignore[reportPrivateUsage]
)


class SafeHeadersUnitTests(helpers.TestCase):
    """Unit tests for the `_safe_headers` redaction helper."""

    def test_non_sensitive_headers_pass_through(self) -> None:
        self.assertEqual(
            {
                'content-type': 'application/json',
                'x-github-event': 'pull_request',
            },
            _safe_headers(
                {
                    'content-type': 'application/json',
                    'x-github-event': 'pull_request',
                }
            ),
        )

    def test_plugin_signature_header_is_redacted(self) -> None:
        self.assertEqual(
            {'X-Acme-Signature': '[redacted]', 'x-other': 'v'},
            _safe_headers(
                {'X-Acme-Signature': 'v1=abcd', 'x-other': 'v'},
                'x-acme-signature',
            ),
        )

    def test_authorization_is_redacted(self) -> None:
        self.assertEqual(
            {'authorization': '[redacted]'},
            _safe_headers({'authorization': 'Bearer s3cret'}),
        )

    def test_signature_headers_are_redacted(self) -> None:
        result = _safe_headers(
            {
                'X-Hub-Signature-256': 'sha256=deadbeef',
                'X-PagerDuty-Signature': 'v1=abcd',
                'X-Sonar-Webhook-HMAC-SHA256': 'feedface',
            }
        )
        self.assertEqual(
            {
                'X-Hub-Signature-256': '[redacted]',
                'X-PagerDuty-Signature': '[redacted]',
                'X-Sonar-Webhook-HMAC-SHA256': '[redacted]',
            },
            result,
        )

    def test_redaction_is_case_insensitive(self) -> None:
        self.assertEqual(
            {'AUTHORIZATION': '[redacted]', 'Cookie': '[redacted]'},
            _safe_headers(
                {'AUTHORIZATION': 'Bearer s3cret', 'Cookie': 'sid=xyz'}
            ),
        )


_json_dict = notifications._json_dict  # pyright: ignore[reportPrivateUsage]


class JsonDictUnitTests(helpers.TestCase):
    """Unit tests for the `_json_dict` AGE map decoder."""

    def test_dict_passes_through(self) -> None:
        self.assertEqual({'a': 1}, _json_dict({'a': 1}))

    def test_json_string_parsed(self) -> None:
        self.assertEqual({'a': 1}, _json_dict('{"a": 1}'))

    def test_malformed_json_returns_empty(self) -> None:
        self.assertEqual({}, _json_dict('{not json'))

    def test_non_object_json_returns_empty(self) -> None:
        self.assertEqual({}, _json_dict('[1, 2]'))

    def test_none_returns_empty(self) -> None:
        self.assertEqual({}, _json_dict(None))

    def test_empty_string_returns_empty(self) -> None:
        self.assertEqual({}, _json_dict(''))


_sanitize_utf8 = (
    notifications._sanitize_utf8  # pyright: ignore[reportPrivateUsage]
)
_extract_json_body = (
    notifications._extract_json_body  # pyright: ignore[reportPrivateUsage]
)


class _FakeBodyRequest:
    """Minimal stand-in exposing the ``body()`` coroutine."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    async def body(self) -> bytes:
        return self._raw


class Utf8SanitizationTests(helpers.TestCase):
    def test_replaces_lone_surrogate_in_string(self) -> None:
        cleaned = typing.cast('str', _sanitize_utf8('hi \ud83d there'))
        cleaned.encode('utf-8')  # must not raise
        self.assertNotIn('\ud83d', cleaned)

    def test_recurses_dicts_lists_and_keys(self) -> None:
        payload = {
            'msg': 'a\ud800b',
            'nested': [{'k\ud801': 'v\ud802'}],
            'count': 3,
            'flag': True,
            'none': None,
        }
        cleaned = typing.cast('dict[str, typing.Any]', _sanitize_utf8(payload))
        json.dumps(cleaned).encode('utf-8')  # whole tree now encodable
        self.assertEqual(3, cleaned['count'])
        self.assertIs(True, cleaned['flag'])
        self.assertIsNone(cleaned['none'])
        inner_key = next(iter(cleaned['nested'][0]))
        inner_key.encode('utf-8')
        self.assertNotIn('\ud801', inner_key)

    def test_scalars_pass_through(self) -> None:
        self.assertEqual(42, _sanitize_utf8(42))
        self.assertIsNone(_sanitize_utf8(None))

    async def test_extract_body_accepts_non_utf8_bytes(self) -> None:
        # cp1252 smart quote 0x92 is invalid UTF-8; lenient decode keeps
        # the request from 422ing and the value is stored as clean UTF-8.
        raw = (
            json.dumps({'msg': 'X'})
            .encode('utf-8')
            .replace(b'X', b'hi\x92there')
        )
        request = typing.cast('fastapi.Request', _FakeBodyRequest(raw))
        body = await _extract_json_body(request)
        json.dumps(body).encode('utf-8')  # encodable
        self.assertIsInstance(body, dict)

    async def test_extract_body_invalid_json_still_422(self) -> None:
        request = typing.cast('fastapi.Request', _FakeBodyRequest(b'not json'))
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await _extract_json_body(request)
        self.assertEqual(422, ctx.exception.status_code)


_make_user_resolver = (
    notifications._make_user_resolver  # pyright: ignore[reportPrivateUsage]
)


class MakeUserResolverUnitTests(helpers.TestCase):
    """Coverage for the ``PluginContext.resolve_user_by_identity`` factory.

    The factory builds the coroutine an action (e.g. commit-sync author
    attribution) uses to map an identity subject to an Imbi user email,
    reusing the same multi-match handling as the gateway's own
    delivery-actor resolution.
    """

    def test_no_identity_slugs_returns_none(self) -> None:
        self.assertIsNone(_make_user_resolver([], 'o1'))

    async def test_resolves_subject_to_email(self) -> None:
        with (
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(return_value='alice@example.com'),
            ) as mock_lookup,
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
        ):
            resolver = _make_user_resolver(['github-com'], 'o1')
            if resolver is None:
                self.fail('expected a resolver, got None')
            self.assertEqual('alice@example.com', await resolver('42'))
        mock_lookup.assert_awaited_once_with('github-com', '42', org_id='o1')

    async def test_unmatched_subject_returns_none(self) -> None:
        with (
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(return_value=None),
            ),
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
        ):
            resolver = _make_user_resolver(['github-com'], 'o1')
            if resolver is None:
                self.fail('expected a resolver, got None')
            self.assertIsNone(await resolver('99'))

    async def test_multiple_distinct_matches_logs_and_returns_none(
        self,
    ) -> None:
        with (
            unittest.mock.patch.object(
                actions.ImbiClient,
                'find_user_by_identity',
                new=unittest.mock.AsyncMock(
                    side_effect=['a@example.com', 'b@example.com']
                ),
            ),
            self.override_environment(IMBI_GATEWAY_API_TOKEN=_TOKEN),
        ):
            resolver = _make_user_resolver(['github-com', 'ghec'], 'o1')
            if resolver is None:
                self.fail('expected a resolver, got None')
            with self.assertLogs(notifications.LOGGER, level='ERROR'):
                self.assertIsNone(await resolver('1'))

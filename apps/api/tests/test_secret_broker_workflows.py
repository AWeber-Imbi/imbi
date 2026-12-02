"""Tests for the secrets of workflow HTTP request steps: Secret Grants
that name workflows, and ``http_header`` delivery."""

import typing
import unittest
import uuid

from apps.api.tests import secret_support
from apps.api.tests.secret_support import MATERIAL
from imbi.api.secret_broker import broker, providers, store

HOST = 'api.github.com'
REFERENCE = 'secret://production/github/token'


class WorkflowSecretTestCase(secret_support.SecretCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.workflow = str(uuid.uuid4())
        self.run_id = uuid.uuid4()
        self.http_binding = await self.add_binding(
            reference='secret://production/github/http',
            allowed_delivery_modes=['http_header'],
            allowed_delivery_targets=[HOST],
        )
        self.workflow_grant = await self.add_workflow_grant(
            [self.http_binding['id']]
        )

    async def add_workflow_grant(
        self, binding_ids: list[uuid.UUID], **values: typing.Any
    ) -> store.Row:
        return await self.add_grant(
            binding_ids,
            **{
                'agent_ids': [],
                'workflow_ids': [self.workflow],
                'purposes': ['github_read'],
                'delivery_modes': ['http_header'],
            }
            | values,
        )

    def workflow_context(
        self, **changes: typing.Any
    ) -> broker.WorkflowContext:
        values: dict[str, typing.Any] = {
            'organization_id': self.org,
            'workflow_id': self.workflow,
            'run_id': self.run_id,
            'node_key': 'fetch_pr',
            'project_ids': (self.project,),
        } | changes
        return broker.WorkflowContext(**values)

    async def resolve(
        self,
        context: broker.WorkflowContext | None = None,
        *,
        reference: str = 'secret://production/github/http',
        purpose: str = 'github_read',
        host: str = HOST,
    ) -> bytes:
        async with self.broker.workflow_secret(
            context or self.workflow_context(), reference, purpose, host, 60
        ) as material:
            return material.value

    async def denied(
        self, code: str, reason: str, **kwargs: typing.Any
    ) -> None:
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.resolve(**kwargs)
        self.assertEqual(
            (ctx.exception.code, ctx.exception.reason), (code, reason)
        )
        event = (await self.audit_events())[-1]
        self.assertEqual(
            (event.type, event.result),
            ('secret_resolution_denied', 'denied'),
        )
        context = kwargs.get('context') or self.workflow_context()
        self.assertEqual(event.workflow_id, context.workflow_id)

    async def test_allowed(self) -> None:
        self.assertEqual(await self.resolve(), MATERIAL.encode())
        event = (await self.audit_events())[-1]
        self.assertEqual(event.type, 'secret_materialized')
        self.assertEqual(
            (
                event.workflow_id,
                event.workflow_run_id,
                event.node_key,
                event.grant_id,
                event.delivery_mode,
                event.task_id,
            ),
            (
                self.workflow,
                str(self.run_id),
                'fetch_pr',
                str(self.workflow_grant['id']),
                'http_header',
                '',
            ),
        )
        self.assertNotIn(MATERIAL, event.model_dump_json())

    async def test_no_grant(self) -> None:
        await self.denied(
            'secret_access_denied',
            'no_grant',
            context=self.workflow_context(workflow_id=str(uuid.uuid4())),
        )
        await self.denied(
            'secret_access_denied', 'no_grant', purpose='github_write'
        )

    async def test_agent_grant_does_not_name_the_workflow(self) -> None:
        await self.store.update(
            'grants',
            self.org,
            self.workflow_grant['id'],
            {'agent_ids': [self.workflow], 'workflow_ids': []},
        )
        await self.denied('secret_access_denied', 'no_grant')

    async def test_workflow_grant_does_not_name_an_agent(self) -> None:
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.store.evaluate(
                self.org,
                self.workflow,
                (self.project,),
                broker.parse_reference('secret://production/github/http'),
                'github_read',
                'http_header',
                60,
                HOST,
            )
        self.assertEqual(ctx.exception.reason, 'no_grant')

    async def test_two_grants_are_ambiguous(self) -> None:
        await self.add_workflow_grant([self.http_binding['id']])
        await self.denied('secret_access_denied', 'ambiguous_grants')

    async def test_grant_projects_cap_the_step(self) -> None:
        await self.denied(
            'secret_access_denied',
            'no_grant',
            context=self.workflow_context(project_ids=('other',)),
        )
        await self.denied(
            'secret_access_denied',
            'no_grant',
            context=self.workflow_context(project_ids=()),
        )
        await self.store.update(
            'grants',
            self.org,
            self.workflow_grant['id'],
            {'project_ids': []},
        )
        self.assertEqual(
            await self.resolve(self.workflow_context(project_ids=())),
            MATERIAL.encode(),
        )

    async def test_binding_lists_the_host(self) -> None:
        await self.denied(
            'delivery_mode_not_allowed',
            'target_not_allowed',
            host='evil.example.com',
        )
        await self.store.update(
            'bindings',
            self.org,
            self.http_binding['id'],
            {'allowed_delivery_targets': []},
        )
        await self.denied('delivery_mode_not_allowed', 'target_not_allowed')

    async def test_binding_must_allow_http_header(self) -> None:
        await self.add_workflow_grant([self.binding['id']])
        await self.denied(
            'delivery_mode_not_allowed',
            'delivery_mode_not_allowed',
            reference=REFERENCE,
        )

    async def test_runner_purposes_are_refused(self) -> None:
        await self.denied(
            'delivery_mode_not_allowed',
            'setup_purpose_file_descriptor_only',
            purpose='workspace_checkout',
        )
        await self.denied(
            'secret_access_denied',
            'swarm_purpose_not_allowed',
            purpose='swarm_read',
        )

    async def test_provider_key_binding_is_refused(self) -> None:
        await self.add_binding(
            reference='secret://production/github/key',
            allowed_delivery_modes=['http_header'],
            allowed_delivery_targets=[HOST],
            provider_key_usage={'host': 'x', 'app_id': '1'},
        )
        await self.denied(
            'secret_access_denied',
            'provider_key_binding',
            reference='secret://production/github/key',
        )

    async def test_lease_is_revoked_after_the_request(self) -> None:
        await self.store.update(
            'bindings',
            self.org,
            self.http_binding['id'],
            {'credential_class': 'dynamic'},
        )
        async with self.broker.workflow_secret(
            self.workflow_context(),
            'secret://production/github/http',
            'github_read',
            HOST,
            60,
        ):
            self.assertEqual(len(self.fake.leases), 1)
            self.assertEqual(self.fake.revoked, [])
        self.assertEqual(self.fake.leases, set())
        self.assertEqual(len(self.fake.revoked), 1)
        self.assertEqual(
            (await self.audit_events())[-1].type, 'secret_lease_revoked'
        )

    async def test_task_resolution_cannot_use_http_header(self) -> None:
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.broker.create_resolution(
                self.context(),
                self.request(
                    delivery_mode='http_header', delivery_target=HOST
                ),
            )
        self.assertEqual(ctx.exception.reason, 'workflow_delivery_only')

    async def test_remove_workflow(self) -> None:
        shared = await self.add_grant(
            [self.binding['id']], workflow_ids=[self.workflow]
        )
        await self.store.remove_workflow(self.org, self.workflow, 'admin')
        self.assertIsNone(
            await self.store.get('grants', self.org, self.workflow_grant['id'])
        )
        kept = await self.store.get('grants', self.org, shared['id'])
        assert kept is not None
        self.assertEqual(
            (kept['agent_ids'], kept['workflow_ids']), ([self.agent], [])
        )

    async def test_remove_agent_keeps_a_grant_with_a_workflow(self) -> None:
        shared = await self.add_grant(
            [self.binding['id']], workflow_ids=[self.workflow]
        )
        await self.store.remove_agent(self.org, self.agent, 'admin')
        kept = await self.store.get('grants', self.org, shared['id'])
        assert kept is not None
        self.assertEqual(kept['workflow_ids'], [self.workflow])
        self.assertIsNone(
            await self.store.get('grants', self.org, self.grant['id'])
        )


class HttpHeaderTargetTestCase(unittest.TestCase):
    def test_host_names(self) -> None:
        for host in ('api.github.com', 'ghe.example', 'localhost', '10.0.0.1'):
            with self.subTest(host=host):
                self.assertEqual(
                    broker.check_delivery('http_header', host), host
                )
        for host in (None, '', 'API.github.com', 'a_b.com', '-a.com', 'a..b'):
            with self.subTest(host=host):
                with self.assertRaises(providers.BrokerError):
                    broker.check_delivery('http_header', host)

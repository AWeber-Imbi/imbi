"""Tests for the secrets broker resolution service (ADR 0022, P1).

These run against the live Postgres that ``root:services`` boots, with
the fake provider and captured audit events.
"""

import asyncio
import base64
import datetime
import logging
import pathlib
import pickle
import re
import typing
import unittest
import uuid
from collections import abc
from unittest import mock

import orjson

from apps.api.tests import secret_support
from apps.api.tests.secret_support import MATERIAL
from imbi.api import secret_broker, tickets
from imbi.api.endpoints import secret_broker as secrets_api
from imbi.api.harness import sweeper
from imbi.api.secret_broker import (
    audit,
    broker,
    model_key,
    providers,
    store,
)
from imbi.api.tickets import store as task_store
from imbi.common.auth import encryption


class AuditCategoriesTestCase(unittest.TestCase):
    def test_ui_categories_cover_each_event_type(self) -> None:
        """The Audit tab filter lists each event type once.

        The UI list is a copy of ``audit.EventType``: the generated
        API types do not have the enum.
        """
        source = (
            pathlib.Path(__file__).parents[3]
            / 'ui/src/components/admin/secrets/types.ts'
        ).read_text()
        block = re.search(
            r'AUDIT_CATEGORIES = \{(.*?)\} as const', source, re.DOTALL
        )
        assert block is not None
        found = re.findall(r"'([a-z_]+)'", block.group(1))
        self.assertCountEqual(found, typing.get_args(audit.EventType))


class ReferenceTestCase(unittest.TestCase):
    def test_parse(self) -> None:
        ref = broker.parse_reference('secret://production/github/token')
        self.assertEqual(
            (ref.scope, ref.path, ref.field),
            ('production', 'github/token', None),
        )
        ref = broker.parse_reference('secret://staging/pg/app_1#Pass-word')
        self.assertEqual(ref.field, 'Pass-word')
        self.assertEqual(ref.binding, 'secret://staging/pg/app_1')
        self.assertEqual(str(ref), 'secret://staging/pg/app_1#Pass-word')

    def test_only_canonical_form(self) -> None:
        for value in (
            'secret://Production/github/token',
            'secret://production/github/token/',
            'secret://production//token',
            'secret://production/github/../token',
            'secret://production/git hub',
            'secret://production/github/token?x=1',
            'secret://production/github%2Ftoken',
            'secret://production/github/token\n',
            'secret://production',
            'secret:/production/github',
            'SECRET://production/github',
            'secret://production/github#',
            'secret://production/github#a#b',
            'secret://production/' + 'a' * 600,
            ' secret://production/github',
        ):
            with self.subTest(value=value):
                with self.assertRaises(providers.BrokerError) as ctx:
                    broker.parse_reference(value)
                self.assertEqual(
                    ctx.exception.code, 'invalid_secret_reference'
                )

    def test_binding_reference_has_no_field(self) -> None:
        with self.assertRaises(providers.BrokerError):
            broker.parse_reference('secret://a/b#c', field=False)

    def test_delivery_targets(self) -> None:
        good = [
            ('environment', 'GH_TOKEN', 'GH_TOKEN'),
            ('file', 'token.txt', 'token.txt'),
            ('file_descriptor', '3', '3'),
            ('stdin', None, None),
            ('stdin', '', None),
        ]
        for mode, target, expected in good:
            with self.subTest(mode=mode, target=target):
                self.assertEqual(broker.check_delivery(mode, target), expected)
        bad = [
            ('environment', 'PATH'),
            ('environment', 'LD_PRELOAD'),
            ('environment', 'DYLD_INSERT_LIBRARIES'),
            ('environment', 'HTTPS_PROXY'),
            ('environment', 'NO_PROXY'),
            ('environment', 'GIT_SSH_COMMAND'),
            ('environment', 'GIT_CONFIG_GLOBAL'),
            ('environment', 'PYTHONHOME'),
            ('environment', 'NODE_EXTRA_CA_CERTS'),
            ('environment', 'JAVA_TOOL_OPTIONS'),
            ('environment', 'JDK_JAVA_OPTIONS'),
            ('environment', 'BASH_FUNC_X'),
            ('environment', 'GCONV_PATH'),
            ('environment', 'SSL_CERT_FILE'),
            ('environment', 'REQUESTS_CA_BUNDLE'),
            ('environment', 'CURL_CA_BUNDLE'),
            ('environment', '_LEADING'),
            ('environment', '_JAVA_OPTIONS'),
            ('environment', 'SSH_ASKPASS'),
            ('environment', 'SSH_AUTH_SOCK'),
            ('environment', 'GIT_ASKPASS'),
            ('environment', 'EDITOR'),
            ('environment', 'VISUAL'),
            ('environment', 'PAGER'),
            ('environment', 'PERL5LIB'),
            ('environment', 'RUBYLIB'),
            ('environment', 'PYTHONWARNINGS'),
            ('environment', 'gh_token'),
            ('environment', None),
            ('file', '../token'),
            ('file', '/etc/passwd'),
            ('file', '.hidden'),
            ('file_descriptor', '2'),
            ('file_descriptor', '256'),
            ('file_descriptor', '٣'),
            ('stdin', 'X'),
            ('argument', 'X'),
        ]
        for mode, target in bad:
            with self.subTest(mode=mode, target=target):
                with self.assertRaises(providers.BrokerError) as ctx:
                    broker.check_delivery(mode, target)
                self.assertEqual(
                    ctx.exception.code, 'delivery_mode_not_allowed'
                )

    def test_sensitive_types_have_no_readable_repr(self) -> None:
        material = providers.Material(MATERIAL.encode(), lease_id='lease')
        self.assertNotIn(MATERIAL, repr(material))
        self.assertNotIn(MATERIAL, str(material))
        self.assertNotIn('lease', repr(material))
        with self.assertRaises(TypeError):
            pickle.dumps(material)
        created = broker.Created(
            uuid.uuid4(),
            'imh_secret',
            'active',
            mock.sentinel.at,  # pyright: ignore[reportArgumentType]
            'stdin',
            None,
        )
        self.assertNotIn('imh_secret', repr(created))
        request = broker.MaterializeRequest(
            'imh_secret', 'nonce-x', uuid.uuid4(), 'a', 'p'
        )
        self.assertNotIn('imh_secret', repr(request))
        self.assertNotIn('nonce-x', repr(request))


def _binding(**values: typing.Any) -> dict[str, typing.Any]:
    return {'allowed_fields': [], 'allowed_delivery_targets': []} | values


def _row(**values: typing.Any) -> dict[str, typing.Any]:
    return {
        'field': None,
        'delivery_mode': 'environment',
        'delivery_target': 'GH_TOKEN',
    } | values


class FilterFieldsTestCase(unittest.TestCase):
    def test_keeps_only_the_allowed_members(self) -> None:
        material = providers.Material(orjson.dumps({'A': 'a', 'B': 'b'}))
        broker.filter_fields(material, _binding(allowed_fields=['A']), None)
        self.assertEqual(orjson.loads(material.value), {'A': 'a'})

    def test_no_change_with_a_field_or_no_list(self) -> None:
        value = orjson.dumps({'A': 'a', 'B': 'b'})
        for binding, field in (
            (_binding(allowed_fields=['A']), 'A'),
            (_binding(), None),
        ):
            material = providers.Material(value)
            broker.filter_fields(material, binding, field)
            self.assertEqual(material.value, value)

    def test_list_needs_a_json_object(self) -> None:
        for value in (b'plain', b'[1]'):
            with self.subTest(value=value):
                with self.assertRaises(providers.BrokerError) as ctx:
                    broker.filter_fields(
                        providers.Material(value),
                        _binding(allowed_fields=['A']),
                        None,
                    )
                self.assertEqual(ctx.exception.reason, 'not_a_json_object')


class BrokerErrorTestCase(unittest.TestCase):
    def test_hint_reaches_the_error_detail(self) -> None:
        error = secrets_api.broker_error(
            providers.BrokerError('secret_field_not_allowed', hint='use #A')
        )
        detail = typing.cast(dict[str, str], error.detail)
        self.assertEqual(detail['hint'], 'use #A')
        error = secrets_api.broker_error(
            providers.BrokerError('secret_access_denied')
        )
        self.assertNotIn('hint', typing.cast(dict[str, str], error.detail))


class EnvMembersTestCase(unittest.TestCase):
    def _members(
        self, value: typing.Any, binding: typing.Any = None, **row: typing.Any
    ) -> dict[str, str]:
        return broker.env_members(
            providers.Material(orjson.dumps(value)),
            binding or _binding(),
            _row(**row),
        )

    def test_safe_string_members(self) -> None:
        document = {
            'SENTRY_AUTH_TOKEN': 'token',
            'ORG': 'acme',
            # The requested target keeps the whole value.
            'GH_TOKEN': 'x',
            'lower': 'x',
            'PATH': 'x',
            'LD_PRELOAD': 'x',
            'HTTPS_PROXY': 'x',
            'PORT': 5432,
            'DEBUG': True,
            'NESTED': {'a': 'b'},
        }
        self.assertEqual(
            self._members(document),
            {'SENTRY_AUTH_TOKEN': 'token', 'ORG': 'acme'},
        )

    def test_target_list_limits_the_names(self) -> None:
        self.assertEqual(
            self._members(
                {'SENTRY_AUTH_TOKEN': 'token', 'ORG': 'acme'},
                _binding(allowed_delivery_targets=['GH_TOKEN', 'ORG']),
            ),
            {'ORG': 'acme'},
        )

    def test_none_without_environment_or_json_object(self) -> None:
        document = {'SENTRY_AUTH_TOKEN': 'token'}
        self.assertEqual(
            self._members(document, field='SENTRY_AUTH_TOKEN'), {}
        )
        self.assertEqual(
            self._members(
                document, delivery_mode='stdin', delivery_target=None
            ),
            {},
        )
        self.assertEqual(self._members(['not', 'an object']), {})
        self.assertEqual(
            broker.env_members(
                providers.Material(b'plain'), _binding(), _row()
            ),
            {},
        )


class SelectTargetMemberTestCase(unittest.TestCase):
    def _selected(self, value: typing.Any, **row: typing.Any) -> bytes:
        material = providers.Material(orjson.dumps(value))
        broker.select_target_member(material, _row(**row))
        return material.value

    def test_target_named_after_a_string_member(self) -> None:
        self.assertEqual(
            self._selected({'GH_TOKEN': 'token', 'ORG': 'acme'}), b'token'
        )

    def test_keeps_the_whole_object(self) -> None:
        document = {'GH_TOKEN': 'token', 'ORG': 'acme', 'PORT': 5432}
        for value, row in (
            (document, {'delivery_target': 'OTHER'}),
            (document, {'delivery_target': 'PORT'}),
            (document, {'field': 'GH_TOKEN'}),
            (document, {'delivery_mode': 'stdin', 'delivery_target': None}),
            (['GH_TOKEN'], {}),
        ):
            with self.subTest(row=row):
                self.assertEqual(
                    self._selected(value, **row), orjson.dumps(value)
                )


class CreateResolutionTestCase(secret_support.SecretCase):
    async def _denied(
        self,
        code: str,
        context: broker.ResolutionContext | None = None,
        request: broker.ResolutionRequest | None = None,
    ) -> providers.BrokerError:
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.broker.create_resolution(
                context or self.context(), request or self.request()
            )
        self.assertEqual(ctx.exception.code, code, ctx.exception.reason)
        self.assertEqual(
            (await self.audit_events())[-1].type, 'secret_resolution_denied'
        )
        self.assertEqual((await self.audit_events())[-1].result, 'denied')
        return ctx.exception

    async def test_allowed(self) -> None:
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        self.assertTrue(created.handle.startswith('imh_'))
        # 32 random bytes, URL-safe base64 without padding.
        self.assertEqual(len(created.handle), 4 + 43)
        self.assertEqual(created.state, 'active')
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(row['grant_id'], self.grant['id'])
        self.assertEqual(row['runner_id'], self.runner)
        self.assertNotEqual(row['handle_hash'], created.handle.encode())
        self.assertEqual(len(row['handle_hash']), 32)
        self.assertEqual(
            (await self.audit_events())[-1].type, 'secret_resolution_allowed'
        )

    async def test_missing_context_is_denied(self) -> None:
        for change in ({'agent_id': ''}, {'runner_id': ''}):
            with self.subTest(change=change):
                error = await self._denied(
                    'secret_access_denied', self.context(**change)
                )
                self.assertEqual(error.reason, 'missing_context')

    async def test_context_must_match_task(self) -> None:
        for change in (
            {'agent_id': 'other-agent'},
            {'project_ids': ('other-project',)},
            {'project_ids': ()},
            {'organization_id': 'other-org'},
            {'task_id': uuid.uuid4()},
        ):
            with self.subTest(change=change):
                await self._denied(
                    'resolution_context_mismatch', self.context(**change)
                )

    async def test_scoped_grant_needs_every_project(self) -> None:
        task_id = await self.add_task()
        async with self.pool.connection() as conn:
            await self.add_task_project(conn, task_id, 'proj-other')
        context = self.context(
            project_ids=tuple(sorted((self.project, 'proj-other'))),
            task_id=task_id,
        )
        # The default grant lists only self.project.
        error = await self._denied('secret_access_denied', context)
        self.assertEqual(error.reason, 'no_grant')
        await self.store.update(
            'grants',
            self.org,
            self.grant['id'],
            {'project_ids': [self.project, 'proj-other']},
        )
        await self.broker.create_resolution(context, self.request())

    async def test_closed_task_is_denied(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'closed' WHERE id = %s",
                (self.task_id,),
            )
        await self._denied('secret_access_denied')

    async def test_exact_grant_match(self) -> None:
        other_agent_task = await self.add_task(agent='agent-other')
        await self._denied(
            'secret_access_denied',
            self.context(agent_id='agent-other', task_id=other_agent_task),
        )
        no_project_task = await self.add_task(project=None)
        await self._denied(
            'secret_access_denied',
            self.context(project_ids=(), task_id=no_project_task),
        )
        await self._denied(
            'secret_access_denied', request=self.request(purpose='deploy')
        )
        # A grant without project ids allows a task without a project.
        await self.add_grant(
            [self.binding['id']], agent_ids=['agent-other'], project_ids=[]
        )
        await self.broker.create_resolution(
            self.context(agent_id='agent-other', task_id=other_agent_task),
            self.request(),
        )

    async def test_pm_analysis_ticket_refuses_an_organization_grant(
        self,
    ) -> None:
        task_id = await self.add_task(project=None)
        context = self.context(project_ids=(), task_id=task_id)
        await self.store.update(
            'grants', self.org, self.grant['id'], {'project_ids': []}
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET origin_kind = %s WHERE id = %s',
                (task_store.PM_ANALYSIS_ORIGIN, task_id),
            )
        # The grant is not a candidate, so it is not offered either.
        error = await self._denied('secret_access_denied', context)
        self.assertEqual(error.reason, 'no_grant')
        self.assertEqual(
            await self.store.agent_references(
                self.org, self.agent, org_wide=False
            ),
            [],
        )
        self.assertTrue(
            await self.store.agent_references(self.org, self.agent)
        )
        # Any other ticket with no projects gets the grant.
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET origin_kind = %s WHERE id = %s',
                (task_store.PM_ORIGIN, task_id),
            )
        await self.broker.create_resolution(context, self.request())

    async def test_two_grants_are_ambiguous(self) -> None:
        await self.add_grant([self.binding['id']])
        error = await self._denied('secret_access_denied')
        self.assertEqual(error.reason, 'ambiguous_grants')

    async def test_unknown_reference_and_bad_syntax(self) -> None:
        await self._denied(
            'secret_binding_not_found',
            request=self.request(reference='secret://production/nothing'),
        )
        await self._denied(
            'invalid_secret_reference',
            request=self.request(reference='secret://Production/x'),
        )
        await self._denied(
            'secret_access_denied', request=self.request(purpose='Bad')
        )

    async def test_field_allowlist(self) -> None:
        binding = await self.add_binding(
            reference='secret://production/github/app',
            locator={'key': 'json'},
            allowed_fields=['token'],
        )
        await self.store.update(
            'grants',
            self.org,
            self.grant['id'],
            {'binding_ids': [self.binding['id'], binding['id']]},
        )
        error = await self._denied(
            'secret_field_not_allowed',
            request=self.request(
                reference='secret://production/github/app#user'
            ),
        )
        # Field names are not secret: the refusal names them.
        self.assertEqual(error.hint, 'use one of #token')
        error = await self._denied(
            'secret_field_not_allowed',
            request=self.request(
                reference='secret://production/github/token#token'
            ),
        )
        self.assertEqual(
            error.hint, 'the secret has no fields, request it without #<field>'
        )
        created = await self.broker.create_resolution(
            self.context(),
            self.request(reference='secret://production/github/app#token'),
        )
        result = await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )
        self.assertEqual(result.material, MATERIAL)
        self.assertEqual(result.members, {})
        # Without a #field, only the allowed members (T-42).
        created = await self.broker.create_resolution(
            self.context(),
            self.request(reference='secret://production/github/app'),
        )
        result = await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )
        self.assertEqual(orjson.loads(result.material), {'token': MATERIAL})

    async def test_binding_pins_delivery_targets(self) -> None:
        await self.store.update(
            'bindings',
            self.org,
            self.binding['id'],
            {'allowed_delivery_targets': ['GITHUB_TOKEN']},
        )
        error = await self._denied('delivery_mode_not_allowed')
        self.assertEqual(error.reason, 'target_not_allowed')
        created = await self.broker.create_resolution(
            self.context(), self.request(delivery_target='GITHUB_TOKEN')
        )
        # stdin has no target, so the list does not apply to it.
        await self.broker.create_resolution(
            self.context(),
            self.request(delivery_mode='stdin', delivery_target=None),
        )
        # A list changed after create invalidates the unused handle.
        await self.store.update(
            'bindings',
            self.org,
            self.binding['id'],
            {'allowed_delivery_targets': ['OTHER']},
        )
        with self.assertRaises(providers.BrokerError):
            await self.broker.materialize(
                self.executor(), self.materialize_request(created.handle)
            )
        # The denylist applies even to a pinned name.
        await self.store.update(
            'bindings',
            self.org,
            self.binding['id'],
            {'allowed_delivery_targets': ['LD_PRELOAD']},
        )
        await self._denied(
            'delivery_mode_not_allowed',
            request=self.request(delivery_target='LD_PRELOAD'),
        )

    async def _pin_target_with_both_modes(self) -> None:
        await self.store.update(
            'bindings',
            self.org,
            self.binding['id'],
            {
                'allowed_delivery_modes': ['environment', 'file_descriptor'],
                'allowed_delivery_targets': ['LOGZIO_API_TOKEN'],
            },
        )
        await self.add_grant(
            [self.binding['id']],
            purposes=['mcp_header'],
            delivery_modes=['file_descriptor'],
        )

    async def test_target_list_does_not_limit_a_file_descriptor(
        self,
    ) -> None:
        await self._pin_target_with_both_modes()
        created = await self.broker.create_resolution(
            self.context(),
            self.request(
                purpose='mcp_header',
                delivery_mode='file_descriptor',
                delivery_target='3',
            ),
        )
        result = await self.broker.materialize(
            self.executor(),
            self.materialize_request(created.handle, purpose='mcp_header'),
        )
        self.assertEqual(result.material, MATERIAL)

    async def test_target_list_still_limits_the_environment(self) -> None:
        await self._pin_target_with_both_modes()
        error = await self._denied(
            'delivery_mode_not_allowed',
            request=self.request(delivery_target='GH_TOKEN'),
        )
        self.assertEqual(error.reason, 'target_not_allowed')

    async def test_setup_purposes_need_a_file_descriptor(self) -> None:
        for purpose in (
            'marketplace_fetch',
            'mcp_header',
            'model_inference',
            'workspace_checkout',
        ):
            for mode, target in (
                ('environment', 'GH_TOKEN'),
                ('stdin', None),
                ('file', 'token'),
            ):
                with self.subTest(purpose=purpose, mode=mode):
                    error = await self._denied(
                        'delivery_mode_not_allowed',
                        request=self.request(
                            purpose=purpose,
                            delivery_mode=mode,
                            delivery_target=target,
                        ),
                    )
                    self.assertEqual(
                        error.reason, 'setup_purpose_file_descriptor_only'
                    )
        # A file descriptor passes this rule; the grants decide.
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.broker.create_resolution(
                self.context(),
                self.request(
                    purpose='model_inference',
                    delivery_mode='file_descriptor',
                    delivery_target='3',
                ),
            )
        self.assertNotEqual(
            ctx.exception.reason, 'setup_purpose_file_descriptor_only'
        )

    async def test_swarm_purposes_need_a_swarm_task(self) -> None:
        fd = {'delivery_mode': 'file_descriptor', 'delivery_target': '3'}
        planner = {'swarm_task_kind': 'swarm_planner', 'project_ids': ()}
        for purpose, changes in (
            # Not a task of a swarm run.
            ('swarm_read', {}),
            ('swarm_admin', {}),
            # A project run with no project: an installation token.
            ('swarm_read', {'swarm_task_kind': 'swarm', 'project_ids': ()}),
            # The planner reads only.
            ('swarm_write', planner),
        ):
            with self.subTest(purpose=purpose, changes=changes):
                error = await self._denied(
                    'secret_access_denied',
                    self.context(**changes),
                    self.request(purpose=purpose, **fd),
                )
                self.assertEqual(error.reason, 'swarm_purpose_not_allowed')
        # These pass this rule; the task and the grants decide.
        for purpose, changes in (
            ('swarm_read', planner),
            ('swarm_read', {'swarm_task_kind': 'swarm'}),
            ('swarm_admin', {'swarm_task_kind': 'swarm'}),
        ):
            with self.subTest(purpose=purpose, changes=changes):
                with self.assertRaises(providers.BrokerError) as ctx:
                    await self.broker.create_resolution(
                        self.context(**changes),
                        self.request(purpose=purpose, **fd),
                    )
                self.assertNotEqual(
                    ctx.exception.reason, 'swarm_purpose_not_allowed'
                )

    async def test_retired_purpose_is_refused(self) -> None:
        for mode, target in (
            ('environment', 'MCP_TOKEN'),
            ('file_descriptor', '3'),
        ):
            with self.subTest(mode=mode):
                error = await self._denied(
                    'secret_access_denied',
                    request=self.request(
                        purpose='mcp_server',
                        delivery_mode=mode,
                        delivery_target=target,
                    ),
                )
                self.assertEqual(error.reason, 'retired_purpose')

    async def test_delivery_mode_and_ttl_limits(self) -> None:
        await self._denied(
            'delivery_mode_not_allowed',
            request=self.request(delivery_mode='file', delivery_target='t'),
        )
        await self._denied(
            'delivery_mode_not_allowed',
            request=self.request(delivery_target='PATH'),
        )
        await self.store.update(
            'grants', self.org, self.grant['id'], {'max_ttl_seconds': 60}
        )
        await self._denied(
            'requested_ttl_too_large', request=self.request(ttl_seconds=61)
        )
        await self._denied(
            'requested_ttl_too_large', request=self.request(ttl_seconds=901)
        )
        await self._denied(
            'requested_ttl_too_large', request=self.request(ttl_seconds=0)
        )
        await self.store.update(
            'grants',
            self.org,
            self.grant['id'],
            {'delivery_modes': ['stdin']},
        )
        await self._denied('secret_access_denied')

    async def test_provider_of_another_organization(self) -> None:
        other_org = f'other-{uuid.uuid4().hex[:8]}'
        other = await self.store.create(
            'providers',
            other_org,
            {'name': 'x', 'type': 'fake', 'created_by': 'test'},
        )
        try:
            with self.assertRaises(store.UnknownProvider):
                await self.add_binding(
                    reference='secret://production/other',
                    provider_id=other['id'],
                )
            with self.assertRaises(store.UnknownProvider):
                await self.store.update(
                    'bindings',
                    self.org,
                    self.binding['id'],
                    {'provider_id': other['id']},
                )
            # A row written around the store: the broker still reads
            # providers of the binding's own organization only.
            async with self.pool.connection() as conn:
                await conn.execute(
                    'UPDATE secrets.bindings SET provider_id = %s'
                    ' WHERE id = %s',
                    (other['id'], self.binding['id']),
                )
            await self._denied('secret_provider_disabled')
        finally:
            async with self.pool.connection() as conn:
                await conn.execute(
                    'UPDATE secrets.bindings SET provider_id = %s'
                    ' WHERE id = %s',
                    (self.provider['id'], self.binding['id']),
                )
            await self.store.delete('providers', other_org, other['id'])

    async def test_capability_enforcement(self) -> None:
        aws = await self.store.create(
            'providers',
            self.org,
            {
                'name': 'aws',
                'type': 'aws_secrets_manager',
                'config': {'region': 'us-east-1'},
                'capabilities': [],
                'created_by': 'test',
            },
        )
        # The endpoints refuse this binding; written directly here.
        binding = await self.add_binding(
            reference='secret://production/dynamic',
            provider_id=aws['id'],
            credential_class='dynamic',
            locator={'secret_id': 'x'},
        )
        await self.add_grant([binding['id']])
        error = await self._denied(
            'operation_not_supported',
            request=self.request(reference='secret://production/dynamic'),
        )
        self.assertEqual(error.reason, 'missing_dynamic_issuance')

    async def test_disabled_resources_deny_new_resolutions(self) -> None:
        for table, row, code in (
            ('providers', self.provider, 'secret_provider_disabled'),
            ('bindings', self.binding, 'secret_binding_disabled'),
            ('grants', self.grant, 'secret_access_denied'),
        ):
            with self.subTest(table=table):
                await self.store.update(
                    table, self.org, row['id'], {'enabled': False}
                )
                await self._denied(code)
                await self.store.update(
                    table, self.org, row['id'], {'enabled': True}
                )

    async def test_idempotency_key_rotates_the_handle(self) -> None:
        request = self.request(idempotency_key='key-1')
        first = await self.broker.create_resolution(self.context(), request)
        second = await self.broker.create_resolution(self.context(), request)
        self.assertEqual(first.resolution_id, second.resolution_id)
        self.assertNotEqual(first.handle, second.handle)
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.broker.materialize(
                self.executor(), self.materialize_request(first.handle)
            )
        self.assertEqual(ctx.exception.code, 'resolution_not_found')
        await self.broker.materialize(
            self.executor(), self.materialize_request(second.handle)
        )
        await self._denied('resolution_already_used', request=request)
        for change in ({'ttl_seconds': 60}, {'repository': 'octo/lint'}):
            await self._denied(
                'resolution_context_mismatch',
                request=self.request(idempotency_key='key-1', **change),
            )

    async def test_repeat_with_other_projects_is_refused(self) -> None:
        request = self.request(idempotency_key='key-projects')
        await self.broker.create_resolution(self.context(), request)
        async with self.pool.connection() as conn:
            await self.add_task_project(conn, self.task_id, 'proj-other')
        await self.store.update(
            'grants',
            self.org,
            self.grant['id'],
            {'project_ids': [self.project, 'proj-other']},
        )
        error = await self._denied(
            'resolution_context_mismatch',
            self.context(project_ids=(self.project, 'proj-other')),
            request,
        )
        self.assertEqual(error.reason, 'idempotency_key_reused')

    async def test_purpose_retired_after_create_is_refused(self) -> None:
        request = self.request(idempotency_key='key-retired')
        created = await self.broker.create_resolution(self.context(), request)
        with mock.patch.object(
            broker, 'RETIRED_PURPOSES', frozenset({'github_write'})
        ):
            error = await self._denied('secret_access_denied', request=request)
            self.assertEqual(error.reason, 'retired_purpose')
            with self.assertRaises(providers.BrokerError) as ctx:
                await self.broker.materialize(
                    self.executor(), self.materialize_request(created.handle)
                )
        self.assertEqual(ctx.exception.reason, 'retired_purpose')

    async def test_concurrent_idempotent_creates(self) -> None:
        request = self.request(idempotency_key='key-2')
        created = await asyncio.gather(
            *(
                self.broker.create_resolution(self.context(), request)
                for _ in range(5)
            )
        )
        self.assertEqual(len({c.resolution_id for c in created}), 1)


class MaterializeTestCase(secret_support.SecretCase):
    async def _create(self, **changes: object) -> broker.Created:
        return await self.broker.create_resolution(
            self.context(), self.request(**changes)
        )

    async def _refused(
        self, code: str, request: broker.MaterializeRequest, runner: str = ''
    ) -> None:
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.broker.materialize(self.executor(runner), request)
        self.assertEqual(ctx.exception.code, code, ctx.exception.reason)

    async def test_materialize_once(self) -> None:
        created = await self._create()
        result = await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )
        self.assertEqual(result.encoding, 'utf8')
        self.assertEqual(result.material, MATERIAL)
        self.assertEqual(result.delivery_target, 'GH_TOKEN')
        self.assertEqual(result.body()['delivery']['mode'], 'environment')
        self.assertNotIn(MATERIAL, repr(result))
        with self.assertRaises(TypeError):
            pickle.dumps(result)
        await self._refused(
            'resolution_already_used', self.materialize_request(created.handle)
        )
        self.assertEqual(
            [e.type for e in (await self.audit_events())[-2:]],
            ['secret_materialized', 'secret_materialized'],
        )
        self.assertEqual((await self.audit_events())[-1].result, 'denied')
        self.assertEqual(
            broker.NO_STORE_HEADERS,
            {
                'Cache-Control': 'no-store',
                'Pragma': 'no-cache',
                'X-Content-Type-Options': 'nosniff',
            },
        )

    async def test_provider_gets_the_agent_of_the_task(self) -> None:
        created = await self._create()
        with mock.patch.object(
            self.fake, 'resolve', wraps=self.fake.resolve
        ) as resolve:
            await self.broker.materialize(
                self.executor(), self.materialize_request(created.handle)
            )
        self.assertEqual(resolve.call_args.args[3].agent_id, self.agent)

    async def test_binary_material_is_base64(self) -> None:
        self.fake.values['plain'] = b'\xff\x00secret'
        created = await self._create()
        result = await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )
        self.assertEqual(result.encoding, 'base64')
        self.assertEqual(base64.b64decode(result.material), b'\xff\x00secret')

    async def test_single_use_under_concurrency(self) -> None:
        created = await self._create()
        results = await asyncio.gather(
            *(
                self.broker.materialize(
                    self.executor(), self.materialize_request(created.handle)
                )
                for _ in range(10)
            ),
            return_exceptions=True,
        )
        ok = [r for r in results if isinstance(r, broker.Materialization)]
        failed = [r for r in results if isinstance(r, providers.BrokerError)]
        self.assertEqual(len(ok), 1)
        self.assertEqual(len(failed), 9)
        self.assertEqual({e.code for e in failed}, {'resolution_already_used'})
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(row['materialization_count'], 1)

    async def test_repository_reaches_the_provider(self) -> None:
        created = await self._create(repository='octo/lint')
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(row['repository'], 'octo/lint')
        with mock.patch.object(
            self.fake, 'resolve', wraps=self.fake.resolve
        ) as spy:
            await self.broker.materialize(
                self.executor(), self.materialize_request(created.handle)
            )
        self.assertEqual(spy.call_args.args[3].repository, 'octo/lint')

    async def test_nonce_replay(self) -> None:
        created = await self._create()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE secrets.resolutions SET materialization_limit = 3'
                ' WHERE id = %s',
                (created.resolution_id,),
            )
        request = self.materialize_request(created.handle, nonce='n-1')
        await self.broker.materialize(self.executor(), request)
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.broker.materialize(self.executor(), request)
        self.assertEqual(ctx.exception.reason, 'nonce_replay')
        await self.broker.materialize(
            self.executor(),
            self.materialize_request(created.handle, nonce='n-2'),
        )

    async def test_context_mismatch(self) -> None:
        created = await self._create()
        await self._refused(
            'resolution_context_mismatch',
            self.materialize_request(created.handle),
            runner='runner-other',
        )
        for change in (
            {'task_id': uuid.uuid4()},
            {'agent_id': 'other'},
            {'purpose': 'checkout'},
        ):
            with self.subTest(change=change):
                await self._refused(
                    'resolution_context_mismatch',
                    self.materialize_request(created.handle, **change),
                )
        # The refusals used nothing: the right context still works.
        await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )

    async def test_disabled_resources_invalidate_unused_handles(self) -> None:
        for table, row, code in (
            ('providers', self.provider, 'secret_provider_disabled'),
            ('bindings', self.binding, 'secret_binding_disabled'),
            ('grants', self.grant, 'secret_access_denied'),
        ):
            with self.subTest(table=table):
                created = await self._create()
                await self.store.update(
                    table, self.org, row['id'], {'enabled': False}
                )
                await self._refused(
                    code, self.materialize_request(created.handle)
                )
                await self.store.update(
                    table, self.org, row['id'], {'enabled': True}
                )
                await self.broker.materialize(
                    self.executor(), self.materialize_request(created.handle)
                )

    async def test_task_is_checked_again_at_materialize(self) -> None:
        for column, value in (
            ('status', 'closed'),
            ('agent_id', 'other-agent'),
        ):
            with self.subTest(column=column):
                created = await self._create()
                async with self.pool.connection() as conn:
                    row = await conn.execute(
                        f'SELECT {column} FROM tickets.tickets WHERE id = %s',
                        (self.task_id,),
                    )
                    before = (await row.fetchone() or [None])[0]
                    await conn.execute(
                        f'UPDATE tickets.tickets SET {column} = %s'
                        ' WHERE id = %s',
                        (value, self.task_id),
                    )
                with self.assertRaises(providers.BrokerError) as ctx:
                    await self.broker.materialize(
                        self.executor(),
                        self.materialize_request(created.handle),
                    )
                self.assertIn(
                    ctx.exception.code,
                    {'secret_access_denied', 'resolution_context_mismatch'},
                )
                async with self.pool.connection() as conn:
                    await conn.execute(
                        f'UPDATE tickets.tickets SET {column} = %s'
                        ' WHERE id = %s',
                        (before, self.task_id),
                    )
                # The refusal used nothing: the handle still works.
                await self.broker.materialize(
                    self.executor(), self.materialize_request(created.handle)
                )

    async def test_project_change_after_create_is_refused(self) -> None:
        created = await self._create()
        async with self.pool.connection() as conn:
            await self.add_task_project(conn, self.task_id, 'other-project')
        await self._refused(
            'resolution_context_mismatch',
            self.materialize_request(created.handle),
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.ticket_projects'
                ' WHERE ticket_id = %s AND project_id = %s',
                (self.task_id, 'other-project'),
            )
        # The refusal used nothing: the handle still works.
        await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )

    async def test_sweep_releases_resolutions_of_closed_tasks(self) -> None:
        created = await self._create()
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'closed' WHERE id = %s",
                (self.task_id,),
            )
        await self.broker.sweep()
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(
            (row['state'], row['release_reason'], row['handle_hash']),
            ('released', 'task_closed', None),
        )
        self.assertIn(
            'secret_resolution_released',
            [e.type for e in await self.audit_events()],
        )

    async def test_release_after_the_ticket_went_to_another_agent(
        self,
    ) -> None:
        # The ticket left the agent and is with another agent when the
        # hook runs (the snapshot says agent): the hook releases the
        # resolution of the first agent.
        created = await self._create()
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET agent_id = 'other-agent'"
                ' WHERE id = %s',
                (self.task_id,),
            )
        await self.broker.ticket_changed(
            {'id': self.task_id, 'status': 'open', 'assignee_kind': 'agent'},
            False,
        )
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(
            (row['state'], row['release_reason']), ('released', 'handed_off')
        )

    async def _new_period(self) -> None:
        """As a handoff to a person and back to the same agent."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET period_started_at = NOW()'
                ' WHERE id = %s',
                (self.task_id,),
            )

    async def test_release_after_a_hand_back_to_the_same_agent(
        self,
    ) -> None:
        created = await self._create()
        await self._new_period()
        await self.broker.ticket_changed({'id': self.task_id}, False)
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(
            (row['state'], row['release_reason']), ('released', 'handed_off')
        )

    async def test_sweep_releases_after_a_hand_back(self) -> None:
        created = await self._create()
        await self._new_period()
        await self.broker.sweep()
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(
            (row['state'], row['release_reason']), ('released', 'handed_off')
        )

    async def test_sweep_keeps_a_resolution_without_a_period(self) -> None:
        # A row made before the column: no period to compare.
        created = await self._create()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE secrets.resolutions SET period_started_at = NULL'
                ' WHERE id = %s',
                (created.resolution_id,),
            )
        await self._new_period()
        await self.broker.sweep()
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertIn(row['state'], ('pending', 'active'))

    async def test_sweep_keeps_resolutions_of_the_ticket_agent(
        self,
    ) -> None:
        created = await self._create()
        await self.broker.sweep()
        await self.broker.ticket_changed({'id': self.task_id}, False)
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertIn(row['state'], ('pending', 'active'))

    async def test_deleted_grant_invalidates_handle(self) -> None:
        created = await self._create()
        await self.store.delete('grants', self.org, self.grant['id'])
        await self._refused(
            'secret_access_denied', self.materialize_request(created.handle)
        )

    async def test_expiry(self) -> None:
        created = await self._create()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE secrets.resolutions'
                " SET expires_at = NOW() - INTERVAL '1 second'"
                ' WHERE id = %s',
                (created.resolution_id,),
            )
        await self._refused(
            'resolution_expired', self.materialize_request(created.handle)
        )
        self.assertGreaterEqual(await self.broker.sweep(), 1)
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(row['state'], 'expired')
        self.assertIsNone(row['handle_hash'])
        self.assertIn(
            'secret_resolution_expired',
            [e.type for e in await self.audit_events()],
        )
        await self._refused(
            'resolution_not_found', self.materialize_request(created.handle)
        )

    async def test_json_members_reach_the_body(self) -> None:
        self.fake.values['plain'] = orjson.dumps(
            {'SENTRY_AUTH_TOKEN': MATERIAL}
        )
        created = await self._create()
        result = await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )
        self.assertEqual(
            result.body()['members'], {'SENTRY_AUTH_TOKEN': MATERIAL}
        )
        self.assertNotIn(MATERIAL, repr(result))

    async def test_target_named_after_a_member_gets_the_member(self) -> None:
        self.fake.values['plain'] = orjson.dumps(
            {'SENTRY_AUTH_TOKEN': MATERIAL, 'SENTRY_ORG': 'acme'}
        )
        created = await self._create(delivery_target='SENTRY_AUTH_TOKEN')
        body = (
            await self.broker.materialize(
                self.executor(), self.materialize_request(created.handle)
            )
        ).body()
        self.assertEqual(body['material'], MATERIAL)
        self.assertEqual(body['members'], {'SENTRY_ORG': 'acme'})

    async def test_fields_need_a_json_object(self) -> None:
        await self.store.update(
            'bindings', self.org, self.binding['id'], {'allowed_fields': ['A']}
        )
        created = await self._create()
        await self._refused(
            'secret_materialization_failed',
            self.materialize_request(created.handle),
        )
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(row['state'], 'failed')

    async def test_agent_references_have_the_hints(self) -> None:
        await self.store.update(
            'bindings',
            self.org,
            self.binding['id'],
            {'allowed_fields': ['SENTRY_AUTH_TOKEN'], 'description': 'Sentry'},
        )
        await self.add_grant([self.binding['id']], purposes=['sentry'])
        await self.add_grant(
            [self.binding['id']],
            purposes=['other_agent'],
            agent_ids=['someone-else'],
        )
        self.assertEqual(
            await self.store.agent_references(
                self.org, self.agent, [self.project]
            ),
            [
                {
                    'reference': 'secret://production/github/token',
                    'description': 'Sentry',
                    'allowed_fields': ['SENTRY_AUTH_TOKEN'],
                    'purposes': ['github_write', 'sentry'],
                }
            ],
        )

    async def test_provider_failure_marks_failed(self) -> None:
        self.fake.unavailable = True
        created = await self._create()
        await self._refused(
            'secret_provider_unavailable',
            self.materialize_request(created.handle),
        )
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(row['state'], 'failed')
        self.assertEqual((await self.audit_events())[-1].result, 'failed')


class ModelKeyTestCase(secret_support.SecretCase):
    """``secret://imbi/model``: the key of the AI provider that the claim
    pinned on the task (ADR 0022 amendment)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.ai_provider = {
            'id': f'{self.org}-anthropic',
            'org_id': self.org,
            'slug': 'anthropic',
            'name': 'Anthropic',
            'driver': 'anthropic',
            'enabled': True,
            'credentials_encrypted': encryption.encrypt_config_value(
                'sk-model'
            ),
        }
        self.graph = mock.Mock()
        self.graph.execute = mock.AsyncMock(side_effect=self._records)
        patcher = mock.patch.object(
            providers._Host,  # pyright: ignore[reportPrivateUsage]
            'graph',
            return_value=self.graph,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.pin(self.ai_provider['id'])

    async def _records(
        self, _query: str, params: dict[str, str], _columns: list[str]
    ) -> list[dict[str, typing.Any]]:
        if params['id'] != self.ai_provider['id'] or params['org_id'] != (
            self.org
        ):
            return []
        return [
            {
                'p': self.ai_provider,
                'o': {'id': self.org, 'name': self.org, 'slug': self.org},
            }
        ]

    async def pin(self, ai_provider_id: str | None) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET ai_provider_id = %s WHERE id = %s',
                (ai_provider_id, self.task_id),
            )

    def model_request(self, **changes: typing.Any) -> broker.ResolutionRequest:
        return self.request(
            **{
                'reference': model_key.REFERENCE,
                'purpose': 'model_inference',
                'delivery_mode': 'file_descriptor',
                'delivery_target': '3',
            }
            | changes
        )

    async def materialize(self) -> broker.Materialization:
        created = await self.broker.create_resolution(
            self.context(), self.model_request()
        )
        return await self.broker.materialize(
            self.executor(),
            self.materialize_request(
                created.handle, purpose='model_inference'
            ),
        )

    async def _denied(self, code: str, reason: str, **changes: object) -> None:
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.broker.create_resolution(
                self.context(), self.model_request(**changes)
            )
        self.assertEqual(
            (ctx.exception.code, ctx.exception.reason), (code, reason)
        )

    async def test_stored_key_needs_no_binding_or_grant(self) -> None:
        result = await self.materialize()
        self.assertEqual(result.material, 'sk-model')
        self.assertFalse(result.bearer)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT binding_id, grant_id, provider_id, ai_provider_id'
                ' FROM secrets.resolutions WHERE task_id = %s',
                (self.task_id,),
            )
            rows = await cur.fetchall()
        self.assertEqual(rows, [(None, None, None, self.ai_provider['id'])])
        events = await self.audit_events()
        self.assertEqual(
            [e.type for e in events],
            ['secret_resolution_allowed', 'secret_materialized'],
        )
        for event in events:
            self.assertEqual(event.provider_id, self.ai_provider['id'])
            self.assertEqual(event.purpose, 'model_inference')

    async def test_renewal_writes_no_task_event(self) -> None:
        """A runner renews the key for as long as its task waits."""
        result = await self.materialize()
        await self.broker.release(
            result.resolution_id,
            reason='done',
            actor=f'runner:{self.runner}',
        )
        self.assertEqual(await self.task_events(), [])
        self.assertEqual(
            [e.type for e in await self.audit_events()],
            [
                'secret_resolution_allowed',
                'secret_materialized',
                'secret_resolution_released',
            ],
        )

    async def test_same_purpose_on_a_binding_writes_task_events(self) -> None:
        """Only the reserved reference is quiet, not its purpose."""
        reference = 'secret://production/other/token'
        binding = await self.add_binding(
            reference=reference, allowed_delivery_modes=['file_descriptor']
        )
        await self.add_grant(
            [binding['id']],
            purposes=['model_inference'],
            delivery_modes=['file_descriptor'],
        )
        await self.broker.create_resolution(
            self.context(), self.model_request(reference=reference)
        )
        self.assertEqual(
            [(e['action'], e['result']) for e in await self.task_events()],
            [('created', 'succeeded')],
        )

    async def test_refusal_and_failure_write_task_events(self) -> None:
        self.ai_provider['credentials_encrypted'] = None
        with self.assertRaises(providers.BrokerError):
            await self.materialize()
        await self.pin(None)
        await self._denied('secret_access_denied', 'model_not_pinned')
        self.assertEqual(
            [
                (e['action'], e['result'], e['reason'])
                for e in await self.task_events()
            ],
            [
                ('materialized', 'failed', 'ai_provider_no_credential'),
                ('created', 'denied', 'model_not_pinned'),
            ],
        )

    async def test_workload_identity_token_is_bearer(self) -> None:
        self.ai_provider['credentials_encrypted'] = None
        self.ai_provider['workload_identity'] = {
            'organization_id': self.org,
            'target': {},
        }
        expires = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
            hours=1
        )
        token = mock.Mock(token='wif-token', expires_at=expires)
        with mock.patch(
            'imbi.api.llm.tokens.get', mock.AsyncMock(return_value=token)
        ):
            result = await self.materialize()
        self.assertEqual(result.material, 'wif-token')
        self.assertTrue(result.bearer)
        self.assertEqual(result.credential_expires_at, expires)

    async def test_provider_without_credential_fails(self) -> None:
        self.ai_provider['credentials_encrypted'] = None
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.materialize()
        self.assertEqual(ctx.exception.reason, 'ai_provider_no_credential')

    async def test_disabled_provider_is_refused(self) -> None:
        self.ai_provider['enabled'] = False
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.materialize()
        self.assertEqual(ctx.exception.reason, 'ai_provider_disabled')

    async def test_provider_of_another_org_is_not_found(self) -> None:
        await self.pin('other-provider')
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.materialize()
        self.assertEqual(ctx.exception.reason, 'ai_provider_not_found')

    async def test_task_without_a_pin_is_refused(self) -> None:
        await self.pin(None)
        await self._denied('secret_access_denied', 'model_not_pinned')

    async def test_other_purpose_is_refused(self) -> None:
        await self._denied(
            'secret_access_denied', 'model_key_purpose', purpose='github_write'
        )

    async def test_environment_delivery_is_refused(self) -> None:
        await self._denied(
            'delivery_mode_not_allowed',
            'setup_purpose_file_descriptor_only',
            delivery_mode='environment',
            delivery_target='KEY',
        )

    async def test_new_pin_after_create_is_refused(self) -> None:
        created = await self.broker.create_resolution(
            self.context(), self.model_request()
        )
        await self.pin('another')
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.broker.materialize(
                self.executor(),
                self.materialize_request(
                    created.handle, purpose='model_inference'
                ),
            )
        self.assertEqual(ctx.exception.reason, 'ai_provider_changed')


class LeaseTestCase(secret_support.SecretCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.store.update(
            'bindings',
            self.org,
            self.binding['id'],
            {'credential_class': 'dynamic'},
        )

    async def _materialized(self) -> uuid.UUID:
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        result = await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )
        self.assertIsNotNone(result.credential_expires_at)
        return created.resolution_id

    async def test_release_revokes_the_lease(self) -> None:
        resolution_id = await self._materialized()
        row = await self.broker.get(resolution_id)
        assert row is not None
        self.assertEqual(row['revocation_state'], 'pending')
        lease_id = encryption.decrypt_token(row['lease_id'])
        self.assertIn(lease_id, self.fake.leases)
        self.assertNotIn(lease_id, row['lease_id'])
        released = await self.broker.release(
            resolution_id, reason='child_exited', actor='runner:x'
        )
        self.assertEqual(released['state'], 'released')
        self.assertEqual(released['revocation_state'], 'succeeded')
        self.assertEqual(self.fake.revoked, [lease_id])
        types = [e.type for e in await self.audit_events()]
        self.assertIn('secret_resolution_released', types)
        self.assertIn('secret_lease_revoked', types)
        # Idempotent: a second release changes nothing.
        again = await self.broker.release(
            resolution_id, reason='again', actor='runner:x'
        )
        self.assertEqual(again['release_reason'], 'child_exited')
        self.assertEqual(self.fake.revoked, [lease_id])

    async def test_failed_revocation_stays_visible(self) -> None:
        resolution_id = await self._materialized()
        self.fake.fail_revoke = True
        released = await self.broker.release(
            resolution_id, reason='child_exited', actor='runner:x'
        )
        self.assertEqual(released['state'], 'released')
        self.assertEqual(released['revocation_state'], 'failed')
        self.assertEqual(
            (await self.audit_events())[-1].type,
            'secret_lease_revocation_failed',
        )
        with self.assertRaises(providers.BrokerError) as ctx:
            await self.broker.revoke_provider_lease(
                self.org, resolution_id, 'admin'
            )
        self.assertEqual(ctx.exception.code, 'provider_revocation_failed')
        self.fake.fail_revoke = False
        row = await self.broker.revoke_provider_lease(
            self.org, resolution_id, 'admin'
        )
        self.assertEqual(row['revocation_state'], 'succeeded')

    async def test_sweeps_revoke_an_expired_lease_once(self) -> None:
        resolution_id = await self._materialized()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE secrets.resolutions'
                " SET expires_at = NOW() - INTERVAL '5 minutes'"
                ' WHERE id = %s',
                (resolution_id,),
            )
        # Two replicas sweep at the same time, then one sweeps again.
        await asyncio.gather(self.broker.sweep(), self.broker.sweep())
        await self.broker.sweep()
        self.assertEqual(len(self.fake.revoked), 1)
        row = await self.broker.get(resolution_id)
        assert row is not None
        self.assertEqual(
            (row['state'], row['revocation_state']), ('expired', 'succeeded')
        )

    async def test_release_runner_resolutions(self) -> None:
        resolution_id = await self._materialized()
        unused = await self.broker.create_resolution(
            self.context(), self.request()
        )
        self.fake.fail_revoke = True
        self.assertFalse(
            await self.broker.release_runner_resolutions(self.runner)
        )
        for rid in (resolution_id, unused.resolution_id):
            row = await self.broker.get(rid)
            assert row is not None
            self.assertEqual(row['state'], 'released')
            self.assertEqual(row['release_reason'], 'runner_fenced')
        self.fake.fail_revoke = False
        # The failed attempt is recent: no retry until it is older.
        self.assertFalse(
            await self.broker.release_runner_resolutions(self.runner)
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE secrets.resolutions SET revocation_attempted_at ='
                " NOW() - INTERVAL '5 minutes' WHERE id = %s",
                (resolution_id,),
            )
        self.assertTrue(
            await self.broker.release_runner_resolutions(self.runner)
        )
        with self.assertRaises(providers.BrokerError):
            await self.broker.materialize(
                self.executor(), self.materialize_request(unused.handle)
            )

    async def test_fencing_during_a_slow_provider_call(self) -> None:
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        started = asyncio.Event()
        proceed = asyncio.Event()
        resolve = self.fake.resolve

        async def slow(*args: object, **kwargs: object) -> providers.Material:
            started.set()
            await proceed.wait()
            return await resolve(*args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(self.fake, 'resolve', slow):
            call = asyncio.create_task(
                self.broker.materialize(
                    self.executor(), self.materialize_request(created.handle)
                )
            )
            await started.wait()
            # In flight: the chain must stay fenced.
            self.assertFalse(
                await self.broker.release_runner_resolutions(self.runner)
            )
            proceed.set()
            with self.assertRaises(providers.BrokerError) as ctx:
                await call
        self.assertEqual(ctx.exception.reason, 'resolution_released')
        # The lease issued after the release is kept on the row and
        # revoked.
        self.assertEqual(len(self.fake.revoked), 1)
        self.assertEqual(self.fake.leases, set())
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertEqual(
            (row['state'], row['revocation_state']), ('released', 'succeeded')
        )
        self.assertIsNotNone(row['lease_id'])
        self.assertIsNone(row['materializing_since'])
        self.assertTrue(
            await self.broker.release_runner_resolutions(self.runner)
        )

    async def _rejected_during_provider_call(
        self, statement: str
    ) -> uuid.UUID:
        """Run ``statement`` (one ``%s``: the id) while the provider
        issues a lease; the resolution itself stays ``active``. Return
        the resolution id."""
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        resolve = self.fake.resolve
        target = self.runner if 'harness' in statement else self.task_id

        async def changing(
            *args: object, **kwargs: object
        ) -> providers.Material:
            async with self.pool.connection() as conn:
                await conn.execute(statement, (target,))  # type: ignore[arg-type]
            return await resolve(*args, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch.object(self.fake, 'resolve', changing),
            self.assertRaises(providers.BrokerError) as ctx,
        ):
            await self.broker.materialize(
                self.executor(), self.materialize_request(created.handle)
            )
        self.assertEqual(ctx.exception.reason, 'resolution_released')
        # No material. The lease issued in the call is kept on the row,
        # so the sweep can retry a failed revocation.
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        self.assertIsNotNone(row['lease_id'])
        self.assertIsNone(row['handle_hash'])
        return created.resolution_id

    async def _change_during_provider_call(self, statement: str) -> None:
        """As :meth:`_rejected_during_provider_call`; the lease is
        revoked at once."""
        resolution_id = await self._rejected_during_provider_call(statement)
        self.assertEqual(len(self.fake.revoked), 1)
        self.assertEqual(self.fake.leases, set())
        row = await self.broker.get(resolution_id)
        assert row is not None
        self.assertEqual(row['revocation_state'], 'succeeded')

    async def test_sweep_retries_a_rejected_lease(self) -> None:
        self.fake.fail_revoke = True
        resolution_id = await self._rejected_during_provider_call(
            "UPDATE tickets.tickets SET status = 'closed' WHERE id = %s"
        )
        row = await self.broker.get(resolution_id)
        assert row is not None
        self.assertEqual(row['revocation_state'], 'failed')
        self.assertEqual(len(self.fake.leases), 1)
        self.fake.fail_revoke = False
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE secrets.resolutions SET revocation_attempted_at ='
                " NOW() - INTERVAL '5 minutes' WHERE id = %s",
                (resolution_id,),
            )
        await self.broker.sweep()
        row = await self.broker.get(resolution_id)
        assert row is not None
        self.assertEqual(row['revocation_state'], 'succeeded')
        self.assertEqual(self.fake.leases, set())

    async def _race_finish(
        self,
        release: abc.Callable[[typing.Any], abc.Awaitable[object]],
        state: str,
    ) -> None:
        """Run ``release`` (it gets the rejected row) between the commit
        of _finish and its revocation: only _finish revokes the lease."""
        revoke = self.broker._revoke

        async def racing(row: typing.Any, actor: str = 'system') -> bool:
            if row['state'] == 'active':
                await release(row)
            return await revoke(row, actor)

        with mock.patch.object(self.broker, '_revoke', racing):
            resolution_id = await self._rejected_during_provider_call(
                "UPDATE tickets.tickets SET status = 'closed' WHERE id = %s"
            )
        self.assertEqual(len(self.fake.revoked), 1)
        row = await self.broker.get(resolution_id)
        assert row is not None
        self.assertEqual(
            (row['state'], row['revocation_state']), (state, 'succeeded')
        )

    async def test_close_hook_skips_a_lease_finish_revokes(self) -> None:
        task = {'id': self.task_id}
        await self._race_finish(
            lambda _row: self.broker.release_task_resolutions(task),
            'released',
        )

    async def test_release_skips_a_lease_finish_revokes(self) -> None:
        await self._race_finish(
            lambda row: self.broker.release(
                row['id'], reason='child_exited', actor='runner:x'
            ),
            'released',
        )

    async def test_fencer_skips_a_lease_finish_revokes(self) -> None:
        fenced: list[bool] = []

        async def fence(_row: typing.Any) -> None:
            fenced.append(
                await self.broker.release_runner_resolutions(self.runner)
            )

        await self._race_finish(fence, 'released')
        # _finish owns the revocation: the fencer is not complete yet.
        self.assertEqual(fenced, [False])

    async def test_sweep_skips_a_lease_finish_revokes(self) -> None:
        await self._race_finish(lambda _row: self.broker.sweep(), 'released')

    async def test_expiry_skips_a_lease_finish_revokes(self) -> None:
        async def expire_and_sweep(_row: typing.Any) -> None:
            async with self.pool.connection() as conn:
                await conn.execute(
                    'UPDATE secrets.resolutions'
                    " SET expires_at = NOW() - INTERVAL '5 minutes'"
                    ' WHERE task_id = %s',
                    (self.task_id,),
                )
            await self.broker.sweep()

        await self._race_finish(expire_and_sweep, 'expired')

    async def test_sweep_revokes_a_stale_rejected_lease_once(self) -> None:
        # The process stopped after _finish saved the rejected lease: the
        # row is still active and pending, with an old attempt time.
        async def stopped(row: typing.Any, actor: str = 'system') -> bool:
            return False

        with mock.patch.object(self.broker, '_revoke', stopped):
            resolution_id = await self._rejected_during_provider_call(
                "UPDATE tickets.tickets SET status = 'closed' WHERE id = %s"
            )
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE secrets.resolutions SET state = 'active',"
                " revocation_attempted_at = NOW() - INTERVAL '5 minutes'"
                ' WHERE id = %s',
                (resolution_id,),
            )
        await self.broker.sweep()
        self.assertEqual(len(self.fake.revoked), 1)
        row = await self.broker.get(resolution_id)
        assert row is not None
        self.assertEqual(
            (row['state'], row['revocation_state']), ('released', 'succeeded')
        )

    async def test_task_closed_during_a_provider_call(self) -> None:
        # As if the close hook failed: the resolution is still active.
        await self._change_during_provider_call(
            "UPDATE tickets.tickets SET status = 'closed' WHERE id = %s"
        )

    async def test_task_handed_to_a_person_during_a_provider_call(
        self,
    ) -> None:
        # The handoff committed; its release hook has not run yet.
        await self._change_during_provider_call(
            "UPDATE tickets.tickets SET assignee_kind = 'person',"
            " assignee = 'someone', agent_id = NULL, agent_version = NULL,"
            " service_account_id = NULL, status = 'needs_review'"
            ' WHERE id = %s'
        )

    async def test_task_given_to_another_agent_during_a_provider_call(
        self,
    ) -> None:
        await self._change_during_provider_call(
            "UPDATE tickets.tickets SET agent_id = 'other-agent' WHERE id = %s"
        )

    async def test_task_handed_back_during_a_provider_call(self) -> None:
        # Away and back to the same agent: a new period.
        await self._change_during_provider_call(
            'UPDATE tickets.tickets SET period_started_at = NOW()'
            ' WHERE id = %s'
        )

    async def test_project_added_during_a_provider_call(self) -> None:
        await self._change_during_provider_call(
            'INSERT INTO tickets.ticket_projects (organization_id,'
            ' ticket_id, project_id, project_slug, added_by_kind, added_by)'
            " SELECT organization_id, id, 'proj-late', 'late', 'human', 'test'"
            ' FROM tickets.tickets WHERE id = %s'
        )

    async def test_runner_fenced_during_a_provider_call(self) -> None:
        # The lease sweep fenced the runner; the fencer has not run yet.
        await self._change_during_provider_call(
            "UPDATE harness.runners SET state = 'fenced' WHERE id = %s"
        )

    async def test_unsaved_lease_is_revoked_at_once(self) -> None:
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        with (
            mock.patch.object(
                encryption, 'encrypt_token', side_effect=RuntimeError
            ),
            self.assertRaises(providers.BrokerError) as ctx,
        ):
            await self.broker.materialize(
                self.executor(), self.materialize_request(created.handle)
            )
        self.assertEqual(ctx.exception.reason, 'lease_not_saved')
        self.assertEqual(len(self.fake.revoked), 1)
        self.assertEqual(self.fake.leases, set())


class NoLeakTestCase(secret_support.SecretCase):
    async def test_no_material_or_handle_in_logs_rows_or_audit(self) -> None:
        await self.store.update(
            'bindings',
            self.org,
            self.binding['id'],
            {'credential_class': 'dynamic'},
        )
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger('imbi').debug('capture start')
            created = await self.broker.create_resolution(
                self.context(), self.request(idempotency_key='k')
            )
            result = await self.broker.materialize(
                self.executor(), self.materialize_request(created.handle)
            )
            self.fake.fail_revoke = True
            await self.broker.release(
                created.resolution_id, reason='done', actor='runner:x'
            )
            self.fake.unavailable = True
            failing = await self.broker.create_resolution(
                self.context(), self.request()
            )
            with self.assertRaises(providers.BrokerError):
                await self.broker.materialize(
                    self.executor(), self.materialize_request(failing.handle)
                )
            # A provider bug whose message holds the value: logged by
            # type only.
            self.fake.unavailable = False
            crashing = await self.broker.create_resolution(
                self.context(), self.request()
            )
            with (
                mock.patch.object(
                    self.fake,
                    'resolve',
                    side_effect=RuntimeError(f'boom {MATERIAL}'),
                ),
                self.assertRaises(providers.BrokerError) as ctx,
            ):
                await self.broker.materialize(
                    self.executor(), self.materialize_request(crashing.handle)
                )
            self.assertIsNone(ctx.exception.__cause__)
            self.assertNotIn(MATERIAL, str(ctx.exception))
        self.assertIn('Provider fake failed: RuntimeError', logs.output[-1])
        self.assertEqual(result.material, MATERIAL)
        row = await self.broker.get(created.resolution_id)
        assert row is not None
        lease_id = encryption.decrypt_token(row['lease_id'])
        secrets = (MATERIAL, created.handle, failing.handle, lease_id)

        text = '\n'.join(logs.output)
        for value in secrets:
            self.assertNotIn(value, text)

        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT row_to_json(r)::TEXT FROM secrets.resolutions AS r'
                ' WHERE organization_id = %s'
                ' UNION ALL SELECT row_to_json(n)::TEXT'
                ' FROM secrets.nonces AS n JOIN secrets.resolutions AS r'
                ' ON r.id = n.resolution_id WHERE r.organization_id = %s'
                ' UNION ALL SELECT row_to_json(b)::TEXT'
                ' FROM secrets.bindings AS b WHERE organization_id = %s'
                ' UNION ALL SELECT row_to_json(p)::TEXT'
                ' FROM secrets.providers AS p WHERE organization_id = %s'
                ' UNION ALL SELECT row_to_json(e)::TEXT'
                ' FROM tickets.events AS e JOIN tickets.tickets'
                ' AS t ON t.id = e.ticket_id WHERE t.organization_id = %s',
                (self.org,) * 5,
            )
            stored = '\n'.join(r[0] for r in await cur.fetchall())
        for value in secrets:
            self.assertNotIn(value, stored)

        published = orjson.dumps(
            [e.model_dump(mode='json') for e in await self.audit_events()]
        ).decode()
        for value in secrets:
            self.assertNotIn(value, published)


class AuditOutboxTestCase(secret_support.SecretCase):
    async def outbox_ids(self) -> list[str]:
        return [e.event_id for e in await self.audit_events()]

    async def test_iggy_down_keeps_the_rows(self) -> None:
        await self.broker.create_resolution(self.context(), self.request())
        pending = await self.outbox_ids()
        self.assertEqual(len(pending), 1)
        with (
            mock.patch.object(
                audit.iggy, 'publish', side_effect=ConnectionError('down')
            ),
            self.assertRaises(ConnectionError),
        ):
            await self.broker.flush_audit()
        self.assertEqual(await self.outbox_ids(), pending)
        self.assertEqual(self.published, [])

    async def test_hung_publish_times_out_and_keeps_the_rows(self) -> None:
        await self.broker.create_resolution(self.context(), self.request())
        pending = await self.outbox_ids()

        async def hang(*_: object, **__: object) -> None:
            await asyncio.sleep(60)

        with (
            mock.patch.object(audit, 'PUBLISH_TIMEOUT_SECONDS', 0.05),
            mock.patch.object(audit.iggy, 'publish', side_effect=hang),
            self.assertRaises(TimeoutError),
        ):
            await self.broker.flush_audit()
        self.assertEqual(await self.outbox_ids(), pending)
        # The locks are gone: the next flush publishes the rows.
        await self.broker.flush_audit()
        self.assertEqual(await self.outbox_ids(), [])

    async def test_iggy_up_publishes_each_row_once(self) -> None:
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        await self.broker.release(
            created.resolution_id, reason='done', actor='runner:x'
        )
        pending = await self.outbox_ids()
        self.assertEqual(len(pending), 2)
        # Two instances flush at the same time.
        await asyncio.gather(
            self.broker.flush_audit(), self.broker.flush_audit()
        )
        self.assertEqual(await self.outbox_ids(), [])
        mine = [e for e in self.published if e.organization_id == self.org]
        self.assertEqual([e.event_id for e in mine], pending)
        self.assertEqual(
            [e.type for e in mine],
            ['secret_resolution_allowed', 'secret_resolution_released'],
        )
        await self.broker.flush_audit()
        self.assertEqual(
            len([e for e in self.published if e.organization_id == self.org]),
            2,
        )

    async def test_event_commits_with_its_operation(self) -> None:
        with (
            mock.patch.object(
                audit, 'write', side_effect=RuntimeError('outbox down')
            ),
            self.assertRaises(RuntimeError),
        ):
            await self.broker.create_resolution(self.context(), self.request())
        # The audit row is in the transaction of the resolution, so
        # neither is saved.
        self.assertEqual(
            await self.store.resolutions(
                self.org, state=None, task_id=None, limit=10
            ),
            [],
        )


class RemoveAgentTestCase(secret_support.SecretCase):
    async def test_strips_the_agent_and_deletes_empty_grants(self) -> None:
        shared = await self.add_grant(
            [self.binding['id']], agent_ids=[self.agent, 'other']
        )
        # Controls: another agent's grant, and this agent in another org.
        unrelated = await self.add_grant(
            [self.binding['id']], agent_ids=['other']
        )
        other_org = f'{self.org}-other'
        self.addAsyncCleanup(self.drop_org_grants, other_org)
        foreign = await self.store.create(
            'grants',
            other_org,
            {
                'agent_ids': [self.agent],
                'project_ids': [self.project],
                'binding_ids': [],
                'purposes': ['github_write'],
                'delivery_modes': ['environment'],
                'max_ttl_seconds': 900,
                'created_by': 'test',
            },
        )
        await self.store.remove_agent(self.org, self.agent, 'admin')
        self.assertEqual(
            await self.store.get('grants', self.org, unrelated['id']),
            unrelated,
        )
        self.assertEqual(
            await self.store.get('grants', other_org, foreign['id']),
            foreign,
        )
        # setUp's grant has only this agent, so it goes.
        self.assertIsNone(
            await self.store.get('grants', self.org, self.grant['id'])
        )
        kept = await self.store.get('grants', self.org, shared['id'])
        assert kept is not None
        self.assertEqual(kept['agent_ids'], ['other'])
        events = {
            e.grant_id: (e.type, e.agent_id, e.actor)
            for e in await self.audit_events()
        }
        self.assertEqual(
            events,
            {
                str(self.grant['id']): (
                    'secret_grant_deleted',
                    self.agent,
                    'admin',
                ),
                str(shared['id']): (
                    'secret_grant_updated',
                    self.agent,
                    'admin',
                ),
            },
        )
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT count(*) FROM secrets.audit_outbox'
                " WHERE event->>'organization_id' = %s",
                (other_org,),
            )
            self.assertEqual(await cur.fetchone(), (0,))

    async def drop_org_grants(self, organization_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM secrets.grants WHERE organization_id = %s',
                (organization_id,),
            )


class RemoveProjectTestCase(secret_support.SecretCase):
    async def test_never_widens_a_grant(self) -> None:
        shared = await self.add_grant(
            [self.binding['id']], project_ids=[self.project, 'other']
        )
        any_project = await self.add_grant(
            [self.binding['id']], project_ids=[]
        )
        await self.store.remove_project(self.org, self.project, 'admin')
        # setUp's grant had only this project. Empty would mean "every
        # project", so it is deleted instead.
        self.assertIsNone(
            await self.store.get('grants', self.org, self.grant['id'])
        )
        kept = await self.store.get('grants', self.org, shared['id'])
        assert kept is not None
        self.assertEqual(kept['project_ids'], ['other'])
        untouched = await self.store.get('grants', self.org, any_project['id'])
        assert untouched is not None
        self.assertEqual(untouched['project_ids'], [])
        self.assertEqual(
            {
                e.grant_id: (e.type, e.project_id)
                for e in await self.audit_events()
            },
            {
                str(self.grant['id']): ('secret_grant_deleted', self.project),
                str(shared['id']): ('secret_grant_updated', self.project),
            },
        )


class TaskEventTestCase(secret_support.SecretCase):
    async def test_each_step_writes_a_task_event(self) -> None:
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        await self.broker.materialize(
            self.executor(), self.materialize_request(created.handle)
        )
        await self.broker.release(
            created.resolution_id,
            reason='done',
            actor=f'runner:{self.runner}',
        )
        with self.assertRaises(providers.BrokerError):
            await self.broker.create_resolution(
                self.context(), self.request(purpose='deploy')
            )
        events = await self.task_events()
        self.assertEqual(
            [(e['action'], e['result']) for e in events],
            [
                ('created', 'succeeded'),
                ('materialized', 'succeeded'),
                ('released', 'succeeded'),
                ('created', 'denied'),
            ],
        )
        for event in events:
            self.assertEqual(
                event['reference'], 'secret://production/github/token'
            )
            self.assertEqual(event['actor_kind'], 'agent')
        self.assertEqual(
            [e['resolution_id'] for e in events],
            [str(created.resolution_id)] * 3 + [None],
        )
        self.assertEqual(events[0]['purpose'], 'github_write')
        self.assertEqual(events[3]['purpose'], 'deploy')
        self.assertEqual(events[3]['reason'], 'no_grant')
        text = orjson.dumps(events).decode()
        self.assertNotIn(MATERIAL, text)
        self.assertNotIn(created.handle, text)
        # Each event goes to the task log after its commit.
        self.assertEqual(self.task_log.await_count, 4)

    async def test_sweep_and_fencing_releases_write_task_events(
        self,
    ) -> None:
        await self.broker.create_resolution(self.context(), self.request())
        other_task = await self.add_task()
        await self.broker.create_resolution(
            self.context(task_id=other_task), self.request()
        )
        self.assertTrue(
            await self.broker.release_runner_resolutions(self.runner)
        )
        for task_id in (self.task_id, other_task):
            events = await self.task_events(task_id)
            self.assertEqual(
                [(e['action'], e['actor_kind']) for e in events],
                [('created', 'agent'), ('released', 'system')],
            )

    async def test_archived_task_gets_no_event(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET log_archived_at = NOW()'
                ' WHERE id = %s',
                (self.task_id,),
            )
        created = await self.broker.create_resolution(
            self.context(), self.request()
        )
        self.assertIsNotNone(created.resolution_id)
        self.assertEqual(await self.task_events(), [])


class LifespanTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_registers_the_fencer_and_the_change_hook(self) -> None:
        async with (
            tickets.store_lifespan(),
            secret_broker.store_lifespan(),
        ):
            service = secret_broker.get_broker()
            self.assertIn(service.release_runner_resolutions, sweeper._fencers)
            self.assertIn(service.ticket_changed, task_store._change_hooks)
        self.assertNotIn(service.release_runner_resolutions, sweeper._fencers)
        self.assertNotIn(service.ticket_changed, task_store._change_hooks)

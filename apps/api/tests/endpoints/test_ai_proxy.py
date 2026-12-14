"""``POST /ai/v1/messages``: model calls of the assistant and the Slack
bot through imbi-api (#1046)."""

import collections.abc
import decimal
import json
import os
import typing
import unittest
from unittest import mock

import httpx

from apps.api.tests.endpoints import test_ai_providers as provider_tests
from imbi.api import model_calls, models, settings
from imbi.api.auth import permissions
from imbi.api.endpoints import ai_proxy
from imbi.api.secret_broker import identity
from imbi.common import models as common_models
from imbi.common.llm import drivers
from imbi.common.llm import resolve as llm_resolve
from imbi.common.llm.discovery import OAUTH_BETA

ORG, ORG_ID = provider_tests.ORG, provider_tests.ORG_ID
#: Before a test replaces it.
_REAL_HTTP_CLIENT = drivers.http_client
URL = '/ai/v1/messages'
BODY = {
    'model': 'claude-from-the-client',
    'max_tokens': 10,
    'messages': [{'role': 'user', 'content': 'hi'}],
    'tools': [{'name': 't', 'input_schema': {'type': 'object'}}],
    'system': 'sys',
}
MESSAGE = {
    'id': 'msg_1',
    'type': 'message',
    'role': 'assistant',
    'content': [{'type': 'text', 'text': 'hello'}],
    'stop_reason': 'end_turn',
    'usage': {'input_tokens': 1000, 'output_tokens': 100},
}
STREAM = (
    b'event: message_start\n'
    b'data: {"type":"message_start","message":{"id":"msg_1","usage":'
    b'{"input_tokens":1000,"output_tokens":1,'
    b'"cache_read_input_tokens":2000}}}\n\n'
    b'event: content_block_delta\n'
    b'data: {"type":"content_block_delta","index":0,'
    b'"delta":{"type":"text_delta","text":"hel"}}\n\n'
    b'event: message_delta\n'
    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
    b'"usage":{"output_tokens":100}}\n\n'
    b'event: message_stop\n'
    b'data: {"type":"message_stop"}\n\n'
)


def ai_model(**provider: typing.Any) -> common_models.AIModel:
    org = common_models.Organization(id=ORG_ID, name='Acme', slug=ORG)
    return common_models.AIModel(
        id='aim-1',
        name='Opus',
        slug='opus',
        model_id='claude-opus-5-5',
        organization=org,
        provider=common_models.AIProvider(
            id='prv-1',
            name='Anthropic',
            slug='anthropic',
            driver='anthropic',
            organization=org,
            **{'credentials_encrypted': 'enc:sk-stored', **provider},
        ),
        input_cost_per_million=decimal.Decimal(3),
        output_cost_per_million=decimal.Decimal(15),
        cache_read_cost_per_million=decimal.Decimal('0.3'),
    )


class ProxyTestCase(provider_tests.AIProviderTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.auth_context = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug='imbi-assistant', display_name='Imbi Assistant'
            ),
            auth_method='api_key',
            permissions={'ai_provider:token'},
        )
        self.caller = {'id': ORG_ID, 'slack': False, 'admin': False}
        # The configured models of the services, as imbi-api reads them.
        configured = mock.patch.object(
            settings,
            'get_ai_providers',
            return_value=settings.AIProviders.model_construct(
                api='',
                assistant='',
                slackbot='',
                assistant_model='claude-from-the-client',
                slackbot_model='claude-slack',
            ),
        )
        configured.start()
        self.addCleanup(configured.stop)
        self.route((ai_proxy._CALLER_QUERY, [self.caller]))
        self.calls = mock.AsyncMock()
        self.calls.start.return_value = ({'id': 'call-1'}, True)
        self.test_app.dependency_overrides[model_calls._inject_store] = (
            lambda: self.calls
        )
        self.resolver = mock.AsyncMock(
            return_value=llm_resolve.ResolvedModel('explicit', ai_model())
        )
        for target, name, value in (
            (ai_proxy.llm_resolve, 'resolve_model', self.resolver),
            (
                ai_proxy.model_generate,
                'decrypt_config_value',
                lambda value: value and value.removeprefix('enc:'),
            ),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The provider: each request it gets, and its answer.
        self.sent: list[httpx.Request] = []
        self.answer = httpx.Response(200, json=MESSAGE)
        # The shared client of the vendor hosts (the app lifespan does
        # not run in a test).
        self.test_app.dependency_overrides[ai_proxy._inject_vendor_client] = (
            lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: self._provider(request)
                )
            )
        )
        # ANTHROPIC_API_KEY is read again in each test.
        settings.clear_caches()
        self.addCleanup(settings.clear_caches)

    def _provider(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return self.answer

    def post(
        self,
        body: dict[str, typing.Any] | None = None,
        ai_model_id: str | None = 'aim-1',
        user: str | None = 'ada@example.com',
        org: str | None = ORG,
    ) -> httpx.Response:
        headers = {
            'Authorization': 'Bearer ik_service',
            'x-api-key': 'sk-from-the-client',
            'anthropic-version': '2023-06-01',
        }
        for name, value in (
            ('X-Imbi-User', user),
            ('X-Imbi-Org', org),
            ('X-Imbi-AI-Model', ai_model_id),
        ):
            if value is not None:
                headers[name] = value
        return self.client.post(URL, json=body or BODY, headers=headers)

    def _with(self, reason: str) -> None:
        self.resolver.side_effect = llm_resolve.ModelUnusable(
            typing.cast('llm_resolve.Reason', reason), 'opus', 'no'
        )


class AccessTestCase(ProxyTestCase):
    def test_only_the_assistant_and_the_slack_bot(self) -> None:
        for slug in ('imbi-gateway', 'imbi-workflows', 'acme-deploy-bot'):
            with self.subTest(slug=slug):
                self.auth_context.service_account = models.ServiceAccount(
                    slug=slug, display_name=slug
                )
                self.assertEqual(self.post().status_code, 404)
        # A user (even an admin) is not a service.
        self.auth_context = permissions.AuthContext(
            user=self.user, auth_method='jwt'
        )
        self.assertEqual(self.post().status_code, 404)
        self.assertEqual(self.sent, [])

    def test_needs_the_permission(self) -> None:
        self.auth_context.permissions = set()
        self.assertEqual(self.post().status_code, 403)

    def test_needs_the_user_and_the_organization(self) -> None:
        self.assertEqual(self.post(user=None).status_code, 422)
        self.assertEqual(self.post(org=None).status_code, 422)
        self.assertEqual(self.sent, [])

    def test_the_user_must_be_a_member(self) -> None:
        router = self.route()
        self.assertEqual(self.post().status_code, 403)
        self.assertEqual(
            router.params_for(ai_proxy._CALLER_QUERY),
            {'email': 'ada@example.com', 'org': ORG},
        )
        self.assertEqual(self.sent, [])

    def test_the_slack_bot_needs_a_slack_workspace(self) -> None:
        # The organization of its Slack workspace only (#1027).
        self.auth_context.service_account = models.ServiceAccount(
            slug='imbi-slackbot', display_name='Imbi Slackbot'
        )
        self.assertEqual(self.post().status_code, 403)
        self.caller['slack'] = True
        self.assertEqual(self.post().status_code, 200)

    def test_not_in_the_openapi_document(self) -> None:
        self.assertNotIn(URL, self.test_app.openapi()['paths'])


class ModelTestCase(ProxyTestCase):
    def test_model_by_catalog_id(self) -> None:
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), MESSAGE)
        self.resolver.assert_awaited_once_with(
            mock.ANY,
            [ORG_ID],
            ai_model_id='aim-1',
            model_id=None,
            email='ada@example.com',
            admin=False,
            drivers=('anthropic',),
        )
        (request,) = self.sent
        self.assertEqual(
            str(request.url), 'https://api.anthropic.com/v1/messages'
        )
        # The stored key of the provider, never a credential of the
        # client.
        self.assertEqual(request.headers['x-api-key'], 'sk-stored')
        self.assertNotIn('authorization', request.headers)
        self.assertEqual(request.headers['anthropic-version'], '2023-06-01')
        sent = json.loads(request.content)
        # The vendor id of the catalog row replaces the client's model.
        self.assertEqual(sent, {**BODY, 'model': 'claude-opus-5-5'})

    def test_an_admin_may_use_a_restricted_model(self) -> None:
        self.caller['admin'] = True
        self.post()
        self.assertTrue(self.resolver.await_args.kwargs['admin'])

    def test_model_by_vendor_id(self) -> None:
        # A conversation from before #1063.
        self.assertEqual(
            self.post({**BODY, 'model': 'claude-opus-5-5'}, None).status_code,
            200,
        )
        self.assertEqual(
            self.resolver.await_args.kwargs,
            {
                'ai_model_id': None,
                'model_id': 'claude-opus-5-5',
                'email': 'ada@example.com',
                'admin': False,
                'drivers': ('anthropic',),
            },
        )

    @mock.patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-env'})
    def test_environment_level(self) -> None:
        # No catalog model has the vendor id: the key of imbi-api, with
        # the model of the request.
        self._with('not_found')
        response = self.post(ai_model_id=None)
        self.assertEqual(response.status_code, 200, response.text)
        (request,) = self.sent
        self.assertEqual(request.headers['x-api-key'], 'sk-env')
        self.assertEqual(
            json.loads(request.content)['model'], 'claude-from-the-client'
        )
        row = self.calls.start.await_args.args[0]
        self.assertIsNone(row['ai_model_id'])
        self.assertIsNone(self.calls.finish.await_args.kwargs['cost_usd'])

    @mock.patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-env'})
    def test_environment_level_is_the_configured_model_only(self) -> None:
        # imbi-api's key never pays for another model that a service
        # names (ADR 0018).
        self._with('not_found')
        response = self.post(
            {**BODY, 'model': 'claude-other'}, ai_model_id=None
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn('model_not_allowed', response.text)
        self.assertEqual(self.sent, [])

    @mock.patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-env'})
    def test_environment_level_of_the_slack_bot(self) -> None:
        # The Slack bot gets its own configured model only.
        self.auth_context.service_account = models.ServiceAccount(
            slug='imbi-slackbot', display_name='Imbi Slackbot'
        )
        self.caller['slack'] = True
        self._with('not_found')
        for model, status in (
            ('claude-from-the-client', 403),
            ('claude-slack', 200),
        ):
            with self.subTest(model=model):
                response = self.post(
                    {**BODY, 'model': model}, ai_model_id=None
                )
                self.assertEqual(response.status_code, status)
        (request,) = self.sent
        self.assertEqual(json.loads(request.content)['model'], 'claude-slack')
        self.assertEqual(request.headers['x-api-key'], 'sk-env')

    @mock.patch.dict(os.environ, {}, clear=True)
    def test_environment_level_without_a_key(self) -> None:
        self._with('not_found')
        response = self.post(ai_model_id=None)
        self.assertEqual(response.status_code, 422)
        self.assertIn('provider_credentials_unavailable', response.text)
        self.assertEqual(self.sent, [])

    def test_a_missing_catalog_row_is_not_the_environment_level(
        self,
    ) -> None:
        # A stored row that is gone: no other model is used (#1063).
        self._with('not_found')
        self.assertEqual(self.post().status_code, 422)
        self.assertEqual(self.sent, [])

    def test_resolver_errors(self) -> None:
        for reason, status in (
            ('not_allowed', 403),
            ('spend_cap', 422),
            ('disabled', 422),
            ('provider_disabled', 422),
            ('unsupported_driver', 422),
        ):
            with self.subTest(reason=reason):
                self._with(reason)
                self.assertEqual(self.post().status_code, status)
        self.assertEqual(self.sent, [])
        self.calls.start.assert_not_awaited()

    def test_a_custom_base_url_is_pinned(self) -> None:
        # The address of an admin's base URL is checked when the client
        # connects: a private address is refused (SSRF).
        self.resolver.return_value = llm_resolve.ResolvedModel(
            'explicit', ai_model(base_url='https://127.0.0.1:9')
        )
        with (
            mock.patch.object(
                ai_proxy.drivers,
                'http_client',
                mock.Mock(side_effect=_REAL_HTTP_CLIENT),
            ) as http_client,
            mock.patch.dict(os.environ, {drivers.ALLOW_PRIVATE_ENV: ''}),
        ):
            response = self.post()
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('Refused the AI provider address', response.text)
        self.assertEqual(
            http_client.call_args.kwargs['url'], 'https://127.0.0.1:9'
        )
        self.assertEqual(self.calls.finish.await_args.args[1:], ('failed',))


class RelayTestCase(ProxyTestCase):
    def test_json_answer_and_spend(self) -> None:
        response = self.post()
        self.assertEqual(response.status_code, 200)
        row = self.calls.start.await_args.args[0]
        self.assertEqual(row['ai_model_id'], 'aim-1')
        self.assertEqual(row['model_id'], 'claude-opus-5-5')
        self.assertEqual(row['organization_id'], ORG_ID)
        self.assertEqual(row['principal'], 'ada@example.com')
        self.assertEqual(row['origin'], 'imbi-assistant')
        # The conversation is not copied into the call row.
        self.assertEqual((row['system'], row['messages']), ('', []))
        call_id, status = self.calls.finish.await_args.args
        self.assertEqual((call_id, status), ('call-1', 'succeeded'))
        kwargs = self.calls.finish.await_args.kwargs
        self.assertEqual(kwargs['usage'], MESSAGE['usage'])
        # 1000 * 3 / 1M + 100 * 15 / 1M
        self.assertEqual(kwargs['cost_usd'], decimal.Decimal('0.004500'))

    def test_stream_is_relayed_unchanged(self) -> None:
        self.answer = httpx.Response(
            200,
            content=STREAM,
            headers={
                'content-type': 'text/event-stream',
                'request-id': 'req_1',
            },
        )
        response = self.post({**BODY, 'stream': True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, STREAM)
        self.assertTrue(
            response.headers['content-type'].startswith('text/event-stream')
        )
        self.assertEqual(response.headers['request-id'], 'req_1')
        self.assertTrue(json.loads(self.sent[0].content)['stream'])
        _call_id, status = self.calls.finish.await_args.args
        self.assertEqual(status, 'succeeded')
        kwargs = self.calls.finish.await_args.kwargs
        # From message_start, then the output count of message_delta.
        self.assertEqual(
            kwargs['usage'],
            {
                'input_tokens': 1000,
                'output_tokens': 100,
                'cache_read_input_tokens': 2000,
            },
        )
        # 0.0045 + 2000 * 0.3 / 1M
        self.assertEqual(kwargs['cost_usd'], decimal.Decimal('0.005100'))
        self.assertEqual(kwargs['provider_request_id'], 'req_1')

    def test_an_incomplete_stream_is_outcome_unknown(self) -> None:
        self.answer = httpx.Response(
            200,
            content=STREAM.split(b'event: message_stop')[0],
            headers={'content-type': 'text/event-stream'},
        )
        self.post({**BODY, 'stream': True})
        _call_id, status = self.calls.finish.await_args.args
        self.assertEqual(status, 'outcome_unknown')
        # The spend of a partial stream still counts.
        self.assertIsNotNone(self.calls.finish.await_args.kwargs['cost_usd'])

    def test_a_provider_error_passes_through(self) -> None:
        error = {
            'type': 'error',
            'error': {'type': 'rate_limit_error', 'message': 'slow down'},
        }
        self.answer = httpx.Response(
            429, json=error, headers={'retry-after': '7'}
        )
        for stream in (False, True):
            with self.subTest(stream=stream):
                response = self.post({**BODY, 'stream': stream})
                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.json(), error)
                self.assertEqual(response.headers['retry-after'], '7')
                _call_id, status = self.calls.finish.await_args.args
                self.assertEqual(status, 'failed')

    def test_a_failed_spend_write_keeps_the_answer(self) -> None:
        # The provider completed the call; a retriable error would make
        # the SDK call the provider again.
        self.calls.finish.side_effect = RuntimeError('database down')
        with self.assertLogs(ai_proxy.LOGGER, 'ERROR'):
            response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), MESSAGE)
        self.assertEqual(len(self.sent), 1)

    def test_a_failed_spend_write_completes_the_stream(self) -> None:
        self.answer = httpx.Response(
            200, content=STREAM, headers={'content-type': 'text/event-stream'}
        )
        self.calls.finish.side_effect = RuntimeError('database down')
        with self.assertLogs(ai_proxy.LOGGER, 'ERROR'):
            response = self.post({**BODY, 'stream': True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, STREAM)
        self.assertEqual(len(self.sent), 1)

    def test_a_failed_body_read_finishes_the_call(self) -> None:
        # The provider sent the headers, then the body read failed: the
        # call is not left running.
        self.answer = httpx.Response(200, stream=_BrokenStream())
        response = self.post()
        self.assertEqual(response.status_code, 502)
        _call_id, status = self.calls.finish.await_args.args
        self.assertEqual(status, 'outcome_unknown')

    def test_an_unreachable_provider_is_502(self) -> None:
        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError('down', request=request)

        self._provider = down  # type: ignore[method-assign]
        response = self.post()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['type'], 'error')


class _BrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> collections.abc.AsyncIterator[bytes]:
        raise httpx.ReadTimeout('slow')
        yield b''  # pragma: no cover


class RelayDisconnectTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_usage_of_the_last_chunk_counts(self) -> None:
        # The client disconnects after it gets the only chunk; the usage
        # of that chunk is read before it is sent.
        finish = mock.AsyncMock()
        relay = ai_proxy._relay(
            httpx.Response(200, content=STREAM), None, finish
        )
        self.assertEqual(await anext(relay), STREAM)
        await relay.aclose()
        usage, status = finish.await_args.args
        self.assertEqual(status, 'succeeded')
        self.assertEqual(usage['input_tokens'], 1000)
        self.assertEqual(usage['output_tokens'], 100)


class WorkloadIdentityTestCase(ProxyTestCase):
    def test_a_refused_token_is_renewed_one_time(self) -> None:
        exchanger = identity.FakeExchanger()
        patcher = mock.patch.dict(
            identity.EXCHANGERS, {'anthropic': exchanger}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_store.identity_source.return_value = provider_tests.SOURCE
        self.resolver.return_value = llm_resolve.ResolvedModel(
            'explicit',
            ai_model(
                credentials_encrypted=None,
                workload_identity=provider_tests.WIF,
            ),
        )
        answers = [httpx.Response(401), httpx.Response(200, json=MESSAGE)]
        self._provider = lambda request: (  # type: ignore[method-assign]
            self.sent.append(request) or answers.pop(0)
        )
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        first, second = self.sent
        self.assertNotEqual(
            first.headers['authorization'], second.headers['authorization']
        )
        self.assertTrue(second.headers['authorization'].startswith('Bearer '))
        self.assertIn(OAUTH_BETA, second.headers['anthropic-beta'])
        self.assertNotIn('x-api-key', second.headers)


class DecideTestCase(ProxyTestCase):
    """``POST /ai/v1/decide``: a TypeSafe decision for a service."""

    BODY: typing.ClassVar[dict[str, typing.Any]] = {
        'model': 'jev',
        'state': {'message': 'hi'},
        'questions': {'q': {'type': 'choice'}},
    }
    ANSWER: typing.ClassVar[dict[str, typing.Any]] = {
        'model': 'jev-latest',
        'answers': {'q': {'choice': 'imbi'}},
        'usage': {'cost': 0.001},
    }

    def setUp(self) -> None:
        super().setUp()
        model = ai_model().model_copy(
            update={'model_type': 'decision', 'model_id': 'jev-latest'}
        )
        self.resolver.return_value = llm_resolve.ResolvedModel(
            'explicit', model
        )
        self.decide = mock.AsyncMock(return_value=self.ANSWER)
        self.record = mock.AsyncMock()
        for target, name, value in (
            (ai_proxy.typesafe, 'decide', self.decide),
            (ai_proxy.spend, 'record_decision', self.record),
            (
                ai_proxy.llm_resolve.encryption,
                'decrypt_config_value',
                lambda value: value and value.removeprefix('enc:'),
            ),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def decide_post(
        self, user: str | None = 'ada@example.com'
    ) -> httpx.Response:
        headers = {'Authorization': 'Bearer ik_service', 'X-Imbi-Org': ORG}
        if user is not None:
            headers['X-Imbi-User'] = user
        return self.client.post(
            '/ai/v1/decide', json=self.BODY, headers=headers
        )

    def test_decides_and_records_the_spend(self) -> None:
        response = self.decide_post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), self.ANSWER)
        self.resolver.assert_awaited_once_with(
            mock.ANY,
            [ORG_ID],
            model='jev',
            email='ada@example.com',
            admin=False,
            drivers=('typesafe',),
        )
        self.decide.assert_awaited_once_with(
            'sk-stored',
            mock.ANY,
            'jev-latest',
            {'message': 'hi'},
            {'q': {'type': 'choice'}},
        )
        self.record.assert_awaited_once()

    def test_the_access_checks_of_messages(self) -> None:
        self.assertEqual(self.decide_post(user=None).status_code, 422)
        self.auth_context.service_account = models.ServiceAccount(
            slug='imbi-gateway', display_name='gateway'
        )
        self.assertEqual(self.decide_post().status_code, 404)
        self.decide.assert_not_awaited()

    def test_only_a_decision_model(self) -> None:
        self.resolver.return_value = llm_resolve.ResolvedModel(
            'explicit', ai_model()
        )
        self.assertEqual(self.decide_post().status_code, 422)
        self.decide.assert_not_awaited()

    def test_a_provider_with_no_key_is_422(self) -> None:
        model = ai_model(credentials_encrypted=None).model_copy(
            update={'model_type': 'decision'}
        )
        self.resolver.return_value = llm_resolve.ResolvedModel(
            'explicit', model
        )
        response = self.decide_post()
        self.assertEqual(response.status_code, 422)
        self.assertIn('provider_credentials_unavailable', response.text)
        self.decide.assert_not_awaited()

    def test_resolver_errors(self) -> None:
        self._with('spend_cap')
        self.assertEqual(self.decide_post().status_code, 422)
        self.decide.assert_not_awaited()

    def test_a_failed_decision_is_502(self) -> None:
        self.decide.side_effect = ai_proxy.typesafe.DecisionError('down')
        self.assertEqual(self.decide_post().status_code, 502)
        self.record.assert_not_awaited()

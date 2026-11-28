"""Tests for the provider model-discovery client and driver catalog."""

import datetime
import typing
import unittest
import unittest.mock

import anthropic
import anthropic.types
import httpx

from imbi.common import models
from imbi.common.llm import discovery, drivers


class CheckEndpointTestCase(unittest.IsolatedAsyncioTestCase):
    """The SSRF guard of every outbound call to a provider base URL."""

    def setUp(self) -> None:
        patcher = unittest.mock.patch.dict(
            'os.environ', {drivers.ALLOW_PRIVATE_ENV: ''}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_addresses_that_are_not_public_are_refused(self) -> None:
        for host in (
            '127.0.0.1',
            '10.1.2.3',
            '172.16.0.1',
            '192.168.1.1',
            '169.254.169.254',
            '100.64.0.1',
            '0.0.0.0',
            '224.0.0.1',
            '[::1]',
            '[fe80::1]',
            '[fd00:ec2::254]',
            '[fec0::1]',
            '[::ffff:127.0.0.1]',
            # NAT64, 6to4, and Teredo, also with a public IPv4 inside.
            '[64:ff9b::808:808]',
            '[64:ff9b:1::a00:1]',
            '[2002:a00:1::1]',
            '[2001:0:4136:e378:8000:63bf:3fff:fdd2]',
        ):
            with (
                self.subTest(host=host),
                self.assertRaises(drivers.UnsafeEndpoint),
            ):
                await drivers.check_endpoint(f'http://{host}:4000/v1')

    async def test_a_name_is_checked_by_its_addresses(self) -> None:
        def resolve(*_: object, **__: object) -> list[typing.Any]:
            return [
                (2, 1, 6, '', ('8.8.8.8', 0)),
                (2, 1, 6, '', ('10.0.0.5', 0)),
            ]

        with (
            unittest.mock.patch('socket.getaddrinfo', resolve),
            self.assertRaisesRegex(drivers.UnsafeEndpoint, 'not a public'),
        ):
            await drivers.check_endpoint('https://gw.example.com/v1')

    async def test_a_name_that_does_not_resolve_is_refused(self) -> None:
        with (
            unittest.mock.patch(
                'socket.getaddrinfo', side_effect=OSError('no such host')
            ),
            self.assertRaisesRegex(drivers.UnsafeEndpoint, 'Cannot resolve'),
        ):
            await drivers.check_endpoint('https://gw.invalid/v1')

    async def test_public_addresses_and_defaults_pass(self) -> None:
        await drivers.check_endpoint('https://8.8.8.8/v1')
        await drivers.check_endpoint(None)
        with unittest.mock.patch(
            'socket.getaddrinfo', side_effect=AssertionError('no lookup')
        ):
            await drivers.check_endpoint('https://api.anthropic.com/')
            await drivers.check_endpoint('https://api.openai.com/v1')

    async def test_the_setting_allows_private_addresses(self) -> None:
        with unittest.mock.patch.dict(
            'os.environ', {drivers.ALLOW_PRIVATE_ENV: 'true'}
        ):
            await drivers.check_endpoint('http://litellm.imbi:4000')

    async def test_discovery_follows_no_redirect(self) -> None:
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(
                302, headers={'Location': 'http://169.254.169.254/latest'}
            )

        real = drivers.http_client

        def client(**kwargs: typing.Any) -> httpx.AsyncClient:
            return real(**kwargs, transport=httpx.MockTransport(handler))

        with unittest.mock.patch.object(drivers, 'http_client', client):
            for driver in ('anthropic', 'openai_compatible'):
                with self.subTest(driver=driver):
                    sent.clear()
                    with self.assertRaises(discovery.DiscoveryError):
                        await discovery.list_models(
                            driver, 'k', 'https://1.1.1.1/v1'
                        )
                    # No retry and no redirect: one request.
                    self.assertEqual(
                        [str(r.url.host) for r in sent], ['1.1.1.1']
                    )

    async def test_decisions_follow_no_redirect(self) -> None:
        from imbi.common.llm import typesafe

        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(
                302, headers={'Location': 'http://169.254.169.254/latest'}
            )

        with self.assertRaises(typesafe.DecisionError):
            await typesafe.decide(
                'k',
                'https://api.typesafe.ai/v1',
                'jev',
                'state',
                {},
                transport=httpx.MockTransport(handler),
            )
        self.assertEqual(len(sent), 1)

    async def test_discovery_and_decisions_are_guarded(self) -> None:
        from imbi.common.llm import typesafe

        url = 'http://169.254.169.254/latest'
        with self.assertRaisesRegex(discovery.DiscoveryError, 'not a public'):
            await discovery.list_models('openai_compatible', 'k', url)
        with self.assertRaisesRegex(typesafe.DecisionError, 'not a public'):
            await typesafe.decide('k', url, 'jev', 'state', {})


class DriverCatalogTestCase(unittest.TestCase):
    """The static driver catalog."""

    def test_catalog_matches_the_model_literal(self) -> None:
        """A driver added to one must be added to the other."""
        self.assertEqual(
            set(typing.get_args(models.AIProviderDriver)),
            set(drivers.DRIVERS_BY_SLUG),
        )

    def test_get_driver_returns_none_for_unknown(self) -> None:
        """An unknown slug is not an error."""
        self.assertIsNone(drivers.get_driver('nope'))

    def test_resolve_base_url_prefers_the_provider(self) -> None:
        """A configured base URL wins over the driver default."""
        self.assertEqual(
            drivers.resolve_base_url('openai', 'https://proxy.local/v1/'),
            'https://proxy.local/v1',
        )

    def test_resolve_base_url_falls_back_to_the_default(self) -> None:
        """An unset base URL uses the driver's own endpoint."""
        self.assertEqual(
            drivers.resolve_base_url('anthropic', None),
            'https://api.anthropic.com',
        )

    def test_resolve_base_url_is_none_without_a_default(self) -> None:
        """Bedrock addresses no single HTTP endpoint."""
        self.assertIsNone(drivers.resolve_base_url('bedrock', None))


def _transport(
    handler: typing.Callable[[httpx.Request], httpx.Response],
) -> unittest.mock._patch[typing.Any]:
    """Patch ``httpx.AsyncClient`` to answer from ``handler``."""
    original = httpx.AsyncClient

    def factory(**kwargs: typing.Any) -> httpx.AsyncClient:
        kwargs.pop('timeout', None)
        return original(**kwargs | {'transport': httpx.MockTransport(handler)})

    return unittest.mock.patch('httpx.AsyncClient', factory)


def _model_json(
    model_id: str, display_name: str | None = None, **extra: typing.Any
) -> dict[str, typing.Any]:
    """Build one ``/v1/models`` entry as the API returns it."""
    entry: dict[str, typing.Any] = {
        'id': model_id,
        'type': 'model',
        'display_name': display_name or model_id,
        'created_at': '2026-03-01T00:00:00Z',
    }
    entry.update(extra)
    return entry


class AnthropicAPI:
    """A minimal ``/v1/models`` server for ``httpx.MockTransport``.

    Serves ``entries`` in pages of ``page_size`` using the real
    ``has_more``/``last_id`` protocol, so the SDK's own paginator does
    the walking and the ``after_id`` cursor is genuinely exercised.
    """

    def __init__(
        self,
        entries: list[dict[str, typing.Any]],
        page_size: int = 2,
        status_code: int = 200,
        raise_transport: bool = False,
    ) -> None:
        self.entries = entries
        self.page_size = page_size
        self.status_code = status_code
        self.raise_transport = raise_transport
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raise_transport:
            raise httpx.ConnectError('no route to host', request=request)
        if self.status_code >= 400:
            return httpx.Response(
                self.status_code,
                json={'error': {'message': 'sk-test leaked in the body'}},
            )
        after_id = request.url.params.get('after_id')
        start = 0
        if after_id:
            ids = [entry['id'] for entry in self.entries]
            start = ids.index(after_id) + 1
        page = self.entries[start : start + self.page_size]
        has_more = start + self.page_size < len(self.entries)
        return httpx.Response(
            200,
            json={
                'data': page,
                'has_more': has_more,
                'first_id': page[0]['id'] if page else None,
                'last_id': page[-1]['id'] if page else None,
            },
        )


def _real_sdk(api: AnthropicAPI) -> tuple[typing.Any, list[dict[str, object]]]:
    """Run the real ``AsyncAnthropic`` against ``api``.

    Only the HTTP transport is swapped, via the SDK's supported
    ``http_client`` argument, so ``async with``, ``models.list(limit=…)``
    and the paginator are the production code paths.
    """
    real = anthropic.AsyncAnthropic
    constructed: list[dict[str, object]] = []

    def factory(**kwargs: typing.Any) -> anthropic.AsyncAnthropic:
        constructed.append(dict(kwargs))
        return real(
            **kwargs
            | {
                'http_client': drivers.http_client(
                    url=None, transport=httpx.MockTransport(api)
                )
            },
        )

    return (
        unittest.mock.patch.object(
            discovery.anthropic, 'AsyncAnthropic', factory
        ),
        constructed,
    )


class ListModelsTestCase(unittest.IsolatedAsyncioTestCase):
    """:func:`imbi.common.llm.discovery.list_models`."""

    async def test_anthropic_maps_token_limits(self) -> None:
        """Display name and both token limits come through the SDK."""
        api = AnthropicAPI(
            [
                _model_json(
                    'claude-opus-5',
                    'Claude Opus 5',
                    max_input_tokens=200000,
                    max_tokens=64000,
                )
            ]
        )
        patcher, constructed = _real_sdk(api)
        with patcher:
            found = await discovery.list_models(
                'anthropic', 'sk-test', 'https://api.anthropic.com'
            )
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].model_id, 'claude-opus-5')
        self.assertEqual(found[0].display_name, 'Claude Opus 5')
        self.assertEqual(found[0].context_window, 200000)
        self.assertEqual(found[0].max_output_tokens, 64000)
        self.assertEqual(
            found[0].created_at,
            datetime.datetime(2026, 3, 1, tzinfo=datetime.UTC),
        )
        self.assertEqual(constructed[0]['api_key'], 'sk-test')
        self.assertEqual(constructed[0]['timeout'], discovery.TIMEOUT)
        request = api.requests[0]
        self.assertEqual(request.url.path, '/v1/models')
        self.assertEqual(request.headers['x-api-key'], 'sk-test')
        self.assertEqual(request.url.params.get('limit'), '100')

    async def test_anthropic_bearer_token(self) -> None:
        """A WIF token is a Bearer with the OAuth beta and no key."""
        api = AnthropicAPI([_model_json('claude-x')], status_code=401)
        patcher, _ = _real_sdk(api)
        with (
            patcher,
            unittest.mock.patch.dict(
                'os.environ', {'ANTHROPIC_API_KEY': 'sk-env'}
            ),
            self.assertRaises(discovery.DiscoveryError) as ctx,
        ):
            await discovery.list_models(
                'anthropic', 'sk-ant-oat01-x', None, bearer=True
            )
        self.assertEqual(ctx.exception.status, 401)
        headers = api.requests[0].headers
        self.assertEqual(headers['authorization'], 'Bearer sk-ant-oat01-x')
        self.assertEqual(headers['anthropic-beta'], discovery.OAUTH_BETA)
        self.assertNotIn('x-api-key', headers)

    async def test_anthropic_without_token_limits(self) -> None:
        """Both limits are optional on older published models."""
        patcher, _ = _real_sdk(AnthropicAPI([_model_json('claude-x')]))
        with patcher:
            found = await discovery.list_models('anthropic', 'k', None)
        self.assertIsNone(found[0].context_window)
        self.assertIsNone(found[0].max_output_tokens)

    async def test_anthropic_uses_the_sdk_default_base_url(self) -> None:
        """An unset base URL leaves the SDK's own endpoint in place."""
        api = AnthropicAPI([_model_json('claude-x')])
        patcher, constructed = _real_sdk(api)
        with patcher:
            await discovery.list_models('anthropic', 'k', None)
        self.assertIsNone(constructed[0]['base_url'])
        self.assertEqual(api.requests[0].url.host, 'api.anthropic.com')

    async def test_anthropic_follows_the_paginator(self) -> None:
        """Models past the first page are collected via ``after_id``."""
        api = AnthropicAPI(
            [_model_json(f'claude-{n}') for n in range(5)], page_size=2
        )
        patcher, _ = _real_sdk(api)
        with patcher:
            found = await discovery.list_models('anthropic', 'k', None)
        self.assertEqual(
            [entry.model_id for entry in found],
            [f'claude-{n}' for n in range(5)],
        )
        self.assertEqual(len(api.requests), 3)
        self.assertIsNone(api.requests[0].url.params.get('after_id'))
        self.assertEqual(
            api.requests[1].url.params.get('after_id'), 'claude-1'
        )

    async def test_anthropic_stops_at_the_ceiling(self) -> None:
        """An endless paginator cannot spin forever."""
        api = AnthropicAPI(
            [
                _model_json(f'claude-{n}')
                for n in range(discovery.MAX_MODELS + 20)
            ],
            page_size=250,
        )
        patcher, _ = _real_sdk(api)
        with patcher:
            found = await discovery.list_models('anthropic', 'k', None)
        self.assertEqual(len(found), discovery.MAX_MODELS)

    async def test_anthropic_status_error_hides_the_body(self) -> None:
        """A 401 is reported by status alone."""
        patcher, _ = _real_sdk(AnthropicAPI([], status_code=401))
        with patcher, self.assertRaises(discovery.DiscoveryError) as ctx:
            await discovery.list_models('anthropic', 'sk-test', None)
        self.assertIn('401', str(ctx.exception))
        self.assertNotIn('sk-test', str(ctx.exception))

    async def test_anthropic_connection_error_is_normalised(self) -> None:
        """A transport failure becomes a DiscoveryError, not a 500."""
        patcher, _ = _real_sdk(AnthropicAPI([], raise_transport=True))
        with patcher, self.assertRaises(discovery.DiscoveryError) as ctx:
            await discovery.list_models('anthropic', 'sk-test', None)
        self.assertIn('APIConnectionError', str(ctx.exception))
        self.assertNotIn('sk-test', str(ctx.exception))

    async def test_openai_sends_a_bearer_token(self) -> None:
        """The OpenAI-compatible shape uses ``Authorization``."""

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(
                request.headers['authorization'], 'Bearer sk-test'
            )
            self.assertEqual(
                str(request.url), 'https://api.openai.com/v1/models'
            )
            return httpx.Response(
                200,
                json={'data': [{'id': 'gpt-5', 'created': 1772323200}]},
            )

        with _transport(handler):
            found = await discovery.list_models(
                'openai', 'sk-test', 'https://api.openai.com/v1'
            )
        self.assertEqual(found[0].model_id, 'gpt-5')
        self.assertEqual(found[0].display_name, 'gpt-5')
        self.assertIsNotNone(found[0].created_at)

    async def test_entries_without_an_id_are_dropped(self) -> None:
        """A malformed entry does not abort the whole list."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={'data': [{'object': 'model'}, {'id': 'gpt-5'}]}
            )

        with _transport(handler):
            found = await discovery.list_models(
                'openai', 'k', 'https://api.openai.com/v1'
            )
        self.assertEqual([entry.model_id for entry in found], ['gpt-5'])

    async def test_unexpected_payload_yields_no_models(self) -> None:
        """A body without a ``data`` array is not an exception."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'error': 'nope'})

        with _transport(handler):
            found = await discovery.list_models(
                'openai', 'k', 'https://api.openai.com/v1'
            )
        self.assertEqual(found, [])

    async def test_http_error_names_the_status_only(self) -> None:
        """A 401 is reported without the response body or the key."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={'error': {'message': 'sk-test'}})

        with (
            _transport(handler),
            self.assertRaises(discovery.DiscoveryError) as ctx,
        ):
            await discovery.list_models(
                'openai', 'sk-test', 'https://api.openai.com/v1'
            )
        self.assertIn('401', str(ctx.exception))
        self.assertNotIn('sk-test', str(ctx.exception))

    async def test_transport_error_is_a_discovery_error(self) -> None:
        """A connection failure is normalised, not leaked."""

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError('no route to host')

        with (
            _transport(handler),
            self.assertRaises(discovery.DiscoveryError) as ctx,
        ):
            await discovery.list_models(
                'openai', 'sk-test', 'https://api.openai.com/v1'
            )
        self.assertIn('ConnectError', str(ctx.exception))

    async def test_non_json_body_is_a_discovery_error(self) -> None:
        """An HTML error page is reported as such."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text='<html>hi</html>')

        with _transport(handler), self.assertRaises(discovery.DiscoveryError):
            await discovery.list_models(
                'openai', 'k', 'https://api.openai.com/v1'
            )

    async def test_unsupported_driver(self) -> None:
        """TypeSafe has no list-models API."""
        with self.assertRaises(discovery.DiscoveryError):
            await discovery.list_models('typesafe', 'k', None)

    async def test_vertex_pages_and_keeps_gemini(self) -> None:
        """The express key is sent, and every page is read."""
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers['x-goog-api-key'], 'gk')
            self.assertEqual(
                request.url.path, '/v1beta1/publishers/google/models'
            )
            token = request.url.params.get('pageToken', '')
            seen.append(token)
            if not token:
                return httpx.Response(
                    200,
                    json={
                        'publisherModels': [
                            {
                                'name': (
                                    'publishers/google/models/gemini-2.5-pro'
                                )
                            },
                            {'name': 'publishers/google/models/imagen-4'},
                        ],
                        'nextPageToken': 'p2',
                    },
                )
            return httpx.Response(
                200,
                json={
                    'publisherModels': [
                        {'name': 'publishers/google/models/gemini-3-flash'}
                    ]
                },
            )

        with _transport(handler):
            found = await discovery.list_models('vertex', 'gk', None)
        self.assertEqual(seen, ['', 'p2'])
        self.assertEqual(
            [m.model_id for m in found], ['gemini-2.5-pro', 'gemini-3-flash']
        )

    async def test_vertex_stops_on_a_repeated_token(self) -> None:
        """A provider that repeats its page token does not loop."""
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.params.get('pageToken', ''))
            return httpx.Response(
                200, json={'publisherModels': [], 'nextPageToken': 'same'}
            )

        with _transport(handler):
            found = await discovery.list_models('vertex', 'gk', None)
        self.assertEqual(found, [])
        self.assertEqual(calls, ['', 'same'])

    async def test_vertex_refused_key_says_add_by_id(self) -> None:
        """A 403 for an express key tells the admin what to do."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={'error': 'gk'})

        with (
            _transport(handler),
            self.assertRaises(discovery.DiscoveryError) as ctx,
        ):
            await discovery.list_models('vertex', 'gk', None)
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn('add the models by id', str(ctx.exception))
        self.assertNotIn('gk', str(ctx.exception))

    async def test_bedrock_lists_models_and_profiles(self) -> None:
        """On-demand text models and active system profiles are kept."""
        arn = 'arn:aws:bedrock:us-west-2::foundation-model/'
        text = {'outputModalities': ['TEXT']}
        models = {
            'modelSummaries': [
                {
                    'modelId': 'amazon.nova-pro-v1:0',
                    'modelName': 'Nova Pro',
                    'inferenceTypesSupported': ['ON_DEMAND'],
                    **text,
                },
                {
                    'modelId': 'anthropic.claude-x',
                    'inferenceTypesSupported': ['INFERENCE_PROFILE'],
                    **text,
                },
                {
                    'modelId': 'amazon.titan-embed',
                    'inferenceTypesSupported': ['ON_DEMAND'],
                    'outputModalities': ['EMBEDDING'],
                },
                {
                    'modelId': 'amazon.old',
                    'inferenceTypesSupported': ['ON_DEMAND'],
                    'modelLifecycle': {'status': 'LEGACY'},
                    **text,
                },
            ]
        }

        def profile(
            profile_id: str, model: str, status: str = 'ACTIVE'
        ) -> dict[str, typing.Any]:
            return {
                'inferenceProfileId': profile_id,
                'inferenceProfileName': profile_id.upper(),
                'status': status,
                'models': [{'modelArn': arn + model}],
            }

        pages = {
            '': {
                'inferenceProfileSummaries': [
                    profile('us.anthropic.claude-x', 'anthropic.claude-x'),
                    profile('us.amazon.titan-embed', 'amazon.titan-embed'),
                ],
                'nextToken': 'p2',
            },
            'p2': {
                'inferenceProfileSummaries': [
                    profile('eu.anthropic.claude-x', 'anthropic.claude-x'),
                    profile('us.amazon.old', 'amazon.old'),
                    profile('us.anthropic.claude-x', 'anthropic.claude-x'),
                ],
            },
        }
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers['authorization'], 'Bearer bk')
            self.assertEqual(
                request.url.host, 'bedrock.us-east-1.amazonaws.com'
            )
            calls.append(request.url.path)
            if request.url.path == '/foundation-models':
                self.assertEqual(
                    request.url.params['byOutputModality'], 'TEXT'
                )
                return httpx.Response(200, json=models)
            self.assertEqual(request.url.path, '/inference-profiles')
            self.assertEqual(request.url.params['type'], 'SYSTEM_DEFINED')
            token = request.url.params.get('nextToken', '')
            return httpx.Response(200, json=pages[token])

        with _transport(handler):
            found = await discovery.list_models(
                'bedrock', 'bk', None, region='us-east-1'
            )
        self.assertEqual(
            [(m.model_id, m.display_name) for m in found],
            [
                ('amazon.nova-pro-v1:0', 'Nova Pro'),
                ('us.anthropic.claude-x', 'US.ANTHROPIC.CLAUDE-X'),
                ('eu.anthropic.claude-x', 'EU.ANTHROPIC.CLAUDE-X'),
            ],
        )
        self.assertEqual(
            calls,
            [
                '/foundation-models',
                '/inference-profiles',
                '/inference-profiles',
            ],
        )

    async def test_bedrock_stops_on_a_repeated_token(self) -> None:
        """A repeated profile page token does not loop."""
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path == '/foundation-models':
                return httpx.Response(200, json={'modelSummaries': []})
            return httpx.Response(
                200, json={'inferenceProfileSummaries': [], 'nextToken': 't'}
            )

        with _transport(handler):
            await discovery.list_models(
                'bedrock', 'bk', None, region='us-east-1'
            )
        self.assertEqual(calls.count('/inference-profiles'), 2)

    async def test_bedrock_without_a_key_uses_the_signer(self) -> None:
        """With no key, ``auth`` signs the request."""

        class Signer(httpx.Auth):
            def auth_flow(
                self, request: httpx.Request
            ) -> typing.Generator[httpx.Request, httpx.Response]:
                request.headers['Authorization'] = 'AWS4-HMAC-SHA256 x'
                yield request

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(
                request.headers['authorization'], 'AWS4-HMAC-SHA256 x'
            )
            return httpx.Response(200, json={'modelSummaries': []})

        with _transport(handler):
            found = await discovery.list_models(
                'bedrock', '', None, region='eu-west-1', auth=Signer()
            )
        self.assertEqual(found, [])

    async def test_bedrock_bad_region(self) -> None:
        """A region that changes the host is refused before the call."""
        with self.assertRaises(discovery.DiscoveryError) as ctx:
            await discovery.list_models(
                'bedrock', 'k', None, region='evil.example/x#'
            )
        self.assertIn('not a valid AWS region', str(ctx.exception))

    def test_check_location_accepts_real_values(self) -> None:
        """Real regions and project IDs pass."""
        for driver, region, project in (
            ('bedrock', 'us-east-1', None),
            ('bedrock', 'us-gov-west-1', None),
            ('vertex', 'global', 'my-project-123'),
            ('vertex', 'europe-west4', None),
        ):
            drivers.check_location(driver, region, project)

    async def test_bedrock_without_a_region(self) -> None:
        """There is no control plane endpoint without a region."""
        with self.assertRaises(discovery.DiscoveryError):
            await discovery.list_models('bedrock', 'k', None)

    async def test_openai_compatible_without_an_endpoint(self) -> None:
        """There is nothing to call without a base URL."""
        with self.assertRaises(discovery.DiscoveryError):
            await discovery.list_models('openai_compatible', 'k', None)


class TimestampTestCase(unittest.TestCase):
    """Provider timestamps arrive in two shapes and neither is trusted."""

    def test_parses_iso_and_epoch(self) -> None:
        """Both an ISO string and a Unix epoch are accepted."""
        self.assertIsNotNone(
            discovery._parse_timestamp('2026-03-01T00:00:00Z')
        )
        self.assertIsNotNone(discovery._parse_timestamp(1772323200))

    def test_rejects_junk(self) -> None:
        """Anything unparseable becomes ``None``."""
        for value in ('not-a-date', True, None, {}, 10**20):
            with self.subTest(value=value):
                self.assertIsNone(discovery._parse_timestamp(value))

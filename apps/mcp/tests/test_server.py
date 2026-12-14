import json
import time
import typing
import unittest
from unittest import mock

import fastmcp
import httpx2
import jwt
from fastmcp.server.auth.auth import AccessToken, RemoteAuthProvider
from fastmcp.server.providers.openapi import MCPType
from starlette import testclient as starlette_testclient

import imbi.mcp
from imbi.common import mcp as common_mcp
from imbi.common import posthog
from imbi.mcp import server


def _minimal_openapi_spec() -> dict[str, object]:
    return {
        'openapi': '3.1.0',
        'info': {'title': 'Imbi', 'version': '2.0.0a0'},
        'paths': {
            '/projects/': {
                'get': {
                    'operationId': 'list_projects',
                    'summary': 'List projects',
                    'responses': {
                        '200': {'description': 'OK'},
                    },
                },
            },
            '/auth/login': {
                'post': {
                    'operationId': 'login',
                    'summary': 'Login',
                    'responses': {
                        '200': {'description': 'OK'},
                    },
                },
            },
            '/status': {
                'get': {
                    'operationId': 'status',
                    'summary': 'Status',
                    'responses': {
                        '200': {'description': 'OK'},
                    },
                },
            },
            '/users/me': {
                'get': {
                    'operationId': 'profile',
                    'summary': 'Current user profile',
                    'responses': {
                        '200': {'description': 'OK'},
                    },
                },
            },
            '/organizations/{org_slug}/projects/{id}/configuration/{key}': {
                'put': {
                    'operationId': 'set_configuration_value',
                    'summary': 'Set configuration value',
                    'x-imbi-ai-tool': False,
                    'responses': {
                        '200': {'description': 'OK'},
                    },
                },
            },
        },
    }


class CreateServerTests(unittest.TestCase):
    def setUp(self) -> None:
        spec = _minimal_openapi_spec()
        self.mock_response = httpx2.Response(
            200,
            content=json.dumps(spec).encode(),
            headers={'content-type': 'application/json'},
            request=httpx2.Request(
                'GET', 'http://localhost:8000/openapi.json'
            ),
        )

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_returns_fastmcp_instance(self, mock_get: mock.Mock) -> None:
        mock_get.return_value = self.mock_response
        mcp = server.create_server('http://localhost:8000')
        self.assertIsInstance(mcp, fastmcp.FastMCP)

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_server_name(self, mock_get: mock.Mock) -> None:
        mock_get.return_value = self.mock_response
        mcp = server.create_server('http://localhost:8000')
        self.assertEqual('Imbi', mcp.name)

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_server_version(self, mock_get: mock.Mock) -> None:
        mock_get.return_value = self.mock_response
        mcp = server.create_server('http://localhost:8000')
        self.assertEqual(imbi.mcp.version, mcp.version)

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_status_custom_route(self, mock_get: mock.Mock) -> None:
        mock_get.return_value = self.mock_response
        mcp = server.create_server('http://localhost:8000')
        with starlette_testclient.TestClient(mcp.http_app()) as client:
            response = client.get('/status')
        self.assertEqual(200, response.status_code)
        self.assertEqual(
            {
                'service': 'imbi-mcp',
                'status': 'ok',
                'version': imbi.mcp.version,
            },
            response.json(),
        )

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_status_fails_after_lifespan_exit(
        self, mock_get: mock.Mock
    ) -> None:
        mock_get.return_value = self.mock_response
        app = server.create_server('http://localhost:8000').http_app()
        with starlette_testclient.TestClient(app):
            pass
        # Serve again without a lifespan, as uvicorn does after the
        # lifespan unwinds unexpectedly.
        response = starlette_testclient.TestClient(app).get('/status')
        self.assertEqual(503, response.status_code)
        self.assertEqual('failing', response.json()['status'])

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_status_custom_route_with_auth_enabled(
        self, mock_get: mock.Mock
    ) -> None:
        mock_get.return_value = self.mock_response
        mcp = server.create_server(
            'http://localhost:8000',
            public_url='https://host/mcp',
            auth_server_url='https://host',
        )
        with starlette_testclient.TestClient(mcp.http_app()) as client:
            response = client.get('/status')
        self.assertEqual(200, response.status_code)
        self.assertEqual(
            {
                'service': 'imbi-mcp',
                'status': 'ok',
                'version': imbi.mcp.version,
            },
            response.json(),
        )

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_fetches_spec_from_api_url(self, mock_get: mock.Mock) -> None:
        mock_get.return_value = self.mock_response
        server.create_server('http://example:9000')
        mock_get.assert_called_once_with(
            'http://example:9000/openapi.json', timeout=30
        )

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_strips_trailing_slash(self, mock_get: mock.Mock) -> None:
        mock_get.return_value = self.mock_response
        server.create_server('http://example:9000/')
        mock_get.assert_called_once_with(
            'http://example:9000/openapi.json', timeout=30
        )

    @mock.patch('imbi.mcp.server.httpx2.get')
    @mock.patch('fastmcp.FastMCP.from_openapi')
    def test_route_maps_exclude_auth_and_status(
        self, mock_from_openapi: mock.Mock, mock_get: mock.Mock
    ) -> None:
        mock_get.return_value = self.mock_response
        mock_from_openapi.return_value = fastmcp.FastMCP(name='stub')
        server.create_server('http://example:9000')
        _, kwargs = mock_from_openapi.call_args
        route_maps = kwargs['route_maps']
        excluded = [rm for rm in route_maps if rm.mcp_type == MCPType.EXCLUDE]
        patterns = [rm.pattern for rm in excluded]
        self.assertIn(r'^/auth/', patterns)
        self.assertIn(r'^/mfa/', patterns)
        self.assertIn(r'^/status/?$', patterns)
        self.assertIn(r'.*/thumbnail/?$', patterns)


class CreateServerExcludesConfigTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        spec = _minimal_openapi_spec()
        self.mock_response = httpx2.Response(
            200,
            content=json.dumps(spec).encode(),
            headers={'content-type': 'application/json'},
            request=httpx2.Request(
                'GET', 'http://localhost:8000/openapi.json'
            ),
        )

    @mock.patch('imbi.mcp.server.httpx2.get')
    async def test_flagged_endpoint_not_exposed(
        self, mock_get: mock.Mock
    ) -> None:
        mock_get.return_value = self.mock_response
        mcp = server.create_server('http://localhost:8000', mode='tools')
        async with fastmcp.Client(mcp) as client:
            tools = await client.list_tools()
        names = {t.name for t in tools}
        self.assertNotIn('set_configuration_value', names)
        # A non-flagged GET becomes a read tool, proving the spec was
        # processed rather than wholesale rejected.
        self.assertIn('list_projects', names)

    @mock.patch('imbi.mcp.server.httpx2.get')
    async def test_reads_become_tools_not_resources(
        self, mock_get: mock.Mock
    ) -> None:
        """GETs must be exposed as tools, never as resources.

        Classifying reads as resources hid them from MCP clients that
        only consume ``tools/*``, which left the toolset mutation-only.
        """
        mock_get.return_value = self.mock_response
        mcp = server.create_server('http://localhost:8000', mode='tools')
        async with fastmcp.Client(mcp) as client:
            names = {tool.name for tool in await client.list_tools()}
            resources = await client.list_resources()
            templates = await client.list_resource_templates()
        self.assertIn('list_projects', names)
        self.assertEqual([], resources)
        self.assertEqual([], templates)

    @mock.patch('imbi.common.posthog.init', return_value=True)
    @mock.patch('imbi.mcp.server.httpx2.get')
    async def test_tools_advertise_llm_model(
        self, mock_get: mock.Mock, _init: mock.MagicMock
    ) -> None:
        """PostHog's ``llm_model`` argument survives the middleware and
        transforms, so tool calls record the calling model.
        """
        mock_get.return_value = self.mock_response
        env = {'POSTHOG_API_KEY': 'k', 'POSTHOG_MCP_ANALYTICS': 'true'}
        for mode in ('tools', 'code'):  # code last: exec_read call below
            with self.subTest(mode=mode):
                with mock.patch.dict('os.environ', env, clear=True):
                    mcp = server.create_server(
                        'http://localhost:8000', mode=mode
                    )
                async with fastmcp.Client(mcp) as client:
                    tools = await client.list_tools()
                self.assertTrue(tools)
                for tool in tools:
                    self.assertIn(
                        'llm_model', tool.input_schema['properties'], tool.name
                    )
        # The SDK strips the argument before FastMCP validates the call,
        # also through AccessLogContextMiddleware.on_call_tool.
        async with fastmcp.Client(mcp) as client:
            result = await client.call_tool(
                'exec_read',
                {'code': 'return 1', 'llm_model': 'claude-test'},
                raise_on_error=False,
            )
        self.assertFalse(result.is_error, result.content)


class SchemaReferenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        spec = _minimal_openapi_spec()
        typing.cast('dict[str, object]', spec['paths'])['/links/'] = {
            'post': {
                'operationId': 'create_link',
                'requestBody': {
                    'required': True,
                    'content': {
                        'application/json': {
                            'schema': {'$ref': '#/components/schemas/Link'}
                        }
                    },
                },
                'responses': {'200': {'description': 'OK'}},
            }
        }
        spec['components'] = {
            'schemas': {
                'Link': {
                    'type': 'object',
                    'properties': {
                        'url': {'type': 'string'},
                        'kind': {'$ref': '#/components/schemas/Kind'},
                    },
                    'required': ['url'],
                },
                'Kind': {'type': 'string', 'enum': ['docs', 'repo']},
            }
        }
        self.mock_response = httpx2.Response(
            200,
            content=json.dumps(spec).encode(),
            headers={'content-type': 'application/json'},
            request=httpx2.Request(
                'GET', 'http://localhost:8000/openapi.json'
            ),
        )

    @mock.patch('imbi.mcp.server.httpx2.get')
    async def test_references_are_inlined_once_at_startup(
        self, mock_get: mock.Mock
    ) -> None:
        mock_get.return_value = self.mock_response
        mcp = server.create_server('http://localhost:8000', mode='tools')
        tool = await mcp.get_tool('create_link')
        assert tool is not None
        self.assertNotIn('$ref', json.dumps(tool.parameters))
        self.assertEqual(
            ['docs', 'repo'], tool.parameters['properties']['kind']['enum']
        )
        async with fastmcp.Client(mcp) as client:
            listed = {t.name: t for t in await client.list_tools()}
        self.assertEqual(
            tool.parameters['properties'],
            listed['create_link'].input_schema['properties'],
        )


class InjectAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_injects_authorization_header(self) -> None:
        request = httpx2.Request('GET', 'http://localhost/')
        with mock.patch(
            'imbi.mcp.server.get_http_headers',
            return_value={'authorization': 'Bearer test-jwt'},
        ):
            await server._inject_auth(request)
        self.assertEqual(
            'Bearer test-jwt',
            request.headers.get('authorization'),
        )

    async def test_no_header_when_absent(self) -> None:
        request = httpx2.Request('GET', 'http://localhost/')
        with mock.patch(
            'imbi.mcp.server.get_http_headers',
            return_value={},
        ):
            await server._inject_auth(request)
        self.assertNotIn('authorization', request.headers)

    async def test_calls_get_http_headers_with_include(
        self,
    ) -> None:
        request = httpx2.Request('GET', 'http://localhost/')
        with mock.patch(
            'imbi.mcp.server.get_http_headers',
            return_value={},
        ) as mock_fn:
            await server._inject_auth(request)
        mock_fn.assert_called_once_with(include={'authorization'})


class ImbiTokenVerifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_key_accepted_and_forwarded(self) -> None:
        verifier = server.ImbiTokenVerifier()
        token = await verifier.verify_token('ik_abc_secret')
        self.assertIsNotNone(token)
        token = typing.cast('AccessToken', token)
        self.assertEqual('ik_abc_secret', token.token)
        self.assertEqual('api-key', token.client_id)

    async def test_valid_access_jwt(self) -> None:
        claims = {
            'type': 'access',
            'sub': 'user@example.com',
            'scope': 'read write',
            'exp': 1234567890,
        }
        with mock.patch(
            'imbi.mcp.server.core.verify_token', return_value=claims
        ):
            token = await server.ImbiTokenVerifier().verify_token('jwt')
        self.assertIsNotNone(token)
        token = typing.cast('AccessToken', token)
        self.assertEqual('user@example.com', token.client_id)
        self.assertEqual(['read', 'write'], token.scopes)
        self.assertEqual(1234567890, token.expires_at)

    async def test_invalid_jwt_returns_none(self) -> None:
        with mock.patch(
            'imbi.mcp.server.core.verify_token',
            side_effect=jwt.InvalidTokenError('bad'),
        ):
            token = await server.ImbiTokenVerifier().verify_token('jwt')
        self.assertIsNone(token)

    async def test_non_access_token_rejected(self) -> None:
        with mock.patch(
            'imbi.mcp.server.core.verify_token',
            return_value={'type': 'refresh', 'sub': 'user@example.com'},
        ):
            token = await server.ImbiTokenVerifier().verify_token('jwt')
        self.assertIsNone(token)


class AgentApiTokenTests(unittest.IsolatedAsyncioTestCase):
    def token(self, **changes: typing.Any) -> str:
        claims = {
            'sub': 'agent-sa',
            'jti': 'j',
            'type': 'agent_api',
            'aud': 'imbi-agent-api',
            'exp': int(time.time()) + 60,
            'org': 'o',
            'org_slug': 'o',
            'agent': 'a',
            'chain': 'c',
            'task': 't',
            'attempt': 1,
            'runner': 'r',
        } | changes
        return jwt.encode(claims, 'secret', algorithm='HS256')

    async def verify(self, token: str) -> AccessToken | None:
        auth = mock.Mock(jwt_secret='secret', jwt_algorithm='HS256')
        with mock.patch.object(
            server.core.settings, 'get_auth_settings', return_value=auth
        ):
            return await server.ImbiTokenVerifier().verify_token(token)

    async def test_agent_api_token_is_verified(self) -> None:
        token = await self.verify(self.token())
        assert token is not None
        self.assertEqual(token.client_id, 'agent-sa')

    async def test_expired_or_wrong_type(self) -> None:
        self.assertIsNone(
            await self.verify(self.token(exp=int(time.time()) - 5))
        )
        self.assertIsNone(await self.verify(self.token(type='access')))


class BuildAuthTests(unittest.TestCase):
    def test_none_when_unconfigured(self) -> None:
        self.assertIsNone(server._build_auth(None, None))
        self.assertIsNone(server._build_auth('https://host/mcp', None))
        self.assertIsNone(server._build_auth(None, 'https://host'))

    def test_provider_when_configured(self) -> None:
        provider = server._build_auth('https://host/mcp', 'https://host')
        self.assertIsInstance(provider, RemoteAuthProvider)


class CreateServerAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        spec = _minimal_openapi_spec()
        self.mock_response = httpx2.Response(
            200,
            content=json.dumps(spec).encode(),
            headers={'content-type': 'application/json'},
            request=httpx2.Request(
                'GET', 'http://localhost:8000/openapi.json'
            ),
        )

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_auth_disabled_by_default(self, mock_get: mock.Mock) -> None:
        mock_get.return_value = self.mock_response
        mcp = server.create_server('http://localhost:8000')
        self.assertIsNone(mcp.auth)

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_auth_enabled_when_configured(self, mock_get: mock.Mock) -> None:
        mock_get.return_value = self.mock_response
        mcp = server.create_server(
            'http://localhost:8000',
            public_url='https://host/mcp',
            auth_server_url='https://host',
        )
        self.assertIsInstance(mcp.auth, RemoteAuthProvider)


class AccessLogContextWiringTests(unittest.TestCase):
    """The tool-name access-log middleware is installed."""

    @mock.patch('imbi.mcp.server.httpx2.get')
    def test_access_log_context_middleware_is_registered(
        self, mock_get: mock.Mock
    ) -> None:
        spec = _minimal_openapi_spec()
        mock_get.return_value = httpx2.Response(
            200,
            content=json.dumps(spec).encode(),
            headers={'content-type': 'application/json'},
            request=httpx2.Request(
                'GET', 'http://localhost:8000/openapi.json'
            ),
        )
        mcp = server.create_server('http://localhost:8000')
        self.assertTrue(
            any(
                isinstance(middleware, common_mcp.AccessLogContextMiddleware)
                for middleware in mcp.middleware
            ),
            'AccessLogContextMiddleware was not installed',
        )


class PostHogInstrumentTestCase(unittest.TestCase):
    """MCP analytics (POSTHOG_MCP_ANALYTICS)."""

    def _server(self) -> fastmcp.FastMCP:
        return fastmcp.FastMCP('t')

    @mock.patch('posthog.mcp.instrument')
    def test_off_without_switch(self, instrument: mock.MagicMock) -> None:
        with mock.patch.dict(
            'os.environ', {'POSTHOG_API_KEY': 'k'}, clear=True
        ):
            server._instrument(self._server())
        instrument.assert_not_called()

    @mock.patch('posthog.mcp.instrument')
    @mock.patch('imbi.common.posthog.init', return_value=True)
    def test_on_captures_intent(
        self, _init: mock.MagicMock, instrument: mock.MagicMock
    ) -> None:
        env = {'POSTHOG_API_KEY': 'k', 'POSTHOG_MCP_ANALYTICS': 'true'}
        with mock.patch.dict('os.environ', env, clear=True):
            server._instrument(self._server())
        options = instrument.call_args.kwargs['options']
        self.assertTrue(options.context.description)
        self.assertTrue(options.report_missing)
        self.assertTrue(options.capture_model)
        self.assertFalse(options.enable_conversation_id)

    def test_identity(self) -> None:
        user = AccessToken(token='t', client_id='a@b.c', scopes=[])
        api_key = AccessToken(token='ik_1', client_id='api-key', scopes=[])
        with mock.patch.object(server, 'get_access_token', return_value=user):
            identity = server._mcp_identity()
        self.assertEqual(identity.distinct_id, posthog.distinct_id('a@b.c'))
        self.assertEqual(identity.properties, {'name': 'a'})
        for token in (api_key, None):
            with mock.patch.object(
                server, 'get_access_token', return_value=token
            ):
                self.assertIsNone(server._mcp_identity())

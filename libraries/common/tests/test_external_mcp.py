"""Tests for the external MCP server manager."""

import asyncio
import collections.abc
import contextlib
import json
import typing
import unittest
from unittest import mock

import anyio
import httpx2
from mcp import types as mcp_types

from imbi.common import external_mcp
from imbi.common import models as common_models


def _make_server(**overrides: object) -> common_models.MCPServer:
    """Build an MCPServer node with sensible defaults."""
    data: dict[str, object] = {
        'name': 'Example',
        'slug': 'example',
        'url': 'https://mcp.example.com/mcp',
    }
    data.update(overrides)
    data.setdefault('id', data['slug'])
    return common_models.MCPServer(**data)


def _make_tool(
    name: str,
    description: str | None = 'A tool',
    schema: dict | None = None,
) -> mock.MagicMock:
    """Build a mock MCP Tool object."""
    tool = mock.MagicMock()
    tool.name = name
    tool.description = description
    tool.input_schema = schema if schema is not None else {'type': 'object'}
    return tool


class BuildAuthTestCase(unittest.IsolatedAsyncioTestCase):
    """Test cases for _build_auth."""

    async def test_none_auth(self) -> None:
        server = _make_server(auth_type='none')
        headers, http_auth = await external_mcp._build_auth(server)
        self.assertIsNone(headers)
        self.assertIsNone(http_auth)

    @mock.patch('imbi.common.external_mcp.decrypt_config_value')
    async def test_static_auth(self, mock_decrypt: mock.MagicMock) -> None:
        mock_decrypt.return_value = 'secret-token'
        server = _make_server(
            auth_type='static',
            static_header='X-API-Key',
            static_value_encrypted='ciphertext',
        )
        headers, http_auth = await external_mcp._build_auth(server)
        self.assertEqual(headers, {'X-API-Key': 'secret-token'})
        self.assertIsNone(http_auth)
        mock_decrypt.assert_called_once_with('ciphertext')

    @mock.patch('imbi.common.external_mcp.decrypt_config_value')
    async def test_oauth_auth(self, mock_decrypt: mock.MagicMock) -> None:
        mock_decrypt.return_value = 'client-secret'
        server = _make_server(
            auth_type='oauth_client_credentials',
            oauth_token_url='https://auth.example.com/token',
            oauth_client_id='client-id',
            oauth_client_secret_encrypted='ciphertext',
            oauth_scope='read',
        )
        headers, http_auth = await external_mcp._build_auth(server)
        self.assertIsNone(headers)
        assert isinstance(http_auth, external_mcp.OAuthClientCredentialsAuth)
        # The HttpUrl token URL must be coerced to a plain string.
        self.assertIsInstance(http_auth._token_url, str)
        self.assertEqual(http_auth._token_url, str(server.oauth_token_url))
        mock_decrypt.assert_called_once_with('ciphertext')

    @mock.patch('imbi.common.external_mcp.decrypt_config_value')
    async def test_incomplete_auth_raises(
        self, mock_decrypt: mock.MagicMock
    ) -> None:
        oauth = _make_server(
            auth_type='oauth_client_credentials',
            oauth_token_url='https://auth.example.com/token',
            oauth_client_id='client-id',
            oauth_client_secret_encrypted='bad',
        )
        static = _make_server(
            auth_type='static',
            static_header='X-API-Key',
            static_value_encrypted='bad',
        )
        # A missing value, or an empty one.
        for server, decrypted in (
            (static, None),
            (static, ''),
            (oauth, None),
            (oauth, ''),
        ):
            mock_decrypt.return_value = decrypted
            with self.assertRaises(ValueError):
                await external_mcp._build_auth(server)

    @mock.patch('imbi.common.external_mcp.decrypt_config_value')
    async def test_oauth_auth_uses_server_tls_and_timeout(
        self, mock_decrypt: mock.MagicMock
    ) -> None:
        mock_decrypt.return_value = 'client-secret'
        server = _make_server(
            auth_type='oauth_client_credentials',
            oauth_token_url='https://auth.example.com/token',
            oauth_client_id='client-id',
            oauth_client_secret_encrypted='ciphertext',
            verify_ssl=False,
            timeout=7,
        )
        _, http_auth = await external_mcp._build_auth(server)
        assert isinstance(http_auth, external_mcp.OAuthClientCredentialsAuth)
        self.assertFalse(http_auth._verify_ssl)
        self.assertEqual(http_auth._timeout_s, 7.0)

    async def test_static_ref_uses_the_resolver(self) -> None:
        server = _make_server(
            auth_type='static',
            static_header='Authorization',
            static_value_ref='secret://production/mcp/token',
        )
        resolver = mock.AsyncMock(return_value={'static_value': 'Bearer x'})
        external_mcp.set_credential_resolver(resolver)
        self.addCleanup(external_mcp.set_credential_resolver, None)
        headers, _ = await external_mcp._build_auth(server)
        self.assertEqual(headers, {'Authorization': 'Bearer x'})
        resolver.assert_awaited_once_with(server)

    async def test_install_without_a_token_installs_no_resolver(self) -> None:
        external_mcp.set_credential_resolver(mock.AsyncMock())
        with self.assertLogs('imbi.common.external_mcp', 'INFO'):
            external_mcp.install_credential_resolver('http://api', '')
        self.assertIsNone(external_mcp._credential_resolver)
        external_mcp.install_credential_resolver('http://api', 'ik_x')
        self.addCleanup(external_mcp.set_credential_resolver, None)
        self.assertIsNotNone(external_mcp._credential_resolver)

    async def test_resolver_sends_the_connection_urls(self) -> None:
        server = _make_server(
            id='srv-1',
            auth_type='oauth_client_credentials',
            oauth_token_url='https://auth.example.com/token',
            oauth_client_id='client-id',
            oauth_client_secret_ref='secret://production/mcp/token',
        )
        response = mock.MagicMock(is_error=False)
        response.json.return_value = {'oauth_client_secret': 's'}
        client = mock.AsyncMock()
        client.post.return_value = response
        client.__aenter__.return_value = client
        with mock.patch.object(external_mcp.api, 'Imbi', return_value=client):
            external_mcp.install_credential_resolver('http://api', 'ik_x')
            self.addCleanup(external_mcp.set_credential_resolver, None)
            assert external_mcp._credential_resolver is not None
            await external_mcp._credential_resolver(server)
        client.post.assert_awaited_once_with(
            '/mcp-servers/srv-1/credentials',
            json={
                'url': 'https://mcp.example.com/mcp',
                'oauth_token_url': 'https://auth.example.com/token',
                'auth_type': 'oauth_client_credentials',
                'verify_ssl': True,
            },
        )

    async def test_ref_without_resolver_raises(self) -> None:
        server = _make_server(
            auth_type='static',
            static_header='Authorization',
            static_value_ref='secret://production/mcp/token',
        )
        external_mcp.set_credential_resolver(None)
        with self.assertRaisesRegex(RuntimeError, 'no API token'):
            await external_mcp._build_auth(server)

    async def test_resolver_error_gives_the_api_detail(self) -> None:
        server = _make_server(
            id='srv-1',
            auth_type='static',
            static_header='Authorization',
            static_value_ref='secret://production/mcp/token',
        )
        response = mock.MagicMock(is_error=True, status_code=403)
        response.json.return_value = {'detail': 'binding does not list it'}
        client = mock.AsyncMock()
        client.post.return_value = response
        client.__aenter__.return_value = client
        with mock.patch.object(external_mcp.api, 'Imbi', return_value=client):
            external_mcp.install_credential_resolver('http://api', 'ik_x')
            self.addCleanup(external_mcp.set_credential_resolver, None)
            with self.assertRaisesRegex(
                RuntimeError, '403: binding does not list it'
            ):
                await external_mcp._build_auth(server)

    async def test_unused_ref_is_not_resolved(self) -> None:
        server = _make_server(
            auth_type='none',
            static_header='Authorization',
            static_value_ref='secret://production/mcp/token',
        )
        resolver = mock.AsyncMock()
        external_mcp.set_credential_resolver(resolver)
        self.addCleanup(external_mcp.set_credential_resolver, None)
        self.assertEqual((None, None), await external_mcp._build_auth(server))
        resolver.assert_not_awaited()

    async def test_resolver_failure_raises_the_cause(self) -> None:
        server = _make_server(
            auth_type='static',
            static_header='Authorization',
            static_value_ref='secret://production/mcp/token',
        )
        resolver = mock.AsyncMock(side_effect=OSError('403 Forbidden'))
        external_mcp.set_credential_resolver(resolver)
        self.addCleanup(external_mcp.set_credential_resolver, None)
        with self.assertRaisesRegex(RuntimeError, '403 Forbidden'):
            await external_mcp._build_auth(server)


class OAuthClientCredentialsAuthTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    """Test cases for the OAuth client-credentials httpx auth."""

    async def test_fetches_and_caches_token(self) -> None:
        auth = external_mcp.OAuthClientCredentialsAuth(
            token_url='https://auth.example.com/token',
            client_id='id',
            client_secret='secret',
            scope='read',
            verify_ssl=False,
        )

        mock_response = mock.MagicMock()
        mock_response.json.return_value = {
            'access_token': 'tok-123',
            'expires_in': 3600,
        }
        mock_response.raise_for_status = mock.MagicMock()

        mock_client = mock.AsyncMock()
        mock_client.post.return_value = mock_response
        mock_client.__aenter__.return_value = mock_client

        with mock.patch(
            'imbi.common.external_mcp.httpx2.AsyncClient',
            return_value=mock_client,
        ) as mock_client_cls:
            request = httpx2.Request('GET', 'https://mcp.example.com')
            flow = auth.async_auth_flow(request)
            sent = await flow.__anext__()
            self.assertEqual(sent.headers['Authorization'], 'Bearer tok-123')
            with self.assertRaises(StopAsyncIteration):
                await flow.__anext__()

        # The token request uses the server's TLS check and timeout.
        self.assertFalse(mock_client_cls.call_args.kwargs['verify'])
        # Posted with scope and client credentials.
        posted = mock_client.post.call_args.kwargs['data']
        self.assertEqual(posted['grant_type'], 'client_credentials')
        self.assertEqual(posted['scope'], 'read')
        # Token is cached; not expired on a fresh fetch.
        self.assertFalse(auth._is_expired())


class ConnectAndRegisterTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    """Test cases for connecting to servers and registering tools."""

    @staticmethod
    def _patch_session(
        manager: external_mcp.ExternalMCPManager,
        tools: list,
    ) -> mock.AsyncMock:
        session = mock.AsyncMock()
        list_result = mock.MagicMock()
        list_result.tools = tools
        session.list_tools.return_value = list_result

        async def fake_open(server: object) -> mock.AsyncMock:
            manager._sessions[server.slug] = session  # type: ignore
            return session

        manager._open_session = fake_open  # type: ignore
        return session

    async def test_namespacing_and_ignored_tools(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        server = _make_server(
            slug='svc',
            ignored_tools=['hidden'],
        )
        self._patch_session(
            manager,
            [_make_tool('listed'), _make_tool('hidden')],
        )
        await manager._connect_server(server)
        self.assertEqual(manager.get_tool_names(), ['mcp_svc_listed'])
        self.assertTrue(manager.has_tool('mcp_svc_listed'))
        self.assertFalse(manager.has_tool('mcp_svc_hidden'))
        tool = manager.get_tools()[0]
        self.assertEqual(tool['description'], 'A tool')
        self.assertEqual(tool['input_schema'], {'type': 'object'})

    async def test_tool_prefix_override(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        server = _make_server(slug='svc', tool_prefix='custom')
        self._patch_session(manager, [_make_tool('thing')])
        await manager._connect_server(server)
        self.assertEqual(manager.get_tool_names(), ['mcp_custom_thing'])

    async def test_invalid_name_sanitized(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        server = _make_server(slug='svc')
        self._patch_session(manager, [_make_tool('weird name!')])
        await manager._connect_server(server)
        self.assertEqual(manager.get_tool_names(), ['mcp_svc_weird_name_'])

    async def test_collision_skipped(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        server = _make_server(slug='svc')
        self._patch_session(manager, [_make_tool('dup'), _make_tool('dup')])
        await manager._connect_server(server)
        self.assertEqual(manager.get_tool_names(), ['mcp_svc_dup'])

    async def test_overlong_name_truncated(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        server = _make_server(slug='svc')
        # A name long enough to blow past the 128-char limit must be
        # truncated to a valid length rather than registered as-is.
        self._patch_session(manager, [_make_tool('x' * 200)])
        await manager._connect_server(server)
        names = manager.get_tool_names()
        self.assertEqual(len(names), 1)
        self.assertEqual(len(names[0]), 128)

    async def test_connect_failure_is_resilient(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        server = _make_server(slug='svc')

        async def fail(_server: object) -> object:
            raise RuntimeError('boom')

        manager._open_session = fail  # type: ignore
        await manager._connect_server(server)
        self.assertEqual(manager.get_tool_names(), [])

    async def test_discovery_timeout_stops_session_task(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        server = _make_server(slug='svc', timeout=1)
        session = mock.AsyncMock()
        session.list_tools.side_effect = asyncio.Event().wait
        holder = asyncio.create_task(asyncio.Event().wait())

        async def fake_open(_server: object) -> mock.AsyncMock:
            manager._session_tasks['svc'] = holder
            return session

        manager._open_session = fake_open  # type: ignore
        await manager._connect_server(server)
        self.assertTrue(holder.cancelled())
        self.assertEqual(manager.get_tool_names(), [])

    async def test_connect_propagates_cancellation(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        server = _make_server(slug='svc')

        async def cancel(_server: object) -> object:
            raise asyncio.CancelledError

        manager._open_session = cancel  # type: ignore
        with self.assertRaises(asyncio.CancelledError):
            await manager._connect_server(server)

    async def test_initialize_reads_servers(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        server = _make_server(slug='svc')
        self._patch_session(manager, [_make_tool('thing')])
        db = mock.AsyncMock()
        with mock.patch(
            'imbi.common.external_mcp.get_enabled_mcp_servers',
            return_value=[server],
        ):
            await manager.initialize(db)
        self.assertTrue(manager.is_initialized)
        self.assertEqual(manager.get_tool_names(), ['mcp_svc_thing'])


class ExecuteToolTestCase(unittest.IsolatedAsyncioTestCase):
    """Test cases for ExternalMCPManager.execute_tool."""

    async def test_unknown_tool(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        content, is_error = await manager.execute_tool('mcp_x_y', {})
        self.assertIn('Unknown MCP tool', content)
        self.assertTrue(is_error)

    async def test_session_missing(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        manager._tool_routes['mcp_x_y'] = ('gone', 'y')
        content, is_error = await manager.execute_tool('mcp_x_y', {})
        self.assertIn('not connected', content)
        self.assertTrue(is_error)

    async def test_success(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        session = mock.AsyncMock()
        block = mock.MagicMock()
        block.text = '{"ok": true}'
        call_result = mock.MagicMock()
        call_result.content = [block]
        call_result.is_error = False
        session.call_tool.return_value = call_result
        manager._sessions['svc'] = session
        manager._tool_routes['mcp_svc_thing'] = ('svc', 'thing')
        content, is_error = await manager.execute_tool(
            'mcp_svc_thing', {'a': 1}
        )
        self.assertEqual(content, '{"ok": true}')
        self.assertFalse(is_error)
        session.call_tool.assert_awaited_once_with('thing', {'a': 1})

    async def test_tool_returns_error(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        session = mock.AsyncMock()
        block = mock.MagicMock()
        block.text = 'kaboom'
        call_result = mock.MagicMock()
        call_result.content = [block]
        call_result.is_error = True
        session.call_tool.return_value = call_result
        manager._sessions['svc'] = session
        manager._tool_routes['mcp_svc_thing'] = ('svc', 'thing')
        content, is_error = await manager.execute_tool('mcp_svc_thing', {})
        payload = json.loads(content)
        self.assertIn('error', payload)
        self.assertEqual(payload['detail'], 'kaboom')
        self.assertTrue(is_error)

    async def test_call_raises(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        session = mock.AsyncMock()
        session.call_tool.side_effect = RuntimeError('down')
        manager._sessions['svc'] = session
        manager._tool_routes['mcp_svc_thing'] = ('svc', 'thing')
        content, is_error = await manager.execute_tool('mcp_svc_thing', {})
        self.assertIn('failed', content)
        self.assertTrue(is_error)
        # Exception message preserved in detail for the model.
        payload = json.loads(content)
        self.assertEqual(payload['detail'], 'down')


class ReconnectTestCase(unittest.IsolatedAsyncioTestCase):
    """A call to a server whose session is gone reopens it once."""

    def setUp(self) -> None:
        self.manager = external_mcp.ExternalMCPManager('org-1')
        self.manager._servers['svc'] = _make_server(slug='svc')
        self.manager._tool_routes['mcp_svc_thing'] = ('svc', 'thing')
        self.session = mock.AsyncMock()
        block = mock.MagicMock()
        block.text = 'ok'
        self.session.call_tool.return_value = mock.MagicMock(
            content=[block], is_error=False
        )

    async def test_reconnects_and_retries_call(self) -> None:
        self.manager._open_session = mock.AsyncMock(  # type: ignore
            return_value=self.session
        )
        content, is_error = await self.manager.execute_tool(
            'mcp_svc_thing', {}
        )
        self.assertEqual((content, is_error), ('ok', False))
        self.session.call_tool.assert_awaited_once_with('thing', {})

    async def test_failed_reconnect_waits_before_next_attempt(self) -> None:
        opener = mock.AsyncMock(side_effect=RuntimeError('502'))
        self.manager._open_session = opener  # type: ignore
        for _ in range(2):
            content, is_error = await self.manager.execute_tool(
                'mcp_svc_thing', {}
            )
            self.assertIn('not connected', content)
            self.assertTrue(is_error)
        opener.assert_awaited_once()

        # After the delay, the next call tries again.
        self.manager._reconnect_after['svc'] = 0.0
        opener.side_effect = None
        opener.return_value = self.session
        content, is_error = await self.manager.execute_tool(
            'mcp_svc_thing', {}
        )
        self.assertEqual((content, is_error), ('ok', False))
        self.assertEqual(opener.await_count, 2)

    async def test_queued_reconnect_skips_after_aclose(self) -> None:
        opener = mock.AsyncMock(return_value=self.session)
        self.manager._open_session = opener  # type: ignore
        lock = self.manager._reconnect_locks.setdefault('svc', asyncio.Lock())
        await lock.acquire()
        pending = asyncio.create_task(self.manager._reconnect('svc'))
        await asyncio.sleep(0)
        await self.manager.aclose()
        lock.release()
        self.assertIsNone(await pending)
        opener.assert_not_awaited()

    async def test_queued_reconnect_skips_during_aclose(self) -> None:
        opener = mock.AsyncMock(return_value=self.session)
        self.manager._open_session = opener  # type: ignore
        lock = self.manager._reconnect_locks.setdefault('svc', asyncio.Lock())
        await lock.acquire()

        async def session_task() -> None:
            # Release the lock while aclose() waits on this task.
            try:
                await asyncio.get_running_loop().create_future()
            finally:
                lock.release()
                await asyncio.sleep(0)
                await asyncio.sleep(0)

        self.manager._tasks.append(asyncio.create_task(session_task()))
        pending = asyncio.create_task(self.manager._reconnect('svc'))
        await asyncio.sleep(0)
        await self.manager.aclose()
        self.assertIsNone(await pending)
        opener.assert_not_awaited()


class _FakeClientSession:
    """Stand-in for ``mcp.ClientSession`` used as a context manager."""

    def __init__(
        self,
        *_args: object,
        client_info: mcp_types.Implementation | None = None,
    ) -> None:
        self.client_info = client_info
        self.initialize = mock.AsyncMock()
        result = mock.MagicMock()
        result.tools = [_make_tool('search')]
        self.list_tools = mock.AsyncMock(return_value=result)

    async def __aenter__(self) -> _FakeClientSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class OpenSessionTestCase(unittest.IsolatedAsyncioTestCase):
    """Test cases for _open_session transport wiring."""

    async def _run(
        self, server: common_models.MCPServer
    ) -> _FakeClientSession:
        manager = external_mcp.ExternalMCPManager('org-1')
        transport = mock.MagicMock()
        transport.__aenter__.return_value = (
            mock.MagicMock(),
            mock.MagicMock(),
        )
        with (
            mock.patch(
                'imbi.common.external_mcp.streamable_http.'
                'streamable_http_client',
                return_value=transport,
            ) as mock_client_ctx,
            mock.patch(
                'imbi.common.external_mcp.mcp.ClientSession',
                _FakeClientSession,
            ),
        ):
            result = await manager._open_session(server)
            self.assertIsInstance(result, _FakeClientSession)
            result.initialize.assert_awaited_once()  # type: ignore
            self.assertIn(server.slug, manager._sessions)
            await manager.aclose()
        transport.__aexit__.assert_awaited_once()
        # The HttpUrl must be coerced to a plain string for the client.
        passed_url = mock_client_ctx.call_args.args[0]
        self.assertIsInstance(passed_url, str)
        self.assertEqual(passed_url, str(server.url))
        return typing.cast('_FakeClientSession', result)

    async def test_session_sends_the_client_info(self) -> None:
        self.addCleanup(setattr, external_mcp, '_client_info', None)
        external_mcp.set_client_info('imbi-assistant', '1.2.3')
        with mock.patch('imbi.common.external_mcp.httpx2.AsyncClient'):
            session = await self._run(_make_server())
        self.assertEqual(
            session.client_info,
            mcp_types.Implementation(name='imbi-assistant', version='1.2.3'),
        )

    async def test_verify_ssl_sets_client_verify(self) -> None:
        for verify_ssl in (True, False):
            with mock.patch(
                'imbi.common.external_mcp.httpx2.AsyncClient'
            ) as mock_client:
                await self._run(_make_server(verify_ssl=verify_ssl))
            mock_client.assert_called_once()
            self.assertIs(mock_client.call_args.kwargs['verify'], verify_ssl)

    @mock.patch('imbi.common.external_mcp.decrypt_config_value')
    @mock.patch('imbi.common.external_mcp.httpx2.AsyncClient')
    async def test_extra_headers_sent_auth_header_wins(
        self, mock_client: mock.MagicMock, mock_decrypt: mock.MagicMock
    ) -> None:
        mock_decrypt.return_value = 'secret-token'
        await self._run(
            _make_server(
                extra_headers={'X-Tenant': 'acme', 'x-api-key': 'stale'},
                auth_type='static',
                static_header='X-API-Key',
                static_value_encrypted='ciphertext',
            )
        )
        self.assertEqual(
            mock_client.call_args.kwargs['headers'],
            {'X-Tenant': 'acme', 'X-API-Key': 'secret-token'},
        )

    def test_extra_headers_parse_from_json_string(self) -> None:
        server = _make_server(extra_headers='{"X-Tenant": "acme"}')
        self.assertEqual(server.extra_headers, {'X-Tenant': 'acme'})

    async def test_initialize_failure_propagates(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        transport = mock.MagicMock()
        transport.__aenter__.side_effect = httpx2.ConnectError('refused')
        with mock.patch(
            'imbi.common.external_mcp.streamable_http.streamable_http_client',
            return_value=transport,
        ):
            with self.assertRaises(httpx2.ConnectError):
                await manager._open_session(_make_server())
        self.assertEqual(manager._sessions, {})


class SessionIsolationTestCase(unittest.IsolatedAsyncioTestCase):
    """A failing MCP client child task must not cancel the caller (#287)."""

    async def test_child_failure_does_not_cancel_lifespan_task(self) -> None:
        fail = anyio.Event()

        async def bad_gateway() -> None:
            await fail.wait()
            request = httpx2.Request('POST', 'https://mcp.example.com/mcp')
            raise httpx2.HTTPStatusError(
                '502 Bad Gateway',
                request=request,
                response=httpx2.Response(502, request=request),
            )

        @contextlib.asynccontextmanager
        async def fake_transport(
            *_args: object, **_kwargs: object
        ) -> collections.abc.AsyncGenerator[tuple[object, object]]:
            # Mirrors streamable_http_client: a task group whose child
            # raises from handle_request_async on a 502.
            async with anyio.create_task_group() as tg:
                tg.start_soon(bad_gateway)
                try:
                    yield mock.MagicMock(), mock.MagicMock()
                finally:
                    tg.cancel_scope.cancel()

        manager = external_mcp.ExternalMCPManager('org-1')

        with (
            mock.patch(
                'imbi.common.external_mcp.get_enabled_mcp_servers',
                mock.AsyncMock(return_value=[_make_server()]),
            ),
            mock.patch(
                'imbi.common.external_mcp.streamable_http.'
                'streamable_http_client',
                fake_transport,
            ),
            mock.patch(
                'imbi.common.external_mcp.mcp.ClientSession',
                _FakeClientSession,
            ),
            self.assertLogs('imbi.common.external_mcp', 'ERROR'),
        ):
            # This test task stands in for the ASGI lifespan task. Before
            # the fix, the failing child cancelled it here.
            await manager.initialize(mock.MagicMock())
            self.assertTrue(manager.has_tool('mcp_example_search'))
            fail.set()
            await asyncio.wait_for(
                asyncio.gather(*manager._tasks, return_exceptions=True),
                timeout=5,
            )
            # The failed server degrades on its own; its tools stay
            # registered so a later call can reconnect.
            self.assertNotIn('example', manager._sessions)
            self.assertTrue(manager.has_tool('mcp_example_search'))
            await manager.aclose()


class AcloseTestCase(unittest.IsolatedAsyncioTestCase):
    """Test cases for aclose."""

    async def test_aclose_resets_state(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        manager._tool_routes['x'] = ('s', 't')
        manager._tools = [{'name': 'x'}]
        manager._sessions['s'] = mock.AsyncMock()
        manager._initialized = True
        await manager.aclose()
        self.assertEqual(manager.get_tools(), [])
        self.assertFalse(manager.is_initialized)
        self.assertFalse(manager.has_tool('x'))

    async def test_aclose_suppresses_teardown_errors(self) -> None:
        async def broken() -> None:
            try:
                await asyncio.sleep(3600)
            finally:
                raise ExceptionGroup('teardown', [RuntimeError('scope')])

        manager = external_mcp.ExternalMCPManager('org-1')
        task = asyncio.create_task(broken())
        await asyncio.sleep(0)
        manager._tasks.append(task)
        await manager.aclose()
        self.assertFalse(manager.is_initialized)


class ModuleLevelTestCase(unittest.IsolatedAsyncioTestCase):
    """Test cases for the managers of each organization."""

    async def asyncTearDown(self) -> None:
        await external_mcp.aclose()

    async def test_each_organization_gets_its_own_manager(self) -> None:
        db = mock.AsyncMock()
        with mock.patch(
            'imbi.common.external_mcp.get_enabled_mcp_servers',
            return_value=[],
        ) as read:
            first = await external_mcp.get_manager(db, 'org-1')
            again = await external_mcp.get_manager(db, 'org-1')
            other = await external_mcp.get_manager(db, 'org-2')
        self.assertIs(first, again)
        self.assertIsNot(first, other)
        self.assertTrue(first.is_initialized)
        # Each organization reads only its own servers, once.
        self.assertEqual(
            [c.args[1] for c in read.await_args_list], ['org-1', 'org-2']
        )

    async def test_failed_read_is_not_kept(self) -> None:
        db = mock.AsyncMock()
        with mock.patch.object(
            external_mcp.ExternalMCPManager,
            'initialize',
            side_effect=RuntimeError('boom'),
        ):
            manager = await external_mcp.get_manager(db, 'org-1')
        self.assertFalse(manager.is_initialized)
        self.assertNotIn('org-1', external_mcp._managers)

    async def test_cancelled_initialize_closes_the_manager(self) -> None:
        db = mock.AsyncMock()
        aclose = mock.AsyncMock()
        with (
            mock.patch.object(
                external_mcp.ExternalMCPManager,
                'initialize',
                side_effect=asyncio.CancelledError,
            ),
            mock.patch.object(
                external_mcp.ExternalMCPManager, 'aclose', aclose
            ),
            self.assertRaises(asyncio.CancelledError),
        ):
            await external_mcp.get_manager(db, 'org-1')
        aclose.assert_awaited_once()
        self.assertNotIn('org-1', external_mcp._managers)

    async def test_reinitialize_replaces_only_that_organization(self) -> None:
        db = mock.AsyncMock()
        with mock.patch(
            'imbi.common.external_mcp.get_enabled_mcp_servers',
            return_value=[],
        ):
            old = await external_mcp.get_manager(db, 'org-1')
            other = await external_mcp.get_manager(db, 'org-2')
            success, count = await external_mcp.reinitialize(db, 'org-1')
            new = await external_mcp.get_manager(db, 'org-1')
        self.assertTrue(success)
        self.assertEqual(count, 0)
        self.assertIsNot(old, new)
        self.assertIs(other, await external_mcp.get_manager(db, 'org-2'))

    async def test_lifespan_closes_every_manager(self) -> None:
        db = mock.AsyncMock()
        with mock.patch(
            'imbi.common.external_mcp.get_enabled_mcp_servers',
            return_value=[],
        ):
            async with external_mcp.lifespan():
                await external_mcp.get_manager(db, 'org-1')
        self.assertEqual(external_mcp._managers, {})


class GetEnabledMCPServersTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    async def test_returns_empty(self) -> None:
        db = mock.AsyncMock()
        db.execute.return_value = []
        servers = await external_mcp.get_enabled_mcp_servers(db, 'org-1')
        self.assertEqual(servers, [])
        # Only the servers of the organization are read.
        self.assertEqual(db.execute.await_args.args[1], {'org_id': 'org-1'})

    async def test_parses_servers(self) -> None:
        db = mock.AsyncMock()
        db.execute.return_value = [{'s': {'raw': 'data'}}]
        with mock.patch('imbi.common.graph.parse_agtype') as mc:
            mc.return_value = {
                'name': 'Example',
                'slug': 'example',
                'url': 'https://mcp.example.com/mcp',
                'enabled': True,
            }
            servers = await external_mcp.get_enabled_mcp_servers(db, 'org-1')
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0].slug, 'example')
        self.assertEqual(str(servers[0].url), 'https://mcp.example.com/mcp')

    async def test_skips_invalid_rows(self) -> None:
        db = mock.AsyncMock()
        db.execute.return_value = [
            {'s': {'raw': 'bad'}},
            {'s': {'raw': 'good'}},
        ]
        valid = {
            'name': 'Example',
            'slug': 'example',
            'url': 'https://mcp.example.com/mcp',
            'enabled': True,
        }
        with mock.patch('imbi.common.graph.parse_agtype') as mc:
            # First row is missing required fields and fails validation;
            # the loader must skip it and still return the valid one.
            mc.side_effect = [{'enabled': True}, valid]
            servers = await external_mcp.get_enabled_mcp_servers(db, 'org-1')
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0].slug, 'example')


class SyncEnabledTestCase(unittest.IsolatedAsyncioTestCase):
    """A server that an admin disables stops at the next turn."""

    def _manager(self) -> external_mcp.ExternalMCPManager:
        manager = external_mcp.ExternalMCPManager('org-1')
        for slug in ('on', 'off'):
            manager._servers[slug] = _make_server(slug=slug)
            name = f'mcp_{slug}_t'
            manager._tool_routes[name] = (slug, 't')
            manager._tools.append({'name': name})
            manager._sessions[slug] = mock.AsyncMock()
        manager._configs = external_mcp._configs(
            list(manager._servers.values())
        )
        return manager

    async def test_disabled_server_is_hidden_and_refused(self) -> None:
        manager = self._manager()
        with mock.patch.object(
            external_mcp,
            'get_enabled_mcp_servers',
            return_value=[_make_server(slug='on')],
        ):
            await manager.sync_enabled(mock.AsyncMock())
        self.assertEqual(['mcp_on_t'], manager.get_tool_names())
        content, is_error = await manager.execute_tool('mcp_off_t', {})
        self.assertTrue(is_error)
        self.assertIn('disabled', content)
        manager._sessions['off'].call_tool.assert_not_awaited()

    async def test_read_failure_disables_all(self) -> None:
        manager = self._manager()
        with mock.patch.object(
            external_mcp,
            'get_enabled_mcp_servers',
            side_effect=RuntimeError('graph down'),
        ):
            await manager.sync_enabled(mock.AsyncMock())
        self.assertEqual([], manager.get_tools())

    async def test_enabled_again_comes_back(self) -> None:
        manager = self._manager()
        manager._disabled = {'off'}
        with mock.patch.object(
            external_mcp,
            'get_enabled_mcp_servers',
            return_value=[_make_server(slug='on'), _make_server(slug='off')],
        ):
            await manager.sync_enabled(mock.AsyncMock())
        self.assertEqual(['mcp_on_t', 'mcp_off_t'], manager.get_tool_names())

    async def _sync_with_reload(
        self,
        manager: external_mcp.ExternalMCPManager,
        servers: list[common_models.MCPServer],
    ) -> mock.AsyncMock:
        with (
            mock.patch.object(
                external_mcp, 'get_enabled_mcp_servers', return_value=servers
            ),
            mock.patch.object(manager, '_connect_server') as connect,
        ):
            await manager.sync_enabled(mock.AsyncMock())
        return connect

    async def test_changed_settings_connect_again(self) -> None:
        """A reconnect must not use the old settings or credentials."""
        manager = self._manager()
        old_session = manager._sessions['off']
        changed = _make_server(slug='off', static_value_encrypted='new')
        servers = [_make_server(slug='on'), changed]
        connect = await self._sync_with_reload(manager, servers)
        self.assertEqual(
            [mock.call(s) for s in servers], connect.await_args_list
        )
        self.assertNotIn(old_session, manager._sessions.values())
        self.assertEqual(external_mcp._configs(servers), manager._configs)

    async def test_added_server_connects(self) -> None:
        manager = self._manager()
        servers = [
            _make_server(slug='on'),
            _make_server(slug='off'),
            _make_server(slug='new'),
        ]
        connect = await self._sync_with_reload(manager, servers)
        self.assertEqual(3, connect.await_count)

    async def test_health_change_does_not_connect_again(self) -> None:
        manager = self._manager()
        servers = [
            _make_server(slug='on', status='degraded', last_error='x'),
            _make_server(slug='off'),
        ]
        connect = await self._sync_with_reload(manager, servers)
        connect.assert_not_awaited()
        self.assertEqual(['mcp_on_t', 'mcp_off_t'], manager.get_tool_names())

    async def test_failed_server_connects_again_after_delay(self) -> None:
        manager = self._manager()
        down = _make_server(slug='down')
        manager._configs['down'] = external_mcp._configs([down])['down']
        servers = [_make_server(slug='on'), _make_server(slug='off'), down]
        manager._reconnect_after['down'] = 0.0
        connect = await self._sync_with_reload(manager, servers)
        connect.assert_called_once_with(down)
        # A second turn inside the delay does not connect again.
        connect = await self._sync_with_reload(manager, servers)
        connect.assert_not_called()

    async def test_no_retry_while_connect_runs(self) -> None:
        """A retry must not replace a connect that is still discovering
        tools, after the retry delay."""
        manager = self._manager()
        down = _make_server(slug='down')
        manager._configs['down'] = external_mcp._configs([down])['down']
        manager._reconnect_after['down'] = 0.0
        manager._connecting['down'] = object()
        servers = [_make_server(slug='on'), _make_server(slug='off'), down]
        connect = await self._sync_with_reload(manager, servers)
        connect.assert_not_called()

    async def test_failed_connect_delays_retry(self) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')
        down = _make_server(slug='down')
        with mock.patch.object(
            manager, '_open_and_list', side_effect=RuntimeError('down')
        ):
            await manager._connect_server(down)
        self.assertNotIn('down', manager._connecting)
        self.assertGreater(
            manager._reconnect_after['down'], external_mcp.time.monotonic()
        )

    async def test_server_disabled_while_connecting_stays_disabled(
        self,
    ) -> None:
        manager = self._manager()
        new = _make_server(slug='new')
        manager._configs['new'] = external_mcp._configs([new])['new']
        manager._reconnect_after['new'] = float('inf')  # still connecting
        await self._sync_with_reload(
            manager, [_make_server(slug='on'), _make_server(slug='off')]
        )
        # The connect completes after the read that disabled the server.
        manager._servers['new'] = new
        manager._tool_routes['mcp_new_t'] = ('new', 't')
        manager._tools.append({'name': 'mcp_new_t'})
        self.assertNotIn('mcp_new_t', manager.get_tool_names())

    async def test_connect_from_before_a_reload_publishes_nothing(
        self,
    ) -> None:
        manager = external_mcp.ExternalMCPManager('org-1')

        async def build_auth(
            server: common_models.MCPServer,
        ) -> tuple[None, None]:
            await manager.aclose()  # a reload runs during the connect
            return None, None

        with (
            mock.patch.object(external_mcp, '_build_auth', build_auth),
            self.assertRaises(RuntimeError),
        ):
            await manager._open_session(_make_server(slug='old'))
        self.assertEqual({}, manager._sessions)

    async def test_connect_during_aclose_teardown_publishes_nothing(
        self,
    ) -> None:
        """A connect in _build_auth while aclose() waits for its session
        tasks must not keep a session."""
        manager = external_mcp.ExternalMCPManager('org-1')
        in_auth = asyncio.Event()
        resume = asyncio.Event()

        async def build_auth(
            server: common_models.MCPServer,
        ) -> tuple[None, None]:
            in_auth.set()
            await resume.wait()
            return None, None

        async def session_task() -> None:
            try:
                await asyncio.get_running_loop().create_future()
            finally:
                # The connect continues while aclose() waits here.
                resume.set()
                await asyncio.gather(connect, return_exceptions=True)

        with mock.patch.object(external_mcp, '_build_auth', build_auth):
            connect = asyncio.create_task(
                manager._open_session(_make_server(slug='old'))
            )
            await in_auth.wait()
            manager._tasks.append(asyncio.create_task(session_task()))
            await asyncio.sleep(0)
            await manager.aclose()
            with self.assertRaises(RuntimeError):
                await connect
        self.assertEqual({}, manager._sessions)
        self.assertEqual([], manager._tasks)

    async def test_read_during_aclose_teardown_exposes_no_old_tools(
        self,
    ) -> None:
        """A read with no servers while aclose() waits must not expose
        the tools of the old servers."""
        manager = self._manager()
        blocked = asyncio.Event()
        release = asyncio.Event()

        async def session_task() -> None:
            try:
                await asyncio.get_running_loop().create_future()
            finally:
                blocked.set()
                await release.wait()

        manager._tasks.append(asyncio.create_task(session_task()))
        await asyncio.sleep(0)
        closing = asyncio.create_task(manager.aclose())
        await blocked.wait()
        with mock.patch.object(
            external_mcp, 'get_enabled_mcp_servers', return_value=[]
        ):
            await manager.sync_enabled(mock.AsyncMock())
        self.assertEqual([], manager.get_tools())
        _, is_error = await manager.execute_tool('mcp_on_t', {})
        self.assertTrue(is_error)
        manager._sessions['on'].call_tool.assert_not_awaited()
        release.set()
        await closing

    async def test_connect_with_stale_generation_publishes_nothing(
        self,
    ) -> None:
        """A reconnect scheduled before a reload uses the generation from
        when it was scheduled."""
        manager = external_mcp.ExternalMCPManager('org-1')
        generation = manager._generation
        await manager.aclose()
        with (
            mock.patch.object(
                external_mcp,
                '_build_auth',
                mock.AsyncMock(return_value=(None, None)),
            ),
            self.assertRaises(RuntimeError),
        ):
            await manager._open_session(_make_server(slug='old'), generation)
        self.assertEqual({}, manager._sessions)

    async def test_replaced_manager_does_not_reload(self) -> None:
        manager = self._manager()
        manager._retired = True
        connect = await self._sync_with_reload(
            manager, [_make_server(slug='new')]
        )
        connect.assert_not_awaited()

    async def test_older_read_does_not_reload(self) -> None:
        manager = self._manager()
        manager._sync_seq = 5
        with mock.patch.object(manager, '_connect_server') as connect:
            await manager._reload_if_changed([_make_server(slug='x')], 4)
        connect.assert_not_awaited()

    async def test_read_that_goes_stale_during_teardown_connects_nothing(
        self,
    ) -> None:
        """A newer read that starts while aclose() waits finds no settings,
        so it reloads, and the older read does not connect."""
        manager = self._manager()
        close = manager.aclose

        async def aclose() -> None:
            await close()
            manager._sync_seq += 1  # a newer read starts
            self.assertEqual({}, manager._configs)

        with (
            mock.patch.object(manager, 'aclose', aclose),
            mock.patch.object(manager, '_connect_server') as connect,
        ):
            await manager._reload_if_changed([_make_server(slug='x')], 0)
        connect.assert_not_awaited()

    async def test_no_graph_disables_all(self) -> None:
        manager = self._manager()
        await manager.sync_enabled(None)
        self.assertEqual([], manager.get_tools())

    async def test_older_read_does_not_replace_newer(self) -> None:
        manager = self._manager()
        slow_started = asyncio.Event()
        release = asyncio.Event()

        async def fake_read(
            db: object, org_id: str
        ) -> list[common_models.MCPServer]:
            if db == 'slow':
                slow_started.set()
                await release.wait()
                return [_make_server(slug='on'), _make_server(slug='off')]
            return [_make_server(slug='on')]

        with mock.patch.object(
            external_mcp, 'get_enabled_mcp_servers', side_effect=fake_read
        ):
            slow = asyncio.create_task(manager.sync_enabled('slow'))  # type: ignore[arg-type]
            await slow_started.wait()
            await manager.sync_enabled(mock.AsyncMock())
            release.set()
            await slow
        self.assertEqual(['mcp_on_t'], manager.get_tool_names())

    async def test_failed_read_hides_tools_for_its_turn(self) -> None:
        manager = self._manager()
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_read(
            db: object, org_id: str
        ) -> list[common_models.MCPServer]:
            if db == 'fail':
                started.set()
                await release.wait()
                raise RuntimeError('graph down')
            return [_make_server(slug='on'), _make_server(slug='off')]

        async def failing_turn() -> tuple[
            list[dict[str, typing.Any]], tuple[str, bool]
        ]:
            await manager.sync_enabled('fail')  # type: ignore[arg-type]
            return (
                manager.get_tools(),
                await manager.execute_tool('mcp_on_t', {}),
            )

        with mock.patch.object(
            external_mcp, 'get_enabled_mcp_servers', side_effect=fake_read
        ):
            turn = asyncio.create_task(failing_turn())
            await started.wait()
            await manager.sync_enabled(mock.AsyncMock())
            release.set()
            tools, (_content, is_error) = await turn
        self.assertEqual([], tools)
        self.assertTrue(is_error)
        manager._sessions['on'].call_tool.assert_not_awaited()
        self.assertEqual(['mcp_on_t', 'mcp_off_t'], manager.get_tool_names())

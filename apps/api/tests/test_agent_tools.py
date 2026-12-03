"""Tests for the agent tool catalog."""

import json
import re
import typing
import unittest
from unittest import mock

import httpx2
from mcp import types as mcp_types

from imbi.api import agent_tools, app


def _operation(
    operation_id: str, **extra: typing.Any
) -> dict[str, typing.Any]:
    return {
        'operationId': operation_id,
        'summary': operation_id,
        'description': f'Do {operation_id}.\n\nMore text.',
        'responses': {'200': {'description': 'OK'}},
        **extra,
    }


SPEC: dict[str, typing.Any] = {
    'openapi': '3.1.0',
    'info': {'title': 'Imbi', 'version': '1'},
    'paths': {
        '/api/users/me': {'get': _operation('get_me')},
        '/api/projects': {
            'get': _operation('list_projects'),
            'post': _operation('create_project'),
        },
        '/api/projects/{id}': {
            'delete': {
                **_operation('delete_project'),
                'parameters': [
                    {
                        'name': 'id',
                        'in': 'path',
                        'required': True,
                        'schema': {'type': 'string'},
                    }
                ],
            },
        },
        '/api/secrets': {
            'get': _operation('list_secrets', **{'x-imbi-ai-tool': False})
        },
        '/api/auth/login': {'post': _operation('login')},
    },
}


class CapabilityTestCase(unittest.TestCase):
    def test_capability(self) -> None:
        a = mcp_types.ToolAnnotations
        for annotations, expected in (
            (None, 'unknown'),
            (a(title='Only a title'), 'unknown'),
            (a(readOnlyHint=True), 'read'),
            (a(readOnlyHint=True, destructiveHint=True), 'read'),
            (a(destructiveHint=True), 'destructive'),
            (a(readOnlyHint=False), 'write'),
            (a(readOnlyHint=False, destructiveHint=False), 'write'),
        ):
            with self.subTest(annotations=annotations):
                self.assertEqual(agent_tools.capability(annotations), expected)

    def test_summary(self) -> None:
        self.assertIsNone(agent_tools._summary(None))
        self.assertEqual(
            agent_tools._summary('  First\nline.\n\nSecond.'), 'First line.'
        )
        long = agent_tools._summary('x' * 400)
        assert long is not None
        self.assertEqual(len(long), agent_tools.DESCRIPTION_LENGTH)
        self.assertTrue(long.endswith('…'))


class CatalogTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_imbi_tools(self) -> None:
        catalog = await agent_tools.build_catalog(SPEC)
        self.assertIsNone(catalog.error)
        tools = {t.key: t for t in catalog.tools}
        # Excluded: the auth route and the x-imbi-ai-tool: false route.
        self.assertEqual(
            sorted(tools),
            [
                'imbi.create_project',
                'imbi.delete_project',
                'imbi.get_me',
                'imbi.list_projects',
            ],
        )
        self.assertEqual(tools['imbi.list_projects'].capability, 'read')
        self.assertEqual(tools['imbi.create_project'].capability, 'write')
        self.assertEqual(
            tools['imbi.delete_project'].capability, 'destructive'
        )

    async def test_default_tools_are_read_tools_of_the_api(self) -> None:
        # The names come from the routes, so check them against the
        # tools that fastmcp makes from the real document.
        spec = app.create_app().openapi()
        defaults = agent_tools.default_tools()
        self.assertEqual(len(defaults), len(agent_tools.DEFAULT_ROUTES))
        catalog = await agent_tools.build_catalog(spec)
        tools = {t.key: t for t in catalog.tools}
        self.assertEqual(defaults - set(tools), set())
        for key in defaults:
            with self.subTest(key=key):
                self.assertEqual(tools[key].capability, 'read')
                # A name collision gives the second tool a suffix.
                self.assertNotIn(f'{key}_2', tools)
        self.assertEqual({k for k, t in tools.items() if t.default}, defaults)

    async def test_tool_names_are_unique(self) -> None:
        # fastmcp gives a colliding name a numeric suffix, which tells an
        # agent nothing about which route the tool calls.
        catalog = await agent_tools.build_catalog(app.create_app().openapi())
        keys = {tool.key for tool in catalog.tools}
        suffixed = sorted(
            key
            for key in keys
            if (match := re.fullmatch(r'(.+)_\d+', key)) and match[1] in keys
        )
        self.assertEqual(suffixed, [])

    def test_project_comment_tools_keep_their_names(self) -> None:
        # Agents store these keys, so they must keep calling the routes
        # under a project's documents.
        paths = app.create_app().openapi()['paths']
        prefix = (
            '/organizations/{org_slug}/projects/{project_id}'
            '/documents/{document_id}/comments'
        )
        names = {
            op['operationId'].split('_organizations__')[0]
            for path, item in paths.items()
            if path.startswith(prefix)
            for op in item.values()
            if isinstance(op, dict) and 'operationId' in op
        }
        self.assertEqual(
            names,
            {
                'acknowledge_comment',
                'create_comment_thread',
                'create_reply',
                'delete_comment',
                'list_comment_threads',
                'patch_comment',
                'patch_comment_thread',
            },
        )

    def test_with_default_tools(self) -> None:
        app.create_app()
        key = min(agent_tools.default_tools())
        merged = agent_tools.with_default_tools(
            {key: {'approval': True}, 'gh.pr': {}}
        )
        self.assertEqual(merged[key], {'approval': True})
        self.assertEqual(merged['gh.pr'], {})
        self.assertEqual(set(merged), agent_tools.default_tools() | {'gh.pr'})

    async def test_error(self) -> None:
        with self.assertLogs(agent_tools.LOGGER, 'ERROR'):
            catalog = await agent_tools.build_catalog({'paths': {}})
        self.assertEqual(catalog.tools, [])
        self.assertIsNotNone(catalog.error)
        # The built-in tools do not come from the OpenAPI document.
        self.assertEqual(
            [t.key for t in catalog.builtin_tools],
            ['builtin.Agent', 'builtin.Skill'],
        )

    async def test_builtin_tools(self) -> None:
        catalog = await agent_tools.build_catalog(SPEC)
        tools = {t.key: t for t in catalog.builtin_tools}
        self.assertEqual(sorted(tools), ['builtin.Agent', 'builtin.Skill'])
        self.assertEqual(tools['builtin.Skill'].name, 'Skill')
        self.assertEqual(tools['builtin.Skill'].capability, 'read')
        self.assertEqual(tools['builtin.Agent'].capability, 'unknown')
        self.assertTrue(tools['builtin.Agent'].description)
        # The Imbi tools do not hold them.
        self.assertFalse(
            [t for t in catalog.tools if t.key.startswith('builtin.')]
        )

    def test_error_codes(self) -> None:
        request = httpx2.Request('POST', 'https://mcp.example.com/mcp')

        def status(code: int) -> httpx2.HTTPStatusError:
            return httpx2.HTTPStatusError(
                'bad token',
                request=request,
                response=httpx2.Response(code, request=request),
            )

        wrapped = RuntimeError('session failed')
        wrapped.__cause__ = status(403)
        for err, expected in (
            (status(401), 'auth_failed'),
            (ExceptionGroup('task group', [status(401)]), 'auth_failed'),
            (wrapped, 'auth_failed'),
            (status(500), 'unreachable'),
            (httpx2.ReadTimeout('slow', request=request), 'timeout'),
            (ExceptionGroup('task group', [ValueError('x')]), 'unreachable'),
        ):
            with self.subTest(err=err):
                self.assertEqual(agent_tools._error_code(err), expected)


class CacheTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.valkey = mock.AsyncMock()
        self.catalog = agent_tools.AgentToolCatalog(
            generated_at='2026-10-06T12:00:00Z',  # type: ignore[arg-type]
        )
        patcher = mock.patch.object(
            agent_tools, 'build_catalog', return_value=self.catalog
        )
        self.build = patcher.start()
        self.addCleanup(patcher.stop)
        self.spec = mock.Mock(return_value=SPEC)

    async def test_cache_hit(self) -> None:
        self.valkey.get.return_value = self.catalog.model_dump_json().encode()
        result = await agent_tools.get_catalog(self.valkey, self.spec)
        self.assertEqual(result, self.catalog)
        self.build.assert_not_awaited()
        self.spec.assert_not_called()
        self.valkey.set.assert_not_awaited()

    async def test_cache_hit_has_current_builtin_tools(self) -> None:
        # A kept copy without the built-in tools, or with other ones,
        # gets the built-in tools of this release.
        entry = json.loads(self.catalog.model_dump_json())
        entry['builtin_tools'] = []
        self.valkey.get.return_value = json.dumps(entry).encode()
        result = await agent_tools.get_catalog(self.valkey, self.spec)
        self.assertEqual(
            result.builtin_tools, list(agent_tools.BUILTIN_CATALOG)
        )
        self.build.assert_not_awaited()

    async def test_cache_miss_stores(self) -> None:
        self.valkey.get.return_value = None
        result = await agent_tools.get_catalog(self.valkey, self.spec)
        self.assertEqual(result, self.catalog)
        self.build.assert_awaited_once_with(SPEC)
        self.valkey.set.assert_awaited_once_with(
            agent_tools.CACHE_KEY,
            self.catalog.model_dump_json(),
            ex=agent_tools.CACHE_TTL_SECONDS,
        )

    async def test_refresh_skips_cache(self) -> None:
        result = await agent_tools.get_catalog(
            self.valkey, self.spec, refresh=True
        )
        self.assertEqual(result, self.catalog)
        self.valkey.get.assert_not_awaited()
        self.build.assert_awaited_once()
        self.valkey.set.assert_awaited_once()

    async def test_entry_with_error_text_is_replaced(self) -> None:
        # An entry from an earlier release can hold the error text.
        entry = json.loads(self.catalog.model_dump_json())
        entry['error'] = 'connection refused: 10.0.0.5'
        self.valkey.get.return_value = json.dumps(entry).encode()
        result = await agent_tools.get_catalog(self.valkey, self.spec)
        self.assertEqual(result, self.catalog)
        self.build.assert_awaited_once()
        self.valkey.set.assert_awaited_once()

    async def test_grouped_entry_is_replaced(self) -> None:
        # An entry from an earlier release has the tools in groups.
        self.valkey.get.return_value = (
            b'{"groups": [], "generated_at": "2026-10-06T12:00:00Z"}'
        )
        result = await agent_tools.get_catalog(self.valkey, self.spec)
        self.assertEqual(result, self.catalog)
        self.build.assert_awaited_once()

    async def test_malformed_entry_is_replaced(self) -> None:
        self.valkey.get.return_value = b'{"tools": 1}'
        await agent_tools.get_catalog(self.valkey, self.spec)
        self.build.assert_awaited_once()
        self.valkey.set.assert_awaited_once()

    async def test_valkey_errors_are_ignored(self) -> None:
        self.valkey.get.side_effect = ConnectionError('down')
        self.valkey.set.side_effect = ConnectionError('down')
        result = await agent_tools.get_catalog(self.valkey, self.spec)
        self.assertEqual(result, self.catalog)

    async def test_without_valkey(self) -> None:
        result = await agent_tools.get_catalog(None, self.spec)
        self.assertEqual(result, self.catalog)
        self.build.assert_awaited_once()

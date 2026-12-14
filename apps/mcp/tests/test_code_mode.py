import asyncio
import functools
import json
import math
import os
import time
import typing
import unittest
from unittest import mock

import fastmcp
import httpx2
import uvicorn
from fastmcp import exceptions
from fastmcp import tools as fastmcp_tools
from fastmcp.experimental.transforms import code_mode as fastmcp_code_mode
from mcp import types as mcp_types
from starlette import middleware as starlette_middleware

from imbi.common import access_log
from imbi.common import mcp as common_mcp
from imbi.mcp import code_mode, server

API_URL = 'http://api'
ADMIN = 'Bearer admin'
READER = 'Bearer reader'


def _spec() -> dict[str, typing.Any]:
    ok = {'200': {'description': 'OK'}}
    project_id = {
        'name': 'project_id',
        'in': 'path',
        'required': True,
        'schema': {'type': 'string'},
    }
    return {
        'openapi': '3.1.0',
        'info': {'title': 'Imbi', 'version': '2.0.0'},
        'paths': {
            '/users/me': {
                'get': {'operationId': 'profile', 'responses': ok},
            },
            '/projects/': {
                'get': {
                    'operationId': 'list_projects',
                    'summary': 'List projects',
                    'description': (
                        'List projects\nin the organization.\n\n'
                        'Archived projects are left out.'
                    ),
                    'tags': ['Projects'],
                    'x-imbi-permission': ['project:read'],
                    'parameters': [
                        {
                            'name': 'filter',
                            'in': 'query',
                            'schema': {'type': 'string'},
                            'description': 'As field:op[:value].',
                        }
                    ],
                    'responses': ok,
                },
            },
            '/projects/{project_id}/archive': {
                'post': {
                    'operationId': 'archive_project',
                    'summary': 'Archive a project',
                    'tags': ['Projects'],
                    'x-imbi-permission': ['project:write'],
                    'parameters': [project_id],
                    'responses': ok,
                },
            },
            '/environments/': {
                'get': {
                    'operationId': 'list_environments',
                    'summary': 'List environments',
                    'tags': ['Environments'],
                    'responses': {
                        '200': {
                            'description': 'OK',
                            'content': {
                                'application/json': {
                                    'schema': {
                                        'type': 'array',
                                        'items': {'type': 'object'},
                                    }
                                }
                            },
                        }
                    },
                },
            },
            '/slow': {
                'get': {
                    'operationId': 'slow_report',
                    'summary': 'A slow report',
                    'tags': ['Reports'],
                    'responses': ok,
                },
            },
        },
    }


class _FakeApi:
    """imbi-api: an admin, a reader with ``project:read``, and records."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.profile_down = False
        self.drops: dict[str, int] = {}

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        credential = request.headers.get('authorization')
        if self.drops.get(key := f'{request.method} {path}'):
            self.drops[key] -= 1
            self.calls.append(f'dropped {key}')
            raise httpx2.RemoteProtocolError(
                'Server disconnected without sending a response.',
                request=request,
            )
        if path == '/users/me' and self.profile_down:
            return httpx2.Response(503)
        if path == '/users/me':
            if credential == READER:
                return httpx2.Response(
                    200,
                    json={'is_admin': False, 'permissions': ['project:read']},
                )
            return httpx2.Response(200, json={'is_admin': True})
        if path == '/slow':
            await asyncio.sleep(5)
        if path == '/environments/':
            return httpx2.Response(
                200, json=[{'slug': 'production'}, {'slug': 'staging'}]
            )
        if not path.startswith(('/projects/', '/slow')):
            return httpx2.Response(200, json=[])
        self.calls.append(f'{request.method} {path}')
        if 'forbidden' in path:
            return httpx2.Response(403, json={'detail': 'Forbidden'})
        if 'broken' in path:
            return httpx2.Response(503, json={'detail': 'Unavailable'})
        return httpx2.Response(200, json={'path': path})


def _build(api: _FakeApi, mode: code_mode.Mode) -> fastmcp.FastMCP:
    transport = httpx2.MockTransport(api)

    spec = httpx2.Response(
        200,
        content=json.dumps(_spec()).encode(),
        request=httpx2.Request('GET', f'{API_URL}/openapi.json'),
    )
    with (
        mock.patch.object(server.httpx2, 'get', return_value=spec),
        mock.patch.object(
            server,
            '_ApiClient',
            functools.partial(server._ApiClient, transport=transport),
        ),
    ):
        return server.create_server(API_URL, mode=mode)


class DescribedResultTestCase(unittest.TestCase):
    def test_describes_each_result_shape(self) -> None:
        objects = {'type': 'array', 'items': {'type': 'object'}}
        cases = [
            (objects, 'A list of objects'),
            ({'type': 'array'}, 'A list'),
            ({'type': 'string'}, 'A string'),
            ({}, 'A value'),
            (
                {
                    'anyOf': [
                        {'type': 'array', 'items': {'$ref': '#/a'}},
                        {'type': 'array', 'items': {'$ref': '#/b'}},
                    ]
                },
                'A list of objects',
            ),
            ({'anyOf': [objects, {'type': 'null'}]}, 'A list of objects'),
            ({'oneOf': [objects, {'type': 'string'}]}, 'A value'),
            ({'type': ['array', 'null'], 'items': {}}, 'A list'),
        ]
        for schema, expected in cases:
            with self.subTest(schema=schema):
                self.assertEqual(expected, code_mode._described(schema))


class ResultSchemaTestCase(unittest.TestCase):
    def test_keeps_the_definitions_the_result_refers_to(self) -> None:
        node = {
            'type': 'object',
            'properties': {'children': {'items': {'$ref': '#/$defs/Node'}}},
        }
        tool = fastmcp_tools.Tool(
            name='list_nodes',
            parameters={'type': 'object'},
            output_schema={
                'type': 'object',
                'properties': {
                    'result': {
                        'type': 'array',
                        'items': {'$ref': '#/$defs/Node'},
                        '$defs': {'Leaf': {'type': 'string'}},
                    }
                },
                'x-fastmcp-wrap-result': True,
                '$defs': {'Node': node, 'Leaf': {'type': 'integer'}},
            },
        )
        self.assertEqual(
            {'Node': node, 'Leaf': {'type': 'string'}},
            (code_mode._result_schema(tool) or {})['$defs'],
        )


class ApiClientTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_api_calls_use_the_environment_proxy(self) -> None:
        request_lines: list[bytes] = []

        async def proxy(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            head = await reader.readuntil(b'\r\n\r\n')
            request_lines.append(head.split(b'\r\n', 1)[0])
            writer.write(
                b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n'
                b'Content-Length: 2\r\nConnection: close\r\n\r\n[]'
            )
            await writer.drain()
            writer.close()

        listener = await asyncio.start_server(proxy, '127.0.0.1', 0)
        port = listener.sockets[0].getsockname()[1]
        spec = httpx2.Response(
            200,
            content=json.dumps(_spec()).encode(),
            request=httpx2.Request('GET', f'{API_URL}/openapi.json'),
        )
        environment = {
            name: ''
            for name in ('http_proxy', 'https_proxy', 'no_proxy')
            for name in (name, name.upper())
        } | {'all_proxy': f'http://127.0.0.1:{port}', 'ALL_PROXY': ''}
        with (
            mock.patch.dict(os.environ, environment),
            mock.patch.object(server.httpx2, 'get', return_value=spec),
        ):
            mcp = server.create_server(API_URL, mode='code')
            async with fastmcp.Client(mcp) as client:
                await client.call_tool(
                    'exec_read',
                    {'code': "return await call_tool('list_projects', {})"},
                    raise_on_error=False,
                )
        listener.close()
        await listener.wait_closed()
        self.assertIn(b'GET http://api/projects/ HTTP/1.1', request_lines)

    async def test_retry_log_keeps_the_path_on_one_line(self) -> None:
        attempts: list[httpx2.Request] = []

        def api(request: httpx2.Request) -> httpx2.Response:
            attempts.append(request)
            if len(attempts) == 1:
                raise httpx2.RemoteProtocolError(
                    'Server disconnected without sending a response.',
                    request=request,
                )
            return httpx2.Response(200, json={})

        async with server._ApiClient(
            base_url=API_URL, transport=httpx2.MockTransport(api)
        ) as client:
            with self.assertLogs('imbi.mcp.server', 'INFO') as logs:
                await client.get('/projects/a%0Ab')
        self.assertEqual(2, len(attempts))
        self.assertNotIn('\n', logs.records[0].getMessage())

    def test_pool_closes_idle_connections_before_the_api_does(self) -> None:
        # uvicorn closes a connection idle for timeout_keep_alive; a pool
        # that keeps it as long sends requests on connections being closed.
        spec = httpx2.Response(
            200,
            content=json.dumps(_spec()).encode(),
            request=httpx2.Request('GET', f'{API_URL}/openapi.json'),
        )
        with (
            mock.patch.object(server.httpx2, 'get', return_value=spec),
            mock.patch.object(
                server, '_ApiClient', wraps=server._ApiClient
            ) as made,
        ):
            server.create_server(API_URL, mode='code')
        limits: httpx2.Limits = made.call_args.kwargs['limits']
        api_timeout = uvicorn.Config(
            'imbi.api.app:create_app'
        ).timeout_keep_alive
        self.assertIsNotNone(limits.keepalive_expiry)
        self.assertLess(limits.keepalive_expiry, api_timeout / 2)
        self.assertEqual(100, limits.max_connections)
        self.assertEqual(20, limits.max_keepalive_connections)


class _TestCase(unittest.IsolatedAsyncioTestCase):
    mode: code_mode.Mode = 'code'

    def setUp(self) -> None:
        self.api = _FakeApi()
        self.mcp = _build(self.api, self.mode)

    async def call(
        self, client: fastmcp.Client[typing.Any], name: str, code: str
    ) -> typing.Any:
        return await client.call_tool(
            name, {'code': code}, raise_on_error=False
        )

    async def run_code(self, name: str, code: str) -> typing.Any:
        async with fastmcp.Client(self.mcp) as client:
            return await self.call(client, name, code)


def _text(result: typing.Any) -> str:
    return ''.join(getattr(content, 'text', '') for content in result.content)


class CodeModeServerTestCase(_TestCase):
    async def test_lists_the_code_mode_tools(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        self.assertEqual(
            {'tags', 'search', 'get_schema', 'exec_read', 'exec_write'},
            set(tools),
        )
        read = tools['exec_read'].annotations
        write = tools['exec_write'].annotations
        self.assertTrue(read and read.readOnlyHint)
        self.assertTrue(read and not read.destructiveHint)
        self.assertTrue(write and not write.readOnlyHint)
        self.assertTrue(write and write.destructiveHint)

    async def test_exec_tools_say_a_project_id_is_not_a_slug(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        for name in ('exec_read', 'exec_write'):
            with self.subTest(name=name):
                description = tools[name].description or ''
                self.assertIn('`project_id` is the id', description)
                self.assertIn('slug:eq:', description)
                self.assertIn('include_archived=True', description)

    async def test_exec_tools_say_how_to_call_tools(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        for name in ('exec_read', 'exec_write'):
            with self.subTest(name=name):
                description = tools[name].description or ''
                self.assertIn('get_schema(tools=[name, ...])', description)
                self.assertIn('not with `call_tool`', description)
                self.assertIn('not inside a `body` key', description)
                self.assertIn('no `return_exceptions`', description)

    async def test_descriptions_point_to_each_other(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        self.assertIn('exec_write', tools['exec_read'].description or '')
        self.assertIn('exec_read', tools['exec_write'].description or '')
        self.assertIn('search', tools['exec_read'].description or '')

    async def test_search_and_get_schema(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            found = await client.call_tool('search', {'query': 'archive'})
            schema = await client.call_tool(
                'get_schema', {'tools': ['archive_project']}
            )
        self.assertIn('archive_project', _text(found))
        self.assertIn('project_id', _text(schema))

    async def test_search_matches_a_plural_to_its_singular(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            found = await client.call_tool('search', {'query': 'projects'})
        self.assertIn('archive_project', _text(found))

    async def test_tags_lists_the_api_tags(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            result = await client.call_tool('tags', {})
        self.assertIn('Projects (2 tools)', _text(result))
        self.assertIn('Reports (1 tool)', _text(result))

    async def test_exec_read_calls_a_read_tool(self) -> None:
        result = await self.run_code(
            'exec_read',
            "r = await call_tool('list_projects', {})\nreturn r['path']",
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertEqual('/projects/', _text(result))
        self.assertEqual(['GET /projects/'], self.api.calls)

    async def test_list_result_can_be_indexed(self) -> None:
        result = await self.run_code(
            'exec_read',
            "envs = await call_tool('list_environments', {})\n"
            "return envs[0]['slug']",
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertEqual('production', _text(result))

    async def test_get_schema_describes_a_list_result_as_a_list(
        self,
    ) -> None:
        async with fastmcp.Client(self.mcp) as client:
            detailed = await client.call_tool(
                'get_schema', {'tools': ['list_environments']}
            )
            full = await client.call_tool(
                'get_schema',
                {'tools': ['list_environments'], 'detail': 'full'},
            )
        self.assertNotIn('`result`', _text(detailed))
        self.assertNotIn('`value`', _text(detailed))
        self.assertIn('A list of objects', _text(detailed))
        self.assertEqual(
            {'type': 'array', 'items': {'type': 'object'}},
            json.loads(_text(full))[0]['outputSchema'],
        )

    async def test_search_does_not_name_a_wrapper_key(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            result = await client.call_tool(
                'search', {'query': 'environments', 'detail': 'detailed'}
            )
        self.assertIn('list_environments', _text(result))
        self.assertNotIn('`result`', _text(result))
        self.assertNotIn('`value`', _text(result))

    async def test_search_describes_a_list_result_as_a_list(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            detailed = await client.call_tool(
                'search', {'query': 'environments', 'detail': 'detailed'}
            )
            full = await client.call_tool(
                'search', {'query': 'environments', 'detail': 'full'}
            )
        self.assertIn('A list of objects', _text(detailed))
        found = {tool['name']: tool for tool in json.loads(_text(full))}
        self.assertEqual(
            {'type': 'array', 'items': {'type': 'object'}},
            found['list_environments']['outputSchema'],
        )

    async def test_read_retries_a_dropped_connection(self) -> None:
        self.api.drops['GET /projects/'] = 1
        result = await self.run_code(
            'exec_read',
            "r = await call_tool('list_projects', {})\nreturn r['path']",
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertEqual('/projects/', _text(result))
        self.assertEqual(
            ['dropped GET /projects/', 'GET /projects/'], self.api.calls
        )

    async def test_read_survives_two_stale_connections_in_a_row(
        self,
    ) -> None:
        self.api.drops['GET /projects/'] = 2
        result = await self.run_code(
            'exec_read',
            "r = await call_tool('list_projects', {})\nreturn r['path']",
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertEqual('/projects/', _text(result))

    async def test_read_gives_up_after_three_dropped_connections(
        self,
    ) -> None:
        self.api.drops['GET /projects/'] = 3
        result = await self.run_code(
            'exec_read', "return await call_tool('list_projects', {})"
        )
        self.assertTrue(result.is_error)
        self.assertIn('Server disconnected', _text(result))
        self.assertEqual(3 * ['dropped GET /projects/'], self.api.calls)

    async def test_write_is_not_retried_after_a_dropped_connection(
        self,
    ) -> None:
        self.api.drops['POST /projects/p/archive'] = 1
        result = await self.run_code(
            'exec_write',
            "return await call_tool('archive_project', {'project_id': 'p'})",
        )
        self.assertTrue(result.is_error)
        self.assertIn('Server disconnected', _text(result))
        self.assertEqual(['dropped POST /projects/p/archive'], self.api.calls)

    async def test_exec_read_refuses_a_write_tool(self) -> None:
        result = await self.run_code(
            'exec_read',
            "return await call_tool('archive_project', {'project_id': 'p'})",
        )
        self.assertTrue(result.is_error)
        self.assertIn('exec_write', _text(result))
        self.assertEqual([], self.api.calls)

    async def test_exec_read_refusal_can_be_caught(self) -> None:
        result = await self.run_code(
            'exec_read',
            'try:\n'
            "    await call_tool('archive_project', {'project_id': 'p'})\n"
            'except Exception as error:\n'
            "    return 'refused: ' + str(error)\n",
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertIn('refused', _text(result))
        self.assertEqual([], self.api.calls)

    async def test_exec_write_calls_a_write_tool(self) -> None:
        result = await self.run_code(
            'exec_write',
            "return await call_tool('archive_project', {'project_id': 'p'})",
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertEqual(['POST /projects/p/archive'], self.api.calls)

    async def test_exec_write_also_reads(self) -> None:
        result = await self.run_code(
            'exec_write',
            "r = await call_tool('list_projects', {})\nreturn r['path']",
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertEqual(['GET /projects/'], self.api.calls)

    async def test_chained_and_parallel_calls(self) -> None:
        result = await self.run_code(
            'exec_write',
            'import asyncio\n'
            "ids = ['a', 'b', 'c']\n"
            'done = await asyncio.gather(*[\n'
            "    call_tool('archive_project', {'project_id': i})\n"
            '    for i in ids\n'
            '])\n'
            "return [d['path'] for d in done]",
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertEqual(
            sorted(f'POST /projects/{i}/archive' for i in 'abc'),
            sorted(self.api.calls),
        )
        self.assertIn('/projects/c/archive', _text(result))

    async def test_logs_each_tool_call(self) -> None:
        with self.assertLogs('imbi.mcp.code_mode', 'INFO') as logs:
            await self.run_code(
                'exec_read', "return await call_tool('list_projects', {})"
            )
        output = '\n'.join(logs.output)
        self.assertRegex(output, r"call_tool 'list_projects' ok in \d+ ms")
        self.assertRegex(output, r'Code ran in \d+ ms with 1 tool call')

    async def test_logs_a_failed_tool_call(self) -> None:
        with self.assertLogs('imbi.mcp.code_mode', 'INFO') as logs:
            await self.run_code(
                'exec_write',
                "return await call_tool('archive_project', "
                "{'project_id': 'forbidden'})",
            )
        self.assertRegex(
            '\n'.join(logs.output),
            r"call_tool 'archive_project' failed in \d+ ms: .*403",
        )

    async def test_tool_call_log_keeps_the_name_on_one_line(self) -> None:
        with self.assertLogs('imbi.mcp.code_mode', 'INFO') as logs:
            await self.run_code(
                'exec_read', "return await call_tool('a\\nfake line', {})"
            )
        calls = [
            record.getMessage()
            for record in logs.records
            if record.getMessage().startswith('call_tool')
        ]
        self.assertEqual(1, len(calls))
        self.assertNotIn('\n', calls[0])

    async def test_logs_code_that_fails(self) -> None:
        with self.assertLogs('imbi.mcp.code_mode', 'INFO') as logs:
            await self.run_code('exec_read', "return {}['missing']")
        self.assertRegex(
            '\n'.join(logs.output),
            r'Code failed in \d+ ms after 0 tool calls: .*KeyError',
        )

    async def test_logs_a_search_query(self) -> None:
        with self.assertLogs('imbi.mcp.code_mode', 'INFO') as logs:
            async with fastmcp.Client(self.mcp) as client:
                await client.call_tool(
                    'search', {'query': 'archive a project'}
                )
        self.assertRegex(
            '\n'.join(logs.output), r"search 'archive a project' found \d+"
        )

    async def test_api_error_is_reported(self) -> None:
        result = await self.run_code(
            'exec_write',
            "return await call_tool('archive_project', "
            "{'project_id': 'forbidden'})",
        )
        self.assertTrue(result.is_error)
        self.assertIn('archive_project', _text(result))
        self.assertIn('403', _text(result))

    async def test_missing_argument_is_reported(self) -> None:
        result = await self.run_code(
            'exec_write', "return await call_tool('archive_project', {})"
        )
        self.assertTrue(result.is_error)
        self.assertIn('project_id', _text(result))
        self.assertEqual([], self.api.calls)

    async def test_unknown_tool(self) -> None:
        result = await self.run_code(
            'exec_read', "return await call_tool('nope', {})"
        )
        self.assertTrue(result.is_error)
        self.assertIn('Unknown tool: nope. Find tools with', _text(result))

    async def test_unknown_tool_names_the_closest_tools(self) -> None:
        result = await self.run_code(
            'exec_read', "return await call_tool('list_project', {})"
        )
        self.assertTrue(result.is_error)
        self.assertIn('Did you mean list_projects, ', _text(result))

    async def test_discovery_tool_is_not_for_call_tool(self) -> None:
        result = await self.run_code(
            'exec_read', "return await call_tool('get_schema', {})"
        )
        self.assertTrue(result.is_error)
        self.assertIn('get_schema is a tool of this server', _text(result))

    async def test_error_in_the_code_is_not_logged_as_an_error(self) -> None:
        for code in (
            "return {}['missing']",
            'x = 1 y = 2',
            "return await call_tool('list_projects', {'q': 'x'})",
            "return await call_tool('nope', {})",
        ):
            with (
                self.subTest(code=code),
                self.assertNoLogs('fastmcp.server.server', 'INFO'),
            ):
                result = await self.run_code('exec_read', code)
                self.assertTrue(result.is_error)

    async def test_api_refusal_is_logged_at_info(self) -> None:
        with self.assertLogs('fastmcp.server.server', 'INFO') as logs:
            result = await self.run_code(
                'exec_write',
                "return await call_tool('archive_project', "
                "{'project_id': 'forbidden'})",
            )
        self.assertTrue(result.is_error)
        self.assertEqual(
            [
                'INFO:fastmcp.server.server:'
                "Error calling tool 'archive_project'"
            ],
            logs.output,
        )

    async def test_api_failure_is_logged_as_an_error(self) -> None:
        with self.assertLogs('fastmcp.server.server', 'INFO') as logs:
            result = await self.run_code(
                'exec_write',
                "return await call_tool('archive_project', "
                "{'project_id': 'broken'})",
            )
        self.assertTrue(result.is_error)
        self.assertEqual(
            [
                'ERROR:fastmcp.server.server:'
                "Error calling tool 'archive_project'"
            ],
            logs.output,
        )

    async def test_wrong_argument_lists_the_valid_ones(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            result = await client.call_tool(
                'exec_read', {'script': 'return 1'}, raise_on_error=False
            )
        self.assertTrue(result.is_error)
        self.assertIn(
            'unknown parameter(s): script\nValid parameters for exec_read',
            _text(result),
        )

    async def test_sandbox_has_no_host_access(self) -> None:
        for code in (
            'import os\nreturn os.environ',
            "return open('/etc/passwd').read()",
            'import subprocess\nreturn 1',
            'import enum\nreturn 1',
        ):
            with self.subTest(code=code):
                result = await self.run_code('exec_write', code)
                self.assertTrue(result.is_error, _text(result))

    async def test_syntax_error_names_the_line(self) -> None:
        result = await self.run_code('exec_read', 'x = 1\ndef (:\n  pass')
        self.assertTrue(result.is_error)
        self.assertIn('line 2, column 5: def (:', _text(result))

    async def test_asyncio_needs_no_import(self) -> None:
        result = await self.run_code(
            'exec_read',
            'a, b = await asyncio.gather(\n'
            "    call_tool('list_projects', {}),\n"
            "    call_tool('list_projects', {}),\n"
            ')\n'
            "return a['path']",
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertEqual('/projects/', _text(result))

    async def test_json_needs_no_import(self) -> None:
        result = await self.run_code(
            'exec_read', "return json.dumps({'a': 1})"
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertIn('"a": 1', _text(result))

    async def test_no_return_value_says_so(self) -> None:
        result = await self.run_code(
            'exec_write',
            "done = await call_tool('archive_project', {'project_id': 'p'})",
        )
        self.assertFalse(result.is_error, _text(result))
        self.assertEqual(code_mode.NO_RESULT, _text(result))
        self.assertEqual(['POST /projects/p/archive'], self.api.calls)
        with self.subTest('a falsy result is still a result'):
            result = await self.run_code('exec_read', 'return 0')
            self.assertFalse(result.is_error, _text(result))
            self.assertEqual('0', _text(result))

    async def test_result_with_tuple_keys_is_returned(self) -> None:
        result = await self.run_code('exec_read', 'return {(1, 2): 3}')
        self.assertFalse(result.is_error, _text(result))

    async def test_unknown_parameter_is_refused(self) -> None:
        result = await self.run_code(
            'exec_read',
            "return await call_tool('list_projects', {'filtr': 'x'})",
        )
        self.assertTrue(result.is_error)
        self.assertIn('unknown parameter(s): filtr', _text(result))
        self.assertIn('Valid parameters for list_projects', _text(result))
        self.assertEqual([], self.api.calls)

    async def test_get_schema_shows_parameter_descriptions(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            result = await client.call_tool(
                'get_schema', {'tools': ['list_projects', 'nope']}
            )
        self.assertIn('`filter`: As field:op[:value].', _text(result))
        self.assertIn('Archived projects are left out.', _text(result))
        self.assertIn('Tools not found: nope', _text(result))

    async def test_listings_show_only_the_first_paragraph(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            found = await client.call_tool('search', {'query': 'projects'})
            tags = await client.call_tool('tags', {'detail': 'full'})
        for result in (found, tags):
            self.assertIn(
                '- list_projects: List projects in the organization.',
                _text(result),
            )
            self.assertNotIn('Archived', _text(result))

    async def test_listings_mark_a_tool_that_changes_data(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            found = await client.call_tool('search', {'query': 'projects'})
            schema = await client.call_tool(
                'get_schema', {'tools': ['archive_project', 'list_projects']}
            )
        self.assertIn(
            '- archive_project (changes data, exec_write only): Archive',
            _text(found),
        )
        self.assertIn('- list_projects: List projects', _text(found))
        self.assertEqual(1, _text(schema).count('**Changes data**'))
        self.assertLess(
            _text(schema).index('**Changes data**'),
            _text(schema).index('list_projects'),
        )

    async def test_direct_call_of_an_operation_still_works(self) -> None:
        """Code mode lists only the meta tools; a client that knows an
        operation's name can still call it, with the same checks."""
        async with fastmcp.Client(self.mcp) as client:
            result = await client.call_tool('list_projects', {})
        self.assertFalse(result.is_error)
        self.assertEqual(['GET /projects/'], self.api.calls)


class LimitsTestCase(_TestCase):
    def setUp(self) -> None:
        patches = [
            mock.patch.object(code_mode, 'MAX_RESULT_BYTES', 1000),
            mock.patch.object(code_mode, 'MAX_TOOL_CALLS', 3),
            mock.patch.object(code_mode, 'WALL_CLOCK_SECONDS', 0.5),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        super().setUp()

    async def test_logs_a_result_too_big_as_a_failure(self) -> None:
        with (
            self.assertLogs('imbi.mcp.code_mode', 'INFO') as logs,
            self.assertNoLogs('fastmcp.server.server', 'INFO'),
        ):
            result = await self.run_code('exec_read', "return 'x' * 2000")
        self.assertTrue(result.is_error)
        output = '\n'.join(logs.output)
        self.assertRegex(output, r'Code failed in \d+ ms after 0 tool calls')
        self.assertNotIn('Code ran', output)

    async def test_tool_call_limit(self) -> None:
        for tool in ('exec_read', 'exec_write'):
            with self.subTest(tool=tool):
                self.api.calls.clear()
                result = await self.run_code(
                    tool,
                    'for i in range(4):\n'
                    "    await call_tool('list_projects', {})\n"
                    'return 1',
                )
                self.assertTrue(result.is_error)
                self.assertIn('limit', _text(result))
                self.assertEqual(3, len(self.api.calls))

    async def test_large_result_is_refused_after_the_writes(self) -> None:
        result = await self.run_code(
            'exec_write',
            "await call_tool('archive_project', {'project_id': 'p'})\n"
            "return 'x' * 2000",
        )
        self.assertTrue(result.is_error)
        self.assertRegex(
            _text(result), r'is 2,\d{3} bytes, over the 1,000-byte limit'
        )
        self.assertIn('changes it made stand', _text(result))
        self.assertEqual(['POST /projects/p/archive'], self.api.calls)

    async def test_limit_is_per_run(self) -> None:
        code = (
            'for i in range(3):\n'
            "    await call_tool('list_projects', {})\n"
            'return 1'
        )
        async with fastmcp.Client(self.mcp) as client:
            first = await self.call(client, 'exec_read', code)
            second = await self.call(client, 'exec_read', code)
        self.assertFalse(first.is_error, _text(first))
        self.assertFalse(second.is_error, _text(second))

    async def test_wall_clock_limit_covers_tool_calls(self) -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        result = await self.run_code(
            'exec_read', "return await call_tool('slow_report', {})"
        )
        self.assertTrue(result.is_error)
        self.assertIn('wall-clock', _text(result))
        self.assertLess(loop.time() - started, 3)


class ToolsModeServerTestCase(_TestCase):
    mode: code_mode.Mode = 'tools'

    async def test_lists_one_tool_for_each_operation(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            names = {tool.name for tool in await client.list_tools()}
            result = await client.call_tool('list_projects', {})
        self.assertEqual(
            {
                'profile',
                'list_projects',
                'archive_project',
                'list_environments',
                'slow_report',
            },
            names,
        )
        self.assertFalse(result.is_error)

    async def test_unknown_parameter_is_refused(self) -> None:
        cases = [
            ('list_projects', {'q': 'billing'}, 'q'),
            (
                'archive_project',
                {'project_id': 'p', 'body': {'reason': 'x'}},
                'body',
            ),
            ('list_projects', {'x\nINFO forged': 1}, 'x\nINFO forged'),
        ]
        for name, arguments, unknown in cases:
            with (
                self.subTest(name=name),
                self.assertLogs('imbi.mcp.code_mode', 'INFO') as logs,
            ):
                async with fastmcp.Client(self.mcp) as client:
                    result = await client.call_tool(
                        name, arguments, raise_on_error=False
                    )
                self.assertTrue(result.is_error)
                self.assertIn(
                    f'unknown parameter(s): {unknown}\nValid parameters',
                    _text(result),
                )
                self.assertIn(
                    f"Refused '{name}': unknown parameter(s): {[unknown]!r}",
                    logs.output[-1],
                )
                self.assertNotIn('\n', logs.output[-1])
        self.assertEqual([], self.api.calls)

    async def test_code_mode_tools_cannot_be_called(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            result = await client.call_tool_mcp(
                'exec_write',
                {
                    'code': "return await call_tool('archive_project', "
                    "{'project_id': 'p'})"
                },
            )
        self.assertTrue(result.is_error)
        self.assertEqual([], self.api.calls)

    async def test_operations_keep_their_annotations(self) -> None:
        async with fastmcp.Client(self.mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        listed = tools['list_projects'].annotations
        archive = tools['archive_project'].annotations
        self.assertTrue(listed and listed.readOnlyHint)
        self.assertTrue(archive and not archive.readOnlyHint)


class HttpTestCase(unittest.IsolatedAsyncioTestCase):
    """Over streamable HTTP, as clients and the harness relay call it."""

    mode: code_mode.Mode = 'code'

    def setUp(self) -> None:
        self.api = _FakeApi()
        self.mcp = _build(self.api, self.mode)
        self.app = self.mcp.http_app(
            stateless_http=True,
            json_response=True,
            middleware=[
                starlette_middleware.Middleware(access_log.AccessLogMiddleware)
            ],
        )
        self.ids = 0

    async def rpc(
        self,
        method: str,
        params: dict[str, typing.Any] | None = None,
        *,
        credential: str | None = ADMIN,
        path: str = '/mcp',
        headers: dict[str, str] | None = None,
    ) -> dict[str, typing.Any]:
        self.ids += 1
        sent = {'accept': 'application/json, text/event-stream'}
        if credential:
            sent['authorization'] = credential
        async with self.app.router.lifespan_context(self.app):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=self.app),
                base_url='http://mcp',
            ) as client:
                response = await client.post(
                    path,
                    json={
                        'jsonrpc': '2.0',
                        'id': self.ids,
                        'method': method,
                        'params': params or {},
                    },
                    headers={**sent, **(headers or {})},
                )
        self.assertEqual(200, response.status_code, response.text)
        body: dict[str, typing.Any] = response.json()
        return body

    async def names(self, **kwargs: typing.Any) -> set[str]:
        body = await self.rpc('tools/list', **kwargs)
        return {tool['name'] for tool in body['result']['tools']}

    async def tool(
        self, name: str, arguments: dict[str, typing.Any], **kwargs: typing.Any
    ) -> tuple[bool, str]:
        body = await self.rpc(
            'tools/call', {'name': name, 'arguments': arguments}, **kwargs
        )
        if 'error' in body:
            return True, json.dumps(body['error'])
        result = body['result']
        text = ''.join(c.get('text', '') for c in result.get('content', []))
        return bool(result.get('isError')), text

    async def archive(self, tool: str, credential: str) -> tuple[bool, str]:
        return await self.tool(
            tool,
            {
                'code': "return await call_tool('archive_project', "
                "{'project_id': 'p'})"
            },
            credential=credential,
        )


class ModeOverHttpTestCase(HttpTestCase):
    async def test_default_is_code_mode(self) -> None:
        names = await self.names()
        self.assertIn('exec_read', names)
        self.assertNotIn('list_projects', names)

    async def test_query_parameter_asks_for_tools(self) -> None:
        names = await self.names(path='/mcp?mode=tools')
        self.assertIn('list_projects', names)
        self.assertNotIn('exec_read', names)

    async def test_header_asks_for_tools(self) -> None:
        names = await self.names(headers={'X-Imbi-MCP-Mode': 'Tools'})
        self.assertIn('list_projects', names)

    async def test_unknown_mode_is_the_default(self) -> None:
        names = await self.names(path='/mcp?mode=everything')
        self.assertIn('exec_read', names)

    async def test_tools_mode_cannot_call_exec_read(self) -> None:
        is_error, _ = await self.tool(
            'exec_read', {'code': 'return 1'}, path='/mcp?mode=tools'
        )
        self.assertTrue(is_error)

    async def test_mode_is_per_request(self) -> None:
        self.assertIn('exec_read', await self.names())
        self.assertIn(
            'list_projects', await self.names(path='/mcp?mode=tools')
        )
        self.assertIn('exec_read', await self.names())


class ToolsDefaultOverHttpTestCase(HttpTestCase):
    mode: code_mode.Mode = 'tools'

    async def test_default_is_tools_mode(self) -> None:
        self.assertIn('list_projects', await self.names())

    async def test_query_parameter_asks_for_code(self) -> None:
        names = await self.names(path='/mcp?mode=code')
        self.assertEqual(
            {'tags', 'search', 'get_schema', 'exec_read', 'exec_write'}, names
        )


class PermissionsOverHttpTestCase(HttpTestCase):
    async def test_reader_cannot_call_a_hidden_tool(self) -> None:
        is_error, text = await self.archive('exec_write', READER)
        self.assertTrue(is_error)
        self.assertIn('Unknown tool', text)
        self.assertEqual([], self.api.calls)

    async def test_dropped_permission_lookup_still_hides_the_tool(
        self,
    ) -> None:
        self.api.drops['GET /users/me'] = 1
        names = await self.names(path='/mcp?mode=tools', credential=READER)
        self.assertIn('list_projects', names)
        self.assertNotIn('archive_project', names)

    async def test_reader_can_read(self) -> None:
        is_error, text = await self.tool(
            'exec_read',
            {'code': "return (await call_tool('list_projects', {}))['path']"},
            credential=READER,
        )
        self.assertFalse(is_error, text)
        self.assertEqual(['GET /projects/'], self.api.calls)

    async def test_reader_search_and_schema_hide_the_tool(self) -> None:
        _, found = await self.tool(
            'search', {'query': 'archive projects'}, credential=READER
        )
        self.assertNotIn('archive_project', found)
        self.assertIn('list_projects', found)
        _, schema = await self.tool(
            'get_schema', {'tools': ['archive_project']}, credential=READER
        )
        self.assertNotIn('project_id', schema)

    async def test_cached_catalog_does_not_leak_between_callers(self) -> None:
        is_error, text = await self.archive('exec_write', ADMIN)
        self.assertFalse(is_error, text)
        is_error, text = await self.archive('exec_write', READER)
        self.assertTrue(is_error)
        self.assertIn('Unknown tool', text)
        is_error, text = await self.archive('exec_write', ADMIN)
        self.assertFalse(is_error, text)
        self.assertEqual(['POST /projects/p/archive'] * 2, self.api.calls)

    async def test_reader_catalog_cached_first_does_not_limit_admin(
        self,
    ) -> None:
        await self.archive('exec_write', READER)
        is_error, text = await self.archive('exec_write', ADMIN)
        self.assertFalse(is_error, text)

    async def test_failed_permission_lookup_is_not_cached(self) -> None:
        self.api.profile_down = True
        with self.assertLogs('imbi.common.mcp', 'WARNING'):
            _, found = await self.tool(
                'search', {'query': 'archive projects'}, credential=READER
            )
        self.assertIn('archive_project', found)
        self.api.profile_down = False
        _, found = await self.tool(
            'search', {'query': 'archive projects'}, credential=READER
        )
        self.assertNotIn('archive_project', found)


class AccessLogOverHttpTestCase(HttpTestCase):
    async def test_line_names_the_tool_the_client_called(self) -> None:
        with self.assertLogs('imbi.common.access', level='INFO') as logs:
            is_error, text = await self.tool(
                'exec_read',
                {
                    'code': "await call_tool('list_projects', {})\n"
                    "await call_tool('list_projects', {})\n"
                    'return 1'
                },
            )
        self.assertFalse(is_error, text)
        lines = [record.getMessage() for record in logs.records]
        self.assertTrue(any('(tool:exec_read)' in line for line in lines))
        self.assertFalse(any('tool:list_projects' in line for line in lines))


class RequestedModeTestCase(unittest.TestCase):
    def mode(
        self,
        default: code_mode.Mode,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> code_mode.Mode:
        request = mock.Mock()
        request.query_params = query or {}
        request.headers = headers or {}
        with mock.patch.object(
            code_mode.dependencies, 'get_http_request', return_value=request
        ):
            return code_mode.requested_mode(default)

    def test_no_http_request_uses_the_default(self) -> None:
        with mock.patch.object(
            code_mode.dependencies,
            'get_http_request',
            side_effect=RuntimeError('no request'),
        ):
            self.assertEqual('tools', code_mode.requested_mode('tools'))

    def test_query_wins_over_the_header(self) -> None:
        self.assertEqual(
            'code',
            self.mode(
                'tools', {'mode': 'code'}, {code_mode.MODE_HEADER: 'tools'}
            ),
        )

    def test_header(self) -> None:
        self.assertEqual(
            'tools',
            self.mode('code', headers={code_mode.MODE_HEADER: 'tools'}),
        )

    def test_value_is_trimmed_and_case_insensitive(self) -> None:
        self.assertEqual('tools', self.mode('code', {'mode': ' TOOLS '}))

    def test_unknown_value_uses_the_default(self) -> None:
        self.assertEqual('code', self.mode('code', {'mode': 'other'}))
        self.assertEqual('tools', self.mode('tools', {'mode': ''}))


class CatalogCacheTestCase(unittest.IsolatedAsyncioTestCase):
    async def catalog(
        self, transform: code_mode.ImbiCodeMode, credential: str | None
    ) -> typing.Any:
        headers = {'authorization': credential} if credential else {}
        with mock.patch.object(
            code_mode.dependencies, 'get_http_headers', return_value=headers
        ):
            return await transform.get_tool_catalog(mock.Mock())

    @staticmethod
    def inner(
        deadline: float | None = math.inf, delay: float = 0
    ) -> mock.AsyncMock:
        """Stand in for the catalog build and its permission filter."""

        async def build(*_args: object, **_kwargs: object) -> list[object]:
            await asyncio.sleep(delay)
            if deadline is not None:
                common_mcp._report_deadline(deadline)
            return [object()]

        return mock.AsyncMock(side_effect=build)

    async def test_cached_for_each_credential(self) -> None:
        transform = code_mode.ImbiCodeMode()
        inner = self.inner()
        with mock.patch.object(
            fastmcp_code_mode.CodeMode, 'get_tool_catalog', inner
        ):
            first = await self.catalog(transform, 'Bearer a')
            again = await self.catalog(transform, 'Bearer a')
            other = await self.catalog(transform, 'Bearer b')
        self.assertIs(first, again)
        self.assertIsNot(first, other)
        self.assertEqual(2, inner.await_count)

    async def test_not_cached_without_a_credential(self) -> None:
        transform = code_mode.ImbiCodeMode()
        inner = self.inner()
        with mock.patch.object(
            fastmcp_code_mode.CodeMode, 'get_tool_catalog', inner
        ):
            await self.catalog(transform, None)
            await self.catalog(transform, None)
        self.assertEqual(2, inner.await_count)

    async def test_not_cached_when_the_permission_lookup_failed(self) -> None:
        transform = code_mode.ImbiCodeMode()
        inner = self.inner(deadline=None)
        with mock.patch.object(
            fastmcp_code_mode.CodeMode, 'get_tool_catalog', inner
        ):
            await self.catalog(transform, 'Bearer a')
            await self.catalog(transform, 'Bearer a')
        self.assertEqual(2, inner.await_count)
        self.assertEqual(0, len(transform._catalogs))

    async def test_expires_with_the_profile(self) -> None:
        transform = code_mode.ImbiCodeMode()
        inner = self.inner(deadline=time.monotonic() + 0.01)
        with mock.patch.object(
            fastmcp_code_mode.CodeMode, 'get_tool_catalog', inner
        ):
            await self.catalog(transform, 'Bearer a')
            await asyncio.sleep(0.02)
            await self.catalog(transform, 'Bearer a')
        self.assertEqual(2, inner.await_count)

    async def test_expires_after_the_ttl(self) -> None:
        inner = self.inner()
        with (
            mock.patch.object(
                fastmcp_code_mode.CodeMode, 'get_tool_catalog', inner
            ),
            mock.patch.object(code_mode, 'CATALOG_TTL_SECONDS', 0),
        ):
            transform = code_mode.ImbiCodeMode()
            await self.catalog(transform, 'Bearer a')
            await asyncio.sleep(0.01)
            await self.catalog(transform, 'Bearer a')
        self.assertEqual(2, inner.await_count)

    async def test_concurrent_misses_build_once(self) -> None:
        transform = code_mode.ImbiCodeMode()
        inner = self.inner(delay=0.05)
        headers = {'authorization': 'Bearer a'}
        with (
            mock.patch.object(
                fastmcp_code_mode.CodeMode, 'get_tool_catalog', inner
            ),
            mock.patch.object(
                code_mode.dependencies,
                'get_http_headers',
                return_value=headers,
            ),
        ):
            catalogs = await asyncio.gather(
                *(transform.get_tool_catalog(mock.Mock()) for _ in range(5))
            )
        self.assertEqual(1, inner.await_count)
        self.assertTrue(all(c is catalogs[0] for c in catalogs))

    async def test_the_credential_is_not_a_key(self) -> None:
        transform = code_mode.ImbiCodeMode()
        inner = self.inner()
        with mock.patch.object(
            fastmcp_code_mode.CodeMode, 'get_tool_catalog', inner
        ):
            await self.catalog(transform, 'Bearer secret-token')
        keys = list(transform._catalogs._entries)
        self.assertTrue(keys)
        self.assertFalse(any('secret-token' in key for key in keys))


class ReadOnlyFindToolTestCase(unittest.TestCase):
    def tool(self, name: str, *, read_only: bool | None) -> fastmcp_tools.Tool:
        def noop() -> None:
            """Do nothing."""

        return fastmcp_tools.Tool.from_function(
            noop,
            name=name,
            annotations=None
            if read_only is None
            else mcp_types.ToolAnnotations(read_only_hint=read_only),
        )

    def test_read_tool_is_found(self) -> None:
        tools = [self.tool('list_projects', read_only=True)]
        found = code_mode._ReadOnly._find_tool('list_projects', tools)
        self.assertIs(tools[0], found)

    def test_missing_tool_is_none(self) -> None:
        self.assertIsNone(code_mode._ReadOnly._find_tool('x', []))

    def test_write_tool_is_refused(self) -> None:
        tools = [self.tool('archive_project', read_only=False)]
        with self.assertRaisesRegex(exceptions.ToolError, 'exec_write'):
            code_mode._ReadOnly._find_tool('archive_project', tools)

    def test_tool_without_annotations_is_refused(self) -> None:
        tools = [self.tool('unknown_kind', read_only=None)]
        with self.assertRaises(exceptions.ToolError):
            code_mode._ReadOnly._find_tool('unknown_kind', tools)

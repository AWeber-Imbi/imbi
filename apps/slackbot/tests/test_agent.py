from unittest import mock

import anthropic
import httpx
import slackwright

from apps.slackbot.tests import helpers
from imbi.common import external_mcp
from imbi.slackbot import agent


class Block:
    def __init__(self, **kwargs) -> None:
        self.__dict__.update(kwargs)


class Response:
    def __init__(self, content: list, stop_reason: str) -> None:
        self.content = content
        self.stop_reason = stop_reason


class FakeMessages:
    def __init__(self, responses: list) -> None:
        self._responses = list(responses)
        self.calls: list = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        result = self._responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeClient:
    def __init__(self, responses: list) -> None:
        self.messages = FakeMessages(responses)


class FakeManager:
    def __init__(self, results: list) -> None:
        self._results = list(results)
        self.executed: list = []

    async def execute_tool(self, name, tool_input, token):
        self.executed.append((name, tool_input, token))
        return self._results.pop(0)


def _text(text: str) -> Block:
    return Block(type='text', text=text)


def _tool(id_: str, name: str, tool_input: dict) -> Block:
    return Block(type='tool_use', id=id_, name=name, input=tool_input)


class CollectTests(helpers.TestCase):
    def test_collect_splits_blocks(self) -> None:
        text, blocks, tools = agent._collect(
            [_text('hi'), _tool('t1', 'list', {'a': 1})]
        )
        self.assertEqual('hi', text)
        self.assertEqual(2, len(blocks))
        self.assertEqual(1, len(tools))
        self.assertEqual('list', tools[0]['name'])

    def test_tool_result_block_flags_error(self) -> None:
        block = agent._tool_result_block('t1', 'oops', is_error=True)
        self.assertTrue(block['is_error'])
        ok = agent._tool_result_block('t1', 'fine', is_error=False)
        self.assertNotIn('is_error', ok)


class RunTurnTests(helpers.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.external = external_mcp.ExternalMCPManager('org-1')

    def _patch(self, client: FakeClient, manager: FakeManager):
        return (
            mock.patch.object(agent.mcp, 'get_manager', return_value=manager),
        )

    async def _run(self, client, manager, **overrides):
        patches = self._patch(client, manager)
        for patch in patches:
            patch.start()
        try:
            kwargs = {
                'messages': [{'role': 'user', 'content': 'hello'}],
                'system': 'sys',
                'tools': None,
                'auth_token': 'tok',
                'model': 'm',
                'max_tokens': 100,
                'max_rounds': 5,
                'external': self.external,
                'api_client': client,
            }
            kwargs.update(overrides)
            return await agent.run_turn(**kwargs)
        finally:
            for patch in patches:
                patch.stop()

    async def test_simple_text(self) -> None:
        client = FakeClient([Response([_text('Hello there')], 'end_turn')])
        answer = await self._run(client, FakeManager([]))
        self.assertEqual('Hello there', answer)

    async def test_tracking_kwargs_reach_the_model_call(self) -> None:
        client = FakeClient([Response([_text('ok')], 'end_turn')])
        tracking = {'posthog_distinct_id': 'd', 'posthog_trace_id': 't'}
        await self._run(client, FakeManager([]), tracking=tracking)
        self.assertLessEqual(
            tracking.items(), client.messages.calls[0].items()
        )

    async def test_tool_round(self) -> None:
        client = FakeClient(
            [
                Response(
                    [_text('let me check'), _tool('t1', 'list', {})],
                    'tool_use',
                ),
                Response([_text('Found 3 projects')], 'end_turn'),
            ]
        )
        manager = FakeManager([('{"count": 3}', False)])
        messages = [{'role': 'user', 'content': 'how many?'}]
        patches = self._patch(client, manager)
        for patch in patches:
            patch.start()
        try:
            answer = await agent.run_turn(
                messages=messages,
                system='sys',
                tools=[{'name': 'list'}],
                auth_token='tok',
                model='m',
                max_tokens=100,
                max_rounds=5,
                external=self.external,
                api_client=client,
            )
        finally:
            for patch in patches:
                patch.stop()
        self.assertIn('Found 3 projects', answer)
        self.assertEqual('tok', manager.executed[0][2])
        # The tool round was processed: the working message list grew with
        # the assistant tool_use + user tool_result turns.
        working = client.messages.calls[-1]['messages']
        self.assertEqual('assistant', working[1]['role'])
        self.assertEqual('user', working[2]['role'])
        # run_turn must not mutate the caller-supplied messages list.
        self.assertEqual(1, len(messages))

    async def test_slack_tools_run_in_toolkit(self) -> None:
        slack = mock.AsyncMock()
        slack.chat_postMessage.return_value = {'ts': '2.0'}
        toolkit = slackwright.Toolkit(
            slack, channel_id='C1', thread_ts='1.0', user_id='U1'
        )
        blocks = {
            'fallback_text': 'Status',
            'blocks': [{'type': 'header', 'text': 'Status'}],
        }
        client = FakeClient(
            [
                Response(
                    [_tool('t1', 'slack_post_blocks', blocks)], 'tool_use'
                ),
                Response([], 'end_turn'),
            ]
        )
        manager = FakeManager([])
        answer = await self._run(
            client, manager, tools=[{'name': 'list'}], toolkit=toolkit
        )
        self.assertEqual('', answer)
        self.assertEqual([], manager.executed)
        slack.chat_postMessage.assert_awaited_once()
        self.assertEqual(
            '1.0', slack.chat_postMessage.await_args.kwargs['thread_ts']
        )
        names = [tool['name'] for tool in client.messages.calls[0]['tools']]
        self.assertIn('list', names)
        self.assertIn('slack_post_blocks', names)
        result = client.messages.calls[1]['messages'][-1]['content'][0]
        self.assertNotIn('is_error', result)

    async def test_external_mcp_tools_run_in_external_manager(self) -> None:
        external = mock.Mock()
        external.get_tools.return_value = [{'name': 'mcp_zoekt_search'}]
        external.has_tool.side_effect = lambda name: name == 'mcp_zoekt_search'
        external.execute_tool = mock.AsyncMock(return_value=('hits', False))
        client = FakeClient(
            [
                Response(
                    [_tool('t1', 'mcp_zoekt_search', {'q': 'x'})], 'tool_use'
                ),
                Response([_text('done')], 'end_turn'),
            ]
        )
        manager = FakeManager([])
        self.external = external
        answer = await self._run(client, manager, tools=[{'name': 'list'}])
        self.assertEqual('done', answer)
        self.assertEqual([], manager.executed)
        external.execute_tool.assert_awaited_once_with(
            'mcp_zoekt_search', {'q': 'x'}
        )
        names = [tool['name'] for tool in client.messages.calls[0]['tools']]
        self.assertEqual(['list', 'mcp_zoekt_search'], names)

    async def test_deferred_tools_load_through_tool_search(self) -> None:
        client = FakeClient([Response([_text('ok')], 'end_turn')])
        await self._run(
            client,
            FakeManager([]),
            tools=[{'name': 'create_code_channel'}],
            deferred_tools=[{'name': 'list'}, {'name': 'get'}],
        )
        call = client.messages.calls[0]
        self.assertEqual(
            [
                {
                    'type': 'tool_search_tool_bm25_20251119',
                    'name': 'tool_search_tool_bm25',
                },
                {'name': 'create_code_channel'},
                {'name': 'list', 'defer_loading': True},
                {'name': 'get', 'defer_loading': True},
            ],
            call['tools'],
        )
        self.assertEqual({'type': 'ephemeral'}, call['cache_control'])

    async def test_no_deferred_tools_adds_no_tool_search(self) -> None:
        client = FakeClient([Response([_text('ok')], 'end_turn')])
        await self._run(client, FakeManager([]), tools=[{'name': 'list'}])
        self.assertEqual([{'name': 'list'}], client.messages.calls[0]['tools'])

    async def test_tool_search_blocks_go_back_unchanged(self) -> None:
        search = anthropic.types.ServerToolUseBlock(
            type='server_tool_use',
            id='srv1',
            name='tool_search_tool_bm25',
            input={'query': 'list projects'},
        )
        found = anthropic.types.ToolSearchToolResultBlock.model_validate(
            {
                'type': 'tool_search_tool_result',
                'tool_use_id': 'srv1',
                'content': {
                    'type': 'tool_search_tool_search_result',
                    'tool_references': [
                        {'type': 'tool_reference', 'tool_name': 'list'}
                    ],
                },
            }
        )
        client = FakeClient(
            [
                Response([search, found, _tool('t1', 'list', {})], 'tool_use'),
                Response([_text('3 projects')], 'end_turn'),
            ]
        )
        manager = FakeManager([('{"count": 3}', False)])
        answer = await self._run(
            client, manager, deferred_tools=[{'name': 'list'}]
        )
        self.assertEqual('3 projects', answer)
        self.assertEqual([('list', {}, 'tok')], manager.executed)
        assistant = client.messages.calls[1]['messages'][1]['content']
        self.assertEqual(
            ['server_tool_use', 'tool_search_tool_result', 'tool_use'],
            [block['type'] for block in assistant],
        )
        self.assertEqual(
            'list',
            assistant[1]['content']['tool_references'][0]['tool_name'],
        )
        # Only the client tool gets a result: never the server tool.
        results = client.messages.calls[1]['messages'][2]['content']
        self.assertEqual(['t1'], [r['tool_use_id'] for r in results])

    async def test_pause_turn_resumes(self) -> None:
        client = FakeClient(
            [
                Response([_text('searching')], 'pause_turn'),
                Response([_text('done')], 'end_turn'),
            ]
        )
        answer = await self._run(client, FakeManager([]))
        self.assertEqual('searching\n\ndone', answer)
        resumed = client.messages.calls[1]['messages']
        self.assertEqual('assistant', resumed[-1]['role'])

    async def _run_skill(self, execute: mock.AsyncMock) -> dict:
        client = FakeClient(
            [
                Response(
                    [_tool('t1', 'skill_invoke', {'name': 'triage'})],
                    'tool_use',
                ),
                Response([_text('done')], 'end_turn'),
            ]
        )
        manager = FakeManager([])
        with (
            mock.patch.object(agent.identity, 'get_graph', return_value=1),
            mock.patch.object(agent.skills, 'execute', execute),
        ):
            self.assertEqual('done', await self._run(client, manager))
        self.assertEqual([], manager.executed)
        execute.assert_awaited_once_with(1, {'name': 'triage'}, org_id='org-1')
        return client.messages.calls[1]['messages'][-1]['content'][0]

    async def test_skill_tool_runs_the_skill(self) -> None:
        result = await self._run_skill(
            mock.AsyncMock(return_value=('Do the triage.', False))
        )
        self.assertEqual('Do the triage.', result['content'])
        self.assertNotIn('is_error', result)

    async def test_skill_tool_error_is_a_tool_error(self) -> None:
        result = await self._run_skill(
            mock.AsyncMock(return_value=('ERROR: not found', True))
        )
        self.assertTrue(result['is_error'])

    async def test_local_tool_runs_in_the_slackbot(self) -> None:
        client = FakeClient(
            [
                Response(
                    [_tool('t1', 'create_code_channel', {'short_id': 'T-1'})],
                    'tool_use',
                ),
                Response([_text('done')], 'end_turn'),
            ]
        )
        manager = FakeManager([])
        tool = mock.AsyncMock(return_value=('Made <#C1>.', False))
        answer = await self._run(
            client, manager, local_tools={'create_code_channel': tool}
        )
        self.assertEqual('done', answer)
        self.assertEqual([], manager.executed)
        tool.assert_awaited_once_with({'short_id': 'T-1'})
        result = client.messages.calls[1]['messages'][-1]['content'][0]
        self.assertEqual('Made <#C1>.', result['content'])

    async def test_max_rounds(self) -> None:
        client = FakeClient(
            [
                Response([_tool('t1', 'list', {})], 'tool_use'),
                Response([_tool('t2', 'list', {})], 'tool_use'),
            ]
        )
        manager = FakeManager([('a', False), ('b', False)])
        answer = await self._run(client, manager, max_rounds=2)
        self.assertIn('tool-call limit', answer)

    async def test_max_tokens_adds_notice(self) -> None:
        client = FakeClient(
            [
                Response(
                    [_text('partial'), _tool('t1', 'list', {})], 'max_tokens'
                )
            ]
        )
        manager = FakeManager([])
        answer = await self._run(client, manager)
        self.assertTrue(answer.startswith('partial\n\n'))
        self.assertIn('cut off at the 100-token output limit', answer)
        self.assertEqual([], manager.executed)
        self.assertEqual(1, len(client.messages.calls))

    async def test_api_error(self) -> None:
        err = anthropic.APIError(
            'boom', request=httpx.Request('POST', 'http://x'), body=None
        )
        client = FakeClient([err])
        answer = await self._run(client, FakeManager([]))
        self.assertIn('error', answer.lower())

    async def _run_tools(self, client, manager, **overrides):
        kwargs = {
            'messages': [{'role': 'user', 'content': 'q'}],
            'system': 'sys',
            'tools': [{'name': 'list'}],
            'auth_token': 'tok',
            'model': 'm',
            'max_tokens': 100,
            'max_rounds': 5,
            'external': self.external,
            'api_client': client,
        }
        kwargs.update(overrides)
        patches = self._patch(client, manager)
        for patch in patches:
            patch.start()
        try:
            return await agent.run_turn(**kwargs)
        finally:
            for patch in patches:
                patch.stop()

    async def test_task_creates_get_idempotency_keys(self) -> None:
        create = 'create_ticket_api_organizations__org_slug__tickets__post'
        client = FakeClient(
            [
                Response(
                    [
                        _tool('t1', 'list_agents', {'org_slug': 'o'}),
                        _tool(
                            't2',
                            create,
                            {'agent_slug': 'mender', 'idempotency_key': 'x'},
                        ),
                        _tool('t3', create, {'agent_slug': 'triage'}),
                    ],
                    'tool_use',
                ),
                Response(
                    [_tool('t4', create, {'agent_slug': 'mender'})], 'tool_use'
                ),
                Response([_text('done')], 'end_turn'),
            ]
        )
        manager = FakeManager([('ok', False)] * 4)
        await self._run_tools(
            client, manager, idempotency_prefix='slack:C1:1.5'
        )
        inputs = [tool_input for _, tool_input, _ in manager.executed]
        self.assertEqual({'org_slug': 'o'}, inputs[0])
        self.assertEqual(
            ['slack:C1:1.5:mender:1', 'slack:C1:1.5:triage:1'],
            [inputs[1]['idempotency_key'], inputs[2]['idempotency_key']],
        )
        self.assertEqual('slack:C1:1.5:mender:2', inputs[3]['idempotency_key'])

    async def test_no_prefix_leaves_task_create_input(self) -> None:
        create = 'create_ticket_organizations__org_slug__tickets__post'
        client = FakeClient(
            [
                Response(
                    [_tool('t1', create, {'agent_slug': 'mender'})],
                    'tool_use',
                ),
                Response([_text('done')], 'end_turn'),
            ]
        )
        manager = FakeManager([('ok', False)])
        await self._run_tools(client, manager)
        self.assertEqual({'agent_slug': 'mender'}, manager.executed[0][1])

    async def test_on_status_called_with_tools(self) -> None:
        client = FakeClient(
            [
                Response([_tool('t1', 'list', {})], 'tool_use'),
                Response([_text('done')], 'end_turn'),
            ]
        )
        statuses: list[str] = []

        async def on_status(text: str) -> None:
            statuses.append(text)

        await self._run_tools(
            client, FakeManager([('ok', False)]), on_status=on_status
        )
        self.assertEqual(['Looking up data with `list`…'], statuses)

    async def test_large_tool_result_replaced(self) -> None:
        client = FakeClient(
            [
                Response([_tool('t1', 'list', {})], 'tool_use'),
                Response([_text('done')], 'end_turn'),
            ]
        )
        await self._run_tools(
            client,
            FakeManager([('x' * 50, False)]),
            max_tool_result_chars=10,
        )
        working = client.messages.calls[-1]['messages']
        tool_result = working[2]['content'][0]
        self.assertTrue(tool_result['is_error'])
        self.assertIn('too much data', tool_result['content'])


class MapErrorTests(helpers.TestCase):
    @staticmethod
    def _resp(status: int) -> httpx.Response:
        return httpx.Response(
            status, request=httpx.Request('POST', 'http://x')
        )

    def test_rate_limit(self) -> None:
        err = anthropic.RateLimitError(
            'r', response=self._resp(429), body=None
        )
        self.assertEqual(agent._RATE_LIMIT_MESSAGE, agent._map_api_error(err))

    def test_overloaded_529(self) -> None:
        err = anthropic.APIStatusError(
            'o', response=self._resp(529), body=None
        )
        self.assertEqual(agent._OVERLOADED_MESSAGE, agent._map_api_error(err))

    def test_internal_server_error(self) -> None:
        err = anthropic.InternalServerError(
            'o', response=self._resp(500), body=None
        )
        self.assertEqual(agent._OVERLOADED_MESSAGE, agent._map_api_error(err))

    def test_prompt_too_long(self) -> None:
        err = anthropic.BadRequestError(
            'prompt is too long', response=self._resp(400), body=None
        )
        self.assertEqual(agent._TOO_LONG_MESSAGE, agent._map_api_error(err))

    def test_generic(self) -> None:
        err = anthropic.BadRequestError(
            'nope', response=self._resp(400), body=None
        )
        self.assertEqual(
            agent._GENERIC_ERROR_MESSAGE, agent._map_api_error(err)
        )

    def test_describe_tools_sorted_unique(self) -> None:
        self.assertEqual(
            'Looking up data with `a`, `b`…',
            agent._describe_tools(
                [{'name': 'b'}, {'name': 'a'}, {'name': 'a'}]
            ),
        )

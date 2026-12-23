"""A task of a swarm run: class selection, the outcome of a project run,
selection rows, engine events, GitHub tokens, and the clone heads."""

import asyncio
import contextlib
import datetime
import hashlib
import json
import pathlib
import tempfile
import typing
import unittest
import urllib.request
from unittest import mock

import claude_agent_sdk as sdk
import httpx
import referencing.exceptions

import imbi.swarm
from imbi.harness import (
    api,
    ipc,
    privilege,
    redact,
    runner,
    swarm,
    swarm_broker,
    task,
)
from imbi.swarm import models, workspace

from . import test_task


def swarm_claim(kind: str = 'swarm') -> dict[str, typing.Any]:
    claim = test_task.claim(github_app_binding=test_task.BINDING)
    claim['task']['origin'] = {'kind': 'swarm_run', 'task_kind': kind}
    claim['api_token'] = 'iat-api'
    return claim


class SelectionTestCase(unittest.TestCase):
    def test_runner_picks_the_class_from_the_task_kind(self) -> None:
        subject = runner.Runner(
            runner.Settings(
                api_url='http://imbi.test', pool='p', instance='i', model=None
            ),
            ('id', 'secret'),
            pathlib.Path('/nonexistent'),
        )
        subject.layout = mock.Mock()
        for claim, expected in (
            (swarm_claim(), 'SwarmRun'),
            (test_task.claim(), 'TaskRun'),
        ):
            with (
                mock.patch.object(swarm, 'SwarmRun') as swarm_run,
                mock.patch.object(task, 'TaskRun') as task_run,
                mock.patch('asyncio.create_task'),
            ):
                subject._start(claim, build=True)
            called = 'SwarmRun' if swarm_run.called else 'TaskRun'
            self.assertEqual(called, expected)
            self.assertNotEqual(swarm_run.called, task_run.called)

    def test_outcome_of_a_project_run(self) -> None:
        cases = {
            'pull_request': (
                {
                    'state': 'succeeded',
                    'outcome': 'pull_request',
                    'pull_request_url': 'https://github.com/a/b/pull/1',
                },
                ('done_acted', None),
                'succeeded',
            ),
            'no_change': (
                {'state': 'succeeded', 'outcome': 'no_change'},
                ('done_nothing_to_act_on', 'no_change'),
                'succeeded',
            ),
            'skipped': (
                {'state': 'skipped'},
                ('done_nothing_to_act_on', 'conditions_not_met'),
                'skipped',
            ),
            'conflict': (
                {'state': 'conflict', 'error': 'moved'},
                ('failed_external', 'branch_conflict'),
                'conflict',
            ),
            'failed': (
                {'state': 'failed', 'error': 'boom'},
                ('failed_external', 'swarm_failed'),
                'failed',
            ),
        }
        for name, (result, done, state) in cases.items():
            got, output = swarm.outcome(result)
            self.assertEqual(got, done, name)
            # imbi-api needs a reason for every outcome but done_acted.
            self.assertTrue(got[0] == 'done_acted' or got[1], name)
            self.assertEqual(output['result'], state, name)
        _, output = swarm.outcome(
            {
                'state': 'succeeded',
                'outcome': 'pull_request',
                'pull_request_url': 'u',
            }
        )
        self.assertEqual(output['pull_request_url'], 'u')
        self.assertFalse(output['no_change'])
        self.assertEqual(swarm.outcome({'state': 'cancelled'})[1], {})

    def test_dry_run_patch_is_cut(self) -> None:
        _, output = swarm.outcome(
            {
                'state': 'succeeded',
                'outcome': 'dry_run',
                'patch': 'x' * (swarm.PATCH_LIMIT + 10),
                'diff_stat': '1 file',
            }
        )
        self.assertLess(len(output['patch']), swarm.PATCH_LIMIT + 100)
        self.assertIn('cut at 192 KiB', output['patch'])
        self.assertEqual(output['diff_stat'], '1 file')

    def test_dry_run_patch_is_cut_by_json_size(self) -> None:
        # A tab is one byte of UTF-8 but two bytes of JSON.
        _, output = swarm.outcome(
            {
                'state': 'succeeded',
                'outcome': 'dry_run',
                'patch': '\t' * (swarm.PATCH_LIMIT - 10),
            }
        )
        size = len(json.dumps(output['patch'], ensure_ascii=False).encode())
        self.assertLessEqual(size, swarm.PATCH_LIMIT)
        self.assertIn('cut at 192 KiB', output['patch'])

    def test_dry_run_output_fits_the_api_limit(self) -> None:
        _, output = swarm.outcome(
            {
                'state': 'succeeded',
                'outcome': 'dry_run',
                'patch': 'x' * (swarm.PATCH_LIMIT + 10),
                'diff_stat': ' a | 1 +\n' * 20_000,
            }
        )
        size = len(json.dumps(output, ensure_ascii=False).encode())
        self.assertLessEqual(size, 256 * 1024)
        self.assertIn('cut at 16 KiB', output['diff_stat'])
        self.assertEqual(output['detail'], output['diff_stat'])

    def test_default_branch_only_with_no_pull_request(self) -> None:
        branch = 'imbi-automations/x'
        self.assertEqual(
            swarm.push_branches({}, branch, 'main'),
            (frozenset({branch}), None),
        )
        self.assertEqual(
            swarm.push_branches(
                {'github': {'create_pull_request': False}}, branch, 'main'
            ),
            (frozenset({branch, 'main'}), 'main'),
        )

    def test_repository_attributes_of_the_definition(self) -> None:
        definition = {
            'actions': [
                {
                    'type': 'github',
                    'command': 'update_repository',
                    'attributes': {
                        'visibility': 'internal',
                        'homepage': '{{ project.links.docs }}',
                        'description': '{% if x %}a{% else %}b{% endif %}',
                    },
                },
                {
                    'type': 'github',
                    'command': 'update_repository',
                    'attributes': {'visibility': 'private', 'homepage': 'x'},
                },
                {'type': 'github', 'command': 'sync_environments'},
                {'type': 'shell', 'attributes': {'private': True}},
            ]
        }
        self.assertEqual(
            swarm.repository_attributes(definition),
            {
                # Literal values: merged across the actions.
                'visibility': frozenset({'"internal"', '"private"'}),
                # A template: the key only.
                'homepage': None,
                'description': None,
            },
        )

    def test_selection_rows(self) -> None:
        rows = swarm.selection_rows(
            {
                'selected': [{'id': 1}],
                'not_selected': [
                    {'project': {'id': 2}, 'reason': 'filter', 'detail': None},
                    {
                        'project': {'id': 3},
                        'reason': 'error',
                        'detail': 'x' * 5000,
                    },
                ],
            }
        )
        self.assertEqual(rows[0], {'project_id': '1', 'selected': True})
        self.assertEqual(
            rows[1],
            {
                'project_id': '2',
                'selected': False,
                'reason': 'filter',
                'detail': None,
            },
        )
        self.assertEqual(len(rows[2]['detail']), 4000)


class SwarmRunTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        patcher = mock.patch.object(
            privilege, 'effective', return_value=contextlib.nullcontext()
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.call = mock.AsyncMock()
        patcher = mock.patch.object(ipc, 'call', self.call)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = mock.AsyncMock(spec=api.Api)
        self.client.http = mock.Mock(base_url=httpx.URL('http://imbi-api'))
        self.client.create_resolution.side_effect = (
            lambda _token, body: test_task.created(body['purpose'])
        )
        (self.tmp / 'published').mkdir()
        layout = task.Layout(self.tmp / 'chain', self.tmp / 'published')
        layout.make()
        self.redactor = redact.Redactor()
        self.subject = swarm.SwarmRun(
            self.client,
            swarm_claim(),
            layout,
            self.redactor,
            instance='pod',
            transcripts=self.tmp / 'transcripts',
        )
        self.log: list[str] = []
        self.subject.api = mock.AsyncMock(spec=api.TaskApi)
        self.subject.api.short_id = 'T-1'

        async def write(kind: str, target: str) -> None:
            self.log.append(f'write {kind} {target}')

        async def head(branch: str, sha: str | None, by: str) -> None:
            self.log.append(f'head {branch} {sha} {by}')

        self.subject.api.swarm_external_write.side_effect = write
        self.subject.api.swarm_branch_head.side_effect = head

    async def test_the_start_reads_no_ticket_history(self) -> None:
        self.subject.api.history.return_value = {'entries': []}
        self.assertEqual(self.subject.session, {})
        self.assertEqual(await self.subject.read_history(), '')

    async def test_events_of_the_engine(self) -> None:
        recorded: list[str] = []
        self.subject.recorder.event = lambda kind, payload: recorded.append(  # type: ignore[method-assign]
            f'{kind} {payload["phase"]}'
        ) or self.log.append('event')
        await self.subject.take_events(
            {
                'event': {
                    'kind': 'possible_external_write',
                    'action': 'run-script',
                    'data': {'type': 'shell'},
                },
            }
        )
        # The possible write is in imbi-api before the action runs.
        self.assertEqual(self.log, ['write shell run-script', 'event'])
        self.assertEqual(
            recorded, ['phase.changed swarm.possible_external_write']
        )

    def test_spec_gives_dry_run_and_workspace_to_the_engine(self) -> None:
        self.subject.ticket = {
            'kind': 'swarm',
            'swarm_slug': 'fix-ci',
            'options': {'dry_run': True},
        }
        self.subject.bundle = {'model': {'model_id': 'claude-x'}}
        home = self.tmp / 'home'
        spec = self.subject._spec(
            home, 'http://proxy', 'github.com', {}, None, 'p1', None
        )
        configuration = models.Configuration.model_validate(
            spec['configuration']
        )
        self.assertEqual(spec['kind'], 'project')
        self.assertTrue(configuration.dry_run)
        self.assertEqual(str(configuration.workspace_dir), str(home / 'tmp'))

    def test_a_session_has_the_agent_system_prompt(self) -> None:
        self.subject.bundle = {'prompt': {'system': 'You map relationships.'}}
        self.subject.config = {'system_prompt_prefix': 'Org prefix.'}
        # The request gives only the parts of the engine: it cannot
        # remove the prompt of the agent or the untrusted-data rule.
        self.subject.session = self.session(workflow_prompt='Workflow.')
        prompt = self.subject.system_prompt()
        self.assertTrue(
            prompt.startswith(
                'Engine rules.\n\n---\n\nOrg prefix.\n\nYou map relationships.'
            )
        )
        self.assertTrue(
            prompt.endswith(f'{task.UNTRUSTED_RULE}\n\n---\n\nWorkflow.')
        )
        # The harness rules name tools that the engine does not have.
        self.assertNotIn('report_outcome', prompt)

    def session(self, **fields: typing.Any) -> dict[str, typing.Any]:
        return {
            'prompt': 'Fix it',
            'engine_prompt': 'Engine rules.',
            'cwd': str(self.subject.home / 'tmp' / 'w' / 'repository'),
            'timeout': 60,
            'tools': [
                {
                    'name': 'submit_agent_response',
                    'description': 'Submit',
                    'input_schema': {
                        'type': 'object',
                        'properties': {'message': {'type': 'string'}},
                        'required': ['message'],
                    },
                }
            ],
            **fields,
        }

    def test_spec_runs_the_sessions_in_the_runner(self) -> None:
        self.subject.ticket = {'kind': 'swarm', 'swarm_slug': 'fix-ci'}
        self.subject.bundle = {'model': {'model_id': 'claude-x'}}
        spec = self.subject._spec(
            self.tmp / 'home',
            'http://proxy',
            'github.com',
            {},
            None,
            'p1',
            None,
        )
        models.Configuration.model_validate(spec['configuration'])
        # No relay, tool, or hook data goes to the engine.
        self.assertNotIn('mcp', json.dumps(spec))

    async def test_a_denied_tool_is_refused_in_a_session(self) -> None:
        self.subject.config = {'denied_tools': ['Bash']}
        self.subject.session = self.session()
        self.subject.own_tools = frozenset(
            {'mcp__agent_tools__submit_agent_response'}
        )
        options = self.subject.options('http://proxy')
        self.assertIn('Bash', options.disallowed_tools)
        self.assertNotIn('Bash', options.allowed_tools)
        self.assertIn(
            'mcp__agent_tools__submit_agent_response', options.allowed_tools
        )
        self.assertFalse(set(options.allowed_tools) & set(task.IMBI_TOOLS))
        assert isinstance(options.mcp_servers, dict)
        self.assertNotIn('imbi', options.mcp_servers)
        self.assertIn('agent_tools', options.mcp_servers)
        self.assertEqual(options.permission_mode, 'dontAsk')
        assert isinstance(options.system_prompt, dict)
        self.assertEqual(
            options.system_prompt['append'], self.subject.system_prompt()
        )
        self.assertIsNone(options.output_format)
        # The model calls go through the metered model proxy of the task,
        # so their cost counts for the ticket and the run.
        self.assertEqual(options.env['ANTHROPIC_BASE_URL'], 'http://proxy')
        context = typing.cast('sdk.HookContext', {'signal': None})

        def hook(name: str) -> sdk.HookInput:
            return typing.cast(
                'sdk.HookInput',
                {
                    'hook_event_name': 'PreToolUse',
                    'tool_name': name,
                    'tool_input': {},
                },
            )

        refused = await self.subject.pre_tool_use(hook('Bash'), 'u1', context)
        self.assertEqual(
            refused.get('hookSpecificOutput', {}).get('permissionDecision'),
            'deny',
        )
        own = 'mcp__agent_tools__submit_agent_response'
        self.assertEqual(
            await self.subject.pre_tool_use(hook(own), 'u2', context), {}
        )

    async def test_a_session_gives_back_the_calls_of_the_own_tools(
        self,
    ) -> None:
        async def run_sdk(proxy_url: str) -> None:
            self.assertEqual(proxy_url, 'http://proxy')
            self.assertEqual(str(self.subject.cwd), self.session()['cwd'])
            self.assertEqual(self.subject.instruction(), 'Fix it')
            server = self.subject.options(proxy_url).mcp_servers
            assert isinstance(server, dict)
            submit = self.subject._capture(self.session()['tools'][0])
            # The model gets the schema error and can call again.
            for wrong in ({}, {'message': 3}):
                refused = await submit.handler(wrong)
                self.assertTrue(refused['is_error'])
            await submit.handler({'message': 'done'})
            self.subject.result = mock.Mock(is_error=False)

        self.subject.proxy_url = 'http://proxy'
        self.subject.run_sdk = run_sdk  # type: ignore[method-assign]
        reply = await self.subject.run_session(self.session())
        self.assertEqual(
            reply,
            {
                'calls': [
                    {
                        'name': 'submit_agent_response',
                        'arguments': {'message': 'done'},
                    }
                ]
            },
        )
        self.assertEqual(self.subject.own_tools, frozenset())

    @staticmethod
    def hook(name: str) -> sdk.HookInput:
        return typing.cast(
            'sdk.HookInput',
            {'hook_event_name': 'PreToolUse', 'tool_name': name},
        )

    async def test_an_own_tool_waits_while_the_ticket_is_paused(
        self,
    ) -> None:
        context = typing.cast('sdk.HookContext', {'signal': None})
        own = 'mcp__agent_tools__submit_agent_response'
        self.subject.own_tools = frozenset({own})
        self.subject.control = 'pause'
        wait = mock.AsyncMock(return_value=None)
        self.subject.wait_while_paused = wait  # type: ignore[method-assign]
        self.assertEqual(
            await self.subject.pre_tool_use(self.hook(own), 'u1', context), {}
        )
        wait.assert_awaited_once()
        # A cancel during the pause refuses the call.
        wait.return_value = 'task_stopped'
        refused = await self.subject.pre_tool_use(
            self.hook(own), 'u2', context
        )
        self.assertIn(
            'task_stopped',
            refused.get('hookSpecificOutput', {}).get(
                'permissionDecisionReason', ''
            ),
        )

    async def test_a_dry_run_refuses_a_relayed_write(self) -> None:
        context = typing.cast('sdk.HookContext', {'signal': None})
        write = 'mcp__imbi_api__update_project'
        self.subject.recorder.writes = {write}
        self.subject.ticket = {'options': {'dry_run': True}}
        policy = mock.AsyncMock(return_value={})
        with mock.patch.object(task.TaskRun, 'pre_tool_use', policy):
            refused = await self.subject.pre_tool_use(
                self.hook(write), 'u1', context
            )
            read = await self.subject.pre_tool_use(
                self.hook('mcp__imbi_api__get_project'), 'u2', context
            )
        self.assertEqual(
            refused.get('hookSpecificOutput', {}).get(
                'permissionDecisionReason'
            ),
            'Refused by Imbi: dry_run_write',
        )
        self.assertEqual(
            self.subject.recorder.decisions['u1']['reason'], 'dry_run_write'
        )
        self.assertEqual(read, {})
        self.assertEqual(self.log, [])

    async def test_a_relayed_write_is_recorded_before_it_is_sent(
        self,
    ) -> None:
        context = typing.cast('sdk.HookContext', {'signal': None})
        imbi_write = 'mcp__imbi_api__update_project'
        plugin_write = 'mcp__plugin_acme_srv__create'
        self.subject.recorder.writes = {imbi_write, plugin_write}
        self.subject.ticket = {'options': {'dry_run': False}}
        policy = mock.AsyncMock(return_value={})
        with mock.patch.object(task.TaskRun, 'pre_tool_use', policy):
            for name in (imbi_write, plugin_write, 'mcp__imbi_api__get'):
                self.assertEqual(
                    await self.subject.pre_tool_use(
                        self.hook(name), 'u1', context
                    ),
                    {},
                )
            # A write that the policy refuses is not recorded.
            policy.return_value = {'hookSpecificOutput': {}}
            await self.subject.pre_tool_use(
                self.hook(imbi_write), 'u2', context
            )
            # A write that imbi-api did not record is not sent.
            policy.return_value = {}
            self.subject.api.swarm_external_write.side_effect = (
                httpx.ConnectError('down')
            )
            refused = await self.subject.pre_tool_use(
                self.hook(imbi_write), 'u3', context
            )
        self.assertEqual(
            self.log,
            [
                f'write imbi {imbi_write}',
                f'write callable {plugin_write}',
            ],
        )
        self.assertEqual(
            refused.get('hookSpecificOutput', {}).get(
                'permissionDecisionReason'
            ),
            'Refused by Imbi: external_write_unrecorded',
        )

    async def test_a_remote_ref_is_refused_and_never_fetched(self) -> None:
        remote = {
            'type': 'object',
            'properties': {'a': {'$ref': 'https://example.invalid/s.json'}},
        }
        self.subject.run_sdk = mock.AsyncMock()  # type: ignore[method-assign]
        with mock.patch.object(
            urllib.request, 'urlopen', side_effect=AssertionError('fetched')
        ) as urlopen:
            reply = await self.subject.run_session(
                self.session(tools=[{'name': 'ok', 'input_schema': remote}])
            )
            self.assertEqual(reply, {'error': 'invalid_session'})
            self.subject.run_sdk.assert_not_awaited()
            # The validator of an own tool never fetches a reference.
            tool = self.subject._capture(
                {'name': 'ok', 'input_schema': remote}
            )
            with self.assertRaises(referencing.exceptions.Unresolvable):
                await tool.handler({'a': 1})
            # A reference in the same document is valid.
            local = {
                'type': 'object',
                '$defs': {'s': {'type': 'string'}},
                'properties': {'a': {'$ref': '#/$defs/s'}},
            }
            self.assertTrue(swarm._valid_schema(local))
            tool = self.subject._capture({'name': 'ok', 'input_schema': local})
            refused = await tool.handler({'a': 1})
            self.assertTrue(refused['is_error'])
        urlopen.assert_not_called()

    async def test_a_failure_stops_the_session(self) -> None:
        self.subject.loop = asyncio.get_running_loop()
        client = mock.AsyncMock()

        async def run_sdk(_proxy_url: str) -> None:
            self.subject.client = client
            # A pinned plugin did not load (TaskRun._check_plugins).
            self.subject.failure = 'plugin_not_loaded'
            self.subject.stop()
            assert self.subject.stopping is not None
            await self.subject.stopping
            self.subject.result = mock.Mock(is_error=False)

        self.subject.run_sdk = run_sdk  # type: ignore[method-assign]
        reply = await self.subject.run_session(self.session())
        self.assertEqual(reply, {'error': 'plugin_not_loaded'})
        client.interrupt.assert_awaited_once()

    async def test_two_sessions_start_clean(self) -> None:
        seen: list[tuple[object, set[str]]] = []

        async def run_sdk(_proxy_url: str) -> None:
            seen.append(
                (self.subject.server_watch, set(self.subject.background))
            )
            # The SDK client of this session leaves its state.
            self.subject.server_watch = mock.Mock()
            self.subject.background.add('bg-1')
            self.subject.reader = mock.Mock()
            self.subject.result = mock.Mock(is_error=False)

        self.subject.run_sdk = run_sdk  # type: ignore[method-assign]
        for _ in range(2):
            reply = await self.subject.run_session(self.session())
            self.assertEqual(reply, {'calls': []})
        self.assertEqual(seen, [(None, set()), (None, set())])
        self.assertIsNone(self.subject.reader)

    async def test_a_session_times_out_or_stops(self) -> None:
        async def slow(_proxy_url: str) -> None:
            await asyncio.sleep(10)

        self.subject.run_sdk = slow  # type: ignore[method-assign]
        reply = await self.subject.run_session(self.session(timeout=0.01))
        self.assertEqual(reply, {'timed_out': True})

        async def stopped(_proxy_url: str) -> None:
            return None

        self.subject.run_sdk = stopped  # type: ignore[method-assign]
        reply = await self.subject.run_session(self.session())
        self.assertEqual(reply, {'error': 'stopped'})

    async def test_an_invalid_session_is_refused(self) -> None:
        self.subject.run_sdk = mock.AsyncMock()  # type: ignore[method-assign]
        for fields in (
            {'cwd': '/etc'},
            {'cwd': str(self.subject.home / '..' / 'other')},
            {'tools': [{'name': 'a b'}]},
            {'tools': [{'name': 'x__get_project'}]},
            {'tools': [{'name': 'ok', 'input_schema': {'type': 7}}]},
            {'tools': [{'name': 'ok', 'input_schema': 'x'}]},
        ):
            reply = await self.subject.run_session(self.session(**fields))
            self.assertEqual(reply, {'error': 'invalid_session'}, fields)
        self.subject.run_sdk.assert_not_awaited()

    async def test_an_own_tool_cannot_take_a_relayed_tool_name(self) -> None:
        """A forged session cannot name an own tool, which skips the
        policy, so that it is a tool of a relay or a plugin server."""
        self.subject.run_sdk = mock.AsyncMock()  # type: ignore[method-assign]
        self.subject.plugin_relays = [
            mock.Mock(prefix='mcp__agent_tools__plugin')
        ]
        self.subject.plugin_servers = ['mcp__agent_tools__srv']
        for name in ('plugin__get', 'srv'):
            reply = await self.subject.run_session(
                self.session(
                    tools=[{'name': name, 'input_schema': {'type': 'object'}}]
                )
            )
            self.assertEqual(reply, {'error': 'invalid_session'}, name)
        self.subject.run_sdk.assert_not_awaited()

    async def test_a_second_session_is_refused_at_once(self) -> None:
        """A nested request from the model of a session gets 409 and
        does not wait for the session that runs its tool call."""
        started = asyncio.Event()

        async def run_sdk(_proxy_url: str) -> None:
            started.set()
            await asyncio.sleep(10)

        self.subject.run_sdk = run_sdk  # type: ignore[method-assign]
        first = asyncio.create_task(self.subject.run_session(self.session()))
        await started.wait()
        with self.assertRaises(swarm_broker.Conflict):
            await self.subject.run_session(self.session())
        first.cancel()

    async def test_outcome_fails_when_the_prompt_did_not_render(self) -> None:
        self.subject.bundle = {'prompt_error': 'undefined variable'}
        with self.assertRaises(task.Failed) as raised:
            await self.subject._outcome()
        self.assertEqual(raised.exception.reason, 'prompt_render_failed')

    def test_github_host_of_the_repository_or_the_binding(self) -> None:
        self.subject.bundle = {'github_host': 'acme.ghe.com'}
        # The planner has no repository: the host of the binding.
        self.assertEqual(self.subject._github_host(None), 'acme.ghe.com')
        self.assertEqual(
            self.subject._github_host({'host': 'ops.ghe.com'}), 'ops.ghe.com'
        )
        self.subject.bundle = {}
        with self.assertRaises(task.Failed) as raised:
            self.subject._github_host(None)
        self.assertEqual(raised.exception.reason, 'github_app_binding_missing')

    async def test_clone_heads_keep_the_heads_of_a_push(self) -> None:
        self.subject.ticket = {
            'project_run': {
                'branch_heads': {
                    'imbi-automations/x': {'head': 'a' * 40, 'by': 'push'},
                    'main': {'head': 'b' * 40, 'by': 'clone'},
                }
            }
        }
        git = mock.AsyncMock()
        git.remote_heads.return_value = (
            'main',
            {'imbi-automations/x': 'c' * 40, 'main': 'd' * 40},
        )
        with mock.patch.object(
            self.subject, 'github_token', mock.AsyncMock(return_value='t')
        ):
            default, heads = await self.subject._clone_heads(
                git, 'https://github.com/acme/app', 'imbi-automations/x'
            )
        self.assertEqual(default, 'main')
        # A person's change since the push stays a conflict at the next
        # push; the clone head of main is new for this attempt.
        self.assertEqual(
            heads, {'imbi-automations/x': 'a' * 40, 'main': 'd' * 40}
        )
        self.assertEqual(self.log, [f'head main {"d" * 40} clone'])

    async def test_clone_heads_of_a_resume_keep_the_archived_clone(
        self,
    ) -> None:
        self.subject.ticket = {
            'project_run': {
                'mode': 'resume',
                'branch_heads': {
                    'imbi-automations/x': {'head': 'a' * 40, 'by': 'clone'},
                },
            }
        }
        git = mock.AsyncMock()
        git.remote_heads.return_value = (
            'main',
            {'imbi-automations/x': 'c' * 40, 'main': 'd' * 40},
        )
        with mock.patch.object(
            self.subject, 'github_token', mock.AsyncMock(return_value='t')
        ):
            _, heads = await self.subject._clone_heads(
                git, 'https://github.com/acme/app', 'imbi-automations/x'
            )
        # The archive starts from the clone head, so a head that moved
        # since that clone is a conflict at the push.
        self.assertEqual(
            heads, {'imbi-automations/x': 'a' * 40, 'main': 'd' * 40}
        )
        self.assertEqual(self.log, [f'head main {"d" * 40} clone'])

    async def test_github_tokens_are_kept_and_renewed(self) -> None:
        expires = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
            hours=1
        )
        values = iter(['ghs_one', 'ghs_two'])
        fetch = mock.AsyncMock(
            side_effect=lambda *_, **__: {
                'material': next(values),
                'expires_at': expires.isoformat(),
            }
        )
        with mock.patch.object(self.subject, 'fetch', fetch):
            self.assertEqual(
                await self.subject.github_token('swarm_read'), 'ghs_one'
            )
            self.assertEqual(
                await self.subject.github_token('swarm_read'), 'ghs_one'
            )
            # A 401: the broker asks for a new one.
            self.assertEqual(
                await self.subject.github_token(
                    'swarm_read', failed='ghs_one'
                ),
                'ghs_two',
            )
        # The runner keeps the token: the executor does not release it.
        fetch.assert_awaited_with(
            test_task.BINDING,
            'swarm_read',
            'swarm_read',
            release=False,
            repository=None,
        )
        # The resolution expires before the GitHub token: renew before.
        self.assertLess(
            self.subject.tokens['swarm_read', None].credential.expires_at,
            expires - datetime.timedelta(minutes=50),
        )
        for refresher in self.subject.tokens.values():
            refresher.stop()

    async def test_planner_has_one_github_token_for_each_owner(
        self,
    ) -> None:
        values = iter(['ghs_octo', 'ghs_tools'])
        fetch = mock.AsyncMock(
            side_effect=lambda *_, **__: {'material': next(values)}
        )
        with mock.patch.object(self.subject, 'fetch', fetch):
            for repository, token in (
                ('octo/app', 'ghs_octo'),
                ('Octo/other', 'ghs_octo'),
                ('tools/lint', 'ghs_tools'),
            ):
                self.assertEqual(
                    await self.subject.github_token(
                        'swarm_read', repository=repository
                    ),
                    token,
                )
        self.assertEqual(
            [c.kwargs['repository'] for c in fetch.await_args_list],
            ['octo/app', 'tools/lint'],
        )
        self.assertEqual(
            set(self.subject.tokens),
            {('swarm_read', 'octo'), ('swarm_read', 'tools')},
        )
        for refresher in self.subject.tokens.values():
            refresher.stop()

    async def test_planner_posts_rows_in_batches(self) -> None:
        self.subject.ticket = {'kind': 'swarm_planner'}
        selected = [{'id': n} for n in range(swarm.ROWS_PER_POST + 1)]
        self.subject.engine_result = {'selection': {'selected': selected}}
        done = await self.subject._finish({'exit_code': 0})
        self.assertEqual(done, ('done_acted', None))
        calls = self.subject.api.swarm_selections.await_args_list
        self.assertEqual(
            [(len(c.args[0]), c.kwargs['done']) for c in calls],
            [(swarm.ROWS_PER_POST, False), (1, True)],
        )
        self.subject.api.swarm_selections.reset_mock()
        self.subject.engine_result = {'selection': {}}
        await self.subject._finish({'exit_code': 0})
        self.subject.api.swarm_selections.assert_awaited_once_with(
            [], done=True
        )

    async def test_no_result_fails_the_task(self) -> None:
        self.subject.ticket = {'kind': 'swarm'}
        done = await self.subject._finish(
            {'exit_code': 1, 'output': 'Traceback: boom'}
        )
        self.assertEqual(done, ('failed_external', 'swarm_engine_failed'))
        self.assertIn('boom', str(self.subject.recorder.pending))

    async def test_project_run_result_is_the_output(self) -> None:
        self.subject.ticket = {'kind': 'swarm'}
        self.subject.engine_result = {
            'result': {
                'state': 'succeeded',
                'outcome': 'pushed',
                'pushed_commit': 'a',
            }
        }
        done = await self.subject._finish({'exit_code': 0})
        self.assertEqual(done, ('done_acted', None))
        self.assertEqual(self.subject.structured_output['pushed_commit'], 'a')

    async def test_resume_downloads_the_archive(self) -> None:
        path = self.tmp / 'resume.tar.gz'
        data = b'archive'
        pushed = {'imbi/bump': {'head': 'a', 'by': 'push'}}
        manifest = {
            'format': workspace.FORMAT,
            'sha256': hashlib.sha256(data).hexdigest(),
            'swarm_version': 2,
            'branch_heads': pushed,
        }
        self.subject.ticket = {'kind': 'swarm', 'version': 2}

        async def download(out: typing.BinaryIO) -> str:
            out.write(data)
            return hashlib.sha256(data).hexdigest()

        self.subject.api.swarm_workspace.side_effect = download
        # A clone record of a later pod is not a change of the heads.
        cloned = pushed | {'main': {'head': 'c', 'by': 'clone'}}
        run = {'archive': manifest, 'branch_heads': cloned}
        await self.subject._download(run, path)
        self.assertEqual(path.read_bytes(), data)
        for bad, reason in (
            ({'format': workspace.FORMAT + 1}, 'workspace_format'),
            ({'swarm_version': 1}, 'workspace_swarm_version'),
            ({'branch_heads': {}}, 'workspace_branch_heads'),
            ({'sha256': '0' * 64}, 'workspace_checksum'),
        ):
            with self.assertRaises(task.Failed) as raised:
                await self.subject._download(
                    run | {'archive': manifest | bad}, path
                )
            self.assertEqual(raised.exception.reason, reason)
        self.subject.api.swarm_workspace.side_effect = api.Refused(
            404, 'workspace_missing'
        )
        with self.assertRaises(task.Failed) as raised:
            await self.subject._download(run, path)
        self.assertEqual(raised.exception.reason, 'workspace_missing')

    def test_spec_of_a_resume(self) -> None:
        resume = {'stage': 'primary', 'action_index': 2}
        self.subject.ticket = {
            'kind': 'swarm',
            'swarm_slug': 'bump',
            'options': {'keep_workspace_on_failure': True},
            'project_run': {'mode': 'resume', 'resume': resume},
        }
        with mock.patch.object(self.subject, 'model_id', return_value='m'):
            spec = self.subject._spec(
                self.tmp,
                'http://proxy',
                'github.com',
                {},
                None,
                'p',
                None,
                self.tmp / 'tmp/resume.tar.gz',
            )
        self.assertEqual(spec['resume'], resume)
        self.assertEqual(spec['archive'], str(self.tmp / 'tmp/resume.tar.gz'))
        self.assertEqual(
            spec['keep_workspace'], str(self.tmp / 'tmp/kept.tar.gz')
        )

    async def test_a_failed_run_keeps_its_workspace(self) -> None:
        kept = self.tmp / 'kept.tar.gz'
        kept.write_bytes(b'archive')
        resume = {'stage': 'primary', 'action_name': 'flaky'}
        self.subject.ticket = {'kind': 'swarm'}
        self.subject.engine_spec = {'keep_workspace': str(kept)}
        self.subject.engine_result = {
            'result': {'state': 'failed', 'error': 'boom', 'resume': resume}
        }
        done = await self.subject._finish({'exit_code': 0})
        self.assertEqual(done, ('failed_external', 'swarm_failed'))
        upload = self.subject.api.swarm_workspace_upload
        upload.assert_awaited_once()
        archive, *rest = upload.await_args.args
        self.assertEqual(archive.name, str(kept))
        self.assertTrue(archive.closed)
        self.assertEqual(
            rest, [resume, imbi.swarm.__version__, workspace.FORMAT]
        )
        self.assertIn('kept for 7 days', str(self.subject.recorder.pending))

        # A refused or lost upload does not change the outcome.
        for error in (api.Refused(413, '413'), httpx.ReadTimeout('slow')):
            with self.subTest(type(error).__name__):
                self.subject.recorder.pending.clear()
                upload.side_effect = error
                done = await self.subject._finish({'exit_code': 0})
                self.assertEqual(done, ('failed_external', 'swarm_failed'))
                self.assertIn(
                    'was not kept', str(self.subject.recorder.pending)
                )

    async def test_a_closed_task_stops_the_engine(self) -> None:
        self.subject.loop = asyncio.get_running_loop()
        self.subject.engine = asyncio.create_task(asyncio.sleep(60))
        self.subject._state({'control': 'cancel'})
        self.assertIsNotNone(self.subject.cancel_timer)
        self.assertFalse(self.subject.engine.cancelled())
        self.subject._state({'status': 'closed'})
        await asyncio.sleep(0)
        self.assertTrue(self.subject.engine.cancelled())
        self.assertTrue(self.subject.cancelled())
        assert self.subject.cancel_timer is not None
        self.subject.cancel_timer.cancel()


class BrokerTransportTestCase(unittest.IsolatedAsyncioTestCase):
    """A host that ``NO_PROXY`` names goes direct: the egress proxy
    takes only ``CONNECT`` and answered ``405`` to every imbi-api read of
    the planner (#1254)."""

    async def _server(self, status: int, seen: list[str]) -> str:
        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            seen.append((await reader.readline()).decode())
            while (await reader.readline()) not in {b'\r\n', b''}:
                pass
            writer.write(
                f'HTTP/1.1 {status} -\r\ncontent-length: 2\r\n'
                'connection: close\r\n\r\n[]'.encode()
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, '127.0.0.1', 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        return f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'

    def _client(self, proxy: str) -> httpx.AsyncClient:
        env = {'HTTPS_PROXY': proxy, 'NO_PROXY': 'localhost,127.0.0.1'}
        return httpx.AsyncClient(transport=swarm.BrokerTransport(env))

    async def test_imbi_api_does_not_go_through_the_proxy(self) -> None:
        proxied: list[str] = []
        direct: list[str] = []
        proxy = await self._server(405, proxied)
        imbi = await self._server(200, direct)
        async with self._client(proxy) as http:
            response = await http.get(
                f'{imbi}/api/organizations/acme/environments/'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(proxied, [])
        self.assertEqual(
            direct, ['GET /api/organizations/acme/environments/ HTTP/1.1\r\n']
        )

    async def test_other_hosts_go_through_the_proxy(self) -> None:
        proxied: list[str] = []
        proxy = await self._server(405, proxied)
        async with self._client(proxy) as http:
            response = await http.get('http://github.test/repos/o/r')
        self.assertEqual(response.status_code, 405)
        self.assertEqual(
            proxied, ['GET http://github.test/repos/o/r HTTP/1.1\r\n']
        )

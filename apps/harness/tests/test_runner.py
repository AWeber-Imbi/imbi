"""The runner's lease fence and its one chain.

The SDK session and the user switches need the pod; the kind suite in
``isolation/`` covers them.
"""

import asyncio
import contextlib
import itertools
import pathlib
import tempfile
import typing
import unittest
from unittest import mock

import httpx
import respx

from imbi.harness import api, ipc, privilege, runner


class Fenced(BaseException):
    """Not an Exception, as os._exit is not: the heartbeat must not
    catch its own fence."""


def make_runner(**changes: typing.Any) -> runner.Runner:
    settings = runner.Settings(
        api_url='http://imbi.test',
        pool='general',
        instance='pod',
        model=None,
        **changes,
    )
    return runner.Runner(
        settings, ('id', 'secret'), pathlib.Path('/nonexistent')
    )


REAL_SLEEP = asyncio.sleep


class Clock:
    """Controlled time for the runner module: ``time.monotonic``,
    ``asyncio.sleep``, and ``asyncio.timeout``. A sleep moves the clock
    and yields once; a timeout only records its delay."""

    def __init__(self) -> None:
        self.now = 0.0
        self.delay = 0.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += delay
        await REAL_SLEEP(0)

    @contextlib.asynccontextmanager
    async def timeout(self, delay: float) -> typing.AsyncIterator[None]:
        self.delay = delay
        yield

    async def black_hole(self, *_: typing.Any) -> None:
        """A request with no reply: it ends at its timeout."""
        self.now += self.delay
        raise TimeoutError

    async def until(self, at: float) -> None:
        while self.now < at:
            await REAL_SLEEP(0)


class _Asyncio:
    """The asyncio module, with the clock's sleep and timeout."""

    def __init__(self, clock: Clock) -> None:
        self.sleep = clock.sleep
        self.timeout = clock.timeout

    def __getattr__(self, name: str) -> typing.Any:
        return getattr(asyncio, name)


class HeartbeatTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.runner = make_runner()
        self.api = mock.AsyncMock(spec=api.Api)
        self.runner.api = self.api
        self.clock = Clock()
        for name, value in (
            ('_fence', mock.Mock(side_effect=Fenced)),
            ('time', mock.Mock(monotonic=self.clock.monotonic)),
            ('asyncio', _Asyncio(self.clock)),
        ):
            patcher = mock.patch.object(runner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fence = typing.cast('mock.Mock', runner._fence)

    async def test_fences_before_the_lease_expires(self) -> None:
        self.api.heartbeat.side_effect = self.clock.black_hole
        with self.assertRaises(Fenced):
            await self.runner.heartbeat(lease_seconds=3)
        # The margin is a third of the lease: fence at 2 s, not at 3 s.
        self.assertLess(self.clock.now, 2.5)
        self.assertIn('lease', self.fence.call_args.args[0])

    async def test_fences_when_the_runner_is_unknown(self) -> None:
        self.api.heartbeat.side_effect = api.Refused(
            401, 'invalid_runner_credential'
        )
        with self.assertRaises(Fenced):
            await self.runner.heartbeat(lease_seconds=3)
        self.assertIn('does not know', self.fence.call_args.args[0])

    async def test_unexpected_error_is_a_failed_renewal(self) -> None:
        # For example a decode error: it must not end the heartbeat
        # before the fence.
        self.api.heartbeat.side_effect = ValueError('bad body')
        with (
            self.assertLogs('imbi.harness.runner', 'WARNING') as logs,
            self.assertRaises(Fenced),
        ):
            await self.runner.heartbeat(lease_seconds=3)
        self.assertGreaterEqual(self.clock.now, 1.5)
        self.assertIn('lease', self.fence.call_args.args[0])
        self.assertNotIn('bad body', '\n'.join(logs.output))

    async def test_non_json_body_still_renews(self) -> None:
        # Api.heartbeat reads only the status; a 200 renews.
        self.mock = respx.mock(base_url='http://imbi.test')
        self.mock.start()
        self.addCleanup(self.mock.stop)
        self.mock.post('/harness/runners/r/heartbeat').respond(
            200, text='not json'
        )
        self.runner.api = api.Api('http://imbi.test')
        self.runner.runner_id = 'r'
        task = asyncio.create_task(self.runner.heartbeat(lease_seconds=3))
        await asyncio.wait_for(self.clock.until(3.5), 10)
        self.assertFalse(task.done())
        task.cancel()
        self.fence.assert_not_called()

    async def test_heartbeat_that_stops_fences(self) -> None:
        with mock.patch.object(
            self.runner, '_renew', side_effect=RuntimeError('bug')
        ):
            with self.assertRaises(Fenced):
                await self.runner.heartbeat(lease_seconds=3)
        self.assertIn('RuntimeError', self.fence.call_args.args[0])

    async def test_cancel_does_not_fence(self) -> None:
        self.api.heartbeat.return_value = None
        task = asyncio.create_task(self.runner.heartbeat(lease_seconds=3))
        await asyncio.sleep(0.1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.fence.assert_not_called()

    async def test_keeps_running_while_renewed(self) -> None:
        self.api.heartbeat.return_value = None
        task = asyncio.create_task(self.runner.heartbeat(lease_seconds=3))
        await asyncio.wait_for(self.clock.until(3.5), 10)
        self.assertFalse(task.done())
        task.cancel()
        self.fence.assert_not_called()
        self.assertGreaterEqual(self.api.heartbeat.await_count, 4)


class OneChainTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_serve_returns_after_the_claim_even_on_failure(self) -> None:
        subject = make_runner()
        calls = 0

        async def cycle() -> None:
            nonlocal calls
            calls += 1
            subject.claimed = True
            raise api.Refused(500, 'finish_failed')

        subject.cycle = cycle  # type: ignore[method-assign]
        subject.remove_old_workspaces = mock.Mock()  # type: ignore[method-assign]
        with mock.patch.object(pathlib.Path, 'exists', return_value=True):
            await asyncio.wait_for(subject.serve(), 2)
        self.assertEqual(calls, 1)

    async def test_end_chain_kills_and_removes_the_workspace(self) -> None:
        subject = make_runner()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        workspace = pathlib.Path(tmp.name) / 'chain'
        (workspace / 'home').mkdir(parents=True)
        (workspace / 'home' / 'file').write_text('x')
        published = pathlib.Path(tmp.name) / 'published'
        (published / 'chain' / 'p').mkdir(parents=True)
        shared_tmp = pathlib.Path(tmp.name) / 'tmp'
        shared_tmp.mkdir()
        with (
            mock.patch.object(runner.task, 'PUBLISHED_PLUGINS', published),
            mock.patch.object(runner.task, 'SHARED_TMP', shared_tmp),
            mock.patch.object(privilege, 'kill_agent') as kill,
            mock.patch.object(
                privilege, 'effective', return_value=contextlib.nullcontext()
            ) as effective,
            mock.patch.object(ipc, 'call', mock.AsyncMock()) as call,
        ):
            await subject.end_chain(workspace)
        kill.assert_called_once_with()
        call.assert_awaited_once_with({'op': 'end_chain'})
        self.assertEqual(
            effective.call_args_list,
            [
                mock.call(privilege.AGENT),
                mock.call(privilege.AGENT),
                mock.call(),
            ],
        )
        self.assertFalse(workspace.exists())
        self.assertEqual(list(published.iterdir()), [])

    async def test_end_chain_empties_the_shared_tmp(self) -> None:
        subject = make_runner()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        outside = root / 'outside'
        outside.write_text('keep')
        shared_tmp = root / 'tmp'
        (shared_tmp / 'dir' / 'sub').mkdir(parents=True)
        (shared_tmp / 'dir' / 'sub' / 'file').write_text('x')
        (shared_tmp / 'file').write_text('x')
        (shared_tmp / 'link').symlink_to(outside)
        published = root / 'published'
        published.mkdir()
        with (
            mock.patch.object(runner.task, 'PUBLISHED_PLUGINS', published),
            mock.patch.object(runner.task, 'SHARED_TMP', shared_tmp),
            mock.patch.object(privilege, 'kill_agent'),
            mock.patch.object(
                privilege, 'effective', return_value=contextlib.nullcontext()
            ),
            mock.patch.object(ipc, 'call', mock.AsyncMock()),
        ):
            await subject.end_chain(root / 'chain')
        self.assertEqual(list(shared_tmp.iterdir()), [])
        self.assertEqual(outside.read_text(), 'keep')

    def test_clear_tmp_removes_read_only_directories(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        shared_tmp = pathlib.Path(tmp.name)
        (shared_tmp / 'dir' / 'sub').mkdir(parents=True)
        (shared_tmp / 'dir' / 'sub' / 'file').write_text('x')
        (shared_tmp / 'dir' / 'sub').chmod(0o500)
        (shared_tmp / 'dir').chmod(0o500)
        with (
            mock.patch.object(runner.task, 'SHARED_TMP', shared_tmp),
            mock.patch.object(
                privilege, 'effective', return_value=contextlib.nullcontext()
            ),
            mock.patch.object(runner, '_fence') as fence,
        ):
            runner._clear_tmp()
        self.assertEqual(list(shared_tmp.iterdir()), [])
        fence.assert_not_called()

    def test_clear_tmp_fences_when_a_file_stays(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        shared_tmp = pathlib.Path(tmp.name)
        (shared_tmp / 'file').write_text('x')
        with (
            mock.patch.object(runner.task, 'SHARED_TMP', shared_tmp),
            mock.patch.object(
                privilege, 'effective', return_value=contextlib.nullcontext()
            ),
            mock.patch.object(pathlib.Path, 'unlink'),
            mock.patch.object(runner, '_fence') as fence,
        ):
            runner._clear_tmp()
        fence.assert_called_once()

    async def test_end_chain_without_executor(self) -> None:
        subject = make_runner()
        with (
            mock.patch.object(privilege, 'kill_agent'),
            mock.patch.object(
                privilege, 'effective', return_value=contextlib.nullcontext()
            ),
            mock.patch.object(
                ipc, 'call', mock.AsyncMock(side_effect=FileNotFoundError)
            ),
            mock.patch.object(runner, '_clear_tmp'),
            self.assertLogs('imbi.harness.runner', 'WARNING'),
        ):
            await subject.end_chain(pathlib.Path('/nonexistent/chain'))


class CycleTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_runs_the_root_task_and_finishes(self) -> None:
        subject = make_runner()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        subject.credentials = pathlib.Path(tmp.name)
        subject.api = mock.AsyncMock(spec=api.Api)
        subject.api.register.return_value = {
            'runner_id': 'r',
            'runner_token': 'ihr_runner_token_0123456789',
            'executor_token': 'ihe_executor_token_0123456789',
            'lease_seconds': 30,
        }
        claim = {
            'chain_id': 'c',
            'agent_token': 'iat_agent_token_0123456789',
            'proxy_token': 'proxy_token_value_0123456789',
            'task': {'short_id': 'T-1'},
        }
        subject.api.claim.side_effect = [None, claim]
        subject.heartbeat = mock.AsyncMock()  # type: ignore[method-assign]
        subject.end_chain = mock.AsyncMock()  # type: ignore[method-assign]
        with (
            mock.patch.object(ipc, 'call', mock.AsyncMock()) as call,
            mock.patch.object(runner.task, 'TaskRun') as task_run,
            mock.patch.object(runner.task.Layout, 'make') as make,
        ):
            task_run.return_value.run = mock.AsyncMock()
            await subject.cycle()
        call.assert_awaited_once_with(
            {'op': 'hello', 'executor_token': 'ihe_executor_token_0123456789'}
        )
        make.assert_called_once_with()
        args = task_run.call_args.args
        self.assertEqual(args[1], claim)
        self.assertEqual(args[2].root, runner.WORK / 'c')
        task_run.return_value.run.assert_awaited_once_with()
        subject.end_chain.assert_awaited_once_with(runner.WORK / 'c')
        subject.api.finish.assert_awaited_once_with(
            'r', 'ihr_runner_token_0123456789'
        )
        for value in (
            'ihr_runner_token_0123456789',
            'ihe_executor_token_0123456789',
            'iat_agent_token_0123456789',
            'proxy_token_value_0123456789',
            'secret',
        ):
            self.assertEqual(subject.redactor.text(value), '[REDACTED]')
        self.assertEqual(
            (subject.credentials / 'runner.token').read_text(),
            'ihr_runner_token_0123456789',
        )


class EgressProxyTestCase(unittest.IsolatedAsyncioTestCase):
    """The proxy token of the claim (egress proxy plan 5.3)."""

    TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJjaGFpbiI6ImMifQ.c2lnbmF0dXJlLXZhbHVl'

    async def test_claim_sends_the_pod_uid_only_with_the_proxy(self) -> None:
        for proxy_url, pod in (
            ('http://imbi-egress-proxy:3128', '0f6c-uid'),
            (None, None),
        ):
            with self.subTest(proxy_url=proxy_url):
                subject = make_runner(
                    pod_uid='0f6c-uid', egress_proxy_url=proxy_url
                )
                subject.api = mock.AsyncMock(spec=api.Api)
                subject.api.chain_claim.return_value = None
                await subject._claim()
                subject.api.claim.assert_awaited_once_with(
                    '', '', runner.CLAIM_WAIT, pod
                )
                await subject.run_child('T-1')
                subject.api.chain_claim.assert_awaited_with('', '', pod)

    def test_proxy_env_with_the_token(self) -> None:
        subject = make_runner(
            egress_proxy_url='http://imbi-egress-proxy:3128',
            mcp_url='http://imbi-mcp.imbi:8001/mcp',
        )
        env = subject.egress_proxy({'proxy_token': self.TOKEN})
        url = f'http://chain:{self.TOKEN}@imbi-egress-proxy:3128'
        self.assertEqual(env['HTTPS_PROXY'], url)
        self.assertEqual(
            env['NO_PROXY'],
            'localhost,127.0.0.1,::1,imbi.test,imbi-mcp.imbi',
        )

    def test_cidr_destination_with_the_proxy(self) -> None:
        # An IP literal in a CIDR destination goes direct; a name of it
        # goes through the proxy, which allows the CIDR of the token.
        subject = make_runner(egress_proxy_url='http://imbi-egress-proxy:3128')
        env = subject.egress_proxy(
            {
                'proxy_token': self.TOKEN,
                'egress': [
                    {
                        'slug': 'db',
                        'cidrs': ['10.20.0.0/16', '10.30.1.0/24'],
                        'hostnames': [],
                        'ports': [{'port': 5432, 'protocol': 'TCP'}],
                    },
                    {
                        'slug': 'git',
                        'cidrs': [],
                        'hostnames': ['git.example.com'],
                        'ports': [{'port': 443, 'protocol': 'TCP'}],
                    },
                ],
            }
        )
        self.assertEqual(
            env['HTTPS_PROXY'],
            f'http://chain:{self.TOKEN}@imbi-egress-proxy:3128',
        )
        self.assertEqual(env['NO_PROXY'], env['no_proxy'])
        excluded = env['NO_PROXY'].split(',')
        self.assertEqual(excluded[-2:], ['10.20.0.0/16', '10.30.1.0/24'])
        self.assertNotIn('git.example.com', excluded)

    def test_no_proxy_settings_without_a_proxy(self) -> None:
        subject = make_runner()
        self.assertEqual(subject.egress_proxy({'proxy_token': 't'}), {})


class ChildRunTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_claims_until_the_child_runs(self) -> None:
        subject = make_runner()
        subject.layout = runner.task.Layout(pathlib.Path('/work/c'))
        subject.api = mock.AsyncMock(spec=api.Api)
        claims = [
            {
                'agent_token': 'iat_other_0123456789',
                'task': {'short_id': 'T-3'},
            },
            {
                'agent_token': 'iat_child_0123456789',
                'task': {'short_id': 'T-2'},
            },
        ]
        subject.api.chain_claim.side_effect = claims
        with mock.patch.object(runner.task, 'TaskRun') as task_run:
            task_run.return_value.run = mock.AsyncMock(
                side_effect=[{'short_id': 'T-3'}, {'short_id': 'T-2'}]
            )
            summary = await subject.run_child('T-2')
        self.assertEqual(summary, {'short_id': 'T-2'})
        self.assertEqual(set(subject.runs), {'T-2', 'T-3'})
        for call in task_run.call_args_list:
            self.assertFalse(call.kwargs['build'])
            self.assertEqual(call.kwargs['children'], subject.run_child)
        self.assertEqual(
            subject.redactor.text('iat_child_0123456789'), '[REDACTED]'
        )

    async def test_no_child_to_claim(self) -> None:
        subject = make_runner()
        subject.api = mock.AsyncMock(spec=api.Api)
        subject.api.chain_claim.return_value = None
        self.assertEqual(
            await subject.run_child('T-9'),
            {'short_id': 'T-9', 'status': 'not_claimed'},
        )

    async def test_chain_waits_for_children(self) -> None:
        subject = make_runner()
        order: list[str] = []

        async def root_run() -> dict[str, str]:
            async def child() -> dict[str, str]:
                await asyncio.sleep(0.01)
                order.append('child')
                return {}

            subject.runs['T-2'] = asyncio.create_task(child())
            order.append('root')
            return {}

        with mock.patch.object(runner.task, 'TaskRun') as task_run:
            task_run.return_value.run = root_run
            await subject.run_chain(
                {'agent_token': 'iat_x', 'task': {'short_id': 'T-1'}},
                runner.task.Layout(pathlib.Path('/work/c')),
            )
        self.assertEqual(order, ['root', 'child'])


class EndOfPodTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_pod_is_deleted_after_the_chain(self) -> None:
        subject = make_runner()

        async def cycle() -> None:
            subject.claimed = True

        subject.cycle = cycle  # type: ignore[method-assign]
        subject.remove_old_workspaces = mock.Mock()  # type: ignore[method-assign]
        with (
            mock.patch.object(pathlib.Path, 'exists', return_value=True),
            mock.patch.object(
                runner.kube, 'delete_own_pod', mock.AsyncMock()
            ) as delete,
        ):
            await subject.serve()
        delete.assert_awaited_once_with()

    async def test_exit_mode_keeps_the_pod(self) -> None:
        # A Job pod exits; the ScaledJob starts the next one.
        subject = make_runner(end_of_chain='exit')

        async def cycle() -> None:
            subject.claimed = True

        subject.cycle = cycle  # type: ignore[method-assign]
        subject.remove_old_workspaces = mock.Mock()  # type: ignore[method-assign]
        with (
            mock.patch.object(pathlib.Path, 'exists', return_value=True),
            mock.patch.object(
                runner.kube, 'delete_own_pod', mock.AsyncMock()
            ) as delete,
        ):
            await asyncio.wait_for(subject.serve(), 2)
        delete.assert_not_awaited()

    async def test_idle_runner_goes_offline_and_exits(self) -> None:
        subject = make_runner(end_of_chain='exit', idle_exit_seconds=60)
        subject.api = mock.AsyncMock()
        subject.api.register.return_value = {
            'runner_id': 'r-1',
            'runner_token': 'rt',
            'executor_token': 'et',
            'lease_seconds': 60,
        }
        subject.api.claim.return_value = None
        subject.heartbeat = mock.AsyncMock()  # type: ignore[method-assign]
        subject._write_credential = mock.Mock()  # type: ignore[method-assign]
        subject.remove_old_workspaces = mock.Mock()  # type: ignore[method-assign]
        with (
            mock.patch.object(pathlib.Path, 'exists', return_value=True),
            mock.patch.object(runner.ipc, 'call', mock.AsyncMock()),
            mock.patch.object(
                runner.time, 'monotonic', side_effect=itertools.count(0, 31)
            ),
            mock.patch.object(
                runner.kube, 'delete_own_pod', mock.AsyncMock()
            ) as delete,
        ):
            await asyncio.wait_for(subject.serve(), 2)
        subject.api.claim.assert_awaited()
        subject.api.finish.assert_awaited_once_with('r-1', 'rt')
        self.assertFalse(subject.claimed)
        delete.assert_not_awaited()

    async def test_failed_claim_keeps_the_registration(self) -> None:
        # A claim that fails in imbi-api is retried with the same runner.
        subject = make_runner()
        subject.api = mock.AsyncMock(spec=api.Api)
        for error in (api.Refused(500, '500'), httpx.ConnectError('down')):
            subject.api.claim.side_effect = error
            with (
                self.subTest(error=error),
                self.assertLogs('imbi.harness.runner', 'WARNING'),
                mock.patch.object(runner.asyncio, 'sleep') as sleep,
            ):
                self.assertIsNone(await subject._claim())
            sleep.assert_awaited_once_with(runner.RETRY_SECONDS)
        # An invalid runner credential ends the cycle: register again.
        subject.api.claim.side_effect = api.Refused(
            401, 'invalid_runner_credential'
        )
        with self.assertRaises(api.Refused):
            await subject._claim()

    def test_settings_from_the_environment(self) -> None:
        env = {'IMBI_API_URL': 'http://imbi.test'}
        with mock.patch.dict(runner.os.environ, env, clear=True):
            settings = runner.Settings.from_environment()
        self.assertEqual(settings.end_of_chain, 'delete_pod')
        self.assertIsNone(settings.idle_exit_seconds)
        self.assertFalse(settings.egress_enforced)
        env['IMBI_HARNESS_EGRESS_ENFORCED'] = 'true'
        with (
            mock.patch.dict(runner.os.environ, env, clear=True),
            self.assertRaisesRegex(SystemExit, 'IMBI_HARNESS_EGRESS_CANARY'),
        ):
            runner.Settings.from_environment()
        env['IMBI_HARNESS_EGRESS_CANARY'] = '172.20.5.5:5432'
        with mock.patch.dict(runner.os.environ, env, clear=True):
            settings = runner.Settings.from_environment()
        self.assertTrue(settings.egress_enforced)
        self.assertEqual(settings.egress_canary, ('172.20.5.5', 5432))
        env['IMBI_HARNESS_EGRESS_CANARY'] = '172.20.5.5'
        with (
            mock.patch.dict(runner.os.environ, env, clear=True),
            self.assertRaisesRegex(SystemExit, 'host:port'),
        ):
            runner.Settings.from_environment()
        del env['IMBI_HARNESS_EGRESS_CANARY']
        del env['IMBI_HARNESS_EGRESS_ENFORCED']
        env |= {
            'IMBI_HARNESS_END_OF_CHAIN': 'exit',
            'IMBI_HARNESS_IDLE_EXIT_SECONDS': '120',
        }
        with mock.patch.dict(runner.os.environ, env, clear=True):
            settings = runner.Settings.from_environment()
        self.assertEqual(settings.end_of_chain, 'exit')
        self.assertEqual(settings.idle_exit_seconds, 120)
        for bad in ('60s', '-5'):
            env['IMBI_HARNESS_IDLE_EXIT_SECONDS'] = bad
            with (
                mock.patch.dict(runner.os.environ, env, clear=True),
                self.assertRaisesRegex(
                    SystemExit, 'IMBI_HARNESS_IDLE_EXIT_SECONDS'
                ),
            ):
                runner.Settings.from_environment()
        env |= {
            'IMBI_HARNESS_END_OF_CHAIN': 'Exit',
            'IMBI_HARNESS_IDLE_EXIT_SECONDS': '',
        }
        with (
            mock.patch.dict(runner.os.environ, env, clear=True),
            self.assertRaisesRegex(SystemExit, 'IMBI_HARNESS_END_OF_CHAIN'),
        ):
            runner.Settings.from_environment()

    async def test_shutdown_steps(self) -> None:
        subject = make_runner()
        subject.api = mock.AsyncMock(spec=api.Api)
        subject.runner_id, subject.runner_token = 'r', 'rt'
        subject.layout = runner.task.Layout(pathlib.Path('/work/c'))
        running = asyncio.create_task(asyncio.sleep(3600))
        subject.runs['T-1'] = running
        task_run = mock.AsyncMock()
        subject.task_runs.append(task_run)
        subject.end_chain = mock.AsyncMock()  # type: ignore[method-assign]
        with (
            mock.patch.object(privilege, 'kill_agent') as kill,
            mock.patch.object(ipc, 'call', mock.AsyncMock()) as call,
        ):
            await subject.shutdown()
        await asyncio.sleep(0)
        self.assertTrue(running.cancelled())
        kill.assert_called_once_with()
        call.assert_awaited_once_with({'op': 'end_chain'})
        task_run.abandon.assert_awaited_once_with('runner_stopped')
        subject.end_chain.assert_awaited_once_with(pathlib.Path('/work/c'))
        subject.api.finish.assert_awaited_once_with('r', 'rt')

    async def test_shutdown_before_registration(self) -> None:
        subject = make_runner()
        subject.api = mock.AsyncMock(spec=api.Api)
        with (
            mock.patch.object(privilege, 'kill_agent'),
            mock.patch.object(
                ipc, 'call', mock.AsyncMock(side_effect=FileNotFoundError)
            ),
        ):
            await subject.shutdown()
        subject.api.finish.assert_not_called()


class ConcurrentChildrenTestCase(unittest.IsolatedAsyncioTestCase):
    async def run_two(self, order: list[str]) -> list[typing.Any]:
        subject = make_runner()
        subject.layout = runner.task.Layout(pathlib.Path('/work/c'))
        subject.api = mock.AsyncMock(spec=api.Api)
        claims = [
            {'agent_token': f'iat_{s}_0123456789', 'task': {'short_id': s}}
            for s in order
        ]

        async def chain_claim(*_: typing.Any) -> typing.Any:
            # Let the other parent run between the claim and its start.
            await asyncio.sleep(0)
            return claims.pop(0) if claims else None

        subject.api.chain_claim.side_effect = chain_claim

        def make_run(*args: typing.Any, **_: typing.Any) -> typing.Any:
            short_id = args[1]['task']['short_id']
            run = mock.Mock()
            run.run = mock.AsyncMock(return_value={'short_id': short_id})
            return run

        with mock.patch.object(runner.task, 'TaskRun', side_effect=make_run):
            return await asyncio.gather(
                subject.run_child('T-2'), subject.run_child('T-3')
            )

    async def test_two_parents_in_both_orders(self) -> None:
        for order in (['T-2', 'T-3'], ['T-3', 'T-2']):
            with self.subTest(order=order):
                self.assertEqual(
                    await self.run_two(order),
                    [{'short_id': 'T-2'}, {'short_id': 'T-3'}],
                )


class ApiTokenRenewalTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_open_tasks_get_their_new_tokens(self) -> None:
        subject = make_runner()
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        done.set_result(None)
        running = asyncio.create_task(asyncio.sleep(3600))
        self.addCleanup(running.cancel)
        subject.runs = {'T-1': running, 'T-2': done}  # type: ignore[dict-item]
        self.assertEqual(subject.open_tasks(), ['T-1'])
        first, second = mock.Mock(), mock.Mock()
        first.api.short_id, first.api_token = 'T-1', 'old-1'
        second.api.short_id, second.api_token = 'T-2', 'old-2'
        subject.task_runs = [first, second]
        subject.renew_api_tokens({'T-1': 'eyJnew.eyJtoken.signature01'})
        self.assertEqual(first.api_token, 'eyJnew.eyJtoken.signature01')
        self.assertEqual(second.api_token, 'old-2')
        self.assertEqual(
            subject.redactor.text('eyJnew.eyJtoken.signature01'), '[REDACTED]'
        )


class EgressTestCase(unittest.IsolatedAsyncioTestCase):
    """PRD 5.3 and 5.7."""

    claim: typing.ClassVar[dict[str, typing.Any]] = {
        'egress': [
            {
                'slug': 'db',
                'generation': 2,
                'cidrs': ['10.1.0.0/16'],
                'ports': [{'port': 5432, 'protocol': 'TCP'}],
            }
        ]
    }

    async def test_labels_the_pod_when_enforced(self) -> None:
        subject = make_runner(
            egress_enforced=True, egress_canary=('10.0.0.9', 5432)
        )
        with mock.patch.object(
            runner.kube, 'label_own_pod', mock.AsyncMock(return_value=True)
        ) as label:
            await subject.label_pod(self.claim)
        label.assert_awaited_once_with({'egress.imbi.aweber.com/db': 'g2'})
        self.assertEqual(subject.egress, self.claim['egress'])

    async def test_failed_label_is_logged(self) -> None:
        subject = make_runner(
            egress_enforced=True, egress_canary=('10.0.0.9', 5432)
        )
        with (
            mock.patch.object(
                runner.kube,
                'label_own_pod',
                mock.AsyncMock(return_value=False),
            ),
            self.assertLogs('imbi.harness.runner', 'ERROR'),
        ):
            await subject.label_pod(self.claim)

    async def test_off_gives_no_destinations(self) -> None:
        subject = make_runner()
        with mock.patch.object(
            runner.kube, 'label_own_pod', mock.AsyncMock()
        ) as label:
            await subject.label_pod(self.claim)
        label.assert_not_awaited()
        self.assertEqual(subject.egress, [])

    async def test_self_test_before_the_first_claim(self) -> None:
        subject = make_runner(
            egress_enforced=True, egress_canary=('10.0.0.9', 5432)
        )
        subject.cycle = mock.AsyncMock()  # type: ignore[method-assign]
        subject.remove_old_workspaces = mock.Mock()  # type: ignore[method-assign]
        with (
            mock.patch.object(
                runner.kube,
                'own_pod_labels',
                mock.AsyncMock(return_value={'app': 'imbi-harness'}),
            ),
            mock.patch.object(
                runner.egress,
                'self_test',
                mock.AsyncMock(side_effect=SystemExit('not enforced')),
            ) as self_test,
            self.assertRaises(SystemExit),
        ):
            await subject.serve()
        self_test.assert_awaited_once_with(('10.0.0.9', 5432))
        subject.cycle.assert_not_awaited()

    async def test_stale_labels_end_the_pod(self) -> None:
        """A restarted runner container in a pod that ran a chain
        claims nothing; the pod deletes itself."""
        subject = make_runner(
            egress_enforced=True, egress_canary=('10.0.0.9', 5432)
        )
        subject.cycle = mock.AsyncMock()  # type: ignore[method-assign]
        subject.remove_old_workspaces = mock.Mock()  # type: ignore[method-assign]
        with (
            mock.patch.object(
                runner.kube,
                'own_pod_labels',
                mock.AsyncMock(
                    return_value={'egress.imbi.aweber.com/db': 'g2'}
                ),
            ),
            mock.patch.object(
                runner.kube, 'delete_own_pod', mock.AsyncMock()
            ) as delete,
            mock.patch.object(runner.egress, 'self_test', mock.AsyncMock()),
            self.assertLogs('imbi.harness.runner', 'ERROR'),
        ):
            await subject.serve()
        delete.assert_awaited_once_with()
        subject.cycle.assert_not_awaited()

    async def test_unreadable_labels_fail_closed(self) -> None:
        subject = make_runner(
            egress_enforced=True, egress_canary=('10.0.0.9', 5432)
        )
        subject.cycle = mock.AsyncMock()  # type: ignore[method-assign]
        subject.remove_old_workspaces = mock.Mock()  # type: ignore[method-assign]
        with (
            mock.patch.object(
                runner.kube,
                'own_pod_labels',
                mock.AsyncMock(return_value=None),
            ),
            self.assertRaises(SystemExit),
        ):
            await subject.serve()
        subject.cycle.assert_not_awaited()

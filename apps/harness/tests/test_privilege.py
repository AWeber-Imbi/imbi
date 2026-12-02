"""The spawn window of :mod:`imbi.harness.privilege`.

The real id changes need uid 0 and Linux; ``isolation/`` runs them in a
pod. Here the ``os`` calls are recorded.
"""

import subprocess
import typing
import unittest
from unittest import mock

from imbi.harness import privilege


class SpawnAsRootTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[tuple[str, tuple[int, ...]]] = []

        def record(name: str) -> typing.Callable[..., None]:
            def call(*ids: int) -> None:
                self.calls.append((name, ids))

            return call

        patcher = mock.patch.object(privilege.sys, 'platform', 'linux')
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (
            ('getresuid', (10001, 10001, 0)),
            ('getresgid', (10001, 10001, 0)),
        ):
            patcher = mock.patch.object(
                privilege.os, name, return_value=value, create=True
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ('setresuid', 'setresgid'):
            patcher = mock.patch.object(
                privilege.os, name, record(name), create=True
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def expected(self, inside: list[str]) -> list[tuple[str, tuple[int, ...]]]:
        return [
            ('setresuid', (0, 0, 0)),
            ('setresgid', (0, 0, 0)),
            *[('inside', ()) for _ in inside],
            ('setresgid', (10001, 10001, 0)),
            ('setresuid', (10001, 10001, 0)),
        ]

    def test_real_root_for_the_spawn_then_restore(self) -> None:
        with privilege.spawn_as_root():
            self.calls.append(('inside', ()))
        self.assertEqual(self.calls, self.expected(['spawn']))

    def test_restore_when_the_spawn_fails(self) -> None:
        with (
            self.assertRaises(OSError),
            privilege.spawn_as_root(),
        ):
            self.calls.append(('inside', ()))
            raise OSError('exec failed')
        self.assertEqual(self.calls, self.expected(['spawn']))


class AgentShimTestCase(unittest.TestCase):
    def test_the_shim_refuses_a_directory_outside_work(self) -> None:
        # The shim itself, as the current user: /tmp is not in /work.
        done = subprocess.run(
            ['/bin/sh', '-c', privilege.AGENT_SHIM, 'x', '/tmp', 'true'],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 126)
        self.assertIn('not in /work', done.stderr)

    def test_popen_agent_starts_the_shim_as_agent(self) -> None:
        with (
            mock.patch.object(privilege, 'effective') as effective,
            mock.patch.object(privilege, 'uid', return_value=10003),
            mock.patch.object(privilege, 'gid', return_value=10003),
            mock.patch.object(privilege.subprocess, 'Popen') as popen,
        ):
            privilege.popen_agent('/work/c', ['git', 'status'], 'n', env={})
        effective.assert_called_once_with()
        args, kwargs = popen.call_args
        self.assertEqual(
            args[0],
            [
                '/bin/sh',
                '-c',
                privilege.AGENT_SHIM,
                'n',
                '/work/c',
                'git',
                'status',
            ],
        )
        self.assertEqual(
            (kwargs['user'], kwargs['group'], kwargs['extra_groups']),
            (10003, 10003, []),
        )
        self.assertNotIn('cwd', kwargs)

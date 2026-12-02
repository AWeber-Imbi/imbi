"""Tests for the workspace archive, resume, and the followup re-run."""

import io
import json
import os
import pathlib
import shlex
import tarfile
import tempfile
import typing
import unittest
from unittest import mock

from imbi.swarm import models, workflow_engine, workspace
from libraries.swarm.tests import test_entrypoints as te


def _archive(path: pathlib.Path, *members: tarfile.TarInfo) -> None:
    with tarfile.open(path, 'w:gz') as tar:
        for member in members:
            data = b'x' * member.size if member.isfile() else None
            tar.addfile(member, io.BytesIO(data) if data else None)


def _member(
    name: str, kind: bytes = tarfile.REGTYPE, link: str = ''
) -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    member.type = kind
    member.linkname = link
    if kind == tarfile.REGTYPE:
        member.size = 3
    return member


class WorkspaceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.archive = self.tmp / 'workspace.tar.gz'
        self.dest = self.tmp / 'dest'
        self.dest.mkdir()

    def test_round_trip_keeps_links_and_skips_the_workflow_link(
        self,
    ) -> None:
        source = self.tmp / 'source'
        (source / 'repository').mkdir(parents=True)
        (source / 'repository' / 'a').write_text('a')
        (source / 'repository' / 'link').symlink_to('a')
        (source / 'workflow').symlink_to(self.tmp)
        workspace.create(source, self.archive)
        workspace.extract(self.archive, self.dest)
        link = self.dest / 'repository' / 'link'
        self.assertEqual(link.readlink(), pathlib.Path('a'))
        self.assertEqual(link.read_text(), 'a')
        self.assertFalse((self.dest / 'workflow').is_symlink())
        self.assertFalse((self.dest / 'workflow').exists())

    def test_create_stops_at_the_size_limit(self) -> None:
        source = self.tmp / 'source'
        source.mkdir()
        (source / 'big').write_bytes(os.urandom(64 * 1024))
        with (
            mock.patch.object(workspace, 'MAX_ARCHIVE_BYTES', 1024),
            self.assertRaises(workspace.UnsafeArchiveError),
        ):
            workspace.create(source, self.archive)
        self.assertFalse(self.archive.exists())

    def test_create_stops_at_the_extract_limits(self) -> None:
        source = self.tmp / 'source'
        source.mkdir()
        (source / 'a').write_bytes(b'abc')
        (source / 'b').write_bytes(b'abc')
        for name, value in (('MAX_EXTRACTED_BYTES', 5), ('MAX_MEMBERS', 1)):
            with (
                self.subTest(name),
                mock.patch.object(workspace, name, value),
                self.assertRaises(workspace.UnsafeArchiveError),
            ):
                workspace.create(source, self.archive)
            self.assertFalse(self.archive.exists())

    def test_create_refuses_links_that_extract_refuses(self) -> None:
        for name, target in (
            ('out', '../outside'),
            ('abs', '/etc/passwd'),
            ('into', 'workflow/definition.toml'),
        ):
            with self.subTest(name):
                source = self.tmp / name
                source.mkdir()
                (source / 'workflow').symlink_to(self.tmp)
                (source / 'link').symlink_to(target)
                with self.assertRaises(workspace.UnsafeArchiveError):
                    workspace.create(source, self.archive)
                self.assertFalse(self.archive.exists())

    def test_create_refuses_a_link_that_extract_changes(self) -> None:
        source = self.tmp / 'source'
        (source / 'a' / 'b').mkdir(parents=True)
        (source / 'a' / 'note').write_text('a')
        (source / 'note').write_text('root')
        (source / 'alias').symlink_to('a/b')
        (source / 'selected').symlink_to('alias/../note')
        with self.assertRaisesRegex(
            workspace.UnsafeArchiveError, '^selected: a link'
        ):
            workspace.create(source, self.archive)
        self.assertFalse(self.archive.exists())
        # A trailing "/" or "/." is removed by the filter, so "note/"
        # would then resolve to the file "note".
        for target in ('note/', 'note/.'):
            (source / 'selected').unlink()
            (source / 'selected').symlink_to(target)
            with self.assertRaisesRegex(
                workspace.UnsafeArchiveError, '^selected: a link'
            ):
                workspace.create(source, self.archive)
            self.assertFalse(self.archive.exists())
        # A link with no ".." after a name, or a leading "..", is kept.
        (source / 'selected').unlink()
        (source / 'selected').symlink_to('a/note')
        (source / 'a' / 'up').symlink_to('../note')
        workspace.create(source, self.archive)
        workspace.extract(self.archive, self.dest)
        self.assertEqual((self.dest / 'selected').read_text(), 'a')
        self.assertEqual((self.dest / 'a' / 'up').read_text(), 'root')

    def test_create_refuses_a_fifo(self) -> None:
        source = self.tmp / 'source'
        source.mkdir()
        os.mkfifo(source / 'fifo')
        with self.assertRaises(workspace.UnsafeArchiveError):
            workspace.create(source, self.archive)
        self.assertFalse(self.archive.exists())

    def test_variables_round_trip_and_extract_accepts_them(self) -> None:
        source = self.tmp / 'source'
        source.mkdir()
        # An action left a link at the reserved path: the write does not
        # follow it.
        (source / '.imbi-swarm').symlink_to(self.tmp)
        workspace.write_variables(source, {'release': '1.2'})
        self.assertFalse((source / '.imbi-swarm').is_symlink())
        workspace.create(source, self.archive)
        workspace.extract(self.archive, self.dest)
        self.assertEqual(
            workspace.read_variables(self.dest), {'release': '1.2'}
        )
        self.assertFalse((self.dest / '.imbi-swarm').exists())
        self.assertEqual(workspace.read_variables(self.dest), {})

    def test_extract_refuses(self) -> None:
        for member in (
            _member('repository/out', tarfile.SYMTYPE, '../../outside'),
            _member('repository/abs', tarfile.SYMTYPE, '/etc/passwd'),
            _member('repository/hard', tarfile.LNKTYPE, '../outside'),
            _member('dev', tarfile.CHRTYPE),
            _member('fifo', tarfile.FIFOTYPE),
            _member('../escape'),
            _member('workflow/definition.toml'),
            _member('/workflow'),
            _member('./workflow/x'),
        ):
            with self.subTest(member.name):
                _archive(self.archive, member)
                with self.assertRaises(workspace.UnsafeArchiveError):
                    workspace.extract(self.archive, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertFalse((self.tmp / 'escape').exists())

    def test_extract_refuses_links_into_workflow(self) -> None:
        for refused, members in (
            ('x', [_member('x', tarfile.SYMTYPE, 'workflow/foo')]),
            ('a/b', [_member('a/b', tarfile.SYMTYPE, '../workflow')]),
            ('h', [_member('h', tarfile.LNKTYPE, 'workflow/x')]),
            (
                'y',
                [
                    _member('x', tarfile.SYMTYPE, 'y'),
                    _member('y', tarfile.SYMTYPE, 'workflow'),
                ],
            ),
        ):
            with self.subTest(refused):
                _archive(self.archive, *members)
                with self.assertRaisesRegex(
                    workspace.UnsafeArchiveError, f'^{refused}: a link'
                ):
                    workspace.extract(self.archive, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_extract_refuses_link_chains(self) -> None:
        sym = tarfile.SYMTYPE
        for case, members in (
            (
                'into workflow',
                [_member('d', sym, '.'), _member('e', sym, 'd/workflow')],
            ),
            (
                'into workflow, reverse order',
                [_member('e', sym, 'd/workflow'), _member('d', sym, '.')],
            ),
            (
                'three links out of the directory',
                [
                    _member('a', sym, 'b'),
                    _member('b', sym, 'c'),
                    _member('c', sym, 'd/workflow'),
                    _member('d', sym, '.'),
                ],
            ),
        ):
            with self.subTest(case):
                _archive(self.archive, *members)
                with self.assertRaises(workspace.UnsafeArchiveError):
                    workspace.extract(self.archive, self.dest)
                self.assertEqual(list(self.dest.iterdir()), [])

    def test_extract_keeps_dot_dot_through_a_link_in_the_directory(
        self,
    ) -> None:
        """The data filter normalizes a link target, so ``..`` through a
        directory link does not go out of the directory."""
        _archive(
            self.archive,
            _member('sub', tarfile.DIRTYPE),
            _member('sub/s', tarfile.SYMTYPE, '..'),
            _member('t', tarfile.SYMTYPE, 'sub/s/../..'),
        )
        workspace.extract(self.archive, self.dest)
        root = self.dest.resolve()
        for link in (self.dest / 'sub' / 's', self.dest / 't'):
            self.assertTrue(link.resolve().is_relative_to(root))
        self.assertFalse((self.dest / 'workflow').is_symlink())
        self.assertFalse((self.dest / 'workflow').exists())

    def test_extract_limits(self) -> None:
        _archive(self.archive, _member('a'), _member('b'))
        for name, value in (
            ('MAX_EXTRACTED_BYTES', 5),
            ('MAX_MEMBERS', 1),
            ('MAX_ARCHIVE_BYTES', 10),
        ):
            with (
                self.subTest(name),
                mock.patch.object(workspace, name, value),
                self.assertRaises(workspace.UnsafeArchiveError),
            ):
                workspace.extract(self.archive, self.dest)


class ResumeTestCase(te.RunProjectBase):
    def _flaky(self) -> dict[str, str | bool]:
        """Fails until the marker exists: a person fixes it."""
        marker = shlex.quote(str(self.tmp / 'fixed'))
        return {
            'name': 'flaky',
            'type': 'shell',
            'command': f'test -f {marker}',
            'committable': False,
        }

    async def test_resume_at_the_failed_action(self) -> None:
        workflow = self._workflow(te.WRITE, self._flaky())
        archive = self.tmp / 'kept.tar.gz'
        failed = await self._run(
            workflow, dry_run=False, keep_workspace=archive
        )
        self.assertEqual(failed.state, models.ProjectRunState.failed)
        self.assertEqual(
            failed.resume,
            models.ResumePoint(
                stage='primary',
                action_index=1,
                action_name='flaky',
                starting_commit=failed.resume.starting_commit
                if failed.resume
                else None,
                has_repository_changes=True,
            ),
        )
        self.assertTrue(archive.is_file())

        (self.tmp / 'fixed').touch()
        self.events.clear()
        result = await self._run(
            workflow, dry_run=False, resume=failed.resume, archive=archive
        )
        self.assertEqual(result.state, models.ProjectRunState.succeeded)
        self.assertEqual(result.outcome, models.ProjectRunOutcome.pushed)
        # The first action ran in the failed run only; its commit is in
        # the archive.
        self.assertEqual(self._results(), [('flaky', 'executed')])
        self.assertEqual(len(self.broker.pushes), 1)

    async def test_followup_resume_starts_at_the_failed_action(self) -> None:
        log = self.tmp / 'writes.log'
        workflow = self._workflow(
            {
                'name': 'write',
                'type': 'shell',
                'stage': 'followup',
                'command': f'sh -c "echo w >> {shlex.quote(str(log))}"',
                'committable': False,
            },
            {**self._flaky(), 'stage': 'followup'},
        )
        archive = self.tmp / 'kept.tar.gz'
        failed = await self._run(
            workflow, dry_run=False, keep_workspace=archive
        )
        assert failed.resume is not None
        self.assertEqual(
            (failed.resume.stage, failed.resume.action_index), ('followup', 1)
        )

        (self.tmp / 'fixed').touch()
        self.events.clear()
        result = await self._run(
            workflow, dry_run=False, resume=failed.resume, archive=archive
        )
        self.assertEqual(
            result.state, models.ProjectRunState.succeeded, result
        )
        # The earlier action does not write again.
        self.assertEqual(log.read_text(), 'w\n')
        self.assertEqual(self._results(), [('flaky', 'executed')])

    async def test_no_archive_no_resume_point(self) -> None:
        result = await self._run(self._workflow(self._flaky()), dry_run=False)
        self.assertEqual(result.state, models.ProjectRunState.failed)
        self.assertIsNone(result.resume)

    async def test_primary_resume_needs_an_archive(self) -> None:
        result = await self._run(
            self._workflow(self._flaky()),
            dry_run=False,
            resume=models.ResumePoint(stage='primary'),
        )
        self.assertEqual(result.state, models.ProjectRunState.failed)
        self.assertIn('no archive', result.error or '')

    async def test_followup_rerun(self) -> None:
        origin = pathlib.Path(self.clone_url.removeprefix('file://'))
        te._git(origin, 'branch', 'imbi-automations/definition')
        workflow = self._workflow(
            te.WRITE,
            {
                'name': 'followup',
                'type': 'shell',
                'stage': 'followup',
                'command': 'sh -c "test -f F.md || echo f > F.md"',
            },
        )
        pr = mock.Mock(
            html_url='https://github.com/o/r/pull/7',
            number=7,
            head={'ref': 'imbi-automations/definition'},
        )
        with mock.patch(
            'imbi.swarm.clients.GitHub.get_pull_request', return_value=pr
        ) as get:
            result = await self._run(
                workflow,
                dry_run=False,
                resume=models.ResumePoint(
                    stage='followup', pull_request_number=7
                ),
            )
        self.assertEqual(
            result.state, models.ProjectRunState.succeeded, result
        )
        self.assertEqual(result.outcome, models.ProjectRunOutcome.pull_request)
        self.assertEqual(result.pull_request_url, pr.html_url)
        self.assertEqual(result.pull_request_number, 7)
        self.assertEqual(get.call_args.args[2], 7)
        # The primary action did not run; the followup commit is pushed
        # to the pull request branch.
        self.assertEqual(
            self._results(),
            [('followup', 'executed'), ('followup', 'executed')],
        )
        self.assertEqual(
            [branch for _, branch, _ in self.broker.pushes],
            ['imbi-automations/definition'],
        )

    async def test_resume_restores_the_variables_from_the_archive(
        self,
    ) -> None:
        workflow = self._workflow(
            self._flaky(),
            {
                'name': 'release',
                'type': 'shell',
                'command': 'test {{ release }} = 1.2',
                'committable': False,
            },
        )
        setup = workflow_engine.WorkflowEngine._setup_workflow_run

        def seeded(
            engine: workflow_engine.WorkflowEngine, *args: typing.Any
        ) -> models.WorkflowContext:
            context = setup(engine, *args)
            context.variables.update(
                {
                    'release': '1.2',
                    '_commit_context': {'x': 1},
                    'exception': 'boom',
                    'failed_action': 'flaky',
                }
            )
            return context

        archive = self.tmp / 'kept.tar.gz'
        with mock.patch.object(
            workflow_engine.WorkflowEngine, '_setup_workflow_run', seeded
        ):
            failed = await self._run(
                workflow, dry_run=False, keep_workspace=archive
            )
        assert failed.resume is not None
        self.assertNotIn('variables', failed.resume.model_dump())
        with tarfile.open(archive, 'r:gz') as tar:
            member = tar.extractfile('.imbi-swarm/variables.json')
            assert member is not None
            self.assertEqual(json.load(member), {'release': '1.2'})

        (self.tmp / 'fixed').touch()
        result = await self._run(
            workflow, dry_run=False, resume=failed.resume, archive=archive
        )
        self.assertEqual(
            result.state, models.ProjectRunState.succeeded, result
        )

    async def test_failed_pending_push_on_resume_keeps_the_point(
        self,
    ) -> None:
        workflow = self._workflow(
            {
                'name': 'followup',
                'type': 'shell',
                'stage': 'followup',
                'command': 'sh -c "test -f F.md || echo f > F.md"',
            },
        )
        archive = self.tmp / 'kept.tar.gz'
        again = self.tmp / 'again.tar.gz'
        with mock.patch.object(
            self.broker, 'push', side_effect=RuntimeError('no push')
        ):
            failed = await self._run(
                workflow, dry_run=False, keep_workspace=archive
            )
            assert failed.resume is not None
            result = await self._run(
                workflow,
                dry_run=False,
                resume=failed.resume,
                archive=archive,
                keep_workspace=again,
            )
        self.assertEqual(result.state, models.ProjectRunState.failed)
        self.assertEqual(result.resume, failed.resume)
        self.assertTrue(again.is_file())

    async def test_resume_pushes_a_pending_followup_commit(self) -> None:
        workflow = self._workflow(
            {
                'name': 'followup',
                'type': 'shell',
                'stage': 'followup',
                'command': 'sh -c "test -f F.md || echo f > F.md"',
            },
        )
        archive = self.tmp / 'kept.tar.gz'
        with mock.patch.object(
            self.broker, 'push', side_effect=RuntimeError('no push')
        ):
            failed = await self._run(
                workflow, dry_run=False, keep_workspace=archive
            )
        self.assertEqual(failed.state, models.ProjectRunState.failed)
        assert failed.resume is not None
        self.assertTrue(failed.resume.push_pending)
        # The action committed, so the resume starts after it.
        self.assertEqual(failed.resume.action_index, 1)
        self.assertTrue(failed.resume.cycle_committed)
        self.assertEqual(self.broker.pushes, [])

        self.events.clear()
        result = await self._run(
            workflow, dry_run=False, resume=failed.resume, archive=archive
        )
        # The action runs again only in the next cycle.
        self.assertEqual(self._results(), [('followup', 'executed')])
        self.assertEqual(
            result.state, models.ProjectRunState.succeeded, result
        )
        self.assertEqual(result.outcome, models.ProjectRunOutcome.pushed)
        # The action finds F.md and makes no commit; the kept commit is
        # pushed.
        self.assertEqual(len(self.broker.pushes), 1)
        self.assertEqual(result.pushed_commit, self.broker.pushes[0][2])

    async def test_failed_commit_report_keeps_the_pending_push(
        self,
    ) -> None:
        workflow = self._workflow(
            {
                'name': 'followup',
                'type': 'shell',
                'stage': 'followup',
                'command': 'sh -c "test -f F.md || echo f > F.md"',
            },
        )
        archive = self.tmp / 'kept.tar.gz'
        with mock.patch.object(
            workflow_engine.WorkflowEngine,
            '_report_commit',
            side_effect=RuntimeError('no report'),
        ):
            failed = await self._run(
                workflow, dry_run=False, keep_workspace=archive
            )
        assert failed.resume is not None
        self.assertTrue(failed.resume.push_pending)
        self.assertEqual(failed.resume.action_index, 1)
        self.assertTrue(failed.resume.cycle_committed)

    async def test_resume_runs_the_next_cycle_after_a_commit(self) -> None:
        workflow = self._workflow(
            {
                'name': 'followup',
                'type': 'shell',
                'stage': 'followup',
                'command': 'sh -c "test -f F.md || echo f > F.md"',
            },
            {**self._flaky(), 'stage': 'followup'},
        )
        archive = self.tmp / 'kept.tar.gz'
        failed = await self._run(
            workflow, dry_run=False, keep_workspace=archive
        )
        assert failed.resume is not None
        self.assertEqual(failed.resume.action_index, 1)
        self.assertFalse(failed.resume.push_pending)
        self.assertTrue(failed.resume.cycle_committed)

        (self.tmp / 'fixed').touch()
        self.events.clear()
        result = await self._run(
            workflow, dry_run=False, resume=failed.resume, archive=archive
        )
        self.assertEqual(
            result.state, models.ProjectRunState.succeeded, result
        )
        # The commit of the failed cycle starts one more cycle.
        self.assertEqual(
            self._results(),
            [
                ('flaky', 'executed'),
                ('followup', 'executed'),
                ('flaky', 'executed'),
            ],
        )

    async def test_failed_pull_request_lookup_keeps_the_point(self) -> None:
        workflow = self._workflow({**self._flaky(), 'stage': 'followup'})
        archive = self.tmp / 'kept.tar.gz'
        failed = await self._run(
            workflow, dry_run=False, keep_workspace=archive
        )
        assert failed.resume is not None
        point = failed.resume.model_copy(update={'pull_request_number': 7})
        again = self.tmp / 'again.tar.gz'
        with mock.patch(
            'imbi.swarm.clients.GitHub.get_pull_request',
            side_effect=RuntimeError('timeout'),
        ):
            result = await self._run(
                workflow,
                dry_run=False,
                resume=point,
                archive=archive,
                keep_workspace=again,
            )
        self.assertEqual(result.state, models.ProjectRunState.failed)
        self.assertEqual(result.resume, point)
        self.assertTrue(again.is_file())

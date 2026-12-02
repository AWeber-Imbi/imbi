"""Tests for the workspace archive, resume, and the followup re-run."""

import io
import pathlib
import shlex
import tarfile
import tempfile
import unittest
from unittest import mock

from imbi.swarm import models, workspace
from libraries.swarm.tests import test_entrypoints as te


def _archive(path: pathlib.Path, *members: tarfile.TarInfo) -> None:
    with tarfile.open(path, 'w:gz') as tar:
        for member in members:
            data = b'x' * member.size if member.isfile() else None
            tar.addfile(member, io.BytesIO(data) if data else None)


def _member(name: str, kind: bytes = tarfile.REGTYPE) -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    member.type = kind
    if kind == tarfile.REGTYPE:
        member.size = 3
    if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
        member.linkname = 'repository/a'
    return member


class WorkspaceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.archive = self.tmp / 'workspace.tar.gz'
        self.dest = self.tmp / 'dest'
        self.dest.mkdir()

    def test_round_trip_skips_the_workflow_link(self) -> None:
        source = self.tmp / 'source'
        (source / 'repository').mkdir(parents=True)
        (source / 'repository' / 'a').write_text('a')
        (source / 'workflow').symlink_to(self.tmp)
        workspace.create(source, self.archive)
        workspace.extract(self.archive, self.dest)
        self.assertEqual((self.dest / 'repository' / 'a').read_text(), 'a')
        self.assertFalse((self.dest / 'workflow').exists())

    def test_create_refuses_a_link(self) -> None:
        source = self.tmp / 'source'
        (source / 'repository').mkdir(parents=True)
        (source / 'repository' / 'link').symlink_to('a')
        with self.assertRaises(workspace.UnsafeArchiveError):
            workspace.create(source, self.archive)
        self.assertFalse(self.archive.exists())

    def test_extract_refuses(self) -> None:
        for member in (
            _member('repository/link', tarfile.SYMTYPE),
            _member('repository/hard', tarfile.LNKTYPE),
            _member('dev', tarfile.CHRTYPE),
            _member('fifo', tarfile.FIFOTYPE),
            _member('../escape'),
            _member('/absolute'),
            _member('workflow/definition.toml'),
        ):
            with self.subTest(member.name):
                _archive(self.archive, member)
                with self.assertRaises(workspace.UnsafeArchiveError):
                    workspace.extract(self.archive, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertFalse((self.tmp / 'escape').exists())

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

"""Tests for the entry points: run_project with a real git repository,
dry run, push to the default branch, cancel, conflict, and select."""

import asyncio
import http
import os
import pathlib
import shlex
import subprocess
import tempfile
import typing
from unittest import mock

import httpx

from imbi.swarm import broker, entrypoints, errors, models
from libraries.swarm.tests import base, factories
from libraries.swarm.tests import test_workflow_engine_execution as tee

GIT_ENV = {
    'GIT_AUTHOR_NAME': 'Test',
    'GIT_AUTHOR_EMAIL': 'test@example.com',
    'GIT_COMMITTER_NAME': 'Test',
    'GIT_COMMITTER_EMAIL': 'test@example.com',
    # Do not read the user and system configuration (commit signing,
    # the default object format, the default branch).
    'GIT_CONFIG_GLOBAL': os.devnull,
    'GIT_CONFIG_NOSYSTEM': '1',
}


def _git(cwd: pathlib.Path, *args: str) -> str:
    return subprocess.run(
        ['git', *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _would_write(request: httpx.Request) -> httpx.Response:
    """A broker in a dry run: it does no write."""
    if request.method in broker.READ_METHODS:
        return httpx.Response(http.HTTPStatus.NOT_FOUND)
    return httpx.Response(
        http.HTTPStatus.ACCEPTED, headers={broker.WOULD_WRITE_HEADER: 'true'}
    )


class RunProjectBase(base.AsyncTestCase):
    """The fixture for a run: a local origin and a stub broker."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(os.environ, GIT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The origin is a local file:// repository, which the production
        # clone command refuses.
        patcher = mock.patch('imbi.swarm.git._CLONE_COMMAND', ('git', 'clone'))
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        origin = self.tmp / 'origin'
        origin.mkdir()
        _git(origin, 'init', '-q', '--object-format=sha1', '-b', 'develop')
        (origin / 'README.md').write_text('hello\n')
        _git(origin, 'add', '.')
        _git(origin, 'commit', '-q', '-m', 'initial')
        self.clone_url = origin.as_uri()
        (self.tmp / 'workspace').mkdir()
        self.broker = base.StubBroker(httpx.MockTransport(_would_write))
        self.events: list[models.ProjectEvent] = []
        self.project = factories.make_project(id='proj_1')
        for target, value in (
            ('imbi.swarm.clients.Imbi.get_project', self.project),
            (
                'imbi.swarm.clients.GitHub.get_repository',
                tee.create_mock_github_repository(default_branch='develop'),
            ),
            ('imbi.swarm.entrypoints._registry', None),
        ):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _configuration(self, dry_run: bool) -> models.Configuration:
        return base.configuration(
            broker=self.broker,
            dry_run=dry_run,
            workspace_dir=self.tmp / 'workspace',
            claude=models.ClaudeAgentConfiguration(enabled=False),
        )

    def _workflow(self, *actions: dict[str, typing.Any]) -> models.Workflow:
        return models.Workflow(
            path=self.tmp / 'definition',
            configuration=models.WorkflowConfiguration.model_validate(
                {
                    'name': 'test',
                    'github': {'create_pull_request': False},
                    'actions': list(actions),
                }
            ),
        )

    async def _reporter(self, event: models.ProjectEvent) -> None:
        self.events.append(event)

    def _results(self) -> list[tuple[str | None, str]]:
        return [
            (event.action, event.data['result'])
            for event in self.events
            if event.kind == models.ProjectEventKind.action_finished
        ]

    async def _run(
        self, workflow: models.Workflow, dry_run: bool, **kwargs: typing.Any
    ) -> models.ProjectRunResult:
        kwargs.setdefault('reporter', self._reporter)
        return await entrypoints.run_project(
            workflow,
            self._configuration(dry_run),
            'proj_1',
            clone_url=self.clone_url,
            **kwargs,
        )


class RunProjectTestCase(RunProjectBase):
    async def test_dry_run(self) -> None:
        workflow = self._workflow(
            {
                'name': 'write',
                'type': 'shell',
                'command': 'sh -c "echo changed > CHANGED.md"',
            },
            {
                'name': 'create',
                'type': 'imbi',
                'command': 'request',
                'method': 'POST',
                'path': '/things',
                'allow_writes': True,
                'variable_name': 'created',
                'committable': False,
            },
            {
                'name': 'use',
                'type': 'shell',
                'command': 'echo {{ created }}',
                'committable': False,
            },
            {
                'name': 'followup',
                'type': 'shell',
                'stage': 'followup',
                'command': 'true',
            },
        )
        result = await self._run(workflow, dry_run=True)
        self.assertEqual(result.state, models.ProjectRunState.succeeded)
        self.assertEqual(result.outcome, models.ProjectRunOutcome.dry_run)
        self.assertIn('CHANGED.md', result.patch or '')
        self.assertIn('+changed', result.patch or '')
        self.assertIn('1 file changed', result.diff_stat or '')
        self.assertEqual(
            self._results(),
            [
                ('write', 'executed'),
                ('create', 'would_write'),
                ('use', 'skipped_in_dry_run'),
                ('followup', 'skipped_in_dry_run'),
            ],
        )
        self.assertEqual(self.broker.pushes, [])

    async def test_push_to_default_branch(self) -> None:
        workflow = self._workflow(
            {
                'name': 'write',
                'type': 'shell',
                'command': 'sh -c "echo changed > CHANGED.md"',
            }
        )
        result = await self._run(workflow, dry_run=False)
        self.assertEqual(result.state, models.ProjectRunState.succeeded)
        self.assertEqual(result.outcome, models.ProjectRunOutcome.pushed)
        self.assertEqual(len(self.broker.pushes), 1)
        repository, branch, commit = self.broker.pushes[0]
        self.assertEqual(branch, 'develop')
        self.assertEqual(commit, result.pushed_commit)
        # The broker pushes from the repository in the workspace while the
        # run is active; the run removes it when it ends.
        self.assertEqual(repository.parent.parent, self.tmp / 'workspace')
        self.assertRegex(commit, '^[0-9a-f]{40}$')
        kinds = [event.kind for event in self.events]
        self.assertIn(models.ProjectEventKind.commit, kinds)
        self.assertIn(models.ProjectEventKind.external_write, kinds)

    async def test_no_change(self) -> None:
        workflow = self._workflow(
            {'name': 'noop', 'type': 'shell', 'command': 'true'}
        )
        result = await self._run(workflow, dry_run=False)
        self.assertEqual(result.outcome, models.ProjectRunOutcome.no_change)
        self.assertEqual(self.broker.pushes, [])

    async def test_cancelled_before_push(self) -> None:
        workflow = self._workflow(
            {
                'name': 'write',
                'type': 'shell',
                'command': 'sh -c "echo changed > CHANGED.md"',
            }
        )
        calls: list[int] = []

        async def cancel_check() -> bool:
            calls.append(1)
            # action, commit, then push
            return len(calls) >= 3

        result = await self._run(
            workflow, dry_run=False, cancel_check=cancel_check
        )
        self.assertEqual(result.state, models.ProjectRunState.cancelled)
        self.assertEqual(result.error, 'cancelled before push')
        self.assertEqual(self.broker.pushes, [])

    async def test_conflict(self) -> None:
        workflow = self._workflow(
            {
                'name': 'write',
                'type': 'shell',
                'command': 'sh -c "echo changed > CHANGED.md"',
            }
        )
        with mock.patch.object(
            self.broker,
            'push',
            side_effect=errors.BranchConflict('protected'),
        ):
            result = await self._run(workflow, dry_run=False)
        self.assertEqual(result.state, models.ProjectRunState.conflict)
        self.assertEqual(result.error, 'protected')

    async def test_failed(self) -> None:
        workflow = self._workflow(
            {'name': 'boom', 'type': 'shell', 'command': 'false'}
        )
        result = await self._run(workflow, dry_run=False)
        self.assertEqual(result.state, models.ProjectRunState.failed)
        self.assertIsNotNone(result.error)
        self.assertEqual(self._results(), [('boom', 'failed')])

    async def test_project_not_found(self) -> None:
        with mock.patch(
            'imbi.swarm.clients.Imbi.get_project', return_value=None
        ):
            result = await self._run(self._workflow(), dry_run=False)
        self.assertEqual(result.state, models.ProjectRunState.failed)
        self.assertEqual(result.error, 'ValueError: Project proj_1 not found')


class SelectTestCase(base.AsyncTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.registry = mock.Mock(
            project_type_slugs={'api'},
            project_types={'api'},
            environments={'production'},
        )
        patcher = mock.patch(
            'imbi.swarm.entrypoints._registry', return_value=self.registry
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = base.configuration()
        self.projects = [
            factories.make_project(id=f'p{i}', slug=f'p{i}') for i in range(5)
        ]

    def _workflow(self, **configuration: typing.Any) -> models.Workflow:
        return models.Workflow(
            path=pathlib.Path('/definition'),
            configuration=models.WorkflowConfiguration.model_validate(
                {'name': 'test', **configuration}
            ),
        )

    async def test_reasons(self) -> None:
        workflow = self._workflow(
            filter={'exclude_project_ids': ['p0']},
            conditions=[{'remote_file_exists': 'pyproject.toml'}],
        )
        repository = tee.create_mock_github_repository()

        async def get_repository(
            project: models.ImbiProject,
        ) -> models.GitHubRepository | None:
            if project.id == 'p1':
                raise errors.GitHubNotFoundError('gone')
            if project.id == 'p2':
                return None
            if project.id == 'p3':
                raise RuntimeError('boom')
            return repository

        async def check_remote(
            context: models.WorkflowContext, *_args: typing.Any
        ) -> bool:
            return context.imbi_project.id != 'p4'

        with (
            mock.patch(
                'imbi.swarm.clients.Imbi.get_projects',
                return_value=self.projects,
            ),
            mock.patch(
                'imbi.swarm.clients.GitHub.get_repository',
                side_effect=get_repository,
            ),
            mock.patch(
                'imbi.swarm.condition_checker.ConditionChecker.check_remote',
                side_effect=check_remote,
            ),
        ):
            selection = await entrypoints.select(
                workflow, self.config, all_projects=True
            )
        self.assertEqual(len(selection.candidates), 5)
        self.assertEqual(selection.selected, [])
        self.assertEqual(
            [(n.project.id, n.reason) for n in selection.not_selected],
            [
                ('p0', models.NotSelectedReason.filter),
                ('p1', models.NotSelectedReason.repository_not_readable),
                ('p2', models.NotSelectedReason.repository_not_readable),
                ('p3', models.NotSelectedReason.error),
                ('p4', models.NotSelectedReason.condition),
            ],
        )

    async def test_project_ids_skip_the_filter(self) -> None:
        workflow = self._workflow(filter={'exclude_project_ids': ['p0']})
        with (
            mock.patch(
                'imbi.swarm.clients.Imbi.get_project',
                return_value=self.projects[0],
            ),
            mock.patch(
                'imbi.swarm.clients.GitHub.get_repository',
                return_value=tee.create_mock_github_repository(),
            ),
        ):
            selection = await entrypoints.select(
                workflow, self.config, project_ids=['p0', 'p0']
            )
        self.assertEqual(selection.selected, [self.projects[0]])

    async def test_open_pull_request(self) -> None:
        workflow = self._workflow()
        with (
            mock.patch(
                'imbi.swarm.clients.Imbi.get_projects_by_type',
                return_value=self.projects[:1],
            ),
            mock.patch(
                'imbi.swarm.workflow_filter.Filter.reason',
                return_value=models.NotSelectedReason.open_pull_request,
            ),
        ):
            selection = await entrypoints.select(
                workflow, self.config, project_type='api'
            )
        self.assertEqual(
            selection.not_selected[0].reason,
            models.NotSelectedReason.open_pull_request,
        )

    async def test_github_repository(self) -> None:
        workflow = self._workflow()
        with (
            mock.patch(
                'imbi.swarm.clients.Imbi.search_projects_by_github_url',
                return_value=[],
            ) as search,
            self.assertRaises(ValueError),
        ):
            await entrypoints.select(
                workflow, self.config, github_repository='org/repo'
            )
        self.assertEqual(
            search.call_args.args[0], 'https://github.com/org/repo'
        )

    async def test_targets(self) -> None:
        workflow = self._workflow()
        for kwargs in ({}, {'all_projects': True, 'project_type': 'api'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                await entrypoints.select(workflow, self.config, **kwargs)

    async def test_invalid_values(self) -> None:
        for workflow, kwargs in (
            (self._workflow(), {'project_type': 'nope'}),
            (
                self._workflow(filter={'project_types': ['nope']}),
                {'all_projects': True},
            ),
            (
                self._workflow(filter={'project_environments': ['nope']}),
                {'all_projects': True},
            ),
            (
                self._workflow(filter={'project_facts': {'bad-name': 1}}),
                {'all_projects': True},
            ),
        ):
            with (
                self.subTest(kwargs=kwargs),
                self.assertRaises(RuntimeError),
            ):
                await entrypoints.select(workflow, self.config, **kwargs)

    async def test_max_concurrency_must_be_positive(self) -> None:
        with self.assertRaisesRegex(ValueError, 'max_concurrency'):
            await entrypoints.select(
                self._workflow(),
                self.config,
                all_projects=True,
                max_concurrency=0,
            )

    async def test_local_conditions_do_not_need_a_repository(self) -> None:
        workflow = self._workflow(
            git={'clone': False},
            conditions=[{'file_exists': 'pyproject.toml'}],
        )
        with (
            mock.patch(
                'imbi.swarm.clients.Imbi.get_projects',
                return_value=self.projects[:1],
            ),
            mock.patch(
                'imbi.swarm.clients.GitHub.get_repository', return_value=None
            ),
        ):
            selection = await entrypoints.select(
                workflow, self.config, all_projects=True
            )
        self.assertEqual(selection.selected, self.projects[:1])

    async def test_refused_while_a_run_is_active(self) -> None:
        with (
            mock.patch.object(entrypoints, '_active_runs', {'proj_1'}),
            self.assertRaisesRegex(RuntimeError, 'run is active'),
        ):
            await entrypoints.select(
                self._workflow(), self.config, all_projects=True
            )

    async def test_guard_released_when_close_fails(self) -> None:
        with (
            mock.patch(
                'imbi.swarm.clients.Imbi.get_projects', return_value=[]
            ),
            mock.patch(
                'imbi.swarm.clients.HTTPClient.aclose',
                side_effect=RuntimeError('close failed'),
            ),
            self.assertRaisesRegex(RuntimeError, 'close failed'),
        ):
            await entrypoints.select(
                self._workflow(), self.config, all_projects=True
            )
        self.assertEqual(entrypoints._active_runs, set())

    def test_github_repository_url(self) -> None:
        for value in (
            'https://github.com/Org/Repo.GIT',
            'github.com/org/repo',
            ' org/repo ',
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    entrypoints.github_repository_url(value, 'github.com'),
                    'https://github.com/org/repo',
                )
        self.assertEqual(
            entrypoints.github_repository_url('org/repo', 'ghe.example.com'),
            'https://ghe.example.com/org/repo',
        )
        for value in ('repo', '', 'https://github.com/org'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                entrypoints.github_repository_url(value, 'github.com')


WRITE = {
    'name': 'write',
    'type': 'shell',
    'command': 'sh -c "echo changed > CHANGED.md"',
}


class RecoveryTestCase(RunProjectBase):
    """Error handlers, ignore_errors, pull requests, and followup cycles."""

    def _flaky(self, **extra: typing.Any) -> dict[str, typing.Any]:
        quoted = shlex.quote(str(self.tmp / 'marker'))
        return {
            'name': 'flaky',
            'type': 'shell',
            'command': f'sh -c "test -f {quoted} || {{ touch {quoted}; '
            'exit 1; }"',
            'committable': False,
            **extra,
        }

    def _handlers(self) -> list[tuple[str | None, str]]:
        return [
            (event.data['handler'], event.data['result'])
            for event in self.events
            if event.kind == models.ProjectEventKind.error_handler
        ]

    async def test_retry(self) -> None:
        workflow = self._workflow(
            self._flaky(on_error='fix'),
            {
                'name': 'fix',
                'type': 'shell',
                'stage': 'on_error',
                'committable': False,
                'command': 'true',
                'recovery_behavior': 'retry',
            },
        )
        result = await self._run(workflow, dry_run=False)
        self.assertEqual(result.state, models.ProjectRunState.succeeded)
        self.assertEqual(self._handlers(), [('fix', 'retry')])

    async def test_global_handler_skip(self) -> None:
        workflow = self._workflow(
            {**self._flaky(), 'command': 'false'},
            WRITE,
            {
                'name': 'fix',
                'type': 'shell',
                'stage': 'on_error',
                'committable': False,
                'command': 'true',
                'recovery_behavior': 'skip',
                'error_filter': {
                    'action_types': ['shell'],
                    'stages': ['primary'],
                },
            },
        )
        result = await self._run(workflow, dry_run=False)
        self.assertEqual(result.outcome, models.ProjectRunOutcome.pushed)
        self.assertEqual(self._handlers(), [('fix', 'skip')])

    async def test_retries_exhausted(self) -> None:
        workflow = self._workflow(
            {**self._flaky(on_error='fix'), 'command': 'false'},
            {
                'name': 'fix',
                'type': 'shell',
                'stage': 'on_error',
                'committable': False,
                'command': 'true',
                'recovery_behavior': 'retry',
                'max_retry_attempts': 1,
            },
        )
        result = await self._run(workflow, dry_run=False)
        self.assertEqual(result.state, models.ProjectRunState.failed)
        self.assertEqual(
            self._handlers(), [('fix', 'retry'), ('fix', 'failed')]
        )

    async def test_handler_fails(self) -> None:
        workflow = self._workflow(
            {**self._flaky(on_error='fix'), 'command': 'false'},
            {
                'name': 'fix',
                'type': 'shell',
                'stage': 'on_error',
                'committable': False,
                'command': 'false',
            },
        )
        result = await self._run(workflow, dry_run=False)
        self.assertEqual(result.state, models.ProjectRunState.failed)
        self.assertIn('Error handler "fix" failed', result.error or '')

    async def test_ignore_errors(self) -> None:
        workflow = self._workflow(
            {**self._flaky(ignore_errors=True), 'command': 'false'}
        )
        result = await self._run(workflow, dry_run=False)
        self.assertEqual(result.outcome, models.ProjectRunOutcome.no_change)

    async def test_pull_request_and_followup(self) -> None:
        workflow = models.Workflow(
            path=self.tmp / 'definition',
            configuration=models.WorkflowConfiguration.model_validate(
                {
                    'name': 'test',
                    'actions': [
                        WRITE,
                        {
                            'name': 'followup',
                            'type': 'shell',
                            'stage': 'followup',
                            'command': 'sh -c "test -f F.md || echo f > F.md"',
                        },
                    ],
                }
            ),
        )
        pr = mock.Mock(html_url='https://github.com/o/r/pull/1', number=1)
        configuration = self._configuration(dry_run=False)
        configuration.claude.enabled = True
        with (
            mock.patch(
                'imbi.swarm.claude.Claude.anthropic_query',
                return_value='body',
            ),
            mock.patch(
                'imbi.swarm.clients.GitHub.create_pull_request',
                return_value=pr,
            ) as create,
            mock.patch(
                'imbi.swarm.clients.GitHub.get_pull_request', return_value=pr
            ),
        ):
            result = await entrypoints.run_project(
                workflow,
                configuration,
                'proj_1',
                clone_url=self.clone_url,
                reporter=self._reporter,
            )
        self.assertEqual(
            result.state, models.ProjectRunState.succeeded, result
        )
        self.assertEqual(result.outcome, models.ProjectRunOutcome.pull_request)
        self.assertEqual(result.pull_request_url, pr.html_url)
        self.assertEqual(create.call_args.kwargs['base_branch'], 'develop')
        self.assertEqual(
            [branch for _, branch, _ in self.broker.pushes],
            ['imbi-automations/definition'] * 2,
        )
        cycles = [
            event.data['cycle']
            for event in self.events
            if event.kind == models.ProjectEventKind.followup_cycle
        ]
        self.assertEqual(cycles, [1, 2])


class PossibleExternalWriteTestCase(RunProjectBase):
    """The start of a shell or callable action is a possible write."""

    async def test_reported_before_shell_and_callable(self) -> None:
        ran = self.tmp / 'ran'
        ran_when_reported: list[bool] = []

        async def reporter(event: models.ProjectEvent) -> None:
            if event.kind == models.ProjectEventKind.possible_external_write:
                ran_when_reported.append(ran.exists())
            await self._reporter(event)

        workflow = self._workflow(
            {
                'name': 'sh',
                'type': 'shell',
                'command': f'touch {shlex.quote(str(ran))}',
            },
            {
                'name': 'call',
                'type': 'callable',
                'callable': 'os:getcwd',
                'committable': False,
            },
            {
                'name': 'skipped',
                'type': 'shell',
                'command': 'true',
                'conditions': [{'file_exists': 'NOPE.md'}],
            },
            {
                'name': 'file',
                'type': 'file',
                'command': 'write',
                'path': 'repository:///NEW.md',
                'content': 'new',
                'committable': False,
            },
        )
        result = await self._run(workflow, dry_run=True, reporter=reporter)
        self.assertEqual(result.state, models.ProjectRunState.succeeded)
        # The write is reported before the action runs.
        self.assertEqual(ran_when_reported[0], False)
        self.assertTrue(ran.exists())
        sequence = [
            (event.kind, event.action)
            for event in self.events
            if event.kind != models.ProjectEventKind.action_finished
        ]
        possible = models.ProjectEventKind.possible_external_write
        started = models.ProjectEventKind.action_started
        self.assertEqual(
            sequence,
            [
                (started, 'sh'),
                (possible, 'sh'),
                (started, 'call'),
                (possible, 'call'),
                (started, 'skipped'),
                (started, 'file'),
            ],
        )
        writes = [e for e in self.events if e.kind == possible]
        self.assertEqual(
            [(e.stage, e.data['type']) for e in writes],
            [('primary', 'shell'), ('primary', 'callable')],
        )
        # A possible write does not make a dry-run action "would_write".
        self.assertEqual(self._results()[0], ('sh', 'executed'))


class ErrorFilterConditionTestCase(RunProjectBase):
    """A global handler with a condition matches only when it is true."""

    async def test_condition(self) -> None:
        for condition, state in (
            ("{{ failed_action.name == 'boom' }}", 'succeeded'),
            ("{{ exception_type == 'KeyError' }}", 'failed'),
        ):
            with self.subTest(condition=condition):
                workflow = self._workflow(
                    {'name': 'boom', 'type': 'shell', 'command': 'false'},
                    {
                        'name': 'fix',
                        'type': 'shell',
                        'stage': 'on_error',
                        'committable': False,
                        'command': 'true',
                        'error_filter': {'condition': condition},
                    },
                )
                result = await self._run(workflow, dry_run=False)
                self.assertEqual(result.state, state)


class OneRunPerProcessTestCase(RunProjectBase):
    async def test_second_concurrent_run_is_refused(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def cancel_check() -> bool:
            started.set()
            await release.wait()
            return False

        workflow = self._workflow(
            {'name': 'noop', 'type': 'shell', 'command': 'true'}
        )
        first = asyncio.create_task(
            self._run(workflow, dry_run=False, cancel_check=cancel_check)
        )
        self.addCleanup(first.cancel)
        await asyncio.wait_for(started.wait(), timeout=30)
        with self.assertRaisesRegex(RuntimeError, 'run is active'):
            await self._run(workflow, dry_run=False)
        release.set()
        result = await asyncio.wait_for(first, timeout=30)
        self.assertEqual(result.state, models.ProjectRunState.succeeded)
        # The guard is released when the run ends.
        result = await self._run(workflow, dry_run=False)
        self.assertEqual(result.state, models.ProjectRunState.succeeded)

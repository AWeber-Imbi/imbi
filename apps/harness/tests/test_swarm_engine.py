"""The engine process of a swarm task, against a real broker socket with
the engine entry points mocked."""

import pathlib
import shutil
import tempfile
import typing
import unittest
from unittest import mock

import httpx

from imbi.harness import swarm_broker, swarm_engine
from imbi.swarm import entrypoints, models

from . import test_swarm_broker


class FilesTestCase(unittest.TestCase):
    def test_write_files_stays_in_the_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            swarm_engine.write_files(root, {'prompts/a.md': 'hi'})
            self.assertEqual((root / 'prompts' / 'a.md').read_text(), 'hi')
            for name in ('../x', '/etc/x', '.'):
                with self.assertRaises(ValueError):
                    swarm_engine.write_files(root, {name: 'x'})

    def test_target(self) -> None:
        self.assertEqual(
            swarm_engine.target({'target': {'project_ids': ['1']}}),
            {'project_ids': ['1']},
        )
        self.assertEqual(
            swarm_engine.target(
                {'target': {'repository_url': 'https://x/a/b'}}
            ),
            {'github_repository': 'https://x/a/b'},
        )
        self.assertEqual(
            swarm_engine.target({'target': {'all_projects': True}}),
            {'all_projects': True},
        )


class Owner(test_swarm_broker.Owner):
    def __init__(self, spec: dict[str, typing.Any]) -> None:
        super().__init__([])
        self._spec = spec

    def spec(self) -> dict[str, typing.Any]:
        return self._spec

    def cancelled(self) -> bool:
        return False


class RunTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # A short path: a unix socket path has at most 104 bytes.
        self.tmp = pathlib.Path(tempfile.mkdtemp(dir='/tmp'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.http = httpx.AsyncClient()
        self.addAsyncCleanup(self.http.aclose)

    def spec(self, kind: str) -> dict[str, typing.Any]:
        return {
            'kind': kind,
            'slug': 'fix-ci',
            'definition': {
                'name': 'Fix CI',
                'plugins': {
                    'marketplaces': {'x': {'source': 'github', 'repo': 'a/b'}}
                },
            },
            'files': {'prompt.md': 'Do it.'},
            'source_dir': None,
            'workflow_dir': str(self.tmp / 'workflow'),
            'target': {'project_type': 'apis'},
            'project_id': 'p1',
            'clone_url': None,
            'configuration': {
                'model': {
                    'base_url': 'http://127.0.0.1:1',
                    'model': 'claude-x',
                },
                'imbi': {'organization': 'org'},
            },
        }

    async def run_engine(self, owner: Owner, scope: swarm_broker.Scope) -> int:
        broker = swarm_broker.Broker(
            scope,
            owner,
            swarm_broker.Git({}, self.tmp),
            self.http,
            github_api_url='https://api.github.com',
            imbi_url='http://imbi-api',
        )
        socket = self.tmp / 'b.sock'
        async with swarm_broker.listen(socket, broker, as_agent=False):
            return await swarm_engine.run(str(socket))

    async def test_planner(self) -> None:
        owner = Owner(self.spec('planner'))
        project = models.ImbiProject.model_construct(id='p1')

        async def select(
            workflow: models.Workflow,
            configuration: models.Configuration,
            **kwargs: typing.Any,
        ) -> models.Selection:
            self.assertEqual(workflow.slug, 'fix-ci')
            self.assertEqual(workflow.configuration.plugins.marketplaces, {})
            self.assertEqual(kwargs['project_type'], 'apis')
            await kwargs['on_candidates']([project])
            return models.Selection(candidates=[project], selected=[project])

        with mock.patch.object(entrypoints, 'select', select):
            code = await self.run_engine(owner, test_swarm_broker.PLANNER)
        self.assertEqual(code, 0)
        self.assertEqual(owner.candidates, ['p1'])
        assert owner.result is not None
        self.assertEqual(owner.result['selection']['selected'][0]['id'], 'p1')
        self.assertEqual(
            (self.tmp / 'workflow' / 'prompt.md').read_text(), 'Do it.'
        )

    async def test_project_run(self) -> None:
        spec: dict[str, typing.Any] = self.spec('project') | {
            'resume': {'stage': 'followup', 'pull_request_number': 3},
            'keep_workspace': str(self.tmp / 'kept.tar.gz'),
        }
        spec['configuration'] |= {
            'dry_run': True,
            'workspace_dir': str(self.tmp / 'ws'),
        }
        owner = Owner(spec)

        async def run_project(
            _workflow: models.Workflow,
            configuration: models.Configuration,
            project_id: str,
            **kwargs: typing.Any,
        ) -> models.ProjectRunResult:
            self.assertEqual(project_id, 'p1')
            self.assertIsNotNone(configuration.broker)
            self.assertEqual(
                kwargs['resume'],
                models.ResumePoint(stage='followup', pull_request_number=3),
            )
            self.assertIsNone(kwargs['archive'])
            self.assertEqual(
                kwargs['keep_workspace'], self.tmp / 'kept.tar.gz'
            )
            self.assertTrue(configuration.dry_run)
            self.assertEqual(
                str(configuration.workspace_dir), str(self.tmp / 'ws')
            )
            self.assertFalse(await kwargs['cancel_check']())
            await kwargs['reporter'](
                models.ProjectEvent(
                    kind=models.ProjectEventKind.possible_external_write,
                    action='script',
                    data={'type': 'shell'},
                )
            )
            return models.ProjectRunResult(
                state=models.ProjectRunState.succeeded,
                outcome=models.ProjectRunOutcome.dry_run,
                # The engine cuts a large patch before the broker limit.
                patch='x' * (swarm_broker.BODY_LIMIT + 1),
            )

        with mock.patch.object(entrypoints, 'run_project', run_project):
            code = await self.run_engine(owner, test_swarm_broker.PROJECT)
        self.assertEqual(code, 0)
        self.assertEqual(
            owner.events[0]['event']['kind'], 'possible_external_write'
        )
        assert owner.result is not None
        self.assertEqual(owner.result['result']['outcome'], 'dry_run')
        self.assertIn('cut at 192 KiB', owner.result['result']['patch'])

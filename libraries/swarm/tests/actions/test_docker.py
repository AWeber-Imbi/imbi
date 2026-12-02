"""Comprehensive tests for the docker module."""

import io
import pathlib
import tarfile
import tempfile
import unittest
from unittest import mock

from imbi.swarm import models
from imbi.swarm.actions import docker
from libraries.swarm.tests import base, factories


class DockerTestCase(base.AsyncTestCase):
    """Test cases for Docker functionality."""

    def setUp(self) -> None:
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.working_directory = pathlib.Path(self.temp_dir.name)
        self.extracted_dir = self.working_directory / 'extracted'
        self.extracted_dir.mkdir()

        # Create workflow context
        self.workflow = models.Workflow(
            path=pathlib.Path('/workflows/test'),
            configuration=models.WorkflowConfiguration(
                name='test-workflow', actions=[]
            ),
        )

        self.context = models.WorkflowContext(
            workflow=self.workflow,
            imbi_project=factories.make_project(
                id='proj_123',
                description='Test project',
                environments=None,
                attributes=None,
                links=None,
                name='test-project',
                team_name='test-namespace',
                team_slug='test-namespace',
                score=None,
                project_type_slugs=['api'],
                slug='test-project',
            ),
            working_directory=self.working_directory,
        )

        self.configuration = base.configuration(
            imbi=models.ImbiConfiguration(
                organization='test-org',
            ),
        )

        self.docker_executor = docker.DockerActions(
            self.configuration, self.context, verbose=True
        )

    def tearDown(self) -> None:
        super().tearDown()
        self.temp_dir.cleanup()

    def _write_image(self, archive: pathlib.Path) -> None:
        """Write a small image archive, as ``crane export`` does."""
        files = {
            'etc/passwd': b'root:x:0:0',
            'app/config/a.yaml': b'a: 1',
            'app/config/b.yaml': b'b: 2',
        }
        with tarfile.open(archive, 'w') as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            # The data filter refuses a path out of the destination.
            info = tarfile.TarInfo('app/config/../../../escape')
            info.size = 1
            tar.addfile(info, io.BytesIO(b'x'))

    def _crane(self) -> mock.AsyncMock:
        async def run(
            command: list[str], *_args: object
        ) -> tuple[int, str, str]:
            self._write_image(pathlib.Path(command[3]))
            return 0, '', ''

        return mock.AsyncMock(side_effect=run)

    def _extract_action(
        self, source: str, **kwargs: object
    ) -> models.WorkflowDockerAction:
        return models.WorkflowDockerAction(
            name='extract',
            type='docker',
            command='extract',
            image=kwargs.pop('image', 'ubuntu'),
            source=pathlib.Path(source),
            destination=pathlib.Path('out'),
            **kwargs,
        )

    async def test_execute_extract_file(self) -> None:
        crane = self._crane()
        action = self._extract_action('/etc/passwd', tag='20.04')
        with mock.patch.object(
            self.docker_executor, '_run_docker_command', crane
        ):
            await self.docker_executor.execute(action)

        command = crane.call_args[0][0]
        self.assertEqual(command[:3], ['crane', 'export', 'ubuntu:20.04'])
        self.assertEqual(
            (self.extracted_dir / 'out').read_bytes(), b'root:x:0:0'
        )

    async def test_execute_extract_directory(self) -> None:
        action = self._extract_action('/app/config', image='app:1.0')
        with mock.patch.object(
            self.docker_executor, '_run_docker_command', self._crane()
        ):
            await self.docker_executor.execute(action)

        out = self.extracted_dir / 'out'
        self.assertEqual(
            sorted(p.name for p in out.iterdir()), ['a.yaml', 'b.yaml']
        )
        self.assertFalse((self.working_directory / 'escape').exists())

    async def test_execute_extract_source_not_in_image(self) -> None:
        action = self._extract_action('/missing')
        with (
            mock.patch.object(
                self.docker_executor, '_run_docker_command', self._crane()
            ),
            self.assertRaises(RuntimeError) as exc_context,
        ):
            await self.docker_executor.execute(action)

        self.assertIn(
            '/missing is not in the image', str(exc_context.exception)
        )

    async def test_execute_extract_registry_port_gets_tag(self) -> None:
        crane = self._crane()
        action = self._extract_action(
            '/etc/passwd', image='registry:5000/app', tag='1.2'
        )
        with mock.patch.object(
            self.docker_executor, '_run_docker_command', crane
        ):
            await self.docker_executor.execute(action)

        self.assertEqual(crane.call_args[0][0][2], 'registry:5000/app:1.2')

    async def test_execute_extract_root(self) -> None:
        action = self._extract_action('/')
        with mock.patch.object(
            self.docker_executor, '_run_docker_command', self._crane()
        ):
            await self.docker_executor.execute(action)

        out = self.extracted_dir / 'out'
        self.assertEqual((out / 'etc' / 'passwd').read_bytes(), b'root:x:0:0')
        self.assertTrue((out / 'app' / 'config' / 'a.yaml').exists())

    def test_extract_source_refused_by_filter(self) -> None:
        archive = self.working_directory / 'image.tar'
        with tarfile.open(archive, 'w') as tar:
            info = tarfile.TarInfo('link')
            info.type = tarfile.SYMTYPE
            info.linkname = '/etc/shadow'
            tar.addfile(info)
        scratch = self.working_directory / 'scratch'
        with self.assertRaisesRegex(RuntimeError, 'not safe to extract'):
            docker._extract(
                archive, '/link', scratch, self.working_directory / 'out'
            )

    async def test_execute_extract_crane_failure(self) -> None:
        action = self._extract_action('/etc/passwd')
        with (
            mock.patch.object(
                self.docker_executor,
                '_run_docker_command',
                side_effect=RuntimeError('crane failed'),
            ),
            self.assertRaises(RuntimeError),
        ):
            await self.docker_executor.execute(action)

    @mock.patch('asyncio.create_subprocess_exec')
    async def test_run_docker_command_success(
        self, mock_subprocess: mock.AsyncMock
    ) -> None:
        """Test _run_docker_command with successful execution."""
        mock_process = mock.AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate.return_value = (b'success output', b'')
        mock_subprocess.return_value = mock_process

        result = await self.docker_executor._run_docker_command(
            ['docker', 'version']
        )

        self.assertEqual(result, (0, 'success output', ''))

    @mock.patch('asyncio.create_subprocess_exec')
    async def test_run_docker_command_failure(
        self, mock_subprocess: mock.AsyncMock
    ) -> None:
        """Test _run_docker_command with command failure."""
        mock_process = mock.AsyncMock()
        mock_process.returncode = 1
        mock_process.communicate.return_value = (b'', b'error output')
        mock_subprocess.return_value = mock_process

        with self.assertRaises(RuntimeError) as exc_context:
            await self.docker_executor._run_docker_command(
                ['docker', 'invalid-command']
            )

        self.assertIn(
            'docker failed (exit code 1)', str(exc_context.exception)
        )
        self.assertIn('error output', str(exc_context.exception))

    @mock.patch('asyncio.create_subprocess_exec')
    async def test_run_docker_command_not_found(
        self, mock_subprocess: mock.AsyncMock
    ) -> None:
        """Test _run_docker_command when docker is not installed."""
        mock_subprocess.side_effect = FileNotFoundError(
            'docker: command not found'
        )

        with self.assertRaises(RuntimeError) as exc_context:
            await self.docker_executor._run_docker_command(
                ['docker', 'version']
            )

        self.assertIn('docker not found', str(exc_context.exception))

    async def test_build_pull_push_not_available(self) -> None:
        for command, kwargs in (
            ('build', {'path': models.ResourceUrl('repository:///')}),
            ('pull', {}),
            ('push', {}),
        ):
            action = models.WorkflowDockerAction(
                name=f'docker-{command}',
                type='docker',
                command=command,
                image='myapp',
                **kwargs,
            )
            with (
                self.subTest(command=command),
                self.assertRaises(RuntimeError) as exc_context,
            ):
                await self.docker_executor.execute(action)
            self.assertIn(
                f'docker {command} is not available',
                str(exc_context.exception),
            )


if __name__ == '__main__':
    unittest.main()

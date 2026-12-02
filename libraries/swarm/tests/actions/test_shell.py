"""Comprehensive tests for the shell module."""

import asyncio
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import jinja2

from imbi.swarm import models, prompts
from imbi.swarm.actions import shell
from libraries.swarm.tests import base, factories


class ShellTestCase(base.AsyncTestCase):
    """Test cases for Shell class functionality."""

    def setUp(self) -> None:
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.working_directory = pathlib.Path(self.temp_dir.name)
        self.repository_dir = self.working_directory / 'repository'
        self.repository_dir.mkdir()

        # Create mock workflow and context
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

        self.shell_executor = shell.ShellAction(
            self.configuration, self.context, verbose=True
        )

    def tearDown(self) -> None:
        super().tearDown()
        self.temp_dir.cleanup()

    @mock.patch('asyncio.create_subprocess_shell')
    async def test_execute_simple_command_success(
        self, mock_subprocess: mock.AsyncMock
    ) -> None:
        """Test successful execution of simple shell command."""
        # Mock successful process
        mock_process = mock.AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate.return_value = (b'success output', b'')
        mock_subprocess.return_value = mock_process

        action = models.WorkflowShellAction(
            name='test-echo', type='shell', command='echo "Hello World"'
        )

        await self.shell_executor.execute(action)

        # Verify subprocess was called correctly
        mock_subprocess.assert_called_once_with(
            'echo "Hello World"',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.repository_dir,
            env=None,
            start_new_session=True,
        )

    @mock.patch('asyncio.create_subprocess_shell')
    async def test_execute_command_failure(
        self, mock_subprocess: mock.AsyncMock
    ) -> None:
        """Test shell command execution failure."""
        # Mock failed process
        mock_process = mock.AsyncMock()
        mock_process.returncode = 1
        mock_process.communicate.return_value = (b'', b'command failed')
        mock_subprocess.return_value = mock_process

        action = models.WorkflowShellAction(
            name='test-fail', type='shell', command='false'
        )

        with self.assertRaises(RuntimeError) as exc_context:
            await self.shell_executor.execute(action)

        # Verify the chained exception is CalledProcessError
        self.assertIsInstance(
            exc_context.exception.__cause__, subprocess.CalledProcessError
        )
        self.assertEqual(exc_context.exception.__cause__.returncode, 1)

    @mock.patch('asyncio.create_subprocess_shell')
    async def test_execute_command_failure_ignored(
        self, mock_subprocess: mock.AsyncMock
    ) -> None:
        """Test shell command execution failure with ignore_errors=True."""
        # Mock failed process
        mock_process = mock.AsyncMock()
        mock_process.returncode = 1
        mock_process.communicate.return_value = (b'', b'command failed')
        mock_subprocess.return_value = mock_process

        action = models.WorkflowShellAction(
            name='test-fail-ignored',
            type='shell',
            command='false',
            ignore_errors=True,
        )

        # Should not raise exception when ignore_errors=True
        await self.shell_executor.execute(action)

    @mock.patch('asyncio.create_subprocess_shell')
    async def test_execute_command_not_found(
        self, mock_subprocess: mock.AsyncMock
    ) -> None:
        """Test shell command not found error."""
        mock_subprocess.side_effect = FileNotFoundError(
            'No such file or directory'
        )

        action = models.WorkflowShellAction(
            name='test-nonexistent',
            type='shell',
            command='nonexistent-command',
        )

        with self.assertRaises(RuntimeError) as exc_context:
            await self.shell_executor.execute(action)

        self.assertIn(
            'Command not found: nonexistent-command',
            str(exc_context.exception),
        )
        # Verify the chained exception is FileNotFoundError
        self.assertIsInstance(
            exc_context.exception.__cause__, FileNotFoundError
        )

    @mock.patch('asyncio.create_subprocess_shell')
    async def test_execute_templated_command(
        self, mock_subprocess: mock.AsyncMock
    ) -> None:
        """Test execution of command with Jinja2 templating."""
        # Mock successful process
        mock_process = mock.AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate.return_value = (b'project output', b'')
        mock_subprocess.return_value = mock_process

        action = models.WorkflowShellAction(
            name='test-template',
            type='shell',
            command='echo Project: {{ imbi_project.name }}',
        )

        await self.shell_executor.execute(action)

        # Verify the command was templated and executed
        mock_subprocess.assert_called_once()
        call_args = mock_subprocess.call_args
        self.assertEqual(call_args.args[0], 'echo Project: "${IMBI_SWARM_0}"')
        self.assertEqual(
            call_args.kwargs['env']['IMBI_SWARM_0'], 'test-project'
        )

    @mock.patch('asyncio.create_subprocess_shell')
    async def test_execute_complex_templated_command(
        self, mock_subprocess: mock.AsyncMock
    ) -> None:
        """Test execution of complex command with multiple templates."""
        mock_process = mock.AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate.return_value = (b'', b'')
        mock_subprocess.return_value = mock_process

        action = models.WorkflowShellAction(
            name='test-complex-template',
            type='shell',
            command=(
                'curl -H "Authorization: Bearer token" '
                'https://api.example.com/projects/{{ imbi_project.id }}/'
                '{{ imbi_project.slug }}'
            ),
        )

        await self.shell_executor.execute(action)

        # Verify the command was properly templated
        expected_command = (
            'curl -H "Authorization: Bearer token" '
            'https://api.example.com/projects/"${IMBI_SWARM_0}"/'
            '"${IMBI_SWARM_1}"'
        )
        call_args = mock_subprocess.call_args
        self.assertEqual(call_args.args[0], expected_command)
        self.assertEqual(call_args.kwargs['env']['IMBI_SWARM_0'], 'proj_123')
        self.assertEqual(
            call_args.kwargs['env']['IMBI_SWARM_1'], 'test-project'
        )

    def test_has_template_syntax_detection(self) -> None:
        """Test template syntax detection."""
        # Test commands with templating
        templated_commands = [
            'echo "{{ variable }}"',
            'command {% if condition %}--flag{% endif %}',
            'cmd {# comment #} arg',
            'echo "{{ imbi_project.name }}" && echo "{{ workflow.name }}"',
        ]

        for command in templated_commands:
            with self.subTest(command=command):
                self.assertTrue(prompts.has_template_syntax(command))

        # Test commands without templating
        non_templated_commands = [
            'echo "hello world"',
            'ls -la',
            'python script.py',
            'make build',
        ]

        for command in non_templated_commands:
            with self.subTest(command=command):
                self.assertFalse(prompts.has_template_syntax(command))

    def test_render_command_no_templating(self) -> None:
        """Test command rendering when no templating is present."""
        command = 'echo "hello world"'
        action = models.WorkflowShellAction(
            name='test-action', command=command
        )
        result = self.shell_executor._render_command(action, self.context)
        self.assertEqual(result, (command, {}))

    def test_render_command_with_templating(self) -> None:
        """Test command rendering with Jinja2 templating."""
        command = 'echo Project: {{ imbi_project.name }}'
        action = models.WorkflowShellAction(
            name='test-action', command=command
        )
        result = self.shell_executor._render_command(action, self.context)
        self.assertEqual(
            result,
            (
                'echo Project: "${IMBI_SWARM_0}"',
                {'IMBI_SWARM_0': 'test-project'},
            ),
        )

    def test_render_command_raw_inserts_plain_value(self) -> None:
        """A value marked raw goes into the command as plain text."""
        self.context.variables = {'flags': '-l -a'}
        action = models.WorkflowShellAction(
            name='test-action', command='ls {{ flags | raw }}'
        )
        self.assertEqual(
            self.shell_executor._render_command(action, self.context),
            ('ls -l -a', {}),
        )

    async def _run(self, command: str) -> str:
        """Run a real shell action and return its stdout."""
        action = models.WorkflowShellAction(
            name='test-action', command=f'{command} > out.txt'
        )
        await self.shell_executor.execute(action)
        return (self.repository_dir / 'out.txt').read_text()

    async def test_values_are_not_parsed_by_the_shell(self) -> None:
        """A value with shell syntax is one argument and does not run."""
        value = '$(touch pwned) a b *'
        self.context.variables = {'v': value}
        (self.repository_dir / 'file').touch()
        for command, expected in (
            # Outside quotes: one argument
            ("sh -c 'echo $#' _ {{ v }}", '1\n'),
            ("printf '%s|' pre{{ v }}post", f'pre{value}post|'),
            # Inside a single-quoted inner script: one argument
            ("bash -c 'set -- {{ v }}; echo $#'", '1\n'),
            ('bash -c \'printf "%s|" {{ v }}\'', f'{value}|'),
            # A quote in a comment does not open a string
            ("# \"\nprintf '%s|' {{ v }}", f'{value}|'),
            ("{ printf '%s|' a # \" {{ v }}\n}", 'a|'),
            # An escaped space or a line continuation: # is in the word
            ("printf '%s|' \\ #{{ v }}", f' #{value}|'),
            ("printf '%s|' a\\\n#{{ v }}", f'a#{value}|'),
            # An escape before the value; a paired backslash stays
            ("printf '%s|' \\{{ v }}", f'{value}|'),
            ("printf '%s|' \\\\{{ v }}", f'\\{value}|'),
        ):
            with self.subTest(command=command):
                self.assertEqual(await self._run(command), expected)
                self.assertFalse((self.repository_dir / 'pwned').exists())

    async def test_value_reaches_inner_shell(self) -> None:
        """The update-schemata-ci form gives the value to the inner shell."""
        self.context.variables = {'v': 'owner/repo'}
        output = await self._run(
            "bash -c 'echo workflow run x.yml --repo {{ v }} --ref main'"
        )
        self.assertEqual(
            output, 'workflow run x.yml --repo owner/repo --ref main\n'
        )

    def test_value_in_double_quotes_is_refused(self) -> None:
        """A value inside double quotes is refused at render."""
        self.context.variables = {'v': 'x'}
        for command in (
            'echo "{{ v }}"',
            'bash -c "{{ v }}"',
            'bash -lc "echo a {{ v }}"',
            # A command substitution inside double quotes
            'printf "%s" "$(printf x {{ v }})"',
            # Also for a -c option that is not a shell
            'grep -c "{{ v }}" file',
        ):
            with self.subTest(command=command):
                action = models.WorkflowShellAction(
                    name='test-action', command=command
                )
                with self.assertRaisesRegex(ValueError, 'use [|] raw'):
                    self.shell_executor._render_command(action, self.context)

    def test_raw_value_in_double_quotes_passes(self) -> None:
        """A raw value inside double quotes is inserted as plain text."""
        self.context.variables = {'v': 'a b'}
        action = models.WorkflowShellAction(
            name='test-action', command='echo "{{ v | raw }}"'
        )
        self.assertEqual(
            self.shell_executor._render_command(action, self.context),
            ('echo "a b"', {}),
        )

    def test_raw_value_is_not_read_as_a_marker(self) -> None:
        """A raw value is plain text, also when it holds quotes."""
        self.context.variables = {'flags': "-n 'a b'", 'v': 'x'}
        action = models.WorkflowShellAction(
            name='test-action', command='echo {{ flags | raw }} {{ v }}'
        )
        self.assertEqual(
            self.shell_executor._render_command(action, self.context),
            ('echo -n \'a b\' "${IMBI_SWARM_0}"', {'IMBI_SWARM_0': 'x'}),
        )

    def test_render_command_template_error(self) -> None:
        """Test command rendering with template error."""
        command = 'echo "{{ nonexistent.field }}"'
        action = models.WorkflowShellAction(
            name='test-action', command=command
        )

        with self.assertRaises(jinja2.exceptions.UndefinedError):
            self.shell_executor._render_command(action, self.context)

    @mock.patch('asyncio.create_subprocess_shell')
    async def test_execute_working_directory_fallback(
        self, mock_subprocess: mock.AsyncMock
    ) -> None:
        """Test working directory fallback when repository doesn't exist."""
        # Remove repository directory
        self.repository_dir.rmdir()

        mock_process = mock.AsyncMock()
        mock_process.returncode = 0
        mock_process.communicate.return_value = (b'', b'')
        mock_subprocess.return_value = mock_process

        action = models.WorkflowShellAction(
            name='test-cwd-fallback', type='shell', command='pwd'
        )

        await self.shell_executor.execute(action)

        # Should use repository_dir (resolved from repository://)
        mock_subprocess.assert_called_once()
        call_args = mock_subprocess.call_args
        self.assertEqual(call_args.args[0], 'pwd')
        self.assertEqual(call_args.kwargs['cwd'], self.repository_dir)

    # Removed test_execute_no_working_directory - context.working_directory
    # is always required in the refactored architecture since
    # action.working_directory defaults to repository:// which needs resolution

    async def _assert_child_stopped(self) -> None:
        """Assert that the background child of the shell is gone."""
        pid = int((self.repository_dir / 'child.pid').read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(0.1)
        self.fail(f'child process {pid} is still running')

    def _sleeper(self, timeout: str = '1h') -> models.WorkflowShellAction:
        return models.WorkflowShellAction(
            name='test-sleeper',
            type='shell',
            command='sleep 60 & echo $! > child.pid; wait',
            timeout=timeout,
        )

    async def test_timeout_stops_children(self) -> None:
        with self.assertRaises(TimeoutError):
            await self.shell_executor.execute(self._sleeper('1s'))
        await self._assert_child_stopped()

    async def test_cancel_stops_children(self) -> None:
        task = asyncio.create_task(
            self.shell_executor.execute(self._sleeper())
        )
        pid_file = self.repository_dir / 'child.pid'
        for _ in range(100):
            if pid_file.exists() and pid_file.read_text():
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self._assert_child_stopped()

    async def test_non_utf8_output_succeeds(self) -> None:
        action = models.WorkflowShellAction(
            name='test-bytes', type='shell', command="printf '\\377'"
        )
        await self.shell_executor.execute(action)

    async def test_invalid_command_syntax(self) -> None:
        """Test invalid shell command syntax handled by shell."""
        # Test command with invalid shell syntax - shell will return error
        action = models.WorkflowShellAction(
            name='test-invalid', type='shell', command='echo "unclosed quote'
        )

        # Shell processes the command and returns non-zero exit code
        with self.assertRaises(RuntimeError) as exc_context:
            await self.shell_executor.execute(action)

        # Verify the chained exception is CalledProcessError
        self.assertIsInstance(
            exc_context.exception.__cause__, subprocess.CalledProcessError
        )

    async def test_empty_command_after_rendering(self) -> None:
        """Test empty command after template rendering succeeds."""
        action = models.WorkflowShellAction(
            name='test-empty',
            type='shell',
            command='{% if false %}echo test{% endif %}',
        )

        # Empty command is valid in shell - it just does nothing
        await self.shell_executor.execute(action)


if __name__ == '__main__':
    unittest.main()

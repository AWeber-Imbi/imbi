"""Shell command execution action with templating and environment support.

Executes shell commands with Jinja2 template variable substitution, working
directory management, and proper async subprocess handling for workflow
automation.

SECURITY NOTE:
--------------
This module uses `asyncio.create_subprocess_shell()` to enable shell features
like glob expansion, pipes, and environment variable expansion. This design
choice is intentional but carries security implications:

1. **Command Injection Risk**: Shell commands are rendered through Jinja2
   templates with workflow context variables. If workflow configurations
   contain untrusted input, malicious commands could be executed.

2. **Mitigation Strategies**:
   - Workflow TOML files should be treated as trusted code (like source code)
   - Store workflows in version control with code review requirements
   - Never dynamically generate workflow files from untrusted user input
   - Each `{{ }}` value goes into an environment variable for the
     command (`IMBI_SWARM_<n>`). The command gets the quoted reference
     `"${IMBI_SWARM_<n>}"`. The shell does not parse the value. See the
     package README for the limits.
   - A value inside double quotes is refused. Put the placeholder
     outside double quotes, or inside a single-quoted inner script
     (`bash -c '... {{ value }} ...'`).
   - The `raw` filter (`{{ value | raw }}`) inserts the plain value.
     It has no protection.

3. **Safe Usage Patterns**:
   - Use explicit paths: `/usr/bin/ls` instead of `ls`
   - Validate inputs in condition checks before shell actions

4. **Examples**:
   ```toml
   # SAFE: Hardcoded command with controlled expansion
   [[actions]]
   type = "shell"
   command = "rm -f .github/workflows/*.yml"

   # SAFE: The value goes into an environment variable
   [[actions]]
   type = "shell"
   command = "echo Processing {{ imbi_project.name }}"

   # UNSAFE: Raw user input (avoid this pattern)
   # command = "sh -c {{ user_provided_script | raw }}"
   ```

For maximum security, consider using `file` or `git` action types instead of
shell commands when possible.
"""

import asyncio
import contextlib
import os
import re
import secrets
import signal
import subprocess
import typing

from imbi.swarm import mixins, models, prompts, utils


class _Raw(str):
    """A value that the ``raw`` filter marks to insert as plain text."""

    __slots__ = ()


class ShellAction(mixins.WorkflowLoggerMixin):
    """Executes shell commands with Jinja2 template variable substitution.

    Provides async subprocess execution with working directory management and
    optional error handling.
    """

    def __init__(
        self,
        configuration: models.Configuration,
        context: models.WorkflowContext,
        verbose: bool,
    ) -> None:
        super().__init__(verbose)
        self._set_workflow_logger(context.workflow)
        self.configuration = configuration
        self.context = context

    async def execute(self, action: models.WorkflowShellAction) -> None:
        """Execute a shell command with optional template rendering.

        Args:
            action: Shell action containing the command to execute

        Raises:
            subprocess.CalledProcessError: If command execution fails
            ValueError: If cmd syntax is invalid or template rendering fails

        """
        # Render command if it contains templating
        command_str, env_vars = self._render_command(action, self.context)

        self.logger.debug(
            '%s [%s/%s] %s executing shell command: %s',
            self.context.imbi_project.slug,
            self.context.current_action_index,
            self.context.total_actions,
            action.name,
            command_str,
        )

        # Set working directory using resolve_path
        cwd = utils.resolve_path(self.context, action.working_directory)

        try:
            # Execute command through shell to enable glob expansion
            process = await asyncio.create_subprocess_shell(
                command_str,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env={**os.environ, **env_vars} if env_vars else None,
                # A process group of its own, so that a stop also stops
                # the children of the shell.
                start_new_session=True,
            )

            # Parse timeout to seconds
            timeout_seconds = utils.parse_timeout(action.timeout)

            # Execute with timeout
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=timeout_seconds
                )
            except TimeoutError:
                # Graceful termination
                self.logger.warning(
                    '%s %s shell command timed out after %s, '
                    'terminating process',
                    self.context.imbi_project.slug,
                    action.name,
                    action.timeout,
                )
                await _stop(process)
                raise TimeoutError(
                    f'Shell command timed out after {action.timeout}: '
                    f'{command_str}'
                ) from None
            except asyncio.CancelledError:
                await _stop(process)
                raise

            # Decode output; output that is not UTF-8 does not fail
            # the command.
            stdout_str = (
                stdout.decode('utf-8', errors='replace') if stdout else ''
            )
            stderr_str = (
                stderr.decode('utf-8', errors='replace') if stderr else ''
            )

            self.logger.info(
                '%s [%s/%s] %s shell command completed with exit code %d',
                self.context.imbi_project.slug,
                self.context.current_action_index,
                self.context.total_actions,
                action.name,
                process.returncode,
            )

            if stdout_str:
                self.logger.debug(
                    '%s %s command stdout: %s',
                    self.context.imbi_project.slug,
                    action.name,
                    stdout_str,
                )
            if stderr_str:
                self.logger.debug(
                    '%s %s command stderr: %s',
                    self.context.imbi_project.slug,
                    action.name,
                    stderr_str,
                )

            if process.returncode != 0:
                error_output = stderr_str if stderr_str else stdout_str
                if action.ignore_errors:
                    self.logger.debug(
                        '%s %s shell command failed with exit %d (ignored)\n'
                        'Command: %s\nOutput: %s',
                        self.context.imbi_project.slug,
                        action.name,
                        process.returncode,
                        command_str,
                        error_output,
                    )
                else:
                    self.logger.error(
                        '%s %s shell command failed with exit %d\n'
                        'Command: %s\nOutput: %s',
                        self.context.imbi_project.slug,
                        action.name,
                        process.returncode,
                        command_str,
                        error_output,
                    )
                    raise RuntimeError(
                        f'Shell command failed with exit code '
                        f'{process.returncode}: {command_str}'
                    ) from subprocess.CalledProcessError(
                        process.returncode or 1,
                        command_str,
                        output=stdout,
                        stderr=stderr,
                    )

        except FileNotFoundError as exc:
            raise RuntimeError(f'Command not found: {command_str}') from exc

    def _render_command(
        self,
        action: models.WorkflowShellAction,
        context: models.WorkflowContext,
    ) -> tuple[str, dict[str, str]]:
        """Render command template if it contains Jinja2 syntax.

        Each ``{{ }}`` value goes into a new environment variable, and the
        command gets a quoted reference to that variable. Values marked
        ``raw`` are inserted as plain text.

        Args:
            action: The action the command is being rendered for
            context: Workflow context for template variables

        Returns:
            The rendered command and the environment variables it uses

        """
        env_vars: dict[str, str] = {}
        prefix = f'IMBISWARM{secrets.token_hex(16)}_'

        def finalize(value: typing.Any) -> str:
            if isinstance(value, _Raw):
                return str(value)
            index = len(env_vars)
            env_vars[f'IMBI_SWARM_{index}'] = str(value)
            return f'{prefix}{index}_'

        if prompts.has_template_syntax(action.command):
            self.logger.debug(
                '%s %s rendering templated command: %s',
                self.context.imbi_project.slug,
                action.name,
                action.command,
            )
            command = prompts.render(
                context,
                template=action.command,
                finalize=finalize,
                filters={'raw': _Raw},
                **context.model_dump(),
            )
            return _replace_markers(command, prefix), env_vars
        return action.command, env_vars


async def _stop(process: asyncio.subprocess.Process) -> None:
    """Stop the process group of the shell: SIGTERM, then SIGKILL.

    The SIGKILL also stops a child that ignores SIGTERM after the shell
    exits.
    """
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=5)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await process.wait()


def _replace_markers(command: str, prefix: str) -> str:
    """Replace each value marker with a quoted reference to its variable.

    Scan the command from left to right and keep the shell quote state.
    Outside quotes and inside single quotes, a marker becomes
    ``"${IMBI_SWARM_<n>}"``. Inside single quotes the outer shell keeps
    this text as it is, so an inner ``bash -c '...'`` script gets a
    quoted expansion.

    Raises:
        ValueError: If a marker is inside double quotes, because a
            ``bash -c "..."`` inner script would then parse the value

    """
    marker = re.compile(re.escape(prefix) + r'(\d+)_')
    out: list[str] = []
    quote: str | None = None
    # True where a new word starts, the only place where # opens a comment
    word_start = True
    i = 0
    while i < len(command):
        match = marker.match(command, i)
        if match:
            if quote == '"':
                raise ValueError(
                    'A {{ }} value is inside double quotes. Put the '
                    'placeholder outside double quotes, or use | raw'
                )
            out.append(f'"${{IMBI_SWARM_{match.group(1)}}}"')
            i = match.end()
            word_start = False
            continue
        char = command[i]
        if char == '\\' and marker.match(command, i + 1):
            # The quoted reference is literal already. A backslash
            # before it would escape its opening quote.
            i += 1
            continue
        if char == '\\' and quote != "'":
            # A backslash-newline continues the line and does not end
            # the word. Another escaped character is part of the word.
            if command[i + 1 : i + 2] != '\n':
                word_start = False
            out.append(command[i : i + 2])
            i += 2
            continue
        if quote is None and char == '#' and word_start:
            # A comment: its quote characters do not open a string
            end = command.find('\n', i)
            end = len(command) if end == -1 else end
            out.append(command[i:end])
            i = end
            continue
        if quote is None and char in '"\'':
            quote = char
        elif char == quote:
            quote = None
        word_start = quote is None and char in ' \t\n;&|('
        out.append(char)
        i += 1
    return ''.join(out)

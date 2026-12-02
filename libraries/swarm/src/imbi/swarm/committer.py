# Moved from imbi-automations (ADR 0029): typed for mypy, not yet for
# basedpyright.
# pyright: reportOptionalMemberAccess=false
# ruff: noqa: RET505
"""Git commit handling with AI-powered and manual commit support.

Manages git commits for workflow actions, supporting both Claude
AI-powered commit message generation and manual commits with templated
messages.
"""

import logging
import pathlib
import shlex

from imbi.swarm import claude, git, mixins, models, prompts, utils

LOGGER = logging.getLogger(__name__)

BASE_PATH = pathlib.Path(__file__).parent


async def _has_uncommitted_changes(repo_dir: pathlib.Path) -> bool:
    returncode, stdout, stderr = await utils.run_command(
        ['git', 'status', '--porcelain'], cwd=repo_dir, timeout_seconds=60
    )
    if returncode != 0:
        raise RuntimeError(f'git status failed: {stderr or stdout}')
    return bool(stdout.strip())


def _render_value(context: models.WorkflowContext, value: str) -> str:
    if prompts.has_template_syntax(value):
        return prompts.render(context, template=value)
    return value


def _render_trailers(
    context: models.WorkflowContext, trailers: dict[str, str | list[str]]
) -> list[str]:
    """Render action trailers into ``Key: value`` strings.

    A list value repeats the key once per item.
    """
    return [
        f'{key}: {" ".join(_render_value(context, value).splitlines())}'
        for key, values in trailers.items()
        for value in ([values] if isinstance(values, str) else values)
    ]


class Committer(mixins.WorkflowLoggerMixin):
    """Handles git commits for workflow actions.

    Supports both AI-powered commit message generation via Claude and manual
    commits with templated messages.
    """

    def __init__(
        self, configuration: models.Configuration, verbose: bool
    ) -> None:
        super().__init__(verbose)
        self.configuration = configuration
        self.logger = LOGGER

    async def commit(
        self, context: models.WorkflowContext, action: models.WorkflowAction
    ) -> bool:
        """Commit changes for an action.

        Returns:
            True if a commit was made, False if no changes to commit
        """
        self._set_workflow_logger(context.workflow)
        if (
            action.ai_commit
            and self.configuration.ai_commits
            and self.configuration.claude.enabled
        ):
            return await self._claude_commit(context, action)
        else:
            return await self._manual_commit(context, action)

    async def _claude_commit(
        self, context: models.WorkflowContext, action: models.WorkflowAction
    ) -> bool:
        """Leverage Claude Code to commit changes.

        Returns:
            True if a commit was made, False if no changes to commit
        """
        self.logger.info(
            '%s [%s/%s] %s using Claude Code to commit changes',
            context.imbi_project.slug,
            context.current_action_index,
            context.total_actions,
            action.name,
        )
        client = claude.Claude(self.configuration, context, self.verbose)

        # Build the commit prompt from the command template
        commit_template = BASE_PATH / 'prompts' / 'commit.md.j2'
        prompt = prompts.render(
            context=context,
            source=commit_template,
            action_name=action.name,
            commit_trailers=[
                shlex.quote(trailer)
                for trailer in _render_trailers(context, action.trailers)
            ],
            **client.prompt_kwargs,
        )

        repo_dir = context.working_directory / 'repository'
        head_before = await git.get_head_commit(repo_dir)
        result = await client.agent_query(prompt)

        # The repository, not the agent message, tells if a commit was made
        if await git.get_head_commit(repo_dir) != head_before:
            return True
        # The prompt asks for "Commit failed: <details>" on a failure
        message = (result.message or '').strip()
        if message.lower().startswith('commit failed'):
            raise RuntimeError(f'Claude Code commit failed: {message}')
        if await _has_uncommitted_changes(repo_dir):
            raise RuntimeError(
                f'Claude Code made no commit and left changes: {message}'
            )
        return False

    async def _manual_commit(
        self, context: models.WorkflowContext, action: models.WorkflowAction
    ) -> bool:
        """Fallback commit implementation without Claude.

        - Stages all pending changes
        - Creates a commit with required format and trailer

        Returns:
            True if a commit was made, False if no changes to commit
        """
        repo_dir = context.working_directory / 'repository'

        # Stage all changes including deletions
        await git.add_files(working_directory=repo_dir)

        # Build commit message
        commit_message = _render_value(context, action.commit_message or '')
        body = f'{commit_message}\n\n' if commit_message else ''
        message = (
            f'imbi-automations: {context.workflow.configuration.name} '
            f'- {action.name}\n\n{body}'
            '🤖 Generated with [Imbi Automations]'
            '(https://github.com/AWeber-Imbi/).'
        )
        try:
            commit_sha = await git.commit_changes(
                working_directory=repo_dir,
                message=message,
                user_name=self.configuration.git.user_name,
                user_email=self.configuration.git.user_email,
                trailers=_render_trailers(context, action.trailers),
            )
        except RuntimeError as exc:
            self.logger.error(
                '%s %s git commit failed: %s',
                context.imbi_project.slug,
                action.name,
                exc,
            )
            raise
        else:
            if commit_sha:
                self.logger.info(
                    '%s [%s/%s] %s committed changes: %s',
                    context.imbi_project.slug,
                    context.current_action_index,
                    context.total_actions,
                    action.name,
                    commit_sha,
                )
                return True
            else:
                self.logger.info(
                    '%s [%s/%s] %s no changes to commit',
                    context.imbi_project.slug,
                    context.current_action_index,
                    context.total_actions,
                    action.name,
                )
                return False

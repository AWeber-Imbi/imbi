# Moved from imbi-automations (ADR 0029): not yet clean under the
# repository lint rules.
# ruff: noqa: PLR0911, PLR2004, RET505
"""Workflow execution engine with action orchestration and context management.

The workflow engine runs the actions of one definition for one project:
conditions, clone, primary actions with commits and error handlers, a
pull request or a push, and followup cycles. The broker does each push,
branch delete, and write; the engine holds no credential. A dry run
makes no external write and gives a patch and a diff stat.
"""

import asyncio
import logging
import pathlib
import tempfile
import typing

import httpx
import jinja2

from imbi.swarm import (
    actions,
    claude,
    clients,
    committer,
    condition_checker,
    errors,
    git,
    hooks,
    mixins,
    models,
    prompts,
    tracker,
    workflow_filter,
    workspace,
)

LOGGER = logging.getLogger(__name__)
BASE_PATH = pathlib.Path(__file__).parent

Stage = typing.Literal['primary', 'followup']

# Actions whose egress the runner cannot see (ADR 0029): the engine
# reports the start of each as a possible external write.
POSSIBLE_WRITE_TYPES = frozenset(
    {models.WorkflowActionTypes.shell, models.WorkflowActionTypes.callable}
)
# The error context of an error handler: a workspace archive does not
# keep it, nor a variable whose name starts with "_".
_ERROR_VARIABLES = frozenset(
    {
        'exception',
        'exception_type',
        'failed_action',
        'max_retries',
        'retry_attempt',
    }
)


def _remote_conditions_for_any(
    condition_type: models.WorkflowConditionType,
    conditions: list[models.WorkflowCondition],
) -> list[models.WorkflowCondition]:
    """Return the remote conditions when 'any' mixes remote and local.

    The engine then combines the two phases: a match in one phase is
    enough. Otherwise return an empty list, and each phase decides alone.
    """
    if condition_type != models.WorkflowConditionType.any:
        return []
    remote = [c for c in conditions if condition_checker.is_remote(c)]
    return remote if len(remote) < len(conditions) else []


class WorkflowEngine(mixins.WorkflowLoggerMixin):
    """Workflow engine for running workflow actions."""

    def __init__(
        self,
        config: models.Configuration,
        workflow: models.Workflow,
        verbose: bool = False,
        registry: typing.Any = None,
    ) -> None:
        super().__init__(verbose)
        self.actions = actions.Actions(config, verbose)
        self.committer = committer.Committer(config, verbose)
        self.condition_checker = condition_checker.ConditionChecker(
            config, verbose
        )
        self.configuration = config
        self.github = clients.GitHub.get_instance(config=config)
        self.registry = registry
        self.tracker = tracker.Tracker.get_instance()
        self.workflow = workflow
        self.workflow_filter = workflow_filter.Filter(
            config, workflow, verbose
        )
        self._set_workflow_logger(workflow)

        # Error handler infrastructure
        self.retry_counts: dict[str, int] = {}
        # The last commit the broker accepted in the followup stage
        self.followup_pushed_commit: str | None = None
        # A followup commit that the broker did not accept yet
        self._push_pending = False
        self.error_actions: list[models.WorkflowActions] = []
        self.error_handlers: dict[str, models.WorkflowActions] = {}
        self.global_handlers: list[models.WorkflowActions] = []
        self._build_error_handler_maps()
        #: Where the run failed, when an action failed with no recovery.
        self.resume_point: models.ResumePoint | None = None

        if not self.configuration.claude.enabled and (
            self._needs_claude_code
            or workflow.configuration.github.create_pull_request
        ):
            raise RuntimeError(
                'Workflow requires Claude Code, but it is not enabled'
            )

    async def execute(  # noqa: PLR0913 - keyword-only resume options
        self,
        project: models.ImbiProject,
        github_repository: models.GitHubRepository | None = None,
        clone_url: str | None = None,
        *,
        resume: models.ResumePoint | None = None,
        archive: pathlib.Path | None = None,
        keep_workspace: pathlib.Path | None = None,
    ) -> models.ProjectRunResult:
        """Run the workflow for one project.

        ``clone_url`` overrides the HTTPS clone URL of the repository.
        With ``resume``, the run starts at that point, with no condition
        check: in the workspace of ``archive``, or (a followup re-run,
        with no archive) in a new clone of the pull request branch. When
        an action fails with no recovery and ``keep_workspace`` is set,
        the workspace goes to that archive and ``resume_point`` tells
        where the run failed.

        Raises an exception when an action fails with no handler, and
        ``errors.Cancelled`` or ``errors.BranchConflict``.
        """
        with tempfile.TemporaryDirectory(
            dir=self.configuration.workspace_dir
        ) as working_directory:
            path = pathlib.Path(working_directory)
            variables: dict[str, typing.Any] = {}
            if archive is not None:
                await asyncio.to_thread(workspace.extract, archive, path)
                variables = workspace.read_variables(path)
            context = self._setup_workflow_run(
                project, working_directory, github_repository
            )
            # The skipped actions do not run again to make their
            # variables: they can write to other systems.
            context.variables.update(variables)
            try:
                if resume is None:
                    return await self._execute(context, clone_url)
                return await self._resume(
                    context, resume, clone_url, archive is not None
                )
            except Exception:
                await self._keep(path, keep_workspace, context.variables)
                raise

    async def _keep(
        self,
        directory: pathlib.Path,
        archive: pathlib.Path | None,
        variables: dict[str, typing.Any],
    ) -> None:
        """Archive the workspace of a failed action, with its variables,
        else clear ``resume_point``: a resume needs the archive."""
        if self.resume_point is None or archive is None:
            self.resume_point = None
            return
        kept = {
            name: value
            for name, value in variables.items()
            if not name.startswith('_') and name not in _ERROR_VARIABLES
        }
        try:
            await asyncio.to_thread(workspace.write_variables, directory, kept)
            await asyncio.to_thread(workspace.create, directory, archive)
        except (OSError, workspace.UnsafeArchiveError) as error:
            self.logger.warning('No workspace archive: %s', error)
            self.resume_point = None

    async def _execute(
        self, context: models.WorkflowContext, clone_url: str | None
    ) -> models.ProjectRunResult:
        condition_type = self.workflow.configuration.condition_type
        conditions = self.workflow.configuration.conditions
        # Under 'any', a remote match is enough: no local check after it
        remote_matched = False
        if remote := _remote_conditions_for_any(condition_type, conditions):
            remote_matched = await self.condition_checker.check_remote(
                context, condition_type, remote
            )
        elif not await self.condition_checker.check_remote(
            context, condition_type, conditions
        ):
            self.logger.info(
                '%s remote workflow conditions not met',
                context.imbi_project.slug,
            )
            self.tracker.incr('workflow_remote_conditions_not_met')
            return models.ProjectRunResult(
                state=models.ProjectRunState.skipped
            )

        if self.workflow.configuration.git.clone:
            await self._clone(
                context,
                clone_url,
                self.workflow.configuration.git.starting_branch,
            )

        if not remote_matched and not self.condition_checker.check(
            context, condition_type, conditions
        ):
            self.tracker.incr('workflow_conditions_not_met')
            self.logger.info(
                '%s workflow conditions not met', context.imbi_project.slug
            )
            return models.ProjectRunResult(
                state=models.ProjectRunState.skipped
            )

        return await self._run_stages(context)

    async def _clone(
        self,
        context: models.WorkflowContext,
        clone_url: str | None,
        branch: str | None,
    ) -> None:
        context.starting_commit = await git.clone_repository(
            context.working_directory,
            clone_url or self._git_clone_url(context.github_repository),
            branch,
            self.workflow.configuration.git.depth,
            local_mirror=bool(clone_url and clone_url.startswith('file://')),
        )
        self.tracker.incr('repositories_cloned')

    def _stage(
        self, stage: models.WorkflowActionStage
    ) -> list[tuple[int, models.WorkflowActions]]:
        return [
            (i, a)
            for i, a in enumerate(self.workflow.configuration.actions)
            if a.stage == stage
        ]

    async def _resume(
        self,
        context: models.WorkflowContext,
        point: models.ResumePoint,
        clone_url: str | None,
        archived: bool,
    ) -> models.ProjectRunResult:
        """Continue a run at ``point``. Only a followup stage can start
        with no archive: in a new clone of its pull request branch."""
        if not archived and (
            point.stage != 'followup' or point.pull_request_number is None
        ):
            raise ValueError('Only a followup re-run starts with no archive')
        context.starting_commit = point.starting_commit
        context.has_repository_changes = point.has_repository_changes
        self.logger.info(
            '%s resuming the %s stage at action %s',
            context.imbi_project.slug,
            point.stage,
            point.action_name or point.action_index,
        )
        if point.stage == 'primary':
            return await self._run_stages(context, point.action_index)
        result = models.ProjectRunResult(
            state=models.ProjectRunState.succeeded,
            outcome=models.ProjectRunOutcome.no_change,
        )
        if archived:
            # Until the followup actions start, a failure (for example,
            # of the pull request lookup or of the pending push) keeps
            # this point and the workspace. A re-run has no archive.
            self.resume_point = point
        if point.pull_request_number is not None:
            if not context.github_repository:
                raise ValueError('No GitHub repository in workflow context')
            org, repo = context.github_repository.full_name.split('/', 1)
            pr = await self.github.get_pull_request(
                org, repo, point.pull_request_number
            )
            context.pull_request = pr
            context.pr_branch = pr.head['ref']
            result.outcome = models.ProjectRunOutcome.pull_request
            result.pull_request_url = pr.html_url
            result.pull_request_number = pr.number
        if not archived:
            await self._clone(context, clone_url, context.pr_branch)
        followup_actions = self._stage(models.WorkflowActionStage.followup)
        if self.configuration.dry_run:
            return await self._dry_run_result(context, followup_actions)
        if archived and point.push_pending:
            # The archive has a followup commit that the broker did not
            # accept, so push it before the next action runs.
            await self._push_followup(context)
        self.resume_point = None
        # A resume in the archive starts at the failed action (or after
        # an action whose push failed), so an earlier action does not
        # write again. A re-run starts at the first action.
        return await self._followup(
            context,
            followup_actions,
            result,
            point.action_index if archived else 0,
            archived and point.cycle_committed,
        )

    async def _run_stages(
        self, context: models.WorkflowContext, start: int = 0
    ) -> models.ProjectRunResult:
        """Run the primary actions from the index ``start``, push or open
        the pull request, then run the followup stage."""
        primary_actions = self._stage(models.WorkflowActionStage.primary)
        followup_actions = self._stage(models.WorkflowActionStage.followup)
        context.total_actions = len(primary_actions)

        await self._run_actions(
            context,
            [(i, a) for i, a in primary_actions if i >= start],
            'primary',
        )

        if self.configuration.dry_run:
            return await self._dry_run_result(context, followup_actions)

        result = models.ProjectRunResult(
            state=models.ProjectRunState.succeeded,
            outcome=models.ProjectRunOutcome.no_change,
        )
        if context.has_repository_changes:
            if (
                self.workflow.configuration.github.create_pull_request
                and self.configuration.claude.enabled
            ):
                pr, branch_name = await self._create_pull_request(context)
                context.pull_request = pr
                context.pr_branch = branch_name
                self.tracker.incr('pull_requests_created')
                result.outcome = models.ProjectRunOutcome.pull_request
                result.pull_request_url = pr.html_url
                result.pull_request_number = pr.number
            else:
                result.outcome = models.ProjectRunOutcome.pushed
                result.pushed_commit = await self._push(
                    context, self._default_branch(context)
                )
        else:
            self.logger.debug(
                '%s no repository changes to push or create PR',
                context.imbi_project.slug,
            )
        return await self._followup(context, followup_actions, result)

    async def _followup(
        self,
        context: models.WorkflowContext,
        followup_actions: list[tuple[int, models.WorkflowActions]],
        result: models.ProjectRunResult,
        start: int = 0,
        committed: bool = False,
    ) -> models.ProjectRunResult:
        if followup_actions:
            await self._execute_followup_stage(
                context, followup_actions, start, committed
            )
            # Followup commits are pushed as they are made; report only
            # a commit that the broker accepted
            if (
                self.followup_pushed_commit
                and result.outcome != models.ProjectRunOutcome.pull_request
            ):
                result.outcome = models.ProjectRunOutcome.pushed
                result.pushed_commit = self.followup_pushed_commit
        return result

    async def _dry_run_result(
        self,
        context: models.WorkflowContext,
        followup_actions: list[tuple[int, models.WorkflowActions]],
    ) -> models.ProjectRunResult:
        """Return the patch and diff stat; skip the followup stage.

        A dry run opens no pull request, so the followup stage, which
        reads it, does not run.
        """
        for _idx, action in followup_actions:
            await hooks.emit(
                models.ProjectEventKind.action_finished,
                action.name,
                'followup',
                result=models.ActionResult.skipped_in_dry_run,
            )
        patch = diff_stat = ''
        if self.workflow.configuration.git.clone:
            patch, diff_stat = await git.diff_since(
                context.working_directory / 'repository',
                context.starting_commit,
            )
        return models.ProjectRunResult(
            state=models.ProjectRunState.succeeded,
            outcome=models.ProjectRunOutcome.dry_run,
            patch=patch,
            diff_stat=diff_stat,
        )

    def _default_branch(self, context: models.WorkflowContext) -> str:
        if not context.github_repository:
            raise ValueError('No GitHub repository in workflow context')
        return context.github_repository.default_branch

    async def _push(self, context: models.WorkflowContext, branch: str) -> str:
        """Ask the broker to push HEAD to ``branch``; return the commit."""
        await hooks.check_cancel('push')
        repository = context.working_directory / 'repository'
        commit = await git.get_head_commit(repository)
        # The broker reports the push as an external write.
        await self.configuration.broker.push(repository, branch, commit)
        return commit

    async def _create_pull_request(
        self, context: models.WorkflowContext
    ) -> tuple[models.GitHubPullRequest, str]:
        """Push a branch and open a pull request, or reuse an open one.

        Returns:
            Tuple of (GitHubPullRequest, branch_name)

        """
        repository_dir = context.working_directory / 'repository'
        branch_name = f'imbi-automations/{context.workflow.slug}'
        base_branch = self._default_branch(context)

        if context.workflow.configuration.github.replace_branch:
            self.logger.info(
                'Deleting remote branch %s if exists for %s '
                '(replace_branch=True)',
                branch_name,
                context.imbi_project.slug,
            )
            await hooks.check_cancel('branch delete')
            await self.configuration.broker.delete_branch(branch_name)

        self.logger.info(
            'Creating pull request branch: %s for %s',
            branch_name,
            context.imbi_project.slug,
        )
        await git.create_branch(
            working_directory=repository_dir,
            branch_name=branch_name,
            checkout=True,
        )
        await self._push(context, branch_name)

        summary = await git.get_commits_since(
            working_directory=repository_dir,
            starting_commit=context.starting_commit,
        )
        self.logger.debug(
            '%s %i commits made in workflow',
            context.imbi_project.slug,
            len(summary.commits),
        )
        prompt = prompts.render(
            context,
            BASE_PATH / 'prompts' / 'pull-request-summary.md.j2',
            summary=summary.model_dump_json(indent=2),
        )
        client = claude.Claude(self.configuration, context, self.verbose)
        body = await client.anthropic_query(prompt)

        await hooks.check_cancel('pull request')
        name = context.workflow.configuration.name
        try:
            pr = await self.github.create_pull_request(
                context=context,
                title=f'imbi-automations: {name}',
                body=body,
                head_branch=branch_name,
                base_branch=base_branch,
            )
        except httpx.HTTPStatusError as exc:
            # A second attempt finds the pull request of the first one.
            if exc.response.status_code != 422:
                raise
            existing = await self._open_pull_request(context, branch_name)
            if existing is None:
                raise
            pr = existing
        await hooks.emit(
            models.ProjectEventKind.pull_request,
            url=pr.html_url,
            number=pr.number,
        )
        self.logger.info(
            'Pull request for %s: %s', context.imbi_project.slug, pr.html_url
        )
        return pr, branch_name

    async def _open_pull_request(
        self, context: models.WorkflowContext, branch_name: str
    ) -> models.GitHubPullRequest | None:
        """Return the open pull request of ``branch_name``, if any."""
        if not context.github_repository:
            return None
        owner = context.github_repository.owner.login
        pulls = await self.github.list_pull_requests(
            owner,
            context.github_repository.name,
            state='open',
            head=f'{owner}:{branch_name}',
        )
        return pulls[0] if pulls else None

    async def _run_actions(
        self,
        context: models.WorkflowContext,
        stage_actions: list[tuple[int, models.WorkflowActions]],
        stage: Stage,
        made_commits: bool = False,
    ) -> bool:
        """Run the actions of one stage, with error recovery.

        In the followup stage, each commit is pushed to the pull request
        branch, or to the default branch. ``made_commits`` is True when
        the actions continue a followup cycle that made a commit.

        Returns:
            True if an action made a commit, or ``made_commits``

        """
        list_idx = 0
        while list_idx < len(stage_actions):
            idx, action = stage_actions[list_idx]
            context.current_action_index = idx + 1
            # After its commit, only the push of an action can fail: a
            # resume then does not run the action again.
            committed = False
            try:
                executed = await self._execute_action(context, action, stage)
                if executed:
                    self.tracker.incr(f'{stage}_actions_executed')
                    self.tracker.incr(
                        f'{stage}_actions_executed_{action.type}'
                    )
                    if action.committable and await self._commit(
                        context, action
                    ):
                        # Record the commit before the report can fail.
                        made_commits = committed = True
                        if stage == 'followup':
                            self._push_pending = True
                        await self._report_commit(context, action, stage)
                        if stage == 'followup':
                            await self._push_followup(context)
                            self.tracker.incr('followup_commits')
                self.retry_counts.pop(action.name, None)
                list_idx += 1
            except (errors.Cancelled, errors.BranchConflict):
                raise
            except Exception as exc:
                if action.ignore_errors:
                    self.logger.warning(
                        '%s %s action "%s" failed but ignore_errors=True',
                        context.imbi_project.slug,
                        stage,
                        action.name,
                    )
                    list_idx += 1
                    continue
                resume_at = idx + 1 if committed else idx
                handler = self._find_error_handler(context, action, stage, exc)
                if not handler:
                    self.logger.debug(
                        '%s error in %s action "%s": %s',
                        context.imbi_project.slug,
                        stage,
                        action.name,
                        exc,
                    )
                    exc.add_note(f'Raised by {stage} action "{action.name}"')
                    self._failed_at(
                        context, stage, resume_at, action, made_commits
                    )
                    raise
                result = await self._execute_error_recovery(
                    context, action, handler, exc, stage
                )
                if result == 'failed':
                    self._failed_at(
                        context, stage, resume_at, action, made_commits
                    )
                    raise RuntimeError(
                        f'Error handler "{handler.name}" failed '
                        f'for action "{action.name}"'
                    ) from exc
                if result == 'skip':
                    list_idx += 1
        return made_commits

    def _failed_at(
        self,
        context: models.WorkflowContext,
        stage: Stage,
        idx: int,
        action: models.WorkflowActions,
        made_commits: bool,
    ) -> None:
        self.resume_point = models.ResumePoint(
            stage=stage,
            action_index=idx,
            action_name=action.name,
            starting_commit=context.starting_commit,
            has_repository_changes=context.has_repository_changes,
            pull_request_number=(
                context.pull_request.number if context.pull_request else None
            ),
            push_pending=self._push_pending,
            cycle_committed=stage == 'followup' and made_commits,
        )

    async def _push_followup(self, context: models.WorkflowContext) -> None:
        """Push a followup commit to the pull request branch, or to the
        default branch."""
        self.followup_pushed_commit = await self._push(
            context, context.pr_branch or self._default_branch(context)
        )
        self._push_pending = False

    async def _commit(
        self,
        context: models.WorkflowContext,
        action: models.WorkflowActions,
    ) -> bool:
        """Commit the changes of an action."""
        await hooks.check_cancel(f'commit of "{action.name}"')
        if not await self.committer.commit(context, action):
            return False
        context.has_repository_changes = True
        self.tracker.incr('actions_committed')
        return True

    async def _report_commit(
        self,
        context: models.WorkflowContext,
        action: models.WorkflowActions,
        stage: Stage,
    ) -> None:
        """Report the commit of an action."""
        await hooks.emit(
            models.ProjectEventKind.commit,
            action.name,
            stage,
            commit=await git.get_head_commit(
                context.working_directory / 'repository'
            ),
        )

    async def _execute_followup_stage(
        self,
        context: models.WorkflowContext,
        followup_actions: list[tuple[int, models.WorkflowActions]],
        start: int = 0,
        committed: bool = False,
    ) -> None:
        """Execute followup stage actions with commit cycling.

        Followup actions can make commits. After each commit cycle completes,
        if any commits were made, the followup stage restarts to allow
        monitoring of the new changes. The first cycle starts at the
        action index ``start``; each next cycle starts at the first
        action. ``committed`` is True when the first cycle continues a
        cycle that made a commit.

        Raises:
            RuntimeError: If max_followup_cycles reached without success

        """
        max_cycles = self.workflow.configuration.max_followup_cycles

        for cycle in range(1, max_cycles + 1):
            await hooks.check_cancel(f'followup cycle {cycle}')
            await hooks.emit(
                models.ProjectEventKind.followup_cycle,
                stage='followup',
                cycle=cycle,
            )
            self.logger.info(
                '%s followup stage cycle %d/%d',
                context.imbi_project.slug,
                cycle,
                max_cycles,
            )
            if not await self._run_actions(
                context,
                [(i, a) for i, a in followup_actions if i >= start],
                'followup',
                committed,
            ):
                self.logger.info(
                    '%s followup stage completed (no commits in cycle %d)',
                    context.imbi_project.slug,
                    cycle,
                )
                return
            start, committed = 0, False

            # Refresh PR status for next cycle (if PR exists)
            if context.pull_request:
                context.pull_request = await self._refresh_pr_status(context)

        raise RuntimeError(
            f'Followup stage reached max cycles ({max_cycles}) for '
            f'{context.imbi_project.slug}'
        )

    async def _refresh_pr_status(
        self, context: models.WorkflowContext
    ) -> models.GitHubPullRequest | None:
        """Refresh PR status from GitHub API.

        Called between followup cycles to get updated check status,
        comments, reviews, etc.

        """
        if not context.pull_request or not context.github_repository:
            return None

        org, repo = context.github_repository.full_name.split('/', 1)
        return await self.github.get_pull_request(
            org, repo, context.pull_request.number
        )

    async def _execute_action(
        self,
        context: models.WorkflowContext,
        action: models.WorkflowActions,
        stage: str,
    ) -> bool:
        """Execute an action and report it.

        Returns:
            True if action was executed, False if skipped

        """
        await hooks.check_cancel(f'action "{action.name}"')
        await hooks.emit(
            models.ProjectEventKind.action_started, action.name, stage
        )
        writes = hooks.write_count()
        try:
            executed = await self._run_action(context, action, stage)
        except errors.SkippedInDryRun as exc:
            self.logger.info(
                '%s skipped %s in a dry run: %s',
                context.imbi_project.slug,
                action.name,
                exc,
            )
            await hooks.emit(
                models.ProjectEventKind.action_finished,
                action.name,
                stage,
                result=models.ActionResult.skipped_in_dry_run,
                detail=str(exc),
            )
            return False
        except Exception as exc:
            await hooks.emit(
                models.ProjectEventKind.action_finished,
                action.name,
                stage,
                result=models.ActionResult.failed,
                detail=str(exc),
            )
            raise
        if not executed:
            result = models.ActionResult.skipped
        elif self.configuration.dry_run and hooks.write_count() > writes:
            result = models.ActionResult.would_write
        else:
            result = models.ActionResult.executed
        await hooks.emit(
            models.ProjectEventKind.action_finished,
            action.name,
            stage,
            result=result,
        )
        return executed

    async def _run_action(
        self,
        context: models.WorkflowContext,
        action: models.WorkflowActions,
        stage: str,
    ) -> bool:
        """Check the filter and conditions of an action, then run it.

        Returns:
            True if action was executed, False if skipped

        """
        if action.filter and not await self.workflow_filter.filter_project(
            context.imbi_project, action.filter
        ):
            self.logger.debug(
                '%s skipping %s due to action filter',
                context.imbi_project.slug,
                action.name,
            )
            self.tracker.incr('actions_filter_skipped')
            self.tracker.incr(f'actions_filter_skipped_{action.type}')
            return False

        remote = _remote_conditions_for_any(
            action.condition_type, action.conditions
        )
        if remote:
            # Under 'any', a match in either phase runs the action
            matched = self.condition_checker.check(
                context, action.condition_type, action.conditions
            ) or await self.condition_checker.check_remote(
                context, action.condition_type, remote
            )
        else:
            matched = self.condition_checker.check(
                context, action.condition_type, action.conditions
            )
        if not matched:
            self.tracker.incr('actions_condition_skipped')
            self.tracker.incr(f'actions_condition_skipped_{action.type}')
            self.logger.debug(
                '%s skipping %s due to failed condition check',
                context.imbi_project.slug,
                action.name,
            )
            return False
        elif not remote and not await self.condition_checker.check_remote(
            context, action.condition_type, action.conditions
        ):
            self.tracker.incr('actions_remote_condition_skipped')
            self.tracker.incr(
                f'actions_remote_condition_skipped_{action.type}'
            )
            self.logger.info(
                'Skipping action %s due to failed condition check', action.name
            )
            return False
        if action.type in POSSIBLE_WRITE_TYPES:
            await hooks.emit(
                models.ProjectEventKind.possible_external_write,
                action.name,
                stage,
                type=action.type,
            )
        await self.actions.execute(context, action)
        return True

    def _build_error_handler_maps(self) -> None:
        """Build lookup structures for error handlers."""
        # Separate error actions from regular actions
        self.error_actions = [
            a
            for a in self.workflow.configuration.actions
            if a.stage == models.WorkflowActionStage.on_error
        ]

        # Build map: action_name → error_action
        for action in self.workflow.configuration.actions:
            if action.on_error:
                handler = next(
                    a for a in self.error_actions if a.name == action.on_error
                )
                self.error_handlers[action.name] = handler

        # Store global handlers separately
        self.global_handlers = [
            a for a in self.error_actions if a.error_filter is not None
        ]

    def _find_error_handler(
        self,
        context: models.WorkflowContext,
        failed_action: models.WorkflowActions,
        stage_name: str,
        exception: Exception,
    ) -> models.WorkflowActions | None:
        """Find error handler for failed action.

        Priority:
        1. Action-specific handler (on_error field)
        2. Global handler matching filters

        Args:
            failed_action: The action that failed
            stage_name: Current stage name
            exception: The exception that was raised

        Returns:
            Error handler action if found, None otherwise

        """
        # Priority 1: Check action's on_error
        if failed_action.name in self.error_handlers:
            return self.error_handlers[failed_action.name]

        # Priority 2: Check global handlers
        for handler in self.global_handlers:
            if self._matches_error_filter(
                context,
                handler.error_filter,
                failed_action,
                stage_name,
                exception,
            ):
                return handler

        return None

    def _matches_error_filter(
        self,
        context: models.WorkflowContext,
        error_filter: models.ErrorFilter | None,
        failed_action: models.WorkflowActions,
        stage_name: str,
        exception: Exception,
    ) -> bool:
        """Check if error filter matches the failed action.

        Args:
            error_filter: The filter to check
            failed_action: The action that failed
            stage_name: Current stage name
            exception: The exception that was raised

        Returns:
            True if filter matches, False otherwise

        """
        if error_filter is None:
            return False

        # Check action types
        if (
            error_filter.action_types
            and failed_action.type not in error_filter.action_types
        ):
            return False

        # Check action names
        if (
            error_filter.action_names
            and failed_action.name not in error_filter.action_names
        ):
            return False

        # Check stages
        if error_filter.stages:
            # Convert stage_name to WorkflowActionStage
            try:
                current_stage = models.WorkflowActionStage(stage_name)
            except ValueError:
                return False

            if current_stage not in error_filter.stages:
                return False

        # Check exception types
        if error_filter.exception_types:
            exc_type = type(exception).__name__
            if exc_type not in error_filter.exception_types:
                return False

        # Check exception message contains text
        if error_filter.exception_message_contains:
            exc_message = str(exception)
            if error_filter.exception_message_contains not in exc_message:
                return False

        # A Jinja2 template, true as for a ``when`` condition. It can use
        # failed_action, exception, and exception_type.
        if error_filter.condition:
            try:
                rendered = prompts.render(
                    context,
                    template=error_filter.condition,
                    failed_action=failed_action,
                    exception=str(exception),
                    exception_type=type(exception).__name__,
                )
            except (ValueError, TypeError, jinja2.TemplateError) as exc:
                self.logger.warning('error_filter condition failed: %s', exc)
                return False
            return condition_checker.is_true(rendered)

        return True

    async def _execute_error_recovery(
        self,
        context: models.WorkflowContext,
        failed_action: models.WorkflowActions,
        handler: models.WorkflowActions,
        exception: Exception,
        stage_name: str,
    ) -> typing.Literal['retry', 'skip', 'failed']:
        """Execute error recovery action.

        Args:
            context: Workflow execution context
            failed_action: The action that failed
            handler: The error handler action to execute
            exception: The exception that was raised
            stage_name: Current stage name

        Returns:
            'retry': Retry the failed action
            'skip': Skip to next action
            'failed': Handler itself failed

        """
        result = await self._recover(
            context, failed_action, handler, exception, stage_name
        )
        await hooks.emit(
            models.ProjectEventKind.error_handler,
            failed_action.name,
            stage_name,
            handler=handler.name,
            result=result,
        )
        return result

    async def _recover(
        self,
        context: models.WorkflowContext,
        failed_action: models.WorkflowActions,
        handler: models.WorkflowActions,
        exception: Exception,
        stage_name: str,
    ) -> typing.Literal['retry', 'skip', 'failed']:
        self.logger.info(
            '%s executing error handler "%s" for "%s"',
            context.imbi_project.slug,
            handler.name,
            failed_action.name,
        )

        # Track error handler invocation
        self.tracker.incr('error_handlers_invoked')
        self.tracker.incr(f'error_handler_invoked_{handler.name}')

        # Check retry limit
        retry_count = self.retry_counts.get(failed_action.name, 0)
        if (
            handler.recovery_behavior == models.ErrorRecoveryBehavior.retry
            and retry_count >= handler.max_retry_attempts
        ):
            self.logger.error(
                '%s max retries (%d) exceeded for "%s"',
                context.imbi_project.slug,
                handler.max_retry_attempts,
                failed_action.name,
            )
            return 'failed'

        # Add error context to template variables
        context.variables.update(
            {
                'failed_action': failed_action,
                'exception': str(exception),
                'exception_type': type(exception).__name__,
                'retry_attempt': retry_count + 1,
                'max_retries': handler.max_retry_attempts,
            }
        )

        try:
            executed = await self._execute_action(context, handler, stage_name)
        except (errors.Cancelled, errors.BranchConflict):
            raise
        except Exception as handler_exc:  # noqa: BLE001
            self.logger.error(
                '%s error handler "%s" failed: %s',
                context.imbi_project.slug,
                handler.name,
                handler_exc,
            )
            self.tracker.incr('error_handlers_failed')
            self.tracker.incr(f'error_handler_failed_{handler.name}')
            return 'failed'
        if not executed:
            self.logger.error(
                '%s error handler "%s" was skipped; no recovery',
                context.imbi_project.slug,
                handler.name,
            )
            return 'failed'

        self.logger.info(
            '%s error handler "%s" succeeded',
            context.imbi_project.slug,
            handler.name,
        )
        self.tracker.incr('error_handlers_succeeded')
        self.tracker.incr(f'error_handler_succeeded_{handler.name}')

        if handler.recovery_behavior == models.ErrorRecoveryBehavior.retry:
            self.retry_counts[failed_action.name] = retry_count + 1
            self.logger.info(
                '%s retrying "%s" (attempt %d/%d)',
                context.imbi_project.slug,
                failed_action.name,
                retry_count + 2,
                handler.max_retry_attempts + 1,
            )
            return 'retry'
        if handler.recovery_behavior == models.ErrorRecoveryBehavior.skip:
            self.retry_counts.pop(failed_action.name, None)
            self.logger.info(
                '%s skipping to next action after recovery',
                context.imbi_project.slug,
            )
            return 'skip'
        self.logger.info(
            '%s cleanup handler completed, failing workflow',
            context.imbi_project.slug,
        )
        return 'failed'

    @staticmethod
    def _git_clone_url(
        github_repository: models.GitHubRepository | None = None,
    ) -> str:
        """Return the HTTPS clone URL. There is no SSH clone."""
        if github_repository:
            return github_repository.clone_url
        raise ValueError('No repository provided')

    @property
    def _needs_claude_code(self) -> bool:
        """Will return True if any action requires Claude Code."""
        return any(
            action.type == models.WorkflowActionTypes.claude
            for action in self.workflow.configuration.actions
        )

    def _setup_workflow_run(
        self,
        project: models.ImbiProject,
        working_directory: str,
        github_repository: models.GitHubRepository | None = None,
    ) -> models.WorkflowContext:
        path = pathlib.Path(working_directory)

        # Create the symlink of the workflow to the working directory
        workflow_path = path / 'workflow'
        workflow_path.symlink_to(self.workflow.path.resolve())
        if not workflow_path.is_symlink():
            raise RuntimeError(
                f'Unable to create symlink for workflow: {workflow_path}'
            )

        # Ensure the extracted and repository directories exist
        (path / 'extracted').mkdir(exist_ok=True)
        (path / 'repository').mkdir(exist_ok=True)

        return models.WorkflowContext(
            workflow=self.workflow,
            github_repository=github_repository,
            imbi_project=project,
            starting_commit=None,
            working_directory=path,
            registry=self.registry,
        )

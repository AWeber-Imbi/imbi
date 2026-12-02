"""The entry points of the engine for the swarm runner and planner.

``select`` finds the projects that a definition applies to. ``run_project``
runs the definition for one project and returns a structured result.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import pathlib
import typing

from imbi.swarm import (
    clients,
    condition_checker,
    errors,
    hooks,
    imc,
    models,
    workflow_engine,
    workflow_filter,
)

if typing.TYPE_CHECKING:
    import collections.abc

LOGGER = logging.getLogger(__name__)

# The clients are one instance for each class in the process, and each
# operation closes them when it ends. So a process runs one operation
# (one selection or one project run) at a time: the harness runs one
# run per pod.
_active_runs: set[str] = set()


@contextlib.asynccontextmanager
async def _exclusive(name: str) -> collections.abc.AsyncGenerator[None]:
    """Hold the operation guard, and close the clients at the end.

    Raises:
        RuntimeError: If an operation is active in this process

    """
    if _active_runs:
        raise RuntimeError('A selection or run is active in this process')
    _active_runs.add(name)
    try:
        yield
    finally:
        try:
            await clients.HTTPClient.aclose()
        finally:
            _active_runs.discard(name)


def github_repository_url(value: str, default_host: str) -> str:
    """Canonicalize a repository reference to ``https://host/owner/repo``.

    Accepts ``https://host/owner/repo``, ``host/owner/repo``, and
    ``owner/repo``. The result is lowercased and a trailing ``.git`` is
    dropped.

    Raises:
        ValueError: If ``value`` does not contain an owner and repository

    """
    stripped, has_scheme = clients.imbi.URL_SCHEME_PATTERN.subn(
        '', value.strip()
    )
    segments = [segment for segment in stripped.split('/') if segment]
    match segments:
        case [host, owner, repo, *_]:
            segments = [host, owner, repo]
        case [owner, repo] if not has_scheme:
            segments = [default_host, owner, repo]
        case _:
            raise ValueError(
                f'Invalid GitHub repository {value!r}: expected '
                'https://host/owner/repo or owner/repo'
            )
    normalized = clients.imbi.normalize_repository_url('/'.join(segments))
    return f'https://{normalized}'


async def select(  # noqa: PLR0913 - keyword-only target options
    workflow: models.Workflow,
    configuration: models.Configuration,
    *,
    project_ids: collections.abc.Sequence[str] = (),
    project_type: str | None = None,
    all_projects: bool = False,
    github_repository: str | None = None,
    include_archived: bool = False,
    max_concurrency: int = 5,
    on_candidates: collections.abc.Callable[
        [list[models.ImbiProject]], collections.abc.Awaitable[None]
    ]
    | None = None,
) -> models.Selection:
    """Return the candidates of one target, and which of them to run.

    Give exactly one target: ``project_ids``, ``project_type``,
    ``all_projects``, or ``github_repository``. The definition filter
    applies to ``project_type`` and ``all_projects`` only; a target that
    names projects selects them as given. ``on_candidates`` gets the
    candidates before the GitHub checks start, so that the caller can
    refuse a list that is too large; an exception from it stops the
    selection.

    Raises:
        ValueError: If not exactly one target is given, a project id or
            repository is not found, or ``max_concurrency`` is less than 1
        RuntimeError: If the filter or the project type has a value that
            the organization does not have, or an operation is active in
            this process

    """
    if max_concurrency < 1:
        raise ValueError('max_concurrency must be 1 or more')
    targets = [
        bool(project_ids),
        project_type is not None,
        all_projects,
        github_repository is not None,
    ]
    if sum(targets) != 1:
        raise ValueError('Give exactly one target')
    async with _exclusive('select'):
        registry = await _registry(configuration)
        _validate_filter(workflow, registry)
        if project_type is not None and (
            project_type not in registry.project_type_slugs
        ):
            raise RuntimeError(f'Invalid project type slug `{project_type}`')
        candidates = await _candidates(
            configuration,
            project_ids,
            project_type,
            github_repository,
            include_archived,
        )
        if on_candidates is not None:
            await on_candidates(candidates)
        selector = _Selector(
            workflow,
            configuration,
            registry,
            apply_filter=project_type is not None or all_projects,
        )
        semaphore = asyncio.Semaphore(max_concurrency)

        async def check(
            project: models.ImbiProject,
        ) -> models.NotSelected | None:
            async with semaphore:
                return await selector.check(project)

        results = await asyncio.gather(*[check(p) for p in candidates])
    selection = models.Selection(candidates=candidates)
    for project, result in zip(candidates, results, strict=True):
        if result is None:
            selection.selected.append(project)
        else:
            selection.not_selected.append(result)
    return selection


async def _candidates(
    configuration: models.Configuration,
    project_ids: collections.abc.Sequence[str],
    project_type: str | None,
    github_repository: str | None,
    include_archived: bool,
) -> list[models.ImbiProject]:
    """Return the projects of the one target that ``select`` was given."""
    imbi = clients.Imbi.get_instance(config=configuration)
    if project_ids:
        candidates = []
        for project_id in dict.fromkeys(project_ids):
            project = await imbi.get_project(project_id)
            if project is None:
                raise ValueError(f'Project {project_id} not found')
            candidates.append(project)
        return candidates
    if project_type is not None:
        return await imbi.get_projects_by_type(
            project_type, include_archived=include_archived
        )
    if github_repository is None:
        return await imbi.get_projects(include_archived=include_archived)
    url = github_repository_url(github_repository, configuration.github.host)
    candidates = await imbi.search_projects_by_github_url(
        url, include_archived=include_archived
    )
    if not candidates:
        raise ValueError(f'No Imbi project links to {url}')
    return candidates


async def run_project(  # noqa: PLR0913 - keyword-only callbacks
    workflow: models.Workflow,
    configuration: models.Configuration,
    project_id: str,
    *,
    clone_url: str | None = None,
    reporter: hooks.Reporter | None = None,
    cancel_check: hooks.CancelCheck | None = None,
    on_message: hooks.MessageHook | None = None,
    resume: models.ResumePoint | None = None,
    archive: pathlib.Path | None = None,
    keep_workspace: pathlib.Path | None = None,
) -> models.ProjectRunResult:
    """Run the definition for one project.

    ``clone_url`` overrides the clone URL of the repository (for example,
    a mirror of the runner). ``reporter`` gets each ``ProjectEvent``.
    ``cancel_check`` is called before each action, commit, push, pull
    request, and followup cycle; when it returns True, the run stops
    with the ``cancelled`` state. ``on_message`` gets each message of the
    Claude sessions of the run.

    ``resume`` starts the run at a point of an earlier run, with no
    condition check: in the workspace of ``archive`` (made by an earlier
    run with ``keep_workspace``), or, for the followup stage only, in a
    new clone of the pull request branch. With ``keep_workspace``, a run
    that fails in an action writes its workspace to that archive, and
    its result has the ``resume`` point.

    This function does not raise for a failure of the run: the result
    has the ``failed`` state and the error.

    Raises:
        RuntimeError: If a selection or run is active in this process

    """
    async with _exclusive(project_id):
        return await _run_project(
            workflow,
            configuration,
            project_id,
            clone_url,
            hooks.Session(reporter, cancel_check, on_message),
            resume=resume,
            archive=archive,
            keep_workspace=keep_workspace,
        )


async def _run_project(  # noqa: PLR0913 - keyword-only resume options
    workflow: models.Workflow,
    configuration: models.Configuration,
    project_id: str,
    clone_url: str | None,
    session: hooks.Session,
    *,
    resume: models.ResumePoint | None,
    archive: pathlib.Path | None,
    keep_workspace: pathlib.Path | None,
) -> models.ProjectRunResult:
    token = hooks.session.set(session)
    engine: workflow_engine.WorkflowEngine | None = None
    try:
        imbi = clients.Imbi.get_instance(config=configuration)
        project = await imbi.get_project(project_id)
        if project is None:
            raise ValueError(f'Project {project_id} not found')  # noqa: TRY301
        github = clients.GitHub.get_instance(config=configuration)
        repository = await github.get_repository(project)
        engine = workflow_engine.WorkflowEngine(
            configuration, workflow, registry=await _registry(configuration)
        )
        return await engine.execute(
            project,
            repository,
            clone_url,
            resume=resume,
            archive=archive,
            keep_workspace=keep_workspace,
        )
    except errors.Cancelled as error:
        return models.ProjectRunResult(
            state=models.ProjectRunState.cancelled, error=str(error)
        )
    except errors.BranchConflict as error:
        return models.ProjectRunResult(
            state=models.ProjectRunState.conflict, error=str(error)
        )
    except Exception as error:
        LOGGER.exception('Run of project %s failed', project_id)
        return models.ProjectRunResult(
            state=models.ProjectRunState.failed,
            error=f'{type(error).__name__}: {error}',
            resume=engine.resume_point if engine else None,
        )
    finally:
        hooks.session.reset(token)


async def _registry(
    configuration: models.Configuration,
) -> imc.ImbiMetadataCache:
    registry = imc.ImbiMetadataCache()
    await registry.refresh_from_cache(
        configuration.cache_dir / 'metadata.json', configuration
    )
    return registry


def _validate_filter(
    workflow: models.Workflow, registry: imc.ImbiMetadataCache
) -> None:
    """Raise a RuntimeError if a filter value is not in the organization."""
    workflow_filter_ = workflow.configuration.filter
    if not workflow_filter_:
        return
    for name in workflow_filter_.project_facts:
        if not name or not name.replace('_', '').isalnum():
            raise RuntimeError(
                f'Invalid project attribute name "{name}": expected '
                'a snake_case identifier'
            )
    for field, values, expected in (
        (
            'environment',
            workflow_filter_.project_environments,
            registry.environments,
        ),
        (
            'project type',
            set(workflow_filter_.project_types),
            registry.project_types,
        ),
    ):
        if missing := set(values) - expected:
            raise RuntimeError(
                f'{", ".join(sorted(missing))}: not a valid {field}'
            )


class _Selector:
    """Finds why a definition does not select a project, if it does not."""

    def __init__(
        self,
        workflow: models.Workflow,
        configuration: models.Configuration,
        registry: imc.ImbiMetadataCache,
        apply_filter: bool,
    ) -> None:
        self.workflow = workflow
        self.registry = registry
        self.apply_filter = apply_filter
        self.filter = workflow_filter.Filter(configuration, workflow, False)
        self.conditions = condition_checker.ConditionChecker(
            configuration, False
        )
        self.github = clients.GitHub.get_instance(config=configuration)

    async def check(
        self, project: models.ImbiProject
    ) -> models.NotSelected | None:
        try:
            reason = await self._reason(project)
        except errors.GitHubNotFoundError as error:
            return models.NotSelected(
                project=project,
                reason=models.NotSelectedReason.repository_not_readable,
                detail=str(error),
            )
        except Exception as error:  # noqa: BLE001 - one project only
            LOGGER.warning('Selection of %s failed: %s', project.slug, error)
            return models.NotSelected(
                project=project,
                reason=models.NotSelectedReason.error,
                detail=f'{type(error).__name__}: {error}',
            )
        if reason is None:
            return None
        return models.NotSelected(project=project, reason=reason)

    async def _reason(
        self, project: models.ImbiProject
    ) -> models.NotSelectedReason | None:
        configuration = self.workflow.configuration
        if self.apply_filter and (
            reason := await self.filter.reason(project, configuration.filter)
        ):
            return reason
        repository = await self.github.get_repository(project)
        if repository is None and (
            configuration.git.clone
            or any(
                condition_checker.is_remote(c)
                for c in configuration.conditions
            )
        ):
            return models.NotSelectedReason.repository_not_readable
        context = models.WorkflowContext(
            workflow=self.workflow,
            github_repository=repository,
            imbi_project=project,
            working_directory=pathlib.Path(),
            registry=self.registry,
        )
        if not await self.conditions.check_remote(
            context, configuration.condition_type, configuration.conditions
        ):
            return models.NotSelectedReason.condition
        return None

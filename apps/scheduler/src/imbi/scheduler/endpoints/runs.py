"""Run history and cancellation.

History lives in ClickHouse and task definitions in Postgres, so a run is
read from one and authorized against the other: the ownership rule is a
property of the task, and a run only carries its ``task_id``.

Every route here enforces that rule, reads included. This is narrower than
the task-definition routes, where `GET /tasks` and `GET /tasks/{slug}` are
deliberately unscoped because reading the schedule is not managing it. A run
is not just the schedule: `response_excerpt` carries part of what the target
sent back, which the definition never exposes. Two consequences worth keeping
straight -- a caller can therefore read a task it cannot get the runs of, and
tightening this side did not tighten that one.

Both sides show only the tasks and runs of the organizations of the caller
(`dependencies.Tasks` is limited to them). The by-ID run routes read the
task from the unscoped store, so that a task that moved to a different
organization is authorized against its organization now.
"""

import typing
import uuid

import fastapi
import pydantic

from imbi.scheduler import models, store
from imbi.scheduler import runs as runs_module
from imbi.scheduler.endpoints import dependencies

router = fastapi.APIRouter(tags=['Scheduled Task Runs'])

DEFAULT_HISTORY_LIMIT = 50
MAX_HISTORY_LIMIT = 500


class CancelResult(pydantic.BaseModel):
    """The outcome of asking a run to stop.

    ``requested`` rather than ``cancelled``: the request is recorded and
    broadcast synchronously, but the replica running the job is the one that
    acts on it, so a caller learns the ask landed rather than that the job is
    already stopped. Poll ``GET /runs/{run_id}`` for the terminal state.
    """

    run_id: str
    requested: bool
    detail: str


async def _load_with_task(
    tasks: store.Tasks, run_id: str, scope: dependencies.Scope
) -> tuple[runs_module.Run, models.Task | None, str | None]:
    """Return the run, its task (``None`` when deleted), and the
    organization ID to authorize against.

    `tasks` must not be scoped: a scoped store also returns ``None`` for
    a task that moved to a different organization after the run, and the
    organization of the run would then let a caller of the old
    organization act on it without the owner check.

    Raises:
        404: No such run, or the caller cannot see its organization.

    """
    run = await _load(run_id)
    task = await tasks.get_by_id(uuid.UUID(run.task_id))
    organization_id = (
        run.organization_id if task is None else task.organization_id
    )
    if not scope.allows(organization_id):
        raise fastapi.HTTPException(
            status_code=404, detail=f'No such run: {run_id}'
        )
    return run, task, organization_id


async def _load(run_id: str) -> runs_module.Run:
    """Return the run with `run_id`, or raise 404."""
    run = await runs_module.get(run_id)
    if run is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'No such run: {run_id}'
        )
    return run


@router.get(
    '/tasks/{slug}/runs',
    summary='List a task run history',
    operation_id='listTaskRuns',
    dependencies=[dependencies.requires(dependencies.READ)],
)
async def list_task_runs(  # noqa: PLR0913
    *,
    tasks: dependencies.ReadableTasks,
    slug: str,
    organization: dependencies.Organization = None,
    scope: dependencies.Scoped,
    limit: typing.Annotated[
        int, fastapi.Query(ge=1, le=MAX_HISTORY_LIMIT)
    ] = DEFAULT_HISTORY_LIMIT,
    offset: typing.Annotated[int, fastapi.Query(ge=0)] = 0,
) -> list[runs_module.Run]:
    """Return the task's runs, newest first.

    Authorized against the owning task, unlike the task-definition reads.
    A run carries more than the definition does -- `response_excerpt` holds
    part of the target's reply -- so ownership is enforced here even though
    ``GET /tasks/{slug}`` deliberately does not enforce it.
    """
    task = await dependencies.load_for_management(
        tasks, slug, scope, dependencies.READ, organization
    )
    return await runs_module.for_task(task.id, limit=limit, offset=offset)


@router.get(
    '/runs/{run_id}',
    summary='Fetch a single run',
    operation_id='getRun',
    dependencies=[dependencies.requires(dependencies.READ)],
)
async def get_run(
    *,
    tasks: store.TaskStore,
    run_id: str,
    scope: dependencies.Scoped,
) -> runs_module.Run:
    """Return one run with its response excerpt and timings.

    Authorized against the run's task, so a run cannot be read by id to get
    around :func:`list_task_runs`.

    A run whose task has since been deleted is readable only by an admin
    who can see the organization of the run.
    This is deliberately stricter than `cancel_run`, which allows it to
    anyone holding ``scheduled_task:run``: leaving a job nobody can stop is
    worse than the disclosure, while for a read there is no such necessity
    and no owner left to check.
    """
    run, task, organization_id = await _load_with_task(tasks, run_id, scope)
    if task is None:
        # 404, not 403, so that the route does not show that the run
        # exists.
        if not (
            scope.has(dependencies.READ, organization_id)
            and dependencies.is_admin(
                scope.require(dependencies.READ, organization_id)
            )
        ):
            raise fastapi.HTTPException(
                status_code=404, detail=f'No such run: {run_id}'
            )
    else:
        dependencies.authorize(
            scope.require(dependencies.READ, organization_id), task
        )
    return run


@router.post(
    '/runs/{run_id}/cancel',
    summary='Cancel an in-flight run',
    operation_id='cancelRun',
    dependencies=[dependencies.requires(dependencies.RUN)],
)
async def cancel_run(
    *,
    tasks: store.TaskStore,
    engine: dependencies.Engine,
    run_id: str,
    scope: dependencies.Scoped,
) -> CancelResult:
    """Ask the replica running `run_id` to stop it.

    Authorized against the run's task, so cancelling somebody else's job
    needs the same ``scheduled_task:admin`` as editing it. A run whose task
    has since been deleted is cancellable by anyone holding
    ``scheduled_task:run``: there is no owner left to check, and refusing
    would leave a job nobody can stop. A run of an organization that the
    caller cannot see is 404.
    """
    run, task, organization_id = await _load_with_task(tasks, run_id, scope)
    auth = scope.require(dependencies.RUN, organization_id)
    if task is not None:
        dependencies.authorize(auth, task)
    if run.is_terminal:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'Run {run_id} already finished as {run.state}',
        )
    requested = await engine.cancel(run_id)
    if not requested:
        # No lease: the run finished between the history read and now, or the
        # lease expired because the replica running it died. Either way there
        # is nothing to interrupt, and 409 says so without implying the run
        # never existed.
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'Run {run_id} is not in flight; it finished or its '
                'execution lease expired'
            ),
        )
    return CancelResult(
        run_id=run_id,
        requested=True,
        detail=(
            'Cancellation requested. The replica running this job will '
            'interrupt it; poll the run for its terminal state.'
        ),
    )

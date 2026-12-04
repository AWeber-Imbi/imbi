"""Task CRUD, lifecycle, and on-demand firing.

The PRD's table, minus every ``/credentials`` route (ADR 0002 removed the
credential store, so there is nothing for them to manage).

Creation takes a request model rather than :class:`models.Task` so the
server owns what the server should own: the id, the timestamps, the outcome
counters, ``created_by`` (the authenticated caller, never a claim in the
body), and ``next_run_at`` (computed from the trigger, so a task cannot be
created already due or never due).
"""

import datetime
import typing
import uuid

import fastapi
import pydantic

from imbi.common import patch as json_patch
from imbi.scheduler import (
    executor,
    identity,
    models,
    render,
    runs,
    store,
    triggers,
)
from imbi.scheduler.endpoints import dependencies

router = fastapi.APIRouter(tags=['Scheduled Tasks'])

#: Fields the server owns. A patch that reaches for one of these is refused
#: rather than silently ignored, so a caller never believes it took effect.
READONLY_PATHS: frozenset[str] = frozenset(
    [
        '/id',
        '/created_at',
        '/created_by',
        '/organization_id',
        '/updated_by',
        '/updated_at',
        '/last_run_at',
        '/next_run_at',
        '/consecutive_skips',
        '/consecutive_no_effect',
    ]
)


class TaskCreate(pydantic.BaseModel):
    """A new scheduled task, as a caller supplies it."""

    model_config = pydantic.ConfigDict(extra='forbid')

    slug: str
    name: str
    description: str | None = None
    organization: str | None = None
    enabled: bool = True
    kind: typing.Literal['system', 'user'] = 'user'
    trigger: triggers.Trigger
    timezone: str = 'UTC'
    identity: models.Identity | None = None
    target: models.Target
    execution: models.ExecutionPolicy = models.ExecutionPolicy()
    tags: list[str] = []


def created(body: TaskCreate, created_by: str) -> models.Task:
    """Build the task to store from a create request."""
    now = datetime.datetime.now(datetime.UTC)
    return _scheduled(
        models.Task(
            id=uuid.uuid4(),
            created_by=created_by,
            updated_by=created_by,
            created_at=now,
            updated_at=now,
            **body.model_dump(),
        )
    )


def _scheduled(task: models.Task) -> models.Task:
    """Return `task` with its next firing computed from now.

    Through the model so the trigger's own timezone handling applies. A
    disabled task carries no firing time at all, rather than a stale one that
    would read as a misfire whenever it is re-enabled.
    """
    now = datetime.datetime.now(datetime.UTC)
    following = task.next_fire_time(now) if task.enabled else None
    return task.model_copy(update={'next_run_at': following})


@router.get(
    '/tasks',
    summary='List scheduled tasks',
    operation_id='listTasks',
    dependencies=[dependencies.requires(dependencies.READ)],
)
async def list_tasks(  # noqa: PLR0913 -- one per query filter
    *,
    tasks: dependencies.ReadableTasks,
    organization: str | None = None,
    kind: typing.Literal['system', 'user'] | None = None,
    enabled: bool | None = None,
    tag: str | None = None,
    include_unscoped: bool = False,
) -> list[models.Task]:
    """Return every task matching the filters supplied.

    Only the tasks of the organizations of the caller. Unfiltered by
    ownership: reading the schedule is not managing it, and an
    operator debugging why something fired needs to see the task that did it.
    With `include_unscoped`, `organization` also matches the tasks of no
    organization (the system tasks). Only a caller that sees everything
    gets them: for others the flag changes nothing. A caller sees
    everything when its token is not bound to an organization, the
    request is not on behalf of a different principal, and the caller is
    a platform admin or the service account of imbi-scheduler or
    imbi-workflows.
    """
    return await tasks.search(
        organization=organization,
        kind=kind,
        enabled=enabled,
        tag=tag,
        include_unscoped=include_unscoped,
    )


@router.post(
    '/tasks',
    status_code=201,
    summary='Create a scheduled task',
    operation_id='createTask',
)
async def create_task(
    *,
    tasks: dependencies.Tasks,
    body: TaskCreate,
    auth: dependencies.RequiresCreate,
    scope: dependencies.Scoped,
) -> models.Task:
    """Create a task owned by the authenticated caller.

    The caller must be a member of the organization of the task, and have
    ``scheduled_task:create`` there. Only a caller that sees everything
    (see :func:`list_tasks`) can make a task of no organization. Only a
    platform admin can make a task of kind ``system``.
    """
    try:
        task = created(body, auth.principal_name)
    except pydantic.ValidationError as err:
        # The cross-field rules live on `models.Task`, not on the request
        # model: whether an identity is required depends on the target kind,
        # and duplicating that here would let the two disagree.
        raise fastapi.HTTPException(
            status_code=422, detail=_errors(err)
        ) from err
    reason = models.org_path_error(
        task.organization, task.target
    ) or render.template_error(task)
    if reason is not None:
        raise fastapi.HTTPException(status_code=422, detail=reason)
    organization_id = await scope.resolve(task.organization)
    dependencies.authorize_system_kind(
        scope.require(dependencies.CREATE, organization_id), body.kind
    )
    reason = await scope.webhook_error(organization_id, task.target)
    if reason is not None:
        raise fastapi.HTTPException(status_code=422, detail=reason)
    task = task.model_copy(update={'organization_id': organization_id})
    try:
        return await tasks.create(task)
    except store.UnresolvableIdentity as err:
        # 422 rather than 500: the request is well-formed but names a
        # principal this scheduler could never run as, so every firing would
        # skip. Refusing at creation beats storing a task that never works.
        raise fastapi.HTTPException(status_code=422, detail=str(err)) from err


@router.get(
    '/tasks/{slug}',
    summary='Fetch a scheduled task',
    operation_id='getTask',
    dependencies=[dependencies.requires(dependencies.READ)],
)
async def get_task(
    *,
    tasks: dependencies.ReadableTasks,
    slug: str,
    organization: dependencies.Organization = None,
) -> models.Task:
    """Return one task, including its computed ``next_run_at``."""
    return await dependencies.load(tasks, slug, organization)


@router.patch(
    '/tasks/{slug}',
    summary='Update a scheduled task',
    operation_id='patchTask',
)
async def patch_task(  # noqa: PLR0913
    *,
    tasks: dependencies.Tasks,
    slug: str,
    organization: dependencies.Organization = None,
    operations: list[json_patch.PatchOperation],
    auth: dependencies.RequiresWrite,
    scope: dependencies.Scoped,
) -> models.Task:
    """Apply an RFC 6902 patch, per the platform's PATCH convention.

    ``next_run_at`` is recomputed whenever the patch touches anything the
    firing time depends on. Leaving it alone would let a caller change a
    daily trigger to hourly and have the old time stand until it fired once
    more -- the change would appear to have been accepted and then ignored.
    """
    task = await dependencies.load_for_management(
        tasks, slug, scope, dependencies.WRITE, organization
    )
    document = task.model_dump(mode='json')
    patched = json_patch.apply_patch(
        document, operations, readonly_paths=READONLY_PATHS
    )
    try:
        updated = models.Task.model_validate(patched)
    except pydantic.ValidationError as err:
        raise fastapi.HTTPException(
            status_code=422, detail=_errors(err)
        ) from err
    if updated.slug != task.slug:
        raise fastapi.HTTPException(
            status_code=400,
            detail='slug identifies the task and cannot be patched',
        )
    # Only when the patch changes the path or the organization, so an
    # older task with such a path can still be changed in other ways (its
    # query or body, for example). A change of kind changes the path: a
    # gateway target has none.
    if (updated.organization, getattr(updated.target, 'path', None)) != (
        task.organization,
        getattr(task.target, 'path', None),
    ):
        reason = models.org_path_error(updated.organization, updated.target)
        if reason is not None:
            raise fastapi.HTTPException(status_code=422, detail=reason)
    # Against the *patched* kind, not the stored one. `load_for_management`
    # has already authorized the caller for the task as it exists, which says
    # nothing about what they are turning it into: an owner holding only
    # `scheduled_task:write` could otherwise patch `/kind` to `system` and
    # take a task creation would never have let them make. Deliberately not
    # a readonly path, so an admin can still promote one.
    organization_id, needed = task.organization_id, dependencies.WRITE
    if updated.organization != task.organization:
        # A patch that moves the task to a different organization needs
        # the membership and the permission there that creation needs.
        organization_id = await scope.resolve(updated.organization)
        needed = dependencies.CREATE
        updated = updated.model_copy(
            update={'organization_id': organization_id}
        )
    dependencies.authorize_system_kind(
        scope.require(needed, organization_id), updated.kind
    )
    # Only when the patch changes the webhook or the organization, so an
    # older task can still be changed in other ways.
    if (organization_id, getattr(updated.target, 'webhook_id', None)) != (
        task.organization_id,
        getattr(task.target, 'webhook_id', None),
    ):
        reason = await scope.webhook_error(organization_id, updated.target)
        if reason is not None:
            raise fastapi.HTTPException(status_code=422, detail=reason)
    # The same predicate ``Tasks.create`` and fire time use, so a patch cannot
    # put a task into a state creation would have refused.
    reason = identity.unresolvable(updated.identity) or _template_error(
        task, updated
    )
    if reason is not None:
        raise fastapi.HTTPException(status_code=422, detail=reason)
    if not _only_disables(task, updated):
        # The patcher answers for what the task does from now on: imbi-api
        # makes them the owner of the agent tasks that it makes (ADR 0020).
        updated = updated.model_copy(
            update={'updated_by': auth.principal_name}
        )
    # Write the schedule only when the patch changes it: the engine and
    # pause or resume can have changed it since the read (SCH-1).
    also_write = {'enabled'} if updated.enabled != task.enabled else set()
    if _reschedules(task, updated):
        updated = _scheduled(updated)
        also_write.add('next_run_at')
    # Only while the task is still in the organization where the caller
    # was authorized: a task that moved since then is not found.
    stored = await tasks.update(
        updated, organization_id=task.organization_id, also_write=also_write
    )
    if stored is None:
        raise fastapi.HTTPException(status_code=404, detail=slug)
    return stored


def _errors(err: pydantic.ValidationError) -> list[dict[str, typing.Any]]:
    """Return `err`'s errors as location, message, and type.

    Not ``ValidationError.errors()`` directly: it keeps the original exception
    under ``ctx`` and the rejected value under ``input``, neither of which
    FastAPI can serialize once a UUID or datetime is involved -- the response
    would become a 500 describing a 422. Dropping ``input`` also keeps the
    error from echoing the whole submitted document back.
    """
    return [
        {
            'loc': [str(part) for part in error['loc']],
            'msg': error['msg'],
            'type': error['type'],
        }
        for error in err.errors(include_context=False, include_url=False)
    ]


def _template_error(before: models.Task, after: models.Task) -> str | None:
    """Check the templates of `after` only when the patch changes them.

    So an older task whose template the sandbox now refuses can still be
    paused or changed in other ways.
    """
    if (after.target, after.execution.idempotency_key) == (
        before.target,
        before.execution.idempotency_key,
    ):
        return None
    return render.template_error(after)


def _only_disables(before: models.Task, after: models.Task) -> bool:
    """Return whether a patch does nothing but disable the task.

    Every other patch moves accountability to the patcher. Deny by
    default: almost every field changes what a run does, even the name
    and the tags, because the render context exposes them. A person who
    only stops a task must not answer for the runs that its owner starts
    again later.
    """
    return (
        before.enabled
        and not after.enabled
        and before.model_copy(update={'enabled': False}) == after
    )


def _reschedules(before: models.Task, after: models.Task) -> bool:
    """Return whether the firing time has to be recomputed."""
    return (
        before.trigger != after.trigger
        or before.timezone != after.timezone
        or before.enabled != after.enabled
    )


@router.delete(
    '/tasks/{slug}',
    status_code=204,
    summary='Delete a scheduled task',
    operation_id='deleteTask',
    dependencies=[dependencies.requires(dependencies.DELETE)],
)
async def delete_task(
    *,
    tasks: dependencies.Tasks,
    slug: str,
    organization: dependencies.Organization = None,
    scope: dependencies.Scoped,
) -> fastapi.Response:
    """Delete a task. Its run history in ClickHouse is left alone."""
    task = await dependencies.load_for_management(
        tasks, slug, scope, dependencies.DELETE, organization
    )
    # A task that moved to a different organization since then, or that
    # was deleted and made again, is not deleted.
    if not await tasks.delete(
        slug, organization_id=task.organization_id, task_id=task.id
    ):
        raise fastapi.HTTPException(
            status_code=404, detail=f'No such scheduled task: {slug}'
        )
    return fastapi.Response(status_code=204)


@router.post(
    '/tasks/{slug}/pause',
    summary='Disable a scheduled task',
    operation_id='pauseTask',
    dependencies=[dependencies.requires(dependencies.WRITE)],
)
async def pause_task(
    *,
    tasks: dependencies.Tasks,
    slug: str,
    organization: dependencies.Organization = None,
    scope: dependencies.Scoped,
) -> models.Task:
    """Disable a task without deleting it."""
    task = await dependencies.load_for_management(
        tasks, slug, scope, dependencies.WRITE, organization
    )
    return await _set_enabled(tasks, task, enabled=False)


@router.post(
    '/tasks/{slug}/resume',
    summary='Re-enable a scheduled task',
    operation_id='resumeTask',
    dependencies=[dependencies.requires(dependencies.WRITE)],
)
async def resume_task(
    *,
    tasks: dependencies.Tasks,
    slug: str,
    organization: dependencies.Organization = None,
    scope: dependencies.Scoped,
) -> models.Task:
    """Re-enable a task, rescheduling it from now.

    The stored ``next_run_at`` is in the past by the time anyone resumes, so
    without the reschedule the first tick would read it as a misfire.
    """
    task = await dependencies.load_for_management(
        tasks, slug, scope, dependencies.WRITE, organization
    )
    # Whoever lets the task run again answers for it (ADR 0020).
    return await _set_enabled(
        tasks, task, enabled=True, updated_by=scope.auth.principal_name
    )


async def _set_enabled(
    tasks: store.Tasks,
    task: models.Task,
    *,
    enabled: bool,
    updated_by: str | None = None,
) -> models.Task:
    """Change `task` only while it is in the organization where the
    caller was authorized; a task that moved since then is not found."""
    changed = await tasks.set_enabled(
        task.id,
        enabled=enabled,
        updated_by=updated_by,
        organization_id=task.organization_id,
    )
    if changed is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'No such scheduled task: {task.slug}'
        )
    return changed


@router.post(
    '/tasks/{slug}/run',
    summary='Fire a scheduled task now',
    operation_id='runTask',
    dependencies=[dependencies.requires(dependencies.RUN)],
)
async def run_task(
    *,
    tasks: dependencies.Tasks,
    engine: dependencies.Engine,
    slug: str,
    organization: dependencies.Organization = None,
    scope: dependencies.Scoped,
) -> runs.Run:
    """Fire the task immediately and return the resulting run.

    A disabled task still runs on demand: disabling stops the schedule, and
    an operator firing one by hand is usually testing whether it is safe to
    re-enable.

    Raises:
        409: The scheduler is paused (ADR 0034).

    """
    task = await dependencies.load_for_management(
        tasks, slug, scope, dependencies.RUN, organization
    )
    if await tasks.paused():
        raise fastapi.HTTPException(
            status_code=409, detail='The scheduler is paused'
        )
    # Whoever fires the task answers for this run only (ADR 0020). Nothing
    # is stored, so every scheduled run keeps the accountable person.
    return await engine.run_now(task, accountable=scope.auth.principal_name)


@router.post(
    '/tasks/{slug}/dry-run',
    summary='Render a firing without making it',
    operation_id='dryRunTask',
    dependencies=[dependencies.requires(dependencies.READ)],
)
async def dry_run_task(
    *,
    tasks: dependencies.ReadableTasks,
    engine: dependencies.Engine,
    slug: str,
    organization: dependencies.Organization = None,
) -> executor.DryRun:
    """Resolve identity and render the target, making no outbound call.

    Under ``scheduled_task:read`` rather than ``:run`` because nothing
    happens -- and this is the endpoint an operator reaches for first when a
    task is misbehaving, so gating it behind write access would push them
    toward firing it for real to find out why.
    """
    task = await dependencies.load(tasks, slug, organization)
    return await engine.dry_run(task)

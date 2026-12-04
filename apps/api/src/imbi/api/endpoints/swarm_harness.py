"""Harness-facing swarm endpoints (ADR 0029).

The runner of a swarm ticket calls these routes with the agent token of
its claim, as for the other harness routes
(:mod:`imbi.api.endpoints.ticket_harness`): only the service account of
the ticket's agent, in the chain of the token.

- The planner ticket lists its candidate projects, then posts one
  selection row for each project it checked. Rows are idempotent, so a
  lost planner pod can start again.
- A project run ticket records each external write before the runner
  sends it, and the head of each branch that it clones or pushes. Both
  are stored on the project run, outside the pod, so a second attempt
  in a new pod reads them (P0 contract items 2 and 3).
- A project run that failed in an action uploads its workspace archive
  (run option ``keep_workspace_on_failure``); a ``resume`` attempt
  downloads the archive of the attempt that it resumes.
"""

import datetime
import hashlib
import logging
import typing
import uuid

import fastapi
import pydantic
from fastapi import responses

from imbi.api import storage, swarms, tickets
from imbi.api.endpoints import tickets as tickets_api
from imbi.api.endpoints.swarms import (
    BranchHeadState,
    SwarmWorkspace,
    conflict,
)
from imbi.api.endpoints.ticket_harness import HarnessTask
from imbi.api.harness import auth as harness_auth
from imbi.api.swarms import service, workspaces
from imbi.api.swarms import store as swarm_store
from imbi.api.tickets import store as ticket_store
from imbi.common import graph
from imbi.swarm.models import results

LOGGER = logging.getLogger(__name__)

Row = swarms.Row

swarm_harness_router = fastapi.APIRouter(tags=['Swarms'])

#: The most rows in one selection post.
MAX_ROWS = 500
#: The read size of a workspace archive upload.
CHUNK_BYTES = 1024 * 1024


class Candidates(pydantic.BaseModel):
    project_ids: list[str] = pydantic.Field(max_length=100_000)


class SelectionRow(pydantic.BaseModel):
    project_id: str = pydantic.Field(min_length=1)
    selected: bool
    reason: (
        typing.Literal[
            'filter',
            'condition',
            'open_pull_request',
            'repository_not_readable',
            'error',
        ]
        | None
    ) = None
    detail: str | None = pydantic.Field(default=None, max_length=4000)

    @pydantic.model_validator(mode='after')
    def _reason(self) -> typing.Self:
        if self.selected == (self.reason is not None):
            raise ValueError('a row that is not selected needs a reason')
        return self


class Selections(pydantic.BaseModel):
    rows: list[SelectionRow] = pydantic.Field(
        default_factory=list[SelectionRow], max_length=MAX_ROWS
    )
    done: bool = pydantic.Field(
        default=False, description='The last post: the selection ends.'
    )


class ExternalWrite(pydantic.BaseModel):
    #: ``shell`` and ``callable``: the start of an action that can
    #: write. A lost pod after it ends the project run as
    #: ``interrupted``, as after a real write.
    kind: typing.Literal[
        'push',
        'branch_delete',
        'pull_request',
        'github',
        'imbi',
        'jira',
        'shell',
        'callable',
    ]
    target: str = pydantic.Field(
        min_length=1,
        max_length=1000,
        description='What the write changes: a branch, a URL, or a route.',
    )


class BranchHead(pydantic.BaseModel):
    branch: str = pydantic.Field(min_length=1, max_length=255)
    head: str | None = pydantic.Field(
        pattern=r'^[0-9a-f]{40}([0-9a-f]{24})?$',
        description='The commit SHA; null: the branch does not exist.',
    )
    by: typing.Literal['clone', 'push', 'delete'] = pydantic.Field(
        description='What gave the head. A clone head does not replace '
        'a head that a push or a delete recorded, in any attempt.'
    )

    @pydantic.model_validator(mode='after')
    def _head(self) -> typing.Self:
        # A clone of a branch that does not exist reports null.
        if self.by == 'delete' and self.head is not None:
            raise ValueError('a delete has a null head')
        if self.by == 'push' and self.head is None:
            raise ValueError('a push needs the head')
        return self


class ProjectRunState(pydantic.BaseModel):
    id: uuid.UUID
    project_id: str
    attempt: int
    mode: typing.Literal['run', 'resume', 'rerun_followup']
    #: Where a ``resume`` or ``rerun_followup`` attempt starts.
    resume: results.ResumePoint | None = None
    #: The archive that a ``resume`` attempt downloads.
    archive: SwarmWorkspace | None = None
    external_write_at: datetime.datetime | None
    external_writes: list[dict[str, typing.Any]]
    branch_heads: dict[str, BranchHeadState]


class SwarmSource(pydantic.BaseModel):
    """The source of a sourced version: clone ``url`` at ``sha`` and
    read the directory ``path``."""

    url: str
    sha: str
    path: str


class SwarmTicket(pydantic.BaseModel):
    """What the runner of a swarm ticket needs from the API."""

    kind: typing.Literal['swarm_planner', 'swarm']
    run_id: uuid.UUID
    run_state: str
    swarm_slug: str
    version: int
    definition: dict[str, typing.Any]
    #: The other files of the version, ``{path: content}``. The runner
    #: writes them next to the definition.
    files: dict[str, str]
    #: ``None`` for a version that was saved in Imbi.
    source: SwarmSource | None
    target: dict[str, typing.Any]
    options: dict[str, typing.Any]
    accountable: str
    candidates: list[str] | None
    #: The swarm settings of the organization (ai_commits, git user,
    #: identifier and link slugs).
    settings: dict[str, typing.Any]
    project_run: ProjectRunState | None


async def _swarm_ticket(
    task: HarnessTask, store: swarms.Store
) -> tuple[Row, Row, Row | None]:
    """Return the ticket, its run, and its project run (``None`` for the
    planner).

    Raises:
        404: The ticket is not a ticket of a swarm run.
        409: ``task_closed``.

    """
    found = await store.by_ticket(task['organization_id'], task['id'])
    if task['origin_kind'] != ticket_store.SWARM_RUN_ORIGIN or found is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Ticket {task["short_id"]} is not of a swarm run',
        )
    if task['status'] == 'closed':
        raise conflict('task_closed', f'Ticket {task["short_id"]} is closed')
    return task, *found


SwarmTicketRow = typing.Annotated[
    tuple[Row, Row, Row | None], fastapi.Depends(_swarm_ticket)
]


def _planner(found: tuple[Row, Row, Row | None]) -> Row:
    """The run of a planner ticket, or 409 ``not_planner``."""
    _, run, project_run = found
    if project_run is not None:
        raise conflict('not_planner', 'Only the planner ticket selects')
    if run['state'] in swarm_store.RUN_END_STATES:
        raise conflict('run_ended', f'The run is {run["state"]}')
    return run


def _project_run(found: tuple[Row, Row, Row | None]) -> Row:
    """The project run of a ticket, or 409 ``not_project_run``."""
    project_run = found[2]
    if project_run is None:
        raise conflict('not_project_run', 'The ticket is the planner')
    return project_run


@swarm_harness_router.get('/{short_id}/swarm', response_model=SwarmTicket)
async def get_swarm_ticket(
    found: SwarmTicketRow, db: graph.Pool, store: swarms.Store
) -> Row:
    """Return the run, the version, and the project run of a swarm
    ticket.

    Raises:
        403: The caller is not the service account of the ticket's agent.
        404: No such ticket, or it is not of a swarm run.
        409: ``task_closed``.

    """
    task, run, project_run = found
    version = await store.version(
        run['organization_id'], run['swarm_id'], run['version']
    )
    # The content that passed the gates at the start of the run, not
    # the draft as it is now.
    snapshot: Row = run['snapshot'] or {
        'definition': (version or {}).get('definition') or {},
        'files': {
            f['path']: f['content'] for f in (version or {}).get('files', [])
        },
    }
    _, settings = await service.organization(db, run['organization_id'])
    return {
        'kind': task['origin'].get('task_kind'),
        'run_id': run['id'],
        'run_state': run['state'],
        'swarm_slug': task['origin']['swarm_slug'],
        'version': run['version'],
        'definition': snapshot['definition'],
        'files': snapshot['files'],
        'source': {
            'url': version['source_url'],
            'sha': version['source_commit_sha'],
            'path': version['source_path'] or '.',
        }
        if version and version['source_commit_sha']
        else None,
        'target': run['target'],
        'options': run['options'],
        'accountable': run['accountable'],
        'candidates': run['candidates'],
        'settings': settings.model_dump(mode='json'),
        'project_run': project_run,
    }


@swarm_harness_router.put('/{short_id}/swarm/candidates', status_code=204)
async def set_swarm_candidates(
    org_slug: str,
    found: SwarmTicketRow,
    data: Candidates,
    db: graph.Pool,
    store: swarms.Store,
) -> None:
    """List the projects of the target, before the GitHub checks. Only
    a candidate can have a selection row. A repeat replaces the list.

    Raises:
        403: The caller is not the service account of the ticket's agent.
        404: No such ticket, or it is not of a swarm run.
        409: ``task_closed``, ``not_planner``, ``run_ended``, or
            ``too_many_projects``: more candidates than the organization
            limit. The run then fails.
        422: A project is not in the org, or is not one of the project
            ids of the target.

    """
    run = _planner(found)
    _, settings = await service.organization(db, run['organization_id'])
    ids = list(dict.fromkeys(data.project_ids))
    limit = settings.max_projects_per_run
    if len(ids) > limit:
        failed = await store.set_run_state(
            run['id'],
            'failed',
            'too_many_projects',
            ('selecting', 'paused'),
        )
        if failed is not None:
            await service.publish(failed)
        raise conflict(
            'too_many_projects',
            f'{len(ids)} projects; the organization limit is {limit}',
        )
    targeted = run['target'].get('project_ids')
    if targeted is not None and not set(ids) <= set(targeted):
        raise fastapi.HTTPException(
            status_code=422, detail='A candidate is not in the target'
        )
    projects = await tickets_api.project_slugs(db, org_slug, ids)
    await store.set_candidates(run['id'], [p for p, _ in projects])


@swarm_harness_router.post('/{short_id}/swarm/selections', status_code=204)
async def record_swarm_selections(
    org_slug: str,
    found: SwarmTicketRow,
    data: Selections,
    db: graph.Pool,
    store: swarms.Store,
    tasks: tickets.Store,
) -> None:
    """Write selection rows. A repeat of a row replaces it. Each selected
    project gets a project run, unless the swarm has an open project run
    for it in another run: then the row is not selected, with the reason
    ``active_project_run``. With ``done``, the selection ends.

    Raises:
        403: The caller is not the service account of the ticket's agent.
        404: No such ticket, or it is not of a swarm run.
        409: ``task_closed``, ``not_planner``, ``run_ended``, or
            ``candidates_missing``.
        422: A project is not a candidate.

    """
    run = _planner(found)
    if run['candidates'] is None:
        raise conflict(
            'candidates_missing', 'Send the candidates before the rows'
        )
    ids = [row.project_id for row in data.rows]
    if set(ids) - set(run['candidates']):
        raise fastapi.HTTPException(
            status_code=422, detail='A project is not a candidate'
        )
    slugs = dict(await tickets_api.project_slugs(db, org_slug, ids))
    if not await store.record_selections(
        run,
        [
            swarms.Selection(
                row.project_id,
                slugs[row.project_id],
                row.selected,
                row.reason,
                row.detail,
            )
            for row in data.rows
        ],
        data.done,
    ):
        raise conflict('run_ended', 'The run ended')
    await service.reconcile(
        db, store, tasks, run['id'], run['organization_id']
    )


@swarm_harness_router.post(
    '/{short_id}/swarm/external-writes', status_code=204
)
async def record_swarm_external_write(
    found: SwarmTicketRow,
    data: ExternalWrite,
    store: swarms.Store,
    caller: harness_auth.Caller,
) -> None:
    """Record an external write before the runner sends it. When the pod
    is lost after this, the project run ends as ``interrupted`` and a
    person decides; with no write, it starts again from a clean clone.

    Raises:
        403: The caller is not the service account of the ticket's agent.
        404: No such ticket, or it is not of a swarm run.
        409: ``task_closed``, ``not_project_run``, or
            ``attempt_not_current``: the chain was requeued after the
            claim of the token (the write is not recorded; do not send
            it).

    """
    project_run = _project_run(found)
    grant = caller.grant
    if not await store.record_write(
        project_run,
        {
            **data.model_dump(),
            'at': datetime.datetime.now(datetime.UTC).isoformat(),
        },
        None
        if grant is None
        else {
            'chain_id': grant.chain_id,
            'attempt': grant.attempt,
            'runner_id': grant.runner_id,
        },
    ):
        raise conflict(
            'attempt_not_current',
            'The ticket is closed or the chain was requeued; do not send '
            'the write',
        )


@swarm_harness_router.put('/{short_id}/swarm/branch-heads', status_code=204)
async def set_swarm_branch_head(
    found: SwarmTicketRow, data: BranchHead, store: swarms.Store
) -> None:
    """Record the head of a branch at the clone, after a push, or after a
    delete (``head`` null). The next push names it as the expected head.
    The heads stay across attempts. A ``clone`` record is ignored for a
    branch whose head a push or a delete recorded.

    Raises:
        403: The caller is not the service account of the ticket's agent.
        404: No such ticket, or it is not of a swarm run.
        409: ``task_closed`` or ``not_project_run``.

    """
    project_run = _project_run(found)
    await store.set_branch_head(
        project_run['id'], data.branch, data.head, data.by
    )


@swarm_harness_router.put('/{short_id}/swarm/workspace', status_code=204)
async def upload_swarm_workspace(
    found: SwarmTicketRow,
    archive: fastapi.UploadFile,
    resume: typing.Annotated[
        pydantic.Json[results.ResumePoint], fastapi.Form()
    ],
    engine_version: typing.Annotated[
        str, fastapi.Form(min_length=1, max_length=64)
    ],
    archive_format: typing.Annotated[int, fastapi.Form(alias='format')],
    store: swarms.Store,
    storage_client: storage.InjectStorageClient,
) -> None:
    """Store the workspace archive (gzip tar) of a project run that
    failed in an action, and write its manifest. A "Resume" attempt
    starts from it. Imbi deletes it 7 days after the upload. A repeat
    replaces it.

    Raises:
        403: The caller is not the service account of the ticket's agent.
        404: No such ticket, it is not of a swarm run, or its swarm was
            deleted during the upload.
        409: ``task_closed``, ``not_project_run``,
            ``workspace_not_kept``: the run option
            ``keep_workspace_on_failure`` is off, or
            ``attempt_superseded``: a later attempt of the project exists.
        413: The archive is more than 100 MiB.

    """
    _, run, _ = found
    project_run = _project_run(found)
    if not run['options'].get('keep_workspace_on_failure'):
        raise conflict(
            'workspace_not_kept', 'The run does not keep failed workspaces'
        )
    digest, size = hashlib.sha256(), 0
    while chunk := await archive.read(CHUNK_BYTES):
        size += len(chunk)
        if size > workspaces.MAX_BYTES:
            raise fastapi.HTTPException(
                status_code=413, detail='The archive is more than 100 MiB'
            )
        digest.update(chunk)
    await archive.seek(0)
    # Each upload has its own key: the previous archive stays usable
    # until the new manifest is written.
    key = workspaces.key(
        project_run['organization_id'], project_run['id'], uuid.uuid4()
    )
    now = datetime.datetime.now(datetime.UTC)
    await storage_client.upload(key, archive.file, workspaces.CONTENT_TYPE)
    try:
        # The write records the replaced key for the purge.
        await store.set_workspace(
            project_run['id'],
            {
                'key': key,
                'size': size,
                'sha256': digest.hexdigest(),
                'format': archive_format,
                'engine_version': engine_version,
                'swarm_version': run['version'],
                'resume': resume.model_dump(mode='json'),
                'branch_heads': project_run['branch_heads'],
                'created_at': now.isoformat(),
                'expires_at': (now + workspaces.RETENTION).isoformat(),
            },
        )
    except Exception as error:
        if not await workspaces.delete(storage_client, [key]):
            # A failed record must not replace the original error. The
            # bucket lifecycle rule then deletes the archive.
            try:
                await store.orphan_archives(
                    project_run['organization_id'], [key]
                )
            except Exception:
                LOGGER.exception('Could not record orphaned archive %s', key)
        if isinstance(error, swarm_store.ProjectRunGone):
            raise fastapi.HTTPException(
                status_code=404, detail='The swarm was deleted'
            ) from error
        if isinstance(error, LookupError):
            raise conflict(
                'attempt_superseded', 'A later attempt replaced this attempt'
            ) from error
        raise


@swarm_harness_router.get(
    '/{short_id}/swarm/workspace',
    response_class=responses.StreamingResponse,
    # The OpenAPI document declares application/octet-stream because
    # openapi-python-client (imbi-cli) does not support application/gzip.
    responses={
        200: {
            'content': {
                'application/octet-stream': {
                    'schema': {'type': 'string', 'format': 'binary'}
                }
            }
        }
    },
)
async def download_swarm_workspace(
    found: SwarmTicketRow, storage_client: storage.InjectStorageClient
) -> responses.StreamingResponse:
    """Return the workspace archive that a ``resume`` attempt starts from.

    Raises:
        403: The caller is not the service account of the ticket's agent.
        404: ``workspace_missing``: the ticket is not a ``resume``
            attempt, or the archive expired.
        409: ``task_closed`` or ``not_project_run``.

    """
    archive = _project_run(found)['archive']
    if workspaces.expired(archive):
        raise fastapi.HTTPException(
            status_code=404,
            detail={
                'error': 'workspace_missing',
                'message': 'No workspace archive to resume from',
            },
        )
    assert archive is not None  # noqa: S101 - expired() checks it
    return responses.StreamingResponse(
        storage_client.stream(archive['key']),
        media_type=workspaces.CONTENT_TYPE,
    )

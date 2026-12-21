"""Swarm endpoints (ADR 0029).

A swarm is a ``workflow.toml`` definition that runs across projects.
Each save validates the definition and writes the draft version;
activation makes the draft a numbered version that does not change. A
run names one version: its planner ticket selects the projects, and each
selected project gets one project run ticket.

Activating a version lets it run shell commands and Python callables
as the agent in each selected repository.

Every route needs the caller to be a member of the organization
(``MEMBER_OF``): see :mod:`imbi.api.auth.organizations`.
"""

import contextlib
import datetime
import decimal
import functools
import io
import pathlib
import tarfile
import typing
import uuid
from collections import abc

import fastapi
import pydantic
import slugify

from imbi.api import harness, initiatives, storage, swarms, teams, tickets
from imbi.api.auth import autonomous, organizations, permissions
from imbi.api.endpoints import tickets as tickets_api
from imbi.api.endpoints._helpers import (
    conflict_on_unique_violation,
    fetch_or_404,
)
from imbi.api.harness import marketplaces, platform
from imbi.api.swarms import service, sources, validation, workspaces
from imbi.api.swarms import store as swarm_store
from imbi.common import graph, models
from imbi.common.llm import resolve as llm_resolve
from imbi.swarm import validation as swarm_validation
from imbi.swarm.models import results, workflow

OrgId = organizations.MemberOrgId
Row = swarms.Row

swarms_router = fastapi.APIRouter(tags=['Swarms'])

ReadAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('swarm:read')),
]
WriteAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('swarm:write')),
]
RunAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('swarm:run')),
]

# --- Schemas -----------------------------------------------------------


class SwarmSlack(pydantic.BaseModel):
    """The Slack notice settings of a swarm. A sourced swarm can change
    them too."""

    slack_notify: bool = pydantic.Field(
        default=True,
        description='Post to Slack when a run finishes or pauses.',
    )
    slack_channel: str | None = pydantic.Field(
        default=None,
        max_length=80,
        description='The Slack channel of the run notices. Empty: the '
        "owner team's channel.",
    )

    @pydantic.field_validator('slack_channel', mode='before')
    @classmethod
    def _channel(cls, channel: typing.Any) -> typing.Any:
        """Remove the outer spaces and the leading ``#`` before the
        length check, so ``#`` does not count as a character of the
        name. Refuse a name with a space in it: no Slack channel has
        one, and to remove it can name a different channel."""
        if not isinstance(channel, str):
            return channel
        channel = channel.strip().lstrip('#')
        if any(c.isspace() for c in channel):
            raise ValueError('A Slack channel has no spaces')
        return channel or None


class SwarmWrite(SwarmSlack):
    name: str = pydantic.Field(min_length=1, max_length=200)
    description: str = pydantic.Field(default='', max_length=4000)
    owner_team: str = pydantic.Field(
        min_length=1, description='The slug of a team of the org.'
    )
    agent: str = pydantic.Field(
        min_length=1,
        description='The slug of the agent of the org that runs it.',
    )
    definition: dict[str, typing.Any] = pydantic.Field(
        description='The content of workflow.toml, as JSON.'
    )
    files: dict[str, str] = pydantic.Field(
        default_factory=dict[str, str],
        description='The other files of the directory (prompts/, '
        'templates/), as {path: content}.',
    )

    @pydantic.field_validator('files')
    @classmethod
    def _paths(cls, files: dict[str, str]) -> dict[str, str]:
        return _check_files(files)


def _utf8(path: str, data: bytes) -> str:
    """Decode a file of git that Imbi stores as text.

    Raises:
        ValueError: The file is not UTF-8 text.

    """
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise ValueError(f'File {path!r} is not UTF-8 text') from None


def _check_files(files: dict[str, str]) -> dict[str, str]:
    """Return ``files`` when Imbi can store and edit them.

    Raises:
        ValueError: A path or a content is not valid.

    """
    taken = {p.lower() for p in files} | {'workflow.toml'}
    for path, content in files.items():
        pure = pathlib.PurePosixPath(path)
        if (
            not pure.parts
            or '\\' in path
            or path.startswith('/')
            or str(pure) != path
            or any(part in ('.', '..') for part in pure.parts)
            or pure.parts[0].lower() == 'workflow.toml'
            or '\x00' in path
        ):
            raise ValueError(f'File path {path!r} is not valid')
        # A file cannot also be a directory of another file.
        if any(str(parent).lower() in taken for parent in pure.parents):
            raise ValueError(f'File path {path!r} is under a file')
        if len(content.encode()) > validation.MAX_FILE_BYTES:
            raise ValueError(f'File {path!r} is larger than 1 MiB')
        # PostgreSQL text cannot hold NUL.
        if '\x00' in content:
            raise ValueError(f'File {path!r} has a NUL character')
    return files


class SwarmCreate(SwarmWrite):
    slug: str | None = pydantic.Field(
        default=None,
        max_length=100,
        description='Defaults to the name in lower case, with `_` changed '
        'to `-`, as the CLI does for a directory name.',
    )


class SwarmTeamRef(pydantic.BaseModel):
    id: str
    slug: str
    name: str


class Swarm(pydantic.BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    description: str
    owner_team: SwarmTeamRef | None
    agent_id: str
    origin: str
    active_version: int | None
    draft_version: int | None
    slack_notify: bool
    slack_channel: str | None
    created_by: str
    created_at: datetime.datetime
    updated_at: datetime.datetime


class SwarmVersion(pydantic.BaseModel):
    version: int
    state: typing.Literal['draft', 'active', 'retired']
    size: int
    created_by: str
    created_at: datetime.datetime
    updated_at: datetime.datetime
    activated_by: str | None
    activated_at: datetime.datetime | None
    source_url: str | None
    source_commit_sha: str | None
    source_path: str | None
    source_tree_sha: str | None


class SwarmFile(pydantic.BaseModel):
    path: str
    content: str
    hash: str


class SwarmVersionDetail(SwarmVersion):
    definition: dict[str, typing.Any]
    files: list[SwarmFile]
    #: The definition clones and pushes with no pull request (D6).
    pushes_default_branch: bool


class SwarmActivate(pydantic.BaseModel):
    version: int = pydantic.Field(ge=1, description='The draft version.')
    updated_at: datetime.datetime = pydantic.Field(
        description=(
            'The ``updated_at`` of the draft that the caller reviewed. A '
            'save after that read makes the activation fail with 409.'
        )
    )


class SwarmDuplicate(pydantic.BaseModel):
    slug: str = pydantic.Field(min_length=1, max_length=100)
    name: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=200,
        description='Defaults to the name of the swarm.',
    )
    version: int | None = pydantic.Field(
        default=None,
        ge=1,
        description='Defaults to the active version, then the newest.',
    )


class SwarmFileDiff(pydantic.BaseModel):
    path: str
    status: typing.Literal['added', 'removed', 'changed']
    #: A unified diff.
    diff: str


class SwarmCapability(pydantic.BaseModel):
    label: str
    #: The base version does not have it.
    new: bool


class SwarmVersionDiff(pydantic.BaseModel):
    #: ``None``: compared with no version.
    base_version: int | None
    #: Each file that changed, ``workflow.toml`` first. For a version
    #: that Imbi owns, ``workflow.toml`` is the definition as JSON.
    files: list[SwarmFileDiff]
    #: What the version can do that a reviewer must see.
    capabilities: list[SwarmCapability]


class SwarmRunTarget(pydantic.BaseModel):
    """Exactly one target (ADR 0029, Runs). The ``[filter]`` of the
    definition applies to ``project_type`` and ``all_projects``."""

    project_ids: list[str] | None = pydantic.Field(
        default=None, min_length=1, max_length=10_000
    )
    project_type: str | None = pydantic.Field(
        default=None, description='The slug of a project type of the org.'
    )
    all_projects: bool = False
    repository_url: pydantic.HttpUrl | None = None

    @pydantic.model_validator(mode='after')
    def _one(self) -> typing.Self:
        given = [
            self.project_ids is not None,
            self.project_type is not None,
            self.all_projects,
            self.repository_url is not None,
        ]
        if sum(given) != 1:
            raise ValueError('name exactly one target')
        return self


class SwarmRunOptions(pydantic.BaseModel):
    include_archived: bool = False
    dry_run: bool = False
    concurrency: int = pydantic.Field(
        default=1, ge=1, le=100, description='Project runs at one time.'
    )
    exit_on_error: bool = pydantic.Field(
        default=False,
        description='Cancel the project runs that are not claimed when '
        'one fails.',
    )
    cost_limit: decimal.Decimal | None = pydantic.Field(
        default=None,
        ge=0,
        max_digits=14,
        decimal_places=6,
        description='USD. Reaching it pauses the run. Defaults to, and '
        'cannot be more than, the organization limit.',
    )
    keep_workspace_on_failure: bool = False
    log_level: typing.Literal['debug', 'info', 'warning', 'error'] = 'info'


class SwarmRunStart(pydantic.BaseModel):
    target: SwarmRunTarget
    options: SwarmRunOptions = pydantic.Field(default_factory=SwarmRunOptions)
    initiative: tickets_api.InitiativeKey | None = pydantic.Field(
        default=None,
        description='The key of an active initiative of the org. Each '
        'ticket of the run, the planner too, is in it, so the run counts '
        'toward its share, cost, and coverage.',
    )
    version: int | None = pydantic.Field(
        default=None,
        ge=1,
        description='Defaults to the active version. A dry run can name '
        'the draft.',
    )
    updated_at: datetime.datetime | None = pydantic.Field(
        default=None,
        description=(
            'The ``updated_at`` of the version that the caller checked: '
            'of the version read, or of the save response for the draft '
            '(a save writes both in one transaction). A save after that '
            'makes the start fail with 409. Optional: omit it to start '
            'the version as it is.'
        ),
    )


class SwarmRun(pydantic.BaseModel):
    id: uuid.UUID
    version: int
    target: SwarmRunTarget
    options: SwarmRunOptions
    state: typing.Literal[
        'selecting', 'running', 'paused', 'finished', 'cancelled', 'failed'
    ]
    reason: str | None
    started_by: str
    accountable: str
    cost_limit: decimal.Decimal | None
    planner_ticket_id: uuid.UUID | None
    #: The short id of the planner ticket (``T-12``), for its link.
    planner_ticket_short_id: str | None
    #: The outcome reason of the planner ticket.
    planner_outcome_reason: str | None
    #: The newest warning notice of the planner ticket. Only the run
    #: page of a run with a reason reads it; else ``None``.
    planner_notice: str | None = None
    selection_done_at: datetime.datetime | None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    ended_at: datetime.datetime | None
    #: The number of projects in each project run state, by the last
    #: attempt of each project.
    counts: dict[str, int]
    cost: decimal.Decimal


class SwarmSelection(pydantic.BaseModel):
    project_id: str
    selected: bool
    reason: str | None
    detail: str | None
    recorded_at: datetime.datetime


class BranchHeadState(pydantic.BaseModel):
    head: str | None
    by: typing.Literal['clone', 'push', 'delete']


class SwarmWorkspace(pydantic.BaseModel):
    """The manifest of the workspace archive of a failed attempt. Imbi
    writes it at the upload; the runner gives only the resume point and
    the engine version."""

    size: int
    sha256: str
    #: The archive format of the engine (``imbi.swarm.workspace.FORMAT``).
    format: int
    engine_version: str
    swarm_version: int
    resume: results.ResumePoint
    #: The branch heads that the attempt recorded, at the upload.
    branch_heads: dict[str, BranchHeadState]
    created_at: datetime.datetime
    #: Imbi deletes the archive then.
    expires_at: datetime.datetime


class SwarmProjectRun(pydantic.BaseModel):
    id: uuid.UUID
    project_id: str
    project_slug: str
    attempt: int
    #: ``run``; ``resume``: from the archive of ``resume_from``;
    #: ``rerun_followup``: the followup stage on the pull request of
    #: ``resume_from``.
    mode: typing.Literal['run', 'resume', 'rerun_followup']
    resume_from: uuid.UUID | None
    workspace: SwarmWorkspace | None
    state: str
    short_id: str | None
    ticket_status: str | None
    outcome: str | None
    outcome_reason: str | None
    #: The newest warning notice of the ticket.
    last_notice: str | None = None
    cost_total: decimal.Decimal | None
    result: dict[str, typing.Any] | None
    external_write_at: datetime.datetime | None
    external_writes: list[dict[str, typing.Any]]
    #: ``{branch: {head, by}}``; ``by`` is clone, push, or delete.
    branch_heads: dict[str, dict[str, str | None]]
    created_at: datetime.datetime
    ended_at: datetime.datetime | None


# --- Helpers -----------------------------------------------------------

_AGENT_QUERY: typing.LiteralString = """
MATCH (a:Agent {{slug: {slug}}})-[:BELONGS_TO]->(:Organization {{id: {org}}})
RETURN a.id AS id
"""


def _unprocessable(detail: typing.Any) -> fastapi.HTTPException:
    return fastapi.HTTPException(status_code=422, detail=detail)


def conflict(error: str, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=409, detail={'error': error, 'message': message}
    )


def _check_unchanged(
    row: Row, number: int, updated_at: datetime.datetime
) -> None:
    """Raise 409 ``draft_changed`` when a save changed version
    ``number`` after the read whose ``updated_at`` the caller sent."""
    if row['updated_at'] != updated_at:
        raise conflict(
            'draft_changed',
            f'Version {number} changed since you read it; review it again',
        )


async def _swarm(store: swarms.SwarmStore, org_id: str, slug: str) -> Row:
    return await fetch_or_404(
        store.get, org_id, slug, detail=f'Swarm {slug!r} not found'
    )


async def require_owner(
    db: graph.Graph, auth: permissions.AuthContext, team_id: str
) -> None:
    """Raise 403 ``owner_team_forbidden`` unless the caller is an admin
    or a member of the owner team."""
    if not auth.is_admin and not await teams.is_member(db, auth, team_id):
        raise fastapi.HTTPException(
            status_code=403,
            detail={
                'error': 'owner_team_forbidden',
                'message': 'Only an admin or a member of the owner team '
                'can write a swarm of that team',
            },
        )


async def with_owner_teams(
    db: graph.Graph, org_id: str, rows: list[Row]
) -> list[Row]:
    """Add ``owner_team`` to each row."""
    found = await teams.by_id(
        db, org_id, sorted({r['owner_team_id'] for r in rows})
    )
    return [{**r, 'owner_team': found.get(r['owner_team_id'])} for r in rows]


async def _response(db: graph.Graph, org_id: str, row: Row) -> Row:
    return (await with_owner_teams(db, org_id, [row]))[0]


async def owner_and_agent(
    db: graph.Graph,
    org_id: str,
    team_slug: str,
    agent_slug: str,
    auth: permissions.AuthContext,
) -> tuple[str, str]:
    """Return the ids of the owner team and the agent, or raise: both
    must be in the org, and the caller an admin or a member of the
    team."""
    team = (await teams.ids_by_slug(db, org_id, [team_slug])).get(team_slug)
    if team is None:
        raise _unprocessable(f'Team {team_slug!r} is not in the org')
    agents = await db.execute(
        _AGENT_QUERY, {'slug': agent_slug, 'org': org_id}, ['id']
    )
    if not agents:
        raise _unprocessable(f'Agent {agent_slug!r} is not in the org')
    await require_owner(db, auth, team)
    return team, str(graph.parse_agtype(agents[0]['id']))


async def _fields(
    db: graph.Graph,
    org_id: str,
    data: SwarmWrite,
    auth: permissions.AuthContext,
) -> swarms.Fields:
    """Return the fields of a write (see :func:`owner_and_agent`)."""
    team, agent = await owner_and_agent(
        db, org_id, data.owner_team, data.agent, auth
    )
    return swarms.Fields(
        name=data.name,
        description=data.description,
        owner_team_id=team,
        agent_id=agent,
        slack_notify=data.slack_notify,
        slack_channel=data.slack_channel,
    )


async def _validated(
    runners: harness.HarnessStore,
    org_id: str,
    definition: Row,
    files: abc.Collection[str],
) -> Row:
    """Validate a definition and the paths of its files with the
    marketplaces of the org, or raise 422 ``invalid_definition``."""
    _, config = await platform.load(runners, org_id)
    try:
        return validation.validate(
            definition, config.allowed_marketplaces, files
        )
    except validation.InvalidDefinition as err:
        raise _unprocessable(
            {'error': 'invalid_definition', 'errors': err.errors}
        ) from err


def check_valid(definition: Row) -> None:
    """Validate the stored definition of an active version with the
    models of today. A version stored before a model change can fail
    (for example, a ``jira`` action). Activation validated the files,
    so this check reads no git: a git outage must not stop a run.

    Raises:
        422: ``invalid_definition``.

    """
    try:
        workflow.WorkflowConfiguration.model_validate(definition)
    except pydantic.ValidationError as err:
        raise _unprocessable(
            {
                'error': 'invalid_definition',
                'errors': [
                    f'{".".join(str(p) for p in item["loc"]) or "<root>"}: '
                    f'{item["msg"]}'
                    for item in err.errors()
                ],
            }
        ) from err


async def _check_runnable(
    db: graph.Graph,
    runners: harness.HarnessStore,
    org_id: str,
    org_slug: str,
    swarm: Row,
    version: Row,
    auth: permissions.AuthContext,
) -> list[models.AgentPlugin]:
    """The gates of a version that is about to run shell commands as
    the agent: an activation, or a dry run of a version that is not
    active. Return the plugins of the definition, pinned. The files of
    a sourced version are the paths of its git tree.

    Raises:
        403: ``owner_team_forbidden``, or the version pushes to the
            default branch and the caller lacks
            ``swarm:push_default_branch``.
        422: ``invalid_definition``, or a plugin cannot be pinned.
        502: ``source_unreadable``: git cannot be read.

    """
    await require_owner(db, auth, swarm['owner_team_id'])
    try:
        paths = await sources.paths(
            await _readers(db, org_slug, version), version
        )
    except sources.SyncError as err:
        raise source_unreadable(err) from err
    await _validated(runners, org_id, version['definition'], paths)
    if validation.pushes_default_branch(version['definition']) and not (
        auth.is_admin
        or permissions.holds('swarm:push_default_branch', auth.permissions)
    ):
        raise fastapi.HTTPException(
            status_code=403,
            detail='Permission denied: swarm:push_default_branch required '
            'to run a version that pushes to the default branch',
        )
    return await pinned_plugins(runners, org_id, version['definition'])


async def pinned_plugins(
    runners: harness.HarnessStore, org_id: str, definition: Row
) -> list[models.AgentPlugin]:
    """Pin the ``enabled_plugins`` of a definition to the synced
    marketplaces of the org, as an agent version pins its plugins. The
    claim gives them to the runner, so the engine clones no marketplace.

    The allowlist of the org is checked again here, because an admin
    can remove a marketplace after the version is activated (#1433).

    Raises:
        422: A marketplace or a plugin is missing, or not synced;
            ``invalid_definition``: a marketplace is not allowed now.

    """
    requested = [
        models.AgentPlugin(marketplace=marketplace, plugin=plugin)
        for marketplace, plugin in validation.enabled_plugins(definition)
    ]
    if not requested:
        return []
    _, config = await platform.load(runners, org_id)
    if errors := swarm_validation.refused_marketplaces(
        (p.marketplace for p in requested), config.allowed_marketplaces
    ):
        raise _unprocessable({'error': 'invalid_definition', 'errors': errors})
    found = {row['slug']: row for row in await runners.marketplaces(org_id)}
    try:
        return platform.pin_plugins(
            requested, [], found, config.default_plugins
        )
    except ValueError as err:
        raise _unprocessable(str(err)) from err


async def _version(
    runners: harness.HarnessStore,
    org_id: str,
    data: SwarmWrite,
    auth: permissions.AuthContext,
) -> swarms.Version:
    """Validate the definition; return the draft to write, or raise 422.
    The name and description of the definition are the swarm's."""
    definition = await _validated(
        runners,
        org_id,
        {
            **data.definition,
            'name': data.name,
            'description': data.description or None,
        },
        data.files,
    )
    version = swarms.Version(definition, data.files, auth.principal_name)
    if version.size > validation.MAX_VERSION_BYTES:
        raise _unprocessable('The version is larger than 10 MiB')
    return version


async def _run_responses(
    store: swarms.SwarmStore, runs: list[Row]
) -> list[Row]:
    """Add the counts and the cost to each run."""
    totals = await store.totals([run['id'] for run in runs])
    return [{**run, **totals[run['id']]} for run in runs]


async def _swarm_run(
    store: swarms.SwarmStore, org_id: str, slug: str, run_id: uuid.UUID
) -> tuple[Row, Row]:
    """Return the swarm and its run, or raise 404."""
    swarm = await _swarm(store, org_id, slug)
    run = await store.run(org_id, run_id)
    if run is None or run['swarm_id'] != swarm['id']:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Run {run_id} not found'
        )
    return swarm, run


async def _fresh(
    store: swarms.SwarmStore, org_id: str, run_id: uuid.UUID
) -> Row:
    """Read a run again, with its counts and cost."""
    run = await store.run(org_id, run_id)
    if run is None:  # pragma: no cover - a run is never deleted here
        raise fastapi.HTTPException(status_code=404)
    return (await _run_responses(store, [run]))[0]


# --- Swarms ------------------------------------------------------------


@swarms_router.get('/', response_model=list[Swarm])
async def list_swarms(
    org_id: OrgId, db: graph.Pool, store: swarms.Store, _: ReadAuth
) -> list[Row]:
    """Return the swarms of the organization, by name."""
    return await with_owner_teams(db, org_id, await store.list_all(org_id))


@swarms_router.post('/', status_code=201, response_model=Swarm)
async def create_swarm(
    org_id: OrgId,
    data: SwarmCreate,
    db: graph.Pool,
    store: swarms.Store,
    runners: harness.Store,
    auth: WriteAuth,
) -> Row:
    """Make a swarm with its draft version 1.

    Raises:
        403: ``owner_team_forbidden``.
        409: The slug is in use in the org.
        422: The slug is not valid, the team or the agent is not in the
            org, a file is not valid, or ``invalid_definition``.

    """
    slug = validation.slug(data.slug or slugify.slugify(data.name))
    if not validation.check_slug(slug):
        raise _unprocessable(f'Slug {slug!r} is not valid')
    fields = await _fields(db, org_id, data, auth)
    version = await _version(runners, org_id, data, auth)
    with conflict_on_unique_violation(f'Swarm {slug!r} already exists'):
        await store.create(org_id, slug, fields, version)
    return await _response(db, org_id, await _swarm(store, org_id, slug))


class SwarmToml(pydantic.BaseModel):
    definition: dict[str, typing.Any] = pydantic.Field(
        description='The content of workflow.toml, as JSON.'
    )


class SwarmTomlText(pydantic.BaseModel):
    toml: str


@swarms_router.get('/schema')
async def get_swarm_schema(_: ReadAuth) -> dict[str, typing.Any]:
    """Return the JSON Schema of a definition, for the editor."""
    return validation.json_schema()


@swarms_router.post('/toml', response_model=SwarmTomlText)
async def render_swarm_toml(data: SwarmToml, _: ReadAuth) -> Row:
    """Return a definition as ``workflow.toml`` text. The definition is
    not validated, so the editor can show a draft that is not valid.

    Raises:
        422: A value has no TOML form.

    """
    try:
        return {'toml': validation.to_toml(data.definition)}
    except (TypeError, ValueError) as err:
        raise _unprocessable(str(err)) from err


@swarms_router.get('/{slug}', response_model=Swarm)
async def get_swarm(
    org_id: OrgId, slug: str, db: graph.Pool, store: swarms.Store, _: ReadAuth
) -> Row:
    """Return the swarm with the slug ``slug``, with its owner team and
    its active and draft version numbers.

    Raises:
        404: No such swarm.

    """
    return await _response(db, org_id, await _swarm(store, org_id, slug))


@swarms_router.put('/{slug}', response_model=Swarm)
async def save_swarm(
    org_id: OrgId,
    slug: str,
    data: SwarmWrite,
    db: graph.Pool,
    store: swarms.Store,
    runners: harness.Store,
    auth: WriteAuth,
) -> Row:
    """Change the swarm and write its draft version. The first save
    after an activation starts a new draft.

    Raises:
        403: ``owner_team_forbidden`` for the new or the current owner
            team.
        404: No such swarm.
        409: ``sourced``: a sourced swarm is read-only.
        422: See :func:`create_swarm`.

    """
    current = await _swarm(store, org_id, slug)
    if current['origin'] != 'imbi':
        raise conflict('sourced', 'A sourced swarm is read-only')
    await require_owner(db, auth, current['owner_team_id'])
    fields = await _fields(db, org_id, data, auth)
    version = await _version(runners, org_id, data, auth)
    if not await store.save(org_id, current, fields, version):
        raise fastapi.HTTPException(
            status_code=404, detail=f'Swarm {slug!r} not found'
        )
    return await _response(db, org_id, await _swarm(store, org_id, slug))


@swarms_router.put('/{slug}/slack', response_model=Swarm)
async def set_swarm_slack(
    org_id: OrgId,
    slug: str,
    data: SwarmSlack,
    db: graph.Pool,
    store: swarms.Store,
    auth: WriteAuth,
) -> Row:
    """Change only the Slack notice settings of a swarm. A sourced
    swarm can change them too: a sync keeps them.

    Raises:
        403: ``owner_team_forbidden``.
        404: No such swarm.
        422: The channel is not valid.

    """
    current = await _swarm(store, org_id, slug)
    await require_owner(db, auth, current['owner_team_id'])
    if not await store.set_slack(
        org_id, current, data.slack_notify, data.slack_channel
    ):
        raise fastapi.HTTPException(
            status_code=404, detail=f'Swarm {slug!r} not found'
        )
    return await _response(db, org_id, await _swarm(store, org_id, slug))


@swarms_router.delete('/{slug}', status_code=204)
async def delete_swarm(
    org_id: OrgId,
    slug: str,
    db: graph.Pool,
    store: swarms.Store,
    storage_client: storage.InjectStorageClient,
    auth: WriteAuth,
) -> None:
    """Delete a swarm and its ended runs, and their workspace archives.
    Its tickets stay.

    Raises:
        403: ``owner_team_forbidden``.
        404: No such swarm.
        409: ``sourced``: remove a sourced swarm from its source (a
            swarm of a removed source can be deleted);
            ``open_runs``: a run of the swarm has not ended.

    """
    swarm = await _swarm(store, org_id, slug)
    if swarm['origin'] != 'imbi' and await store.source_exists(
        org_id, swarm['origin']
    ):
        raise conflict('sourced', 'A sourced swarm is read-only')
    await require_owner(db, auth, swarm['owner_team_id'])
    if await store.has_open_runs(org_id, swarm['id']):
        raise conflict('open_runs', 'A run of the swarm has not ended')
    result = await store.delete(
        org_id,
        swarm,
        functools.partial(workspaces.delete, storage_client),
    )
    if result == 'missing':
        raise fastapi.HTTPException(
            status_code=404, detail=f'Swarm {slug!r} not found'
        )
    if result == 'open_runs':
        raise conflict('open_runs', 'A run of the swarm has not ended')


@swarms_router.get('/{slug}/versions', response_model=list[SwarmVersion])
async def list_swarm_versions(
    org_id: OrgId, slug: str, store: swarms.Store, _: ReadAuth
) -> list[Row]:
    """Return the versions of a swarm, newest first."""
    swarm = await _swarm(store, org_id, slug)
    return await store.versions(org_id, swarm['id'])


@swarms_router.get(
    '/{slug}/versions/{version}', response_model=SwarmVersionDetail
)
async def get_swarm_version(
    org_id: OrgId, slug: str, version: int, store: swarms.Store, _: ReadAuth
) -> Row:
    """Return a version with its definition and files."""
    swarm = await _swarm(store, org_id, slug)
    row = await store.version(org_id, swarm['id'], version)
    if row is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Version {version} not found'
        )
    return {
        **row,
        'pushes_default_branch': validation.pushes_default_branch(
            row['definition']
        ),
    }


@swarms_router.get(
    '/{slug}/versions/{version}/export',
    response_class=fastapi.responses.Response,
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
async def export_swarm_version(
    org_id: OrgId,
    org_slug: str,
    slug: str,
    version: int,
    db: graph.Pool,
    store: swarms.Store,
    _: ReadAuth,
) -> fastapi.responses.Response:
    """Return the directory of a version as a ``.tar.gz``: its
    ``workflow.toml`` and its other files, under ``<slug>/``. The files
    of a sourced version are read from git at its commit.

    Raises:
        404: The swarm or the version is not found.
        422: A value of the definition has no TOML form.
        502: ``source_unreadable``: git cannot be read.

    """
    swarm = await _swarm(store, org_id, slug)
    row = await store.version(org_id, swarm['id'], version)
    if row is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Version {version} not found'
        )
    try:
        toml = validation.to_toml(row['definition'])
    except (TypeError, ValueError) as err:
        raise _unprocessable(str(err)) from err
    try:
        files = await sources.files(await _readers(db, org_slug, row), row)
    except sources.SyncError as err:
        raise source_unreadable(err) from err
    files['workflow.toml'] = toml.encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        for path, data in sorted(files.items()):
            info = tarfile.TarInfo(f'{slug}/{path}')
            info.size = len(data)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
    return fastapi.responses.Response(
        buffer.getvalue(),
        media_type='application/gzip',
        headers={
            'Content-Disposition': (
                f'attachment; filename="{slug}-v{version}.tar.gz"'
            )
        },
    )


@swarms_router.post('/{slug}/activate', response_model=Swarm)
async def activate_swarm(
    org_id: OrgId,
    org_slug: str,
    slug: str,
    data: SwarmActivate,
    db: graph.Pool,
    store: swarms.Store,
    runners: harness.Store,
    auth: WriteAuth,
) -> Row:
    """Make the draft ``version`` the active version.

    An active version runs shell commands and Python callables as the
    agent in each selected repository. A version that clones and has
    ``create_pull_request = false`` pushes to the default branch, and
    needs ``swarm:push_default_branch`` too (D6).

    Raises:
        403: ``owner_team_forbidden``; ``internal_accountable`` (see
            :func:`autonomous.refuse_internal`); or the version pushes
            to the default branch and the caller lacks
            ``swarm:push_default_branch``.
        404: No such swarm or version.
        409: ``not_draft``: the version is not the draft, or a save
            changed it while the gates ran. ``draft_changed``: a save
            changed the draft after the caller read ``updated_at``.
        422: ``invalid_definition``: the definition is not valid now
            (for example a marketplace is no longer allowed), or a plugin
            cannot be pinned.
        502: ``source_unreadable``: git cannot be read.

    """
    activator = auth.accountable_principal
    autonomous.refuse_internal(activator, 'a swarm')
    swarm = await _swarm(store, org_id, slug)
    row = await store.version(org_id, swarm['id'], data.version)
    if row is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Version {data.version} not found'
        )
    if row['state'] != 'draft':
        raise conflict('not_draft', f'Version {data.version} is not a draft')
    _check_unchanged(row, data.version, data.updated_at)
    await _check_runnable(db, runners, org_id, org_slug, swarm, row, auth)
    # The store compares ``updated_at`` again in its transaction.
    if not await store.activate(
        org_id,
        swarm['id'],
        data.version,
        activator,
        data.updated_at,
    ):
        raise conflict(
            'not_draft',
            f'Version {data.version} is not a draft, or it changed since '
            'the checks; try again',
        )
    return await _response(db, org_id, await _swarm(store, org_id, slug))


def source_unreadable(err: sources.SyncError) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=502,
        detail={
            'error': 'source_unreadable',
            'message': marketplaces.safe_text(str(err)),
        },
    )


async def _version_row(
    store: swarms.SwarmStore, org_id: str, swarm: Row, number: int
) -> Row:
    return await fetch_or_404(
        store.version,
        org_id,
        swarm['id'],
        number,
        detail=f'Version {number} not found',
    )


async def _readers(
    db: graph.Graph, org_slug: str, *versions: Row | None
) -> marketplaces.Readers:
    """The readers of the org when a version is in git, else none."""
    if any(v and v['source_commit_sha'] for v in versions):
        return await marketplaces.organization_readers(db, org_slug)
    return marketplaces.Readers([], [])


@swarms_router.get(
    '/{slug}/versions/{version}/diff', response_model=SwarmVersionDiff
)
async def diff_swarm_version(
    org_id: OrgId,
    org_slug: str,
    slug: str,
    version: int,
    db: graph.Pool,
    store: swarms.Store,
    _: ReadAuth,
    base: typing.Annotated[int | None, fastapi.Query(ge=1)] = None,
) -> Row:
    """Compare a version with ``base`` (default: the active version), for
    the review before an activation. The files of a sourced version are
    read from git at its commit.

    Raises:
        404: No such swarm or version.
        502: ``source_unreadable``: git cannot be read.

    """
    swarm = await _swarm(store, org_id, slug)
    head = await _version_row(store, org_id, swarm, version)
    # An explicit base is compared even when it is the version itself.
    number = base or (
        swarm['active_version'] if swarm['active_version'] != version else None
    )
    old: Row | None = None
    if number == version:
        old = head  # One read: the same version shows no change.
    elif number:
        old = await _version_row(store, org_id, swarm, number)
    try:
        return await sources.diff(
            await _readers(db, org_slug, head, old), old, head
        )
    except sources.SyncError as err:
        raise source_unreadable(err) from err


@swarms_router.post('/{slug}/duplicate', status_code=201, response_model=Swarm)
async def duplicate_swarm(
    org_id: OrgId,
    org_slug: str,
    slug: str,
    data: SwarmDuplicate,
    db: graph.Pool,
    store: swarms.Store,
    runners: harness.Store,
    auth: WriteAuth,
) -> Row:
    """Copy a version into a new swarm that Imbi owns, with a draft
    version 1 ("Duplicate as editable"). The files of a sourced version
    are read from git at its commit.

    Raises:
        403: ``owner_team_forbidden``.
        404: No such swarm or version.
        409: The slug is in use in the org.
        422: The slug is not valid, ``invalid_definition``, or a file
            of the version has a path or a content that an edit refuses.
        502: ``source_unreadable``: git cannot be read.

    """
    if not validation.check_slug(data.slug):
        raise _unprocessable(f'Slug {data.slug!r} is not valid')
    swarm = await _swarm(store, org_id, slug)
    await require_owner(db, auth, swarm['owner_team_id'])
    number = data.version or swarm['active_version'] or swarm['draft_version']
    row = await _version_row(store, org_id, swarm, number)
    try:
        found = await sources.files(await _readers(db, org_slug, row), row)
    except sources.SyncError as err:
        raise source_unreadable(err) from err
    # A file in git can have a path or a content that an edit refuses.
    try:
        files = {path: _utf8(path, data) for path, data in found.items()}
        _check_files(files)
    except ValueError as err:
        raise _unprocessable(str(err)) from err
    name = data.name or swarm['name']
    # A sync sets the swarm description from its newest draft: copy the
    # description of the selected version.
    description = row['definition'].get('description') or ''
    definition = await _validated(
        runners,
        org_id,
        {
            **row['definition'],
            'name': name,
            'description': description or None,
        },
        files,
    )
    version = swarms.Version(definition, files, auth.principal_name)
    if version.size > validation.MAX_VERSION_BYTES:
        raise _unprocessable('The version is larger than 10 MiB')
    fields = swarms.Fields(
        name=name,
        description=description,
        owner_team_id=swarm['owner_team_id'],
        agent_id=swarm['agent_id'],
        slack_notify=swarm['slack_notify'],
        slack_channel=swarm['slack_channel'],
    )
    with conflict_on_unique_violation(f'Swarm {data.slug!r} already exists'):
        await store.create(org_id, data.slug, fields, version)
    return await _response(db, org_id, await _swarm(store, org_id, data.slug))


# --- Runs --------------------------------------------------------------


async def _check_model(db: graph.Graph, org_id: str, team_id: str) -> None:
    """Refuse a run whose model the claim cannot use: the claim picks
    the default of the owner team, then of the org.

    Raises:
        409: ``unsupported_driver``, ``endpoint_refused``,
            ``not_configured``, or another
            :class:`llm_resolve.ModelUnusable` reason.

    """
    try:
        await platform.resolve(db, org_id, team_id=team_id)
    except llm_resolve.ModelUnusable as err:
        raise conflict(err.reason, err.message) from err


@swarms_router.post('/{slug}/runs', status_code=201, response_model=SwarmRun)
async def start_swarm_run(
    org_id: OrgId,
    org_slug: str,
    slug: str,
    data: SwarmRunStart,
    db: graph.Pool,
    store: swarms.Store,
    runners: harness.Store,
    tasks: tickets.Store,
    auth: RunAuth,
) -> Row:
    """Start a run in ``selecting``, with its planner ticket.

    The planner acts for the starter, so it sees only the projects that
    the starter can read. The project runs act for the person who
    activated the version. A dry run can use the draft: the starter then
    passes the gates of an activation (``swarm:write``, the owner team,
    the validation, ``swarm:push_default_branch``), and the project runs
    act for the starter.

    Raises:
        403: The caller cannot read projects; ``internal_accountable``
            (see :func:`start_run`).
        404: No such swarm or version.
        409: ``draft_changed``: ``updated_at`` does not match the
            version; ``no_active_version``; ``version_not_active`` (only a dry
            run can name the draft; no run can name a retired version);
            ``unsupported_driver`` or another model error (see
            :func:`_check_model`); or the agent is disabled.
        422: ``invalid_definition``: the stored definition is not valid
            now; ``too_many_projects``; ``cost_limit_too_high``; a project
            or the project type is not in the org.
        502: ``source_unreadable``: git cannot be read (a draft only).

    """
    # Before the gates of a draft, so that they cannot hide this error.
    # start_run keeps the check for its other callers.
    autonomous.refuse_internal(auth.accountable_principal, 'a swarm')
    swarm = await _swarm(store, org_id, slug)
    number = data.version or swarm['active_version']
    if number is None:
        raise conflict('no_active_version', 'The swarm has no active version')
    version = await store.version(org_id, swarm['id'], number)
    if version is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Version {number} not found'
        )
    active = version['state'] == 'active'
    if version['state'] == 'retired' or not (active or data.options.dry_run):
        raise conflict(
            'version_not_active',
            f'Version {number} is {version["state"]}; a dry run can use '
            'the draft',
        )
    # The run snapshots this read, so the check holds to the end.
    if data.updated_at is not None:
        _check_unchanged(version, number, data.updated_at)
    for needed in ('project:read', *(() if active else ('swarm:write',))):
        if not (auth.is_admin or permissions.holds(needed, auth.permissions)):
            raise fastapi.HTTPException(
                status_code=403, detail=f'Permission denied: {needed} required'
            )
    if active:
        # A version stored before a model change can fail the
        # validation of today (for example, a ``jira`` action).
        check_valid(version['definition'])
        plugins = await pinned_plugins(runners, org_id, version['definition'])
    else:
        plugins = await _check_runnable(
            db, runners, org_id, org_slug, swarm, version, auth
        )
    return await start_run(
        db,
        store,
        tasks,
        org_slug,
        swarm,
        version,
        data,
        plugins,
        started_by=auth.accountable_principal,
    )


async def _active_initiative(db: graph.Graph, org_id: str, key: str) -> str:
    """Return the key of the initiative ``key`` of the org.

    Raises:
        409: ``initiative_closed``: the initiative is not active.
        422: ``initiative_not_found``.

    """
    row = await initiatives.get(db, org_id, key)
    if row is None:
        raise _unprocessable(
            {
                'error': 'initiative_not_found',
                'message': f'Initiative {key!r} is not in the org',
            }
        )
    if row['status'] != 'active':
        raise conflict(
            'initiative_closed', f'Initiative {key!r} is done or cancelled'
        )
    return str(row['key'])


async def start_run(
    db: graph.Graph,
    store: swarms.SwarmStore,
    tasks: tickets.TicketStore,
    org_slug: str,
    swarm: Row,
    version: Row,
    data: SwarmRunStart,
    plugins: list[models.AgentPlugin],
    *,
    started_by: str,
    run_id: uuid.UUID | None = None,
    origin: Row | None = None,
    before_insert: swarm_store.BeforeInsert | None = None,
) -> Row:
    """Start a run of ``version`` in ``selecting``, with its planner
    ticket, after the caller checked who can start it.

    The project runs act for the activator of an active version, else
    for ``started_by``. ``origin`` records the workflow step that
    started the run; its tickets copy its depth and lineage.
    ``before_insert`` runs in the transaction of the insert
    (:meth:`swarms.SwarmStore.create_run`).

    Raises:
        403: ``internal_accountable``: ``started_by``, or the activator
            of an active version, is one of Imbi's own service accounts
            (see :func:`autonomous.refuse_internal`).
        409: The model cannot be used (see :func:`_check_model`).
        422: ``too_many_projects``; ``cost_limit_too_high``; a project or
            the project type is not in the org.

    """
    autonomous.refuse_internal(started_by, 'a swarm')
    org_id: str = swarm['organization_id']
    number: int = version['version']
    active = version['state'] == 'active'
    accountable = version['activated_by'] if active else started_by
    # A version activated before #1310 can have an internal activator.
    autonomous.refuse_internal(accountable, 'a swarm')
    _, settings = await service.organization(db, org_id)
    org_limit = settings.max_cost_per_run
    cost_limit = data.options.cost_limit
    if cost_limit is None:
        cost_limit = org_limit
    elif org_limit is not None and cost_limit > org_limit:
        raise _unprocessable(
            {
                'error': 'cost_limit_too_high',
                'message': f'The organization limit is {org_limit}',
            }
        )
    target = data.target
    candidates: list[str] | None = None
    if target.project_ids is not None:
        if len(target.project_ids) > settings.max_projects_per_run:
            raise _unprocessable({'error': 'too_many_projects'})
        found = await tickets_api.project_slugs(
            db, org_slug, target.project_ids
        )
        candidates = [project_id for project_id, _ in found]
    if target.project_type is not None:
        await tickets_api.require_project_type(db, org_id, target.project_type)
    await _check_model(db, org_id, swarm['owner_team_id'])
    initiative = (
        await _active_initiative(db, org_id, data.initiative)
        if data.initiative is not None
        else None
    )
    run = await store.create_run(
        {
            'id': run_id or uuid.uuid4(),
            'organization_id': org_id,
            'swarm_id': swarm['id'],
            'version': number,
            'target': {
                **target.model_dump(mode='json', exclude_defaults=True),
                **({'project_ids': candidates} if candidates else {}),
            },
            'options': {
                **data.options.model_dump(mode='json'),
                'cost_limit': None if cost_limit is None else str(cost_limit),
            },
            'started_by': started_by,
            'accountable': accountable,
            'cost_limit': cost_limit,
            'candidates': candidates,
            'plugins': [p.model_dump(mode='json') for p in plugins],
            'origin': origin,
            # The content that passed the gates above: a save of the
            # draft after this does not reach the run.
            'snapshot': {
                'definition': version['definition'],
                'files': {f['path']: f['content'] for f in version['files']},
            },
        },
        before_insert,
    )
    try:
        planner = await service.make_ticket(
            db,
            tasks,
            org_slug,
            swarm,
            run,
            kind=service.PLANNER_KIND,
            title=f'{swarm["name"]}: select projects',
            key='planner',
            accountable=started_by,
            initiative=initiative,
        )
    except BaseException:
        failed = await store.set_run_state(
            run['id'], 'failed', 'planner_not_made', ('selecting',)
        )
        if failed is not None:
            await service.publish(failed)
        raise
    try:
        await store.set_planner(run['id'], planner['id'])
    except BaseException:
        # No run may wait without its planner, and no planner may run
        # without its run.
        failed = await store.set_run_state(
            run['id'], 'failed', 'planner_not_linked', ('selecting',)
        )
        if failed is not None:
            await service.publish(failed)
        with contextlib.suppress(Exception):
            await tasks.set_control(
                org_id,
                planner['short_id'],
                'cancel',
                service.ACTOR,
                'planner_not_linked',
            )
        raise
    response = await _fresh(store, org_id, run['id'])
    await service.publish(response)
    return response


@swarms_router.get('/{slug}/runs', response_model=list[SwarmRun])
async def list_swarm_runs(
    org_id: OrgId,
    slug: str,
    store: swarms.Store,
    _: ReadAuth,
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=100)] = 50,
) -> list[Row]:
    """Return the runs of a swarm, newest first."""
    swarm = await _swarm(store, org_id, slug)
    return await _run_responses(
        store, await store.runs(org_id, swarm['id'], limit)
    )


def _may_read_tickets(auth: permissions.AuthContext) -> bool:
    """Return whether the caller can read ticket text (notices)."""
    return auth.is_admin or permissions.holds('ticket:read', auth.permissions)


@swarms_router.get('/{slug}/runs/{run_id}', response_model=SwarmRun)
async def get_swarm_run(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    store: swarms.Store,
    auth: ReadAuth,
) -> Row:
    """Return run ``run_id`` of the swarm with the slug ``slug``: its
    state, its project counts by state, and its cost. When the run has
    a reason, admins and callers with the ``ticket:read`` permission
    also get the newest warning notice of its planner ticket.

    Raises:
        404: No such swarm, or the run is not a run of the swarm.

    """
    run = (await _swarm_run(store, org_id, slug, run_id))[1]
    response = (await _run_responses(store, [run]))[0]
    planner = run['planner_ticket_id']
    if run['reason'] and planner and _may_read_tickets(auth):
        notices = await tickets.log.last_notices(org_id, [str(planner)])
        response['planner_notice'] = notices.get(str(planner))
    return response


@swarms_router.get(
    '/{slug}/runs/{run_id}/selections', response_model=list[SwarmSelection]
)
async def list_swarm_run_selections(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    store: swarms.Store,
    _: ReadAuth,
) -> list[Row]:
    """Return the row of each project that the planner checked."""
    await _swarm_run(store, org_id, slug, run_id)
    return await store.selections(org_id, run_id)


@swarms_router.get(
    '/{slug}/runs/{run_id}/project-runs', response_model=list[SwarmProjectRun]
)
async def list_swarm_project_runs(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    store: swarms.Store,
    auth: ReadAuth,
) -> list[Row]:
    """Return each attempt of each selected project, with its ticket
    and the newest warning notice of that ticket. The notice is ticket
    text, so it is only filled for admins and for callers with the
    ``ticket:read`` permission."""
    await _swarm_run(store, org_id, slug, run_id)
    rows = await store.project_runs(org_id, run_id)
    if not _may_read_tickets(auth):
        return rows
    notices = await tickets.log.last_notices(
        org_id, [str(r['ticket_id']) for r in rows if r['ticket_id']]
    )
    return [
        {**r, 'last_notice': notices.get(str(r['ticket_id']))} for r in rows
    ]


@swarms_router.post('/{slug}/runs/{run_id}/pause', response_model=SwarmRun)
async def pause_swarm_run(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    db: graph.Pool,
    store: swarms.Store,
    tasks: tickets.Store,
    _: RunAuth,
) -> Row:
    """Stop new claims: no project run starts, and the queued ones wait.
    The project runs in progress finish.

    Raises:
        404: No such swarm or run.
        409: ``not_running``.

    """
    run = (await _swarm_run(store, org_id, slug, run_id))[1]
    if run['state'] not in swarm_store.DISPATCHING:
        raise conflict('not_running', f'The run is {run["state"]}')
    await service.pause(db, store, tasks, run, 'paused_by_person')
    return await _fresh(store, org_id, run_id)


@swarms_router.post('/{slug}/runs/{run_id}/resume', response_model=SwarmRun)
async def resume_swarm_run(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    db: graph.Pool,
    store: swarms.Store,
    tasks: tickets.Store,
    _: RunAuth,
) -> Row:
    """Start project runs again in a paused run.

    Raises:
        404: No such swarm or run.
        409: ``not_paused``.

    """
    run = (await _swarm_run(store, org_id, slug, run_id))[1]
    if await service.resume(db, store, tasks, run) is None:
        raise conflict('not_paused', f'The run is {run["state"]}')
    return await _fresh(store, org_id, run_id)


@swarms_router.post('/{slug}/runs/{run_id}/cancel', response_model=SwarmRun)
async def cancel_swarm_run(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    store: swarms.Store,
    tasks: tickets.Store,
    _: RunAuth,
) -> Row:
    """Cancel the planner and the project runs that are not finished.
    A repeat on a cancelled run cancels what an earlier cancel left
    open, for example after an error. On a failed run, cancel the
    tickets that still run; the run stays ``failed``.

    Raises:
        404: No such swarm or run.
        409: ``run_ended``: the run finished, or it failed and has no
            open ticket.

    """
    run = (await _swarm_run(store, org_id, slug, run_id))[1]
    if await service.cancel(store, tasks, run) is None:
        raise conflict('run_ended', f'The run is {run["state"]}')
    return await _fresh(store, org_id, run_id)


@swarms_router.post(
    '/{slug}/runs/{run_id}/retry-failed', response_model=SwarmRun
)
async def retry_failed_swarm_project_runs(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    db: graph.Pool,
    store: swarms.Store,
    tasks: tickets.Store,
    _: RunAuth,
) -> Row:
    """Add an attempt for each project whose last attempt is ``failed``
    or ``interrupted``. A retry of an ``interrupted`` project run can
    repeat an external write. A finished run runs again.

    Raises:
        404: No such swarm or run.
        409: ``nothing_to_retry``, or the run is cancelled, failed, or
            paused.

    """
    run = (await _swarm_run(store, org_id, slug, run_id))[1]
    if run['state'] in ('cancelled', 'failed', 'paused'):
        raise conflict('run_not_open', f'The run is {run["state"]}')
    if not await store.retry_failed(run):
        raise conflict('nothing_to_retry', 'No project run failed')
    await service.reconcile(db, store, tasks, run_id, org_id)
    return await _fresh(store, org_id, run_id)


async def _open_attempt(
    store: swarms.SwarmStore,
    org_id: str,
    slug: str,
    run_id: uuid.UUID,
    project_run_id: uuid.UUID,
) -> tuple[Row, Row, Row]:
    """Return the swarm, the run, and the project run, when the run can
    get a new attempt."""
    swarm, run = await _swarm_run(store, org_id, slug, run_id)
    project_run = await fetch_or_404(
        store.project_run,
        org_id,
        run_id,
        project_run_id,
        detail=f'Project run {project_run_id} not found',
    )
    if run['state'] in ('cancelled', 'failed', 'paused'):
        raise conflict('run_not_open', f'The run is {run["state"]}')
    return swarm, run, project_run


async def _add_attempt(
    db: graph.Pool,
    store: swarms.SwarmStore,
    tasks: tickets.TicketStore,
    run: Row,
    project_run: Row,
    mode: swarm_store.AttemptMode,
    resume: Row | None = None,
) -> Row:
    if not await store.add_attempt(project_run, mode, resume):
        raise conflict(
            'not_last_attempt',
            'The project has a later attempt or an open project run',
        )
    await service.reconcile(
        db, store, tasks, run['id'], run['organization_id']
    )
    return await _fresh(store, run['organization_id'], run['id'])


@swarms_router.post(
    '/{slug}/runs/{run_id}/project-runs/{project_run_id}/resume',
    response_model=SwarmRun,
)
async def resume_swarm_project_run(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    project_run_id: uuid.UUID,
    db: graph.Pool,
    store: swarms.Store,
    tasks: tickets.Store,
    _: RunAuth,
) -> Row:
    """Add an attempt that starts at the failed action, in the workspace
    archive of this attempt. It keeps the recorded branch heads, so a
    branch that changed since then gives ``conflict``.

    Raises:
        404: No such swarm, run, or project run.
        409: ``run_not_open``; ``not_resumable``: the attempt did not
            fail, or has no archive, or its archive expired;
            ``workspace_format``: an engine of another archive format
            made the archive; ``not_last_attempt``.

    """
    _swarm, run, project_run = await _open_attempt(
        store, org_id, slug, run_id, project_run_id
    )
    manifest = project_run['workspace']
    if project_run['state'] != 'failed' or workspaces.expired(manifest):
        raise conflict(
            'not_resumable', 'The attempt has no workspace archive to resume'
        )
    if manifest['format'] != workspaces.FORMAT:
        raise conflict(
            'workspace_format',
            'The archive is of another engine version: retry instead',
        )
    return await _add_attempt(db, store, tasks, run, project_run, 'resume')


@swarms_router.post(
    '/{slug}/runs/{run_id}/project-runs/{project_run_id}/rerun-followup',
    response_model=SwarmRun,
)
async def rerun_swarm_project_run_followup(
    org_id: OrgId,
    slug: str,
    run_id: uuid.UUID,
    project_run_id: uuid.UUID,
    db: graph.Pool,
    store: swarms.Store,
    tasks: tickets.Store,
    _: RunAuth,
) -> Row:
    """Add an attempt that runs the followup stage again, on the pull
    request of this ended attempt, in a new clone of its branch. It
    reads the branch heads again, so it takes the commits that people
    pushed to the pull request.

    Raises:
        404: No such swarm, run, or project run.
        409: ``run_not_open``; ``project_run_open``;
            ``no_pull_request``: the attempt opened none;
            ``no_followup``: the version has no followup action;
            ``not_last_attempt``.

    """
    swarm, run, project_run = await _open_attempt(
        store, org_id, slug, run_id, project_run_id
    )
    if project_run['state'] in swarm_store.OPEN_STATES:
        raise conflict('project_run_open', 'The attempt has not ended')
    result: Row = project_run['result'] or {}
    number = result.get('pull_request_number')
    if number is None:
        raise conflict('no_pull_request', 'The attempt opened no pull request')
    version = await store.version(org_id, swarm['id'], run['version'])
    if not validation.has_followup((version or {}).get('definition') or {}):
        raise conflict('no_followup', 'The version has no followup action')
    return await _add_attempt(
        db,
        store,
        tasks,
        run,
        project_run,
        'rerun_followup',
        {'stage': 'followup', 'pull_request_number': number},
    )

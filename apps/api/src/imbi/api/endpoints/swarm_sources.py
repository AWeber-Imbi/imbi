"""Swarm source endpoints (ADR 0029, Sources).

A source is a git repository whose child directories of ``path`` each
hold a ``workflow.toml``. A sync makes one read-only swarm for each
directory, and a new draft version when the git tree of a directory
changed. A person activates each new version after a review of its diff
(``GET /swarms/{slug}/versions/{version}/diff``).

To add a source is to trust it: a person who can merge to the
repository can change what runs in each selected repository, after a
person activates the new version.
"""

import datetime
import pathlib
import typing
import uuid

import fastapi
import pydantic
import slugify

from imbi.api import harness, swarms
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import swarms as swarms_api
from imbi.api.endpoints._helpers import (
    conflict_on_unique_violation,
    fetch_or_404,
)
from imbi.api.swarms import sources, validation
from imbi.common import graph

OrgId = organizations.MemberOrgId
Row = swarms.Row

swarm_sources_router = fastapi.APIRouter(tags=['Swarms'])

ReadAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('swarm:read')),
]
SourceAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('swarm_source:write')),
]


class SourceLocation(pydantic.BaseModel):
    repository_url: pydantic.HttpUrl
    ref: str | None = pydantic.Field(
        default=None,
        max_length=255,
        description='A branch, a tag, or a commit. Empty: the default branch.',
    )
    path: str = pydantic.Field(
        default='',
        max_length=1000,
        description='The directory that holds the swarm directories. '
        'Empty: the root.',
    )

    @pydantic.field_validator('repository_url')
    @classmethod
    def _url(cls, url: pydantic.HttpUrl) -> pydantic.HttpUrl:
        # The URL is stored and shown: it must not carry a credential.
        if (
            url.scheme != 'https'
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError(
                'Give an https URL with no user, password, query, or fragment'
            )
        return url

    @pydantic.field_validator('ref')
    @classmethod
    def _ref(cls, ref: str | None) -> str | None:
        if ref and '\x00' in ref:
            raise ValueError('The ref must not contain a NUL character')
        return ref.strip() or None if ref else None

    @pydantic.field_validator('path')
    @classmethod
    def _path(cls, path: str) -> str:
        path = path.strip().strip('/')
        pure = pathlib.PurePosixPath(path)
        if path and (
            '\\' in path
            or '\x00' in path
            or str(pure) != path
            or any(part in ('.', '..') for part in pure.parts)
        ):
            raise ValueError(f'Path {path!r} is not valid')
        return path


class SourceCreate(SourceLocation):
    name: str = pydantic.Field(min_length=1, max_length=200)
    slug: str | None = pydantic.Field(
        default=None,
        max_length=100,
        description='Defaults to the name as a slug.',
    )
    owner_team: str = pydantic.Field(
        min_length=1,
        description='The slug of the team of the org that owns the '
        'swarms of the source.',
    )
    agent: str = pydantic.Field(
        min_length=1,
        description='The slug of the agent of the org that runs them.',
    )

    @pydantic.field_validator('name')
    @classmethod
    def _name(cls, name: str) -> str:
        if '\x00' in name:
            raise ValueError('The name must not contain a NUL character')
        return name


class SwarmRef(pydantic.BaseModel):
    slug: str
    name: str


class SwarmSourceResponse(pydantic.BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    repository_url: str
    ref: str | None
    path: str
    owner_team: swarms_api.SwarmTeamRef | None
    agent_id: str
    #: The commit of the last good sync. A failed sync keeps it.
    head_sha: str | None
    synced_at: datetime.datetime | None
    attempted_at: datetime.datetime | None
    #: Why the last sync failed; ``None`` when it read the repository.
    #: An invalid definition is in ``directories``, not here.
    sync_error: str | None
    directories: list[sources.SourceDirectory]
    swarm_count: int
    created_by: str
    created_at: datetime.datetime
    updated_at: datetime.datetime


class SwarmSourceDetail(SwarmSourceResponse):
    swarms: list[SwarmRef]


class SourceTest(pydantic.BaseModel):
    head_sha: str
    directories: list[sources.SourceDirectory]


async def _source(store: swarms.SwarmStore, org_id: str, slug: str) -> Row:
    return await fetch_or_404(
        store.source, org_id, slug, detail=f'Source {slug!r} not found'
    )


async def _detail(
    db: graph.Graph,
    store: swarms.SwarmStore,
    org_id: str,
    slug: str,
    source_id: uuid.UUID | None = None,
) -> Row:
    """With ``source_id``, a source that took the slug after a delete
    is not found."""
    row = await _source(store, org_id, slug)
    if source_id is not None and row['id'] != source_id:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Source {slug!r} not found'
        )
    return {
        **(await swarms_api.with_owner_teams(db, org_id, [row]))[0],
        'swarms': await store.source_swarms(org_id, row['id']),
    }


@swarm_sources_router.get('/', response_model=list[SwarmSourceResponse])
async def list_swarm_sources(
    org_id: OrgId, db: graph.Pool, store: swarms.Store, _: ReadAuth
) -> list[Row]:
    """Return the sources of the organization, by name."""
    return await swarms_api.with_owner_teams(
        db, org_id, await store.sources(org_id)
    )


@swarm_sources_router.post('/test', response_model=SourceTest)
async def test_swarm_source(
    org_id: OrgId,
    org_slug: str,
    data: SourceLocation,
    db: graph.Pool,
    runners: harness.Store,
    _: SourceAuth,
) -> Row:
    """Read and validate the swarm directories of a repository, and save
    nothing.

    Raises:
        502: ``source_unreadable``: the repository, the ref, or the path
            cannot be read.

    """
    try:
        snapshot = await sources.read(
            await sources.context(db, runners, org_slug, org_id),
            str(data.repository_url),
            data.ref,
            data.path,
        )
    except sources.SyncError as err:
        raise swarms_api.source_unreadable(err) from err
    return {'head_sha': snapshot.sha, 'directories': snapshot.directories}


@swarm_sources_router.post(
    '/', status_code=201, response_model=SwarmSourceDetail
)
async def create_swarm_source(
    org_id: OrgId,
    org_slug: str,
    data: SourceCreate,
    db: graph.Pool,
    store: swarms.Store,
    runners: harness.Store,
    auth: SourceAuth,
) -> Row:
    """Add a source and sync it. A failed sync does not stop the add;
    the response has ``sync_error``.

    Raises:
        403: ``owner_team_forbidden``.
        409: The slug is in use in the org.
        422: The slug is not valid, or the team or the agent is not in
            the org.

    """
    slug = validation.slug(data.slug or slugify.slugify(data.name))
    if not validation.check_slug(slug):
        raise fastapi.HTTPException(
            status_code=422, detail=f'Slug {slug!r} is not valid'
        )
    team, agent = await swarms_api.owner_and_agent(
        db, org_id, data.owner_team, data.agent, auth
    )
    # Before the write: a failed lookup must not leave a source behind.
    ctx = await sources.context(db, runners, org_slug, org_id)
    with conflict_on_unique_violation(f'Source {slug!r} already exists'):
        row = await store.create_source(
            {
                'id': uuid.uuid4(),
                'organization_id': org_id,
                'slug': slug,
                'name': data.name,
                'repository_url': str(data.repository_url),
                'ref': data.ref,
                'path': data.path,
                'owner_team_id': team,
                'agent_id': agent,
                'created_by': auth.principal_name,
            }
        )
    await sources.sync(store, ctx, row, auth.principal_name)
    return await _detail(db, store, org_id, slug, row['id'])


@swarm_sources_router.get('/{slug}', response_model=SwarmSourceDetail)
async def get_swarm_source(
    org_id: OrgId, slug: str, db: graph.Pool, store: swarms.Store, _: ReadAuth
) -> Row:
    """Return a source with the directories of its last good sync and
    its swarms."""
    return await _detail(db, store, org_id, slug)


@swarm_sources_router.post('/{slug}/sync', response_model=SwarmSourceDetail)
async def sync_swarm_source(
    org_id: OrgId,
    org_slug: str,
    slug: str,
    db: graph.Pool,
    store: swarms.Store,
    runners: harness.Store,
    auth: SourceAuth,
) -> Row:
    """Sync a source now ("Sync now"). A failed sync keeps the last good
    commit and sets ``sync_error``.

    Raises:
        404: No such source.

    """
    row = await _source(store, org_id, slug)
    ctx = await sources.context(db, runners, org_slug, org_id)
    await sources.sync(store, ctx, row, auth.principal_name)
    return await _detail(db, store, org_id, slug, row['id'])


@swarm_sources_router.delete('/{slug}', status_code=204)
async def delete_swarm_source(
    org_id: OrgId, slug: str, store: swarms.Store, _: SourceAuth
) -> None:
    """Remove a source. Its swarms stay, read-only, and their versions
    still run from git; a swarm of a removed source can be deleted.

    Raises:
        404: No such source.

    """
    if not await store.delete_source(org_id, slug):
        raise fastapi.HTTPException(
            status_code=404, detail=f'Source {slug!r} not found'
        )

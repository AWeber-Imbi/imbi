"""Release periods and their approvals (org-scoped).

``/release-periods`` manages the periods. ``/release-approvals`` lists
the changes that wait for approval, and grants and revokes approvals.
``/projects/{id}/release-period-status`` is the UI preflight; it reads
the same data as the deploy gate in :mod:`imbi.api.release_periods`.
"""

import datetime
import logging
import typing

import fastapi
import nanoid
import pydantic
import slugify

from imbi.api import release_periods as periods_core
from imbi.api.auth import permissions
from imbi.api.endpoints import projects
from imbi.api.endpoints._helpers import (
    conflict_on_unique_violation,
    require_org_environments,
)
from imbi.common import graph, models
from imbi.common import patch as json_patch

LOGGER = logging.getLogger(__name__)

release_periods_router = fastapi.APIRouter(tags=['Release Periods'])
release_period_status_router = fastapi.APIRouter(tags=['Release Periods'])

#: How far ahead ``include_upcoming`` looks for periods.
UPCOMING_DAYS = 14

_Read = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('release_period:read')),
]
_Write = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('release_period:write')),
]
_ApprovalRead = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('release_approval:read')),
]
_ApprovalWrite = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('release_approval:write')),
]


# -- Models -------------------------------------------------------------


class ReleasePeriodCreate(pydantic.BaseModel):
    name: str = pydantic.Field(min_length=1)
    slug: str | None = pydantic.Field(default=None, min_length=1)
    description: str | None = None
    start_date: datetime.date
    end_date: datetime.date
    environments: list[str] = pydantic.Field(min_length=1)


class ReleasePeriodResponse(pydantic.BaseModel):
    id: str
    name: str
    slug: str
    description: str | None = None
    start_date: datetime.date
    end_date: datetime.date
    environments: list[str]
    state: periods_core.PeriodState
    created_by: str
    created_at: datetime.datetime
    updated_by: str | None = None
    updated_at: datetime.datetime | None = None


class ReleasePeriodRef(pydantic.BaseModel):
    slug: str
    name: str
    ends: datetime.date


class ApprovalEnvironmentRef(pydantic.BaseModel):
    slug: str
    name: str
    label_color: str | None = None


class ReleaseProjectRef(pydantic.BaseModel):
    id: str
    name: str
    slug: str


class ReleaseTeamRef(pydantic.BaseModel):
    name: str
    slug: str


class ReleaseVersionRef(pydantic.BaseModel):
    committish: str | None = None
    tag: str | None = None


class PendingReleaseApproval(pydantic.BaseModel):
    """One change that waits for approval into a blocked environment.

    ``from`` is the release the preceding environment runs (the change
    to ship); ``current`` is what the blocked environment runs now.
    ``ahead`` and ``unanswered_commits`` are ``None`` when the range
    cannot be counted.
    """

    model_config = pydantic.ConfigDict(populate_by_name=True)

    project: ReleaseProjectRef
    team: ReleaseTeamRef | None = None
    environment: ApprovalEnvironmentRef
    from_environment: ApprovalEnvironmentRef
    from_: ReleaseVersionRef = pydantic.Field(alias='from')
    current: ReleaseVersionRef
    ahead: int | None = None
    unanswered_commits: int | None = None
    periods: list[ReleasePeriodRef]


class ReleaseApprovalItem(pydantic.BaseModel):
    project_id: str
    environment: str
    committish: str = pydantic.Field(pattern=r'^[0-9a-fA-F]{7,40}$')
    tag: str | None = pydantic.Field(
        default=None,
        description=(
            'The Release tag that the commit ships as. A promote whose '
            'build tags, with this tag, a commit that is exactly one '
            'commit ahead of ``committish`` and zero commits behind it '
            'ships on this approval.'
        ),
    )

    @pydantic.field_validator('tag')
    @classmethod
    def _strip_tag(cls, value: str | None) -> str | None:
        return (value or '').strip() or None


class ReleaseApprovalBulkCreate(pydantic.BaseModel):
    items: list[ReleaseApprovalItem] = pydantic.Field(min_length=1)
    reason: str = pydantic.Field(min_length=1)


class ReleaseApprovalResponse(pydantic.BaseModel):
    id: str
    project: ReleaseProjectRef | None = None
    environment: str
    committish: str
    tag: str | None = None
    reason: str
    period_ids: list[str]
    approved_by: str
    created_at: datetime.datetime
    expires_at: datetime.datetime
    revoked_by: str | None = None
    revoked_at: datetime.datetime | None = None


class ReleaseApprovalBulkResult(pydantic.BaseModel):
    item: ReleaseApprovalItem
    approval: ReleaseApprovalResponse | None = None
    error: str | None = None


class ReleasePeriodEnvironmentStatus(pydantic.BaseModel):
    """The periods that block one environment of a project, now.

    ``approvals`` are the project's active approvals into it; a change
    passes the gate when its commit matches one of them.
    """

    environment: str
    periods: list[ReleasePeriodRef]
    approvals: list[ReleaseApprovalResponse]


# -- Helpers ------------------------------------------------------------


def _period_ref(period: models.ReleasePeriod) -> ReleasePeriodRef:
    return ReleasePeriodRef(
        slug=period.slug, name=period.name, ends=period.end_date
    )


def _period_response(
    org: periods_core.OrgPeriods, period: models.ReleasePeriod
) -> ReleasePeriodResponse:
    return ReleasePeriodResponse(
        **period.model_dump(exclude={'organization', 'org_id', 'icon'}),
        state=org.state(period),
    )


def _find_period(
    org: periods_core.OrgPeriods, slug: str
) -> models.ReleasePeriod:
    for period in org.periods:
        if period.slug == slug:
            return period
    raise fastapi.HTTPException(
        status_code=404, detail=f'Release period {slug!r} not found'
    )


def _considered(
    org: periods_core.OrgPeriods, include_upcoming: bool
) -> list[models.ReleasePeriod]:
    """Active periods, plus those that start soon when asked."""
    horizon = org.today + datetime.timedelta(days=UPCOMING_DAYS)
    return [
        p
        for p in org.periods
        if org.state(p) == 'active'
        or (
            include_upcoming
            and org.state(p) == 'upcoming'
            and p.start_date <= horizon
        )
    ]


async def _pending(
    db: graph.Graph,
    org_slug: str,
    org: periods_core.OrgPeriods,
    *,
    include_upcoming: bool = False,
) -> list[PendingReleaseApproval]:
    """Every change that waits for approval into a blocked environment.

    A promotion step ``P -> E`` is pending when ``E`` is blocked, the
    drift rule says the step needs action (fail closed: commits without
    a verdict count), and no active approval covers ``P``'s release.
    """
    considered = _considered(org, include_upcoming)
    blocked: dict[str, list[models.ReleasePeriod]] = {}
    for period in considered:
        for env in period.environments:
            blocked.setdefault(env, []).append(period)
    if not blocked:
        return []
    # ``Release.committish`` is the 7-character form, so the queue
    # matches on it; the gate itself compares full shas. The latest
    # expiry per change, so a row stays when it outlasts the approval.
    approved: dict[tuple[str, str, str], datetime.datetime] = {}
    for a in await periods_core.approvals(db, org.org_id):
        key = (a.project_id, a.environment, a.committish[:7])
        approved[key] = max(a.expires_at, approved.get(key, a.expires_at))
    rows: list[PendingReleaseApproval] = []
    for data in await projects.promotion_drift(db, org_slug):
        releases = typing.cast(
            'dict[str, projects.ReleaseInfo]', data['current_releases']
        )
        for pair in typing.cast(
            'list[projects.DriftPair]', data['drift_pairs']
        ):
            target = pair.base
            if target.slug not in blocked:
                continue
            head = releases.get(pair.head.slug)
            base = releases.get(target.slug)
            if head is None or not head.committish:
                # Nothing to approve: the preceding environment has no
                # known release.
                continue
            until = approved.get(
                (str(data['id']), target.slug, head.committish)
            )
            if until and until >= org.expires_at(blocked[target.slug]):
                continue
            rows.append(
                PendingReleaseApproval.model_validate(
                    {
                        'project': data,
                        'team': data.get('team'),
                        'environment': target.model_dump(),
                        'from_environment': pair.head.model_dump(),
                        'from': {
                            'committish': head.committish,
                            'tag': head.tag,
                        },
                        'current': {
                            'committish': base.committish if base else None,
                            'tag': base.tag if base else None,
                        },
                        'periods': [
                            _period_ref(p) for p in blocked[target.slug]
                        ],
                    }
                )
            )
    counts = await projects.range_commit_counts(
        [
            (r.project.id, r.current.committish, r.from_.committish)
            for r in rows
            if r.current.committish and r.from_.committish
        ]
    )
    for row in rows:
        found = counts.get(
            (
                row.project.id,
                row.current.committish or '',
                row.from_.committish or '',
            )
        )
        if found:
            row.ahead, row.unanswered_commits = found
    rows.sort(key=lambda r: (r.project.name.lower(), r.environment.slug))
    return rows


async def _project_refs(
    db: graph.Graph, org_slug: str, ids: list[str]
) -> dict[str, ReleaseProjectRef]:
    if not ids:
        return {}
    query: typing.LiteralString = """
    MATCH (p:Project)-[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    WHERE p.id IN {ids}
    RETURN p{{.id, .name, .slug}} AS p
    """
    rows = await db.execute(query, {'org_slug': org_slug, 'ids': ids}, ['p'])
    out: dict[str, ReleaseProjectRef] = {}
    for row in rows:
        ref = ReleaseProjectRef.model_validate(graph.parse_agtype(row['p']))
        out[ref.id] = ref
    return out


def _approval_response(
    approval: models.ReleaseApproval, refs: dict[str, ReleaseProjectRef]
) -> ReleaseApprovalResponse:
    return ReleaseApprovalResponse(
        **approval.model_dump(exclude={'org_id', 'project_id'}),
        project=refs.get(approval.project_id),
    )


async def _approve(
    db: graph.Graph,
    org: periods_core.OrgPeriods,
    item: ReleaseApprovalItem,
    reason: str,
    approved_by: str,
    *,
    refs: dict[str, ReleaseProjectRef],
    existing: list[models.ReleaseApproval],
) -> models.ReleaseApproval:
    """Grant one approval; return the active one when it exists.

    ``refs`` are the org's projects named by the request and
    ``existing`` the org's active approvals; a new approval is appended
    so a repeat in the same request finds it.
    """
    covering = [
        p
        for p in _considered(org, include_upcoming=True)
        if item.environment in p.environments
    ]
    if not covering:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Environment {item.environment!r} is in no active or '
                'upcoming release period'
            ),
        )
    if item.project_id not in refs:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Project {item.project_id!r} not found'
        )
    sha = await periods_core.resolve_sha(item.project_id, item.committish)
    if sha is None:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Commit {item.committish!r} does not name exactly one '
                'synced commit of the project'
            ),
        )
    if item.tag and (
        await periods_core.candidates(item.project_id, item.tag) - {sha}
    ):
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Tag {item.tag!r} names another commit of the project',
        )
    expires_at = org.expires_at(covering)
    if found := periods_core.covers(
        (
            a
            for a in existing
            if a.project_id == item.project_id
            and a.tag == item.tag
            and a.expires_at >= expires_at
        ),
        item.environment,
        sha,
    ):
        return found
    approval = models.ReleaseApproval(
        org_id=org.org_id,
        project_id=item.project_id,
        environment=item.environment,
        committish=sha,
        tag=item.tag,
        reason=reason,
        period_ids=[p.id for p in covering],
        approved_by=approved_by,
        expires_at=expires_at,
    )
    query: typing.LiteralString = """
    CREATE (a:ReleaseApproval {{
        id: {id}, org_id: {org_id}, project_id: {project_id},
        environment: {environment}, committish: {committish},
        tag: {tag}, reason: {reason}, period_ids: {period_ids},
        approved_by: {approved_by}, created_at: {created_at},
        expires_at: {expires_at}
    }})
    RETURN a
    """
    await db.execute(query, approval.model_dump(mode='json'), ['a'])
    existing.append(approval)
    LOGGER.info(
        'Release approval granted: project=%s env=%s sha=%s by=%s',
        item.project_id,
        item.environment,
        sha,
        approved_by,
    )
    return approval


# -- Release periods ----------------------------------------------------


@release_periods_router.get(
    '/release-periods', response_model=list[ReleasePeriodResponse]
)
async def list_release_periods(
    org_slug: str, db: graph.Pool, _auth: _Read
) -> list[ReleasePeriodResponse]:
    """List the release periods of an organization."""
    org = await periods_core.load(db, org_slug)
    return [_period_response(org, p) for p in org.periods]


@release_periods_router.get(
    '/release-periods/{slug}', response_model=ReleasePeriodResponse
)
async def get_release_period(
    org_slug: str, slug: str, db: graph.Pool, _auth: _Read
) -> ReleasePeriodResponse:
    """Read one release period."""
    org = await periods_core.load(db, org_slug)
    return _period_response(org, _find_period(org, slug))


@release_periods_router.post(
    '/release-periods',
    status_code=201,
    response_model=ReleasePeriodResponse,
)
async def create_release_period(
    org_slug: str,
    data: ReleasePeriodCreate,
    db: graph.Pool,
    auth: _Write,
) -> ReleasePeriodResponse:
    """Create a release period."""
    org = await periods_core.load(db, org_slug)
    await require_org_environments(db, org_slug, data.environments)
    try:
        period = models.ReleasePeriod.model_validate(
            {
                **data.model_dump(),
                'slug': data.slug or slugify.slugify(data.name),
                'organization': {'name': '', 'slug': org_slug},
                'org_id': org.org_id,
                'id': nanoid.generate(),
                'created_by': auth.principal_name,
            }
        )
    except pydantic.ValidationError as err:
        raise fastapi.HTTPException(
            status_code=400, detail=f'Validation error: {err.errors()}'
        ) from err
    query: typing.LiteralString = """
    MATCH (o:Organization {{slug: {org_slug}}})
    CREATE (rp:ReleasePeriod {{
        id: {id}, org_id: o.id, name: {name}, slug: {slug},
        description: {description}, start_date: {start_date},
        end_date: {end_date}, environments: {environments},
        created_by: {created_by}, created_at: {created_at}
    }})
    CREATE (rp)-[:BELONGS_TO]->(o)
    RETURN rp
    """
    params = period.model_dump(mode='json', exclude={'organization'})
    with conflict_on_unique_violation(
        f'Release period with slug {period.slug!r} already exists'
    ):
        await db.execute(query, {**params, 'org_slug': org_slug}, ['rp'])
    return _period_response(org, period)


_EDITABLE = ('name', 'slug', 'description', 'start_date', 'end_date')
_ENDED_EDITABLE = frozenset({'name', 'slug', 'description'})


@release_periods_router.patch(
    '/release-periods/{slug}', response_model=ReleasePeriodResponse
)
async def patch_release_period(
    org_slug: str,
    slug: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: _Write,
) -> ReleasePeriodResponse:
    """Update a release period via JSON Patch.

    A period that has ended keeps its dates and environments, so the
    record stays truthful: only the name, slug and description change.
    """
    org = await periods_core.load(db, org_slug)
    existing = _find_period(org, slug)
    current = existing.model_dump(
        mode='json', include={*_EDITABLE, 'environments'}
    )
    patched = json_patch.apply_patch(current, operations)
    try:
        # A key the patch removed stays removed, not restored.
        updated = existing.model_validate(
            {**existing.model_dump(exclude=set(current)), **patched}
        )
    except pydantic.ValidationError as err:
        raise fastapi.HTTPException(
            status_code=400, detail=f'Validation error: {err.errors()}'
        ) from err
    changed = {
        key
        for key in (*_EDITABLE, 'environments')
        if getattr(updated, key) != getattr(existing, key)
    }
    if org.state(existing) == 'past' and changed - _ENDED_EDITABLE:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                'The period has ended: only the name and description '
                'can change'
            ),
        )
    if org.state(existing) == 'active' and org.state(updated) == 'upcoming':
        # An upcoming period can be deleted; a started one keeps its
        # record.
        raise fastapi.HTTPException(
            status_code=400,
            detail='The period has started: its start date cannot move '
            'into the future',
        )
    if 'environments' in changed:
        await require_org_environments(db, org_slug, updated.environments)
    # The WHERE repeats the read: a change by another request between
    # the read and this write refuses the write, so it cannot undo that
    # change or act on a state that is no longer true (SYN-11).
    query: typing.LiteralString = """
    MATCH (rp:ReleasePeriod {{id: {id}}})
    WHERE rp.name = {prev_name} AND rp.slug = {prev_slug}
      AND COALESCE(rp.description, '') = {prev_description}
      AND rp.start_date = {prev_start_date}
      AND rp.end_date = {prev_end_date}
      AND rp.environments = {prev_environments}
    SET rp.name = {name}, rp.slug = {slug},
        rp.description = {description},
        rp.start_date = {start_date}, rp.end_date = {end_date},
        rp.environments = {environments},
        rp.updated_by = {updated_by}, rp.updated_at = {updated_at}
    RETURN rp
    """
    updated = updated.model_copy(
        update={
            'updated_by': auth.principal_name,
            'updated_at': datetime.datetime.now(datetime.UTC),
        }
    )
    params = updated.model_dump(mode='json', exclude={'organization'})
    params.update(
        {f'prev_{key}': value for key, value in current.items()},
        prev_description=current['description'] or '',
    )
    with conflict_on_unique_violation(
        f'Release period with slug {updated.slug!r} already exists'
    ):
        rows = await db.execute(query, params, ['rp'])
    if not rows:
        raise fastapi.HTTPException(
            status_code=409,
            detail='The period changed while you edited it; reload it',
        )
    return _period_response(org, updated)


@release_periods_router.delete('/release-periods/{slug}', status_code=204)
async def delete_release_period(
    org_slug: str, slug: str, db: graph.Pool, _auth: _Write
) -> None:
    """Delete a period that has not started.

    A period that has started keeps its record; end it early by setting
    ``end_date`` instead.
    """
    org = await periods_core.load(db, org_slug)
    period = _find_period(org, slug)
    if org.state(period) != 'upcoming':
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                'The period has started; end it early by editing '
                'end_date instead'
            ),
        )
    # The WHERE repeats the check: a period that another request moved
    # to start today since the read is not deleted (SYN-11).
    query: typing.LiteralString = """
    MATCH (rp:ReleasePeriod {{id: {id}}})
    WHERE rp.start_date > {today}
    WITH rp, rp.id AS id
    DETACH DELETE rp
    RETURN id
    """
    rows = await db.execute(
        query, {'id': period.id, 'today': org.today.isoformat()}, ['id']
    )
    if not rows:
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                'The period has started; end it early by editing '
                'end_date instead'
            ),
        )


# -- Approvals ----------------------------------------------------------


@release_periods_router.get(
    '/release-approvals/pending', response_model=list[PendingReleaseApproval]
)
async def list_pending_approvals(
    org_slug: str,
    db: graph.Pool,
    _auth: _ApprovalRead,
    include_upcoming: bool = False,
) -> list[PendingReleaseApproval]:
    """The changes that wait for approval into blocked environments."""
    org = await periods_core.load(db, org_slug)
    return await _pending(db, org_slug, org, include_upcoming=include_upcoming)


@release_periods_router.get(
    '/release-approvals', response_model=list[ReleaseApprovalResponse]
)
async def list_approvals(
    org_slug: str,
    db: graph.Pool,
    _auth: _ApprovalRead,
    include_inactive: bool = False,
) -> list[ReleaseApprovalResponse]:
    """Granted approvals, newest first; revoked and expired on request."""
    org = await periods_core.load(db, org_slug)
    found = await periods_core.approvals(
        db, org.org_id, include_inactive=include_inactive
    )
    refs = await _project_refs(
        db, org_slug, sorted({a.project_id for a in found})
    )
    return [_approval_response(a, refs) for a in found]


@release_periods_router.post(
    '/release-approvals/bulk', response_model=list[ReleaseApprovalBulkResult]
)
async def bulk_create_approvals(
    org_slug: str,
    data: ReleaseApprovalBulkCreate,
    db: graph.Pool,
    auth: _ApprovalWrite,
) -> list[ReleaseApprovalBulkResult]:
    """Approve changes with one reason; each row succeeds alone.

    Repeating an approval returns the first one.
    """
    org = await periods_core.load(db, org_slug)
    refs = await _project_refs(
        db, org_slug, sorted({i.project_id for i in data.items})
    )
    existing = await periods_core.approvals(db, org.org_id)
    results: list[ReleaseApprovalBulkResult] = []
    for item in data.items:
        try:
            approval = await _approve(
                db,
                org,
                item,
                data.reason,
                auth.principal_name,
                refs=refs,
                existing=existing,
            )
        except fastapi.HTTPException as err:
            results.append(
                ReleaseApprovalBulkResult(item=item, error=str(err.detail))
            )
            continue
        results.append(
            ReleaseApprovalBulkResult(
                item=item, approval=_approval_response(approval, refs)
            )
        )
    return results


@release_periods_router.delete(
    '/release-approvals/{approval_id}', response_model=ReleaseApprovalResponse
)
async def revoke_approval(
    org_slug: str,
    approval_id: str,
    db: graph.Pool,
    auth: _ApprovalWrite,
) -> ReleaseApprovalResponse:
    """Revoke an approval. The record stays, marked revoked."""
    org = await periods_core.load(db, org_slug)
    query: typing.LiteralString = """
    MATCH (a:ReleaseApproval {{id: {id}, org_id: {org_id}}})
    SET a.revoked_by = coalesce(a.revoked_by, {revoked_by}),
        a.revoked_at = coalesce(a.revoked_at, {revoked_at})
    RETURN a
    """
    rows = await db.execute(
        query,
        {
            'id': approval_id,
            'org_id': org.org_id,
            'revoked_by': auth.principal_name,
            'revoked_at': datetime.datetime.now(datetime.UTC).isoformat(),
        },
        ['a'],
    )
    if not rows:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Approval {approval_id!r} not found'
        )
    approval = models.ReleaseApproval.model_validate(
        graph.parse_agtype(rows[0]['a'])
    )
    LOGGER.info(
        'Release approval revoked: id=%s by=%s',
        approval_id,
        auth.principal_name,
    )
    refs = await _project_refs(db, org_slug, [approval.project_id])
    return _approval_response(approval, refs)


# -- Project preflight --------------------------------------------------


@release_period_status_router.get(
    '/release-period-status',
    response_model=list[ReleasePeriodEnvironmentStatus],
)
async def project_release_period_status(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:read')),
    ],
) -> list[ReleasePeriodEnvironmentStatus]:
    """The blocked environments of the org and this project's approvals.

    One entry per environment in an active period. A change into one of
    them passes the deploy gate only when its commit matches one of
    the entry's ``approvals``.
    """
    org = await periods_core.load(db, org_slug)
    envs = sorted(
        {
            env
            for p in org.periods
            if org.state(p) == 'active'
            for env in p.environments
        }
    )
    if not envs:
        return []
    found = await periods_core.approvals(db, org.org_id, project_id=project_id)
    return [
        ReleasePeriodEnvironmentStatus(
            environment=env,
            periods=[_period_ref(p) for p in org.active(env)],
            approvals=[
                _approval_response(a, {})
                for a in found
                if a.environment == env
            ],
        )
        for env in envs
    ]

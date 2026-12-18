"""Sensitive release periods: which environments are blocked, and the gate.

A release period blocks deploys and promotes into its environments on
its dates (inclusive, in the time zone of the organization). An admin
approval for the exact change -- project, environment, full commit sha --
lets that one change through. An approval that also names a Release tag
lets a promote ship the commit that its build tags (#1292). The deploy
gate and the preflight status endpoint read the same periods and
approvals (:func:`load`, :func:`approvals`), so the UI cannot disagree
with the refusal.
"""

import asyncio
import collections.abc
import dataclasses
import datetime
import re
import typing
import zoneinfo

import fastapi

from imbi.common import clickhouse, graph, models
from imbi.common.plugins import base as plugin_base

#: The ``detail.error`` of the 409 that the gate raises.
BLOCKED_ERROR = 'release_period_blocked'

_FULL_SHA = re.compile(r'[0-9a-fA-F]{40}')
_SHA_PREFIX = re.compile(r'[0-9a-fA-F]{7,39}')

PeriodState = typing.Literal['active', 'upcoming', 'past']


@dataclasses.dataclass(frozen=True, slots=True)
class OrgPeriods:
    """The release periods of one organization and its time zone.

    ``today`` is read once at load, so every reader of one request
    agrees on the date, also across midnight.
    """

    org_id: str
    zone: zoneinfo.ZoneInfo
    periods: list[models.ReleasePeriod]
    today: datetime.date

    def state(self, period: models.ReleasePeriod) -> PeriodState:
        if period.end_date < self.today:
            return 'past'
        if period.start_date > self.today:
            return 'upcoming'
        return 'active'

    def active(self, environment: str) -> list[models.ReleasePeriod]:
        """The active periods that block ``environment``."""
        return [
            p
            for p in self.periods
            if environment in p.environments and self.state(p) == 'active'
        ]

    def expires_at(
        self, periods: list[models.ReleasePeriod]
    ) -> datetime.datetime:
        """The end of the last day of the latest of ``periods``, in UTC."""
        last = max(p.end_date for p in periods) + datetime.timedelta(days=1)
        return datetime.datetime.combine(
            last, datetime.time(), tzinfo=self.zone
        ).astimezone(datetime.UTC)


async def load(db: graph.Graph, org_slug: str) -> OrgPeriods:
    """Read the periods of ``org_slug``; 404 when there is no such org."""
    query: typing.LiteralString = """
    MATCH (o:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (rp:ReleasePeriod)-[:BELONGS_TO]->(o)
    RETURN o, collect(rp{{.*}}) AS periods
    """
    rows = await db.execute(query, {'org_slug': org_slug}, ['o', 'periods'])
    if not rows:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Organization {org_slug!r} not found'
        )
    org = graph.parse_agtype(rows[0]['o'])
    raw = typing.cast(
        'list[dict[str, typing.Any]]',
        graph.parse_agtype(rows[0]['periods']) or [],
    )
    periods = [
        models.ReleasePeriod.model_validate({**p, 'organization': org})
        for p in raw
        if p
    ]
    periods.sort(key=lambda p: (p.start_date, p.name))
    zone = zoneinfo.ZoneInfo(org.get('timezone') or 'UTC')
    return OrgPeriods(
        org_id=str(org['id']),
        zone=zone,
        periods=periods,
        today=datetime.datetime.now(zone).date(),
    )


async def approvals(
    db: graph.Graph,
    org_id: str,
    *,
    project_id: str | None = None,
    include_inactive: bool = False,
) -> list[models.ReleaseApproval]:
    """The approvals of an organization, newest first.

    Without ``include_inactive`` only approvals that are not revoked
    and not expired come back.
    """
    query: typing.LiteralString = """
    MATCH (a:ReleaseApproval {{org_id: {org_id}}})
    WHERE {project_id} IS NULL OR a.project_id = {project_id}
    RETURN a
    """
    rows = await db.execute(
        query, {'org_id': org_id, 'project_id': project_id}, ['a']
    )
    found = [
        models.ReleaseApproval.model_validate(graph.parse_agtype(r['a']))
        for r in rows
    ]
    now = datetime.datetime.now(datetime.UTC)
    if not include_inactive:
        found = [
            a for a in found if a.revoked_at is None and a.expires_at > now
        ]
    found.sort(key=lambda a: a.created_at, reverse=True)
    return found


def blocked_until(org: OrgPeriods) -> dict[str, datetime.datetime]:
    """Each environment that an active period blocks, with the end of
    the latest of those periods (UTC)."""
    blocked: dict[str, list[models.ReleasePeriod]] = {}
    for period in org.periods:
        if org.state(period) == 'active':
            for env in period.environments:
                blocked.setdefault(env, []).append(period)
    return {env: org.expires_at(found) for env, found in blocked.items()}


def approved_until(
    found: list[models.ReleaseApproval],
) -> dict[tuple[str, str, str], datetime.datetime]:
    """The latest expiry of the approvals per ``(project_id,
    environment, 7-character committish)``.

    ``Release.committish`` is the 7-character form, so the queue
    matches on it; the gate itself compares full shas.
    """
    approved: dict[tuple[str, str, str], datetime.datetime] = {}
    for a in found:
        key = (a.project_id, a.environment, a.committish[:7])
        approved[key] = max(a.expires_at, approved.get(key, a.expires_at))
    return approved


async def resolve_sha(project_id: str, ref: str) -> str | None:
    """The full sha that ``ref`` (a sha, a sha prefix, or a tag) names.

    ``None`` when the synced commits and tags cannot name exactly one
    commit: a prefix that matches more than one commit (a crafted commit
    can share a short prefix), or a hex-looking ref that is also a tag
    of another commit (git can dispatch the tag).
    """
    names = await candidates(project_id, ref)
    return names.pop() if len(names) == 1 else None


async def candidates(project_id: str, ref: str) -> set[str]:
    """Every synced commit that ``ref`` can name (see resolve_sha)."""
    ref = ref.strip()
    tag_query = _tagged(project_id, ref)
    if _FULL_SHA.fullmatch(ref):
        found, tagged = {ref.lower()}, await tag_query
    elif _SHA_PREFIX.fullmatch(ref):
        found, tagged = await asyncio.gather(
            _shas(
                'SELECT DISTINCT lower(sha) AS sha FROM commits FINAL'
                ' WHERE project_id = {project_id:String}'
                ' AND startsWith(lower(sha), lower({ref:String})) LIMIT 2',
                project_id,
                ref,
            ),
            tag_query,
        )
    else:
        found, tagged = set[str](), await tag_query
    return found | tagged


def _tagged(project_id: str, name: str) -> collections.abc.Awaitable[set[str]]:
    """The synced commits that the tag ``name`` points to (at most 2)."""
    return _shas(
        'SELECT DISTINCT lower(sha) AS sha FROM tags FINAL'
        ' WHERE project_id = {project_id:String} AND name = {ref:String}'
        ' LIMIT 2',
        project_id,
        name.strip(),
    )


async def _shas(query: str, project_id: str, ref: str) -> set[str]:
    rows = await clickhouse.query(
        query, {'project_id': project_id, 'ref': ref}
    )
    return {str(r['sha']) for r in rows if r.get('sha')}


def covers(
    found: collections.abc.Iterable[models.ReleaseApproval],
    environment: str,
    sha: str,
    tag: str | None = None,
) -> models.ReleaseApproval | None:
    """The approval in ``found`` for ``sha`` into ``environment``.

    With ``tag``, only an approval that names that Release tag counts.
    """
    return next(
        (
            a
            for a in found
            if a.environment == environment
            and a.committish == sha
            and (tag is None or a.tag == tag)
        ),
        None,
    )


async def assert_not_in_release_period(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    environment: str,
    refs: collections.abc.Sequence[str],
    *,
    new_tag: str | None = None,
) -> str | None:
    """Raise 409 ``release_period_blocked`` for an unapproved change.

    ``refs`` are every ref the action ships (the commit, and the tag it
    dispatches). Into a blocked environment, all of them must resolve to
    one commit that an active approval names. Errors and refs that do
    not resolve refuse the action: the gate fails closed.

    ``new_tag`` is a tag a promote may cut: it must agree with ``refs``
    only when it already exists, since a tag not cut yet resolves to
    nothing.

    Returns the full sha that the approval names, or ``None`` when no
    period is active. The caller dispatches a ref name, so it must check
    again that the ref still names this sha (#1331).
    """
    return await _assert_approved(
        db, await load(db, org_slug), project_id, environment, refs, new_tag
    )


def _one_commit_on_top(diff: plugin_base.CompareResult | None) -> bool:
    """``True`` when ``diff`` shows its head as exactly one commit on
    top of its base: one ahead, none behind. ``None`` (a failed
    compare) is ``False``, so the check fails closed."""
    return diff is not None and diff.behind == 0 and diff.ahead == 1


async def assert_promote_can_ship(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    environment: str,
    *,
    approved: str,
    tag: str,
    tagged_sha: str | None,
    compare: collections.abc.Callable[
        [str, str],
        collections.abc.Awaitable[plugin_base.CompareResult | None],
    ],
) -> None:
    """Gate a promote again when its build has tagged a commit.

    The build may tag a version-bump commit on top of ``approved``,
    which no approval of a sha can name before the build. An approval
    of ``approved`` that names the Release ``tag`` lets that tag ship
    (#1292) only when ``compare(approved, tagged_sha)`` shows that
    ``tagged_sha`` is exactly one commit on top of ``approved``. So a
    build cannot ship unapproved commits under the tag. A failed
    compare is not one commit. An approval of ``tagged_sha`` always
    lets it ship. A tag that resolves to no commit refuses.
    """
    org = await load(db, org_slug)
    if not org.active(environment):
        return
    if tagged_sha is None:
        raise fastapi.HTTPException(
            status_code=409,
            detail={
                'error': BLOCKED_ERROR,
                'message': (
                    f'Environment {environment!r} is in a sensitive '
                    f'release period, and Imbi cannot confirm which '
                    f'commit tag {tag!r} ships.'
                ),
            },
        )
    found = await approvals(db, org.org_id, project_id=project_id)
    if any(a.environment == environment and a.tag == tag for a in found):
        sha = await resolve_sha(project_id, approved)
        if (
            sha is not None
            and covers(found, environment, sha, tag)
            and _one_commit_on_top(await compare(sha, tagged_sha))
        ):
            # Read again after the compare, so that a revoke during
            # the compare refuses the promote.
            found = await approvals(db, org.org_id, project_id=project_id)
            if covers(found, environment, sha, tag):
                return
    await _assert_approved(
        db, org, project_id, environment, [tagged_sha, tag], None
    )


async def one_commit(
    project_id: str,
    refs: collections.abc.Sequence[str],
    new_tag: str | None = None,
) -> str | None:
    """The full sha that all of ``refs`` name, or ``None`` when they do
    not name exactly one. ``new_tag``: see
    :func:`assert_not_in_release_period`."""
    resolved = await asyncio.gather(
        *(resolve_sha(project_id, ref) for ref in refs if ref)
    )
    shas: set[str | None] = set(resolved)
    if new_tag:
        # A tag with no synced match is not cut yet; one that names a
        # commit must name this one, and an ambiguous one refuses. The
        # lookup includes sha prefixes: the promote dispatches new_tag,
        # and if cutting the tag fails, git resolves a hex new_tag as
        # a sha of possibly another commit.
        tagged = await candidates(project_id, new_tag)
        shas |= tagged
        if len(tagged) > 1:
            shas.add(None)
    return shas.pop() if len(shas) == 1 else None


async def _assert_approved(
    db: graph.Graph,
    org: OrgPeriods,
    project_id: str,
    environment: str,
    refs: collections.abc.Sequence[str],
    new_tag: str | None,
) -> str | None:
    """The gate of :func:`assert_not_in_release_period` on ``org``."""
    periods = org.active(environment)
    if not periods:
        return None
    sha = await one_commit(project_id, refs, new_tag)
    if sha is not None and covers(
        await approvals(db, org.org_id, project_id=project_id),
        environment,
        sha,
    ):
        return sha
    names = ', '.join(
        f'{p.name}, ends {p.end_date.isoformat()}' for p in periods
    )
    reason = (
        'This change needs admin approval.'
        if sha is not None
        else 'Imbi cannot confirm which commit this ships, so it cannot '
        'match an approval.'
    )
    raise fastapi.HTTPException(
        status_code=409,
        detail={
            'error': BLOCKED_ERROR,
            'message': (
                f'Environment {environment!r} is in a sensitive release '
                f'period ({names}). {reason}'
            ),
            'periods': [
                {
                    'slug': p.slug,
                    'name': p.name,
                    'ends': p.end_date.isoformat(),
                }
                for p in periods
            ],
            'approval_url': f'/admin/release-periods?project={project_id}',
        },
    )

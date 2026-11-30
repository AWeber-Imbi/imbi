"""Sensitive release periods: which environments are blocked, and the gate.

A release period blocks deploys and promotes into its environments on
its dates (inclusive, in the time zone of the organization). An admin
approval for the exact change -- project, environment, short sha --
lets that one change through. The deploy gate and the preflight status
endpoint both call :func:`status`, so the UI cannot disagree with the
refusal.
"""

import dataclasses
import datetime
import typing
import zoneinfo

import fastapi

from imbi.common import graph, models

#: The ``detail.error`` of the 409 that the gate raises.
BLOCKED_ERROR = 'release_period_blocked'

PeriodState = typing.Literal['active', 'upcoming', 'past']


@dataclasses.dataclass(frozen=True, slots=True)
class OrgPeriods:
    """The release periods of one organization and its time zone."""

    org_id: str
    zone: zoneinfo.ZoneInfo
    periods: list[models.ReleasePeriod]

    @property
    def today(self) -> datetime.date:
        return datetime.datetime.now(self.zone).date()

    def state(self, period: models.ReleasePeriod) -> PeriodState:
        today = self.today
        if period.end_date < today:
            return 'past'
        if period.start_date > today:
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


def short_sha(committish: str) -> str:
    """The 7-character form that ``Release.committish`` holds."""
    return committish[:7].lower()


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
    return OrgPeriods(
        org_id=str(org['id']),
        zone=zoneinfo.ZoneInfo(org.get('timezone') or 'UTC'),
        periods=periods,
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


@dataclasses.dataclass(frozen=True, slots=True)
class Status:
    """Whether a change into an environment is held by a period."""

    periods: list[models.ReleasePeriod]
    approval: models.ReleaseApproval | None

    @property
    def refused(self) -> bool:
        return bool(self.periods) and self.approval is None


async def status(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    environment: str,
    committish: str | None,
) -> Status:
    """The periods that block ``environment`` and the covering approval.

    Errors propagate: the gate fails closed, so a failed read refuses
    the deploy instead of letting it through.
    """
    org = await load(db, org_slug)
    periods = org.active(environment)
    if not periods or not committish:
        return Status(periods, None)
    sha = short_sha(committish)
    match = next(
        (
            a
            for a in await approvals(db, org.org_id, project_id=project_id)
            if a.environment == environment and a.committish == sha
        ),
        None,
    )
    return Status(periods, match)


async def assert_not_in_release_period(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    environment: str,
    committish: str,
) -> None:
    """Raise 409 ``release_period_blocked`` for an unapproved change."""
    found = await status(db, org_slug, project_id, environment, committish)
    if not found.refused:
        return
    names = ', '.join(
        f'{p.name}, ends {p.end_date.isoformat()}' for p in found.periods
    )
    raise fastapi.HTTPException(
        status_code=409,
        detail={
            'error': BLOCKED_ERROR,
            'message': (
                f'Environment {environment!r} is in a sensitive release '
                f'period ({names}). This change needs admin approval.'
            ),
            'periods': [
                {
                    'slug': p.slug,
                    'name': p.name,
                    'ends': p.end_date.isoformat(),
                }
                for p in found.periods
            ],
            'approval_url': f'/admin/release-periods?project={project_id}',
        },
    )

"""Sensitive release periods: which environments are blocked, and the gate.

A release period blocks deploys and promotes into its environments on
its dates (inclusive, in the time zone of the organization). An admin
approval for the exact change -- project, environment, full commit sha --
lets that one change through. The deploy gate and the preflight status
endpoint read the same periods and approvals (:func:`load`,
:func:`approvals`), so the UI cannot disagree with the refusal.
"""

import asyncio
import collections.abc
import contextlib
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


async def resolve_sha(project_id: str, ref: str) -> str | None:
    """The full sha that ``ref`` (a sha, a sha prefix, or a tag) names.

    ``None`` when the synced commits and tags cannot name exactly one
    commit: a prefix that matches more than one commit (a crafted commit
    can share a short prefix), or a hex-looking ref that is also a tag
    of another commit (git can dispatch the tag).
    """
    names = await _candidates(project_id, ref)
    return names.pop() if len(names) == 1 else None


async def _candidates(project_id: str, ref: str) -> set[str]:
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


#: The files a version-bump commit may change, by file name. Each
#: changed line must also set the project's own version
#: (:func:`_sets_own_version`), so a dependency or script change in
#: ``pyproject.toml`` or ``uv.lock`` is not a bump.
VERSION_FILES = frozenset(
    {
        'package-lock.json',
        'package.json',
        'pyproject.toml',
        'setup.cfg',
        'uv.lock',
        'VERSION',
        'version.txt',
    }
)
#: The files that hold only a bare ``1.2.3``.
_BARE_VERSION_FILES = frozenset({'VERSION', 'version.txt'})
_BARE_VERSION = re.compile(r'\s*v?[0-9][0-9A-Za-z.+-]*\s*')
#: ``version = "1.2.3"`` or ``"version": "1.2.3",``.
_VERSION_FIELD = re.compile(
    r'\s*"?version"?\s*[:=]\s*["\']?v?[0-9][0-9A-Za-z.+-]*["\']?,?\s*'
)
#: The TOML tables that hold the project's own version.
_PROJECT_TABLES = frozenset({'[project]', '[tool.poetry]', '[metadata]'})
#: A ``uv.lock`` package that is the project or a workspace member.
_UV_OWN_SOURCE = re.compile(r'source\s*=\s*\{\s*(?:editable|virtual)\s*=')


def _sets_own_version(
    name: str, before: list[str], line: str, after: list[str]
) -> bool:
    """``True`` when ``line`` of the file ``name`` sets the project's own
    version. ``before`` and ``after`` are the other lines of its hunk.

    A version field in a dependency table or a lock entry of a
    dependency is not the project's version (#1291). When the hunk does
    not show which table holds the field, the check fails closed.
    """
    if name in _BARE_VERSION_FILES:
        return bool(_BARE_VERSION.fullmatch(line))
    if not _VERSION_FIELD.fullmatch(line):
        return False
    if name in ('pyproject.toml', 'setup.cfg'):
        table = next(
            (s.strip() for s in reversed(before) if s.startswith('[')), None
        )
        return table in _PROJECT_TABLES
    if name == 'uv.lock':
        source = next((s for s in after if s.startswith(('source', '[['))), '')
        return bool(_UV_OWN_SOURCE.match(source))
    if name == 'package-lock.json':
        # The root object or ``packages[""]``, not ``node_modules/...``.
        opener = next(
            (s.strip() for s in reversed(before) if s.rstrip().endswith('{')),
            None,
        )
        return opener in ('{', '"": {')
    # package.json: dependencies map names to ranges, with no
    # ``version`` field, so a ``version`` field is the project's.
    return name == 'package.json'


def _patch_sets_only_own_version(name: str, patch: str) -> bool:
    """``True`` when every changed line of ``patch`` sets the version."""
    hunks = re.split(r'^@@[^\n]*\n?', patch, flags=re.MULTILINE)[1:]
    if not hunks:
        return False
    for hunk in hunks:
        lines = hunk.splitlines()
        for i, line in enumerate(lines):
            if line.startswith(('+', '-')) and not _sets_own_version(
                name,
                [s[1:] for s in lines[:i]],
                line[1:],
                [s[1:] for s in lines[i + 1 :]],
            ):
                return False
    return True


def is_version_bump(diff: plugin_base.CompareResult, head: str) -> bool:
    """``True`` when ``head`` is one commit on top of the compare base
    and changes only the project's version in :data:`VERSION_FILES`.

    ``diff`` is the SCM compare of the approved commit to ``head``. With
    ``behind == 0`` and ``ahead == 1``, any other parent of ``head`` is
    already in the base, so ``diff.files`` is all that ``head`` adds.
    """
    if (
        diff.behind != 0
        or diff.ahead != 1
        or [c.sha.lower() for c in diff.commits] != [head.lower()]
        or diff.files_truncated
    ):
        return False
    return all(
        f.status == 'modified'
        and f.path.rsplit('/', 1)[-1] in VERSION_FILES
        and f.patch is not None
        and _patch_sets_only_own_version(f.path.rsplit('/', 1)[-1], f.patch)
        for f in diff.files
    )


def covers(
    found: collections.abc.Iterable[models.ReleaseApproval],
    environment: str,
    sha: str,
) -> models.ReleaseApproval | None:
    """The approval in ``found`` for ``sha`` into ``environment``."""
    return next(
        (
            a
            for a in found
            if a.environment == environment and a.committish == sha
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
) -> None:
    """Raise 409 ``release_period_blocked`` for an unapproved change.

    ``refs`` are every ref the action ships (the commit, and the tag it
    dispatches). Into a blocked environment, all of them must resolve to
    one commit that an active approval names. Errors and refs that do
    not resolve refuse the action: the gate fails closed.

    ``new_tag`` is a tag a promote may cut: it must agree with ``refs``
    only when it already exists, since a tag not cut yet resolves to
    nothing.
    """
    await _assert_approved(
        db, await load(db, org_slug), project_id, environment, refs, new_tag
    )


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
    which no approval can name before the build. That commit ships on
    the approval of ``approved`` only when ``compare(approved,
    tagged_sha)`` shows a version bump and nothing else
    (:func:`is_version_bump`, #1134). An approval of ``tagged_sha`` and
    ``tag`` always lets it ship, also when ``compare`` returns ``None``
    because it failed. A tag that resolves to no commit refuses.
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
    diff = await compare(approved, tagged_sha)
    if diff is not None and is_version_bump(diff, tagged_sha):
        # The parent approval is an additional route, not the only one.
        with contextlib.suppress(fastapi.HTTPException):
            await _assert_approved(
                db, org, project_id, environment, [approved], None
            )
            return
    await _assert_approved(
        db, org, project_id, environment, [tagged_sha, tag], None
    )


async def _assert_approved(
    db: graph.Graph,
    org: OrgPeriods,
    project_id: str,
    environment: str,
    refs: collections.abc.Sequence[str],
    new_tag: str | None,
) -> None:
    """The gate of :func:`assert_not_in_release_period` on ``org``."""
    periods = org.active(environment)
    if not periods:
        return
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
        tagged = await _candidates(project_id, new_tag)
        shas |= tagged
        if len(tagged) > 1:
            shas.add(None)
    sha = shas.pop() if len(shas) == 1 else None
    if sha is not None and covers(
        await approvals(db, org.org_id, project_id=project_id),
        environment,
        sha,
    ):
        return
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

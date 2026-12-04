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
import configparser
import contextlib
import dataclasses
import datetime
import json
import re
import tomllib
import typing
import zoneinfo

import fastapi

from imbi.common import clickhouse, graph, models, versioning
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


#: The files a version-bump commit may change, by file name. Only the
#: project's own version may change in them (:func:`_only_version_changed`),
#: so a dependency or script change in ``pyproject.toml`` is not a bump.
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
#: A PEP 440 version, with an optional ``v``. Semver is
#: :data:`versioning.SEMVER_TAG_RE`.
_PEP440 = re.compile(
    r'v?(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?'
    r'(?:\.post[0-9]+)?(?:\.dev[0-9]+)?(?:\+[a-z0-9]+(?:\.[a-z0-9]+)*)?'
)


def _strict_version(value: object) -> typing.TypeIs[str]:
    """``True`` for a semver or PEP 440 version string."""
    return isinstance(value, str) and bool(
        versioning.SEMVER_TAG_RE.fullmatch(value) or _PEP440.fullmatch(value)
    )


def _versions(name: str, text: str) -> list[object]:
    """The project's own version in the version file ``name``, once for
    each place that sets it.

    The parse only finds the version; :func:`_only_version_changed`
    compares the raw text. A ``version`` of a dependency or of a nested
    object is not the project's (#1291). Raises when ``text`` does not
    parse.
    """
    if name in ('VERSION', 'version.txt'):
        return [text.strip()]
    doc: typing.Any
    holders: list[typing.Any]
    if name.endswith('.json'):
        doc = json.loads(text)
        holders = [doc]
        if name == 'package-lock.json':
            holders.append(doc.get('packages', {}).get(''))
    elif name == 'setup.cfg':
        parser = configparser.RawConfigParser()
        parser.read_string(text)
        holders = [dict(parser['metadata'])]
    else:
        doc = tomllib.loads(text)
        if name == 'uv.lock':
            # The project and its workspace members, not dependencies.
            holders = [
                p
                for p in doc.get('package', [])
                if isinstance(src := p.get('source'), dict)
                and ('editable' in src or 'virtual' in src)
            ]
        else:
            holders = [doc.get('project'), doc.get('tool', {}).get('poetry')]
    return [
        h['version'] for h in holders if isinstance(h, dict) and 'version' in h
    ]


def _only_version_changed(name: str, old: str, new: str) -> bool:
    """``True`` when ``new`` is ``old`` with only the project's version
    changed, from one strict version string to another.

    The new text, with each new version put back to the old one, must
    be byte-identical to the old text, and the new version must occur
    once for each place that sets it. So a key, a section, a type, or a
    dependency that changes is not a bump. Raises when a file does not
    parse.
    """
    changed = [
        (o, n)
        for o, n in zip(
            _versions(name, old), _versions(name, new), strict=True
        )
        if o != n
    ]
    if len(set(changed)) != 1:
        return False
    old_version, new_version = changed[0]
    return (
        _strict_version(old_version)
        and _strict_version(new_version)
        and new.count(new_version) == len(changed)
        and new.replace(new_version, old_version) == old
    )


async def is_version_bump(
    diff: plugin_base.CompareResult,
    base: str,
    head: str,
    get_file: collections.abc.Callable[
        [str, str], collections.abc.Awaitable[str | None]
    ],
) -> bool:
    """``True`` when ``head`` is one commit on top of ``base`` and
    changes only the project's version in :data:`VERSION_FILES`.

    ``diff`` is the SCM compare of ``base`` to ``head``. With
    ``behind == 0`` and ``ahead == 1``, any other parent of ``head`` is
    already in the base, so ``diff.files`` is all that ``head`` adds.
    ``get_file(path, ref)`` reads each file at both commits. A file that
    does not read or parse is not a bump: the check fails closed.
    """
    names = [f.path.rsplit('/', 1)[-1] for f in diff.files]
    if (
        diff.behind != 0
        or diff.ahead != 1
        or [c.sha.lower() for c in diff.commits] != [head.lower()]
        or diff.files_truncated
        or not names
        or not set(names) <= VERSION_FILES
        or any(f.status != 'modified' for f in diff.files)
    ):
        return False
    texts = await asyncio.gather(
        *(get_file(f.path, ref) for f in diff.files for ref in (base, head))
    )
    for name, old, new in zip(names, texts[::2], texts[1::2], strict=True):
        if old is None or new is None:
            return False
        try:
            if not _only_version_changed(name, old, new):
                return False
        except Exception:  # noqa: BLE001 -- fail closed
            return False
    return True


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
    get_file: collections.abc.Callable[
        [str, str], collections.abc.Awaitable[str | None]
    ],
) -> None:
    """Gate a promote again when its build has tagged a commit.

    The build may tag a version-bump commit on top of ``approved``,
    which no approval can name before the build. That commit ships on
    the approval of ``approved`` only when ``compare(approved,
    tagged_sha)`` and the files that ``get_file(path, ref)`` reads show
    a version bump and nothing else (:func:`is_version_bump`, #1134).
    An approval of ``tagged_sha`` and ``tag`` always lets it ship, also
    when ``compare`` returns ``None`` because it failed. A tag that
    resolves to no commit refuses.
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
    if diff is not None and await is_version_bump(
        diff, approved, tagged_sha, get_file
    ):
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
) -> str | None:
    """The gate of :func:`assert_not_in_release_period` on ``org``."""
    periods = org.active(environment)
    if not periods:
        return None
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

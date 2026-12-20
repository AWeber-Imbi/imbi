"""Poll a dispatched release build and act on its outcome.

The promote endpoint dispatches the project's Release workflow and hands
off here.  This module owns the wait, in two phases: it polls the build
until it reaches a terminal state, then either blocks the release or
finishes the promote (resync tags, refresh the ``Release`` node, create
the Deployment) -- and then polls that Deployment's rollout to its own
terminal state.

Both phases matter to the caller.  Creating the Deployment takes about a
second; the rollout it starts takes minutes, and *that* is what "did my
promote ship?" means.  Reporting ``success`` at the handover would tell
the UI the promote was done while the rollout had not yet started.

Progress is persisted as ``promote_*`` properties on the ``Project``
node, mirroring :mod:`imbi.api.deployment_sync.service` -- the UI polls
it through ``GET /deployments/promote-status`` rather than holding a
connection open for the length of a build.  The ``Project`` properties
are one slot: the last promote of the project writes over the others.
So each write also goes on the ``Release`` nodes of the promote's tag,
and ``promote-status?tag=`` reads that record, which no other promote
changes (UI-6).

Unlike the resync worker, the enqueueing user *is* used for attribution:
a promote is something a person did, so ``requested_by`` reaches the
``DeploymentEvent`` and the ``operations_log`` row.  It is not used for
credentials -- a background worker has no per-user identity connection,
so plugin calls resolve the Integration's own service credential
(``best_effort_identity=True``).
"""

from __future__ import annotations

import asyncio
import collections.abc
import datetime
import functools
import logging
import typing

import pydantic

from imbi.api import deploy_approvals, release_periods, stage_approvals
from imbi.api.auth import permissions, principals
from imbi.common import graph

LOGGER = logging.getLogger(__name__)

_MAX_ERROR_LEN = 500
_STATUS_WRITE_RETRIES = 3
_STATUS_RETRY_BACKOFF = 0.05

#: First gap between polls.  A release build is minutes long, so there is
#: nothing to gain from a tighter loop -- and the run is frequently still
#: ``queued`` for the first few of these.
POLL_INITIAL_SECONDS = 10.0
#: Ceiling the interval backs off to.
POLL_MAX_SECONDS = 30.0
#: Multiplier applied to the interval after each non-terminal poll.
POLL_BACKOFF = 1.5
#: How long to wait before giving up on a run.  This is not "how long a
#: build takes": ``release.yml`` declares
#: ``concurrency: release-${{ github.repository }}`` with
#: ``cancel-in-progress: false``, so a dispatch can sit queued behind
#: another release for the whole of one before its own first job starts.
TIMEOUT_SECONDS = 45 * 60

#: First gap between rollout polls.  Tighter than the build's: by this
#: point the user has already waited out a build, and a rollout is the
#: part they are watching for.
DEPLOY_POLL_INITIAL_SECONDS = 6.0
#: Ceiling the rollout interval backs off to.
DEPLOY_POLL_MAX_SECONDS = 30.0
#: How long to wait before giving up on a rollout.  Shorter than the
#: build timeout: a Deployment is not serialized behind other releases,
#: so a rollout that has not finished by now is stuck, not queued.
DEPLOY_TIMEOUT_SECONDS = 30 * 60

#: States a workflow run stops moving in.  ``DeploymentRun`` and
#: ``ArtifactRun`` share these, so both poll loops test against it.
TERMINAL_STATUSES = frozenset({'success', 'failure', 'cancelled'})

PromoteState = typing.Literal[
    'idle',
    'building',
    'deploying',
    'success',
    'build_failed',
    'deploy_failed',
    'failed',
]

#: ``principal_name`` stamped on work this worker performs itself.  The
#: promoting user is carried separately for attribution.
REQUESTED_BY = principals.RELEASE_PROMOTE


class PromoteStatus(pydantic.BaseModel):
    """In-flight (or last) promote state for a project."""

    status: PromoteState = 'idle'
    tag: str | None = None
    committish: str | None = None
    environment: str | None = None
    from_environment: str | None = None
    artifact_run_id: str | None = None
    artifact_run_url: str | None = None
    #: The ``external_run_id`` of the ``Deployment`` that the promote
    #: started, when the watcher knows it.
    deployment_run_id: str | None = None
    error: str | None = None
    requested_by: str | None = None
    updated_at: datetime.datetime | None = None


def system_auth() -> permissions.AuthContext:
    """Synthetic principal the watcher's plugin calls run under."""
    return principals.system_auth(REQUESTED_BY, 'Imbi Release Promote')


def now_iso() -> str:
    """Current UTC time in the ISO-8601 form stored on the Project node."""
    return datetime.datetime.now(datetime.UTC).isoformat()


def _is_write_conflict(exc: Exception) -> bool:
    """True if *exc* is AGE's concurrent-update conflict (TM_Updated)."""
    return 'failed to be updated' in str(exc)


#: A promote status older than this has no watcher: the watcher writes
#: the status at each poll and stops after its timeouts (for example,
#: Valkey lost the job).  Such a promote is not in flight.
PROMOTE_STALE_AFTER = datetime.timedelta(
    seconds=TIMEOUT_SECONDS + DEPLOY_TIMEOUT_SECONDS
)


def promote_in_flight(node: typing.LiteralString) -> typing.LiteralString:
    """Cypher: the promote recorded on the ``Release`` *node* is in flight.

    In flight means building or deploying.  The query needs the
    ``{stale_before}`` parameter, from :func:`stale_before`.
    """
    return (
        '(COALESCE(' + node + ".promote_status, '')"
        " IN ['building', 'deploying']"
        ' AND COALESCE(' + node + ".promote_at, '') >= {stale_before})"
    )


def stale_before() -> str:
    """The ``{stale_before}`` parameter of :func:`promote_in_flight`."""
    return (
        datetime.datetime.now(datetime.UTC) - PROMOTE_STALE_AFTER
    ).isoformat()


def _set_status_of(node: typing.LiteralString) -> typing.LiteralString:
    """Cypher: a ``SET`` of the promote state on *node*."""
    return (
        f' SET {node}.promote_status = {{status}},'
        f' {node}.promote_at = {{at}},'
        f' {node}.promote_by = {{by}},'
        f' {node}.promote_tag = {{tag}},'
        f' {node}.promote_committish = {{committish}},'
        f' {node}.promote_environment = {{environment}},'
        f' {node}.promote_from_environment = {{from_environment}},'
        f' {node}.promote_run_id = {{run_id}},'
        f' {node}.promote_run_url = {{run_url}},'
        f' {node}.promote_deployment_run_id = {{deployment_run_id}},'
        f' {node}.promote_error = {{error}}'
    )


#: Cypher: the ``Project`` ``p`` and the list ``rs`` of its ``Release``
#: nodes of ``{tag}``.  No row when there is no such ``Release``.
_RELEASES_OF_TAG: typing.LiteralString = (
    'MATCH (p:Project {{id: {project_id}}})'
    '-[:HAS_RELEASE]->(r:Release {{tag: {tag}}})'
    ' WITH p, collect(r) AS rs'
)


def _status_params(
    project_id: str,
    *,
    status: PromoteState,
    tag: str,
    committish: str,
    environment: str,
    from_environment: str,
    artifact_run_id: str = '',
    artifact_run_url: str = '',
    deployment_run_id: str = '',
    requested_by: str,
    error: str = '',
) -> dict[str, typing.Any]:
    return {
        'project_id': project_id,
        'status': status,
        'at': now_iso(),
        'by': requested_by,
        'tag': tag,
        'committish': committish,
        'environment': environment,
        'from_environment': from_environment,
        'run_id': artifact_run_id,
        'run_url': artifact_run_url,
        'deployment_run_id': deployment_run_id,
        'error': error[:_MAX_ERROR_LEN],
    }


async def set_status(
    db: graph.Graph,
    project_id: str,
    *,
    status: PromoteState,
    tag: str = '',
    committish: str = '',
    environment: str = '',
    from_environment: str = '',
    artifact_run_id: str = '',
    artifact_run_url: str = '',
    deployment_run_id: str = '',
    requested_by: str = '',
    error: str = '',
    retry: bool = True,
    owner: str | None = None,
    while_status: PromoteState | None = None,
) -> bool:
    """Persist promote state (best-effort).

    It goes on the ``Project`` node (the slot of the last promote) and on
    the ``Release`` nodes of *tag* (the record of this promote).

    *retry* re-attempts on AGE's transient concurrent-update conflict so
    the worker's authoritative transitions still land when a webhook
    touches the project mid-write, exactly as
    :func:`imbi.api.deployment_sync.service.set_status` does.

    With *owner* (the ``requested_at`` of the promote that wrote it), the
    write occurs only while that promote owns every ``Release`` of *tag*,
    and it writes all of them (:func:`claim_build`).
    A newer promote of the same tag can take over a stale claim
    (:func:`claim_build`), and the watcher of the old one must then not
    overwrite it (#1393).  A promote of another tag does not change the
    owner.  A ``Release`` that has no owner yet (claimed before the owner
    existed) matches.  An empty *owner* (a job queued before the owner
    existed) is still a check: it matches only a ``Release`` with no
    owner.  With *owner* and no ``Release`` of *tag*, nothing is written
    and the result is ``False``: there is no claim to own.

    *while_status* (with *owner* only) adds a check in the same
    statement: every ``Release`` of *tag* still has that status, or no
    status (a ``Release`` that got the tag after the claim).  Else
    nothing is written and the result is ``False``.

    Returns ``False`` only when *owner* does not own the ``Release`` of
    *tag*, or a *while_status* check fails.

    Without *owner*, a failed write is logged and returns ``True``.
    With *owner*, a failed write raises: the ownership is not known, so
    the watcher must stop before it finishes the release.  The queue
    then retries the job.
    """
    params = _status_params(
        project_id,
        status=status,
        tag=tag,
        committish=committish,
        environment=environment,
        from_environment=from_environment,
        artifact_run_id=artifact_run_id,
        artifact_run_url=artifact_run_url,
        deployment_run_id=deployment_run_id,
        requested_by=requested_by,
        error=error,
    ) | {'owner': owner, 'while_status': while_status or ''}
    query: typing.LiteralString
    if owner is not None:
        # The owner is on the Releases of the tag (claim_build), so
        # check it there, on all of them, and write all of them.  The
        # Project slot is written only after the check holds.
        query = (
            _RELEASES_OF_TAG + ' WHERE all(x IN rs WHERE'
            ' COALESCE(x.promote_owner, {owner}) = {owner}'
            " AND ({while_status} = ''"
            ' OR COALESCE(x.promote_status, {while_status})'
            ' = {while_status}))'
            + _set_status_of('p')
            + ' WITH p, rs UNWIND rs AS r'
            + _set_status_of('r')
            + ' RETURN r.id AS id'
        )
    else:
        # The Release MATCH is OPTIONAL: with no Release of the tag, the
        # Project still gets the state.
        query = (
            'MATCH (p:Project {{id: {project_id}}})'
            + _set_status_of('p')
            + ' WITH p OPTIONAL MATCH'
            ' (p)-[:HAS_RELEASE]->(r:Release {{tag: {tag}}})'
            + _set_status_of('r')
            + ' RETURN p.id AS id'
        )
    attempts = _STATUS_WRITE_RETRIES if retry else 1
    for attempt in range(attempts):
        try:
            rows = await db.execute(query, params, ['id'])
            return bool(rows) or owner is None
        except Exception as exc:
            conflict = _is_write_conflict(exc)
            if retry and conflict and attempt + 1 < attempts:
                await asyncio.sleep(_STATUS_RETRY_BACKOFF * (attempt + 1))
                continue
            if owner is not None:
                raise
            if conflict:
                LOGGER.debug(
                    'release-promote status write for %s lost a concurrent '
                    'update (status=%s); leaving the newer state in place',
                    project_id,
                    status,
                )
            else:
                LOGGER.warning(
                    'Failed to persist promote status for project %s',
                    project_id,
                    exc_info=True,
                )
            return True
    return True


async def claim_build(
    db: graph.Graph,
    project_id: str,
    *,
    tag: str,
    committish: str,
    environment: str,
    from_environment: str,
    requested_by: str,
    owner: str,
) -> bool:
    """Set the promote to ``building`` for *tag* before its dispatch.

    One statement does the check and the write, so of 2 requests for
    one tag only one gets ``True`` and dispatches (SYN-8).  The check
    reads the record of the tag on its ``Release``, so a promote of
    another tag in between does not hide it.  The ``Release`` must
    exist: the promote writes it first.  The winner stores *owner* (its
    ``requested_at``) on that ``Release``, so the watcher of a promote of
    this tag that it took over stops (#1393, :func:`set_status`).

    Two ``Release`` nodes can carry one tag (an adopted node, or another
    committish).  The claim covers all of them: it is refused while any
    of them is in flight, and it writes all of them.
    """
    query: typing.LiteralString = (
        _RELEASES_OF_TAG
        + ' WHERE none(x IN rs WHERE '
        + promote_in_flight('x')
        + ')'
        + _set_status_of('p')
        + ' WITH p, rs UNWIND rs AS r'
        + ' SET r.promote_owner = {owner}'
        + _set_status_of('r')
        + ' RETURN r.id AS id'
    )
    params = _status_params(
        project_id,
        status='building',
        tag=tag,
        committish=committish,
        environment=environment,
        from_environment=from_environment,
        requested_by=requested_by,
    ) | {'stale_before': stale_before(), 'owner': owner}
    # db.execute runs the statement again after a write conflict (for
    # example, with the other claim), so the check sees what it wrote.
    return bool(await db.execute(query, params, ['id']))


def _opt_str(value: object) -> str | None:
    text = str(value) if value is not None else ''
    return text or None


def _opt_dt(value: object) -> datetime.datetime | None:
    text = _opt_str(value)
    if text is None:
        return None
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None


_RETURN_STATUS: typing.LiteralString = """
    RETURN n.promote_status AS status,
           n.promote_at AS at,
           n.promote_by AS requested_by,
           n.promote_tag AS tag,
           n.promote_committish AS committish,
           n.promote_environment AS environment,
           n.promote_from_environment AS from_environment,
           n.promote_run_id AS run_id,
           n.promote_run_url AS run_url,
           n.promote_deployment_run_id AS deployment_run_id,
           n.promote_error AS error
"""


async def read_status(
    db: graph.Graph, project_id: str, tag: str | None = None
) -> PromoteStatus:
    """Read promote state (``idle`` default).

    Without *tag*, the last promote of the project (the ``Project``
    slot). With *tag*, the last promote of that tag, which a promote of
    another tag does not change.
    """
    if tag:
        query: typing.LiteralString = (
            'MATCH (:Project {{id: {project_id}}})'
            '-[:HAS_RELEASE]->(n:Release {{tag: {tag}}})'
            ' WHERE n.promote_status IS NOT NULL'
            + _RETURN_STATUS
            + ' ORDER BY n.promote_at DESC LIMIT 1'
        )
        params = {'project_id': project_id, 'tag': tag}
    else:
        query = 'MATCH (n:Project {{id: {project_id}}})' + _RETURN_STATUS
        params = {'project_id': project_id}
    keys = [
        'status',
        'at',
        'requested_by',
        'tag',
        'committish',
        'environment',
        'from_environment',
        'run_id',
        'run_url',
        'deployment_run_id',
        'error',
    ]
    records = await db.execute(query, params, keys)
    if not records:
        return PromoteStatus()
    row = {key: graph.parse_agtype(records[0].get(key)) for key in keys}
    status = _opt_str(row['status']) or 'idle'
    if status not in typing.get_args(PromoteState):
        # A value written by a newer/older build than this one is data we
        # can't interpret; report idle rather than failing the read and
        # blanking the whole panel.
        LOGGER.warning(
            'Unrecognized promote status %r on project %s; reporting idle',
            status,
            project_id,
        )
        status = 'idle'
    return PromoteStatus(
        status=typing.cast('PromoteState', status),
        tag=_opt_str(row['tag']),
        committish=_opt_str(row['committish']),
        environment=_opt_str(row['environment']),
        from_environment=_opt_str(row['from_environment']),
        artifact_run_id=_opt_str(row['run_id']),
        artifact_run_url=_opt_str(row['run_url']),
        deployment_run_id=_opt_str(row['deployment_run_id']),
        error=_opt_str(row['error']),
        requested_by=_opt_str(row['requested_by']),
        updated_at=_opt_dt(row['at']),
    )


class WatchJob(pydantic.BaseModel):
    """One promote awaiting its release build.

    Carries everything the completion path needs so the worker never has
    to re-derive it from a panel the user has since navigated away from.
    ``release_id`` names the ``Release`` node the promote created
    up-front, so a failed build has something to block.
    """

    org_slug: str
    project_id: str
    release_id: str
    tag: str
    committish: str
    to_environment: str
    from_environment: str = ''
    run_id: str = ''
    run_url: str = ''
    requested_by: str = ''
    #: ``false`` for releasable-only projects: build and release, no deploy.
    deploy: bool = True
    #: Full sha of the promoted commit, resolved at request time; the
    #: dispatch gate checks it.  Empty in jobs queued before the field.
    approved_sha: str = ''
    #: When the promote dispatched its build (ISO-8601).  A deployment
    #: created after it is this job's, so a reclaimed job does not
    #: dispatch it again.  Empty in jobs queued before the field.
    requested_at: str = ''


class Superseded(Exception):
    """A newer promote of the same tag took over the status (#1393)."""


class StatusWriteFailed(Exception):
    """An owner-scoped status write failed after its retries.

    The watcher must not change this into a normal return: the queue
    then leaves the job pending, and a reclaim retries it.
    """


async def _block(db: graph.Graph, job: WatchJob, reason: str) -> None:
    """Block the release of *job*'s failed build.

    The owner check and the blocker write are one statement.  When a
    newer promote of the tag owns the build, or the ``Release`` of the
    tag is gone, nothing is blocked and :class:`Superseded` is raised.
    """
    from imbi.api.endpoints import project_deployments

    if not await project_deployments.fail_promote_build(
        db,
        org_slug=job.org_slug,
        project_id=job.project_id,
        tag=job.tag,
        reason=reason,
        requested_by=job.requested_by,
        owner=job.requested_at,
    ):
        raise Superseded


async def _mark(
    db: graph.Graph,
    job: WatchJob,
    state: PromoteState,
    *,
    error: str = '',
    run_url: str | None = None,
    deployment_run_id: str = '',
) -> None:
    """Persist *state*, carrying the job's identity on every write."""
    try:
        written = await set_status(
            db,
            job.project_id,
            status=state,
            tag=job.tag,
            committish=job.committish,
            environment=job.to_environment,
            from_environment=job.from_environment,
            artifact_run_id=job.run_id,
            artifact_run_url=run_url if run_url is not None else job.run_url,
            deployment_run_id=deployment_run_id,
            requested_by=job.requested_by,
            error=error,
            owner=job.requested_at,
        )
    except Exception as exc:
        raise StatusWriteFailed from exc
    if not written:
        raise Superseded


async def run_watch(
    db: graph.Graph,
    job: WatchJob,
    *,
    valkey_client: object = None,
    timeout_seconds: float = TIMEOUT_SECONDS,
    deploy_timeout_seconds: float = DEPLOY_TIMEOUT_SECONDS,
    sleep: collections.abc.Callable[[float], collections.abc.Awaitable[None]]
    | None = None,
) -> PromoteState:
    """Poll ``job``'s release build and rollout, and act on the outcome.

    Returns the state persisted on the way out.  *sleep* is injectable so
    tests can drive the loop without real time passing; *valkey_client*
    is passed through to the tag resync the success path enqueues.
    *timeout_seconds* bounds the build, *deploy_timeout_seconds* the
    rollout that follows it.

    A run id we never learned (``run_id=''`` -- the bodiless-204 dispatch
    on appliances without the ``2026-03-10`` API version) cannot be
    watched.  That is not a build failure, so the release is *not*
    blocked: the state goes ``failed`` with an explanation and the tag is
    left shippable, because the build may well have succeeded.

    Raises :class:`Superseded` when a newer promote of the same tag owns
    the status.  Each status write checks this before the watcher
    finishes the release, so the watcher stops without effect on the
    newer one.  A failed build blocks its release only when the job
    owns the ``Release`` of the tag: a superseded watcher does not block
    the tag that the newer promote builds.

    Raises :class:`StatusWriteFailed` when a status write fails (not a
    lost ownership), also in the rollout phase, so the queue leaves the
    job pending and a reclaim retries it.
    """
    from imbi.api.endpoints import project_deployments

    napper = sleep or asyncio.sleep
    mark = functools.partial(_mark, db, job)

    if not job.run_id:
        LOGGER.warning(
            'release-promote for project %s tag %s has no run id; cannot '
            'watch the build',
            job.project_id,
            job.tag,
        )
        await mark(
            'failed',
            error=(
                'The release workflow was dispatched but the remote did not '
                'report which run it started, so Imbi cannot confirm the '
                'build. Check the run on the remote, then deploy the tag '
                'directly once it is green.'
            ),
        )
        return 'failed'

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    interval = POLL_INITIAL_SECONDS
    status = 'unknown'
    run_url = job.run_url

    while True:
        run = await project_deployments.poll_artifact_run(
            db,
            org_slug=job.org_slug,
            project_id=job.project_id,
            run_id=job.run_id,
        )
        status = run.status
        run_url = run.run_url or run_url
        if status in TERMINAL_STATUSES:
            break
        if loop.time() >= deadline:
            LOGGER.warning(
                'release-promote for project %s tag %s timed out after %.0fs '
                'with the run still %s',
                job.project_id,
                job.tag,
                timeout_seconds,
                status,
            )
            minutes = int(timeout_seconds // 60)
            await _block(
                db,
                job,
                f'Release build did not finish within {minutes} minutes '
                f'(last seen {status})',
            )
            await mark(
                'build_failed',
                error=(
                    f'Release build did not finish within {minutes} minutes. '
                    f'The release is blocked; unblock it to retry.'
                ),
                run_url=run_url or '',
            )
            return 'build_failed'
        await mark('building', run_url=run_url or '')
        await napper(interval)
        interval = min(interval * POLL_BACKOFF, POLL_MAX_SECONDS)

    if status != 'success':
        LOGGER.info(
            'release-promote build for project %s tag %s reported %s',
            job.project_id,
            job.tag,
            status,
        )
        await _block(db, job, f'Release build reported {status}')
        await mark(
            'build_failed',
            error=(
                f'The release build {status}. The release is blocked; fix '
                f'the build and promote a new version, or unblock this one '
                f'to retry it.'
            ),
            run_url=run_url or '',
        )
        return 'build_failed'

    # This conditional write is also the ownership check that gates
    # complete_promote_build.
    await mark('deploying' if job.deploy else 'success', run_url=run_url or '')
    try:
        deployment = await project_deployments.complete_promote_build(
            db,
            org_slug=job.org_slug,
            project_id=job.project_id,
            release_id=job.release_id,
            tag=job.tag,
            committish=job.committish,
            approved_sha=job.approved_sha,
            to_environment=job.to_environment,
            from_environment=job.from_environment,
            requested_by=job.requested_by,
            run_id=job.run_id,
            run_url=run_url,
            deploy=job.deploy,
            valkey_client=valkey_client,
            requested_at=job.requested_at,
        )
    except Exception as exc:
        detail: object = getattr(exc, 'detail', None)
        if not isinstance(detail, dict):
            detail = {}
        detail = typing.cast('dict[str, object]', detail)
        if detail.get('error') in (
            release_periods.BLOCKED_ERROR,
            stage_approvals.ERROR,
            deploy_approvals.ERROR,
        ):
            # Refused at dispatch: the tag exists, nothing was deployed.
            await mark(
                'failed',
                error=(
                    f'Release built, but the deployment was refused. '
                    f'{detail.get("message", "")} Deploy the tag once it '
                    f'is approved or the period ends.'
                ),
                run_url=run_url or '',
            )
            return 'failed'
        LOGGER.exception(
            'release-promote completion failed for project %s tag %s',
            job.project_id,
            job.tag,
        )
        # The build succeeded and the tag exists, so the release is not
        # blocked -- only Imbi's follow-through failed.  Surface it and
        # leave the tag shippable so a redeploy can finish the job.
        await mark(
            'failed',
            error=(
                f'Release built, but Imbi could not finish the promote: {exc}'
            ),
            run_url=run_url or '',
        )
        return 'failed'

    if deployment is None or not deployment.run_id:
        # Releasable-only (no Deployment to watch), or a plugin that
        # created one without telling us which.  Neither is a failure,
        # and neither leaves anything to poll.
        if job.deploy and deployment is not None:
            LOGGER.warning(
                'release-promote for project %s tag %s created a deployment '
                'with no run id; cannot watch the rollout',
                job.project_id,
                job.tag,
            )
        await mark('success', run_url=run_url or '')
        return 'success'

    try:
        return await _watch_rollout(
            db,
            job,
            run_id=deployment.run_id,
            initial_status=deployment.status,
            build_run_url=run_url or '',
            mark=mark,
            napper=napper,
            timeout_seconds=deploy_timeout_seconds,
        )
    except (Superseded, StatusWriteFailed):
        raise
    except Exception as exc:
        LOGGER.exception(
            'release-promote rollout watch failed for project %s tag %s',
            job.project_id,
            job.tag,
        )
        # Same reasoning as the completion failure above: the tag and the
        # Deployment both exist, so leave the release shippable.  Without
        # this the status would stay ``deploying`` forever and the UI
        # would poll a promote that nothing is driving.
        await mark(
            'failed',
            error=(f'Deployment started, but Imbi lost track of it: {exc}'),
            run_url=run_url or '',
        )
        return 'failed'


async def _close_deployment(
    db: graph.Graph,
    job: WatchJob,
    *,
    run_id: str,
    status: typing.Literal['success', 'failed'],
    note: str,
) -> None:
    """Record the rollout outcome on the deployment this promote opened.

    The watcher polls the rollout to a terminal state and used to write
    that answer only to ``Project.promote_status``, so a failed rollout
    left its deployment ``in_progress`` forever and a successful one
    depended on a webhook correlating.  Writing it here makes the
    webhook a redundant confirmation rather than the only writer.

    AGE write conflicts are retried like :func:`set_status`.  The
    operations-log entry is closed even when the graph write fails, as
    ``record_deployment`` does for the webhook.

    Failures are logged, never raised: the promote outcome is already
    decided by the time this runs, and losing the write must not turn a
    finished promote into an error.
    """
    await _write_close_out(db, job, run_id=run_id, status=status, note=note)
    if run_id:
        await _complete_opslog(job, run_id=run_id, status=status)


_FILL_PERFORMED_BY_QUERY: typing.Final[typing.LiteralString] = """
MATCH (:Project {{id: {project_id}}})<-[:BELONGS_TO]-(d:Deployment
      {{external_run_id: {run_id}}})
SET d.performed_by = COALESCE(d.performed_by, {requester})
RETURN d.id AS id
"""


async def _fill_performed_by(
    db: graph.Graph, job: WatchJob, run_id: str
) -> bool:
    """Name the requester on the run's node unless it has a deployer.

    An adopted run can carry a deployer a resync recorded from the
    remote: one atomic write keeps it.  Returns ``True`` when no node
    exists yet, so the upsert that creates it can name the requester.
    """
    if not run_id or not job.requested_by:
        return False
    try:
        rows = await db.execute(
            _FILL_PERFORMED_BY_QUERY,
            {
                'project_id': job.project_id,
                'run_id': run_id,
                'requester': job.requested_by,
            },
            ['id'],
        )
    except Exception:
        LOGGER.exception(
            'release-promote could not record the deployer of run %s', run_id
        )
        return False
    return not rows


async def _write_close_out(
    db: graph.Graph,
    job: WatchJob,
    *,
    run_id: str,
    status: typing.Literal['success', 'failed'],
    note: str,
) -> None:
    """Append the close-out event, retrying AGE write conflicts."""
    from imbi.api.endpoints.releases import append_deployment_event

    # Before the upsert too: its announcement reads the node's deployer
    # for the deployment_recorded trigger before this function returns.
    no_node = await _fill_performed_by(db, job, run_id)
    result: object = None
    for attempt in range(_STATUS_WRITE_RETRIES):
        try:
            result = await append_deployment_event(
                db,
                org_slug=job.org_slug,
                project_id=job.project_id,
                release_id=job.release_id,
                env_slug=job.to_environment,
                status=status,
                note=note,
                external_run_id=run_id or None,
                # With a run id the requester is filled in around this
                # write, only where no deployer is recorded; a node that
                # does not exist yet has none to overwrite.
                performed_by=job.requested_by or None
                if no_node or not run_id
                else None,
                source='promote-watcher',
                announce=True,
            )
        except Exception as exc:
            if _is_write_conflict(exc) and attempt + 1 < _STATUS_WRITE_RETRIES:
                await asyncio.sleep(_STATUS_RETRY_BACKOFF * (attempt + 1))
                continue
            LOGGER.exception(
                'release-promote could not close the deployment for '
                'project %s tag %s',
                job.project_id,
                job.tag,
            )
            return
        break
    if isinstance(result, str):
        LOGGER.warning(
            'release-promote could not close the deployment for project %s '
            'release %s: %s',
            job.project_id,
            job.release_id,
            result,
        )
        return
    await _fill_performed_by(db, job, run_id)


async def _complete_opslog(
    job: WatchJob,
    *,
    run_id: str,
    status: typing.Literal['success', 'failed'],
) -> None:
    """Close the rollout's operations-log entry (best-effort)."""
    from imbi.api.endpoints.operations_log import complete_opslog_entry

    try:
        await complete_opslog_entry(
            run_id,
            datetime.datetime.now(datetime.UTC),
            job.project_id,
            status,
        )
    except Exception:
        LOGGER.exception(
            'release-promote could not close the operations-log entry for '
            'project %s tag %s',
            job.project_id,
            job.tag,
        )


async def _watch_rollout(
    db: graph.Graph,
    job: WatchJob,
    *,
    run_id: str,
    initial_status: str,
    build_run_url: str,
    mark: collections.abc.Callable[..., collections.abc.Awaitable[None]],
    napper: collections.abc.Callable[[float], collections.abc.Awaitable[None]],
    timeout_seconds: float,
) -> PromoteState:
    """Poll the promote's Deployment until the rollout settles.

    A failed rollout does *not* block the release: the build was green
    and the tag is real, so the ordinary fix is to redeploy the same tag
    once the cause is fixed, which a block would refuse.  That is the
    difference between ``deploy_failed`` here and ``build_failed`` in the
    build phase.

    *build_run_url* is carried onto every write so the status keeps
    pointing at the run that built the artifact.  The Deployment's own
    URL is deliberately not swapped in: ``artifact_run_id`` names the
    build run, and pairing it with a rollout URL would describe two
    different runs as one.
    """
    from imbi.api.endpoints import project_deployments

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    interval = DEPLOY_POLL_INITIAL_SECONDS
    status = initial_status
    target = job.to_environment or 'its environment'

    while status not in TERMINAL_STATUSES:
        if loop.time() >= deadline:
            minutes = int(timeout_seconds // 60)
            LOGGER.warning(
                'release-promote rollout for project %s tag %s timed out '
                'after %.0fs with the deployment still %s',
                job.project_id,
                job.tag,
                timeout_seconds,
                status,
            )
            await _close_deployment(
                db,
                job,
                run_id=run_id,
                status='failed',
                note=(
                    f'rollout did not finish within {minutes} minutes '
                    f'(last seen {status})'
                ),
            )
            await mark(
                'deploy_failed',
                error=(
                    f'The deployment to {target} did not finish within '
                    f'{minutes} minutes (last seen {status}). The release is '
                    f'not blocked -- redeploy {job.tag} once the cause is '
                    f'fixed.'
                ),
                run_url=build_run_url,
                deployment_run_id=run_id,
            )
            return 'deploy_failed'
        await mark(
            'deploying', run_url=build_run_url, deployment_run_id=run_id
        )
        await napper(interval)
        interval = min(interval * POLL_BACKOFF, DEPLOY_POLL_MAX_SECONDS)
        run = await project_deployments.poll_promote_rollout(
            db,
            org_slug=job.org_slug,
            project_id=job.project_id,
            run_id=run_id,
        )
        status = run.status

    if status != 'success':
        LOGGER.info(
            'release-promote rollout for project %s tag %s reported %s',
            job.project_id,
            job.tag,
            status,
        )
        await _close_deployment(
            db,
            job,
            run_id=run_id,
            status='failed',
            note=f'rollout {status}',
        )
        await mark(
            'deploy_failed',
            error=(
                f'The deployment of {job.tag} to {target} {status}. The '
                f'release is not blocked -- redeploy it once the cause is '
                f'fixed.'
            ),
            run_url=build_run_url,
            deployment_run_id=run_id,
        )
        return 'deploy_failed'

    await _close_deployment(
        db, job, run_id=run_id, status='success', note='rollout succeeded'
    )
    await mark('success', run_url=build_run_url, deployment_run_id=run_id)
    return 'success'

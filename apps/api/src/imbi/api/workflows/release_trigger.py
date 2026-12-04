"""Start the ``release_recorded`` triggers of a release of a releasable
project (a library).

imbi-api calls :func:`announce` when the tag of a release of a
releasable project exists: after a release cut, or after the release
workflow of a cut finishes (``complete_promote_build`` with no
deployment). A publish does not announce: the gateway publishes a
release when a rollout succeeds, and a releasable project has no
rollout.

:func:`announce` runs :meth:`ReleaseTrigger.write` in its own
transaction. It writes a ``release_outbox`` row when the release is at
most :data:`MAX_AGE` old and the org has an enabled binding
(:func:`has_bindings`). After the commit, :meth:`ReleaseTrigger.
recorded` reads the rows of the release and starts a run for each
binding whose params match.

The binding's trigger node id, the project id, and the tag are the
idempotency key, so a release starts one run of each binding, also when
it is announced again. The trigger deletes a row when no run failed to
start; else the workflow sweep calls it again
(:func:`imbi.api.workflows.sweeper.sweep_once`).
"""

import dataclasses
import datetime
import logging
import typing
import uuid
from collections import abc

import psycopg
from psycopg import rows as pg_rows

from imbi.api.workflows import runs as runs_module
from imbi.api.workflows import shipped, store
from imbi.common import clickhouse, versioning
from imbi.common import graph as graph_db
from imbi.common.workflows import graph, validation
from imbi.common.workflows.registry import release_recorded

LOGGER = logging.getLogger(__name__)

KIND = release_recorded.TYPE

#: A release older than this starts no run.
MAX_AGE = datetime.timedelta(hours=3)


@dataclasses.dataclass(frozen=True)
class Recorded:
    """A release of a releasable project whose tag exists."""

    org_slug: str
    project_id: str
    project_slug: str
    tag: str
    #: The commit of the tag, as Imbi stores it (the short form).
    committish: str
    release_url: str | None
    performed_by: str | None
    #: The time of the release.
    timestamp: datetime.datetime


async def has_bindings(
    conn: psycopg.AsyncConnection[typing.Any], organization_id: str
) -> bool:
    """Return whether the org has an enabled ``release_recorded``
    binding of an active workflow. It reads one partial index
    (``trigger_bindings_release_recorded_idx``)."""
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM workflows.trigger_bindings AS b'
        ' JOIN workflows.workflows AS w ON w.id = b.workflow_id'
        # A literal type, so the planner uses the partial index.
        " WHERE b.type = 'release_recorded' AND b.organization_id = %s"
        " AND b.enabled AND NOT b.removed AND w.status = 'active')",
        (organization_id,),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


def _matches(binding: store.Row, row: store.Row) -> bool:
    """Return whether an outbox row starts a run of ``binding``. A
    workflow activated after the release does not match."""
    params: dict[str, typing.Any] = binding['params']
    projects: list[str] = params.get('projects') or []
    return binding['activated_at'] <= row['created_at'] and (
        not projects or row['project_id'] in projects
    )


def previous_release(
    tag: str,
    sha: str | None,
    tags: list[dict[str, typing.Any]],
    authored_by_sha: abc.Mapping[str, datetime.datetime],
) -> dict[str, typing.Any] | None:
    """Return the ``tags`` row of the release before ``tag``.

    The same ranking as the release drift
    (:func:`imbi.common.versioning.latest_release_tag`), over the tags
    other than ``tag`` that are on another commit. When Imbi has synced
    the commit of ``sha``, a tag on a newer commit (a release branch) is
    not a candidate. ``authored_by_sha`` maps each lowercase commit to
    its authored time.
    """
    current = next(
        (
            at
            for commit, at in authored_by_sha.items()
            if shipped.same_sha(commit, sha)
        ),
        None,
    )
    candidates: list[dict[str, typing.Any]] = []
    for row in tags:
        tag_sha = str(row.get('sha') or '').lower()
        if str(row['name']) == tag or shipped.same_sha(tag_sha, sha):
            continue
        at = authored_by_sha.get(tag_sha)
        if current is not None and at is not None and at > current:
            continue
        candidates.append(row)
    return versioning.latest_release_tag(candidates, authored_by_sha)


class Facts:
    """Builds the payload of a run from the tags and pull requests in
    ClickHouse, and the ticket links in Postgres."""

    def __init__(self, pool: store.Pool) -> None:
        self._pull_requests = shipped.PullRequests(pool)

    async def payload(self, row: store.Row) -> dict[str, typing.Any]:
        """Return the run payload of an outbox row."""
        sha: str | None = row['committish'] or None
        previous_tag: str | None = None
        previous_sha: str | None = None
        try:
            previous = await self._previous(row['project_id'], row['tag'], sha)
        except Exception:  # ClickHouse down: the run starts without it
            LOGGER.exception(
                'Could not read the releases of project %s',
                row['project_id'],
            )
            previous = None
        if previous is not None:
            previous_tag = str(previous['name'])
            previous_sha = str(previous['sha']) or None
        # A release workflow can push the commit it tags just before the
        # tag, so the commit may not be synced yet: the release time
        # then ends the range.
        pull_requests = await self._pull_requests.between(
            row['organization_id'],
            row['project_id'],
            previous_sha,
            sha,
            until=row['recorded_at'],
        )
        return {
            'project': row['project_id'],
            'project_slug': row['project_slug'],
            'version': row['tag'],
            'sha': sha,
            'previous_version': previous_tag,
            'previous_sha': previous_sha,
            'performed_by': row['performed_by'],
            'release_url': row['release_url'],
            'pull_requests': pull_requests,
            'ticket_keys': shipped.all_ticket_keys(pull_requests),
        }

    @staticmethod
    async def _previous(
        project_id: str, tag: str, sha: str | None
    ) -> dict[str, typing.Any] | None:
        """Return the ``tags`` row of the release before ``tag``."""
        tags = await clickhouse.query(
            'SELECT name, sha, tagged_at, recorded_at FROM tags FINAL'
            ' WHERE project_id = {project_id:String}',
            {'project_id': project_id},
        )
        shas = sorted({str(r['sha']).lower() for r in tags if r.get('sha')})
        commits = await clickhouse.query(
            'SELECT sha, authored_at FROM commits FINAL'
            ' WHERE project_id = {project_id:String}'
            ' AND (has({shas:Array(String)}, lower(sha))'
            ' OR startsWith(lower(sha), {sha:String}))',
            {
                'project_id': project_id,
                'shas': shas,
                # Never empty, so it matches no commit without a sha.
                'sha': (sha or '-').lower(),
            },
        )
        authored = {
            str(c['sha']).lower(): at
            for c in commits
            if (at := clickhouse.as_utc_or_none(c.get('authored_at')))
        }
        return previous_release(tag, sha, tags, authored)


class Outbox:
    """The ``release_outbox`` rows."""

    def __init__(self, pool: store.Pool) -> None:
        self._pool = pool

    async def pending(
        self, project_id: str | None = None, tag: str | None = None
    ) -> list[store.Row]:
        """Return the rows of a release, or every row, oldest first."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=pg_rows.dict_row) as cursor,
        ):
            if project_id is None or tag is None:
                await cursor.execute(
                    'SELECT * FROM workflows.release_outbox'
                    ' ORDER BY created_at, id'
                )
            else:
                await cursor.execute(
                    'SELECT * FROM workflows.release_outbox'
                    ' WHERE project_id = %s AND tag = %s'
                    ' ORDER BY created_at, id',
                    (project_id, tag),
                )
            return await cursor.fetchall()

    async def started(self, row_ids: list[uuid.UUID]) -> None:
        """Delete rows."""
        if not row_ids:
            return
        async with self._pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflows.release_outbox WHERE id = ANY(%s)',
                (row_ids,),
            )


class ReleaseTrigger:
    """Starts the ``release_recorded`` runs of imbi-api."""

    def __init__(
        self,
        definitions: store.WorkflowStore,
        runs: runs_module.RunStore,
        outbox: Outbox,
        payload: abc.Callable[
            [store.Row], abc.Awaitable[dict[str, typing.Any]]
        ],
    ) -> None:
        self._definitions = definitions
        self._runs = runs
        self._outbox = outbox
        self._payload = payload

    async def write(
        self,
        execute: graph_db.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
        event: Recorded,
    ) -> bool:
        """Write the outbox row of ``event`` in the transaction of
        ``conn``. Return whether the release has a row: only one at
        most :data:`MAX_AGE` old, in an org with a binding."""
        if event.timestamp < datetime.datetime.now(datetime.UTC) - MAX_AGE:
            return False
        found = await execute(
            'MATCH (o:Organization {{slug: {org_slug}}}) RETURN o.id AS id',
            {'org_slug': event.org_slug},
            ['id'],
        )
        organization_id = shipped.text(found[0]['id']) if found else None
        if organization_id is None or not await has_bindings(
            conn, organization_id
        ):
            return False
        await conn.execute(
            'INSERT INTO workflows.release_outbox (organization_id,'
            ' project_id, project_slug, tag, committish, release_url,'
            ' performed_by, recorded_at, created_at)'
            # clock_timestamp(), not NOW(): a workflow activated after
            # the transaction began but seen by has_bindings must match.
            ' VALUES (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())'
            # A row of the release that is not done yet starts its runs.
            ' ON CONFLICT (project_id, tag) DO NOTHING',
            (
                organization_id,
                event.project_id,
                event.project_slug,
                event.tag,
                event.committish,
                event.release_url,
                event.performed_by,
                event.timestamp,
            ),
        )
        return True

    async def recorded(self, event: Recorded) -> None:
        """Start the runs of the outbox rows of a release, after the
        write commits."""
        await self.start(event.project_id, event.tag)

    async def start(
        self, project_id: str | None = None, tag: str | None = None
    ) -> None:
        """Start the runs of the outbox rows of a release, or of every
        row (the sweep). A row whose runs all started is deleted."""
        started: list[uuid.UUID] = []
        for row in await self._outbox.pending(project_id, tag):
            try:
                ok = await self._start(row)
            except Exception:  # the sweep tries again
                LOGGER.exception(
                    'Release %s of project %s did not start its workflows',
                    row['tag'],
                    row['project_id'],
                )
                continue
            if ok:
                started.append(row['id'])
        await self._outbox.started(started)

    async def _start(self, row: store.Row) -> bool:
        """Start a run for each binding that ``row`` matches. Return
        ``False`` when a run failed to start. A row that is older than
        :data:`MAX_AGE` starts nothing, so a retry cannot start a run
        for a stale release."""
        if row['recorded_at'] < datetime.datetime.now(datetime.UTC) - MAX_AGE:
            LOGGER.warning(
                'Release %s of project %s is too old; its workflows do not'
                ' start',
                row['tag'],
                row['project_id'],
            )
            return True
        bindings = [
            binding
            for binding in await self._definitions.active_bindings(
                row['organization_id'], [KIND]
            )
            if _matches(binding, row)
        ]
        if not bindings:
            return True
        payload = await self._payload(row)
        failed = False
        for binding in bindings:
            failed = not await self._run(row, binding, payload) or failed
        return not failed

    async def _run(
        self,
        row: store.Row,
        binding: store.Row,
        payload: dict[str, typing.Any],
    ) -> bool:
        """Start the run of ``binding``. Return ``False`` when it failed
        to start for a reason other than an inactive workflow."""
        workflow_id = binding['workflow_id']
        origin_id = f'{row["project_id"]}:{row["tag"]}'
        try:
            settings = graph.Settings.model_validate(binding['settings'])
            await self._runs.create(
                runs_module.NewRun(
                    organization_id=row['organization_id'],
                    workflow_id=workflow_id,
                    version=binding['active_version'],
                    trigger_node_id=binding['node_id'],
                    origin_kind=KIND,
                    origin_id=origin_id,
                    origin={
                        'kind': KIND,
                        'project_id': row['project_id'],
                        'tag': row['tag'],
                    },
                    # One run per binding and release.
                    idempotency_key=f'{binding["node_id"]}:{origin_id}',
                    payload=payload,
                    concurrency_key=validation.concurrency_key(
                        settings, str(workflow_id), payload
                    ),
                    activated_by=binding['activated_by'],
                    dedupe_key=validation.dedupe_key(settings, payload),
                    dedupe_window_seconds=settings.dedupe_window_seconds,
                    skip_duplicate=True,
                    project_id=row['project_id'],
                )
            )
        except Exception as error:  # one workflow must not stop the rest
            LOGGER.exception(
                'Release %s of project %s did not start workflow %s',
                row['tag'],
                row['project_id'],
                workflow_id,
            )
            # A workflow that is no longer active has no run to start.
            return isinstance(error, runs_module.NotActive)
        return True


_trigger: ReleaseTrigger | None = None


def register(trigger: ReleaseTrigger | None) -> None:
    """Set the trigger that :func:`announce` uses. ``None`` announces
    nothing."""
    global _trigger
    _trigger = trigger


async def announce(db: graph_db.Graph, event: Recorded) -> None:
    """Write the outbox row of a release, then start its runs.

    The tag already exists on the code host, so a failure here does not
    fail the caller: it is logged. A failure after the row commits is
    retried by the workflow sweep.
    """
    trigger = _trigger
    if trigger is None:
        return

    async def work(
        execute: graph_db.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> bool:
        return await trigger.write(execute, conn, event)

    try:
        written = await db.locked_with_connection(
            f'release-recorded:{event.project_id}:{event.tag}', work
        )
    except Exception:
        LOGGER.exception(
            'Release %s of project %s did not write its workflow outbox'
            ' row; its release_recorded runs do not start',
            event.tag,
            event.project_id,
        )
        return
    if not written:
        return
    try:
        await trigger.recorded(event)
    except Exception:
        LOGGER.exception(
            'Could not announce release %s of project %s',
            event.tag,
            event.project_id,
        )

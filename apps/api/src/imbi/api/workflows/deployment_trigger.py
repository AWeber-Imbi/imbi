"""Start the ``deployment_recorded`` triggers of a finished deployment.

The deployment announcer (:func:`imbi.common.deployments.
register_announcer`). A deployment write that a caller announces (a
gateway report of a GitHub ``deployment_status``, an Imbi promote) and
that moves the deployment to ``success``, ``failed``, or
``rolled_back`` calls :meth:`DeploymentTrigger.write` in its
transaction. It writes a ``deployment_outbox`` row when the event is at
most :data:`MAX_AGE` old and the org has an enabled binding
(:func:`has_bindings`). After the commit, :meth:`DeploymentTrigger.
recorded` reads the rows of the deployment and starts a run for each
binding whose params match. A resync backfill is not announced, so it
starts nothing.

The binding's trigger node id, the deployment id, and the status are
the idempotency key, so a repeat starts no second run. The trigger
deletes a row when no run failed to start; else the workflow sweep
calls it again (:func:`imbi.api.workflows.sweeper.sweep_once`).
"""

import datetime
import logging
import re
import typing
import uuid
from collections import abc

import psycopg
from psycopg import rows as pg_rows

from imbi.api.workflows import runs as runs_module
from imbi.api.workflows import store
from imbi.common import clickhouse
from imbi.common import deployments as deployment_nodes
from imbi.common import graph as graph_db
from imbi.common.workflows import graph, validation
from imbi.common.workflows.registry import deployment_recorded

LOGGER = logging.getLogger(__name__)

KIND = deployment_recorded.TYPE

#: A deployment event older than this starts no run.
MAX_AGE = datetime.timedelta(hours=3)

#: The trigger status of each finished deployment status.
STATUSES: dict[str, deployment_recorded.Status] = {
    'success': 'success',
    'failed': 'failure',
    'rolled_back': 'failure',
}

#: How many earlier successful deployments the payload reads to find
#: the previous one and a rollback.
_HISTORY = 200

#: An Imbi ticket key, such as ``T-12``, in a title or a branch.
_TICKET_KEY = re.compile(
    r'(?<![A-Za-z0-9])T-(\d+)(?![A-Za-z0-9])', re.IGNORECASE
)


async def has_bindings(
    conn: psycopg.AsyncConnection[typing.Any], organization_id: str
) -> bool:
    """Return whether the org has an enabled ``deployment_recorded``
    binding of an active workflow. It runs in the transaction of each
    announced deployment write, so it reads one partial index
    (``trigger_bindings_deployment_recorded_idx``)."""
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM workflows.trigger_bindings AS b'
        ' JOIN workflows.workflows AS w ON w.id = b.workflow_id'
        # A literal type, so the planner uses the partial index.
        " WHERE b.type = 'deployment_recorded' AND b.organization_id = %s"
        " AND b.enabled AND NOT b.removed AND w.status = 'active')",
        (organization_id,),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


def ticket_keys(*texts: str | None) -> list[str]:
    """Return the sorted ``T-<n>`` keys in ``texts``, upper case."""
    found = {
        f'T-{int(match.group(1))}'
        for text in texts
        if text
        for match in _TICKET_KEY.finditer(text)
    }
    return sorted(found, key=_key_order)


def _key_order(key: str) -> tuple[int, str]:
    return int(key.partition('-')[2]), key


def _same_sha(left: str | None, right: str | None) -> bool:
    """Return whether two commits are the same, when one or both are
    the short form."""
    if not left or not right:
        return False
    left, right = left.lower(), right.lower()
    return left.startswith(right) or right.startswith(left)


def previous_and_rollback(
    sha: str | None, earlier: list[str | None]
) -> tuple[str | None, bool]:
    """Return the previous commit and whether ``sha`` is a rollback.

    ``earlier`` holds the commits of the earlier successful deployments
    of the project to the environment, newest first. The previous commit
    is the first one. Imbi does not store commit ancestry, so a rollback
    is a deployment of a commit that is not the previous one but is the
    commit of an older successful deployment.
    """
    known = [value for value in earlier if value]
    if not known:
        return None, False
    previous = known[0]
    rollback = not _same_sha(sha, previous) and any(
        _same_sha(sha, older) for older in known[1:]
    )
    return previous, rollback


def _matches(binding: store.Row, row: store.Row) -> bool:
    """Return whether an outbox row starts a run of ``binding``. A
    workflow activated after the deployment does not match."""
    params: dict[str, typing.Any] = binding['params']
    environments: list[str] = params.get('environments') or []
    statuses: list[str] = params.get('statuses') or []
    projects: list[str] = params.get('projects') or []
    return (
        binding['activated_at'] <= row['created_at']
        and (not environments or row['environment'] in environments)
        and (not statuses or row['status'] in statuses)
        and (not projects or row['project_id'] in projects)
    )


_DEPLOYMENT_QUERY: typing.Final[typing.LiteralString] = """
MATCH (d:Deployment) WHERE d.id IN {ids}
MATCH (p:Project)<-[:BELONGS_TO]-(d)
OPTIONAL MATCH (r:Release)-[:HAS_DEPLOYMENT]->(d)
RETURN p.slug AS project_slug,
       d.created_at AS created_at,
       d.performed_by AS performed_by,
       COALESCE(r.tag, d.release_tag) AS tag,
       COALESCE(r.committish, d.release_committish) AS committish
"""

#: The earlier successful deployments of a project to an environment,
#: newest first. ``created_at`` is an ISO string; the caller compares
#: it with the deployment's.
_EARLIER_QUERY: typing.Final[typing.LiteralString] = """
MATCH (p:Project {{id: {project_id}}})<-[:BELONGS_TO]-(d:Deployment)
      -[:TARGETS]->(:Environment {{slug: {env_slug}}})
WHERE d.status = 'success' AND d.id <> {deployment_id}
  AND ({before} IS NULL OR d.created_at < {before})
OPTIONAL MATCH (r:Release)-[:HAS_DEPLOYMENT]->(d)
RETURN d.created_at AS created_at,
       COALESCE(r.committish, d.release_committish) AS committish
ORDER BY d.created_at DESC
LIMIT {limit}
"""


def _parse_time(value: typing.Any) -> datetime.datetime | None:
    if not value:
        return None
    parsed = datetime.datetime.fromisoformat(str(value))
    return deployment_nodes.as_utc(parsed)


def _text(value: typing.Any) -> str | None:
    parsed = graph_db.parse_agtype(value)
    return None if parsed is None or parsed == '' else str(parsed)


class DeploymentGone(LookupError):
    """The deployment of an outbox row is not in the graph."""


class Facts:
    """Builds the payload of a run from the graph, the pull requests in
    ClickHouse, and the ticket links in Postgres."""

    def __init__(
        self,
        pool: store.Pool,
        db: abc.Callable[[], graph_db.Graph | None],
    ) -> None:
        self._pool = pool
        self._db = db

    async def payload(self, row: store.Row) -> dict[str, typing.Any]:
        """Return the run payload of an outbox row.

        Raises:
            DeploymentGone: The deployment is not in the graph.
            RuntimeError: The graph is not open.

        """
        db = self._db()
        if db is None:
            raise RuntimeError('The graph is not open')
        found = await db.execute(
            _DEPLOYMENT_QUERY,
            {'ids': [row['deployment_id']]},
            [
                'project_slug',
                'created_at',
                'performed_by',
                'tag',
                'committish',
            ],
        )
        if not found:
            raise DeploymentGone(row['deployment_id'])
        deployment = found[0]
        sha = _text(deployment['committish'])
        tag = _text(deployment['tag'])
        created_at = _parse_time(
            graph_db.parse_agtype(deployment['created_at'])
        )
        earlier = await self._earlier(db, row, created_at)
        previous, rollback = previous_and_rollback(sha, earlier)
        pull_requests = await self.pull_requests(
            row['organization_id'], row['project_id'], previous, sha
        )
        return {
            'project': row['project_id'],
            'project_slug': _text(deployment['project_slug']) or '',
            'environment': row['environment'],
            'status': row['status'],
            'version': tag or sha,
            'sha': sha,
            'previous_sha': previous,
            'performed_by': row['performed_by']
            or _text(deployment['performed_by']),
            'is_rollback': rollback,
            'pull_requests': pull_requests,
            'ticket_keys': sorted(
                {k for pr in pull_requests for k in pr['ticket_keys']},
                key=_key_order,
            ),
        }

    @staticmethod
    async def _earlier(
        db: graph_db.Graph,
        row: store.Row,
        created_at: datetime.datetime | None,
    ) -> list[str | None]:
        """Return the commits of the successful deployments of the
        project to the environment before this one, newest first."""
        found = await db.execute(
            _EARLIER_QUERY,
            {
                'project_id': row['project_id'],
                'env_slug': row['environment'],
                'deployment_id': row['deployment_id'],
                # Before the limit, so newer deployments cannot fill it.
                # Writers store UTC ``isoformat`` strings, which sort
                # in time order.
                'before': None
                if created_at is None
                else created_at.isoformat(),
                'limit': _HISTORY,
            },
            ['created_at', 'committish'],
        )
        earlier: list[tuple[datetime.datetime, str | None]] = []
        for entry in found:
            at = _parse_time(graph_db.parse_agtype(entry['created_at']))
            if at is None or (created_at is not None and at >= created_at):
                continue
            earlier.append((at, _text(entry['committish'])))
        earlier.sort(key=lambda item: item[0], reverse=True)
        return [sha for _, sha in earlier]

    async def pull_requests(
        self,
        organization_id: str,
        project_id: str,
        previous: str | None,
        sha: str | None,
    ) -> list[dict[str, typing.Any]]:
        """Return the pull requests merged after ``previous`` up to
        ``sha``, oldest merge first, at most
        :data:`deployment_recorded.MAX_PULL_REQUESTS`.

        Imbi does not store commit ancestry, so the range is by time: a
        pull request merged after the commit time of ``previous`` and at
        or before the commit time of ``sha``. Empty when either commit
        is unknown, or ``sha`` is older than ``previous``.
        """
        if not previous or not sha or _same_sha(previous, sha):
            return []
        try:
            rows = await self._merged_between(project_id, previous, sha)
        except Exception:  # ClickHouse down: the run starts without them
            LOGGER.exception(
                'Could not read the pull requests of project %s', project_id
            )
            return []
        linked = await self._linked_tickets(
            organization_id, [str(r['url']) for r in rows]
        )
        return [
            {
                'url': str(r['url']),
                'number': int(r['pr_number']),
                'title': str(r['title']),
                'branch': str(r.get('head_ref') or ''),
                'author': str(r['author']),
                'merged_by': str(r.get('merged_by') or ''),
                'ticket_keys': sorted(
                    set(ticket_keys(str(r['title']), r.get('head_ref')))
                    | linked.get(_link_url(str(r['url'])), set()),
                    key=_key_order,
                ),
            }
            for r in rows
        ]

    @staticmethod
    async def _merged_between(
        project_id: str, previous: str, sha: str
    ) -> list[dict[str, typing.Any]]:
        commits = await clickhouse.query(
            'SELECT sha, coalesce(committed_at, authored_at) AS at'
            ' FROM commits FINAL'
            ' WHERE project_id = {project_id:String}'
            ' AND (startsWith(sha, {previous:String})'
            ' OR startsWith(sha, {sha:String}))',
            {
                'project_id': project_id,
                'previous': previous.lower(),
                'sha': sha.lower(),
            },
        )
        since = until = None
        for commit in commits:
            at = deployment_nodes.as_utc(commit['at'])
            if _same_sha(str(commit['sha']), previous):
                since = at
            if _same_sha(str(commit['sha']), sha):
                until = at
        if since is None or until is None or until <= since:
            return []
        return await clickhouse.query(
            'SELECT pr_number, title, url, author, head_ref, merged_by'
            ' FROM pull_requests FINAL'
            ' WHERE project_id = {project_id:String} AND merged'
            " AND merged_at > {since:DateTime64(3, 'UTC')}"
            " AND merged_at <= {until:DateTime64(3, 'UTC')}"
            ' ORDER BY merged_at, pr_number'
            ' LIMIT {limit:UInt32}',
            {
                'project_id': project_id,
                'since': since,
                'until': until,
                'limit': deployment_recorded.MAX_PULL_REQUESTS,
            },
        )

    async def _linked_tickets(
        self, organization_id: str, urls: list[str]
    ) -> dict[str, set[str]]:
        """Return the short ids of the tickets that link each pull
        request, by normalized URL."""
        if not urls:
            return {}
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=pg_rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'SELECT l.url, t.short_id FROM tickets.ticket_links AS l'
                ' JOIN tickets.tickets AS t'
                '   ON t.organization_id = l.organization_id'
                '  AND t.id = l.ticket_id'
                " WHERE l.organization_id = %s AND l.kind = 'pull_request'"
                " AND rtrim(lower(l.url), '/') = ANY(%s)",
                (organization_id, [_link_url(url) for url in urls]),
            )
            found: dict[str, set[str]] = {}
            for entry in await cursor.fetchall():
                found.setdefault(_link_url(entry['url']), set()).add(
                    str(entry['short_id']).upper()
                )
            return found


def _link_url(url: str) -> str:
    return url.lower().rstrip('/')


class Outbox:
    """The ``deployment_outbox`` rows."""

    def __init__(self, pool: store.Pool) -> None:
        self._pool = pool

    async def pending(
        self, deployment_id: str | None = None
    ) -> list[store.Row]:
        """Return the rows of a deployment, or every row, oldest
        first."""
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=pg_rows.dict_row) as cursor,
        ):
            if deployment_id is None:
                await cursor.execute(
                    'SELECT * FROM workflows.deployment_outbox'
                    ' ORDER BY created_at, id'
                )
            else:
                await cursor.execute(
                    'SELECT * FROM workflows.deployment_outbox'
                    ' WHERE deployment_id = %s ORDER BY created_at, id',
                    (deployment_id,),
                )
            return await cursor.fetchall()

    async def started(self, row_ids: list[uuid.UUID]) -> None:
        """Delete rows."""
        if not row_ids:
            return
        async with self._pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflows.deployment_outbox WHERE id = ANY(%s)',
                (row_ids,),
            )


class DeploymentTrigger:
    """The deployment announcer of imbi-api."""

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
        event: deployment_nodes.Recorded,
    ) -> bool:
        """Write the outbox row of ``event`` in its transaction. Return
        whether it did: only for a finished deployment at most
        :data:`MAX_AGE` old, in an org with a binding."""
        status = STATUSES.get(event.status)
        if status is None:
            return False
        if event.timestamp < datetime.datetime.now(datetime.UTC) - MAX_AGE:
            return False
        found = await execute(
            'MATCH (o:Organization {{slug: {org_slug}}}) RETURN o.id AS id',
            {'org_slug': event.org_slug},
            ['id'],
        )
        organization_id = _text(found[0]['id']) if found else None
        if organization_id is None or not await has_bindings(
            conn, organization_id
        ):
            return False
        await conn.execute(
            'INSERT INTO workflows.deployment_outbox (organization_id,'
            ' deployment_id, project_id, environment, status,'
            ' performed_by, recorded_at, created_at)'
            # clock_timestamp(), not NOW(): a workflow activated after
            # the transaction began but seen by has_bindings must match.
            ' VALUES (%s, %s, %s, %s, %s, %s, %s, clock_timestamp())',
            (
                organization_id,
                event.deployment_id,
                event.project_id,
                event.env_slug,
                status,
                event.performed_by,
                event.timestamp,
            ),
        )
        return True

    async def recorded(self, event: deployment_nodes.Recorded) -> None:
        """Start the runs of the outbox rows of a deployment, after the
        write commits."""
        await self.start(event.deployment_id)

    async def start(self, deployment_id: str | None = None) -> None:
        """Start the runs of the outbox rows of a deployment, or of every
        row (the sweep). A row whose runs all started is deleted."""
        started: list[uuid.UUID] = []
        for row in await self._outbox.pending(deployment_id):
            try:
                ok = await self._start(row)
            except Exception:  # the sweep tries again
                LOGGER.exception(
                    'Deployment %s did not start its workflows',
                    row['deployment_id'],
                )
                continue
            if ok:
                started.append(row['id'])
        await self._outbox.started(started)

    async def _start(self, row: store.Row) -> bool:
        """Start a run for each binding that ``row`` matches. Return
        ``False`` when a run failed to start. A row that is older than
        :data:`MAX_AGE` starts nothing, so a retry cannot start a run
        for a stale deployment."""
        if row['recorded_at'] < datetime.datetime.now(datetime.UTC) - MAX_AGE:
            LOGGER.warning(
                'Deployment %s is too old; its workflows do not start',
                row['deployment_id'],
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
        try:
            payload = await self._payload(row)
        except DeploymentGone:
            # A deleted deployment has nothing to report: drop the row
            # rather than retry it on every sweep.
            LOGGER.warning(
                'Deployment %s is gone; its workflows do not start',
                row['deployment_id'],
            )
            return True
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
        try:
            settings = graph.Settings.model_validate(binding['settings'])
            await self._runs.create(
                runs_module.NewRun(
                    organization_id=row['organization_id'],
                    workflow_id=workflow_id,
                    version=binding['active_version'],
                    trigger_node_id=binding['node_id'],
                    origin_kind=KIND,
                    origin_id=row['deployment_id'],
                    origin={
                        'kind': KIND,
                        'deployment_id': row['deployment_id'],
                        'project_id': row['project_id'],
                        'environment': row['environment'],
                        'status': row['status'],
                    },
                    # One run per binding, deployment, and status.
                    idempotency_key=(
                        f'{binding["node_id"]}:{row["deployment_id"]}'
                        f':{row["status"]}'
                    ),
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
                'Deployment %s did not start workflow %s',
                row['deployment_id'],
                workflow_id,
            )
            # A workflow that is no longer active has no run to start.
            return isinstance(error, runs_module.NotActive)
        return True

"""``Deployment`` node reads and writes.

A deployment used to be a JSON element in the ``deployments`` array
property on the ``(:Release)-[:DEPLOYED_TO]->(:Environment)`` edge.  It
is now a node::

    (:Project)<-[:BELONGS_TO]-(d:Deployment)-[:TARGETS]->(:Environment)
    (:Release)-[:HAS_DEPLOYMENT]->(d)   # attached once resolved
    (:User)-[:PERFORMED]->(d)           # optional

which makes every update a single-node write rather than a
read-modify-write of the whole array, makes the in-flight backlog
queryable from Cypher, and lets an event be recorded against
``Project`` + ``Environment`` before (or without) a ``Release`` to
attach it to.

This module lives in ``imbi.common`` because both the API (writes and
the release-train reads) and the scoring engine (which derives a
project's per-environment status) need it.

Nothing reads or writes the legacy array any more.  The
``deployment-array-drop`` maintenance operation removes it from the
stored edges.

"""

import asyncio
import collections.abc as abc
import dataclasses
import datetime
import json
import logging
import typing

import nanoid
import psycopg

from imbi.common import graph, models

LOGGER = logging.getLogger(__name__)

DeploymentStatus = typing.Literal[
    'pending',
    'in_progress',
    'success',
    'failed',
    'rolled_back',
]

#: Plugin run status -> deployment status.  The ``DeploymentEvent``
#: vocabulary has no ``cancelled`` bucket, so a cancelled run reads as
#: a failed terminal -- what matters downstream is that it stopped.
RUN_STATUS_TO_STATUS: dict[str, DeploymentStatus] = {
    'queued': 'pending',
    'pending': 'pending',
    'in_progress': 'in_progress',
    'success': 'success',
    'failure': 'failed',
    'cancelled': 'failed',
}

#: How an upsert changed the node.  ``created`` is a brand-new node,
#: ``updated`` a status/note/URL change on an existing one, and
#: ``noop`` a replay that carried nothing new -- resync counts on the
#: distinction to keep its summary honest.  A ``noop`` still executes
#: the ``SET``, it just writes the values already there and leaves
#: ``updated_at`` and ``history`` alone.
UpsertOutcome = typing.Literal['created', 'updated', 'noop']


class UpsertResult(typing.NamedTuple):
    """Identity and disposition of an upserted ``Deployment``."""

    id: str
    outcome: UpsertOutcome
    #: The status the node has after the write.  A late in-flight
    #: report does not move a deployment back, so it can differ from
    #: the status the caller asked for.  ``None`` when not known.
    status: DeploymentStatus | None = None
    #: The note the node has after the write, kept with its status.
    note: str | None = None


# Identity is ``(project, external_run_id)``: a remote run id names one
# rollout, so every writer that learns about it -- the promote watcher,
# the gateway webhook, resync, the sweeper -- converges on one node.
# The environment is *not* part of the MERGE key; a run id belongs to a
# single rollout, and matching on it alone means an event arriving with
# a different environment moves the node rather than forking it.  Moving
# means exactly one ``TARGETS`` edge, so the stale one is deleted rather
# than left alongside the new one -- ``MERGE`` only ever adds.
#
# The whole upsert is one statement so concurrent writers cannot
# interleave a check with an act.  AGE has no unique constraint, so
# every upsert also takes a lock on the project: 2 MERGEs of one run
# then run one at a time and converge on one node.
#
# AGE has no ``ON CREATE SET`` / ``ON MATCH SET``, so the pre-write
# state is captured in ``WITH`` and the ``SET`` reads it from there:
# ``COALESCE`` for create-only properties, and the captured
# ``unchanged`` flag to keep a replay from bumping ``updated_at`` or
# appending to ``history``.
# ``WITH`` narrows scope, so every variable the clauses after it still
# need is carried through explicitly -- an unbound name in a later
# ``MERGE`` would create a node rather than fail.  ``DISTINCT`` because
# the ``OPTIONAL MATCH`` fans out one row per stale ``TARGETS`` edge,
# and every row after it would run the ``SET`` and ``history`` append
# in ``_UPSERT_TAIL`` again.
_UPSERT_MERGE: typing.Final[typing.LiteralString] = """
    MERGE (p)<-[:BELONGS_TO]-(d:Deployment
          {{external_run_id: {external_run_id}}})
    WITH DISTINCT {carried}
    OPTIONAL MATCH (d)-[stale:TARGETS]->(old:Environment)
    WHERE id(old) <> id(e)
    DELETE stale
    WITH DISTINCT {carried}
    MERGE (d)-[:TARGETS]->(e)
"""

_UPSERT_CREATE: typing.Final[typing.LiteralString] = """
    CREATE (p)<-[:BELONGS_TO]-(d:Deployment {{id: {id}}})
    CREATE (d)-[:TARGETS]->(e)
"""

# A deployment is one rollout, so it belongs to one release -- but
# ``HAS_DEPLOYMENT`` only ever got ``MERGE``d, and two writers can
# resolve the same rollout to different ``Release`` nodes: a deploy of an
# untagged "Deploy <branch>" release, then the tagged release the
# gateway creates seconds later for the tag that rollout actually
# carries.  Both edges survived, every reader fanned out into two rows,
# and the tie broke on the release nanoid -- so which release an
# environment "runs" was arbitrary, and an environment served by a
# tagged release displayed no tag at all.
#
# Attaching is therefore a move, the way ``TARGETS`` already is, with
# one asymmetry: a tagged release outranks an untagged one whatever the
# arrival order, because the untagged node is a placeholder for the
# commit and the tagged one names the release.  So the incoming edge
# displaces the others, except when it is untagged and a tagged edge is
# already there -- then the incoming edge is the one that goes.
# ``{carried}`` is substituted the same way as in ``_UPSERT_MERGE``.
_ONE_RELEASE: typing.Final[typing.LiteralString] = """
    MERGE (r)-[:HAS_DEPLOYMENT]->(d)
    WITH DISTINCT {carried}
    OPTIONAL MATCH (o:Release)-[dup:HAS_DEPLOYMENT]->(d)
    WHERE id(o) <> id(r) AND (r.tag IS NOT NULL OR o.tag IS NULL)
    DELETE dup
    WITH DISTINCT {carried}
    OPTIONAL MATCH (t:Release)-[:HAS_DEPLOYMENT]->(d)
                   <-[mine:HAS_DEPLOYMENT]-(r)
    WHERE id(t) <> id(r) AND t.tag IS NOT NULL AND r.tag IS NULL
    DELETE mine
    WITH DISTINCT {carried}
"""

# Webhook deliveries can arrive out of order, so a late ``pending`` or
# ``in_progress`` must not move a deployment back.  ``next_status`` keeps
# the stored status for such a write: a finished deployment does not go
# back to in flight, and ``in_progress`` does not go back to
# ``pending``.  A finished deployment can still move to another
# finished status.  A write that does not apply also keeps the note.
_UPSERT_TAIL: typing.Final[typing.LiteralString] = """
    WITH d,
         d.created_at AS prior_created,
         COALESCE(d.status, '') AS prior_status,
         CASE
           WHEN COALESCE(d.status, '') IN ['success', 'failed', 'rolled_back']
                AND {status} IN {in_flight} THEN d.status
           WHEN COALESCE(d.status, '') = 'in_progress'
                AND {status} = 'pending' THEN d.status
           ELSE {status}
         END AS next_status
    WITH d, prior_created, prior_status, next_status,
         CASE WHEN next_status = {status}
              THEN {note} ELSE d.note END AS next_note
    WITH d, prior_created, prior_status, next_status, next_note,
         (prior_status = next_status
          AND COALESCE(d.note, '') = COALESCE(next_note, '')
          AND COALESCE(d.external_run_url, '')
              = COALESCE({external_run_url}, d.external_run_url, '')
          AND COALESCE(d.performed_by, '')
              = COALESCE({performed_by}, d.performed_by, '')
          AND COALESCE(d.credential, '')
              = COALESCE({credential}, d.credential, '')) AS unchanged
    SET d.id = COALESCE(d.id, {id}),
        d.created_at = COALESCE(d.created_at, {timestamp}),
        d.origin = COALESCE(d.origin, {source}),
        d.status = next_status,
        d.note = next_note,
        d.external_run_url =
            COALESCE({external_run_url}, d.external_run_url),
        d.performed_by = COALESCE({performed_by}, d.performed_by),
        d.credential = COALESCE({credential}, d.credential),
        d.release_tag = COALESCE({release_tag}, d.release_tag),
        d.release_committish =
            COALESCE({release_committish}, d.release_committish),
        d.updated_at = CASE WHEN unchanged
            THEN COALESCE(d.updated_at, {timestamp}) ELSE {timestamp} END,
        d.history = CASE WHEN prior_status = next_status
            THEN COALESCE(d.history, [])
            ELSE COALESCE(d.history, []) + [{{status: next_status,
                 timestamp: {timestamp}, source: {source}}}] END
    RETURN d.id AS id,
           prior_created AS prior_created,
           prior_status AS prior_status,
           next_status AS status,
           next_note AS note,
           unchanged AS unchanged
"""


@dataclasses.dataclass(frozen=True)
class Recorded:
    """A deployment write that moved a ``Deployment`` to a new status."""

    #: The id of the ``Deployment`` node.
    deployment_id: str
    org_slug: str
    project_id: str
    env_slug: str
    status: DeploymentStatus
    #: The time of the write: the caller's ``timestamp``, else now.
    timestamp: datetime.datetime
    performed_by: str | None


class Announcer(typing.Protocol):
    """Tells imbi-api's workflow triggers about deployment writes.

    :meth:`write` runs in the transaction of a write that a caller
    announces and that moved the deployment to a new status, so an
    outbox row it writes commits with the deployment or not at all. It
    returns whether it wrote one. :meth:`recorded` runs after the
    commit when it did; a failure there is logged, the write stays.
    """

    async def write(
        self,
        execute: graph.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
        event: Recorded,
    ) -> bool: ...

    async def recorded(self, event: Recorded) -> None: ...


_announcer: Announcer | None = None


def register_announcer(announcer: Announcer | None) -> None:
    """Set the announcer. ``None`` announces nothing."""
    global _announcer
    _announcer = announcer


_UPSERT_COLUMNS: typing.Final[list[str]] = [
    'id',
    'prior_created',
    'prior_status',
    'status',
    'note',
    'unchanged',
]


async def _upsert_locked(
    db: graph.Graph,
    announcer: Announcer | None,
    query: str,
    params: dict[str, typing.Any],
    event: Recorded,
) -> list[dict[str, typing.Any]]:
    """Run the upsert and the announcer's outbox write in one
    transaction, then call the announcer when it wrote a row.

    The transaction holds a lock on the run.  AGE has no unique
    constraint, so 2 writers that MERGE one run at the same time each
    create a node unless they run one at a time (SYN-9).  Also, 2 writes
    of one deployment cannot both see the old status and both announce
    it.  A write with no run id CREATEs a node, so it needs no lock; it
    takes the project lock only for the announcer's transaction.
    """
    run = params['external_run_id']
    if not run and announcer is None:
        return await db.execute(query, params, _UPSERT_COLUMNS)

    async def work(
        execute: graph.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> tuple[list[dict[str, typing.Any]], Recorded | None]:
        rows = await execute(query, params, _UPSERT_COLUMNS)
        if not rows or announcer is None:
            return rows, None
        prior = graph.parse_agtype(rows[0]['prior_status'])
        written_status = graph.parse_agtype(rows[0]['status'])
        if prior == event.status or written_status != event.status:
            return rows, None
        written = dataclasses.replace(
            event, deployment_id=str(graph.parse_agtype(rows[0]['id']))
        )
        if not await announcer.write(execute, conn, written):
            return rows, None
        return rows, written

    key = f'{event.project_id}:{run}' if run else event.project_id
    rows, written = await db.locked_with_connection(
        f'deployment-upsert:{key}', work
    )
    if announcer is not None and written is not None:
        try:
            await announcer.recorded(written)
        except Exception:
            LOGGER.exception(
                'Could not announce deployment %s', written.deployment_id
            )
    return rows


def _upsert_query(
    *, external_run_id: str | None, release_id: str | None, link: bool
) -> typing.LiteralString:
    """Assemble the upsert for the identity the caller can offer.

    With *link*, the same statement ``MERGE``s the
    ``Project -[:DEPLOYED_IN]-> Environment`` edge.  A ``success`` can
    target an environment that the project is not configured to deploy
    in, and the edge is how the environment shows on the project and in
    reports.  One statement means that the edge commits with the
    deployment or not at all.
    """
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
    MATCH (e:Environment {{slug: {env_slug}}})
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    """
    if release_id is not None:
        query += """
    MATCH (p)-[:HAS_RELEASE]->(r:Release {{id: {release_id}}})
    """
    if link:
        query += """
    MERGE (p)-[:DEPLOYED_IN]->(e)
    """
    if external_run_id:
        query += _UPSERT_MERGE.replace(
            '{carried}', 'd, e, r' if release_id is not None else 'd, e'
        )
    else:
        query += _UPSERT_CREATE
    if release_id is not None:
        query += _ONE_RELEASE.replace('{carried}', 'd, r')
    return query + _UPSERT_TAIL


async def upsert_deployment(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    env_slug: str,
    status: DeploymentStatus,
    release_id: str | None = None,
    note: str | None = None,
    external_run_id: str | None = None,
    external_run_url: str | None = None,
    performed_by: str | None = None,
    credential: str | None = None,
    release_tag: str | None = None,
    release_committish: str | None = None,
    timestamp: datetime.datetime | None = None,
    source: str = 'api',
    announce: bool = False,
) -> UpsertResult | None:
    """Create or advance the ``Deployment`` for this run.

    With an *external_run_id* the node is MERGEd on
    ``(project, external_run_id)`` so re-delivering the same webhook, or
    a watcher and a webhook both reporting the same rollout, converge on
    one node whose ``history`` records every transition.  Without one
    there is nothing to correlate on, so each call creates a node --
    matching the append-only semantics the array had for run-less
    callers.

    *release_id* attaches ``HAS_DEPLOYMENT``; ``None`` records the
    deployment against the project and environment alone, for a gateway
    event whose release cannot be resolved yet.  Such a caller passes
    the *release_tag* / *release_committish* it could not resolve, so
    :func:`attach_release` can finish the job when the Release turns
    up.

    A ``None`` *external_run_url*, *performed_by*, or *credential* means
    "unknown", not "clear": none of them can blank a value another
    writer already recorded.

    *credential* names the Integration credential the rollout actually
    ran on when it was not the actor's own -- e.g.
    ``'github-app installation 12345678'``. A userless principal acts
    with an Integration's App installation, and recording only which
    service account asked would leave the authority that carried the
    deploy out unrecorded.

    *source* names the writer.  It lands on every ``history`` entry and,
    for the writer that created the deployment, once on the node as
    ``origin`` -- which is how a later reader tells a promote's rollout
    from a direct deploy's.

    *announce* tells the registered :class:`Announcer` when the write
    moves the deployment to a new status. Only a live report of a
    rollout announces (a gateway event, a promote), not a backfill.

    Returns ``None`` when the project, environment, or named release
    does not exist, so the caller can tell a missing target from a
    write.
    """
    ts = (timestamp or datetime.datetime.now(datetime.UTC)).astimezone(
        datetime.UTC
    )
    query = _upsert_query(
        external_run_id=external_run_id,
        release_id=release_id,
        link=status == 'success',
    )
    params: dict[str, typing.Any] = {
        'project_id': project_id,
        'env_slug': env_slug,
        'org_slug': org_slug,
        'release_id': release_id,
        'external_run_id': external_run_id,
        'external_run_url': external_run_url,
        'performed_by': performed_by,
        'credential': credential,
        'release_tag': release_tag,
        'release_committish': release_committish,
        'status': status,
        'note': note,
        'source': source,
        'id': nanoid.generate(),
        'timestamp': ts.isoformat(),
        'in_flight': list(IN_FLIGHT_STATUSES),
    }
    rows = await _upsert_locked(
        db,
        _announcer if announce else None,
        query,
        params,
        Recorded(
            deployment_id='',
            org_slug=org_slug,
            project_id=project_id,
            env_slug=env_slug,
            status=status,
            timestamp=ts,
            performed_by=performed_by,
        ),
    )
    if not rows:
        return None
    node_id = str(graph.parse_agtype(rows[0]['id']))
    written = typing.cast(
        'DeploymentStatus', graph.parse_agtype(rows[0]['status'])
    )
    # Also on a noop: ``unchanged`` does not compare the environment, so
    # a replay can still move the deployment to another one.
    await refresh_deployment_state(db, project_id)
    kept_note = graph.parse_agtype(rows[0].get('note'))
    kept_note = None if kept_note is None else str(kept_note)
    if graph.parse_agtype(rows[0]['prior_created']) is None:
        return UpsertResult(node_id, 'created', written, kept_note)
    if graph.parse_agtype(rows[0]['unchanged']):
        return UpsertResult(node_id, 'noop', written, kept_note)
    return UpsertResult(node_id, 'updated', written, kept_note)


def node_to_event(
    props: abc.Mapping[str, typing.Any],
) -> models.DeploymentEvent | None:
    """Render a ``Deployment`` node as the event shape the API returns.

    The node holds the current state of one deployment; the event list
    the API has always returned holds one entry per deployment.  So the
    node maps to a single event carrying its latest status, timestamped
    with the last transition.  ``history`` stays on the node -- no
    response exposes it yet.
    """
    status = props.get('status')
    if status is None:
        return None
    try:
        return models.DeploymentEvent.model_validate(
            {
                'timestamp': props.get('updated_at')
                or props.get('created_at'),
                'status': status,
                'id': props.get('id'),
                'note': props.get('note'),
                'external_run_id': props.get('external_run_id'),
                'external_run_url': props.get('external_run_url'),
                'performed_by': props.get('performed_by'),
                'credential': props.get('credential'),
            }
        )
    except ValueError:
        LOGGER.warning(
            'Skipping malformed Deployment node %r', props.get('id')
        )
        return None


def node_events(raw: typing.Any) -> list[models.DeploymentEvent]:
    """Parse a collected list of ``Deployment`` property maps."""
    nodes = graph.parse_agtype(raw)
    if not isinstance(nodes, list):
        return []
    events: list[models.DeploymentEvent] = []
    for props in typing.cast('list[dict[str, typing.Any]]', nodes):
        event = node_to_event(props)
        if event is not None:
            events.append(event)
    return events


class ProjectDeployment(typing.NamedTuple):
    """One ``Deployment`` node with the nodes it hangs off."""

    project_id: str
    environment: dict[str, typing.Any]
    #: ``None`` until something attaches the deployment to a release --
    #: a gateway event whose release could not be resolved records the
    #: deployment anyway rather than dropping it.
    release: dict[str, typing.Any] | None
    event: models.DeploymentEvent
    #: When the rollout started (the node's ``created_at``).  Differs
    #: from ``event.timestamp``, which is the last status change: an old
    #: attempt closed late, e.g. by the stuck-deployment sweep, has a new
    #: timestamp but an old start.
    started_at: datetime.datetime | None = None
    #: The node's ``id``.
    id: str | None = None


_BY_PROJECT_QUERY: typing.Final[typing.LiteralString] = """
MATCH (p:Project)<-[:BELONGS_TO]-(d:Deployment)-[:TARGETS]->(e:Environment)
WHERE p.id IN {project_ids}
OPTIONAL MATCH (r:Release)-[:HAS_DEPLOYMENT]->(d)
RETURN p.id AS project_id,
       e{{.slug, .name, .sort_order}} AS env,
       CASE WHEN r IS NULL THEN null ELSE r{{.*}} END AS release,
       d AS deployment
ORDER BY COALESCE(d.updated_at, d.created_at) DESC
LIMIT {limit}
"""


#: Newest-first rows one call will read.  A deployment is a node per
#: rollout now, so a long-lived project's set only grows, and reading
#: the whole history would get slower forever.  This is a cap on the
#: whole result set, not per project or per environment, so it can hide
#: an environment whose newest deployment is older than *limit* others
#: in the same call -- use :func:`latest_deployments_by_project` for
#: "what is deployed right now" rather than raising this.
DEFAULT_READ_LIMIT = 500


_LATEST_BY_PROJECT_QUERY: typing.Final[typing.LiteralString] = """
MATCH (p:Project)<-[:BELONGS_TO]-(d:Deployment)-[:TARGETS]->(e:Environment)
WHERE p.id IN {project_ids}
WITH p, e, max(COALESCE(d.updated_at, d.created_at)) AS ts
MATCH (p)<-[:BELONGS_TO]-(d2:Deployment)-[:TARGETS]->(e)
WHERE COALESCE(d2.updated_at, d2.created_at) = ts
OPTIONAL MATCH (r:Release)-[:HAS_DEPLOYMENT]->(d2)
RETURN p.id AS project_id,
       e{{.slug, .name, .sort_order}} AS env,
       CASE WHEN r IS NULL THEN null ELSE r{{.*}} END AS release,
       d2 AS deployment
"""


#: The released-deployment read, with the status policy left open --
#: :func:`_released_query` fills both placeholders.
#:
#: Ranked by when an attempt *started* (``created_at``), the same key
#: :func:`_newest_per_environment` ranks by.  Ranking by the last status
#: change let an old attempt that failed late hide a newer one.
_RELEASED_BY_PROJECT_QUERY: typing.Final[typing.LiteralString] = """
MATCH (p:Project)<-[:BELONGS_TO]-(d:Deployment)-[:TARGETS]->(e:Environment)
WHERE p.id IN {project_ids}{filter}
MATCH (:Release)-[:HAS_DEPLOYMENT]->(d)
WITH p, e, max(COALESCE(d.created_at, d.updated_at)) AS ts
MATCH (p)<-[:BELONGS_TO]-(d2:Deployment)-[:TARGETS]->(e)
WHERE COALESCE(d2.created_at, d2.updated_at) = ts{filter2}
MATCH (r:Release)-[:HAS_DEPLOYMENT]->(d2)
RETURN p.id AS project_id,
       e{{.slug, .name, .sort_order}} AS env,
       r{{.*}} AS release,
       d2 AS deployment
"""


def run_id_rank(value: object) -> tuple[int, str]:
    """Sortable form of a provider run id, numeric where it can be.

    ``(digits, text)``: an all-digit id ranks by its value so 10 beats 9,
    and anything else ranks after every number by its text, which keeps
    the comparison total for providers that do not use integers.

    Public because it is a *shared* tie-break: every reader that picks
    "the newest successful attempt" has to break a timestamp tie the
    same way, or two readers disagree about which attempt is current and
    the reconciliation stage reports a difference that is not there.

    The guard is ``isdecimal`` rather than ``isdigit``: the latter also
    accepts superscripts and similar digit characters that ``int()``
    rejects, which would raise ``ValueError`` on a read path with no
    handler.  ``isdecimal`` matches exactly what ``int()`` accepts.
    """
    text = str(value or '')
    return (int(text), '') if text.isdecimal() else (-1, text)


#: Statuses that can still be *serving* an environment.  ``failed`` and
#: ``rolled_back`` are excluded because neither puts a release into an
#: environment: a failed rollout left whatever was already there
#: running, and ``rolled_back`` says outright that this release is no
#: longer serving.  Without the exclusion the newest write wins whatever
#: it says, so closing out a *superseded* deployment -- which by
#: construction happens after the deployment that superseded it -- drags
#: the environment back to the older release.
#:
#: ``pending``/``in_progress`` stay in: they are how a single-answer
#: surface shows a rollout under way.  Note that the release train no
#: longer reads its current release through this policy -- it asks for
#: ``success`` and carries the in-flight attempt separately, passing it
#: to ``_hydrate_release_train`` to poll and self-heal.
_SERVING_STATUSES: typing.Final[typing.LiteralString] = (
    "['pending', 'in_progress', 'success']"
)

#: Statuses of a rollout that has not finished.  Queries take it as the
#: ``{in_flight}`` parameter.
IN_FLIGHT_STATUSES: typing.Final[tuple[DeploymentStatus, ...]] = (
    'pending',
    'in_progress',
)

#: Which deployments may answer a released-deployment read.
#:
#: * ``any`` -- every attempt, failures included.  For "what last
#:   happened here", which is activity, not currency.
#: * ``serving`` -- anything that could still be serving
#:   (:data:`_SERVING_STATUSES`).  For a single-answer "current release"
#:   surface that has no separate place to show a failure.
#: * ``success`` -- provider-confirmed only.  For "what is actually
#:   running", beside a separate latest-attempt answer.
StatusPolicy = typing.Literal['any', 'serving', 'success']

_STATUS_FILTERS: typing.Final[dict[str, typing.LiteralString]] = {
    'any': '',
    'serving': f' AND {{alias}}.status IN {_SERVING_STATUSES}',
    'success': " AND {alias}.status = 'success'",
}


def _released_query(policy: StatusPolicy) -> typing.LiteralString:
    """Assemble the released-deployment read for one status policy.

    The status filter has to appear in both halves on purpose.  The
    first pass decides which timestamp is the environment's newest; the
    second re-matches the node holding it.  Filtering only the first
    would let ``max()`` land on a timestamp no surviving node carries,
    and the environment would drop out of the result entirely rather
    than fall back to its last success.
    """
    clause = _STATUS_FILTERS[policy]
    return _RELEASED_BY_PROJECT_QUERY.replace(
        '{filter}', clause.replace('{alias}', 'd')
    ).replace('{filter2}', clause.replace('{alias}', 'd2'))


async def latest_released_deployments_by_project(
    db: graph.Graph,
    project_ids: abc.Sequence[str],
    *,
    policy: StatusPolicy = 'serving',
) -> list[ProjectDeployment]:
    """Newest ``Deployment`` per environment with a release, by *policy*.

    For the callers that render "what release is in this environment"
    and skip any row whose release is ``None``.  Taking the newest
    deployment and then discarding it for having no release would show
    the environment as empty while an older, perfectly good release sat
    one row further down: an orphan is a deployment whose tag could not
    be resolved to a ``Release``, not evidence that nothing is
    deployed.

    ``failed`` and ``rolled_back`` deployments are not candidates --
    see :data:`_SERVING_STATUSES`.  Recency alone is the
    wrong test for "what is deployed": the close-out of a *superseded*
    deployment is always written after the deployment that superseded
    it, so ranking by timestamp with no regard to status hands the
    environment back to the older release.  That is not hypothetical --
    it is how a production environment came to report a release that
    had been replaced eleven days earlier, closed out by the sweeper
    twenty-three seconds after its successor went green.

    That matters because an orphan does not heal.  ``attach_release``
    runs only from the deployment sweeper, and only over
    :func:`stuck_deployments`, which selects aged ``pending`` and
    ``in_progress`` runs -- so a deployment that arrives already
    terminal with an unresolvable release keeps its environment blank
    for good.

    :func:`latest_deployments_by_project` stays the reader for callers
    that want the newest deployment whatever its release, such as
    scoring a project's deployment status.

    *policy* defaults to ``serving`` -- everything that could still be
    serving, in-flight included -- which is right for a single-answer
    surface with nowhere to show a rollout separately.  A caller acting
    on "what is deployed here", such as choosing the release a promote
    starts from, passes ``success`` instead: offering to promote out of
    an environment whose deploy is still queued promotes something that
    is not there.
    """
    if not project_ids:
        return []
    rows = await db.execute(
        _released_query(policy),
        {'project_ids': list(project_ids)},
        ['project_id', 'env', 'release', 'deployment'],
    )
    return _to_project_deployments(_newest_per_environment(rows))


class EnvironmentReleaseState(typing.NamedTuple):
    """What an environment serves, and what last happened to it."""

    project_id: str
    environment: dict[str, typing.Any]
    #: Newest attempt whose stored status is ``success`` -- what the
    #: provider is serving, absent when nothing has ever succeeded.
    current: ProjectDeployment | None
    #: Newest attempt whatever its status: an in-flight or failed
    #: rollout that has not displaced *current*.  Equal to *current*
    #: when the newest attempt is the one serving traffic; every state
    #: has one, because a success is an attempt too.
    latest: ProjectDeployment


#: The newest in-flight ``Deployment`` per environment that has no
#: ``Release``.  ``release`` is not a node: it is the tag and committish
#: the writer could not resolve, read off the deployment itself.  It has
#: no ``id``, so no caller can mistake it for a release to poll or serve.
_IN_FLIGHT_UNRELEASED_QUERY: typing.Final[typing.LiteralString] = """
MATCH (p:Project)<-[:BELONGS_TO]-(d:Deployment)-[:TARGETS]->(e:Environment)
WHERE p.id IN {project_ids}
      AND d.status IN {in_flight}
      AND NOT EXISTS((:Release)-[:HAS_DEPLOYMENT]->(d))
WITH p, e, max(COALESCE(d.created_at, d.updated_at)) AS ts
MATCH (p)<-[:BELONGS_TO]-(d2:Deployment)-[:TARGETS]->(e)
WHERE COALESCE(d2.created_at, d2.updated_at) = ts
      AND d2.status IN {in_flight}
      AND NOT EXISTS((:Release)-[:HAS_DEPLOYMENT]->(d2))
RETURN p.id AS project_id,
       e{{.slug, .name, .sort_order}} AS env,
       {{tag: d2.release_tag, committish: d2.release_committish}}
           AS release,
       d2 AS deployment
"""


async def current_and_latest_by_project(
    db: graph.Graph,
    project_ids: abc.Sequence[str],
) -> list[EnvironmentReleaseState]:
    """Return both attempts a "current release" surface renders.

    One reader for the projects list and the project-detail release
    train, which derived "current" separately and had already drifted
    apart.  Both questions are asked of ``Deployment`` nodes, one per
    rollout carrying that rollout's latest status, so *current* is a
    status filter on :func:`latest_released_deployments_by_project`
    rather than a different traversal.

    Filtering the *nodes* is the whole point.  Filtering deployment
    *events* to ``success`` first would resurrect an attempt whose
    later status was ``failed`` or ``rolled_back``: the success it
    reported is still in the node's ``history``.

    Ordering is by the provider timestamps the node records, never by
    when Imbi ingested them, with the provider run id breaking a tie
    (see :func:`_newest_per_environment`).

    *latest* can also be an in-flight rollout with no ``Release`` -- one
    whose tag did not resolve.  It still runs and still has to gate a
    new deploy, so it is the latest attempt when it started after the
    released one.  It is never *current*.  Its ``release`` holds only
    the ``tag`` and ``committish`` the node records, with no ``id``
    (see :data:`_IN_FLIGHT_UNRELEASED_QUERY`).
    """
    if not project_ids:
        return []
    params = _reader_params(project_ids)
    return _combine_states(
        *await asyncio.gather(
            *(
                db.execute(query, params, _READER_COLUMNS)
                for query in _READER_QUERIES
            )
        )
    )


_READER_COLUMNS: typing.Final = ['project_id', 'env', 'release', 'deployment']
#: The three reads of :func:`current_and_latest_by_project`, in the
#: order :func:`_combine_states` takes their rows.
_READER_QUERIES: typing.Final = (
    _released_query('any'),
    _released_query('success'),
    _IN_FLIGHT_UNRELEASED_QUERY,
)


def _reader_params(project_ids: abc.Sequence[str]) -> dict[str, typing.Any]:
    return {
        'project_ids': list(project_ids),
        'in_flight': list(IN_FLIGHT_STATUSES),
    }


def _combine_states(
    *rows: list[dict[str, typing.Any]],
) -> list[EnvironmentReleaseState]:
    """Combine the rows of :data:`_READER_QUERIES`, in that order, into
    one state per environment."""
    latest, current, orphans = (_by_environment(r) for r in rows)
    out: list[EnvironmentReleaseState] = []
    for key in latest.keys() | orphans.keys():
        serving = current.get(key)
        entry = latest.get(key)
        # Only an attempt that started after the serving one can be
        # news.  An older attempt that changed status late (a stuck
        # rollout closed as failed long after a newer release went out)
        # says nothing about the environment now.
        if (
            entry is not None
            and serving is not None
            and started_at(entry) < started_at(serving)
        ):
            entry = serving
        # An orphan wins only when it started later; ``max`` keeps the
        # first of a tie, so the released attempt wins a tie.
        entry = max(
            (e for e in (entry, orphans.get(key)) if e is not None),
            key=started_at,
        )
        out.append(
            EnvironmentReleaseState(
                entry.project_id,
                entry.environment,
                serving,
                entry,
            )
        )
    return out


_SET_STATE_QUERY: typing.Final[typing.LiteralString] = """
MATCH (p:Project) WHERE p.id = {project_id}
SET p.deployment_state = {state}
RETURN p.id AS id
"""

_CLEAR_STATE_QUERY: typing.Final[typing.LiteralString] = """
MATCH (p:Project) WHERE p.id = {project_id}
REMOVE p.deployment_state
RETURN p.id AS id
"""


async def sync_deployment_state(
    db: graph.Graph, project_id: str, *, dry_run: bool = False
) -> bool:
    """Store the answer of :func:`current_and_latest_by_project` for
    *project_id* on the project, and return whether it changed.

    ``Project.deployment_state`` is JSON text:
    ``{env_slug: {"current": id | null, "latest": id}}``, the ids of the
    two attempts the reader picks for each environment.  A reader can
    then fetch those nodes by id rather than scan every ``Deployment``
    of the project (issue #998).  The keys only group the ids: a reader
    takes each environment from the node's ``TARGETS`` edge, because an
    environment delete or slug change does not rewrite the keys.

    The read, the comparison with the stored state, and the write occur
    in one transaction under a lock on the project, so calls for one
    project occur one at a time and the last one reads every write
    committed before it.  Nothing is written when the state is
    unchanged, or with *dry_run*.
    """

    async def work(execute: graph.CypherExecute) -> bool:
        rows = await execute(
            _STATE_QUERY,
            {'project_ids': [project_id]},
            ['project_id', 'state'],
        )
        params = _reader_params([project_id])
        state = _state_of(
            project_id,
            _combine_states(
                *[
                    await execute(query, params, _READER_COLUMNS)
                    for query in _READER_QUERIES
                ]
            ),
        )
        if rows and _decode(rows[0]['state']) == state:
            return False
        if not dry_run:
            await execute(
                _SET_STATE_QUERY,
                {'project_id': project_id, 'state': json.dumps(state)},
                ['id'],
            )
        return True

    return await db.locked(f'deployment-state:{project_id}', work)


def _state_of(
    project_id: str, entries: abc.Iterable[EnvironmentReleaseState]
) -> dict[str, dict[str, str | None]]:
    """The ``Project.deployment_state`` that *entries* make."""
    state: dict[str, dict[str, str | None]] = {}
    for entry in entries:
        slug = str(entry.environment.get('slug') or '')
        # A null id cannot identify the attempt, so refuse to store it
        # rather than store a state that a reader cannot use.
        if entry.latest.id is None or (
            entry.current is not None and entry.current.id is None
        ):
            raise ValueError(
                f'A deployment of project {project_id} in environment '
                f'{slug!r} has no id'
            )
        state[slug] = _state_ids(entry)
    return state


async def stale_deployment_state_projects(
    db: graph.Graph, project_ids: abc.Sequence[str]
) -> list[str]:
    """The ids in *project_ids* whose stored deployment state differs
    from :func:`current_and_latest_by_project`.

    One batched read for all the projects, with no lock, so that a
    scheduled backfill calls :func:`sync_deployment_state` only for the
    projects that need it (issue #1286).  That call reads again under
    the lock, so a project that a write repairs in between is skipped.
    A project with a deployment that has no id counts as stale, so the
    backfill reports the error.
    """
    if not project_ids:
        return []
    by_project: dict[str, list[EnvironmentReleaseState]] = {}
    for entry in await current_and_latest_by_project(db, project_ids):
        by_project.setdefault(entry.project_id, []).append(entry)
    stored = {
        graph.parse_agtype(row['project_id']): _decode(row['state'])
        for row in await db.execute(
            _STATE_QUERY,
            {'project_ids': list(project_ids)},
            ['project_id', 'state'],
        )
    }
    stale: list[str] = []
    for project_id in project_ids:
        if project_id not in stored:
            continue  # The project no longer exists.
        try:
            state = _state_of(project_id, by_project.get(project_id, []))
        except ValueError:
            stale.append(project_id)
            continue
        if stored[project_id] != state:
            stale.append(project_id)
    return stale


async def refresh_deployment_state(db: graph.Graph, project_id: str) -> None:
    """:func:`sync_deployment_state` for the writers.

    Call it after each write that can change the reader's answer.  A
    failure is logged, not raised: the write that called this has
    already committed, and a stale state must not turn that write into
    an error.  The stored state is then removed, so that
    :func:`current_and_latest_from_state` reads the project through
    :func:`current_and_latest_by_project` until a refresh succeeds,
    instead of from ids that the write superseded.
    """
    try:
        await sync_deployment_state(db, project_id)
    except Exception:
        LOGGER.exception(
            'Could not refresh the deployment state of project %s', project_id
        )
        # Under the lock of sync_deployment_state, so that a sync which
        # read the state before this write cannot store it again after
        # the removal.
        try:
            await db.locked(
                f'deployment-state:{project_id}',
                lambda execute: execute(
                    _CLEAR_STATE_QUERY, {'project_id': project_id}, ['id']
                ),
            )
        except Exception:
            LOGGER.exception(
                'Could not remove the stale deployment state of project %s',
                project_id,
            )


_STATE_QUERY: typing.Final[typing.LiteralString] = """
MATCH (p:Project) WHERE p.id IN {project_ids}
RETURN p.id AS project_id, p.deployment_state AS state
"""

#: ``WHERE d.id IN`` and not ``{id: ...}``: only the ``WHERE`` form uses
#: the index on ``Deployment.id``.  A deployment with no ``Release`` is
#: an in-flight orphan; its release holds what the node recorded, as in
#: :data:`_IN_FLIGHT_UNRELEASED_QUERY`.
_BY_ID_QUERY: typing.Final[typing.LiteralString] = """
MATCH (d:Deployment) WHERE d.id IN {ids}
MATCH (p:Project)<-[:BELONGS_TO]-(d)-[:TARGETS]->(e:Environment)
OPTIONAL MATCH (r:Release)-[:HAS_DEPLOYMENT]->(d)
RETURN p.id AS project_id,
       e{{.slug, .name, .sort_order}} AS env,
       CASE WHEN r IS NULL
            THEN {{tag: d.release_tag, committish: d.release_committish}}
            ELSE r{{.*}} END AS release,
       d AS deployment
"""


async def current_and_latest_from_state(
    db: graph.Graph,
    project_ids: abc.Sequence[str],
) -> list[EnvironmentReleaseState]:
    """:func:`current_and_latest_by_project`, from the stored state.

    Reads the ids that :func:`sync_deployment_state` stored on each
    project, then those nodes by id, instead of every ``Deployment`` of
    the projects (issue #998).  Each environment comes from the node's
    ``TARGETS`` edge, not from the stored key, so a deleted or renamed
    environment cannot show.  A project with no stored state -- no
    deployments, or not yet backfilled -- is answered by
    :func:`current_and_latest_by_project`.
    """
    if not project_ids:
        return []
    stored: dict[str, dict[str, dict[str, str | None]]] = {}
    for row in await db.execute(
        _STATE_QUERY,
        {'project_ids': list(project_ids)},
        ['project_id', 'state'],
    ):
        project_id = graph.parse_agtype(row['project_id'])
        state = _decode(row['state'])
        if isinstance(project_id, str) and state:
            stored[project_id] = state
    ids = list(
        {
            node_id
            for state in stored.values()
            for pair in state.values()
            for node_id in pair.values()
            if node_id
        }
    )
    missing = [pid for pid in project_ids if pid not in stored]
    rows: list[dict[str, typing.Any]]
    fallback: list[EnvironmentReleaseState]
    rows, fallback = await asyncio.gather(
        db.execute(_BY_ID_QUERY, {'ids': ids}, _READER_COLUMNS)
        if ids
        else asyncio.sleep(0, []),
        current_and_latest_by_project(db, missing),
    )
    # A node with two ``HAS_DEPLOYMENT`` edges comes back as two rows;
    # keep the highest release id, as :func:`_newest_per_environment`
    # does for the reader.  Keyed by the node's own project too, so a
    # stored id cannot show another project's deployment.
    nodes: dict[tuple[str, str | None], ProjectDeployment] = {}
    for node in _to_project_deployments(rows):
        kept = nodes.get((node.project_id, node.id))
        if kept is None or _release_id(node) > _release_id(kept):
            nodes[(node.project_id, node.id)] = node
    out: list[EnvironmentReleaseState] = []
    for project_id, state in stored.items():
        for pair in state.values():
            latest = nodes.get((project_id, pair.get('latest')))
            if latest is not None:
                out.append(
                    EnvironmentReleaseState(
                        project_id,
                        latest.environment,
                        nodes.get((project_id, pair.get('current'))),
                        latest,
                    )
                )
    return out + fallback


def _release_id(node: ProjectDeployment) -> str:
    return str((node.release or {}).get('id') or '')


def _state_ids(entry: EnvironmentReleaseState) -> dict[str, str | None]:
    """The ids of the current and latest attempt of one environment,
    as :func:`sync_deployment_state` stores them."""
    return {
        'current': entry.current.id if entry.current else None,
        'latest': entry.latest.id,
    }


def started_at(deployment: ProjectDeployment) -> datetime.datetime:
    """When *deployment* started, or its last change if that is unknown."""
    return as_utc(deployment.started_at or deployment.event.timestamp)


def _by_environment(
    rows: abc.Iterable[dict[str, typing.Any]],
) -> dict[tuple[str, str], ProjectDeployment]:
    """Key one deployment per ``(project_id, environment slug)``."""
    return {
        (entry.project_id, str(entry.environment.get('slug') or '')): entry
        for entry in _to_project_deployments(_newest_per_environment(rows))
    }


async def latest_deployments_by_project(
    db: graph.Graph,
    project_ids: abc.Sequence[str],
) -> list[ProjectDeployment]:
    """Return the newest ``Deployment`` node per project and environment.

    What every "what is deployed right now" caller wants, and the reason
    it cannot use :func:`deployments_by_project`: that function's
    ``limit`` is a cap on the *whole* result set, so the newest rows
    across the requested projects crowd out quieter environments.  The
    projects list asks about every project at once, and testing deploys
    far more often than staging or production, so staging and production
    fell outside the window and read as "not deployed" even though their
    nodes were right there.

    The aggregate is per ``(project, environment)`` instead, so the row
    count is bounded by the environments a project deploys in rather
    than by recency, and no caller has to guess a limit.  Exactly one
    row comes back per pair: the query returns every node holding an
    environment's newest timestamp, and :func:`_newest_per_environment`
    picks one of a tie.

    ``ORDER BY`` inside ``WITH`` does not survive AGE's aggregation, so
    the newest timestamp is taken with ``max()`` and matched back
    rather than read off a sorted ``collect()``.
    """
    if not project_ids:
        return []
    rows = await db.execute(
        _LATEST_BY_PROJECT_QUERY,
        {'project_ids': list(project_ids)},
        ['project_id', 'env', 'release', 'deployment'],
    )
    return _to_project_deployments(_newest_per_environment(rows))


def _newest_per_environment(
    rows: abc.Iterable[dict[str, typing.Any]],
) -> list[dict[str, typing.Any]]:
    """Keep one row per ``(project, environment)``.

    Two rollouts can share an environment's newest timestamp -- one run
    reported twice with no run id to correlate on, or a batch of nodes
    written with a single ``created_at``.  AGE returns tied rows in an
    arbitrary order and every caller keeps the first row it sees for a
    pair, so an unresolved tie lets the current release and status
    differ between two identical requests.

    Newest ``created_at`` wins, then the highest provider run id, then
    the highest deployment ``id``, then the highest release ``id`` --
    the last because one node carrying two ``HAS_DEPLOYMENT`` edges fans
    out into rows the first keys cannot separate.  The run id comes
    first of the tie breakers because it is the only one the provider
    assigned; the ids after it are nanoids, so those keys are stable
    rather than meaningful: which of two simultaneous rollouts is
    "current" has no answer, only a need for the same answer every time.

    An all-digit run id (GitHub's deployment ids are decimal) sorts
    numerically, so 10 outranks 9.  Sorting it as text would have made
    the one meaningful tie breaker no better than the nanoids after it.
    """
    best: dict[
        tuple[str, str],
        tuple[tuple[str, tuple[int, str], str, str], dict[str, typing.Any]],
    ] = {}
    for row in rows:
        project_id = graph.parse_agtype(row.get('project_id'))
        env = graph.parse_agtype(row.get('env'))
        props = graph.parse_agtype(row.get('deployment'))
        if (
            not isinstance(project_id, str)
            or not isinstance(env, dict)
            or not isinstance(props, dict)
        ):
            continue
        release = graph.parse_agtype(row.get('release'))
        key = (project_id, str(env.get('slug') or ''))
        rank = (
            str(props.get('created_at') or ''),
            run_id_rank(props.get('external_run_id')),
            str(props.get('id') or ''),
            str(release.get('id') or '') if isinstance(release, dict) else '',
        )
        current = best.get(key)
        if current is None or rank > current[0]:
            best[key] = (rank, row)
    return [row for _, row in best.values()]


async def deployments_by_project(
    db: graph.Graph,
    project_ids: abc.Sequence[str],
    *,
    limit: int = DEFAULT_READ_LIMIT,
) -> list[ProjectDeployment]:
    """Return the newest ``Deployment`` nodes for *project_ids*.

    Newest first, capped at *limit* rows across the whole set.

    For the newest deployment *per environment* use
    :func:`latest_deployments_by_project`: the cap here is set-wide, so
    a busy environment's rows can push a quieter one out of the window
    entirely.  This function is for callers that want a slice of
    history -- picking out one release's deployments, say -- rather than
    current state.
    """
    if not project_ids:
        return []
    rows = await db.execute(
        _BY_PROJECT_QUERY,
        {'project_ids': list(project_ids), 'limit': limit},
        ['project_id', 'env', 'release', 'deployment'],
    )
    return _to_project_deployments(rows)


def _to_project_deployments(
    rows: abc.Iterable[dict[str, typing.Any]],
) -> list[ProjectDeployment]:
    """Decode ``(project_id, env, release, deployment)`` rows."""
    out: list[ProjectDeployment] = []
    for row in rows:
        project_id = graph.parse_agtype(row.get('project_id'))
        env = graph.parse_agtype(row.get('env'))
        props = graph.parse_agtype(row.get('deployment'))
        if (
            not isinstance(project_id, str)
            or not isinstance(env, dict)
            or not isinstance(props, dict)
        ):
            continue
        event = node_to_event(typing.cast('dict[str, typing.Any]', props))
        if event is None:
            continue
        release = graph.parse_agtype(row.get('release'))
        created = props.get('created_at')
        try:
            started = (
                datetime.datetime.fromisoformat(created)
                if isinstance(created, str)
                else None
            )
        except ValueError:
            started = None
        out.append(
            ProjectDeployment(
                project_id,
                typing.cast('dict[str, typing.Any]', env),
                typing.cast('dict[str, typing.Any] | None', release),
                event,
                started,
                str(props['id']) if props.get('id') else None,
            )
        )
    return out


def as_utc(value: datetime.datetime) -> datetime.datetime:
    """Return *value* as an aware UTC datetime.

    A ``Deployment`` node stores an aware UTC timestamp, but a value
    written without an offset parses naive, and comparing the two
    raises ``TypeError``.  Naive values are read as UTC, which is what
    every writer meant by them.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.UTC)
    return value.astimezone(datetime.UTC)


def merge_events(
    *sources: abc.Iterable[models.DeploymentEvent],
) -> list[models.DeploymentEvent]:
    """Union event lists into one chronological history.

    The read paths all rank by ``timestamp``, so sorting is enough to
    interleave the sources.  One rollout can appear in more than one:
    the stored node and the event a write just made of it.  Entries
    sharing an ``external_run_id`` collapse to the newest, which is the
    one that knows how the rollout ended.
    """
    merged = [event for source in sources for event in source]
    merged.sort(key=lambda event: as_utc(event.timestamp))
    newest_by_run: dict[str, models.DeploymentEvent] = {}
    for event in merged:
        if event.external_run_id:
            newest_by_run[event.external_run_id] = event
    return [
        event
        for event in merged
        if not event.external_run_id
        or newest_by_run[event.external_run_id] is event
    ]


_CLOSE_IN_FLIGHT_QUERY: typing.Final[typing.LiteralString] = """
MATCH (:Project {{id: {project_id}}})
      -[:HAS_RELEASE]->(:Release {{id: {release_id}}})
      -[:HAS_DEPLOYMENT]->(d:Deployment)
      -[:TARGETS]->(:Environment {{slug: {env_slug}}})
WHERE d.status IN {in_flight}
      AND ({created_after} = '' OR d.created_at >= {created_after})
      AND ({created_before} = '' OR d.created_at < {created_before})
SET d.status = {status},
    d.note = {note},
    d.updated_at = {timestamp},
    d.history = COALESCE(d.history, []) + [{{status: {status},
         timestamp: {timestamp}, source: {source}}}]
RETURN d.id AS id
"""


def _stored_iso(value: str) -> str:
    """*value* in the UTC ISO-8601 form ``created_at`` is stored in."""
    if not value:
        return ''
    return as_utc(datetime.datetime.fromisoformat(value)).isoformat()


async def close_in_flight(
    db: graph.Graph,
    *,
    project_id: str,
    release_id: str,
    env_slug: str,
    status: DeploymentStatus,
    note: str | None = None,
    source: str = 'api',
    timestamp: datetime.datetime | None = None,
    created_after: str = '',
    created_before: str = '',
) -> list[str]:
    """Drive every unfinished deployment of a release terminal.

    For the writer that knows the outcome but not which run produced
    it -- a promote whose watch was abandoned, a rollout that timed
    out.  Returns the ids it closed.

    *created_after* and *created_before* (ISO-8601 UTC, empty for no
    bound) limit the close to deployments created in that window, so
    an abandoned promote does not close a newer promote's deployment
    (#1401).
    """
    ts = (timestamp or datetime.datetime.now(datetime.UTC)).astimezone(
        datetime.UTC
    )
    rows = await db.execute(
        _CLOSE_IN_FLIGHT_QUERY,
        {
            'project_id': project_id,
            'release_id': release_id,
            'env_slug': env_slug,
            'in_flight': list(IN_FLIGHT_STATUSES),
            'status': status,
            'note': note,
            'source': source,
            'timestamp': ts.isoformat(),
            # The stored form: ``Z`` or another offset would compare
            # wrong as a string.
            'created_after': _stored_iso(created_after),
            'created_before': _stored_iso(created_before),
        },
        ['id'],
    )
    if rows:
        await refresh_deployment_state(db, project_id)
    return [str(graph.parse_agtype(row['id'])) for row in rows]


class StuckDeployment(typing.NamedTuple):
    """An unfinished deployment the sweeper can chase to an answer."""

    id: str
    project_id: str
    org_slug: str
    env_slug: str
    external_run_id: str
    status: DeploymentStatus
    #: Which writer created it (``promote``, ``gateway``, ``api``, …).
    origin: str | None
    created_at: datetime.datetime
    #: ``None`` for a deployment recorded before its Release resolved.
    release_id: str | None
    release_tag: str | None
    release_committish: str | None


_STUCK_QUERY: typing.Final[typing.LiteralString] = """
MATCH (p:Project {{id: {project_id}}})<-[:BELONGS_TO]-(d:Deployment)
      -[:TARGETS]->(e:Environment)-[:BELONGS_TO]->(o:Organization)
WHERE d.status IN {in_flight}
      AND d.external_run_id IS NOT NULL
      AND COALESCE(d.updated_at, d.created_at) < {cutoff}
OPTIONAL MATCH (r:Release)-[:HAS_DEPLOYMENT]->(d)
RETURN d AS deployment,
       e.slug AS env_slug,
       o.slug AS org_slug,
       CASE WHEN r IS NULL THEN null ELSE r.id END AS release_id
"""


async def stuck_deployments(
    db: graph.Graph,
    *,
    project_id: str,
    cutoff: datetime.datetime,
) -> list[StuckDeployment]:
    """Return the project's deployments still running past *cutoff*.

    Only deployments carrying an ``external_run_id`` come back: without
    one there is no run for the sweeper to ask about, so nothing it
    could learn.
    """
    rows = await db.execute(
        _STUCK_QUERY,
        {
            'project_id': project_id,
            'in_flight': list(IN_FLIGHT_STATUSES),
            'cutoff': cutoff.astimezone(datetime.UTC).isoformat(),
        },
        ['deployment', 'env_slug', 'org_slug', 'release_id'],
    )
    out: list[StuckDeployment] = []
    for row in rows:
        props = graph.parse_agtype(row.get('deployment'))
        env_slug = graph.parse_agtype(row.get('env_slug'))
        org_slug = graph.parse_agtype(row.get('org_slug'))
        if (
            not isinstance(props, dict)
            or not isinstance(env_slug, str)
            or not isinstance(org_slug, str)
        ):
            continue
        created = props.get('created_at')
        if not isinstance(created, str):
            continue
        release_id = graph.parse_agtype(row.get('release_id'))
        out.append(
            StuckDeployment(
                id=str(props.get('id')),
                project_id=project_id,
                org_slug=org_slug,
                env_slug=env_slug,
                external_run_id=str(props.get('external_run_id')),
                status=typing.cast('DeploymentStatus', props.get('status')),
                origin=props.get('origin'),
                created_at=datetime.datetime.fromisoformat(created),
                release_id=str(release_id) if release_id else None,
                release_tag=props.get('release_tag'),
                release_committish=props.get('release_committish'),
            )
        )
    return out


_ATTACH_QUERY: typing.Final[typing.LiteralString] = (
    """
MATCH (p:Project {{id: {project_id}}})<-[:BELONGS_TO]-(d:Deployment
      {{id: {deployment_id}}})
MATCH (p)-[:HAS_RELEASE]->(r:Release {{id: {release_id}}})
"""
    + _ONE_RELEASE.replace('{carried}', 'd, r')
    + """
WITH d, r WHERE EXISTS((r)-[:HAS_DEPLOYMENT]->(d))
RETURN d.id AS id
"""
)


async def attach_release(
    db: graph.Graph,
    *,
    project_id: str,
    deployment_id: str,
    release_id: str,
) -> bool:
    """Attach a deployment recorded before its release resolved.

    ``False`` when nothing was attached: no such deployment or
    release, or tagged precedence discarded this edge because a tagged
    release already holds the deployment.  ``_ONE_RELEASE`` carries
    ``d`` through either way, so the closing ``EXISTS`` is what tells
    the two apart -- without it a discarded edge still returns a row
    and the sweeper counts an attachment it did not make.

    That test has to be ``EXISTS``, not a closing ``MATCH
    (r)-[:HAS_DEPLOYMENT]->(d)``: a non-optional ``MATCH`` after the
    ``DELETE`` clauses does not see the edge ``MERGE``d earlier in the
    same statement, and the emptied pipeline takes the write with it --
    the attach silently stops happening at all.
    """
    rows = await db.execute(
        _ATTACH_QUERY,
        {
            'project_id': project_id,
            'deployment_id': deployment_id,
            'release_id': release_id,
        },
        ['id'],
    )
    if rows:
        await refresh_deployment_state(db, project_id)
    return bool(rows)


class DeploymentFields(typing.NamedTuple):
    """The blueprint properties of a ``Deployment`` node and the filter
    context of its blueprints."""

    status: str | None
    fields: dict[str, typing.Any]
    project_types: list[str]


# The blueprint properties are one JSON text property, ``fields``, so
# that they cannot overwrite a property that the writers own.
_FIELDS_QUERY: typing.Final[typing.LiteralString] = """
MATCH (p:Project {{id: {project_id}}})
      -[:OWNED_BY]->(:Team)
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
MATCH (p)<-[:BELONGS_TO]-(d:Deployment {{id: {deployment_id}}})
      -[:TARGETS]->(:Environment {{slug: {env_slug}}})
OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)
RETURN d.status AS status, d.fields AS fields, collect(pt.slug) AS types
"""

_SET_FIELDS_QUERY: typing.Final[typing.LiteralString] = """
MATCH (d:Deployment {{id: {deployment_id}}})
SET d.fields = {fields}
RETURN d.id AS id
"""


def _decode(raw: typing.Any) -> dict[str, typing.Any]:
    value = graph.parse_agtype(raw)
    return json.loads(value) if isinstance(value, str) else {}


async def get_fields(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    env_slug: str,
    deployment_id: str,
) -> DeploymentFields | None:
    """Return the blueprint properties of a ``Deployment`` node, or
    ``None`` when the organization, project, or environment does not
    contain it."""
    rows = await db.execute(
        _FIELDS_QUERY,
        {
            'org_slug': org_slug,
            'project_id': project_id,
            'env_slug': env_slug,
            'deployment_id': deployment_id,
        },
        ['status', 'fields', 'types'],
    )
    if not rows:
        return None
    return DeploymentFields(
        graph.parse_agtype(rows[0]['status']),
        _decode(rows[0]['fields']),
        [str(t) for t in graph.parse_agtype(rows[0]['types']) or []],
    )


async def update_fields(
    db: graph.Graph,
    deployment_id: str,
    update: abc.Callable[[dict[str, typing.Any]], dict[str, typing.Any]],
) -> dict[str, typing.Any]:
    """Replace the blueprint properties of a ``Deployment`` node with
    ``update(stored)`` and return the result.

    The read and the write occur in one transaction under a lock on the
    deployment, so concurrent updates occur one at a time and each one
    gets the result of the update before it. An exception from
    ``update`` rolls back and writes nothing.
    """

    async def work(execute: graph.CypherExecute) -> dict[str, typing.Any]:
        params = {'deployment_id': deployment_id}
        rows = await execute(
            'MATCH (d:Deployment {{id: {deployment_id}}}) '
            'RETURN d.fields AS fields',
            params,
            ['fields'],
        )
        fields = update(_decode(rows[0]['fields']) if rows else {})
        await execute(
            _SET_FIELDS_QUERY,
            {**params, 'fields': json.dumps(fields)},
            ['id'],
        )
        return fields

    return await db.locked(f'deployment-fields:{deployment_id}', work)

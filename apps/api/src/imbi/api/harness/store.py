"""Postgres repository for runner pools and dispatch (ADR 0022).

Dispatch is pull: a runner claims the oldest ``queued`` root task that
it may run, and the claim pins the whole chain (the root task and its
child tasks) to the runner until every task in it is closed.

The chain row keeps an ``attempt`` number. When a runner is lost, the
lease sweep bumps it, so the agent tokens of the old attempt stop
working at once, and puts the chain back in the queue only after the
fencers succeed and the grace period passes (see
:mod:`imbi.api.harness.sweeper`).
"""

import datetime
import secrets
import typing
import uuid

import psycopg
import psycopg.errors
import psycopg_pool
from psycopg import rows, sql
from psycopg.types import json as pg_json

from imbi.api.harness import egress, tokens
from imbi.api.tickets import log, order, reviews
from imbi.api.tickets import store as task_store
from imbi.common import pauses

type Pool = psycopg_pool.AsyncConnectionPool[
    psycopg.AsyncConnection[typing.Any]
]
type Row = dict[str, typing.Any]
type Conn = psycopg.AsyncConnection[typing.Any]
type _Query = typing.LiteralString | sql.Composed

SCHEMA = 'harness'

#: A runner that does not heartbeat for this long is lost.
LEASE_SECONDS = 60
#: The wait after the fencers succeed before a lost runner's chain goes
#: back in the queue. Longer than the runner's stop time (its lease
#: safety margin) plus the allowed clock skew.
GRACE_SECONDS = 120

RunnerState = typing.Literal['idle', 'busy', 'offline', 'fenced']
ChainState = typing.Literal['running', 'fencing', 'stuck', 'queued', 'done']
#: The chain states that hold the chain away from other runners. The
#: tickets store reads them too (a handoff waits for them), and this
#: module imports that store, so they are declared there.
PINNED: tuple[ChainState, ...] = task_store.PINNED_CHAIN_STATES

_SYSTEM = task_store.Actor('system', 'imbi', 'harness')

#: Serializes claims, so two claims cannot both take the last place of
#: an agent under ``max_concurrent_tasks``.
# ponytail: one lock for all claims; take a lock per agent if claim
# throughput ever matters.
_CLAIM_LOCK = 'harness.claim'

#: The oldest task that a runner may claim. ``%(agents)s`` are the
#: agents that the runner may run; ``%(limits)s`` maps an agent id to its
#: ``max_concurrent_tasks``. A root task needs no chain row; any task of
#: a chain that is back in the queue (``queued``) is claimable too.
#: The tasks of agent ``t.agent_id`` that hold a place under its
#: ``max_concurrent_tasks``: open, in a pinned chain or with an open
#: session.
_BUSY: typing.LiteralString = """
(SELECT count(*) FROM tickets.tickets AS b
  WHERE b.agent_id = t.agent_id
    AND b.status <> 'closed'
    AND (EXISTS (SELECT 1 FROM harness.chains AS bc
                  WHERE bc.root_ticket_id = COALESCE(b.chain_id, b.id)
                    AND bc.state = ANY(%(pinned)s))
         OR EXISTS (SELECT 1 FROM tickets.sessions AS s
                     WHERE s.ticket_id = b.id
                       AND s.closed_at IS NULL)))
"""

#: The tasks that a runner may claim. ``%(agents)s`` are the agents
#: that the runner may run; ``%(limits)s`` maps an agent id to its
#: ``max_concurrent_tasks``. A root task needs no chain row; any task of
#: a chain that is back in the queue (``queued``) is claimable too. A
#: root is a task that is its own chain, not a task of an origin kind,
#: so a reopened child, which starts a new chain, is a root (ADR 0028).
#: Nothing is claimable while ``%(pause)s`` is paused (ADR 0034).
_READY: typing.LiteralString = ''.join(
    (
        """
  FROM tickets.tickets AS t
  LEFT JOIN harness.chains AS c
    ON c.root_ticket_id = COALESCE(t.chain_id, t.id)
 WHERE t.status = 'queued'
   AND t.control = 'run'
   AND t.agent_id = ANY(%(agents)s)
   AND (cardinality(%(orgs)s::text[]) = 0
        OR t.organization_id = ANY(%(orgs)s))
   AND ((c.root_ticket_id IS NULL AND COALESCE(t.chain_id, t.id) = t.id)
        OR c.state = 'queued')
   AND NOT """,
        pauses.PAUSED,
        # New work waits while the review queue of its team is full
        # (PRD G7). A chain that started goes on.
        ' AND NOT (c.root_ticket_id IS NULL AND ',
        reviews.QUEUE_FULL,
        ')',
    )
)

#: The agent of task ``t`` has no free place.
_AT_LIMIT: typing.LiteralString = ''.join(
    (
        """
   EXISTS (
       SELECT 1 FROM jsonb_each_text(%(limits)s) AS l(agent_id, max)
        WHERE l.agent_id = t.agent_id
          AND """,
        _BUSY,
        """ >= l.max::int)
""",
    )
)

#: The ready tasks of each initiative: its next tasks that the runner can
#: take now, and how long it waits. An initiative whose tasks all need
#: another runner, or a free place of their agent, has no ``heads``, but
#: it still waits for its turn. Critical tasks (no ``turns``) are one
#: row for each organization. ``heads`` has more than one task, because a
#: task can be locked.
_LANES_QUERY: typing.LiteralString = ''.join(
    (
        'WITH reset AS (',
        order.RESET,
        ') SELECT q.*, i.level FROM (SELECT t.organization_id,'
        " t.priority <> 'urgent' AS turns,"
        " CASE WHEN t.priority <> 'urgent' THEN t.initiative_id END"
        ' AS initiative_id, min(t.created_at) AS since,'
        ' (array_agg(t.id ORDER BY ',
        order.IN_LANE,
        ') FILTER (WHERE t.agent_id = ANY(%(runnable)s) AND NOT',
        _AT_LIMIT,
        '))[1:10] AS heads',
        _READY,
        ' GROUP BY 1, 2, 3) AS q'
        ' LEFT JOIN tickets.initiatives AS i ON i.id = q.initiative_id'
        ' ORDER BY q.since, q.initiative_id',
    )
)

#: The first task of ``%(ids)s`` that can still start.
_CLAIM_QUERY: typing.LiteralString = (
    'SELECT t.*, '  # noqa: S608
    + task_store.READ_COLUMNS
    # The first claim of the chain in this period of its root task. A new
    # claim after a lost runner, or of a child, is not a start.
    + ', NOT EXISTS (SELECT 1 FROM harness.claims AS k'
    ' JOIN tickets.tickets AS r ON r.id = k.ticket_id'
    ' WHERE k.ticket_id = COALESCE(t.chain_id, t.id)'
    " AND k.claimed_at >= coalesce(r.period_started_at, '-infinity'))"
    ' AS starts'
    ' FROM tickets.tickets AS t WHERE t.id = ANY(%(ids)s)'
    " AND t.status = 'queued' AND t.control = 'run'"
    ' ORDER BY array_position(%(ids)s, t.id)'
    ' LIMIT 1 FOR UPDATE OF t SKIP LOCKED'
)

#: The claimable tasks of each agent, with the places that its tasks
#: hold (for ``max_concurrent_tasks``).
_QUEUED_QUERY: typing.LiteralString = ''.join(
    (
        # One runner takes a whole chain, so count chains, not tasks.
        'SELECT t.agent_id,',
        ' count(DISTINCT COALESCE(t.chain_id, t.id)) AS queued, ',
        _BUSY,
        ' AS busy',
        _READY,
        ' AND NOT',
        _AT_LIMIT,
        ' GROUP BY t.agent_id',
    )
)

#: The next child task of a pinned chain. Oldest first, not by priority:
#: the chain holds its runner until it ends, so this order delays no
#: other ticket, and it keeps the order in which the parent made them.
_CHAIN_CLAIM_QUERY: typing.LiteralString = (
    'SELECT t.*, '  # noqa: S608
    + task_store.READ_COLUMNS
    + """
  FROM tickets.tickets AS t
 WHERE t.chain_id = %(chain)s
   AND t.id <> %(chain)s
   AND t.status = 'queued'
   AND t.control = 'run'
   AND NOT EXISTS (SELECT 1 FROM harness.claims AS k
                    WHERE k.ticket_id = t.id AND k.attempt = %(attempt)s)
 ORDER BY t.created_at, t.id
 LIMIT 1
   FOR UPDATE OF t SKIP LOCKED
"""
)

#: The runners that are not offline, with the current labels of their
#: pool, their chain, and its root task.
_RUNNERS_QUERY: typing.LiteralString = """
SELECT r.id, r.pool, r.instance, p.labels, r.state, r.chain_id,
       r.image_version, r.registered_at, r.last_heartbeat,
       r.lease_expires_at, c.attempt, c.state AS chain_state,
       c.organization_id AS chain_organization_id, c.fence_error,
       c.egress AS chain_egress,
       t.short_id AS chain_short_id
  FROM harness.runners AS r
  JOIN harness.pools AS p ON p.name = r.pool
  LEFT JOIN harness.chains AS c ON c.root_ticket_id = r.chain_id
  LEFT JOIN tickets.tickets AS t ON t.id = r.chain_id
 WHERE r.state <> 'offline'
   AND (%(pools)s::text[] IS NULL OR r.pool = ANY(%(pools)s))
 ORDER BY r.pool, r.registered_at, r.id
"""


def pool_runs(pool: Row, required: list[str]) -> bool:
    """Whether a runner of ``pool`` may run an agent that requires the
    labels ``required``: the pool has every one, and an ``exclusive``
    pool takes only agents that require at least one."""
    if pool.get('exclusive') and not required:
        return False
    return set(required) <= set(pool['labels'])


def _claim_params(
    pool: Row, agents: dict[str, list[str]], limits: dict[str, int], pause: str
) -> Row:
    """The parameters of the claim and the queue count for ``pool``,
    built in one place so that the two cannot disagree."""
    return {
        'agents': [
            agent_id
            for agent_id, required in agents.items()
            if pool_runs(pool, required)
        ],
        'orgs': pool['organization_ids'],
        'limits': pg_json.Jsonb(limits),
        'pinned': list(PINNED),
        'pause': pause,
    }


class PoolExists(ValueError):
    """A pool with this name exists."""


class PoolInUse(ValueError):
    """The pool has runners that are not offline."""


class RunnerBusy(ValueError):
    """The runner holds a chain; it cannot claim another one."""


class MarketplaceExists(ValueError):
    """The organization has a marketplace with this slug."""


class EgressDestinationExists(ValueError):
    """A live egress destination has this slug."""


class EgressPortLimit(ValueError):
    """The change puts too many port/protocol pairs on a CIDR."""


#: Serializes egress destination writes, for the port pair limit.
_EGRESS_LOCK = 'harness.egress'


class HarnessStore:
    """Repository over the ``harness`` schema."""

    #: The pause row of the harness (ADR 0034); tests set their own.
    pause_service = 'harness'

    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    # --- Pools ---------------------------------------------------------

    async def pools(self) -> list[Row]:
        """Return every pool, by name."""
        return await self._fetch_all(
            'SELECT * FROM harness.pools ORDER BY name', ()
        )

    async def pool(self, name: str) -> Row | None:
        """Return the pool ``name``."""
        return await self._fetch_one(
            'SELECT * FROM harness.pools WHERE name = %s', (name,)
        )

    async def create_pool(
        self,
        name: str,
        *,
        description: str | None,
        labels: list[str],
        organization_ids: list[str],
        service_account: str,
        service_account_id: str,
        exclusive: bool = False,
    ) -> Row:
        """Insert a pool.

        Raises:
            PoolExists: A pool has this name.

        """
        try:
            row = await self._fetch_one(
                'INSERT INTO harness.pools (name, description, labels,'
                ' organization_ids, service_account, service_account_id,'
                ' exclusive) VALUES (%s, %s, %s, %s, %s, %s, %s)'
                ' RETURNING *',
                (
                    name,
                    description,
                    labels,
                    organization_ids,
                    service_account,
                    service_account_id,
                    exclusive,
                ),
            )
        except psycopg.errors.UniqueViolation as err:
            raise PoolExists(name) from err
        if row is None:  # pragma: no cover - RETURNING yields a row
            raise RuntimeError('pool insert returned no row')
        return row

    async def pool_names_of_service_account(self, slug: str) -> list[str]:
        """Return the pools whose pool credential is the service account
        ``slug``."""
        rows = await self._fetch_all(
            'SELECT name FROM harness.pools WHERE service_account = %s'
            ' ORDER BY name',
            (slug,),
        )
        return [str(row['name']) for row in rows]

    async def update_pool(self, name: str, changes: Row) -> Row | None:
        """Change columns of the pool ``name``; ``None`` when not found.

        A claim reads the labels and allowlist of the pool, so the change
        applies to runners that registered before it.
        """
        if not changes:
            return await self.pool(name)
        statement = sql.SQL(
            'UPDATE harness.pools SET {sets}, updated_at = NOW()'
            ' WHERE name = %s RETURNING *'
        ).format(
            sets=sql.SQL(', ').join(
                sql.SQL('{} = %s').format(sql.Identifier(column))
                for column in changes
            )
        )
        return await self._fetch_one(statement, (*changes.values(), name))

    async def delete_pool(self, name: str) -> bool:
        """Delete a pool and its offline runners.

        Raises:
            PoolInUse: The pool has a runner that is not offline.

        """
        async with self._pool.connection() as conn, conn.transaction():
            cursor = await conn.execute(
                'SELECT 1 FROM harness.runners'
                " WHERE pool = %s AND state <> 'offline' LIMIT 1",
                (name,),
            )
            if await cursor.fetchone() is not None:
                raise PoolInUse(name)
            cursor = await conn.execute(
                'DELETE FROM harness.pools WHERE name = %s', (name,)
            )
            return cursor.rowcount > 0

    async def runners(self, pools: list[str] | None = None) -> list[Row]:
        """Return the runners that are not offline, with their chain."""
        return await self._fetch_all(_RUNNERS_QUERY, {'pools': pools})

    async def queue_depth(
        self,
        pool: Row,
        agents: dict[str, list[str]],
        limits: dict[str, int],
    ) -> int:
        """The tasks that a new runner of ``pool`` could claim now.

        The same rules as :meth:`claim`, less the claim lock: the labels
        and organizations of the pool, and for each agent with a
        ``max_concurrent_tasks``, no more than its free places. ``0``
        while the harness is paused (ADR 0034), so KEDA starts no
        runners.
        """
        rows = await self._fetch_all(
            _QUEUED_QUERY,
            _claim_params(pool, agents, limits, self.pause_service),
        )
        return sum(
            min(row['queued'], limits[row['agent_id']] - row['busy'])
            if row['agent_id'] in limits
            else row['queued']
            for row in rows
        )

    async def runner_counts(self) -> list[Row]:
        """The runners of each pool by state, offline ones excluded."""
        return await self._fetch_all(
            'SELECT pool, state, count(*) AS runners FROM harness.runners'
            " WHERE state <> 'offline' GROUP BY pool, state",
            (),
        )

    async def chain_counts(self) -> list[Row]:
        """The chains by state, finished ones excluded."""
        return await self._fetch_all(
            'SELECT state, count(*) AS chains FROM harness.chains'
            " WHERE state <> 'done' GROUP BY state",
            (),
        )

    # --- Runners -------------------------------------------------------

    async def register(
        self, pool: Row, *, instance: str | None, image_version: str | None
    ) -> tuple[Row, str, str]:
        """Register a runner of ``pool``.

        A runner has the labels and the allowlist of its pool as they
        are at each claim. Return the runner, its runner credential, and
        its executor credential.
        """
        runner_token, runner_hash = tokens.new_secret(tokens.RUNNER_PREFIX)
        executor_token, executor_hash = tokens.new_secret(
            tokens.EXECUTOR_PREFIX
        )
        row = await self._fetch_one(
            'INSERT INTO harness.runners (id, pool, instance, image_version,'
            ' runner_token_hash, executor_token_hash, lease_expires_at)'
            ' VALUES (%s, %s, %s, %s, %s, %s,'
            ' NOW() + make_interval(secs => %s)) RETURNING *',
            (
                uuid.uuid4(),
                pool['name'],
                instance,
                image_version,
                runner_hash,
                executor_hash,
                LEASE_SECONDS,
            ),
        )
        if row is None:  # pragma: no cover - RETURNING yields a row
            raise RuntimeError('runner insert returned no row')
        return row, runner_token, executor_token

    async def runner_by_credential(
        self, runner_id: uuid.UUID, token: str
    ) -> Row | None:
        """Return the live runner that ``token`` is the credential of."""
        return await self._fetch_one(
            'SELECT * FROM harness.runners WHERE id = %s'
            " AND runner_token_hash = %s AND state IN ('idle', 'busy')",
            (runner_id, tokens.hash_secret(token)),
        )

    async def runner_by_executor_credential(self, token: str) -> Row | None:
        """Return the live runner that ``token`` is the executor
        credential of. For the secret materialization routes."""
        return await self._fetch_one(
            'SELECT * FROM harness.runners WHERE executor_token_hash = %s'
            " AND state IN ('idle', 'busy')",
            (tokens.hash_secret(token),),
        )

    async def heartbeat(self, runner_id: uuid.UUID) -> Row | None:
        """Renew the lease of a live runner; ``None`` when it is not."""
        return await self._fetch_one(
            'UPDATE harness.runners SET last_heartbeat = NOW(),'
            ' lease_expires_at = NOW() + make_interval(secs => %s)'
            " WHERE id = %s AND state IN ('idle', 'busy') RETURNING *",
            (LEASE_SECONDS, runner_id),
        )

    async def chain(self, chain_id: uuid.UUID) -> Row | None:
        """Return a chain with the ``runner_state`` of its runner."""
        return await self._fetch_one(
            'SELECT c.*, r.state AS runner_state, p.labels AS runner_labels'
            ' FROM harness.chains AS c'
            ' LEFT JOIN harness.runners AS r ON r.id = c.runner_id'
            ' LEFT JOIN harness.pools AS p ON p.name = r.pool'
            ' WHERE c.root_ticket_id = %s',
            (chain_id,),
        )

    async def claim(
        self,
        runner: Row,
        agents: dict[str, list[str]],
        limits: dict[str, int],
    ) -> tuple[Row, Row] | None:
        """Pin the chain of the next task that ``runner`` may run.

        ``agents`` maps each enabled agent to its required labels.
        ``limits`` maps an agent id to its ``max_concurrent_tasks``.
        The labels and the organization allowlist come from the pool of
        the runner as it is now, in this transaction, so a change to the
        pool applies to runners that registered before it. Return the
        task and the chain, or ``None`` when no task waits or the
        harness is paused (ADR 0034).

        Raises:
            RunnerBusy: The runner is not idle.

        """
        async with self._pool.connection() as conn, conn.transaction():
            pool = await self._lock_idle(conn, runner['id'])
            await conn.execute(
                'SELECT pg_advisory_xact_lock(hashtext(%s))', (_CLAIM_LOCK,)
            )
            found = await self._next_task(conn, pool, agents, limits)
            if found is None:
                return None
            task, counted = found
            chain_id = task['chain_id'] or task['id']
            chain = await _fetch_one(
                conn,
                'INSERT INTO harness.chains (root_ticket_id, organization_id,'
                ' runner_id) VALUES (%s, %s, %s)'
                ' ON CONFLICT (root_ticket_id) DO UPDATE SET'
                " runner_id = EXCLUDED.runner_id, state = 'running',"
                ' claimed_at = NOW(), fenced_at = NULL,'
                ' fencers_ok_at = NULL, fence_error = NULL,'
                " updated_at = NOW() WHERE chains.state = 'queued'"
                ' RETURNING *',
                (chain_id, task['organization_id'], runner['id']),
            )
            if chain is None:  # pragma: no cover - the claim lock holds
                return None
            await _record_claim(conn, task, chain, runner['id'])
            await conn.execute(
                "UPDATE harness.runners SET state = 'busy', chain_id = %s"
                ' WHERE id = %s',
                (chain_id, runner['id']),
            )
        # What :meth:`release_claim` gives back.
        chain['counted'] = counted
        return task, chain

    async def _next_task(
        self,
        conn: Conn,
        pool: Row,
        agents: dict[str, list[str]],
        limits: dict[str, int],
    ) -> tuple[Row, float | None] | None:
        """Lock the next task that a runner of ``pool`` may run, and count
        its start (ADR 0038). Return the task, and the weight that the
        start counts with (``None``: it does not count).

        The organization that started a task least recently goes first.
        In it, Critical tasks go first, then the initiatives take turns.
        The caller holds the claim lock.
        """
        params = _claim_params(pool, agents, limits, self.pause_service)
        lanes: dict[str, list[Row]] = {}
        for lane in await _fetch_all(
            conn,
            _LANES_QUERY,
            params | {'agents': list(agents), 'runnable': params['agents']},
        ):
            lanes.setdefault(lane['organization_id'], []).append(lane)
        organizations = [
            organization_id
            for organization_id, mine in lanes.items()
            if any(lane['heads'] for lane in mine)
        ]
        if not organizations:
            return None
        weights = await order.organization_weights(conn, organizations)
        turns = await order.load(conn, organizations, order.AGENTS)
        ids: list[uuid.UUID] = []
        ready: dict[str, dict[str, float]] = {}
        for organization_id, state in turns.items():
            heads: dict[str, list[uuid.UUID]] = {
                order.lane_key(lane['initiative_id']): lane['heads'] or []
                for lane in lanes[organization_id]
                if lane['turns']
            }
            ready[organization_id] = {
                order.lane_key(lane['initiative_id']): order.weight(
                    weights[organization_id], lane['level']
                )
                for lane in lanes[organization_id]
                if lane['turns']
            }
            state.ready(
                ready[organization_id],
                {key for key, own in heads.items() if not own},
            )
            for lane in lanes[organization_id]:
                if not lane['turns']:
                    ids += lane['heads'] or []
            for key in state.order():
                ids += heads[key]
        task = await _fetch_one(conn, _CLAIM_QUERY, {'ids': ids})
        if task is None:
            return None
        organization_id = task['organization_id']
        key = order.lane_key(task['initiative_id'])
        counted = None
        if task.pop('starts') and task['priority'] != 'urgent':
            counted = ready[organization_id].get(key)
        if counted is not None:
            turns[organization_id].start(key, counted)
            await order.record(conn, order.AGENTS, task)
        await order.save(
            conn,
            organization_id,
            order.AGENTS,
            turns[organization_id],
            started=True,
        )
        return task, counted

    async def claim_child(self, runner: Row) -> tuple[Row, Row] | None:
        """Claim the oldest queued child task of the runner's chain.

        Return the task and the chain, or ``None`` when no child waits
        or the runner holds no running chain.
        """
        async with self._pool.connection() as conn, conn.transaction():
            chain = await _fetch_one(
                conn,
                'SELECT * FROM harness.chains WHERE root_ticket_id = %s'
                " AND runner_id = %s AND state = 'running' FOR UPDATE",
                (runner['chain_id'], runner['id']),
            )
            if chain is None:
                return None
            task = await _fetch_one(
                conn,
                _CHAIN_CLAIM_QUERY,
                {
                    'chain': chain['root_ticket_id'],
                    'attempt': chain['attempt'],
                },
            )
            if task is None:
                return None
            await _record_claim(conn, task, chain, runner['id'])
        return task, chain

    async def release_claim(
        self, runner_id: uuid.UUID, task: Row, chain: Row, *, pinned: bool
    ) -> None:
        """Undo a claim that the runner did not receive.

        The task can be claimed again in this attempt. With ``pinned``
        (the claim pinned the chain), the chain is unpinned: ``queued``
        when a task of it is open, else ``done``, and the runner is
        ``idle`` again. When the runner is no longer ``busy``, it was
        fenced, and the chain stays with the fencers (HAR-2).
        """
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                'DELETE FROM harness.claims WHERE ticket_id = %s'
                ' AND attempt = %s',
                (task['id'], chain['attempt']),
            )
            if not pinned:
                return
            released = await _fetch_one(
                conn,
                "UPDATE harness.runners SET state = 'idle', chain_id = NULL"
                " WHERE id = %s AND state = 'busy' RETURNING id",
                (runner_id,),
            )
            # A new claim of the chain waits, or is visible to the check.
            await conn.execute(
                'SELECT pg_advisory_xact_lock(hashtext(%s))', (_CLAIM_LOCK,)
            )
            # Also for a fenced runner, but not when a later attempt of
            # the chain started: the work then got its start.
            if chain.get('counted') is not None and not await _fetch_one(
                conn,
                'SELECT 1 FROM harness.claims WHERE chain_id = %s'
                ' AND attempt > %s LIMIT 1',
                (chain['root_ticket_id'], chain['attempt']),
            ):
                await order.undo(conn, task, chain['counted'])
            if released is None:
                return
            state: ChainState = (
                'queued'
                if await _chain_open(conn, chain['root_ticket_id'])
                else 'done'
            )
            await conn.execute(
                'UPDATE harness.chains SET state = %s, runner_id = NULL,'
                ' updated_at = NOW() WHERE root_ticket_id = %s'
                " AND runner_id = %s AND attempt = %s AND state = 'running'",
                (state, chain['root_ticket_id'], runner_id, chain['attempt']),
            )

    async def pin_model(
        self,
        task_id: uuid.UUID,
        attempt: int,
        ai_model_id: str,
        ai_provider_id: str,
    ) -> None:
        """Record the AI model and provider that a claim resolved for a
        task. Usage prices and the model key use them.

        The write applies only while the claim of ``attempt`` is the
        claim of the current attempt of the chain. A claim whose lease
        expired cannot then replace the pin of a newer claim.
        """
        await self._execute(
            'UPDATE tickets.tickets t SET ai_model_id = %s,'
            ' ai_provider_id = %s WHERE t.id = %s AND EXISTS ('
            'SELECT 1 FROM harness.claims k JOIN harness.chains c'
            ' ON c.root_ticket_id = k.chain_id AND c.attempt = k.attempt'
            ' WHERE k.ticket_id = t.id AND k.attempt = %s)',
            (ai_model_id, ai_provider_id, task_id, attempt),
        )

    async def finish(self, runner_id: uuid.UUID) -> Row | None:
        """End the work of a runner; return its chain, if it had one.

        A chain with no open task is ``done``. When the process of an
        initiative handed each open task on to an agent (ADR 0039), the
        runner did its work, and the chain goes back to the queue. A chain
        with another open task goes to ``fencing``, as if the lease
        expired, so it goes back to the queue only after the fencers
        succeed.

        The runner row is read under a lock, not taken from the caller:
        a claim can pin a chain to the runner after authentication read
        it (HAR-1).
        """
        async with self._pool.connection() as conn, conn.transaction():
            live = await _fetch_one(
                conn,
                'SELECT chain_id FROM harness.runners WHERE id = %s'
                " AND state IN ('idle', 'busy') FOR UPDATE",
                (runner_id,),
            )
            if live is None:
                return None
            chain: Row | None = None
            state: RunnerState = 'offline'
            if live['chain_id'] is not None:
                chain = await _fetch_one(
                    conn,
                    'SELECT * FROM harness.chains WHERE root_ticket_id = %s'
                    " AND runner_id = %s AND state = 'running' FOR UPDATE",
                    (live['chain_id'], runner_id),
                )
            if chain is not None:
                if not await _chain_open(conn, chain['root_ticket_id']):
                    chain = await _fetch_one(
                        conn,
                        "UPDATE harness.chains SET state = 'done',"
                        ' updated_at = NOW() WHERE root_ticket_id = %s'
                        ' RETURNING *',
                        (chain['root_ticket_id'],),
                    )
                elif await _handed_on(conn, chain):
                    chain = await _fetch_one(
                        conn,
                        "UPDATE harness.chains SET state = 'queued',"
                        ' attempt = attempt + 1, runner_id = NULL,'
                        ' updated_at = NOW() WHERE root_ticket_id = %s'
                        ' RETURNING *',
                        (chain['root_ticket_id'],),
                    )
                else:
                    state = 'fenced'
                    chain = await _fetch_one(
                        conn,
                        "UPDATE harness.chains SET state = 'fencing',"
                        ' attempt = attempt + 1, fenced_at = NOW(),'
                        ' updated_at = NOW() WHERE root_ticket_id = %s'
                        ' RETURNING *',
                        (chain['root_ticket_id'],),
                    )
            await conn.execute(
                'UPDATE harness.runners SET state = %s, offline_at = NOW()'
                ' WHERE id = %s',
                (state, runner_id),
            )
        return chain

    async def runner_labels(self, chain_id: uuid.UUID) -> list[str] | None:
        """Return the pool labels of the runner of a running chain."""
        chain = await self.chain(chain_id)
        if chain is None or chain['state'] != 'running':
            return None
        labels: list[str] | None = chain['runner_labels']
        return labels

    # --- Rate limits ---------------------------------------------------

    async def count_tool_call(
        self,
        agent_id: str,
        tool_key: str,
        per: typing.Literal['minute', 'hour', 'day'],
        limit: int,
    ) -> tuple[bool, int, datetime.datetime]:
        """Count one call of a tool when the agent is under ``limit``.

        Return whether the call is allowed, the count in the window,
        and the start of the window. A refused call is not counted.
        """
        async with self._pool.connection() as conn, conn.transaction():
            cursor = await conn.execute(
                'INSERT INTO harness.tool_call_counts (agent_id, tool_key,'
                ' period, window_start, count)'
                ' VALUES (%s, %s, %s, date_trunc(%s, NOW()), 1)'
                ' ON CONFLICT (agent_id, tool_key, period, window_start)'
                ' DO UPDATE SET count = tool_call_counts.count + 1'
                ' WHERE tool_call_counts.count < %s'
                ' RETURNING count, window_start',
                (agent_id, tool_key, per, per, limit),
            )
            row = await cursor.fetchone()
            if row is not None:
                return True, int(row[0]), row[1]
            cursor = await conn.execute(
                'SELECT count, window_start FROM harness.tool_call_counts'
                ' WHERE agent_id = %s AND tool_key = %s AND period = %s'
                ' AND window_start = date_trunc(%s, NOW())',
                (agent_id, tool_key, per, per),
            )
            row = await cursor.fetchone()
            if row is None:  # pragma: no cover - the conflict found it
                raise RuntimeError('tool call counter row is missing')
            return False, int(row[0]), row[1]

    # --- Agent platform configuration ----------------------------------

    async def platform_config(
        self, organization_id: str, version: int | None = None
    ) -> Row | None:
        """Return version ``version`` of an organization's agent
        platform configuration, or the newest when it is ``None``."""
        return await self._fetch_one(
            'SELECT * FROM harness.platform_configs'
            ' WHERE organization_id = %s'
            ' AND (%s::int IS NULL OR version = %s)'
            ' ORDER BY version DESC LIMIT 1',
            (organization_id, version, version),
        )

    async def add_platform_config(
        self, organization_id: str, config: Row, created_by: str
    ) -> Row:
        """Write the next version of an organization's configuration.

        Raises:
            psycopg.errors.UniqueViolation: A concurrent write took the
                version.

        """
        row = await self._fetch_one(
            'INSERT INTO harness.platform_configs'
            ' (organization_id, version, config, created_by)'
            ' SELECT %s, COALESCE(max(version), 0) + 1, %s, %s'
            ' FROM harness.platform_configs WHERE organization_id = %s'
            ' RETURNING *',
            (
                organization_id,
                pg_json.Jsonb(config),
                created_by,
                organization_id,
            ),
        )
        if row is None:  # pragma: no cover - RETURNING yields a row
            raise RuntimeError('platform config insert returned no row')
        return row

    # --- Marketplaces --------------------------------------------------

    async def marketplaces(self, organization_id: str) -> list[Row]:
        """Return the marketplaces of an organization, by slug."""
        return await self._fetch_all(
            'SELECT * FROM harness.marketplaces WHERE organization_id = %s'
            ' ORDER BY slug',
            (organization_id,),
        )

    async def marketplace_bindings(
        self, organization_id: str
    ) -> dict[str, str]:
        """Return the GitHub App binding of each marketplace of an
        organization that has one, by slug."""
        rows = await self._fetch_all(
            'SELECT slug, github_app_binding FROM harness.marketplaces'
            ' WHERE organization_id = %s AND github_app_binding IS NOT NULL',
            (organization_id,),
        )
        return {row['slug']: row['github_app_binding'] for row in rows}

    async def marketplace_ids(self) -> list[str]:
        """Return the id of every marketplace in every organization."""
        rows = await self._fetch_all(
            'SELECT id FROM harness.marketplaces ORDER BY id', ()
        )
        return [str(row['id']) for row in rows]

    async def marketplace_by_id(self, marketplace_id: str) -> Row | None:
        return await self._fetch_one(
            'SELECT * FROM harness.marketplaces WHERE id = %s',
            (marketplace_id,),
        )

    async def marketplace(self, organization_id: str, slug: str) -> Row | None:
        return await self._fetch_one(
            'SELECT * FROM harness.marketplaces'
            ' WHERE organization_id = %s AND slug = %s',
            (organization_id, slug),
        )

    async def create_marketplace(
        self, organization_id: str, slug: str, url: str, created_by: str
    ) -> Row:
        """Insert a marketplace.

        Raises:
            MarketplaceExists: The organization has one with this slug.

        """
        try:
            row = await self._fetch_one(
                'INSERT INTO harness.marketplaces'
                ' (id, organization_id, slug, url, created_by)'
                ' VALUES (%s, %s, %s, %s, %s) RETURNING *',
                (uuid.uuid4(), organization_id, slug, url, created_by),
            )
        except psycopg.errors.UniqueViolation as err:
            raise MarketplaceExists(slug) from err
        if row is None:  # pragma: no cover - RETURNING yields a row
            raise RuntimeError('marketplace insert returned no row')
        return row

    async def set_marketplace_sync(
        self, marketplace_id: uuid.UUID, changes: Row
    ) -> Row | None:
        """Set the ``changes`` columns of a marketplace: the result of a
        sync (the catalog, or ``sync_error``), or its binding."""
        statement = sql.SQL(
            'UPDATE harness.marketplaces SET {sets}, updated_at = NOW()'
            ' WHERE id = %s RETURNING *'
        ).format(
            sets=sql.SQL(', ').join(
                sql.SQL('{} = %s').format(sql.Identifier(column))
                for column in changes
            )
        )
        values = [
            pg_json.Jsonb(value) if column == 'plugins' else value
            for column, value in changes.items()
        ]
        return await self._fetch_one(statement, (*values, marketplace_id))

    async def delete_marketplace(
        self, organization_id: str, slug: str
    ) -> bool:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                'DELETE FROM harness.marketplaces'
                ' WHERE organization_id = %s AND slug = %s',
                (organization_id, slug),
            )
            return cursor.rowcount > 0

    async def binding_provider(
        self, organization_id: str, reference: str
    ) -> Row | None:
        """Return the provider of a secret binding (``type``, ``config``)
        and ``enabled``: the binding and its provider are both enabled.
        ``None`` when the organization has no binding with
        ``reference``."""
        return await self._fetch_one(
            'SELECT p.type, p.config, b.enabled AND p.enabled AS enabled'
            ' FROM secrets.bindings AS b'
            ' JOIN secrets.providers AS p ON p.id = b.provider_id'
            ' WHERE b.organization_id = %s AND b.reference = %s',
            (organization_id, reference),
        )

    # --- Egress destinations -------------------------------------------

    async def egress_destinations(self, organization_id: str) -> list[Row]:
        """Return the live egress destinations of an organization by
        slug."""
        return await self._fetch_all(
            'SELECT * FROM harness.egress_destinations'
            ' WHERE organization_id = %s AND deleted_at IS NULL'
            ' ORDER BY local_slug',
            (organization_id,),
        )

    async def all_egress_destinations(self) -> list[Row]:
        """Return the destinations of every organization, the deleted
        ones too, for the egress sync."""
        return await self._fetch_all(
            'SELECT * FROM harness.egress_destinations ORDER BY slug', ()
        )

    async def egress_destination(
        self, organization_id: str, local_slug: str
    ) -> Row | None:
        """Return the live egress destination ``local_slug`` of an
        organization."""
        return await self._fetch_one(
            'SELECT * FROM harness.egress_destinations'
            ' WHERE organization_id = %s AND local_slug = %s'
            ' AND deleted_at IS NULL',
            (organization_id, local_slug),
        )

    async def create_egress_destination(self, values: Row, actor: str) -> Row:
        """Insert an egress destination of ``values['organization_id']``
        with the slug ``values['local_slug']``.

        A deleted destination with the slug in the organization comes
        back with the next generation, so no pod label of the old one
        is reused.

        Raises:
            EgressDestinationExists: A live destination of the
                organization has the slug.
            EgressPortLimit: A CIDR gets too many port pairs.

        """
        async with self._pool.connection() as conn, conn.transaction():
            await _lock_egress(conn)
            old = await _fetch_one(
                conn,
                'SELECT * FROM harness.egress_destinations'
                ' WHERE organization_id = %s AND local_slug = %s',
                (values['organization_id'], values['local_slug']),
            )
            if old is not None and old['deleted_at'] is None:
                raise EgressDestinationExists(values['local_slug'])
            slug = (
                old['slug']
                if old is not None
                else await _free_slug(conn, values['local_slug'])
            )
            values = {**values, 'slug': slug}
            await _check_port_pairs(conn, values)
            row = await _insert_egress(conn, values)
            await _egress_change(conn, 'created', actor, None, row)
        return row

    async def update_egress_destination(
        self, organization_id: str, local_slug: str, changes: Row, actor: str
    ) -> Row | None:
        """Change a live egress destination; ``None`` when not found.

        A change to ``cidrs``, ``hostnames``, or ``ports`` starts the
        next generation: claims leave a CIDR destination out until the
        sync applies it. A host name destination is applied at once.

        Raises:
            EgressPortLimit: A CIDR gets too many port pairs.
            ValueError: The changed destination has both CIDRs and
                host names, neither, or a host name destination has
                ports other than 443/TCP.

        """
        async with self._pool.connection() as conn, conn.transaction():
            await _lock_egress(conn)
            old = await _live_egress(conn, organization_id, local_slug)
            if old is None:
                return None
            merged = {**old, **changes}
            changed = {
                column: value
                for column, value in _egress_params(merged).items()
                if column in changes and old[column] != merged[column]
            }
            if not changed:
                return old
            network = bool({'cidrs', 'hostnames', 'ports'} & changed.keys())
            if network:
                egress.check_kind(
                    merged['cidrs'], merged['hostnames'], merged['ports']
                )
                await _check_port_pairs(conn, merged)
            statement = sql.SQL(
                'UPDATE harness.egress_destinations SET {sets},'
                ' generation = generation + {bump},'
                ' applied_generation = CASE WHEN {proxied}'
                ' THEN generation + {bump} ELSE applied_generation END,'
                ' updated_at = NOW() WHERE slug = %s RETURNING *'
            ).format(
                sets=sql.SQL(', ').join(
                    sql.SQL('{} = %s').format(sql.Identifier(column))
                    for column in changed
                ),
                bump=sql.Literal(1 if network else 0),
                proxied=sql.Literal(bool(merged['hostnames'])),
            )
            row = await _fetch_one(
                conn, statement, (*changed.values(), old['slug'])
            )
            await _egress_change(conn, 'updated', actor, old, row)
        return row

    async def delete_egress_destination(
        self, organization_id: str, local_slug: str, actor: str
    ) -> bool:
        """Delete a live egress destination: claims stop giving it at
        once. The sync removes its policies when no pod holds them."""
        async with self._pool.connection() as conn, conn.transaction():
            await _lock_egress(conn)
            old = await _live_egress(conn, organization_id, local_slug)
            if old is None:
                return False
            row = await _fetch_one(
                conn,
                'UPDATE harness.egress_destinations SET deleted_at = NOW(),'
                ' updated_at = NOW() WHERE slug = %s RETURNING *',
                (old['slug'],),
            )
            await _egress_change(conn, 'deleted', actor, old, row)
        return True

    async def egress_changes(
        self, organization_id: str, local_slug: str, limit: int = 100
    ) -> list[Row]:
        """Return the audit trail of a destination of an organization,
        the newest first."""
        return await self._fetch_all(
            'SELECT c.* FROM harness.egress_destination_changes AS c'
            ' JOIN harness.egress_destinations AS d ON d.slug = c.slug'
            ' WHERE d.organization_id = %s AND d.local_slug = %s'
            " AND c.created_at >= COALESCE(d.history_since, '-infinity')"
            ' ORDER BY c.created_at DESC, c.id LIMIT %s',
            (organization_id, local_slug, limit),
        )

    async def copy_egress_destinations_to_organizations(
        self, organizations: list[str], actor: str
    ) -> tuple[int, list[str], list[str]]:
        """Give each live destination that has no organization to the
        organizations that may use it (``egress-destination-org-copy``).

        A destination that is global, or has no ``organization_ids``,
        goes to each of ``organizations`` (the IDs of every
        organization); another one goes to each of its
        ``organization_ids`` that is in ``organizations``. The first of
        these organizations (in sorted order) gets the row itself, so
        its policies and pod labels stay valid. Each other one gets a
        copy with a new ``slug``, in generation 1: a CIDR copy is not
        given until the egress sync makes its policy. Agents keep the
        slug that they name.

        An organization that already has a live destination with the
        slug (made after the upgrade) does not get the row: the pair is
        a conflict, and the rest of the run goes on. A deleted
        destination with the slug gives up the slug.

        Returns:
            The count of rows changed or added, the slugs of the
            destinations that no organization can get (left as they
            are), and each conflict as ``slug/organization id``.

        """
        changed = 0
        unplaced: list[str] = []
        conflicts: list[str] = []
        known = set(organizations)
        async with self._pool.connection() as conn, conn.transaction():
            await _lock_egress(conn)
            rows = await _fetch_all(
                conn,
                'SELECT * FROM harness.egress_destinations'
                ' WHERE organization_id IS NULL AND deleted_at IS NULL'
                ' ORDER BY slug FOR UPDATE',
                (),
            )
            for row in rows:
                if row['is_global'] or not row['organization_ids']:
                    targets = sorted(known)
                else:
                    targets = sorted(known & set(row['organization_ids']))
                taken = {
                    found['organization_id']
                    for found in await _fetch_all(
                        conn,
                        'SELECT organization_id'
                        ' FROM harness.egress_destinations'
                        ' WHERE local_slug = %s AND deleted_at IS NULL',
                        (row['slug'],),
                    )
                }
                blocked = [o for o in targets if o in taken]
                conflicts += [f'{row["slug"]}/{o}' for o in blocked]
                targets = [o for o in targets if o not in taken]
                if not targets:
                    if not blocked:
                        unplaced.append(row['slug'])
                    continue
                # The unique (organization_id, local_slug) index counts
                # deleted rows too.
                await conn.execute(
                    'UPDATE harness.egress_destinations SET local_slug = NULL'
                    ' WHERE local_slug = %s AND organization_id = ANY(%s)'
                    ' AND deleted_at IS NOT NULL',
                    (row['slug'], targets),
                )
                # Older changes can name other organizations and actors.
                await conn.execute(
                    'UPDATE harness.egress_destinations'
                    ' SET organization_id = %s, local_slug = slug,'
                    ' history_since = NOW(), updated_at = NOW()'
                    ' WHERE slug = %s',
                    (targets[0], row['slug']),
                )
                for organization_id in targets[1:]:
                    copy = await _insert_egress(
                        conn,
                        {
                            **row,
                            'slug': await _free_slug(
                                conn, row['slug'], taken=True
                            ),
                            'local_slug': row['slug'],
                            'organization_id': organization_id,
                        },
                    )
                    await _egress_change(conn, 'created', actor, None, copy)
                changed += len(targets)
        return changed, unplaced, conflicts

    async def report_egress_sync(
        self, applied: dict[str, int], synced_by: str
    ) -> None:
        """Record a round of the egress sync: the generations whose
        policy exists, and the time. A stale generation changes
        nothing."""
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                'UPDATE harness.egress_destinations AS d'
                ' SET applied_generation = a.generation::int'
                ' FROM jsonb_each_text(%s) AS a(slug, generation)'
                ' WHERE d.slug = a.slug'
                ' AND d.generation = a.generation::int'
                ' AND d.deleted_at IS NULL'
                ' AND d.applied_generation IS DISTINCT FROM d.generation',
                (pg_json.Jsonb(applied),),
            )
            await conn.execute(
                'INSERT INTO harness.egress_sync (id, synced_at, synced_by)'
                ' VALUES (TRUE, NOW(), %s) ON CONFLICT (id) DO UPDATE SET'
                ' synced_at = NOW(), synced_by = EXCLUDED.synced_by',
                (synced_by,),
            )

    async def egress_sync_status(self) -> Row | None:
        """Return the last report of the egress sync."""
        return await self._fetch_one(
            'SELECT synced_at, synced_by FROM harness.egress_sync', ()
        )

    async def set_chain_egress(
        self,
        chain: Row,
        grants: list[egress.Grant],
        subagents: list[dict[str, typing.Any]],
    ) -> None:
        """Keep the egress allowlist that a root claim gave the pod, and
        the subagent tree that it froze."""
        await self._execute(
            'UPDATE harness.chains SET egress = %s, subagents = %s'
            ' WHERE root_ticket_id = %s AND attempt = %s',
            (
                pg_json.Jsonb([g.model_dump(mode='json') for g in grants]),
                pg_json.Jsonb(subagents),
                chain['root_ticket_id'],
                chain['attempt'],
            ),
        )

    async def chain_egress(self, chain_id: uuid.UUID) -> list[Row] | None:
        """Return the egress allowlist of a running chain."""
        chain = await self.chain(chain_id)
        if chain is None or chain['state'] != 'running':
            return None
        found: list[Row] = chain['egress']
        return found

    async def task_agent(self, task_id: uuid.UUID) -> Row | None:
        """Return the agent and pinned agent version of a task."""
        return await self._fetch_one(
            'SELECT agent_id, agent_version FROM tickets.tickets'
            ' WHERE id = %s',
            (task_id,),
        )

    async def task_events(
        self, task: Row, events: list[tuple[str, Row]]
    ) -> None:
        """Write events on a task and publish them."""
        written: list[Row] = []
        async with self._pool.connection() as conn, conn.transaction():
            for event_type, payload in events:
                result = await task_store.append_event(
                    conn,
                    task['organization_id'],
                    task['id'],
                    event_type,
                    payload,
                    _SYSTEM,
                )
                if result is not None:
                    task = result[0]
                    written.append(result[1])
        if written:
            await log.publish(task, written)

    # --- Lease sweep ---------------------------------------------------

    async def expire_leases(self) -> list[Row]:
        """Mark each live runner with an expired lease as lost.

        A runner with no chain goes ``offline``. A runner with a chain
        is ``fenced``, and its running chain goes to ``fencing`` with
        the next attempt, so its agent tokens stop working. Return the
        chains that went to ``fencing``.
        """
        async with self._pool.connection() as conn, conn.transaction():
            lost = await _fetch_all(
                conn,
                'UPDATE harness.runners SET state = CASE WHEN chain_id IS'
                " NULL THEN 'offline' ELSE 'fenced' END, offline_at = NOW()"
                " WHERE state IN ('idle', 'busy')"
                ' AND lease_expires_at < NOW() RETURNING id',
                (),
            )
            if not lost:
                return []
            return await _fetch_all(
                conn,
                "UPDATE harness.chains SET state = 'fencing',"
                ' attempt = attempt + 1, fenced_at = NOW(),'
                ' updated_at = NOW()'
                " WHERE state = 'running' AND runner_id = ANY(%s)"
                ' RETURNING *',
                ([row['id'] for row in lost],),
            )

    async def fencing_chains(self) -> list[Row]:
        """Return the chains that wait on fencers or the grace period."""
        return await self._fetch_all(
            'SELECT * FROM harness.chains'
            " WHERE state IN ('fencing', 'stuck') ORDER BY fenced_at",
            (),
        )

    async def set_fence_result(
        self, chain: Row, error: str | None
    ) -> Row | None:
        """Record the fencer result of a chain attempt.

        With no ``error`` the chain waits for the grace period; with
        one it is ``stuck``. An error does not replace a success that
        another API replica recorded (HAR-3).
        """
        return await self._fetch_one(
            'UPDATE harness.chains SET state = %(state)s,'
            ' fence_error = %(error)s,'
            ' fencers_ok_at = CASE WHEN %(ok)s THEN NOW() END,'
            ' updated_at = NOW() WHERE root_ticket_id = %(chain)s'
            " AND attempt = %(attempt)s AND state IN ('fencing', 'stuck')"
            ' AND (%(ok)s OR fencers_ok_at IS NULL) RETURNING *',
            {
                'state': 'stuck' if error else 'fencing',
                'error': error,
                'ok': error is None,
                'chain': chain['root_ticket_id'],
                'attempt': chain['attempt'],
            },
        )

    async def requeue(self, chain_id: uuid.UUID) -> bool:
        """Put a fenced chain back in the queue after the grace period.

        The fencers must have succeeded and :data:`GRACE_SECONDS` must
        have passed since the runner was lost. Each open task of the
        chain gets an ``attempt_marker`` event. Return ``False`` and
        change nothing when the chain is not ready.
        """
        async with self._pool.connection() as conn:
            async with conn.transaction():
                chain = await _fetch_one(
                    conn,
                    'SELECT * FROM harness.chains WHERE root_ticket_id = %s'
                    " AND state = 'fencing' AND fencers_ok_at IS NOT NULL"
                    ' AND fenced_at <= NOW() - make_interval(secs => %s)'
                    ' FOR UPDATE',
                    (chain_id, GRACE_SECONDS),
                )
                if chain is None:
                    return False
                published = await task_store.requeue_chain(
                    conn, chain_id, chain['attempt'], _SYSTEM
                )
                state: ChainState = (
                    'queued' if await _chain_open(conn, chain_id) else 'done'
                )
                await conn.execute(
                    'UPDATE harness.chains SET state = %s, runner_id = NULL,'
                    ' updated_at = NOW() WHERE root_ticket_id = %s',
                    (state, chain_id),
                )
                await conn.execute(
                    "UPDATE harness.runners SET state = 'offline'"
                    " WHERE id = %s AND state = 'fenced'",
                    (chain['runner_id'],),
                )
        for write in published:
            await task_store.after_commit(
                write.task, write.events, outbox=write.outbox
            )
        return True

    async def prune(self, days: int = 7) -> None:
        """Delete offline runners and tool call windows older than
        ``days``."""
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "DELETE FROM harness.runners WHERE state = 'offline'"
                ' AND last_heartbeat < NOW() - make_interval(days => %s)',
                (days,),
            )
            await conn.execute(
                'DELETE FROM harness.tool_call_counts'
                ' WHERE window_start < NOW() - make_interval(days => %s)',
                (days,),
            )

    # --- Helpers -------------------------------------------------------

    async def _lock_idle(self, conn: Conn, runner_id: uuid.UUID) -> Row:
        """Lock an idle runner; return the labels, allowlist, and
        ``exclusive`` of its pool as they are now."""
        row = await _fetch_one(
            conn,
            'SELECT r.state, p.labels, p.organization_ids, p.exclusive'
            ' FROM harness.runners AS r'
            ' JOIN harness.pools AS p ON p.name = r.pool'
            ' WHERE r.id = %s FOR UPDATE OF r FOR SHARE OF p',
            (runner_id,),
        )
        if row is None or row['state'] != 'idle':
            raise RunnerBusy(str(runner_id))
        return row

    async def _execute(self, query: _Query, params: typing.Any) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(query, params)

    async def _fetch_one(
        self, query: _Query, params: typing.Any
    ) -> Row | None:
        async with self._pool.connection() as conn:
            return await _fetch_one(conn, query, params)

    async def _fetch_all(self, query: _Query, params: typing.Any) -> list[Row]:
        async with self._pool.connection() as conn:
            return await _fetch_all(conn, query, params)


async def _record_claim(
    conn: Conn, task: Row, chain: Row, runner_id: uuid.UUID
) -> None:
    await conn.execute(
        'INSERT INTO harness.claims (ticket_id, attempt, chain_id, runner_id)'
        ' VALUES (%s, %s, %s, %s)',
        (task['id'], chain['attempt'], chain['root_ticket_id'], runner_id),
    )


async def _lock_egress(conn: Conn) -> None:
    await conn.execute(
        'SELECT pg_advisory_xact_lock(hashtext(%s))', (_EGRESS_LOCK,)
    )


async def _live_egress(
    conn: Conn, organization_id: str, local_slug: str
) -> Row | None:
    return await _fetch_one(
        conn,
        'SELECT * FROM harness.egress_destinations'
        ' WHERE organization_id = %s AND local_slug = %s'
        ' AND deleted_at IS NULL FOR UPDATE',
        (organization_id, local_slug),
    )


async def _free_slug(
    conn: Conn, local_slug: str, *, taken: bool = False
) -> str:
    """A ``slug`` that no destination of any organization has, live or
    deleted: ``local_slug``, or else it with a random suffix. With
    ``taken``, ``local_slug`` is known to be in use. It stays a DNS
    label (:data:`imbi.common.models.EgressDestinationSlug`)."""

    def suffixed() -> str:
        return f'{local_slug[:54]}-{secrets.token_hex(4)}'

    slug = suffixed() if taken else local_slug
    while await _fetch_one(
        conn,
        'SELECT 1 AS found FROM harness.egress_destinations WHERE slug = %s',
        (slug,),
    ):
        slug = suffixed()
    return slug


async def _insert_egress(conn: Conn, values: Row) -> Row:
    """Insert the destination ``values``, or bring back the deleted
    row with its ``slug`` in the next generation."""
    row = await _fetch_one(
        conn,
        'INSERT INTO harness.egress_destinations (slug, local_slug,'
        ' organization_id, name, description, cidrs, hostnames, ports,'
        ' is_global, applied_generation)'
        ' VALUES (%(slug)s, %(local_slug)s, %(organization_id)s, %(name)s,'
        ' %(description)s, %(cidrs)s, %(hostnames)s, %(ports)s,'
        ' %(is_global)s, CASE WHEN %(proxied)s THEN 1 END)'
        ' ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name,'
        ' description = EXCLUDED.description,'
        ' cidrs = EXCLUDED.cidrs, hostnames = EXCLUDED.hostnames,'
        ' ports = EXCLUDED.ports,'
        ' is_global = EXCLUDED.is_global,'
        ' generation = egress_destinations.generation + 1,'
        ' applied_generation = CASE WHEN %(proxied)s'
        ' THEN egress_destinations.generation + 1 END,'
        ' deleted_at = NULL, created_at = NOW(), updated_at = NOW()'
        ' RETURNING *',
        {**_egress_params(values), 'proxied': bool(values['hostnames'])},
    )
    if row is None:  # pragma: no cover - RETURNING yields a row
        raise RuntimeError('egress destination insert returned no row')
    return row


def _egress_params(values: Row) -> Row:
    """The column values of an egress destination for a write."""
    return {
        **values,
        'ports': pg_json.Jsonb(values['ports']),
    }


async def _check_port_pairs(conn: Conn, values: Row) -> None:
    """Raise :class:`EgressPortLimit` when the destination ``values``
    and the other live ones put too many port pairs on a CIDR."""
    others = await _fetch_all(
        conn,
        'SELECT cidrs, ports FROM harness.egress_destinations'
        ' WHERE deleted_at IS NULL AND slug <> %s',
        (values['slug'],),
    )
    over = egress.port_pairs_over_limit([*others, values])
    if over:
        raise EgressPortLimit(', '.join(over))


async def _egress_change(
    conn: Conn, action: str, actor: str, before: Row | None, after: Row | None
) -> None:
    await conn.execute(
        'INSERT INTO harness.egress_destination_changes'
        ' (id, slug, action, actor, before, after)'
        ' VALUES (%s, %s, %s, %s, %s, %s)',
        (
            uuid.uuid4(),
            (after or before or {})['slug'],
            action,
            actor,
            None if before is None else pg_json.Jsonb(_jsonable(before)),
            None if after is None else pg_json.Jsonb(_jsonable(after)),
        ),
    )


def _jsonable(row: Row) -> Row:
    # organization_ids of a migrated row names other organizations.
    return {
        key: value.isoformat()
        if isinstance(value, datetime.datetime)
        else value
        for key, value in row.items()
        if key != 'organization_ids'
    }


async def _handed_on(conn: Conn, chain: Row) -> bool:
    """Whether each open agent task of the chain went to an agent after
    the runner claimed the chain, and that agent has no session. The
    runner never worked it for that agent, so nothing of it needs a
    fence."""
    cursor = await conn.execute(
        'SELECT NOT EXISTS (SELECT 1 FROM tickets.tickets AS t'
        ' WHERE (t.chain_id = %(id)s'
        ' OR (t.chain_id IS NULL AND t.id = %(id)s))'
        " AND t.status <> 'closed' AND t.assignee_kind = 'agent'"
        ' AND (coalesce(t.period_started_at <= %(claimed)s, true)'
        ' OR EXISTS (SELECT 1 FROM tickets.sessions AS s'
        ' WHERE s.ticket_id = t.id'
        ' AND s.opened_at >= t.period_started_at)))',
        {'id': chain['root_ticket_id'], 'claimed': chain['claimed_at']},
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def _chain_open(conn: Conn, chain_id: uuid.UUID) -> bool:
    """Return whether an agent task of the chain is not closed. A person
    ticket does not keep the chain open: no runner works it, and a
    handoff back to an agent queues a ``done`` chain again."""
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM tickets.tickets'
        ' WHERE (chain_id = %s OR (chain_id IS NULL AND id = %s))'
        " AND status <> 'closed' AND assignee_kind = 'agent')",
        (chain_id, chain_id),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def _fetch_one(
    conn: Conn, query: _Query, params: typing.Any
) -> Row | None:
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(query, params)
        return await cursor.fetchone()


async def _fetch_all(
    conn: Conn, query: _Query, params: typing.Any
) -> list[Row]:
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(query, params)
        return await cursor.fetchall()

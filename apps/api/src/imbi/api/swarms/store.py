"""Postgres repository for swarms, their versions, and their runs
(ADR 0029).

A save writes the one draft version of a swarm. Activation makes the
draft ``active`` and the active version before it ``retired``; the next
save starts a new draft with the next number.

A run has one selection row for each project that the planner checked,
and one project run for each attempt of each selected project. A
project run is ``pending`` until :meth:`SwarmStore.dispatch` gives it a
place, then ``active`` while its ticket is open.
"""

import asyncio
import contextlib
import dataclasses
import decimal
import hashlib
import logging
import typing
import uuid
from collections import abc

import orjson
import psycopg
import psycopg_pool
from psycopg import rows
from psycopg.types import json as pg_json

from imbi.common import relational

type Pool = psycopg_pool.AsyncConnectionPool[
    psycopg.AsyncConnection[typing.Any]
]
type Row = dict[str, typing.Any]
type Conn = psycopg.AsyncConnection[typing.Any]
#: A check that runs in the transaction of an insert
#: (:meth:`SwarmStore.create_run`).
type BeforeInsert = abc.Callable[[Conn], abc.Awaitable[None]]

LOGGER = logging.getLogger(__name__)

SCHEMA = 'swarms'

#: How often a sync that waits for the lock of a source tries again.
_LOCK_POLL_SECONDS = 0.25

#: The project run states that hold a place, and the end states.
OPEN_STATES = ('pending', 'active')
END_STATES = (
    'succeeded',
    'skipped',
    'failed',
    'cancelled',
    'conflict',
    'interrupted',
)
#: The run states in which project runs start.
DISPATCHING = ('selecting', 'running')
#: The run states that end a run.
RUN_END_STATES = ('finished', 'cancelled', 'failed')
#: The run states in which the planner writes its rows. The planner
#: keeps working while its run is paused.
SELECTION_STATES = ('selecting', 'running', 'paused')
#: The run states in which a person adds an attempt; the attempt opens
#: a ``finished`` run again.
ATTEMPT_STATES = ('finished', 'running', 'selecting')
#: A run with the short id of its planner ticket, for its link, and the
#: outcome reason of that ticket.
_RUNS = (
    'SELECT r.*, t.short_id AS planner_ticket_short_id,'
    ' t.outcome_reason AS planner_outcome_reason FROM swarms.runs'
    ' AS r LEFT JOIN tickets.tickets AS t ON t.id = r.planner_ticket_id'
)
#: The project run states that "Retry failed" starts again.
RETRY_STATES = ('failed', 'interrupted')
#: The modes of an attempt that a person adds for one project run.
type AttemptMode = typing.Literal['resume', 'rerun_followup']


@dataclasses.dataclass(frozen=True)
class Fields:
    """The swarm fields that a create or a save writes."""

    name: str
    description: str
    owner_team_id: str
    agent_id: str
    slack_notify: bool
    slack_channel: str | None


@dataclasses.dataclass(frozen=True)
class Version:
    """The definition and the files of a draft."""

    definition: Row
    #: ``{path: content}``.
    files: abc.Mapping[str, str]
    author: str

    @property
    def size(self) -> int:
        return len(orjson.dumps(self.definition)) + sum(
            len(c.encode()) for c in self.files.values()
        )


@dataclasses.dataclass(frozen=True)
class Selection:
    """One row of the planner."""

    project_id: str
    project_slug: str
    selected: bool
    reason: str | None = None
    detail: str | None = None


class ProjectRunGone(Exception):
    """The project run is gone: its swarm was deleted."""


class SwarmStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def _one(
        self, query: typing.LiteralString, params: abc.Sequence[typing.Any]
    ) -> Row | None:
        async with self._pool.connection() as conn:
            return await _one(conn, query, params)

    async def _all(
        self, query: typing.LiteralString, params: abc.Sequence[typing.Any]
    ) -> list[Row]:
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cur,
        ):
            await cur.execute(query, params)
            return await cur.fetchall()

    # --- Swarms and versions --------------------------------------------

    async def list_all(self, organization_id: str) -> list[Row]:
        """Return the swarms of the organization, by name."""
        return await self._all(
            _SELECT_SWARM + ' ORDER BY s.name, s.slug', (organization_id,)
        )

    async def get(self, organization_id: str, slug: str) -> Row | None:
        return await self._one(
            _SELECT_SWARM + ' AND s.slug = %s', (organization_id, slug)
        )

    async def swarm(
        self, organization_id: str, swarm_id: uuid.UUID
    ) -> Row | None:
        return await self._one(
            _SELECT_SWARM + ' AND s.id = %s', (organization_id, swarm_id)
        )

    async def create(
        self,
        organization_id: str,
        slug: str,
        fields: Fields,
        version: Version,
    ) -> None:
        """Write a swarm and its draft version 1.

        Raises:
            psycopg.errors.UniqueViolation: The slug is in use.

        """
        swarm_id = uuid.uuid4()
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, organization_id)
            await conn.execute(
                'INSERT INTO swarms.swarms (id, organization_id, slug,'
                ' name, description, owner_team_id, agent_id,'
                ' slack_notify, slack_channel, created_by)'
                ' VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)',
                (
                    swarm_id,
                    organization_id,
                    slug,
                    fields.name,
                    fields.description,
                    fields.owner_team_id,
                    fields.agent_id,
                    fields.slack_notify,
                    fields.slack_channel,
                    version.author,
                ),
            )
            await _write_draft(conn, organization_id, swarm_id, 1, version)

    async def save(
        self,
        organization_id: str,
        swarm: Row,
        fields: Fields,
        version: Version,
    ) -> bool:
        """Change the swarm and write its draft. The first save after an
        activation starts a new draft with the next number. Return
        ``False`` when the swarm is gone or its owner team changed since
        the caller read ``swarm``: the write must not reach a swarm that
        the caller was not checked against."""
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, organization_id)
            updated = await _one(
                conn,
                'UPDATE swarms.swarms SET name = %s, description = %s,'
                ' owner_team_id = %s, agent_id = %s, slack_notify = %s,'
                ' slack_channel = %s, updated_at = NOW()'
                ' WHERE organization_id = %s AND id = %s'
                ' AND owner_team_id = %s RETURNING id',
                (
                    fields.name,
                    fields.description,
                    fields.owner_team_id,
                    fields.agent_id,
                    fields.slack_notify,
                    fields.slack_channel,
                    organization_id,
                    swarm['id'],
                    swarm['owner_team_id'],
                ),
            )
            if updated is None:
                return False
            # The row lock of the update makes saves take turns.
            found = await _one(
                conn,
                'SELECT max(version) AS last, max(version)'
                " FILTER (WHERE state = 'draft') AS draft"
                ' FROM swarms.swarm_versions'
                ' WHERE organization_id = %s AND swarm_id = %s',
                (organization_id, updated['id']),
            )
            number = (found or {}).get('draft') or (
                ((found or {}).get('last') or 0) + 1
            )
            await _write_draft(
                conn, organization_id, updated['id'], number, version
            )
        return True

    async def set_slack(
        self,
        organization_id: str,
        swarm: Row,
        slack_notify: bool,
        slack_channel: str | None,
    ) -> bool:
        """Change only the Slack notice settings, also of a sourced
        swarm. Return ``False`` as :meth:`save` does."""
        return (
            await self._one(
                'UPDATE swarms.swarms SET slack_notify = %s,'
                ' slack_channel = %s, updated_at = NOW()'
                ' WHERE organization_id = %s AND id = %s'
                ' AND owner_team_id = %s RETURNING id',
                (
                    slack_notify,
                    slack_channel,
                    organization_id,
                    swarm['id'],
                    swarm['owner_team_id'],
                ),
            )
            is not None
        )

    async def delete(
        self,
        organization_id: str,
        checked: Row,
        delete_archives: abc.Callable[[list[str]], abc.Awaitable[list[str]]],
    ) -> typing.Literal['deleted', 'missing', 'open_runs']:
        """Delete a swarm with no open run, its ended runs, and their
        workspace archives. ``delete_archives`` deletes the archives
        after the rows commit, so a rollback cannot bring back a
        manifest of a deleted archive. The row delete records the keys
        (``swarms.orphaned_archives``), so the purge deletes an archive
        that does not delete here.

        ``missing``: the swarm is gone, or its owner team changed since
        the caller read ``checked``."""
        keys = await self._delete_rows(organization_id, checked)
        if isinstance(keys, str):
            return keys
        deleted = await delete_archives(keys)
        try:
            await self.clear_workspaces(deleted)
        except Exception:  # noqa: BLE001
            # The swarm is deleted. The purge clears the records.
            LOGGER.warning('Clear of deleted archives failed', exc_info=True)
        return 'deleted'

    async def _delete_rows(
        self, organization_id: str, checked: Row
    ) -> list[str] | typing.Literal['missing', 'open_runs']:
        """Delete the rows of :meth:`delete` in one transaction; return
        the archive keys of their manifests."""
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, organization_id)
            swarm = await _one(
                conn,
                'SELECT id FROM swarms.swarms WHERE organization_id = %s'
                ' AND id = %s AND owner_team_id = %s FOR UPDATE',
                (organization_id, checked['id'], checked['owner_team_id']),
            )
            if swarm is None:
                return 'missing'
            await conn.execute(
                'SELECT id FROM swarms.runs WHERE organization_id = %s'
                ' AND swarm_id = %s FOR UPDATE',
                (organization_id, swarm['id']),
            )
            if await _has_open_runs(conn, organization_id, swarm['id']):
                return 'open_runs'
            cur = await conn.execute(
                "SELECT workspace ->> 'key' FROM swarms.project_runs"
                ' WHERE organization_id = %s AND swarm_id = %s'
                ' AND workspace IS NOT NULL',
                (organization_id, swarm['id']),
            )
            keys: list[str] = [row[0] for row in await cur.fetchall()]
            await _orphan(conn, organization_id, keys)
            await conn.execute(
                'DELETE FROM swarms.runs WHERE organization_id = %s'
                ' AND swarm_id = %s',
                (organization_id, swarm['id']),
            )
            await conn.execute(
                'DELETE FROM swarms.swarms WHERE id = %s', (swarm['id'],)
            )
            return keys

    async def has_open_runs(
        self, organization_id: str, swarm_id: uuid.UUID
    ) -> bool:
        async with self._pool.connection() as conn:
            return await _has_open_runs(conn, organization_id, swarm_id)

    async def versions(
        self, organization_id: str, swarm_id: uuid.UUID
    ) -> list[Row]:
        """Return the versions of a swarm, newest first, without the
        definitions."""
        return await self._all(
            'SELECT version, state, size, created_by, created_at,'
            ' updated_at, activated_by, activated_at, source_url,'
            ' source_commit_sha, source_path, source_tree_sha'
            ' FROM swarms.swarm_versions'
            ' WHERE organization_id = %s AND swarm_id = %s'
            ' ORDER BY version DESC',
            (organization_id, swarm_id),
        )

    async def version(
        self, organization_id: str, swarm_id: uuid.UUID, number: int
    ) -> Row | None:
        """Return a version with its definition and ``files``. One
        statement reads both, so they come from one snapshot."""
        return await self._one(
            'SELECT v.*, COALESCE((SELECT jsonb_agg(jsonb_build_object('
            " 'path', f.path, 'content', f.content, 'hash', f.hash)"
            ' ORDER BY f.path) FROM swarms.swarm_files AS f'
            ' WHERE f.organization_id = v.organization_id'
            ' AND f.swarm_id = v.swarm_id AND f.version = v.version),'
            " '[]'::jsonb) AS files FROM swarms.swarm_versions AS v"
            ' WHERE v.organization_id = %s AND v.swarm_id = %s'
            ' AND v.version = %s',
            (organization_id, swarm_id, number),
        )

    async def activate(
        self,
        organization_id: str,
        swarm_id: uuid.UUID,
        number: int,
        email: str,
        checked_at: typing.Any,
    ) -> bool:
        """Make the draft ``number`` active and the active version before
        it retired. Return ``False`` when ``number`` is not the draft, or
        a save changed it after the read whose ``updated_at`` is
        ``checked_at``: the gates checked that content only. A save
        writes the definition, the files, and ``updated_at`` in one
        transaction."""
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, organization_id)
            await conn.execute(
                'SELECT 1 FROM swarms.swarms WHERE id = %s FOR UPDATE',
                (swarm_id,),
            )
            cur = await conn.execute(
                "UPDATE swarms.swarm_versions SET state = 'active',"
                ' activated_by = %s, activated_at = NOW(),'
                ' updated_at = NOW() WHERE organization_id = %s'
                " AND swarm_id = %s AND version = %s AND state = 'draft'"
                ' AND updated_at = %s',
                (email, organization_id, swarm_id, number, checked_at),
            )
            if not cur.rowcount:
                return False
            await conn.execute(
                "UPDATE swarms.swarm_versions SET state = 'retired',"
                ' updated_at = NOW() WHERE organization_id = %s'
                " AND swarm_id = %s AND state = 'active' AND version <> %s",
                (organization_id, swarm_id, number),
            )
            await conn.execute(
                'UPDATE swarms.swarms SET active_version = %s,'
                ' updated_at = NOW() WHERE id = %s',
                (number, swarm_id),
            )
        return True

    # --- Runs -----------------------------------------------------------

    async def create_run(
        self,
        values: Row,
        before_insert: BeforeInsert | None = None,
    ) -> Row:
        """Insert a run in ``selecting``. ``values`` has the columns.
        ``before_insert`` runs in the transaction of the insert, first;
        an exception from it inserts nothing."""
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(
                conn, values['organization_id']
            )
            if before_insert is not None:
                await before_insert(conn)
            row = await _one(
                conn,
                'INSERT INTO swarms.runs (id, organization_id, swarm_id,'
                ' version, target, options, started_by, accountable,'
                ' cost_limit, candidates, plugins, origin, snapshot) VALUES'
                ' (%(id)s, %(organization_id)s, %(swarm_id)s, %(version)s,'
                ' %(target)s, %(options)s, %(started_by)s, %(accountable)s,'
                ' %(cost_limit)s, %(candidates)s, %(plugins)s, %(origin)s,'
                ' %(snapshot)s)'
                ' RETURNING *',
                {
                    **values,
                    'target': pg_json.Jsonb(values['target']),
                    'options': pg_json.Jsonb(values['options']),
                    'plugins': pg_json.Jsonb(values['plugins']),
                    'origin': pg_json.Jsonb(values.get('origin'))
                    if values.get('origin')
                    else None,
                    'snapshot': pg_json.Jsonb(values['snapshot']),
                },
            )
        if row is None:  # pragma: no cover - RETURNING
            raise RuntimeError('run insert returned no row')
        return row

    async def set_planner(
        self, run_id: uuid.UUID, ticket_id: uuid.UUID
    ) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.runs SET planner_ticket_id = %s,'
                ' updated_at = NOW() WHERE id = %s',
                (ticket_id, run_id),
            )

    async def run(self, organization_id: str, run_id: uuid.UUID) -> Row | None:
        return await self._one(
            _RUNS + ' WHERE r.organization_id = %s AND r.id = %s',
            (organization_id, run_id),
        )

    async def runs(
        self, organization_id: str, swarm_id: uuid.UUID, limit: int
    ) -> list[Row]:
        """Return the runs of a swarm, newest first."""
        return await self._all(
            _RUNS + ' WHERE r.organization_id = %s'
            ' AND r.swarm_id = %s ORDER BY r.created_at DESC LIMIT %s',
            (organization_id, swarm_id, limit),
        )

    async def runs_of_cancelled(
        self, initiative_id: uuid.UUID | None = None
    ) -> list[Row]:
        """Return the runs to cancel whose planner ticket is in a
        cancelled initiative: ``initiative_id``, else any. They did not
        end, or their cancel stopped before it ended the project runs and
        cancelled the tickets."""
        return await self._all(
            _RUNS  # noqa: S608
            + ' JOIN tickets.initiatives AS i ON i.id = t.initiative_id'
            " WHERE i.status = 'cancelled' AND (r.state <> ALL(%s)"
            " OR (r.state = 'cancelled' AND EXISTS (SELECT 1"
            ' FROM swarms.project_runs AS p'
            ' LEFT JOIN tickets.tickets AS pt ON pt.id = p.ticket_id'
            " WHERE p.run_id = r.id AND (p.state = 'pending'"
            " OR (p.state = 'active' AND (pt.id IS NULL"
            " OR (pt.status <> 'closed' AND pt.control <> 'cancel')))))))"
            ' AND (%s::uuid IS NULL OR i.id = %s)',
            (list(RUN_END_STATES), initiative_id, initiative_id),
        )

    async def runs_to_reconcile(self) -> list[Row]:
        """Return the runs that start project runs, in every
        organization, and the runs in other states that have an active
        project run whose ticket closed (its change hook was lost). A
        paused run waits for a person."""
        return await self._all(
            'SELECT * FROM swarms.runs WHERE id IN (SELECT id'
            ' FROM swarms.runs WHERE state = ANY(%s) UNION SELECT'
            ' p.run_id FROM swarms.project_runs AS p JOIN'
            ' tickets.tickets AS t ON t.id = p.ticket_id'
            " WHERE p.state = 'active' AND t.status = 'closed')",
            (list(DISPATCHING),),
        )

    async def fail_unlinked_runs(self, seconds: float) -> list[Row]:
        """Fail each ``selecting`` run that has no planner and no change
        in ``seconds`` (``planner_not_linked``): the start stopped
        between the insert of the run and the link of its planner. The
        time starts at the last change, so a resume that makes a new
        planner gets the full time. Return them."""
        return await self._all(
            "UPDATE swarms.runs SET state = 'failed',"
            " reason = 'planner_not_linked', ended_at = NOW(),"
            " updated_at = NOW() WHERE state = 'selecting'"
            ' AND planner_ticket_id IS NULL'
            ' AND updated_at < NOW() - make_interval(secs => %s)'
            ' RETURNING *',
            (seconds,),
        )

    @contextlib.asynccontextmanager
    async def sweep_lock(self) -> abc.AsyncIterator[bool]:
        """Hold the sweep lock while the block runs; ``False`` when
        another imbi-api replica holds it."""
        async with self._pool.connection() as conn, conn.transaction():
            row = await _one(
                conn,
                'SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))'
                ' AS locked',
                ('swarms.sweep',),
            )
            yield bool(row and row['locked'])

    async def by_ticket(
        self, organization_id: str, ticket_id: uuid.UUID
    ) -> tuple[Row, Row | None] | None:
        """Return the run of a planner or project run ticket, and the
        project run (``None`` for the planner)."""
        project_run = await self._one(
            'SELECT * FROM swarms.project_runs WHERE organization_id = %s'
            ' AND ticket_id = %s',
            (organization_id, ticket_id),
        )
        run = await self._one(
            'SELECT * FROM swarms.runs WHERE organization_id = %s AND'
            ' (id = %s OR planner_ticket_id = %s)',
            (
                organization_id,
                project_run['run_id'] if project_run else None,
                ticket_id,
            ),
        )
        return None if run is None else (run, project_run)

    async def set_run_state(
        self,
        run_id: uuid.UUID,
        state: str,
        reason: str | None,
        from_states: abc.Sequence[str],
    ) -> Row | None:
        """Change the state of a run that is in ``from_states``; return
        the run, or ``None`` when it was not in them."""
        async with self._pool.connection() as conn:
            return await _one(
                conn,
                'UPDATE swarms.runs SET state = %s, reason = %s,'
                ' updated_at = NOW(), ended_at = CASE WHEN %s = ANY(%s)'
                ' THEN NOW() END WHERE id = %s AND state = ANY(%s)'
                ' RETURNING *',
                (
                    state,
                    reason,
                    state,
                    list(RUN_END_STATES),
                    run_id,
                    list(from_states),
                ),
            )

    async def resume_run(self, run_id: uuid.UUID) -> Row | None:
        """Move a ``paused`` run to ``running`` when its selection is
        done, else to ``selecting``; return it, or ``None`` when it was
        not paused. The state comes from the row at the update, so a
        selection that ended after the caller read the run counts."""
        async with self._pool.connection() as conn:
            return await _reopen(conn, run_id, ('paused',))

    async def set_candidates(
        self, run_id: uuid.UUID, project_ids: list[str]
    ) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.runs SET candidates = %s, updated_at = NOW()'
                ' WHERE id = %s',
                (project_ids, run_id),
            )

    async def record_selections(
        self, run: Row, selections: abc.Sequence[Selection], done: bool
    ) -> bool:
        """Write the rows of the planner, and a pending project run for
        each selected project that has none in this run.

        A repeat of a row replaces it. A selected project with an open
        project run of the swarm in another run is not selected, with
        the reason ``active_project_run``. A row that reverses a
        selection removes the pending project run; when dispatch has
        already started it, the reversal is ignored and the selection
        stays. With ``done`` the selection ends and a ``selecting`` run
        goes to ``running``.

        Return ``False`` and write nothing when the run ended. The row
        lock on the run orders the write with a cancel or a failure:
        when the end commits first, this sees it; else
        :meth:`cancel_pending` sees these project runs.
        """
        org_id = run['organization_id']
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, org_id)
            if not await _lock_run(conn, run['id'], SELECTION_STATES):
                return False
            for row in selections:
                selected, reason = row.selected, row.reason
                if selected:
                    cur = await conn.execute(
                        'INSERT INTO swarms.project_runs (id,'
                        ' organization_id, run_id, swarm_id, project_id,'
                        ' project_slug) SELECT %s, %s, %s, %s, %s, %s'
                        ' WHERE NOT EXISTS (SELECT 1 FROM'
                        ' swarms.project_runs WHERE organization_id = %s'
                        ' AND run_id = %s AND project_id = %s)'
                        ' ON CONFLICT DO NOTHING',
                        (
                            uuid.uuid4(),
                            org_id,
                            run['id'],
                            run['swarm_id'],
                            row.project_id,
                            row.project_slug,
                            org_id,
                            run['id'],
                            row.project_id,
                        ),
                    )
                    if not cur.rowcount and not await _one(
                        conn,
                        'SELECT 1 AS found FROM swarms.project_runs'
                        ' WHERE organization_id = %s AND run_id = %s'
                        ' AND project_id = %s',
                        (org_id, run['id'], row.project_id),
                    ):
                        selected, reason = False, 'active_project_run'
                else:
                    # The row lock of the delete orders it with the
                    # reservation of dispatch: one of the two wins.
                    await conn.execute(
                        'DELETE FROM swarms.project_runs'
                        ' WHERE organization_id = %s AND run_id = %s'
                        " AND project_id = %s AND state = 'pending'",
                        (org_id, run['id'], row.project_id),
                    )
                    if await _one(
                        conn,
                        'SELECT 1 AS found FROM swarms.project_runs'
                        ' WHERE organization_id = %s AND run_id = %s'
                        ' AND project_id = %s',
                        (org_id, run['id'], row.project_id),
                    ):
                        continue  # Dispatched: the selection stays.
                await conn.execute(
                    'INSERT INTO swarms.selections (organization_id,'
                    ' run_id, project_id, selected, reason, detail)'
                    ' VALUES (%s, %s, %s, %s, %s, %s)'
                    ' ON CONFLICT (organization_id, run_id, project_id)'
                    ' DO UPDATE SET selected = EXCLUDED.selected,'
                    ' reason = EXCLUDED.reason, detail = EXCLUDED.detail,'
                    ' recorded_at = NOW()',
                    (
                        org_id,
                        run['id'],
                        row.project_id,
                        selected,
                        reason,
                        row.detail,
                    ),
                )
            if done:
                await conn.execute(
                    'UPDATE swarms.runs SET selection_done_at ='
                    ' COALESCE(selection_done_at, NOW()), state = CASE'
                    " WHEN state = 'selecting' THEN 'running' ELSE state"
                    ' END, updated_at = NOW() WHERE id = %s',
                    (run['id'],),
                )
        return True

    async def selections(
        self, organization_id: str, run_id: uuid.UUID
    ) -> list[Row]:
        return await self._all(
            'SELECT project_id, selected, reason, detail, recorded_at'
            ' FROM swarms.selections WHERE organization_id = %s'
            ' AND run_id = %s ORDER BY project_id',
            (organization_id, run_id),
        )

    async def project_runs(
        self, organization_id: str, run_id: uuid.UUID
    ) -> list[Row]:
        """Return the project runs of a run with the short id, status,
        and cost of each ticket."""
        return await self._all(
            'SELECT p.*, t.short_id, t.status AS ticket_status,'
            ' t.outcome, t.outcome_reason, t.cost_total'
            ' FROM swarms.project_runs AS p LEFT JOIN tickets.tickets AS t'
            ' ON t.id = p.ticket_id WHERE p.organization_id = %s'
            ' AND p.run_id = %s ORDER BY p.project_slug, p.attempt',
            (organization_id, run_id),
        )

    async def progress(self, run_id: uuid.UUID) -> tuple[str, dict[str, int]]:
        """Return the state of one run and the ``counts`` of
        :meth:`totals`, with no cost: a workflow step polls them.

        One statement reads both, so they come from the same snapshot.
        """
        rows = await self._all(
            'SELECT r.state AS run_state, p.state, count(p.state) AS n'
            ' FROM swarms.runs AS r LEFT JOIN (SELECT DISTINCT ON'
            ' (project_id) state FROM swarms.project_runs WHERE'
            ' run_id = %s ORDER BY project_id, attempt DESC) AS p'
            ' ON TRUE WHERE r.id = %s GROUP BY r.state, p.state',
            (run_id, run_id),
        )
        if not rows:
            raise LookupError(f'No swarm run {run_id}')
        return str(rows[0]['run_state']), {
            row['state']: int(row['n']) for row in rows if row['state']
        }

    async def totals(self, run_ids: list[uuid.UUID]) -> dict[uuid.UUID, Row]:
        """Return the ``counts`` and the ``cost`` of each run.

        ``counts`` has the number of project runs in each state; a
        project with more attempts counts by its last attempt. ``cost``
        is the cost of the tickets of the project runs.
        """
        found: dict[uuid.UUID, Row] = {
            run_id: {'counts': {}, 'cost': decimal.Decimal(0)}
            for run_id in run_ids
        }
        for row in await self._all(
            'SELECT run_id, state, count(*) AS n FROM (SELECT DISTINCT ON'
            ' (run_id, project_id) run_id, state FROM swarms.project_runs'
            ' WHERE run_id = ANY(%s) ORDER BY run_id, project_id,'
            ' attempt DESC) AS p GROUP BY run_id, state',
            (run_ids,),
        ):
            found[row['run_id']]['counts'][row['state']] = int(row['n'])
        for row in await self._all(
            'SELECT p.run_id, sum(t.cost_total) AS cost'
            ' FROM swarms.project_runs AS p JOIN tickets.tickets AS t'
            ' ON t.id = p.ticket_id WHERE p.run_id = ANY(%s)'
            ' GROUP BY p.run_id',
            (run_ids,),
        ):
            found[row['run_id']]['cost'] = decimal.Decimal(row['cost'])
        return found

    async def dispatch(self, run: Row, org_limit: int) -> list[Row]:
        """Give places to pending project runs of ``run`` and make them
        ``active``; return them. The caller makes their tickets.

        The places are the free places of the run (its ``concurrency``)
        and of the organization (``org_limit``). The lock on the
        organization makes concurrent calls count one at a time. The
        row lock on the run orders the reservation with a pause or a
        cancel: when one commits first, no project run starts.
        """
        org_id = run['organization_id']
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                (f'swarms.dispatch:{org_id}',),
            )
            current = await _one(
                conn,
                'SELECT state, (options->>%s)::int AS concurrency,'
                ' (SELECT count(*) FROM swarms.project_runs WHERE'
                " organization_id = %s AND state = 'active') AS in_org,"
                ' (SELECT count(*) FROM swarms.project_runs WHERE'
                " run_id = %s AND state = 'active') AS in_run"
                ' FROM swarms.runs WHERE id = %s FOR UPDATE',
                ('concurrency', org_id, run['id'], run['id']),
            )
            if current is None or current['state'] not in DISPATCHING:
                return []
            places = min(
                (current['concurrency'] or 1) - current['in_run'],
                org_limit - current['in_org'],
            )
            if places <= 0:
                return []
            async with conn.cursor(row_factory=rows.dict_row) as cur:
                await cur.execute(
                    "UPDATE swarms.project_runs SET state = 'active',"
                    ' updated_at = NOW() WHERE id IN (SELECT id FROM'
                    ' swarms.project_runs WHERE run_id = %s AND state ='
                    " 'pending' ORDER BY created_at, project_slug LIMIT %s)"
                    ' RETURNING *',
                    (run['id'], places),
                )
                return await cur.fetchall()

    async def unticketed(self, run_id: uuid.UUID) -> list[Row]:
        """Return the active project runs that have no ticket yet: a
        dispatch that stopped before it made the ticket."""
        return await self._all(
            'SELECT * FROM swarms.project_runs WHERE run_id = %s AND state ='
            " 'active' AND ticket_id IS NULL",
            (run_id,),
        )

    async def set_ticket(
        self, project_run: Row, ticket_id: uuid.UUID
    ) -> str | None:
        """Link the ticket to its active project run. Return the run
        state, or ``None`` when the project run is no longer active (a
        cancel ended it): the caller then cancels the ticket.

        The share lock on the run conflicts with the update of a pause
        or a cancel, so the caller sees the state that a pause or a
        cancel after this link must handle (it finds the ticket).
        """
        async with self._pool.connection() as conn, conn.transaction():
            run = await _one(
                conn,
                'SELECT state FROM swarms.runs WHERE id = %s FOR SHARE',
                (project_run['run_id'],),
            )
            linked = await _one(
                conn,
                'UPDATE swarms.project_runs SET ticket_id = %s,'
                " updated_at = NOW() WHERE id = %s AND state = 'active'"
                ' RETURNING id',
                (ticket_id, project_run['id']),
            )
        if run is None or linked is None:
            return None
        return str(run['state'])

    async def end_project_run(
        self, project_run_id: uuid.UUID, state: str, result: Row | None
    ) -> Row | None:
        """End an open project run; return it, or ``None`` when it had
        ended."""
        async with self._pool.connection() as conn:
            return await _one(
                conn,
                'UPDATE swarms.project_runs SET state = %s, result = %s,'
                ' ended_at = NOW(), updated_at = NOW()'
                ' WHERE id = %s AND state = ANY(%s) RETURNING *',
                (
                    state,
                    None if result is None else pg_json.Jsonb(result),
                    project_run_id,
                    list(OPEN_STATES),
                ),
            )

    async def cancel_pending(self, run_id: uuid.UUID) -> list[Row]:
        """End the project runs of a run that no ticket runs as
        ``cancelled``: the pending ones, and the active ones whose
        ticket dispatch has not linked yet (:meth:`set_ticket` then
        finds them ended)."""
        return await self._all(
            "UPDATE swarms.project_runs SET state = 'cancelled',"
            ' ended_at = NOW(), updated_at = NOW()'
            " WHERE run_id = %s AND (state = 'pending' OR"
            " (state = 'active' AND ticket_id IS NULL)) RETURNING *",
            (run_id,),
        )

    async def open_tickets(self, run: Row) -> list[Row]:
        """Return the open tickets of a run (the planner and the active
        project runs), with ``status``."""
        return await self._all(
            'SELECT t.id, t.short_id, t.status FROM tickets.tickets AS t'
            ' WHERE t.organization_id = %s AND t.status <> %s AND (t.id = %s'
            ' OR t.id IN (SELECT ticket_id FROM swarms.project_runs'
            ' WHERE run_id = %s))',
            (
                run['organization_id'],
                'closed',
                run['planner_ticket_id'],
                run['id'],
            ),
        )

    async def retry_failed(self, run: Row) -> int:
        """Add a pending attempt for each project whose last attempt is
        in :data:`RETRY_STATES`, with its recorded branch heads, and
        open the run again. Return how many."""
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(
                conn, run['organization_id']
            )
            if not await _lock_run(conn, run['id'], ATTEMPT_STATES):
                return 0
            cur = await conn.execute(
                'INSERT INTO swarms.project_runs (id, organization_id,'
                ' run_id, swarm_id, project_id, project_slug, attempt,'
                ' branch_heads) SELECT gen_random_uuid(), organization_id,'
                ' run_id, swarm_id, project_id, project_slug, attempt + 1,'
                ' branch_heads FROM (SELECT DISTINCT ON (project_id) *'
                ' FROM swarms.project_runs WHERE run_id = %s'
                ' ORDER BY project_id, attempt DESC) AS last'
                ' WHERE state = ANY(%s) ON CONFLICT DO NOTHING',
                (run['id'], list(RETRY_STATES)),
            )
            added = cur.rowcount
            if added:
                await _reopen(conn, run['id'], ATTEMPT_STATES)
        return added

    async def project_run(
        self,
        organization_id: str,
        run_id: uuid.UUID,
        project_run_id: uuid.UUID,
    ) -> Row | None:
        return await self._one(
            'SELECT * FROM swarms.project_runs WHERE organization_id = %s'
            ' AND run_id = %s AND id = %s',
            (organization_id, run_id, project_run_id),
        )

    async def add_attempt(
        self, source: Row, mode: AttemptMode, resume: Row | None = None
    ) -> bool:
        """Add a pending attempt after ``source`` in ``mode`` and open
        its run again. A resume copies the resume point and the archive
        manifest of ``source``, and keeps the recorded branch heads; a
        followup re-run starts at ``resume`` from the remote heads.
        Return False when ``source`` is not the last attempt of its
        project, the swarm has an open project run for the project, the
        run is cancelled, failed, or paused, or a resume has no archive
        that has not expired."""
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(
                conn, source['organization_id']
            )
            if not await _lock_run(conn, source['run_id'], ATTEMPT_STATES):
                return False
            # An upload that replaces the archive of ``source`` waits for
            # this lock, then sees the new attempt and refuses
            # (:meth:`set_workspace`): it cannot delete the copied key.
            await conn.execute(
                'SELECT 1 FROM swarms.project_runs WHERE id = %s FOR UPDATE',
                (source['id'],),
            )
            cur = await conn.execute(
                'INSERT INTO swarms.project_runs (id, organization_id,'
                ' run_id, swarm_id, project_id, project_slug, attempt,'
                ' branch_heads, mode, resume_from, resume, archive) SELECT'
                ' gen_random_uuid(), organization_id, run_id, swarm_id,'
                ' project_id, project_slug, attempt + 1, CASE WHEN %(keep)s'
                " THEN branch_heads ELSE '{}'::jsonb END, %(mode)s, id,"
                " COALESCE(%(resume)s::jsonb, workspace -> 'resume'),"
                ' CASE WHEN %(keep)s THEN workspace END'
                ' FROM swarms.project_runs AS p WHERE id = %(id)s AND NOT'
                ' EXISTS (SELECT 1 FROM swarms.project_runs AS n WHERE'
                ' n.run_id = p.run_id AND n.project_id = p.project_id AND'
                ' n.attempt > p.attempt)'
                # A purge can clear the archive after the caller read it.
                " AND (NOT %(keep)s OR (workspace ->> 'expires_at')"
                '::timestamptz > NOW()) ON CONFLICT DO NOTHING',
                {
                    'keep': mode == 'resume',
                    'mode': mode,
                    'resume': resume and pg_json.Jsonb(resume),
                    'id': source['id'],
                },
            )
            if cur.rowcount:
                await _reopen(conn, source['run_id'], ATTEMPT_STATES)
            return bool(cur.rowcount)

    async def set_workspace(
        self, project_run_id: uuid.UUID, manifest: Row
    ) -> None:
        """Write the archive manifest of a project run, and record the
        storage key of the manifest that it replaced for the purge. The
        row lock makes sure that two concurrent uploads each record a
        different replaced key.

        Raises:
            LookupError: A later attempt of the project exists. A resume
                can have copied the current key, so it stays.
            ProjectRunGone: The swarm was deleted.

        """
        async with self._pool.connection() as conn, conn.transaction():
            found = await _one(
                conn,
                "SELECT organization_id, workspace ->> 'key' AS key"
                ' FROM swarms.project_runs WHERE id = %s FOR UPDATE',
                (project_run_id,),
            )
            if found is None:
                raise ProjectRunGone(str(project_run_id))
            # A statement of its own, after the lock: its snapshot then
            # has an attempt that committed while this write waited.
            if await _one(
                conn,
                'SELECT 1 AS found FROM swarms.project_runs AS p JOIN'
                ' swarms.project_runs AS n ON n.run_id = p.run_id AND'
                ' n.project_id = p.project_id AND n.attempt > p.attempt'
                ' WHERE p.id = %s LIMIT 1',
                (project_run_id,),
            ):
                raise LookupError(f'A later attempt replaced {project_run_id}')
            await conn.execute(
                'UPDATE swarms.project_runs SET workspace = %s,'
                ' updated_at = NOW() WHERE id = %s',
                (pg_json.Jsonb(manifest), project_run_id),
            )
            if found['key'] not in (None, manifest['key']):
                await _orphan(conn, found['organization_id'], [found['key']])

    async def orphan_archives(
        self, organization_id: str, keys: list[str]
    ) -> None:
        """Record archives that no manifest names, so that the purge
        deletes them."""
        async with self._pool.connection() as conn:
            await _orphan(conn, organization_id, keys)

    async def retry_orphans_later(self, keys: list[str]) -> None:
        """Mark orphaned archives whose delete failed, so that the next
        purge tries the others first."""
        async with self._pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.orphaned_archives SET last_attempt_at = NOW()'
                ' WHERE key = ANY(%s)',
                (keys,),
            )

    async def expired_workspaces(self, limit: int = 100) -> list[Row]:
        """Return the storage keys of expired archives and of orphaned
        archives (:meth:`orphan_archives`)."""
        return await self._all(
            "(SELECT workspace ->> 'key' AS key FROM swarms.project_runs"
            " WHERE workspace IS NOT NULL AND (workspace ->> 'expires_at')"
            '::timestamptz < NOW() LIMIT %s) UNION ALL'
            ' (SELECT key FROM swarms.orphaned_archives'
            ' ORDER BY last_attempt_at NULLS FIRST LIMIT %s)',
            (limit, limit),
        )

    async def clear_workspaces(self, keys: list[str]) -> None:
        """Clear the manifests and the orphan records of the archives
        ``keys``. A manifest that an upload replaced has another key,
        so it stays."""
        async with self._pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.project_runs SET workspace = NULL,'
                " updated_at = NOW() WHERE workspace ->> 'key' = ANY(%s)",
                (keys,),
            )
            await conn.execute(
                'DELETE FROM swarms.orphaned_archives WHERE key = ANY(%s)',
                (keys,),
            )

    async def finish_if_done(self, run_id: uuid.UUID) -> Row | None:
        """End a ``running`` run whose selection is done and whose
        project runs have all ended; return it, or ``None``.

        Lock the run row first. Then the ``NOT EXISTS`` check gets a
        snapshot that includes an attempt that :meth:`add_attempt`
        added under the same lock. In one statement, the check uses the
        snapshot from before the wait and misses that attempt."""
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                'SELECT 1 FROM swarms.runs WHERE id = %s FOR UPDATE',
                (run_id,),
            )
            return await _one(
                conn,
                "UPDATE swarms.runs SET state = 'finished', ended_at = NOW(),"
                " updated_at = NOW() WHERE id = %s AND state = 'running'"
                ' AND selection_done_at IS NOT NULL AND NOT EXISTS'
                ' (SELECT 1 FROM swarms.project_runs WHERE run_id = %s'
                ' AND state = ANY(%s)) RETURNING *',
                (run_id, run_id, list(OPEN_STATES)),
            )

    async def record_write(
        self, project_run: Row, write: Row, attempt: Row | None
    ) -> bool:
        """Record an external write, or the start of an action that can
        write, before the runner sends it. The ticket gets
        ``external_write_at`` too, so a lost runner does not queue it
        again (:func:`imbi.api.tickets.store.requeue_chain`).

        ``attempt`` has the ``chain_id``, ``attempt``, and ``runner_id``
        of the caller's agent token. Return ``False`` and record nothing
        when the ticket is closed, or that attempt is not the running
        attempt of the chain: a requeue came first, so the new attempt
        must not see a write that it did not make. The ticket row lock
        is the lock that ``requeue_chain`` takes.
        """
        async with self._pool.connection() as conn, conn.transaction():
            if not await _one(
                conn,
                'SELECT 1 AS found FROM tickets.tickets WHERE id = %s'
                " AND status <> 'closed' FOR UPDATE",
                (project_run['ticket_id'],),
            ):
                return False
            if attempt is not None and not await _one(
                conn,
                'SELECT 1 AS found FROM harness.chains'
                ' WHERE root_ticket_id = %(chain_id)s'
                ' AND attempt = %(attempt)s AND runner_id = %(runner_id)s'
                " AND state = 'running'",
                attempt,
            ):
                return False
            await conn.execute(
                'UPDATE swarms.project_runs SET external_write_at ='
                ' COALESCE(external_write_at, NOW()), external_writes ='
                ' external_writes || %s, updated_at = NOW() WHERE id = %s',
                (pg_json.Jsonb([write]), project_run['id']),
            )
            await conn.execute(
                'UPDATE tickets.tickets SET external_write_at ='
                ' COALESCE(external_write_at, NOW()) WHERE id = %s',
                (project_run['ticket_id'],),
            )
        return True

    async def set_branch_head(
        self,
        project_run_id: uuid.UUID,
        branch: str,
        head: str | None,
        by: typing.Literal['clone', 'push', 'delete'],
    ) -> None:
        """Record the head of a branch; ``None``: it does not exist.

        A ``clone`` record does not replace the head that a push or a
        delete recorded, in this attempt or in an earlier one (retry
        copies the heads), so the last pushed head stays the expected
        head.
        """
        async with self._pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.project_runs SET branch_heads ='
                ' branch_heads || %s, updated_at = NOW()'
                ' WHERE id = %s AND NOT (%s = %s AND'
                " COALESCE(branch_heads -> %s ->> 'by', 'clone') <> 'clone')",
                (
                    pg_json.Jsonb({branch: {'head': head, 'by': by}}),
                    project_run_id,
                    by,
                    'clone',
                    branch,
                ),
            )

    # --- Sources --------------------------------------------------------

    async def sources(self, organization_id: str) -> list[Row]:
        """Return the sources of the organization, by name, each with
        ``swarm_count``."""
        return await self._all(
            _SELECT_SOURCE + ' ORDER BY src.name, src.slug', (organization_id,)
        )

    async def source(self, organization_id: str, slug: str) -> Row | None:
        return await self._one(
            _SELECT_SOURCE + ' AND src.slug = %s', (organization_id, slug)
        )

    async def source_exists(
        self, organization_id: str, source_id: str
    ) -> bool:
        """Whether the source that ``swarms.origin`` names exists."""
        return bool(
            await self._one(
                'SELECT 1 AS found FROM swarms.swarm_sources'
                ' WHERE organization_id = %s AND id::text = %s',
                (organization_id, source_id),
            )
        )

    async def create_source(self, values: Row) -> Row:
        """Insert a source. ``values`` has the columns.

        Raises:
            psycopg.errors.UniqueViolation: The slug is in use.

        """
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(
                conn, values['organization_id']
            )
            row = await _one(
                conn,
                'INSERT INTO swarms.swarm_sources (id, organization_id, slug,'
                ' name, repository_url, ref, path, owner_team_id, agent_id,'
                ' created_by) VALUES (%(id)s, %(organization_id)s, %(slug)s,'
                ' %(name)s, %(repository_url)s, %(ref)s, %(path)s,'
                ' %(owner_team_id)s, %(agent_id)s, %(created_by)s)'
                ' RETURNING *, 0 AS swarm_count',
                values,
            )
        if row is None:  # pragma: no cover - RETURNING
            raise RuntimeError('source insert returned no row')
        return row

    async def delete_source(self, organization_id: str, slug: str) -> bool:
        """Delete a source. Its swarms stay, read-only."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                'DELETE FROM swarms.swarm_sources WHERE organization_id = %s'
                ' AND slug = %s',
                (organization_id, slug),
            )
            return bool(cur.rowcount)

    async def source_swarms(
        self, organization_id: str, source_id: uuid.UUID
    ) -> list[Row]:
        """Return the slug and name of each swarm of a source."""
        return await self._all(
            'SELECT slug, name FROM swarms.swarms WHERE organization_id = %s'
            ' AND origin = %s ORDER BY slug',
            (organization_id, str(source_id)),
        )

    async def locked_source(
        self, conn: Conn, source_id: uuid.UUID
    ) -> Row | None:
        """Read a source on the connection of :meth:`source_lock`."""
        return await _one(
            conn,
            'SELECT * FROM swarms.swarm_sources WHERE id = %s',
            (source_id,),
        )

    async def set_source_sync(
        self, conn: Conn, source_id: uuid.UUID, changes: Row
    ) -> None:
        """Record a sync attempt on the connection of
        :meth:`source_lock`. ``changes`` has ``sync_error``, and on
        success ``head_sha``, ``directories``, and
        ``allowed_marketplaces``."""
        ok = changes.get('sync_error') is None
        await conn.execute(
            'UPDATE swarms.swarm_sources SET attempted_at = NOW(),'
            ' sync_error = %s, head_sha = CASE WHEN %s THEN %s ELSE'
            ' head_sha END, directories = CASE WHEN %s THEN %s ELSE'
            ' directories END, allowed_marketplaces = CASE WHEN %s THEN'
            ' %s ELSE allowed_marketplaces END, synced_at = CASE WHEN %s'
            ' THEN NOW() ELSE synced_at END, updated_at = NOW()'
            ' WHERE id = %s',
            (
                changes.get('sync_error'),
                ok,
                changes.get('head_sha'),
                ok,
                pg_json.Jsonb(changes.get('directories', [])),
                ok,
                pg_json.Jsonb(changes.get('allowed_marketplaces')),
                ok,
                source_id,
            ),
        )

    @contextlib.asynccontextmanager
    async def source_lock(
        self, source_id: uuid.UUID, wait: bool = True
    ) -> abc.AsyncIterator[Conn | None]:
        """Hold the lock of a source while the block runs: wait while
        another sync of the source, in any imbi-api replica, holds it.

        Yield the connection that holds the lock, in its transaction.
        The sync reads and writes on it, so a sync holds one pool
        connection, and a waiter holds none between its tries. With
        ``wait`` false, yield ``None`` when another sync holds the lock.
        """
        # ponytail: polls the lock; use LISTEN/NOTIFY if waits get long.
        while True:
            async with self._pool.connection() as conn, conn.transaction():
                cur = await conn.execute(
                    'SELECT pg_try_advisory_xact_lock('
                    'hashtextextended(%s, 0))',
                    (f'swarms.source:{source_id}',),
                )
                locked = await cur.fetchone()
                if locked and locked[0]:
                    yield conn
                    return
            if not wait:
                yield None
                return
            await asyncio.sleep(_LOCK_POLL_SECONDS)

    async def claim_due_source(self, seconds: float) -> Row | None:
        """Claim one source, in any organization, with no sync attempt
        in the last ``seconds``: set ``attempted_at`` and return it. A
        row that another replica claims at the same time is skipped."""
        return await self._one(
            'UPDATE swarms.swarm_sources SET attempted_at = NOW()'
            ' WHERE id = (SELECT id FROM swarms.swarm_sources'
            ' WHERE attempted_at IS NULL OR attempted_at < NOW()'
            ' - make_interval(secs => %s) ORDER BY attempted_at'
            ' NULLS FIRST LIMIT 1 FOR UPDATE SKIP LOCKED)'
            ' RETURNING *',
            (seconds,),
        )

    async def release_source(self, claim: Row, seconds: float) -> None:
        """Move the ``attempted_at`` of a claim of
        :meth:`claim_due_source` back by ``seconds``, for a claim that
        started no sync. A sync attempt since the claim keeps its time.
        """
        async with self._pool.connection() as conn:
            await conn.execute(
                'UPDATE swarms.swarm_sources SET attempted_at ='
                ' attempted_at - make_interval(secs => %s)'
                ' WHERE id = %s AND attempted_at = %s',
                (seconds, claim['id'], claim['attempted_at']),
            )

    async def save_sourced(
        self, conn: Conn, source: Row, slug: str, version: Version, git: Row
    ) -> tuple[
        typing.Literal['new', 'unchanged', 'slug_in_use', 'source_gone'],
        int | None,
    ]:
        """Write a draft of the swarm ``slug`` of a source when the git
        tree of its directory changed; make the swarm on the first sync.

        ``git`` has ``url``, ``commit_sha``, ``path``, ``tree_sha``, and
        ``size`` (the bytes of the definition and of the files in git).
        A draft of an earlier commit that no one activated is retired, so
        each draft number stays one commit. Return the result and the
        number of the newest version. ``source_gone``: the source was
        removed during the sync, and nothing was written. It writes on
        ``conn``, the connection of :meth:`source_lock`, so the drafts
        of a sync commit with its checkpoint, or not at all.
        """
        org_id = source['organization_id']
        name = str(version.definition.get('name') or slug)[:200]
        description = str(version.definition.get('description') or '')[:4000]
        await relational.lock_organization_shared(conn, org_id)
        await conn.execute(
            'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
            (f'swarms.sourced:{org_id}:{slug}',),
        )
        # The share lock holds off delete_source until this commits.
        if not await _one(
            conn,
            'SELECT 1 AS found FROM swarms.swarm_sources'
            ' WHERE id = %s FOR SHARE',
            (source['id'],),
        ):
            return 'source_gone', None
        # Lock the swarm before its draft, in the order of activate.
        swarm = await _one(
            conn,
            'SELECT id, origin FROM swarms.swarms'
            ' WHERE organization_id = %s AND slug = %s FOR UPDATE',
            (org_id, slug),
        )
        if swarm is None:
            # An editable swarm can take the slug after the SELECT:
            # it does not take the slug lock.
            swarm = await _one(
                conn,
                'INSERT INTO swarms.swarms (id, organization_id, slug,'
                ' name, description, owner_team_id, agent_id, origin,'
                ' created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)'
                ' ON CONFLICT (organization_id, slug) DO NOTHING'
                ' RETURNING id, origin',
                (
                    uuid.uuid4(),
                    org_id,
                    slug,
                    name,
                    description,
                    source['owner_team_id'],
                    source['agent_id'],
                    str(source['id']),
                    version.author,
                ),
            )
            if swarm is None:
                return 'slug_in_use', None
        elif swarm['origin'] != str(source['id']):
            return 'slug_in_use', None
        last = await _one(
            conn,
            'SELECT version, source_tree_sha FROM swarms.swarm_versions'
            ' WHERE organization_id = %s AND swarm_id = %s'
            ' ORDER BY version DESC LIMIT 1',
            (org_id, swarm['id']),
        )
        if last is not None and last['source_tree_sha'] == git['tree_sha']:
            return 'unchanged', last['version']
        number = (last['version'] if last else 0) + 1
        await conn.execute(
            "UPDATE swarms.swarm_versions SET state = 'retired',"
            ' updated_at = NOW() WHERE organization_id = %s'
            " AND swarm_id = %s AND state = 'draft'",
            (org_id, swarm['id']),
        )
        await conn.execute(
            'INSERT INTO swarms.swarm_versions (organization_id,'
            ' swarm_id, version, definition, size, created_by,'
            ' source_url, source_commit_sha, source_path,'
            ' source_tree_sha) VALUES (%s, %s, %s, %s, %s, %s, %s, %s,'
            ' %s, %s)',
            (
                org_id,
                swarm['id'],
                number,
                pg_json.Jsonb(version.definition),
                git['size'],
                version.author,
                git['url'],
                git['commit_sha'],
                git['path'],
                git['tree_sha'],
            ),
        )
        await conn.execute(
            'UPDATE swarms.swarms SET name = %s, description = %s,'
            ' updated_at = NOW() WHERE id = %s',
            (name, description, swarm['id']),
        )
        return 'new', number


#: A source with the number of its swarms.
_SELECT_SOURCE: typing.LiteralString = (
    'SELECT src.*, (SELECT count(*) FROM swarms.swarms AS s'
    ' WHERE s.organization_id = src.organization_id'
    ' AND s.origin = src.id::text) AS swarm_count'
    ' FROM swarms.swarm_sources AS src WHERE src.organization_id = %s'
)

#: A swarm with its draft version number.
_SELECT_SWARM: typing.LiteralString = (
    'SELECT s.*, (SELECT v.version FROM swarms.swarm_versions AS v'
    ' WHERE v.organization_id = s.organization_id AND v.swarm_id = s.id'
    " AND v.state = 'draft') AS draft_version"
    ' FROM swarms.swarms AS s WHERE s.organization_id = %s'
)


async def _has_open_runs(
    conn: Conn, organization_id: str, swarm_id: uuid.UUID
) -> bool:
    return bool(
        await _one(
            conn,
            'SELECT 1 AS found FROM swarms.runs WHERE organization_id = %s'
            ' AND swarm_id = %s AND NOT (state = ANY(%s)) LIMIT 1',
            (organization_id, swarm_id, list(RUN_END_STATES)),
        )
    )


async def _lock_run(
    conn: Conn, run_id: uuid.UUID, states: abc.Sequence[str]
) -> bool:
    """Lock the run row; return ``False`` when the run is not in
    ``states``. A cancel or a failure that commits first wins."""
    return bool(
        await _one(
            conn,
            'SELECT 1 AS found FROM swarms.runs WHERE id = %s'
            ' AND state = ANY(%s) FOR UPDATE',
            (run_id, list(states)),
        )
    )


async def _reopen(
    conn: Conn, run_id: uuid.UUID, from_states: abc.Sequence[str]
) -> Row | None:
    """Open a run in ``from_states``: ``running`` when its selection is
    done, else ``selecting``. The state comes from the row at the
    update. Return the run, or ``None`` when it was not in them."""
    return await _one(
        conn,
        'UPDATE swarms.runs SET state = CASE WHEN'
        " selection_done_at IS NULL THEN 'selecting' ELSE"
        " 'running' END, reason = NULL, ended_at = NULL,"
        ' updated_at = NOW() WHERE id = %s AND state = ANY(%s)'
        ' RETURNING *',
        (run_id, list(from_states)),
    )


async def _orphan(conn: Conn, organization_id: str, keys: list[str]) -> None:
    """Record archives that no manifest names (``orphaned_archives``)."""
    if keys:
        await conn.execute(
            'INSERT INTO swarms.orphaned_archives (key, organization_id)'
            ' SELECT unnest(%s::text[]), %s ON CONFLICT DO NOTHING',
            (keys, organization_id),
        )


async def _one(
    conn: Conn,
    query: typing.LiteralString,
    params: abc.Sequence[typing.Any] | abc.Mapping[str, typing.Any],
) -> Row | None:
    async with conn.cursor(row_factory=rows.dict_row) as cur:
        await cur.execute(query, params)
        return await cur.fetchone()


async def _write_draft(
    conn: Conn,
    organization_id: str,
    swarm_id: uuid.UUID,
    number: int,
    version: Version,
) -> None:
    """Write the draft ``number`` and replace its files."""
    await conn.execute(
        'INSERT INTO swarms.swarm_versions (organization_id, swarm_id,'
        ' version, definition, size, created_by) VALUES'
        ' (%s, %s, %s, %s, %s, %s) ON CONFLICT (organization_id, swarm_id,'
        ' version) DO UPDATE SET definition = EXCLUDED.definition,'
        ' size = EXCLUDED.size, created_by = EXCLUDED.created_by,'
        " updated_at = NOW() WHERE swarm_versions.state = 'draft'",
        (
            organization_id,
            swarm_id,
            number,
            pg_json.Jsonb(version.definition),
            version.size,
            version.author,
        ),
    )
    await conn.execute(
        'DELETE FROM swarms.swarm_files WHERE organization_id = %s'
        ' AND swarm_id = %s AND version = %s',
        (organization_id, swarm_id, number),
    )
    if version.files:
        async with conn.cursor() as cur:
            await cur.executemany(
                'INSERT INTO swarms.swarm_files (organization_id, swarm_id,'
                ' version, path, content, hash)'
                ' VALUES (%s, %s, %s, %s, %s, %s)',
                [
                    (
                        organization_id,
                        swarm_id,
                        number,
                        path,
                        content,
                        hashlib.sha256(content.encode()).hexdigest(),
                    )
                    for path, content in sorted(version.files.items())
                ],
            )

"""Postgres repository for workflow definitions (ADR 0021).

A workflow row and its versions change in one transaction. The
``UPDATE`` of a save locks the workflow row, so concurrent saves get
consecutive version numbers.
"""

import dataclasses
import typing
import uuid
from collections import abc

import psycopg
import psycopg_pool
from psycopg import rows
from psycopg.types import json as pg_json

from imbi.common import relational
from imbi.common.workflows import runtime
from imbi.common.workflows.registry import (
    create_ticket,
    model_decision,
    ticket_state_changed,
    update_ticket,
)

type Pool = psycopg_pool.AsyncConnectionPool[
    psycopg.AsyncConnection[typing.Any]
]
type Row = dict[str, typing.Any]
#: A callback that runs on the connection of a save or a delete.
type OnWrite = abc.Callable[
    [psycopg.AsyncConnection[typing.Any]], abc.Awaitable[None]
]

SCHEMA = 'workflows'

#: A workflow with its latest version and the graph of its active
#: version.
_SELECT = (
    'SELECT w.*, v.graph, v.settings, v.validation,'
    ' v.created_by AS version_created_by,'
    ' v.created_at AS version_created_at,'
    ' a.graph AS active_graph'
    ' FROM workflows.workflows AS w'
    ' JOIN workflows.workflow_versions AS v'
    ' ON v.workflow_id = w.id AND v.version = w.latest_version'
    ' LEFT JOIN workflows.workflow_versions AS a'
    ' ON a.workflow_id = w.id AND a.version = w.active_version'
    ' WHERE w.organization_id = %s'
)

_INSERT_VERSION = (
    'INSERT INTO workflows.workflow_versions'
    ' (workflow_id, version, graph, settings, validation, created_by)'
    ' VALUES (%s, %s, %s, %s, %s, %s)'
)


@dataclasses.dataclass(frozen=True)
class Definition:
    """The values that a create or a save writes."""

    name: str
    description: str
    owner_team_id: str
    graph: dict[str, typing.Any]
    settings: dict[str, typing.Any]
    validation: dict[str, typing.Any]
    author: str
    #: The ids of the org tags that label the workflow.
    tag_ids: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True)
class Trigger:
    """A schedule or webhook trigger of the version that activates."""

    node_id: str
    type: str
    params: dict[str, typing.Any]


class WorkflowStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def _one(
        self, query: str, params: tuple[typing.Any, ...]
    ) -> Row | None:
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cur,
        ):
            await cur.execute(query, params)  # pyright: ignore[reportArgumentType]
            return await cur.fetchone()

    async def _all(
        self, query: str, params: tuple[typing.Any, ...]
    ) -> list[Row]:
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cur,
        ):
            await cur.execute(query, params)  # pyright: ignore[reportArgumentType]
            return await cur.fetchall()

    async def list_all(self, organization_id: str) -> list[Row]:
        """Return the workflows of the organization, by name."""
        return await self._all(
            _SELECT + ' ORDER BY w.name, w.slug', (organization_id,)
        )

    async def starred(self, organization_id: str, email: str) -> set[str]:
        """Return the slugs of the workflows that the person starred."""
        found = await self._all(
            'SELECT w.slug FROM workflows.workflow_stars AS s'
            ' JOIN workflows.workflows AS w ON w.id = s.workflow_id'
            ' WHERE w.organization_id = %s AND s.email = %s',
            (organization_id, email),
        )
        return {str(r['slug']) for r in found}

    async def star(self, organization_id: str, slug: str, email: str) -> bool:
        """Star the workflow for the person. Idempotent.

        Returns ``False`` when the organization has no such workflow.
        """
        row = await self._one(
            'WITH w AS (SELECT id FROM workflows.workflows'
            ' WHERE organization_id = %s AND slug = %s),'
            ' ins AS (INSERT INTO workflows.workflow_stars'
            ' (workflow_id, email) SELECT id, %s FROM w'
            ' ON CONFLICT DO NOTHING)'
            ' SELECT COUNT(*) AS n FROM w',
            (organization_id, slug, email),
        )
        return bool(row and row['n'])

    async def unstar(
        self, organization_id: str, slug: str, email: str
    ) -> None:
        """Remove the person's star from the workflow. Idempotent."""
        async with self._pool.connection() as conn:
            await conn.execute(
                'DELETE FROM workflows.workflow_stars AS s'
                ' USING workflows.workflows AS w'
                ' WHERE s.workflow_id = w.id AND w.organization_id = %s'
                ' AND w.slug = %s AND s.email = %s',
                (organization_id, slug, email),
            )

    async def owner_teams(
        self, organization_id: str, workflow_ids: abc.Iterable[str]
    ) -> dict[str, str]:
        """Return ``{id: owner team id}`` for the workflows of the
        organization with these ids. Another id is not in the result."""
        found = await self._all(
            'SELECT id::text AS id, owner_team_id FROM workflows.workflows'
            ' WHERE organization_id = %s AND id::text = ANY(%s)',
            (organization_id, sorted(set(workflow_ids))),
        )
        return {row['id']: row['owner_team_id'] for row in found}

    async def get(self, organization_id: str, slug: str) -> Row | None:
        return await self._one(
            _SELECT + ' AND w.slug = %s', (organization_id, slug)
        )

    async def create(
        self,
        organization_id: str,
        slug: str,
        definition: Definition,
        on_created: OnWrite | None = None,
    ) -> None:
        """Write a workflow and its version 1.

        ``on_created`` runs before the commit, under the shared lock on
        the organization. It gets the connection of the create. When it
        raises, the create is rolled back.

        Raises:
            psycopg.errors.UniqueViolation: The slug is in use.

        """
        workflow_id = uuid.uuid4()
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, organization_id)
            await conn.execute(
                'INSERT INTO workflows.workflows (id, organization_id,'
                ' slug, name, description, owner_team_id, tag_ids,'
                ' created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
                (
                    workflow_id,
                    organization_id,
                    slug,
                    definition.name,
                    definition.description,
                    definition.owner_team_id,
                    definition.tag_ids,
                    definition.author,
                ),
            )
            await conn.execute(
                _INSERT_VERSION, _version_values(workflow_id, 1, definition)
            )
            if on_created is not None:
                await on_created(conn)

    async def save(
        self,
        organization_id: str,
        slug: str,
        definition: Definition,
        owner_team_id: str,
        on_saved: OnWrite | None = None,
    ) -> bool:
        """Write a new version.

        ``owner_team_id`` is the owner team that the caller checked. The
        save changes nothing and returns ``False`` when there is no
        workflow, or when its owner team is no longer that team.

        ``on_saved`` runs before the commit, while the save holds the
        row lock of the workflow, so that a second save waits for it.
        It gets the connection of the save, so its writes commit or roll
        back with the save. When it raises, the save is rolled back. The
        save also holds the shared lock on the organization, so an
        organization rename (which moves the prompt references) does not
        run during it.
        """
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, organization_id)
            cur = await conn.execute(
                'UPDATE workflows.workflows SET name = %s,'
                ' description = %s, owner_team_id = %s, tag_ids = %s,'
                ' latest_version = latest_version + 1, updated_at = NOW()'
                ' WHERE organization_id = %s AND slug = %s'
                ' AND owner_team_id = %s'
                ' RETURNING id, latest_version',
                (
                    definition.name,
                    definition.description,
                    definition.owner_team_id,
                    definition.tag_ids,
                    organization_id,
                    slug,
                    owner_team_id,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                return False
            await conn.execute(
                _INSERT_VERSION, _version_values(row[0], row[1], definition)
            )
            if on_saved is not None:
                await on_saved(conn)
        return True

    async def delete(
        self,
        organization_id: str,
        slug: str,
        on_deleted: OnWrite | None = None,
        owner_team_id: str | None = None,
    ) -> typing.Literal['deleted', 'missing', 'open_runs', 'owner_changed']:
        """Delete a workflow that has no open runs.

        With ``owner_team_id`` (the owner team that the caller checked),
        the delete changes nothing and returns ``owner_changed`` when
        the owner team of the workflow is no longer that team.

        The ``FOR UPDATE`` lock waits for a run that is being written
        (it holds ``FOR SHARE``), and the open-run check runs after it,
        so no run can be written between the check and the delete. The
        trigger bindings are marked ``removed`` for the reconciler.

        ``on_deleted`` runs before the commit, on the connection of the
        delete. A create of the same slug waits for the commit, so it
        cannot run in between. When it raises, the delete is rolled
        back. The delete holds the shared lock on the organization, so
        an organization rename does not run during it.
        """
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, organization_id)
            cur = await conn.execute(
                'SELECT id, owner_team_id FROM workflows.workflows'
                ' WHERE organization_id = %s AND slug = %s FOR UPDATE',
                (organization_id, slug),
            )
            row = await cur.fetchone()
            if row is None:
                return 'missing'
            if owner_team_id is not None and row[1] != owner_team_id:
                return 'owner_changed'
            cur = await conn.execute(
                'SELECT 1 FROM workflow_runtime.runs'
                ' WHERE workflow_id = %s AND NOT (status = ANY(%s)) LIMIT 1',
                (row[0], list(runtime.CLOSED)),
            )
            if await cur.fetchone() is not None:
                return 'open_runs'
            await conn.execute(
                'DELETE FROM workflows.workflows WHERE id = %s', (row[0],)
            )
            await conn.execute(
                'UPDATE workflows.trigger_bindings SET removed = TRUE,'
                " sync_state = 'pending', updated_at = NOW()"
                ' WHERE workflow_id = %s',
                (row[0],),
            )
            await conn.execute(f'NOTIFY {runtime.BINDINGS_CHANNEL}')
            if on_deleted is not None:
                await on_deleted(conn)
            return 'deleted'

    async def versions(self, organization_id: str, slug: str) -> list[Row]:
        """Return the versions of a workflow, newest first."""
        return await self._all(
            'SELECT v.* FROM workflows.workflow_versions AS v'
            ' JOIN workflows.workflows AS w ON w.id = v.workflow_id'
            ' WHERE w.organization_id = %s AND w.slug = %s'
            ' ORDER BY v.version DESC',
            (organization_id, slug),
        )

    async def version(
        self, organization_id: str, slug: str, version: int
    ) -> Row | None:
        return await self._one(
            'SELECT v.* FROM workflows.workflow_versions AS v'
            ' JOIN workflows.workflows AS w ON w.id = v.workflow_id'
            ' WHERE w.organization_id = %s AND w.slug = %s'
            ' AND v.version = %s',
            (organization_id, slug, version),
        )

    async def activate(
        self,
        organization_id: str,
        slug: str,
        version: int,
        email: str,
        triggers: list[Trigger],
        *,
        workflow_id: str | None = None,
        owner_team_id: str | None = None,
    ) -> bool:
        """Make ``version`` active and write the desired trigger bindings.

        Postgres only (ADR 0021, Triggers): one binding per trigger of
        the version, enabled, and the bindings of triggers that the
        version does not have marked ``removed``. The reconciler in
        imbi-workflows then writes the scheduler and the gateway.

        With ``workflow_id``, only the workflow with that id is
        activated, not one created again under the slug. With
        ``owner_team_id``, the workflow is activated only while that
        team still owns it. Returns whether it was activated.
        """
        async with self._pool.connection() as conn, conn.transaction():
            await relational.lock_organization_shared(conn, organization_id)
            cur = await conn.execute(
                "UPDATE workflows.workflows SET status = 'active',"
                ' active_version = %s, activated_by = %s,'
                ' activated_at = NOW(), updated_at = NOW()'
                ' WHERE organization_id = %s AND slug = %s'
                ' AND (%s::text IS NULL OR id::text = %s)'
                ' AND (%s::text IS NULL OR owner_team_id = %s)'
                ' RETURNING id',
                (
                    version,
                    email,
                    organization_id,
                    slug,
                    workflow_id,
                    workflow_id,
                    owner_team_id,
                    owner_team_id,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                return False
            for trigger in triggers:
                await conn.execute(
                    'INSERT INTO workflows.trigger_bindings (id,'
                    ' workflow_id, organization_id, node_id, type, params)'
                    ' VALUES (%s, %s, %s, %s, %s, %s)'
                    ' ON CONFLICT (workflow_id, node_id, type) DO UPDATE'
                    ' SET params = EXCLUDED.params, enabled = TRUE,'
                    " removed = FALSE, sync_state = 'pending',"
                    ' updated_at = NOW()',
                    (
                        uuid.uuid4(),
                        row[0],
                        organization_id,
                        trigger.node_id,
                        trigger.type,
                        pg_json.Jsonb(trigger.params),
                    ),
                )
            await conn.execute(
                'UPDATE workflows.trigger_bindings SET removed = TRUE,'
                " sync_state = 'pending', updated_at = NOW()"
                " WHERE workflow_id = %s AND NOT (node_id || ':' || type"
                ' = ANY(%s))',
                (row[0], [f'{t.node_id}:{t.type}' for t in triggers]),
            )
            await conn.execute(f'NOTIFY {runtime.BINDINGS_CHANNEL}')
        return True

    async def pause(self, organization_id: str, slug: str) -> None:
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "UPDATE workflows.workflows SET status = 'paused',"
                ' updated_at = NOW()'
                ' WHERE organization_id = %s AND slug = %s RETURNING id',
                (organization_id, slug),
            )
            row = await cur.fetchone()
            if row is not None:
                await runtime.pause_bindings(conn, row[0])

    async def bindings(self, workflow_id: uuid.UUID) -> list[Row]:
        """Return the trigger bindings of a workflow, by node id."""
        return await self._all(
            'SELECT * FROM workflows.trigger_bindings'
            ' WHERE workflow_id = %s AND NOT removed ORDER BY node_id',
            (workflow_id,),
        )

    async def active_bindings(
        self, organization_id: str, trigger_types: typing.Sequence[str]
    ) -> list[Row]:
        """Return the enabled bindings of the trigger types of the active
        workflows of an org, with the settings of the active version."""
        return await self._all(
            'SELECT b.node_id, b.type, b.params, w.id AS workflow_id,'
            ' w.active_version, w.activated_by, w.activated_at, v.settings'
            ' FROM workflows.trigger_bindings AS b'
            ' JOIN workflows.workflows AS w ON w.id = b.workflow_id'
            ' JOIN workflows.workflow_versions AS v'
            '   ON v.workflow_id = w.id AND v.version = w.active_version'
            ' WHERE b.organization_id = %s AND b.type = ANY(%s)'
            " AND b.enabled AND NOT b.removed AND w.status = 'active'",
            (organization_id, list(trigger_types)),
        )

    async def agent_references(
        self, organization_id: str, agent_id: str
    ) -> int:
        """Return how many workflows use the agent.

        A workflow uses the agent when an agent step, a
        ``create_ticket`` step, a ``ticket_state_changed`` trigger, or
        the hand-off of an ``update_ticket`` step names it in its
        latest or active version, or in the pinned version of a run
        that is not closed. Other versions cannot run.
        """
        row = await self._one(
            'SELECT COUNT(DISTINCT w.id) AS n FROM workflows.workflows AS w'
            ' JOIN workflows.workflow_versions AS v ON v.workflow_id = w.id'
            ' WHERE w.organization_id = %s'
            ' AND (v.version IN (w.latest_version, w.active_version)'
            ' OR EXISTS (SELECT 1 FROM workflow_runtime.runs AS r'
            ' WHERE r.workflow_id = w.id AND r.version = v.version'
            ' AND NOT (r.status = ANY(%s))))'
            ' AND EXISTS (SELECT 1'
            " FROM jsonb_array_elements(v.graph->'nodes') AS n"
            " WHERE (n->>'type' = ANY(%s)"
            " AND n->'params'->>'agent_id' = %s)"
            " OR (n->>'type' = %s"
            " AND n->'params'->'hand_off'->>'agent_id' = %s))",
            (
                organization_id,
                list(runtime.CLOSED),
                ['agent', ticket_state_changed.TYPE, create_ticket.STEP.type],
                agent_id,
                update_ticket.STEP.type,
                agent_id,
            ),
        )
        return int(row['n']) if row else 0

    async def model_references(
        self, organization_id: str, names: abc.Sequence[str]
    ) -> list[str]:
        """Return the slugs of the workflows that use an AI model.

        ``names`` are the id and the slug of the model: a
        ``model_decision`` step names its model by either. The versions
        checked are the ones :meth:`agent_references` checks.
        """
        rows = await self._all(
            'SELECT DISTINCT w.slug FROM workflows.workflows AS w'
            ' JOIN workflows.workflow_versions AS v ON v.workflow_id = w.id'
            ' WHERE w.organization_id = %s'
            ' AND (v.version IN (w.latest_version, w.active_version)'
            ' OR EXISTS (SELECT 1 FROM workflow_runtime.runs AS r'
            ' WHERE r.workflow_id = w.id AND r.version = v.version'
            ' AND NOT (r.status = ANY(%s))))'
            ' AND EXISTS (SELECT 1'
            " FROM jsonb_array_elements(v.graph->'nodes') AS n"
            " WHERE n->>'type' = %s"
            " AND n->'params'->>'model_id' = ANY(%s))"
            ' ORDER BY w.slug',
            (
                organization_id,
                list(runtime.CLOSED),
                model_decision.STEP.type,
                list(names),
            ),
        )
        return [str(row['slug']) for row in rows]


def agent_ids(graph: dict[str, typing.Any]) -> list[str]:
    """Return the agent ids of the agent steps in a version's graph."""
    found: list[str] = []
    for node in graph.get('nodes', []):
        agent_id = node.get('params', {}).get('agent_id')
        if node.get('type') == 'agent' and agent_id not in (None, *found):
            found.append(str(agent_id))
    return found


def _version_values(
    workflow_id: uuid.UUID, version: int, definition: Definition
) -> tuple[typing.Any, ...]:
    return (
        workflow_id,
        version,
        pg_json.Jsonb(definition.graph),
        pg_json.Jsonb(definition.settings),
        pg_json.Jsonb(definition.validation),
        definition.author,
    )

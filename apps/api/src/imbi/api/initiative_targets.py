"""The target of an initiative and its coverage (PRD K1 to K3).

A target names the projects that an initiative covers: the projects of
some project types, or a list of projects. Archived projects are not
covered. A covered project is ``done`` when a ticket of the initiative
for it closed as done and none is open. A target that repeats counts only
the tickets of the current cycle.
"""

import datetime
import typing
import uuid

from psycopg import rows

from imbi.api.tickets import store as ticket_store
from imbi.common import graph

type Row = dict[str, typing.Any]

State = typing.Literal['done', 'open', 'closed', 'none']

_BY_TYPE: typing.LiteralString = """
MATCH (pt:ProjectType)-[:BELONGS_TO]->(o:Organization {{id: {org_id}}})
WHERE pt.slug IN {project_types}
MATCH (pt)<-[:TYPE]-(p:Project)-[:OWNED_BY]->(:Team)-[:BELONGS_TO]->(o)
WHERE coalesce(p.archived, false) = false
RETURN p.id AS id, p.slug AS slug, p.name AS name, pt.slug AS type
"""

_BY_IDS: typing.LiteralString = """
MATCH (p:Project)-[:OWNED_BY]->(:Team)
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
WHERE p.id IN {project_ids} AND coalesce(p.archived, false) = false
OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)
RETURN p.id AS id, p.slug AS slug, p.name AS name, pt.slug AS type
"""

# Hidden tickets are the PM agent's own work, not work on a project.
_TICKETS: typing.LiteralString = (
    'SELECT tp.project_id,'
    " bool_or(t.status <> 'closed') AS open,"
    " bool_or(t.status = 'closed' AND t.outcome = ANY(%s)) AS done"
    ' FROM tickets.ticket_projects AS tp JOIN tickets.tickets AS t'
    ' ON t.organization_id = tp.organization_id AND t.id = tp.ticket_id'
    ' WHERE tp.organization_id = %s AND t.initiative_id = %s'
    ' AND NOT t.hidden'
    # By close time: a create can commit after the cycle advance, with an
    # earlier created_at. All other tickets of earlier cycles closed before.
    " AND (%s::timestamptz IS NULL OR t.status <> 'closed'"
    ' OR t.closed_at >= %s)'
    ' GROUP BY tp.project_id'
)


async def projects(db: graph.Graph, org_id: str, target: Row) -> list[Row]:
    """The projects that ``target`` covers, each with one ``type``. In
    the order of the project types of the target, then by name."""
    types: list[str] = target.get('project_types') or []
    if types:
        query = _BY_TYPE
        params = {'org_id': org_id, 'project_types': types}
    else:
        query = _BY_IDS
        params = {'org_id': org_id, 'project_ids': target['project_ids']}
    rank = {slug: at for at, slug in enumerate(types)}

    def type_order(project: Row) -> tuple[int, str]:
        kind = project['type'] or ''
        return rank.get(kind, len(rank)), kind

    found: dict[str, Row] = {}
    for row in await db.execute(query, params, ['id', 'slug', 'name', 'type']):
        project = {k: graph.parse_agtype(v) for k, v in row.items()}
        # A project of two types counts as its first one.
        other = found.get(str(project['id']))
        if other is None or type_order(project) < type_order(other):
            found[str(project['id'])] = project
    # In Python: AGE loses an ORDER BY in a WITH.
    return sorted(
        found.values(),
        key=lambda p: (
            rank.get(p['type'], len(rank)),
            str(p['name']).strip().casefold(),
            str(p['id']),
        ),
    )


def since(row: Row) -> datetime.datetime | None:
    """The start of the current cycle of the initiative ``row``. None:
    its target does not repeat, or it is in its first cycle."""
    target: Row = row['target'] or {}
    if target.get('repeat'):
        started: datetime.datetime | None = row['cycle_started_at']
        return started
    return None


def _state(open_: bool, done: bool) -> State:
    if open_:
        return 'open'
    return 'done' if done else 'closed'


async def coverage(
    db: graph.Graph,
    org_id: str,
    initiative_id: uuid.UUID,
    target: Row | None,
    cycle_start: datetime.datetime | None = None,
) -> Row:
    """``{done, total, projects}``: each covered project with its
    ``state``. No target: no projects. With ``cycle_start``, a closed
    ticket counts only if it closed from then."""
    covered = await projects(db, org_id, target) if target else []
    states: dict[str, State] = {}
    if covered:
        async with (
            db.pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                _TICKETS,
                (
                    list(ticket_store.DONE_OUTCOMES),
                    org_id,
                    initiative_id,
                    cycle_start,
                    cycle_start,
                ),
            )
            states = {
                row['project_id']: _state(row['open'], row['done'])
                for row in await cursor.fetchall()
            }
    found = [
        {**project, 'state': states.get(str(project['id']), 'none')}
        for project in covered
    ]
    return {
        'done': sum(p['state'] == 'done' for p in found),
        'total': len(found),
        'projects': found,
    }

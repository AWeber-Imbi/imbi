"""The target of an initiative and its coverage (PRD K1 to K3).

A target names the projects that an initiative covers: the projects of
some project types, or a list of projects. Archived projects are not
covered. A covered project is ``done`` when a ticket of the initiative
for it closed as done and none is open.
"""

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
RETURN DISTINCT p.id AS id, p.slug AS slug, p.name AS name
"""

_BY_IDS: typing.LiteralString = """
MATCH (p:Project)-[:OWNED_BY]->(:Team)
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
WHERE p.id IN {project_ids} AND coalesce(p.archived, false) = false
RETURN p.id AS id, p.slug AS slug, p.name AS name
"""

# Hidden tickets are the PM agent's own work, not work on a project.
_TICKETS: typing.LiteralString = (
    'SELECT tp.project_id,'
    " bool_or(t.status <> 'closed') AS open,"
    " bool_or(t.status = 'closed' AND t.outcome = ANY(%s)) AS done"
    ' FROM tickets.ticket_projects AS tp JOIN tickets.tickets AS t'
    ' ON t.organization_id = tp.organization_id AND t.id = tp.ticket_id'
    ' WHERE tp.organization_id = %s AND t.initiative_id = %s'
    ' AND NOT t.hidden GROUP BY tp.project_id'
)


async def projects(db: graph.Graph, org_id: str, target: Row) -> list[Row]:
    """The projects that ``target`` covers, by name."""
    if target.get('project_types'):
        query = _BY_TYPE
        params = {'org_id': org_id, 'project_types': target['project_types']}
    else:
        query = _BY_IDS
        params = {'org_id': org_id, 'project_ids': target['project_ids']}
    found = [
        {key: graph.parse_agtype(value) for key, value in row.items()}
        for row in await db.execute(query, params, ['id', 'slug', 'name'])
    ]
    # In Python: AGE loses an ORDER BY in a WITH.
    return sorted(found, key=lambda p: (str(p['name']), str(p['id'])))


def _state(open_: bool, done: bool) -> State:
    if open_:
        return 'open'
    return 'done' if done else 'closed'


async def coverage(
    db: graph.Graph, org_id: str, initiative_id: uuid.UUID, target: Row | None
) -> Row:
    """``{done, total, projects}``: each covered project with its
    ``state``. No target: no projects."""
    covered = await projects(db, org_id, target) if target else []
    states: dict[str, State] = {}
    if covered:
        async with (
            db.pool.connection() as conn,
            conn.cursor(row_factory=rows.dict_row) as cursor,
        ):
            await cursor.execute(
                _TICKETS,
                (list(ticket_store.DONE_OUTCOMES), org_id, initiative_id),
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

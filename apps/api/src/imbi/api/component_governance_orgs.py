"""Copy the shared component governance to each organization.

Marks, notes, and advisories on a ``Component`` or ``ComponentRelease``
are now an organization's own (#1071): a ``MARKS`` edge from the
organization, a note's ``org_id``, and an advisory's URL, title, and
author on an ``HAS_ADVISORY`` edge with the organization's ``org_id``.
The ones recorded before that change have no organization, and no
organization shows them.

The ``component-governance-org-copy`` maintenance operation runs
:func:`backfill` one time after the upgrade. It copies each old record
to every organization whose projects use that component (a mark on a
component) or that version (the others), then removes the old record.
A record that no organization uses stays as it is, is logged, and is
shown nowhere. The copy is one transaction under a lock, so a run that
fails changes nothing and two runs do not copy twice. Safe to re-run:
a copied record is not found again.
"""

import dataclasses
import logging
import typing
from collections import abc

import nanoid
import psycopg

from imbi.api import component_facts
from imbi.api.endpoints import components
from imbi.common import graph

LOGGER = logging.getLogger(__name__)

_LOCK = 'imbi.api.component_governance_orgs'

_ORGS: typing.LiteralString = """
MATCH (o:Organization)
WHERE o.id IS NOT NULL
RETURN o.id AS id, o.slug AS slug
"""

_OLD_COMPONENT_MARKS: typing.LiteralString = """
MATCH (c:Component)
WHERE c.status IS NOT NULL
RETURN c.id AS component_id, c.id AS target_id,
       c.status AS status, c.status_at AS status_at, c.status_by AS status_by
"""
_OLD_RELEASE_MARKS: typing.LiteralString = """
MATCH (c:Component)-[:HAS_RELEASE]->(cr:ComponentRelease)
WHERE cr.status IS NOT NULL
RETURN c.id AS component_id, cr.id AS target_id,
       cr.status AS status, cr.status_at AS status_at,
       cr.status_by AS status_by
"""
_OLD_NOTES: typing.LiteralString = """
MATCH (c:Component)-[:HAS_RELEASE]->(cr:ComponentRelease)
      -[:HAS_NOTE]->(n:ComponentNote)
WHERE n.org_id IS NULL
RETURN c.id AS component_id, cr.id AS target_id, n.id AS note_id,
       n.author AS author, n.body AS body, n.created_at AS created_at
"""
_OLD_ADVISORIES: typing.LiteralString = """
MATCH (c:Component)-[:HAS_RELEASE]->(cr:ComponentRelease)
      -[e:HAS_ADVISORY]->(a:Advisory)
WHERE e.org_id IS NULL
RETURN c.id AS component_id, cr.id AS target_id, a.cve_id AS cve_id,
       a.url AS url, a.title AS title, a.created_by AS created_by,
       a.created_at AS created_at
"""

_DROP_COMPONENT_MARK: typing.LiteralString = """
MATCH (c:Component {{id: {target_id}}})
SET c.status = null, c.status_at = null, c.status_by = null
"""
_DROP_RELEASE_MARK: typing.LiteralString = """
MATCH (cr:ComponentRelease {{id: {target_id}}})
SET cr.status = null, cr.status_at = null, cr.status_by = null
"""
_DROP_NOTE: typing.LiteralString = """
MATCH (n:ComponentNote {{id: {note_id}}})
DETACH DELETE n
"""
_DROP_ADVISORY_EDGE: typing.LiteralString = """
MATCH (:ComponentRelease {{id: {target_id}}})
      -[e:HAS_ADVISORY]->(:Advisory {{cve_id: {cve_id}}})
WHERE e.org_id IS NULL
DELETE e
"""
# The URL, title, and author are on each organization's edge now. Keep
# them on the node while an old edge (one no organization uses) remains.
_CLEAR_ADVISORY_METADATA: typing.LiteralString = """
MATCH (a:Advisory {{cve_id: {cve_id}}})
OPTIONAL MATCH (:ComponentRelease)-[e:HAS_ADVISORY]->(a)
WHERE e.org_id IS NULL
WITH a, count(e) AS old_edges
WHERE old_edges = 0
SET a.url = null, a.title = null, a.created_by = null,
    a.created_at = null, a.updated_at = null
"""

# The copies create an organization's edge only when it has none, so a
# mark or advisory the organization set after the upgrade stays. AGE
# has no ``ON CREATE SET``.
_COPY_COMPONENT_MARK: typing.LiteralString = """
MATCH (o:Organization {{id: {org_id}}}), (x:Component {{id: {target_id}}})
OPTIONAL MATCH (o)-[m:MARKS]->(x)
WITH o, x, m
WHERE m IS NULL
CREATE (o)-[:MARKS {{status: {status}, status_at: {status_at},
                     status_by: {status_by}}}]->(x)
"""
_COPY_RELEASE_MARK: typing.LiteralString = """
MATCH (o:Organization {{id: {org_id}}}),
      (x:ComponentRelease {{id: {target_id}}})
OPTIONAL MATCH (o)-[m:MARKS]->(x)
WITH o, x, m
WHERE m IS NULL
CREATE (o)-[:MARKS {{status: {status}, status_at: {status_at},
                     status_by: {status_by}}}]->(x)
"""
_COPY_ADVISORY: typing.LiteralString = """
MATCH (cr:ComponentRelease {{id: {target_id}}}),
      (a:Advisory {{cve_id: {cve_id}}})
OPTIONAL MATCH (cr)-[e:HAS_ADVISORY {{org_id: {org_id}}}]->(a)
WITH cr, a, e
WHERE e IS NULL
CREATE (cr)-[:HAS_ADVISORY {{org_id: {org_id}, url: {url}, title: {title},
                             created_by: {created_by},
                             created_at: {created_at},
                             updated_at: {created_at}}}]->(a)
"""

Record = dict[str, typing.Any]
#: Take a transaction-scoped advisory lock on a key.
Lock = abc.Callable[[str], abc.Awaitable[None]]
Copy = abc.Callable[
    [graph.CypherExecute, Lock, Record, list[str]], abc.Awaitable[None]
]


def _copy_mark(
    set_query: typing.LiteralString, drop_query: typing.LiteralString
) -> Copy:
    async def copy(
        execute: graph.CypherExecute,
        lock: Lock,
        record: Record,
        org_ids: list[str],
    ) -> None:
        for org_id in org_ids:
            # The endpoint takes the same lock, so a first write there
            # and this copy do not both create a MARKS edge.
            await lock(components.mark_lock(org_id, record['target_id']))
            await execute(
                set_query,
                {
                    'org_id': org_id,
                    'target_id': record['target_id'],
                    'status': record['status'],
                    'status_at': record['status_at'],
                    'status_by': record['status_by'],
                },
            )
        await execute(drop_query, {'target_id': record['target_id']})

    return copy


async def _copy_note(
    execute: graph.CypherExecute,
    _lock: Lock,
    record: Record,
    org_ids: list[str],
) -> None:
    for org_id in org_ids:
        await execute(
            components.CREATE_NOTE,
            {
                'component_release_id': record['target_id'],
                'note_id': nanoid.generate(),
                'org_id': org_id,
                'author': record['author'],
                'body': record['body'],
                'now': record['created_at'],
            },
            ['id'],
        )
    await execute(_DROP_NOTE, {'note_id': record['note_id']})


async def _copy_advisory(
    execute: graph.CypherExecute,
    lock: Lock,
    record: Record,
    org_ids: list[str],
) -> None:
    for org_id in org_ids:
        await lock(
            components.advisory_lock(
                org_id, record['target_id'], record['cve_id']
            )
        )
        await execute(
            _COPY_ADVISORY,
            {
                'target_id': record['target_id'],
                'cve_id': record['cve_id'],
                'org_id': org_id,
                'url': record['url'],
                'title': record['title'],
                'created_by': record['created_by'],
                'created_at': record['created_at'],
            },
        )
    await execute(
        _DROP_ADVISORY_EDGE,
        {'target_id': record['target_id'], 'cve_id': record['cve_id']},
    )
    await execute(_CLEAR_ADVISORY_METADATA, {'cve_id': record['cve_id']})


@dataclasses.dataclass(frozen=True)
class _Kind:
    """One kind of old record: how to find it and how to copy it."""

    name: str
    find: typing.LiteralString
    columns: tuple[str, ...]
    copy: Copy
    #: An organization must use the component (else: the version).
    whole_component: bool = False


_MARK_COLUMNS = (
    'component_id',
    'target_id',
    'status',
    'status_at',
    'status_by',
)

_KINDS = (
    _Kind(
        'component mark',
        _OLD_COMPONENT_MARKS,
        _MARK_COLUMNS,
        _copy_mark(_COPY_COMPONENT_MARK, _DROP_COMPONENT_MARK),
        whole_component=True,
    ),
    _Kind(
        'version mark',
        _OLD_RELEASE_MARKS,
        _MARK_COLUMNS,
        _copy_mark(_COPY_RELEASE_MARK, _DROP_RELEASE_MARK),
    ),
    _Kind(
        'note',
        _OLD_NOTES,
        (
            'component_id',
            'target_id',
            'note_id',
            'author',
            'body',
            'created_at',
        ),
        _copy_note,
    ),
    _Kind(
        'advisory',
        _OLD_ADVISORIES,
        (
            'component_id',
            'target_id',
            'cve_id',
            'url',
            'title',
            'created_by',
            'created_at',
        ),
        _copy_advisory,
    ),
)


def _decode(row: Record) -> Record:
    return {key: graph.parse_agtype(value) for key, value in row.items()}


async def _orgs_using(
    project_ids: dict[str, list[str]], kind: _Kind, records: list[Record]
) -> list[list[str]]:
    """For each record, the ids of the organizations whose projects use
    its component (a component mark) or its version (the others)."""
    out: list[list[str]] = [[] for _ in records]
    for org_id, projects in project_ids.items():
        if kind.whole_component:
            used = await component_facts.component_ids_in_org(
                projects, sorted({str(r['component_id']) for r in records})
            )
            hits = [str(r['component_id']) in used for r in records]
        else:
            # ponytail: one probe per version and organization; add a
            # batch helper to component_facts if an install has many.
            hits = [
                await component_facts.component_release_in_org(
                    projects, str(r['component_id']), str(r['target_id'])
                )
                for r in records
            ]
        for org_ids, hit in zip(out, hits, strict=True):
            if hit:
                org_ids.append(org_id)
    return out


async def backfill(db: graph.Graph) -> int:
    """Copy each old mark, note, and advisory to the organizations that
    use it; return the count of records copied."""

    async def work(
        execute: graph.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> int:
        async def lock(key: str) -> None:
            await conn.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                (key,),
            )

        found = {
            kind: [
                _decode(row)
                for row in await execute(kind.find, {}, list(kind.columns))
            ]
            for kind in _KINDS
        }
        if not any(found.values()):
            return 0
        project_ids = {
            str(org['id']): await component_facts.org_project_ids(
                db, str(org['slug'])
            )
            for org in map(_decode, await execute(_ORGS, {}, ['id', 'slug']))
        }
        copied = 0
        for kind, records in found.items():
            using = await _orgs_using(project_ids, kind, records)
            for record, org_ids in zip(records, using, strict=True):
                if not org_ids:
                    LOGGER.warning(
                        'Component %s on %r: no organization uses it, so no '
                        'organization shows it',
                        kind.name,
                        record['target_id'],
                    )
                    continue
                await kind.copy(execute, lock, record, org_ids)
                copied += 1
        return copied

    copied = await db.locked_with_connection(_LOCK, work)
    LOGGER.info('Copied %d component governance records', copied)
    return copied

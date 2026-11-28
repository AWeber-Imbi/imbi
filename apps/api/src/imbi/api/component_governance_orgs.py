"""Copy the shared component governance to each organization.

Marks, notes, and advisories on a ``Component`` or ``ComponentRelease``
are now an organization's own (#1044): a ``MARKS`` edge from the
organization, a note's ``org_id``, and an advisory's URL, title, and
author on an ``HAS_ADVISORY`` edge with the organization's ``org_id``.
The ones recorded before that change have no organization, and no
organization shows them.

The ``component-governance-org-copy`` maintenance operation runs
:func:`backfill` one time after the upgrade. It copies each old record
to every organization whose projects use that component (a mark on a
component) or that version (the others), then removes the old record.
A record that no organization uses stays as it is, is logged, and is
shown nowhere. Safe to re-run: a copied record is not found again.
"""

import logging
import typing

import nanoid

from imbi.api import component_facts
from imbi.api.endpoints import components
from imbi.common import graph

LOGGER = logging.getLogger(__name__)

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
RETURN c.id AS component_id, cr.id AS target_id, n.id AS note_id
"""
_OLD_ADVISORIES: typing.LiteralString = """
MATCH (c:Component)-[:HAS_RELEASE]->(cr:ComponentRelease)
      -[e:HAS_ADVISORY]->(a:Advisory)
WHERE e.org_id IS NULL
RETURN c.id AS component_id, cr.id AS target_id, a.cve_id AS cve_id,
       a.url AS url, a.title AS title, a.created_by AS created_by,
       a.created_at AS created_at
"""
_ORGS: typing.LiteralString = """
MATCH (o:Organization)
WHERE o.id IS NOT NULL
RETURN o.id AS id, o.slug AS slug
"""

_DROP_COMPONENT_MARK: typing.LiteralString = """
MATCH (c:Component {{id: {target_id}}})
SET c.status = null, c.status_at = null, c.status_by = null
"""
_DROP_RELEASE_MARK: typing.LiteralString = """
MATCH (cr:ComponentRelease {{id: {target_id}}})
SET cr.status = null, cr.status_at = null, cr.status_by = null
"""
# The first organization keeps the note itself; each other one gets a
# copy with a new id.
_CLAIM_NOTE: typing.LiteralString = """
MATCH (n:ComponentNote {{id: {note_id}}})
SET n.org_id = {org_id}
"""
_COPY_NOTE: typing.LiteralString = """
MATCH (cr:ComponentRelease {{id: {target_id}}})
      -[:HAS_NOTE]->(n:ComponentNote {{id: {note_id}}})
CREATE (m:ComponentNote {{id: {copy_id}, org_id: {org_id},
                          author: n.author, body: n.body,
                          created_at: n.created_at}})
CREATE (cr)-[:HAS_NOTE]->(m)
"""
_DROP_ADVISORY_EDGE: typing.LiteralString = """
MATCH (:ComponentRelease {{id: {target_id}}})
      -[e:HAS_ADVISORY]->(:Advisory {{cve_id: {cve_id}}})
WHERE e.org_id IS NULL
DELETE e
"""


_MARK_COLUMNS = [
    'component_id',
    'target_id',
    'status',
    'status_at',
    'status_by',
]

#: Each kind of old record: its name, the query that finds it, and its
#: columns. A component mark needs an organization that uses the
#: component; the others, one that uses the version.
_KINDS: tuple[tuple[str, typing.LiteralString, list[str]], ...] = (
    ('component mark', _OLD_COMPONENT_MARKS, _MARK_COLUMNS),
    ('version mark', _OLD_RELEASE_MARKS, _MARK_COLUMNS),
    ('note', _OLD_NOTES, ['component_id', 'target_id', 'note_id']),
    (
        'advisory',
        _OLD_ADVISORIES,
        [
            'component_id',
            'target_id',
            'cve_id',
            'url',
            'title',
            'created_by',
            'created_at',
        ],
    ),
)


def _decode(row: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {key: graph.parse_agtype(value) for key, value in row.items()}


async def _orgs_using(
    project_ids: dict[str, list[str]], kind: str, record: dict[str, typing.Any]
) -> list[str]:
    """The ids of the organizations whose projects use the component
    (a component mark) or the version (the others) of ``record``."""
    component_id = str(record['component_id'])
    out: list[str] = []
    for org_id, projects in project_ids.items():
        if kind == 'component mark':
            found = await component_facts.component_in_org(
                projects, component_id
            )
        else:
            found = await component_facts.component_release_in_org(
                projects, component_id, str(record['target_id'])
            )
        if found:
            out.append(org_id)
    return out


async def _copy(
    db: graph.Graph,
    kind: str,
    record: dict[str, typing.Any],
    org_ids: list[str],
) -> None:
    """Copy one old record to ``org_ids``, then remove the old one."""
    target_id = record['target_id']
    if kind in ('component mark', 'version mark'):
        mark = (
            components.SET_COMPONENT_MARK
            if kind == 'component mark'
            else components.SET_RELEASE_MARK
        )
        for org_id in org_ids:
            await db.execute(
                mark,
                {
                    'org_id': org_id,
                    'target_id': target_id,
                    'status': record['status'],
                    'status_at': record['status_at'],
                    'status_by': record['status_by'],
                },
                ['id'],
            )
        await db.execute(
            _DROP_COMPONENT_MARK
            if kind == 'component mark'
            else _DROP_RELEASE_MARK,
            {'target_id': target_id},
        )
    elif kind == 'note':
        first, *others = org_ids
        for org_id in others:
            await db.execute(
                _COPY_NOTE,
                {
                    'target_id': target_id,
                    'note_id': record['note_id'],
                    'copy_id': nanoid.generate(),
                    'org_id': org_id,
                },
            )
        await db.execute(
            _CLAIM_NOTE, {'note_id': record['note_id'], 'org_id': first}
        )
    else:
        for org_id in org_ids:
            await db.execute(
                components.UPSERT_ADVISORY,
                {
                    'component_release_id': target_id,
                    'cve_id': record['cve_id'],
                    'advisory_id': nanoid.generate(),
                    'org_id': org_id,
                    'url': record['url'],
                    'title': record['title'],
                    'created_by': record['created_by'],
                    'now': record['created_at'],
                },
                ['cve_id'],
            )
        await db.execute(
            _DROP_ADVISORY_EDGE,
            {'target_id': target_id, 'cve_id': record['cve_id']},
        )


async def backfill(db: graph.Graph) -> int:
    """Copy each old mark, note, and advisory to the organizations that
    use it; return the count of records copied."""
    found = {
        name: [_decode(row) for row in await db.execute(query, {}, columns)]
        for name, query, columns in _KINDS
    }
    if not any(found.values()):
        return 0
    project_ids = {
        str(org['id']): await component_facts.org_project_ids(
            db, str(org['slug'])
        )
        for org in map(_decode, await db.execute(_ORGS, {}, ['id', 'slug']))
    }
    copied = 0
    for kind, records in found.items():
        for record in records:
            org_ids = await _orgs_using(project_ids, kind, record)
            if not org_ids:
                LOGGER.warning(
                    'Component %s on %r: no organization uses it, so no '
                    'organization shows it',
                    kind,
                    record['target_id'],
                )
                continue
            await _copy(db, kind, record, org_ids)
            copied += 1
    LOGGER.info('Copied %d component governance records', copied)
    return copied

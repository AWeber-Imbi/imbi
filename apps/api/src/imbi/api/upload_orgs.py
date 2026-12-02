"""Uploads and the organization of each.

An ``Upload`` now has the id of its organization in ``org_id``, and an
object that shows an upload has ``/organizations/<slug>/uploads/<id>``
in its ``icon`` (or ``avatar_url``). Before that change an upload had
no organization and the value was ``/uploads/<id>``, maybe after an
API prefix (``/api/uploads/<id>``).

The ``upload-org-backfill`` maintenance operation runs :func:`backfill`
one time after the upgrade. The organization of an upload is the one
of the objects that show it. The operation links the upload to that
organization and changes the value of each object to the new form.
It logs an upload that objects of more than one organization show, and
does not change it. It also logs an upload that no object of an
organization shows. The ``orphan-purge`` operation deletes such an
upload when no object shows it (see :mod:`imbi.api.orphan_purge`).
"""

import collections
import logging
import re
import typing

from imbi.common import graph

LOGGER = logging.getLogger(__name__)

#: A value in the old form: ``<prefix>/uploads/<id>``.
_OLD_FORM = re.compile(r'(?P<prefix>.*?)/uploads/(?P<id>[^/?#]+)')
#: Any upload value, old or new form.
_ANY_FORM = re.compile(r'/uploads/(?P<id>[^/?#]+)$')

_MARKER = '/uploads/'

#: Each object that has an upload value, with its organization. An
#: organization shows its own icon; most objects belong to one; a
#: project is owned by a team; a service account is a member of one or
#: more.
_REFS: tuple[typing.LiteralString, ...] = (
    """
MATCH (o:Organization)
WHERE o.icon CONTAINS {marker}
RETURN id(o) AS node, 'icon' AS field, o.icon AS value,
       o.id AS org, o.slug AS slug
""",
    """
MATCH (n)-[:BELONGS_TO]->(o:Organization)
WHERE n.icon CONTAINS {marker}
RETURN id(n) AS node, 'icon' AS field, n.icon AS value,
       o.id AS org, o.slug AS slug
""",
    """
MATCH (n:Project)-[:OWNED_BY]->(:Team)-[:BELONGS_TO]->(o:Organization)
WHERE n.icon CONTAINS {marker}
RETURN id(n) AS node, 'icon' AS field, n.icon AS value,
       o.id AS org, o.slug AS slug
""",
    """
MATCH (n:ServiceAccount)-[:MEMBER_OF]->(o:Organization)
WHERE n.avatar_url CONTAINS {marker}
RETURN id(n) AS node, 'avatar_url' AS field, n.avatar_url AS value,
       o.id AS org, o.slug AS slug
""",
)
_COLUMNS = ['node', 'field', 'value', 'org', 'slug']

_UPLOADS: typing.LiteralString = """
MATCH (u:Upload)
RETURN u.id AS id, u.org_id AS org
"""
_LINK: typing.LiteralString = """
MATCH (u:Upload {{id: {id}}})
WHERE u.org_id IS NULL
SET u.org_id = {org}
RETURN u.id AS id
"""
_SET_VALUE: dict[str, typing.LiteralString] = {
    'icon': """
MATCH (n)
WHERE id(n) = {node} AND n.icon = {old}
SET n.icon = {new}
RETURN id(n) AS node
""",
    'avatar_url': """
MATCH (n)
WHERE id(n) = {node} AND n.avatar_url = {old}
SET n.avatar_url = {new}
RETURN id(n) AS node
""",
}

#: Every object value that names an upload, in any form.
_USED: typing.LiteralString = """
MATCH (n)
WHERE n.icon CONTAINS {marker} OR n.avatar_url CONTAINS {marker}
RETURN n.icon AS icon, n.avatar_url AS avatar
"""

_MOVE: typing.LiteralString = """
MATCH (n)
WHERE n.icon CONTAINS {old}
SET n.icon = replace(n.icon, {old}, {new})
RETURN count(n) AS n
"""
_MOVE_AVATARS: typing.LiteralString = """
MATCH (n)
WHERE n.avatar_url CONTAINS {old}
SET n.avatar_url = replace(n.avatar_url, {old}, {new})
RETURN count(n) AS n
"""


def path(slug: str, upload_id: str) -> str:
    """The value that names an upload: the path of its file route,
    without the API prefix."""
    return f'/organizations/{slug}/uploads/{upload_id}'


class _Ref(typing.NamedTuple):
    node: int
    field: str
    value: str
    org: str
    new: str


async def _old_refs(db: graph.Graph) -> dict[str, list[_Ref]]:
    """The object values in the old form, by upload id."""
    refs: dict[str, list[_Ref]] = collections.defaultdict(list)
    seen: set[tuple[int, str]] = set()
    for query in _REFS:
        for row in await db.execute(query, {'marker': _MARKER}, _COLUMNS):
            value = str(graph.parse_agtype(row['value']))
            match = _OLD_FORM.fullmatch(value)
            if match is None or '/organizations/' in match['prefix']:
                continue
            node = int(graph.parse_agtype(row['node']))
            field = str(graph.parse_agtype(row['field']))
            slug = str(graph.parse_agtype(row['slug']))
            if (node, field) in seen:
                continue
            seen.add((node, field))
            refs[match['id']].append(
                _Ref(
                    node,
                    field,
                    value,
                    str(graph.parse_agtype(row['org'])),
                    match['prefix'] + path(slug, match['id']),
                )
            )
    return refs


async def backfill(db: graph.Graph) -> int:
    """Link each upload to the organization of the objects that show
    it, and change their values to the new form; return the count of
    uploads linked or changed."""
    refs = await _old_refs(db)
    changed = 0
    for row in await db.execute(_UPLOADS, {}, ['id', 'org']):
        upload_id = str(graph.parse_agtype(row['id']))
        current = graph.parse_agtype(row['org'])
        uses = refs.get(upload_id, [])
        orgs = {ref.org for ref in uses}
        if not uses:
            if current is None:
                LOGGER.warning(
                    'Upload %s has no organization and no object of an '
                    'organization shows it: orphan-purge deletes it '
                    'when no object shows it',
                    upload_id,
                )
            continue
        if len(orgs) > 1:
            LOGGER.warning(
                'Upload %s is shown by objects of %d organizations (%s): '
                'not changed',
                upload_id,
                len(orgs),
                ', '.join(sorted(orgs)),
            )
            continue
        org = orgs.pop()
        if current is None:
            await db.execute(_LINK, {'id': upload_id, 'org': org}, ['id'])
        elif str(current) != org:
            LOGGER.warning(
                'Upload %s is of organization %s, and objects of '
                'organization %s show it: not changed',
                upload_id,
                current,
                org,
            )
            continue
        # Link first: an upload with an organization is never purged as
        # an orphan, and a run after a failure here changes the rest.
        for ref in uses:
            await db.execute(
                _SET_VALUE[ref.field],
                {'node': ref.node, 'old': ref.value, 'new': ref.new},
                ['node'],
            )
        changed += 1
    if changed:
        LOGGER.info('Linked %d uploads to their organization', changed)
    return changed


async def used_ids(db: graph.Graph) -> set[str]:
    """The ids of the uploads that an object value names, in any
    form."""
    ids: set[str] = set()
    for row in await db.execute(
        _USED, {'marker': _MARKER}, ['icon', 'avatar']
    ):
        for column in ('icon', 'avatar'):
            value = graph.parse_agtype(row[column])
            match = _ANY_FORM.search(str(value)) if value else None
            if match is not None:
                ids.add(match['id'])
    return ids


async def move(
    execute: graph.CypherExecute, old_slug: str, new_slug: str
) -> None:
    """Change the upload values of a renamed organization to the new
    slug. Call this in the transaction that renames the organization."""
    params = {
        'old': f'/organizations/{old_slug}/uploads/',
        'new': f'/organizations/{new_slug}/uploads/',
    }
    await execute(_MOVE, params, ['n'])
    await execute(_MOVE_AVATARS, params, ['n'])

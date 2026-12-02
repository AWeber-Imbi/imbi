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
does not change it. It also logs, and does not change, an upload whose
uploader is not a member of that organization: before this change any
user could show the upload of another organization. It also logs an
upload that no object of an organization shows. The ``orphan-purge``
operation deletes such an upload when no object shows it (see
:mod:`imbi.api.orphan_purge`).
"""

import collections
import logging
import re
import typing
from collections import abc

from imbi.api import models, storage
from imbi.common import graph

LOGGER = logging.getLogger(__name__)

#: An upload value: ``<prefix>/uploads/<id>`` in the old form,
#: ``<prefix>/organizations/<slug>/uploads/<id>`` in the new one.
_VALUE = re.compile(
    r'(?P<prefix>.*?)(?P<org>/organizations/[^/]+)?/uploads/(?P<id>[^/?#]+)'
)

_MARKER = '/uploads/'

_Field = typing.Literal['icon', 'avatar_url']


def _heads(
    org: typing.LiteralString,
) -> tuple[tuple[typing.LiteralString, _Field], ...]:
    """Each kind of object that has an upload value, bound as ``n``,
    with its organization ``o`` (``org`` is a property map for ``o``)
    and the field. An organization shows its own icon; most objects
    belong to one; a project is owned by a team; a service account is a
    member of one or more."""
    return (
        (f'MATCH (n:Organization{org}) WITH n, n AS o', 'icon'),
        (f'MATCH (n)-[:BELONGS_TO]->(o:Organization{org})', 'icon'),
        (
            'MATCH (n:Project)-[:OWNED_BY]->(:Team)'
            f'-[:BELONGS_TO]->(o:Organization{org})',
            'icon',
        ),
        (
            f'MATCH (n:ServiceAccount)-[:MEMBER_OF]->(o:Organization{org})',
            'avatar_url',
        ),
    )


def _query(
    head: typing.LiteralString,
    field: _Field,
    tail: typing.LiteralString,
) -> typing.LiteralString:
    return f'{head}\nWHERE n.{field} CONTAINS {{marker}}\n{tail}'


_COLUMNS = ['node', 'value', 'org', 'slug']

_UPLOADS: typing.LiteralString = """
MATCH (u:Upload)
RETURN u.id AS id, u.org_id AS org, u.uploaded_by AS uploader
"""
#: Whether the uploader (a user by email, or a service account by
#: slug) is a member of the organization. No row: no such principal.
_UPLOADER_MEMBER: tuple[typing.LiteralString, ...] = (
    """
MATCH (p:User {{email: {who}}})
RETURN EXISTS((p)-[:MEMBER_OF]->(:Organization {{id: {org}}})) AS member
""",
    """
MATCH (p:ServiceAccount {{slug: {who}}})
RETURN EXISTS((p)-[:MEMBER_OF]->(:Organization {{id: {org}}})) AS member
""",
)
_LINK: typing.LiteralString = """
MATCH (u:Upload {{id: {id}}})
WHERE u.org_id IS NULL
SET u.org_id = {org}
RETURN u.id AS id
"""

#: Every object value that names an upload, in any form.
_USED: typing.LiteralString = """
MATCH (n)
WHERE n.icon CONTAINS {marker} OR n.avatar_url CONTAINS {marker}
RETURN n.icon AS icon, n.avatar_url AS avatar
"""
_DELETE: typing.LiteralString = """
MATCH (u:Upload)
WHERE u.id IN {ids}
DELETE u
RETURN count(u) AS n
"""


def _set_value(field: _Field) -> typing.LiteralString:
    return (
        f'MATCH (n) WHERE id(n) = {{node}} AND n.{field} = {{old}}'
        f' SET n.{field} = {{new}} RETURN id(n) AS node'
    )


def path(slug: str, upload_id: str) -> str:
    """The value that names an upload: the path of its file route,
    without the API prefix."""
    return f'/organizations/{slug}/uploads/{upload_id}'


class _Ref(typing.NamedTuple):
    node: int
    field: _Field
    value: str
    org: str
    new: str


async def _old_refs(db: graph.Graph) -> dict[str, list[_Ref]]:
    """The object values in the old form, by upload id."""
    refs: dict[str, list[_Ref]] = collections.defaultdict(list)
    seen: set[tuple[int, str, str]] = set()
    for head, field in _heads(''):
        tail: typing.LiteralString = (
            f'RETURN id(n) AS node, n.{field} AS value,'
            ' o.id AS org, o.slug AS slug'
        )
        rows = await db.execute(
            _query(head, field, tail), {'marker': _MARKER}, _COLUMNS
        )
        for row in rows:
            value = str(graph.parse_agtype(row['value']))
            match = _VALUE.fullmatch(value)
            if match is None or match['org']:
                continue
            node = int(graph.parse_agtype(row['node']))
            org = str(graph.parse_agtype(row['org']))
            # The org is in the key: a service account of two
            # organizations must make the upload ambiguous.
            if (node, field, org) in seen:
                continue
            seen.add((node, field, org))
            slug = str(graph.parse_agtype(row['slug']))
            refs[match['id']].append(
                _Ref(
                    node,
                    field,
                    value,
                    org,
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
    for row in await db.execute(_UPLOADS, {}, ['id', 'org', 'uploader']):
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
            uploader = graph.parse_agtype(row['uploader'])
            member = await _uploader_member(db, uploader, org)
            if member is False:
                LOGGER.warning(
                    'Upload %s is shown by objects of organization %s, '
                    'but its uploader %s is not a member of it: not '
                    'changed. An administrator decides who owns it',
                    upload_id,
                    org,
                    uploader,
                )
                continue
            if member is None:
                LOGGER.warning(
                    'Upload %s: its uploader %s no longer exists, so '
                    'the membership in organization %s is not checked; '
                    'linked to it',
                    upload_id,
                    uploader,
                    org,
                )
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
                _set_value(ref.field),
                {'node': ref.node, 'old': ref.value, 'new': ref.new},
                ['node'],
            )
        changed += 1
    if changed:
        LOGGER.info('Linked %d uploads to their organization', changed)
    return changed


async def _uploader_member(
    db: graph.Graph, uploader: object, org: str
) -> bool | None:
    """Whether the uploader is a member of ``org``; ``None`` when no
    user or service account is the uploader.

    Before uploads had an organization, any user could set an icon to
    the upload of another organization, so the objects that show an
    upload do not prove its organization alone.
    """
    if not uploader:
        return None
    for query in _UPLOADER_MEMBER:
        rows = await db.execute(
            query, {'who': str(uploader), 'org': org}, ['member']
        )
        if rows:
            return any(bool(graph.parse_agtype(row['member'])) for row in rows)
    return None


async def used_ids(db: graph.Graph) -> set[str]:
    """The ids of the uploads that an object value names, in any
    form."""
    ids: set[str] = set()
    for row in await db.execute(
        _USED, {'marker': _MARKER}, ['icon', 'avatar']
    ):
        for column in ('icon', 'avatar'):
            value = graph.parse_agtype(row[column])
            match = _VALUE.fullmatch(str(value)) if value else None
            if match is not None:
                ids.add(match['id'])
    return ids


async def move(
    execute: graph.CypherExecute, org_id: str, old_slug: str, new_slug: str
) -> None:
    """Change the upload values of a renamed organization to the new
    slug. Call this in the transaction that renames the organization.
    It reads only the objects of the organization."""
    params = {
        'org_id': org_id,
        'marker': f'/organizations/{old_slug}/uploads/',
        'new': f'/organizations/{new_slug}/uploads/',
    }
    for head, field in _heads(' {{id: {org_id}}}'):
        tail: typing.LiteralString = (
            f'SET n.{field} = replace(n.{field}, {{marker}}, {{new}})'
            ' RETURN count(n) AS changed'
        )
        await execute(_query(head, field, tail), params, ['changed'])


async def delete_uploads(
    db: graph.Graph,
    client: storage.StorageClient,
    uploads: abc.Sequence[models.Upload],
) -> int:
    """Delete the S3 objects of ``uploads``, then their nodes; return
    the count of nodes deleted. When an S3 delete fails, the nodes stay,
    so a later delete tries again."""
    if not uploads:
        return 0
    await client.delete_many(
        [
            key
            for upload in uploads
            for key in (upload.s3_key, upload.thumbnail_s3_key)
            if key
        ]
    )
    rows = await db.execute(
        _DELETE, {'ids': [upload.id for upload in uploads]}, ['n']
    )
    return int(graph.parse_agtype(rows[0]['n'])) if rows else 0

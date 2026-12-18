"""The subjects of memory paths. A caller writes ``projects/<slug>/...``,
and the store has ``projects/<id>/...`` (see ``schemata.toml``)."""

import typing
from collections import abc

from imbi.api.memory import files
from imbi.common import graph

#: The node of a subject, and its path to what is in the organization.
_NODES: dict[str, typing.LiteralString] = {
    'projects': '(n:Project)-[:OWNED_BY]->(:Team)',
    'teams': '(n:Team)',
    'agents': '(n:Agent)',
}

#: The label of each subject, and the property in the stored path.
_KEYS: dict[str, tuple[typing.LiteralString, typing.LiteralString]] = {
    'people': ('User', 'email'),
    'projects': ('Project', 'id'),
    'teams': ('Team', 'id'),
    'agents': ('Agent', 'id'),
}

_MEMBER_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {email}}})
      -[:MEMBER_OF]->(:Organization {{id: {org_id}}})
RETURN u.email AS email
"""


async def _find(
    db: graph.Graph, org_id: str, kind: str, names: abc.Iterable[str]
) -> list[tuple[str, str]]:
    records = await db.execute(
        'MATCH '
        + _NODES[kind]
        + '-[:BELONGS_TO]->(:Organization {{id: {org_id}}})'
        ' WHERE n.id IN {names} OR n.slug IN {names}'
        ' RETURN DISTINCT n.id AS id, n.slug AS slug',
        {'org_id': org_id, 'names': sorted(names)},
        ['id', 'slug'],
    )
    return [
        (str(graph.parse_agtype(r['id'])), str(graph.parse_agtype(r['slug'])))
        for r in records
    ]


async def resolve(
    db: graph.Graph, org_id: str, path: str, *, by_id: bool = False
) -> tuple[str, str]:
    """Return the path with the id of its subject, and the path with its
    slug. See :func:`resolve_all`."""
    return (await resolve_all(db, org_id, [path], by_id=by_id))[path]


async def resolve_all(
    db: graph.Graph,
    org_id: str,
    paths: abc.Iterable[str],
    *,
    skip_gone: bool = False,
    by_id: bool = False,
) -> dict[str, tuple[str, str]]:
    """Return ``{path: (path with the id of its subject, path with its
    slug)}``. A path can have either, and an id wins over a slug. With
    ``by_id``, a path must have the id: use it for a stored path, so a
    subject whose slug is the id of a deleted subject does not match.

    Raises:
        files.Invalid: The organization has no such subject, or more
            than one project has the slug. With ``skip_gone``, such a
            path is not in the result.

    """
    paths = list(paths)
    names: dict[str, set[str]] = {}
    for path in paths:
        kind, _, rest = path.partition('/')
        if kind in _NODES and rest:
            names.setdefault(kind, set()).add(rest.split('/')[0])
    found = {
        kind: await _find(db, org_id, kind, n) for kind, n in names.items()
    }
    result: dict[str, tuple[str, str]] = {}
    for path in paths:
        kind, _, rest = path.partition('/')
        name, slash, rest = rest.partition('/')
        if kind not in _NODES or not name:
            result[path] = (path, path)
            continue
        nodes = [node for node in found[kind] if node[0] == name] or [
            node for node in found[kind] if not by_id and node[1] == name
        ]
        if len(nodes) == 1:
            id_, slug = nodes[0]
            result[path] = (
                f'{kind}/{id_}{slash}{rest}',
                f'{kind}/{slug}{slash}{rest}',
            )
        elif not skip_gone:
            raise files.Invalid(
                f'More than one {kind[:-1]} has the slug {name!r}: use the id'
                if nodes
                else f'The organization has no {kind[:-1]} {name!r}'
            )
    return result


async def require_member(db: graph.Graph, org_id: str, path: str) -> None:
    """Raise :class:`files.Invalid` for a new file about a person who is
    not in the organization."""
    parts = path.split('/')
    if parts[0] == 'people' and not await db.execute(
        _MEMBER_QUERY, {'org_id': org_id, 'email': parts[1]}, ['email']
    ):
        raise files.Invalid(f'{parts[1]!r} is not in the organization')


async def shown(
    db: graph.Graph, org_id: str, paths: abc.Iterable[str]
) -> dict[str, str]:
    """Return ``{stored path: path with slugs}``. A path whose subject
    was deleted is not in the result."""
    paths = list(paths)
    result: dict[str, str] = {}
    for kind in {path.partition('/')[0] for path in paths}:
        group = [path for path in paths if path.startswith(f'{kind}/')]
        if kind not in _NODES:
            result |= {path: path for path in group}
            continue
        names = {path.split('/')[1] for path in group}
        slugs = dict(await _find(db, org_id, kind, names))
        for path in group:
            _, id_, rest = path.split('/', 2)
            if id_ in slugs:
                result[path] = f'{kind}/{slugs[id_]}/{rest}'
    return result


async def deleted(db: graph.Graph, folders: abc.Set[str]) -> set[str]:
    """Return the stored folders, such as ``projects/<id>/``, whose
    subject is not in the graph."""
    gone: set[str] = set()
    for kind, (label, key) in _KEYS.items():
        ids = {f.split('/')[1] for f in folders if f.startswith(f'{kind}/')}
        if ids:
            live = await db.execute(
                f'MATCH (n:{label}) WHERE n.{key} IN {{ids}}'
                f' RETURN n.{key} AS id',
                {'ids': sorted(ids)},
                ['id'],
            )
            ids -= {str(graph.parse_agtype(r['id'])) for r in live}
            gone |= {f'{kind}/{id_}/' for id_ in ids}
    return gone

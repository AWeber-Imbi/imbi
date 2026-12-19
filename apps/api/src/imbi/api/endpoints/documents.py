"""Documents with tag support, attachable to multiple vertex kinds.

A document is attached to exactly one owning vertex via an
``ATTACHED_TO`` edge — a ``Project``, a ``ProjectType``, a ``User``, or
an ``Agent`` — and may optionally be tagged with org-scoped ``Tag`` nodes via
``TAGGED_WITH``.

The top-level ``documents_router`` supports the org-wide index
(filterable by tag, project, project type, or user) plus generic
single-document read/write/delete that works regardless of where the
document is attached. The index leaves out agent documents unless the
caller asks for them. ``documents_project_router``,
``documents_project_type_router``, ``documents_user_router``, and
``documents_agent_router`` handle list + create scoped to a single
attachment target.
"""

import asyncio
import datetime
import logging
import typing

import fastapi
import fastapi.responses
import nanoid
import pydantic

from imbi.api import initiatives
from imbi.api import tags as org_tags
from imbi.api.auth import permissions
from imbi.api.endpoints import _document_history, _search_index
from imbi.api.endpoints._helpers import fetch_or_404
from imbi.api.endpoints._pagination import (
    build_link_header,
    decode_cursor,
    encode_cursor,
)
from imbi.common import graph, models
from imbi.common import patch as json_patch
from imbi.common.graph import cypher as graph_cypher

LOGGER = logging.getLogger(__name__)

documents_router = fastapi.APIRouter(tags=['Documents'])
documents_project_router = fastapi.APIRouter(tags=['Documents'])
documents_project_type_router = fastapi.APIRouter(tags=['Documents'])
documents_user_router = fastapi.APIRouter(tags=['Documents'])
documents_agent_router = fastapi.APIRouter(tags=['Documents'])
documents_initiative_router = fastapi.APIRouter(tags=['Documents'])

DEFAULT_LIMIT: int = 50
MAX_LIMIT: int = 500

_DOCUMENT_READONLY_PATHS: frozenset[str] = frozenset(
    [
        '/id',
        '/project_id',
        '/attached_to',
        '/comment_count',
        '/like_count',
        '/liked_by_me',
        '/created_by',
        '/created_by_name',
        '/created_at',
        '/updated_by',
        '/updated_at',
        '/version',
    ]
)


class AttachmentRef(pydantic.BaseModel):
    """The vertex a document hangs off of.

    ``id`` is the project id, the project-type slug, the user email,
    the agent slug, or the initiative key depending on ``kind``.
    ``team`` and ``project_types`` are only populated for ``kind='project'``.
    """

    kind: typing.Literal[
        'project', 'project_type', 'user', 'agent', 'initiative'
    ]
    id: str
    name: str
    team: str | None = None
    project_types: list[str] = []


class DocumentInitiative(pydantic.BaseModel):
    key: str
    name: str


class DocumentResponse(pydantic.BaseModel):
    id: str
    title: str = ''
    content: str
    created_by: str
    created_by_name: str | None = None
    created_at: datetime.datetime
    updated_by: str | None = None
    updated_at: datetime.datetime | None = None
    project_id: str | None = None
    attached_to: AttachmentRef | None = None
    is_pinned: bool = False
    comment_count: int = 0
    like_count: int = 0
    liked_by_me: bool = False
    tags: list[org_tags.TagRef] = []
    #: The initiatives that the document is linked to (A18).
    initiatives: list[DocumentInitiative] = []
    version: int = 1


class DocumentCreate(pydantic.BaseModel):
    title: str = pydantic.Field(min_length=1, max_length=200)
    content: str = pydantic.Field(min_length=1)
    tags: list[str] = pydantic.Field(
        default_factory=list,
        description='Tag slugs to attach. Must already exist in the org.',
    )


class DocumentListResponse(pydantic.BaseModel):
    data: list[DocumentResponse]


def _str_list(value: typing.Any) -> list[str]:
    if not isinstance(value, list):
        return []
    items = typing.cast('list[object]', value)
    return [str(v) for v in items]


def _parse_document_row(
    record: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    document: dict[str, typing.Any] = graph.parse_agtype(record['n'])
    project: dict[str, typing.Any] | None = graph.parse_agtype(record['p'])
    team: dict[str, typing.Any] | None = graph.parse_agtype(record['team'])
    project_type: dict[str, typing.Any] | None = graph.parse_agtype(
        record['pt']
    )
    user: dict[str, typing.Any] | None = graph.parse_agtype(record['u'])
    agent: dict[str, typing.Any] | None = graph.parse_agtype(record['ag'])
    initiative: dict[str, typing.Any] | None = graph.parse_agtype(
        record['ini']
    )
    ptype_names = _str_list(graph.parse_agtype(record['ptype_names']))
    author: dict[str, typing.Any] | None = graph.parse_agtype(record['author'])
    tags = org_tags.parse_refs(graph.parse_agtype(record['tags']))

    attached: dict[str, typing.Any] | None = None
    if project:
        attached = {
            'kind': 'project',
            'id': str(project.get('id', '')),
            'name': str(project.get('name', '')),
            'team': str(team.get('name', '')) if team else None,
            'project_types': ptype_names,
        }
    elif project_type:
        attached = {
            'kind': 'project_type',
            'id': str(project_type.get('slug', '')),
            'name': str(project_type.get('name', '')),
        }
    elif user:
        attached = {
            'kind': 'user',
            'id': str(user.get('email', '')),
            'name': str(user.get('display_name', '')),
        }
    elif agent:
        attached = {
            'kind': 'agent',
            'id': str(agent.get('slug', '')),
            'name': str(agent.get('name', '')),
        }
    elif initiative:
        attached = {
            'kind': 'initiative',
            'id': str(initiative.get('key', '')),
            'name': str(initiative.get('name', '')),
        }

    document['project_id'] = project.get('id', '') if project else None
    document['attached_to'] = attached
    document['tags'] = tags
    linked: list[dict[str, typing.Any]] = (
        graph.parse_agtype(record.get('linked')) or []
    )
    document['initiatives'] = [
        DocumentInitiative(key=str(i['key']), name=str(i['name']))
        for i in linked
    ]
    document['comment_count'] = int(
        graph.parse_agtype(record['comment_count']) or 0
    )
    document['like_count'] = int(graph.parse_agtype(record['like_count']) or 0)
    document['liked_by_me'] = bool(graph.parse_agtype(record['liked_by_me']))
    document['created_by_name'] = (
        str(author.get('display_name', '')) or None if author else None
    )
    # Defaults for rows written before these columns landed.
    document['is_pinned'] = bool(document.get('is_pinned', False))
    document['title'] = str(document.get('title') or '')
    document['version'] = int(document.get('version') or 1)
    return document


# Scopes the document to the org by its ``BELONGS_TO`` edge and
# resolves its attachment target (none for the document of a deleted
# user). Requires ``o`` (the org) and ``n`` (the document) in scope;
# emits ``n, o, p, team, pt, u, ag``. Filter fragments are appended to the
# WHERE clause by callers.
_ATTACHMENT_MATCH: typing.LiteralString = """
    MATCH (n)-[:BELONGS_TO]->(o)
    OPTIONAL MATCH (n)-[:ATTACHED_TO]->(p:Project)
    OPTIONAL MATCH (p)-[:OWNED_BY]->(team:Team)
    OPTIONAL MATCH (n)-[:ATTACHED_TO]->(pt:ProjectType)
    OPTIONAL MATCH (n)-[:ATTACHED_TO]->(u:User)
    OPTIONAL MATCH (n)-[:ATTACHED_TO]->(ag:Agent)
    WITH n, o, p, team, pt, u, ag
    WHERE n IS NOT NULL
"""

# Enrichment tail used by every query that returns a document. Runs
# with ``n, p, team, pt, u, ag`` in scope and emits the full column set.
# Aggregates run stepwise so each OPTIONAL MATCH cannot multiply the
# rows of the next. Callers must bind ``principal`` (the caller's
# email, or '' for an unattributed read) so ``liked_by_me`` resolves.
_ENRICH_TAIL: typing.LiteralString = """
    OPTIONAL MATCH (n)-[:ATTACHED_TO]->(ini:Initiative)
    OPTIONAL MATCH (p)-[:TYPE]->(ptype:ProjectType)
    WITH n, p, team, pt, u, ag, ini,
         collect(CASE WHEN ptype IS NOT NULL
                      THEN ptype.name END) AS raw_ptype_names
    WITH n, p, team, pt, u, ag, ini,
         [x IN raw_ptype_names WHERE x IS NOT NULL] AS ptype_names
    OPTIONAL MATCH (n)-[:TAGGED_WITH]->(tag:Tag)
    WITH n, p, team, pt, u, ag, ini, ptype_names,
         collect(CASE WHEN tag IS NOT NULL
                      THEN tag{{.name, .slug, .color}}
                      END) AS raw_tags
    WITH n, p, team, pt, u, ag, ini, ptype_names,
         [t IN raw_tags WHERE t IS NOT NULL] AS tags
    OPTIONAL MATCH (c:Comment)-[:IN_THREAD]->(:CommentThread)
          -[:ON_DOCUMENT]->(n)
    WITH n, p, team, pt, u, ag, ini, ptype_names, tags,
         count(c) AS comment_count
    OPTIONAL MATCH (liker:User)-[:LIKED]->(n)
    WITH n, p, team, pt, u, ag, ini, ptype_names, tags, comment_count,
         count(DISTINCT liker) AS like_count
    OPTIONAL MATCH (me:User {{email: {principal}}})-[:LIKED]->(n)
    WITH n, p, team, pt, u, ag, ini, ptype_names, tags, comment_count,
         like_count, count(me) > 0 AS liked_by_me
    OPTIONAL MATCH (author:User {{email: n.created_by}})
    OPTIONAL MATCH (n)-[:LINKED_TO]->(li:Initiative)
    WITH n, p, team, pt, u, ag, ini, ptype_names, tags, comment_count,
         like_count, liked_by_me, author,
         collect(CASE WHEN li IS NOT NULL
                      THEN li{{.key, .name}} END) AS raw_linked
    RETURN n, p, team, pt, u, ag, ini, ptype_names, tags, comment_count,
           like_count, liked_by_me, author,
           [x IN raw_linked WHERE x IS NOT NULL] AS linked
"""

_DOCUMENT_COLUMNS: list[str] = [
    'n',
    'p',
    'team',
    'pt',
    'u',
    'ag',
    'ini',
    'ptype_names',
    'tags',
    'comment_count',
    'like_count',
    'liked_by_me',
    'author',
    'linked',
]


#: Binds a document to ``n``, for :mod:`imbi.api.tags`.
_DOCUMENT_NODE: typing.LiteralString = (
    'MATCH (n:Document {{id: {document_id}}})'
)


_DOCUMENT_CREATE_FRAGMENT: typing.LiteralString = """
    CREATE (n:Document {{
        id: {id},
        title: {title},
        content: {content},
        created_by: {created_by},
        created_at: {created_at},
        is_pinned: {is_pinned},
        version: 1
    }})
    CREATE (n)-[:ATTACHED_TO]->(target)
    CREATE (n)-[:BELONGS_TO]->(o)
"""
_RETURN_ID: typing.LiteralString = '\n    RETURN n.id AS id\n'


async def vertex_id(
    db: graph.Pool,
    label: typing.Literal['Agent', 'ProjectType'],
    org_slug: str,
    slug: str,
) -> str | None:
    """The id of the org's agent or project type with ``slug``, the
    target of :func:`attachment_lock_key`."""
    query: typing.LiteralString = (
        """
        MATCH (n:Agent {{slug: {slug}}})
              -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
        RETURN n.id AS id
        """
        if label == 'Agent'
        else """
        MATCH (n:ProjectType {{slug: {slug}}})
              -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
        RETURN n.id AS id
        """
    )
    records = await db.execute(
        query, {'slug': slug, 'org_slug': org_slug}, ['id']
    )
    return str(graph.parse_agtype(records[0]['id'])) if records else None


def attachment_lock_key(
    kind: typing.Literal['project', 'project_type', 'agent'], target: str
) -> str:
    """The advisory lock key of the vertex that documents attach to.

    ``target`` is the vertex id. A slug is not a key: a rename of the
    vertex or of its organization would change the key while a delete
    holds it. An id is not unique (a create can set it), so the create
    and the delete still match the slugs as well; after a rename they
    match nothing.

    :func:`delete_attached` holds it exclusively and a document create
    holds it shared, so a create cannot commit a document between the
    sweep of the attached documents and the delete of the vertex. User
    documents need no key: no user delete sweeps them.
    """
    return f'document-attachment:{kind}:{target}'


async def _create_document_impl(
    db: graph.Pool,
    auth: permissions.AuthContext,
    background_tasks: fastapi.BackgroundTasks,
    org_slug: str,
    data: DocumentCreate,
    anchor_match: typing.LiteralString,
    anchor_params: dict[str, typing.Any],
    not_found_detail: str,
    lock_key: str | None = None,
) -> dict[str, typing.Any]:
    """Create a document attached to ``target``, in the org ``o``.

    With ``lock_key`` (see :func:`attachment_lock_key`), the create
    waits for a delete of the target that is in progress, and then
    finds no target.
    """
    tag_slugs = list(dict.fromkeys(data.tags))
    await org_tags.require_ids(db, org_slug, tag_slugs)

    now = datetime.datetime.now(datetime.UTC)
    document_id = nanoid.generate()
    create = graph_cypher.Statement(
        anchor_match + _DOCUMENT_CREATE_FRAGMENT + _RETURN_ID,
        {
            **anchor_params,
            'org_slug': org_slug,
            'id': document_id,
            'title': data.title,
            'content': data.content,
            'created_by': auth.principal_name,
            'created_at': now.isoformat(),
            'is_pinned': False,
        },
        expect_rows=True,
    )
    try:
        await db._execute_batch(  # pyright: ignore[reportPrivateUsage]
            [create], shared_lock=lock_key
        )
    except graph.StatementMatchedNothing:
        raise fastapi.HTTPException(
            status_code=404, detail=not_found_detail
        ) from None

    if tag_slugs:
        await org_tags.execute(
            db,
            [
                org_tags.attach_statement(
                    _DOCUMENT_NODE,
                    {'document_id': document_id},
                    org_slug,
                    tag_slugs,
                )
            ],
        )

    # Snapshot capture is best-effort and independent of the response,
    # so run it after the response instead of adding ClickHouse latency
    # (or outage stalls) to the save path.
    background_tasks.add_task(
        _document_history.record_created,
        document_id=document_id,
        title=data.title,
        content=data.content,
        tags=tag_slugs,
        created_by=auth.principal_name,
        created_at=now,
    )
    # Embedding a long markdown document costs a chunked model run,
    # so it runs after the response for the same reason.
    background_tasks.add_task(
        _search_index.index,
        db,
        models.Document,
        document_id,
    )

    document = await fetch_document(db, org_slug, document_id)
    if document is None:
        raise fastapi.HTTPException(
            status_code=500,
            detail='Document created but could not be read back',
        )
    return document


@documents_project_router.post(
    '/', status_code=201, response_model=DocumentResponse
)
async def create_document(
    org_slug: str,
    project_id: str,
    data: DocumentCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:create')),
    ],
    background_tasks: fastapi.BackgroundTasks,
) -> dict[str, typing.Any]:
    """Create a document attached to a project, optionally with tags."""
    anchor: typing.LiteralString = """
    MATCH (target:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    """
    return await _create_document_impl(
        db,
        auth,
        background_tasks,
        org_slug,
        data,
        anchor,
        {'project_id': project_id},
        f'Project {project_id!r} not found',
        attachment_lock_key('project', project_id),
    )


@documents_project_type_router.post(
    '/', status_code=201, response_model=DocumentResponse
)
async def create_project_type_document(
    org_slug: str,
    type_slug: str,
    data: DocumentCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:create')),
    ],
    background_tasks: fastapi.BackgroundTasks,
) -> dict[str, typing.Any]:
    """Create a document attached to a project type."""
    not_found = f'Project type {type_slug!r} not found'
    type_id = await vertex_id(db, 'ProjectType', org_slug, type_slug)
    if type_id is None:
        raise fastapi.HTTPException(status_code=404, detail=not_found)
    anchor: typing.LiteralString = """
    MATCH (target:ProjectType {{id: {type_id}, slug: {type_slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    """
    return await _create_document_impl(
        db,
        auth,
        background_tasks,
        org_slug,
        data,
        anchor,
        {'type_id': type_id, 'type_slug': type_slug},
        not_found,
        attachment_lock_key('project_type', type_id),
    )


@documents_user_router.post(
    '/', status_code=201, response_model=DocumentResponse
)
async def create_user_document(
    org_slug: str,
    email: str,
    data: DocumentCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:create')),
    ],
    background_tasks: fastapi.BackgroundTasks,
) -> dict[str, typing.Any]:
    """Create a document attached to a user (org member)."""
    anchor: typing.LiteralString = """
    MATCH (target:User {{email: {email}}})
          -[:MEMBER_OF]->(o:Organization {{slug: {org_slug}}})
    """
    return await _create_document_impl(
        db,
        auth,
        background_tasks,
        org_slug,
        data,
        anchor,
        {'email': email},
        f'User {email!r} not found',
    )


@documents_agent_router.post(
    '/', status_code=201, response_model=DocumentResponse
)
async def create_agent_document(
    org_slug: str,
    agent_slug: str,
    data: DocumentCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:create')),
    ],
    background_tasks: fastapi.BackgroundTasks,
) -> dict[str, typing.Any]:
    """Create a document attached to an agent."""
    not_found = f'Agent {agent_slug!r} not found'
    agent_id = await vertex_id(db, 'Agent', org_slug, agent_slug)
    if agent_id is None:
        raise fastapi.HTTPException(status_code=404, detail=not_found)
    anchor: typing.LiteralString = """
    MATCH (target:Agent {{id: {agent_id}, slug: {agent_slug}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    """
    return await _create_document_impl(
        db,
        auth,
        background_tasks,
        org_slug,
        data,
        anchor,
        {'agent_id': agent_id, 'agent_slug': agent_slug},
        not_found,
        attachment_lock_key('agent', agent_id),
    )


@documents_initiative_router.post(
    '/', status_code=201, response_model=DocumentResponse
)
async def create_initiative_document(
    org_slug: str,
    key: str,
    data: DocumentCreate,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:create')),
    ],
    background_tasks: fastapi.BackgroundTasks,
) -> dict[str, typing.Any]:
    """Create a document attached to an initiative."""
    anchor: typing.LiteralString = """
    MATCH (target:Initiative {{key: {key}}})
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    """
    return await _create_document_impl(
        db,
        auth,
        background_tasks,
        org_slug,
        data,
        anchor,
        {'key': key.upper()},
        f'Initiative {key!r} not found',
    )


_LINK: typing.LiteralString = """
MATCH (o:Organization {{slug: {org_slug}}})
MATCH (i:Initiative {{key: {key}}})-[:BELONGS_TO]->(o)
MATCH (n:Document {{id: {document_id}}})-[:BELONGS_TO]->(o)
WHERE NOT EXISTS((n)-[:ATTACHED_TO]->(i))
MERGE (n)-[:LINKED_TO]->(i)
RETURN n.id AS id
"""

_UNLINK: typing.LiteralString = """
MATCH (o:Organization {{slug: {org_slug}}})
MATCH (n:Document {{id: {document_id}}})-[:BELONGS_TO]->(o)
MATCH (n)-[e:LINKED_TO]->(:Initiative {{key: {key}}})-[:BELONGS_TO]->(o)
DELETE e
RETURN n.id AS id
"""


@documents_initiative_router.put('/{document_id}', status_code=204)
async def link_initiative_document(
    org_slug: str,
    key: str,
    document_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('initiative:write')),
    ],
) -> None:
    """Link a document of the organization to an initiative (A18). The
    document stays where it is, and can link to more than one initiative.

    Raises:
        404: No such initiative or document in the organization, or the
            document belongs to the initiative already.

    """
    found = await db.execute(
        _LINK,
        {'org_slug': org_slug, 'key': key.upper(), 'document_id': document_id},
        ['id'],
    )
    if not found:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'No document {document_id!r} to link to {key!r}: one of'
                ' them is not in the organization, or the document'
                ' belongs to the initiative already'
            ),
        )


@documents_initiative_router.delete('/{document_id}', status_code=204)
async def unlink_initiative_document(
    org_slug: str,
    key: str,
    document_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('initiative:write')),
    ],
) -> None:
    """Remove the link of a document to an initiative. The document
    stays. A document of the initiative itself is not a link.

    Raises:
        404: The document is not linked to the initiative.

    """
    found = await db.execute(
        _UNLINK,
        {'org_slug': org_slug, 'key': key.upper(), 'document_id': document_id},
        ['id'],
    )
    if not found:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Document {document_id!r} is not linked to {key!r}',
        )


async def _list_documents_impl(
    *,
    request: fastapi.Request,
    db: graph.Pool,
    org_slug: str,
    project_id: str | None = None,
    project_type_slug: str | None = None,
    user_email: str | None = None,
    agent_slug: str | None = None,
    initiative_key: str | None = None,
    tag_slug: str | None = None,
    limit: int,
    cursor: str | None,
    principal: str = '',
    include_agents: bool = False,
) -> fastapi.Response:
    if limit < 1 or limit > MAX_LIMIT:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'limit must be 1..{MAX_LIMIT}',
        )

    attachment_filters = sum(
        value is not None
        for value in (
            project_id,
            project_type_slug,
            user_email,
            agent_slug,
            initiative_key,
        )
    )
    if attachment_filters > 1:
        raise fastapi.HTTPException(
            status_code=400,
            detail='Only one attachment filter (project, project_type, '
            'user, agent, initiative) may be specified at a time',
        )

    params: dict[str, typing.Any] = {
        'org_slug': org_slug,
        'row_limit': limit + 1,
        'principal': principal,
    }
    filters = ''
    if project_id is not None:
        filters += ' AND p.id = {project_id}'
        params['project_id'] = project_id
    if project_type_slug is not None:
        filters += ' AND pt.slug = {project_type_slug}'
        params['project_type_slug'] = project_type_slug
    if user_email is not None:
        filters += ' AND u.email = {user_email}'
        params['user_email'] = user_email
    if agent_slug is not None:
        filters += ' AND ag.slug = {agent_slug}'
        params['agent_slug'] = agent_slug
    elif not include_agents:
        filters += ' AND ag IS NULL'

    initiative_match = ''
    if initiative_key is not None:
        initiative_match = (
            ' MATCH (li:Initiative {{key: {initiative_key}}})'
            ' WHERE EXISTS((n)-[:ATTACHED_TO]->(li))'
            ' OR EXISTS((n)-[:LINKED_TO]->(li))'
        )
        params['initiative_key'] = initiative_key.upper()
    tag_match = ''
    if tag_slug is not None:
        tag_match = (
            ' MATCH (n)-[:TAGGED_WITH]->'
            '(:Tag {{slug: {tag_slug}}})-[:BELONGS_TO]->(o)'
        )
        params['tag_slug'] = tag_slug

    cursor_clause = ''
    if cursor is not None:
        decoded = decode_cursor(cursor)
        if decoded is None:
            raise fastapi.HTTPException(
                status_code=400, detail='Invalid cursor'
            )
        cursor_ts, cursor_id = decoded
        cursor_clause = (
            ' AND (n.created_at < {cursor_ts}'
            ' OR (n.created_at = {cursor_ts} AND n.id < {cursor_id}))'
        )
        params['cursor_ts'] = cursor_ts.isoformat()
        params['cursor_id'] = cursor_id

    query: str = (
        """
    MATCH (o:Organization {{slug: {org_slug}}})
    MATCH (n:Document)"""
        + initiative_match
        + tag_match
        + _ATTACHMENT_MATCH
        + filters
        + cursor_clause
        + """
    WITH DISTINCT n, p, team, pt, u, ag,
         n.created_at AS sort_ts, n.id AS sort_id
    ORDER BY sort_ts DESC, sort_id DESC
    LIMIT {row_limit}
    """
        + _ENRICH_TAIL
    )

    records = await db.execute(query, params, columns=_DOCUMENT_COLUMNS)
    next_cursor: str | None = None
    parsed = [_parse_document_row(r) for r in records]
    if len(parsed) > limit:
        parsed = parsed[:limit]
        last = parsed[-1]
        last_ts = last['created_at']
        if isinstance(last_ts, str):
            last_ts = datetime.datetime.fromisoformat(last_ts)
        next_cursor = encode_cursor(last_ts, last['id'])

    adapter = pydantic.TypeAdapter(list[DocumentResponse])
    response = fastapi.responses.JSONResponse(
        {
            'data': adapter.dump_python(
                [DocumentResponse.model_validate(n) for n in parsed],
                mode='json',
            )
        }
    )
    response.headers['Link'] = build_link_header(request, next_cursor)
    return response


@documents_router.get('/', response_model=DocumentListResponse)
async def list_documents(
    request: fastapi.Request,
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:read')),
    ],
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    tag: str | None = None,
    project_id: str | None = None,
    project_type: str | None = None,
    user: str | None = None,
    include_agents: bool = False,
) -> fastapi.Response:
    """Org-wide document index.

    Filter by tag slug, project id, project-type slug, and/or user
    email. Agent documents are left out unless ``include_agents`` is
    true.
    """
    return await _list_documents_impl(
        request=request,
        db=db,
        org_slug=org_slug,
        principal=auth.principal_name,
        project_id=project_id,
        project_type_slug=project_type,
        user_email=user,
        tag_slug=tag,
        limit=limit,
        cursor=cursor,
        include_agents=include_agents,
    )


@documents_project_router.get('/', response_model=DocumentListResponse)
async def list_project_documents(
    request: fastapi.Request,
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:read')),
    ],
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    tag: str | None = None,
) -> fastapi.Response:
    """List documents attached to a specific project."""
    return await _list_documents_impl(
        request=request,
        db=db,
        org_slug=org_slug,
        principal=auth.principal_name,
        project_id=project_id,
        tag_slug=tag,
        limit=limit,
        cursor=cursor,
    )


@documents_project_type_router.get('/', response_model=DocumentListResponse)
async def list_project_type_documents(
    request: fastapi.Request,
    org_slug: str,
    type_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:read')),
    ],
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    tag: str | None = None,
) -> fastapi.Response:
    """List documents attached to a specific project type."""
    return await _list_documents_impl(
        request=request,
        db=db,
        org_slug=org_slug,
        principal=auth.principal_name,
        project_type_slug=type_slug,
        tag_slug=tag,
        limit=limit,
        cursor=cursor,
    )


@documents_user_router.get('/', response_model=DocumentListResponse)
async def list_user_documents(
    request: fastapi.Request,
    org_slug: str,
    email: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:read')),
    ],
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    tag: str | None = None,
) -> fastapi.Response:
    """List documents attached to a specific user."""
    return await _list_documents_impl(
        request=request,
        db=db,
        org_slug=org_slug,
        principal=auth.principal_name,
        user_email=email,
        tag_slug=tag,
        limit=limit,
        cursor=cursor,
    )


@documents_agent_router.get('/', response_model=DocumentListResponse)
async def list_agent_documents(
    request: fastapi.Request,
    org_slug: str,
    agent_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:read')),
    ],
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    tag: str | None = None,
) -> fastapi.Response:
    """List documents attached to a specific agent."""
    return await _list_documents_impl(
        request=request,
        db=db,
        org_slug=org_slug,
        principal=auth.principal_name,
        agent_slug=agent_slug,
        tag_slug=tag,
        limit=limit,
        cursor=cursor,
    )


@documents_initiative_router.get('/', response_model=DocumentListResponse)
async def list_initiative_documents(
    request: fastapi.Request,
    org_slug: str,
    key: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:read')),
    ],
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    tag: str | None = None,
) -> fastapi.Response:
    """List the documents attached to an initiative."""
    return await _list_documents_impl(
        request=request,
        db=db,
        org_slug=org_slug,
        principal=auth.principal_name,
        initiative_key=key,
        # A linked document can be one of an agent.
        include_agents=True,
        tag_slug=tag,
        limit=limit,
        cursor=cursor,
    )


def _scope_filter(
    project_id: str | None,
) -> tuple[typing.LiteralString, dict[str, typing.Any]]:
    """Optional project constraint for the generic document queries."""
    if project_id is None:
        return '', {}
    return ' AND p.id = {project_id}', {'project_id': project_id}


async def fetch_document(
    db: graph.Pool,
    org_slug: str,
    document_id: str,
    project_id: str | None = None,
    principal: str = '',
) -> dict[str, typing.Any] | None:
    scope, scope_params = _scope_filter(project_id)
    query: str = (
        """
    MATCH (o:Organization {{slug: {org_slug}}})
    MATCH (n:Document {{id: {document_id}}})"""
        + _ATTACHMENT_MATCH
        + scope
        + """
    WITH DISTINCT n, p, team, pt, u, ag
    """
        + _ENRICH_TAIL
    )
    records = await db.execute(
        query,
        {
            'document_id': document_id,
            'org_slug': org_slug,
            'principal': principal,
            **scope_params,
        },
        columns=_DOCUMENT_COLUMNS,
    )
    if not records:
        return None
    return _parse_document_row(records[0])


@documents_router.get('/{document_id}', response_model=DocumentResponse)
async def get_org_document(
    org_slug: str,
    document_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:read')),
    ],
) -> dict[str, typing.Any]:
    """Retrieve a single document regardless of attachment kind."""
    return await fetch_or_404(
        fetch_document,
        db,
        org_slug,
        document_id,
        principal=auth.principal_name,
        detail=f'Document {document_id!r} not found',
    )


@documents_project_router.get(
    '/{document_id}', response_model=DocumentResponse
)
async def get_document(
    org_slug: str,
    project_id: str,
    document_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:read')),
    ],
) -> dict[str, typing.Any]:
    """Retrieve a single project document."""
    return await fetch_or_404(
        fetch_document,
        db,
        org_slug,
        document_id,
        project_id,
        principal=auth.principal_name,
        detail=f'Document {document_id!r} not found',
    )


class DocumentUpdate(pydantic.BaseModel):
    title: str | None = pydantic.Field(
        default=None, min_length=1, max_length=200
    )
    content: str | None = pydantic.Field(default=None, min_length=1)
    tags: list[str] | None = None
    is_pinned: bool | None = None


def _resolve_patched_field(
    field: str,
    touched: set[str],
    new_value: typing.Any,
    fallback: typing.Any,
) -> typing.Any:
    """Return the resolved value for a non-nullable field after a JSON Patch.

    If the patch touched ``field`` and ``new_value`` is ``None`` (an explicit
    ``null``), raise 400 — silent no-ops would make the response disagree with
    the patch document. Otherwise return ``new_value`` when touched, else
    ``fallback``.
    """
    if field in touched:
        if new_value is None:
            raise fastapi.HTTPException(
                status_code=400, detail=f'{field} cannot be null'
            )
        return new_value
    return fallback


async def patch_document_impl(
    db: graph.Pool,
    auth: permissions.AuthContext,
    background_tasks: fastapi.BackgroundTasks,
    org_slug: str,
    document_id: str,
    operations: list[json_patch.PatchOperation],
    project_id: str | None = None,
) -> dict[str, typing.Any]:
    existing = await fetch_or_404(
        fetch_document,
        db,
        org_slug,
        document_id,
        project_id,
        detail=f'Document {document_id!r} not found',
    )

    current = {
        'title': str(existing.get('title') or ''),
        'content': existing['content'],
        'tags': [t['slug'] for t in existing.get('tags', [])],
        'is_pinned': bool(existing.get('is_pinned', False)),
    }
    patched = json_patch.apply_patch(
        current, operations, _DOCUMENT_READONLY_PATHS
    )
    # Only validate fields the patch actually touched. The merged ``patched``
    # dict carries every field from ``current`` (incl. legacy values that
    # may not satisfy ``DocumentUpdate`` constraints), so validating it whole
    # would reject a ``/is_pinned`` patch on a document with an empty title.
    touched: set[str] = set()
    for op in operations:
        if op.path.startswith('/'):
            head = op.path.split('/', 2)[1]
            if head:
                touched.add(head)
    try:
        update = DocumentUpdate(
            **{k: patched[k] for k in touched if k in patched}
        )
    except pydantic.ValidationError as e:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    # Use ``touched`` (not ``is not None``) so that explicit ``null`` values
    # in the patch document are rejected rather than silently treated as
    # "field omitted". ``apply_patch()`` preserves explicit nulls, so the
    # PATCH result must agree with the patch document.
    new_title = _resolve_patched_field(
        'title', touched, update.title, str(existing.get('title') or '')
    )
    new_content = _resolve_patched_field(
        'content', touched, update.content, existing['content']
    )
    # Replace tag edges only when an op actually targeted ``/tags``.
    replace_tags = 'tags' in touched
    new_tags: list[str] = (
        list(dict.fromkeys(update.tags or []))
        if replace_tags
        else [t['slug'] for t in existing.get('tags', [])]
    )
    if replace_tags:
        await org_tags.require_ids(db, org_slug, new_tags)
    new_is_pinned = _resolve_patched_field(
        'is_pinned',
        touched,
        update.is_pinned,
        bool(existing.get('is_pinned', False)),
    )

    return await apply_document_update(
        db,
        auth,
        background_tasks,
        org_slug,
        document_id,
        existing,
        title=new_title,
        content=new_content,
        tags=new_tags,
        replace_tags=replace_tags,
        is_pinned=new_is_pinned,
        project_id=project_id,
    )


async def apply_document_update(
    db: graph.Pool,
    auth: permissions.AuthContext,
    background_tasks: fastapi.BackgroundTasks,
    org_slug: str,
    document_id: str,
    existing: dict[str, typing.Any],
    *,
    title: str,
    content: str,
    tags: list[str],
    replace_tags: bool,
    is_pinned: bool,
    project_id: str | None = None,
    change_kind: _document_history.ChangeKind = 'update',
) -> dict[str, typing.Any]:
    """Write resolved field values to a document and record the version.

    The update core shared by the JSON Patch endpoints and version
    restore. Callers are responsible for tag-slug validation or
    filtering; unknown slugs are silently skipped by edge creation.
    The version counter is bumped atomically in the graph when
    title/content/tags changed, so concurrent saves get distinct
    version numbers and every save survives in the history.
    """
    content_changed = _document_history.has_changed(
        existing, title, content, tags
    )
    # Tags are not embedded, so a tag-only edit -- which still cuts a new
    # version -- must not re-chunk and re-embed the whole document.
    text_changed = (
        title != str(existing.get('title') or '')
        or content != existing['content']
    )

    scope, scope_params = _scope_filter(project_id)
    now = datetime.datetime.now(datetime.UTC)
    set_query: str = (
        """
    MATCH (o:Organization {{slug: {org_slug}}})
    MATCH (n:Document {{id: {document_id}}})"""
        + _ATTACHMENT_MATCH
        + scope
        + """
    SET n.title = {title},
        n.content = {content},
        n.updated_by = {updated_by},
        n.updated_at = {updated_at},
        n.is_pinned = {is_pinned},
        n.version = coalesce(n.version, 1) + {version_bump}
    RETURN n.id AS id, n.version AS version
    """
    )
    records = await db.execute(
        set_query,
        {
            'org_slug': org_slug,
            'document_id': document_id,
            'title': title,
            'content': content,
            'updated_by': auth.principal_name,
            'updated_at': now.isoformat(),
            'is_pinned': is_pinned,
            'version_bump': 1 if content_changed else 0,
            **scope_params,
        },
        columns=['id', 'version'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Document {document_id!r} not found'
        )
    new_version = int(graph.parse_agtype(records[0]['version']) or 1)

    if replace_tags:
        await org_tags.execute(
            db,
            org_tags.replace_statements(
                _DOCUMENT_NODE, {'document_id': document_id}, org_slug, tags
            ),
        )

    if text_changed:
        # A new version of a spec wakes the PM agent of its initiatives.
        # A change of the tags only does not. The wake is best-effort:
        # a failure must not stop the history and the search index.
        try:
            await initiatives.wake_for_document(
                db, org_slug, existing, title, new_version
            )
        except Exception:
            LOGGER.exception('Cannot wake the PM agent for %s', document_id)
    if content_changed:
        # Snapshot capture is best-effort and independent of the
        # response, so run it after the response instead of adding
        # ClickHouse latency (or outage stalls) to the save path.
        background_tasks.add_task(
            _document_history.record_updated,
            document_id=document_id,
            previous=existing,
            new_version=new_version,
            title=title,
            content=content,
            tags=tags,
            change_kind=change_kind,
            updated_by=auth.principal_name,
            updated_at=now,
        )

    if text_changed:
        background_tasks.add_task(
            _search_index.index,
            db,
            models.Document,
            document_id,
        )

    document = await fetch_document(db, org_slug, document_id, project_id)
    if document is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Document {document_id!r} not found'
        )
    return document


@documents_router.patch('/{document_id}', response_model=DocumentResponse)
async def patch_org_document(
    org_slug: str,
    document_id: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:write')),
    ],
    background_tasks: fastapi.BackgroundTasks,
) -> dict[str, typing.Any]:
    """Update a document via JSON Patch regardless of attachment kind."""
    return await patch_document_impl(
        db, auth, background_tasks, org_slug, document_id, operations
    )


@documents_project_router.patch(
    '/{document_id}', response_model=DocumentResponse
)
async def patch_document(
    org_slug: str,
    project_id: str,
    document_id: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:write')),
    ],
    background_tasks: fastapi.BackgroundTasks,
) -> dict[str, typing.Any]:
    """Update document content and/or tag attachments via JSON Patch."""
    return await patch_document_impl(
        db,
        auth,
        background_tasks,
        org_slug,
        document_id,
        operations,
        project_id,
    )


async def _delete_document_impl(
    db: graph.Pool,
    org_slug: str,
    document_id: str,
    project_id: str | None = None,
) -> None:
    scope, scope_params = _scope_filter(project_id)
    query: str = (
        """
    MATCH (o:Organization {{slug: {org_slug}}})
    MATCH (n:Document {{id: {document_id}}})"""
        + _ATTACHMENT_MATCH
        + scope
        + """
    DETACH DELETE n
    RETURN 1 AS deleted
    """
    )
    records = await db.execute(
        query,
        {
            'document_id': document_id,
            'org_slug': org_slug,
            **scope_params,
        },
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Document {document_id!r} not found'
        )
    await _search_index.drop(db, models.Document, document_id)


_ATTACHED_COMMENTS: typing.LiteralString = """
    MATCH (c:Comment)-[:IN_THREAD]->(:CommentThread)
          -[:ON_DOCUMENT]->(:Document)-[:ATTACHED_TO]->(target)
    WITH c, c.id AS id
    DETACH DELETE c
    RETURN id
"""
_ATTACHED_THREADS: typing.LiteralString = """
    MATCH (t:CommentThread)-[:ON_DOCUMENT]->(:Document)
          -[:ATTACHED_TO]->(target)
    WITH t, t.id AS id
    DETACH DELETE t
    RETURN id
"""
_ATTACHED_DOCUMENTS: typing.LiteralString = """
    MATCH (d:Document)-[:ATTACHED_TO]->(target)
    WITH d, d.id AS id
    DETACH DELETE d
    RETURN id
"""


class _NothingDeleted(Exception):
    """``delete_query`` deleted no vertex. Rolls back the sweeps."""


async def delete_attached(
    db: graph.Graph,
    target_match: typing.LiteralString,
    params: dict[str, typing.Any],
    delete_query: typing.LiteralString,
    columns: list[str],
    lock_key: str,
    before: tuple[typing.LiteralString, ...] = (),
) -> list[dict[str, typing.Any]]:
    """Delete the documents attached to the vertex that
    ``target_match`` binds as ``target``, with their comment threads
    and comments, then run each query of ``before`` and then
    ``delete_query`` to delete the vertex.
    All the deletes run in one transaction: if one fails, or if
    ``delete_query`` returns no rows, no delete occurs. A document
    without its attachment is in no list. The transaction holds
    ``lock_key`` (see :func:`attachment_lock_key`) exclusively, so a
    document create for the same vertex waits for it.

    Returns the rows of ``delete_query``."""

    async def work(
        execute: graph.CypherExecute,
    ) -> tuple[list[dict[str, typing.Any]], ...]:
        comments = await execute(
            target_match + _ATTACHED_COMMENTS, params, ['id']
        )
        await execute(target_match + _ATTACHED_THREADS, params, ['id'])
        documents = await execute(
            target_match + _ATTACHED_DOCUMENTS, params, ['id']
        )
        for query in before:
            await execute(query, params)
        records = await execute(delete_query, params, columns)
        if not records:
            raise _NothingDeleted
        return comments, documents, records

    try:
        comments, documents, records = await db.locked(lock_key, work)
    except _NothingDeleted:
        return []
    await asyncio.gather(
        *(
            _search_index.drop(db, model, str(graph.parse_agtype(r['id'])))
            for model, rows in (
                (models.Comment, comments),
                (models.Document, documents),
            )
            for r in rows
        )
    )
    return records


@documents_router.delete('/{document_id}', status_code=204)
async def delete_org_document(
    org_slug: str,
    document_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:delete')),
    ],
) -> None:
    """Delete a document regardless of attachment kind."""
    await _delete_document_impl(db, org_slug, document_id)


@documents_project_router.delete('/{document_id}', status_code=204)
async def delete_document(
    org_slug: str,
    project_id: str,
    document_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('document:delete')),
    ],
) -> None:
    """Delete a project document."""
    await _delete_document_impl(db, org_slug, document_id, project_id)

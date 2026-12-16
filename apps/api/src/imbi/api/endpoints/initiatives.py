"""Initiative endpoints (ADR 0038).

An initiative is a named body of work that tickets belong to. A change
needs the permission of each field that it changes: ``initiative:level``
for the level, ``initiative:process`` for the guidance and the approval
setting, and ``initiative:write`` for the rest.

Every route needs the caller to be a member of the organization
(``MEMBER_OF``): see :mod:`imbi.api.auth.organizations`.
"""

import asyncio
import datetime
import typing
import uuid
from collections import abc

import fastapi
import pydantic

from imbi.api import initiatives, teams
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import tickets as tickets_api
from imbi.api.endpoints._helpers import (
    conflict_on_unique_violation,
    fetch_or_404,
)
from imbi.api.endpoints._pagination import (
    build_link_header,
    decode_cursor,
    encode_cursor,
)
from imbi.api.tickets import store as ticket_store
from imbi.common import graph, labels
from imbi.common import patch as json_patch

OrgId = organizations.MemberOrgId
Row = initiatives.Row

initiatives_router = fastapi.APIRouter(tags=['Initiatives'])

ReadAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('initiative:read')),
]
WriteAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('initiative:write')),
]

#: Ticket prefixes that are not the key of an initiative or a team.
RESERVED_KEYS = frozenset({'T', 'SWARM', 'IMBI'})

#: The permission that a change of a field needs. A field that is not
#: here needs ``initiative:write``.
FIELD_PERMISSIONS = {
    'level': 'initiative:level',
    'guidance': 'initiative:process',
    'approval': 'initiative:process',
}

# --- Schemas -----------------------------------------------------------


def _no_nul(value: str) -> str:
    # PostgreSQL text cannot hold NUL.
    if '\x00' in value:
        raise ValueError('the text has a NUL character')
    return value


def _key(value: str) -> str:
    value = value.upper()
    if value in RESERVED_KEYS:
        raise ValueError(f'{value} is a reserved key')
    return value


_Text = typing.Annotated[str, pydantic.AfterValidator(_no_nul)]
_Slug = typing.Annotated[
    str,
    pydantic.StringConstraints(min_length=1, max_length=200),
    pydantic.AfterValidator(_no_nul),
]


class InitiativeAssignees(pydantic.BaseModel):
    """The teams, people, and agents that can take the tickets."""

    teams: list[_Slug] = pydantic.Field(
        default_factory=list[str],
        max_length=100,
        description='The slugs of teams of the org.',
    )
    people: list[pydantic.EmailStr] = pydantic.Field(
        default_factory=list[pydantic.EmailStr],
        max_length=100,
        description='The emails of members of the org.',
    )
    agents: list[_Slug] = pydantic.Field(
        default_factory=list[str],
        max_length=100,
        description='The slugs of agents of the org.',
    )


class InitiativeApproval(pydantic.BaseModel):
    """Who approves the proposals of the PM agent. Neither: nobody. Both:
    the agent decides, and can pass the decision to the role."""

    agent: _Slug | None = pydantic.Field(
        default=None, description='The slug of an agent of the org.'
    )
    role: str | None = pydantic.Field(
        default=None,
        max_length=ticket_store.MAX_LABEL_LENGTH,
        description='The name of a role of the initiative.',
    )

    @pydantic.field_validator('role')
    @classmethod
    def _role(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not (name := labels.normalize_label(value)):
            raise ValueError('a role has no letter or digit')
        return name


class InitiativeWrite(pydantic.BaseModel):
    key: str = pydantic.Field(
        pattern=r'^[A-Za-z][A-Za-z0-9]{1,9}$',
        description='The short key, for example ``CSLEAD``: 2 to 10 '
        'letters and digits. Unique in the org.',
    )
    name: _Text = pydantic.Field(min_length=1, max_length=200)
    description: _Text = pydantic.Field(
        default='', max_length=tickets_api.MAX_TEXT_LENGTH
    )
    level: typing.Literal['low', 'medium', 'high'] = 'medium'
    kind: typing.Literal['bounded', 'stream'] = pydantic.Field(
        description='``bounded`` ends and has a target date. ``stream`` '
        'has no end.'
    )
    start_date: datetime.date | None = None
    target_date: datetime.date | None = None
    assignees: InitiativeAssignees = pydantic.Field(
        default_factory=InitiativeAssignees
    )
    roles: tickets_api.Roles = pydantic.Field(
        default_factory=dict[str, pydantic.EmailStr],
        description='The people in named roles, as {role: email}. Each '
        'must be in the org.',
    )
    guidance: _Text = pydantic.Field(
        default='',
        max_length=tickets_api.MAX_TEXT_LENGTH,
        description='How agents handle the initiative.',
    )
    approval: InitiativeApproval = pydantic.Field(
        default_factory=InitiativeApproval
    )

    @pydantic.field_validator('key')
    @classmethod
    def _upper(cls, value: str) -> str:
        return _key(value)

    @pydantic.field_validator('name')
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not (value := value.strip()):
            raise ValueError('the name is blank')
        return value

    @pydantic.model_validator(mode='after')
    def _dates(self) -> typing.Self:
        if (self.kind == 'bounded') != (self.target_date is not None):
            raise ValueError(
                'a bounded initiative has a target date, and a stream does not'
            )
        if (
            self.start_date is not None
            and self.target_date is not None
            and self.target_date < self.start_date
        ):
            raise ValueError('target_date must not be before start_date')
        return self


class Initiative(InitiativeWrite):
    """An initiative. A team or an agent that was deleted shows as its
    id."""

    id: uuid.UUID
    status: typing.Literal['active', 'done', 'cancelled']
    created_by: str
    created_at: datetime.datetime
    updated_at: datetime.datetime


class InitiativeEvent(pydantic.BaseModel):
    id: uuid.UUID
    type: str
    actor_kind: str
    actor: str
    changes: dict[str, typing.Any] = pydantic.Field(
        description='``{field: {from, to}}``.'
    )
    created_at: datetime.datetime


# --- Helpers -----------------------------------------------------------

_AGENTS_BY_ID_QUERY: typing.LiteralString = """
MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{id: {org_id}}})
WHERE a.id IN {values}
RETURN a.id AS key, a.slug AS value
"""

_AGENTS_BY_SLUG_QUERY: typing.LiteralString = """
MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{id: {org_id}}})
WHERE a.slug IN {values}
RETURN a.slug AS key, a.id AS value
"""


def _unprocessable(detail: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(status_code=422, detail=detail)


async def _agents(
    db: graph.Graph,
    org_id: str,
    query: typing.LiteralString,
    values: abc.Iterable[str],
) -> dict[str, str]:
    """Return ``{id: slug}`` or ``{slug: id}`` of agents of the org."""
    if not (wanted := sorted(set(values))):
        return {}
    records = await db.execute(
        query, {'org_id': org_id, 'values': wanted}, ['key', 'value']
    )
    return {
        str(graph.parse_agtype(r['key'])): str(graph.parse_agtype(r['value']))
        for r in records
    }


async def _responses(
    db: graph.Graph, org_id: str, found: list[Row]
) -> list[Initiative]:
    """Return the rows with the slugs of the teams and the agents. One
    that was deleted keeps its id, so that the delete of an agent does
    not turn an approval by an agent into no approval."""
    team_ids = {t for row in found for t in row['assignees']['teams']}
    agent_ids = {a for row in found for a in row['assignees']['agents']} | {
        row['approval']['agent'] for row in found if row['approval']['agent']
    }
    team_refs, agents = await asyncio.gather(
        teams.by_id(db, org_id, sorted(team_ids)),
        _agents(db, org_id, _AGENTS_BY_ID_QUERY, agent_ids),
    )
    slugs = {key: team['slug'] for key, team in team_refs.items()}
    return [
        Initiative.model_validate(
            {
                **row,
                'assignees': {
                    'teams': [
                        slugs.get(t, t) for t in row['assignees']['teams']
                    ],
                    'people': row['assignees']['people'],
                    'agents': [
                        agents.get(a, a) for a in row['assignees']['agents']
                    ],
                },
                'approval': {
                    'agent': agents.get(
                        row['approval']['agent'], row['approval']['agent']
                    ),
                    'role': row['approval']['role'],
                },
            }
        )
        for row in found
    ]


def _ids(
    kind: str, slugs: list[str], found: dict[str, str], known: abc.Set[str]
) -> list[str]:
    """Return the ids of ``slugs``, with no repeats. A value in ``known``
    is the id of a team or an agent that was deleted after the
    initiative named it."""
    for slug in slugs:
        if slug not in found and slug not in known:
            raise _unprocessable(f'{kind} {slug!r} is not in the org')
    return list(dict.fromkeys(found.get(slug, slug) for slug in slugs))


async def _values(
    db: graph.Graph,
    org_slug: str,
    org_id: str,
    data: InitiativeWrite,
    current: Row | None = None,
) -> Row:
    """Return the column values of ``data``, with ids for slugs.

    Raises:
        422: A team, a person, or an agent is not in the org.

    """
    known = current or {
        'assignees': {'teams': [], 'people': [], 'agents': []},
        'roles': {},
        'approval': {'agent': None, 'role': None},
    }
    assignees = data.assignees
    approver = [data.approval.agent] if data.approval.agent else []
    team_ids, agent_ids, *_ = await asyncio.gather(
        teams.ids_by_slug(db, org_id, assignees.teams),
        _agents(
            db,
            org_id,
            _AGENTS_BY_SLUG_QUERY,
            [*assignees.agents, *approver],
        ),
        tickets_api.role_members(db, org_slug, data.roles, known['roles']),
        tickets_api.role_members(
            db,
            org_slug,
            {email: email for email in assignees.people},
            {email: email for email in known['assignees']['people']},
        ),
    )
    return {
        **data.model_dump(),
        'assignees': {
            'teams': _ids(
                'Team',
                assignees.teams,
                team_ids,
                set(known['assignees']['teams']),
            ),
            'people': list(dict.fromkeys(assignees.people)),
            'agents': _ids(
                'Agent',
                assignees.agents,
                agent_ids,
                set(known['assignees']['agents']),
            ),
        },
        'approval': {
            'agent': next(
                iter(
                    _ids(
                        'Agent',
                        approver,
                        agent_ids,
                        {known['approval']['agent'] or ''},
                    )
                ),
                None,
            ),
            'role': data.approval.role,
        },
    }


def _authorize(
    auth: permissions.AuthContext, fields: abc.Collection[str]
) -> None:
    """Raise 403 unless the caller can change each of ``fields``."""
    for field in sorted(fields):
        needed = FIELD_PERMISSIONS.get(field, 'initiative:write')
        if not auth.is_admin and not permissions.holds(
            needed, auth.permissions
        ):
            raise fastapi.HTTPException(
                status_code=403, detail=f'A change of {field} needs {needed}'
            )
    # A limit on agents (ADR 0040).
    if 'approval' in fields and auth.user is None:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Only a person can change the approval setting',
        )


def _actor(auth: permissions.AuthContext) -> initiatives.Actor:
    return initiatives.Actor(
        'system' if auth.user is None else 'human', auth.principal_name
    )


def _changes(
    before: dict[str, typing.Any], after: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    return {
        field: {'from': before.get(field), 'to': value}
        for field, value in after.items()
        if before.get(field) != value
    }


def _conflict(key: str) -> typing.ContextManager[None]:
    return conflict_on_unique_violation(
        f'The key {key} is in use in the organization'
    )


async def _initiative(db: graph.Graph, org_id: str, key: str) -> Row:
    return await fetch_or_404(
        initiatives.get,
        db,
        org_id,
        key.upper(),
        detail=f'Initiative {key!r} not found',
    )


# --- Routes ------------------------------------------------------------


@initiatives_router.get('/')
async def list_initiatives(
    org_id: OrgId, db: graph.Pool, _: ReadAuth
) -> list[Initiative]:
    """Return the initiatives of the organization, by name."""
    return await _responses(db, org_id, await initiatives.list_all(db, org_id))


@initiatives_router.post('/', status_code=201)
async def create_initiative(
    org_slug: str,
    org_id: OrgId,
    data: InitiativeWrite,
    db: graph.Pool,
    auth: WriteAuth,
) -> Initiative:
    """Make an initiative.

    Raises:
        403: The level is not ``medium`` and the caller does not have
            ``initiative:level``, or there is guidance or an approval
            setting and the caller does not have ``initiative:process``.
            Or the caller is not a person and sets the approval.
        409: The key is in use.
        422: A team, a person, or an agent is not in the org.

    """
    after = data.model_dump(mode='json')
    defaults = InitiativeWrite(
        key=data.key, name=data.name, kind='stream'
    ).model_dump(mode='json')
    _authorize(auth, _changes(defaults, after).keys() & FIELD_PERMISSIONS)
    values = await _values(db, org_slug, org_id, data)
    with _conflict(data.key):
        row = await initiatives.create(
            db,
            org_id,
            values,
            _actor(auth),
            _changes({}, after),
        )
    return (await _responses(db, org_id, [row]))[0]


@initiatives_router.get('/{key}')
async def get_initiative(
    org_id: OrgId, key: str, db: graph.Pool, _: ReadAuth
) -> Initiative:
    """Return the initiative with the key ``key``.

    Raises:
        404: No such initiative.

    """
    row = await _initiative(db, org_id, key)
    return (await _responses(db, org_id, [row]))[0]


@initiatives_router.patch('/{key}')
async def patch_initiative(
    org_slug: str,
    org_id: OrgId,
    key: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: ReadAuth,
) -> Initiative:
    """Change an initiative with JSON Patch (RFC 6902).

    The level needs ``initiative:level``, the guidance and the approval
    setting need ``initiative:process``, and each other field needs
    ``initiative:write``.

    Raises:
        400: The patch or its result is not valid.
        403: The caller cannot change one of the fields.
        404: No such initiative.
        409: The key is in use, or the initiative changed during the
            request.
        422: A ``test`` operation failed, or a team, a person, or an
            agent is not in the org.

    """
    row = await _initiative(db, org_id, key)
    current = (await _responses(db, org_id, [row]))[0].model_dump(mode='json')
    before = {field: current[field] for field in initiatives.WRITABLE}
    try:
        data = InitiativeWrite.model_validate(
            json_patch.apply_patch(before, operations)
        )
    except pydantic.ValidationError as e:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors(include_context=False)}',
        ) from e
    changes = _changes(before, data.model_dump(mode='json'))
    if changes:
        _authorize(auth, changes)
        values = await _values(db, org_slug, org_id, data, row)
        with _conflict(data.key):
            updated = await initiatives.update(
                db,
                row,
                {field: values[field] for field in changes},
                _actor(auth),
                changes,
            )
        if updated is None:
            raise fastapi.HTTPException(
                status_code=409,
                detail='The initiative changed during the request; read it '
                'and try again',
            )
        row = updated
    return (await _responses(db, org_id, [row]))[0]


@initiatives_router.get('/{key}/events')
async def list_initiative_events(
    org_id: OrgId,
    key: str,
    request: fastapi.Request,
    response: fastapi.Response,
    db: graph.Pool,
    _: ReadAuth,
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> list[InitiativeEvent]:
    """Return the changes of the initiative, newest first. The ``Link``
    header has the next page.

    Raises:
        400: The cursor is not valid.
        404: No such initiative.

    """
    row = await _initiative(db, org_id, key)
    before = None
    if cursor is not None:
        try:
            created_at, event_id = decode_cursor(cursor) or (None, '')
            if created_at is None:
                raise ValueError('not a cursor')
            before = created_at, uuid.UUID(event_id)
        except ValueError as e:
            raise fastapi.HTTPException(
                status_code=400, detail='Invalid cursor'
            ) from e
    found = await initiatives.events(db, row, limit + 1, before)
    page = found[:limit]
    following = (
        encode_cursor(page[-1]['created_at'], str(page[-1]['id']))
        if len(found) > limit
        else None
    )
    response.headers['Link'] = build_link_header(request, following)
    return [InitiativeEvent.model_validate(event) for event in page]

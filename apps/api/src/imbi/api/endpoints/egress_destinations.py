"""Egress destination routes of an organization (harness egress PRD).

An egress destination is an internal host that the runner pods of the
organization's agents may reach. ``egress_destination:read`` lists
them (the agent editor too); ``egress_destination:write`` changes
them. The egress sync (``/harness/egress-sync``) reads the
destinations of every organization.
"""

import asyncio
import datetime
import typing

import fastapi
import pydantic

from imbi.api import harness
from imbi.api.auth import organizations, permissions
from imbi.api.endpoints import harness as harness_api
from imbi.api.harness import egress as harness_egress
from imbi.common import graph, models

OrgId = organizations.MemberOrgId
Row = dict[str, typing.Any]

egress_destinations_router = fastapi.APIRouter(tags=['Agent Platform'])

ReadAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('egress_destination:read')),
]
WriteAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(
        permissions.require_permission('egress_destination:write')
    ),
]

_AGENTS_QUERY: typing.LiteralString = """
MATCH (a:Agent)-[:BELONGS_TO]->(o:Organization {{id: {org_id}}})
RETURN a.slug AS slug, a.settings AS settings
"""


class _DestinationFields(pydantic.BaseModel):
    @pydantic.field_validator('cidrs', check_fields=False)
    @classmethod
    def _check_cidrs(cls, value: list[str] | None) -> list[str] | None:
        return harness_egress.check_cidrs(value) if value else value

    @pydantic.field_validator('hostnames', check_fields=False)
    @classmethod
    def _check_hostnames(cls, value: list[str] | None) -> list[str] | None:
        return harness_egress.check_hostnames(value) if value else value

    @pydantic.field_validator('ports', check_fields=False)
    @classmethod
    def _check_ports(
        cls, value: list[harness_egress.EgressPort] | None
    ) -> list[harness_egress.EgressPort] | None:
        return None if value is None else harness_egress.check_ports(value)


class EgressDestinationCreate(_DestinationFields):
    slug: models.EgressDestinationSlug
    name: str = pydantic.Field(min_length=1, max_length=200)
    description: str | None = None
    cidrs: list[str] = pydantic.Field(
        default=[],
        description=(
            f'1 to {harness_egress.MAX_CIDRS} IPv4 CIDRs inside the '
            'internal ranges. Not with hostnames.'
        ),
    )
    hostnames: list[str] = pydantic.Field(
        default=[],
        description=(
            f'1 to {harness_egress.MAX_HOSTNAMES} DNS names (at least one '
            'dot, no IP literal, no wildcard) that the egress proxy '
            'accepts. Stored as IDNA A-labels, lower case, without a '
            'trailing dot. Not with cidrs; ports must be 443/TCP.'
        ),
    )
    ports: list[harness_egress.EgressPort] = pydantic.Field(min_length=1)
    global_: bool = pydantic.Field(
        default=False,
        alias='global',
        description='Every chain of the organization gets the destination.',
    )

    @pydantic.model_validator(mode='after')
    def _check_kind(self) -> typing.Self:
        harness_egress.check_kind(self.cidrs, self.hostnames, self.ports)
        return self


class EgressDestinationUpdate(_DestinationFields):
    """A change. The changed destination must still have CIDRs or host
    names, not both; send ``[]`` for the other one to change kind."""

    name: str | None = pydantic.Field(
        default=None, min_length=1, max_length=200
    )
    description: str | None = None
    cidrs: list[str] | None = None
    hostnames: list[str] | None = None
    ports: list[harness_egress.EgressPort] | None = None
    global_: bool | None = pydantic.Field(default=None, alias='global')


class EgressDestinationResponse(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(populate_by_name=True)

    slug: str
    name: str
    description: str | None = None
    cidrs: list[str]
    #: Empty for a CIDR destination.
    hostnames: list[str] = []
    ports: list[harness_egress.EgressPort]
    global_: bool = pydantic.Field(alias='global')
    #: Goes up on each change to ``cidrs``, ``hostnames``, or ``ports``.
    generation: int
    #: The generation whose policy the sync made. Claims give the
    #: destination only when it equals ``generation``. A host name
    #: destination needs no policy, so it always equals ``generation``.
    applied_generation: int | None = None
    pending: bool
    #: The slugs of the organization's agents that have the destination.
    agents: list[str] = []
    created_at: datetime.datetime
    updated_at: datetime.datetime


class EgressDestinationChange(pydantic.BaseModel):
    action: str
    actor: str
    before: dict[str, typing.Any] | None = None
    after: dict[str, typing.Any] | None = None
    created_at: datetime.datetime


async def _agents_by_destination(
    db: graph.Graph, org_id: str
) -> dict[str, list[str]]:
    """The agents of the organization that have each destination."""
    found: dict[str, list[str]] = {}
    for record in await db.execute(
        _AGENTS_QUERY, {'org_id': org_id}, ['slug', 'settings']
    ):
        settings = harness_api.agent_settings(
            graph.parse_agtype(record['settings'])
        )
        for slug in settings.egress_destinations:
            found.setdefault(slug, []).append(
                str(graph.parse_agtype(record['slug']))
            )
    return found


def _responses(
    rows: list[Row], agents: dict[str, list[str]]
) -> list[EgressDestinationResponse]:
    return [
        EgressDestinationResponse.model_validate(
            {
                **row,
                'slug': row['local_slug'],
                'global': row['is_global'],
                'pending': row['applied_generation'] != row['generation'],
                'agents': sorted(agents.get(row['local_slug'], [])),
            }
        )
        for row in rows
    ]


def _not_found(slug: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=404, detail=f'Egress destination {slug!r} not found'
    )


def _conflict(error: str, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=409, detail={'error': error, 'message': message}
    )


def _in_use(slug: str, agents: list[str]) -> fastapi.HTTPException:
    return _conflict(
        'egress_destination_in_use',
        f'Egress destination {slug!r} is used by agents: '
        + ', '.join(sorted(agents)),
    )


def _port_limit(err: harness.EgressPortLimit) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=422,
        detail=(
            f'More than {harness_egress.MAX_PORTS_PER_CIDR} port/protocol '
            f'pairs on CIDR {err} across all egress destinations'
        ),
    )


@egress_destinations_router.get(
    '/', response_model=list[EgressDestinationResponse]
)
async def list_egress_destinations(
    org_id: OrgId, db: graph.Pool, store: harness.Store, _auth: ReadAuth
) -> list[EgressDestinationResponse]:
    """List the live egress destinations of the organization, and the
    agents that have each one."""
    rows, agents = await asyncio.gather(
        store.egress_destinations(org_id), _agents_by_destination(db, org_id)
    )
    return _responses(rows, agents)


@egress_destinations_router.post(
    '/', status_code=201, response_model=EgressDestinationResponse
)
async def create_egress_destination(
    org_id: OrgId,
    data: EgressDestinationCreate,
    db: graph.Pool,
    store: harness.Store,
    auth: WriteAuth,
) -> EgressDestinationResponse:
    """Create an egress destination. Claims give a CIDR destination
    after the egress sync makes its policy, and a host name destination
    at once.

    Raises:
        409: ``egress_destination_exists``.
        422: A CIDR, host name, or port is not valid, both or neither
            of ``cidrs`` and ``hostnames``, a host name destination
            with a port other than 443/TCP, or a CIDR gets more than 24
            port pairs.

    """
    values = {
        'organization_id': org_id,
        'local_slug': data.slug,
        'name': data.name,
        'description': data.description,
        'cidrs': data.cidrs,
        'hostnames': data.hostnames,
        'ports': [p.model_dump() for p in data.ports],
        'is_global': data.global_,
    }
    try:
        row = await store.create_egress_destination(
            values, auth.principal_name
        )
    except harness.EgressDestinationExists as err:
        raise _conflict(
            'egress_destination_exists',
            f'Egress destination {data.slug!r} exists',
        ) from err
    except harness.EgressPortLimit as err:
        raise _port_limit(err) from err
    return _responses([row], await _agents_by_destination(db, org_id))[0]


@egress_destinations_router.get(
    '/{slug}', response_model=EgressDestinationResponse
)
async def get_egress_destination(
    org_id: OrgId,
    slug: str,
    db: graph.Pool,
    store: harness.Store,
    _auth: ReadAuth,
) -> EgressDestinationResponse:
    """Return an egress destination and the agents that have it.

    Raises:
        404: No such live destination.

    """
    row, agents = await asyncio.gather(
        store.egress_destination(org_id, slug),
        _agents_by_destination(db, org_id),
    )
    if row is None:
        raise _not_found(slug)
    return _responses([row], agents)[0]


@egress_destinations_router.patch(
    '/{slug}', response_model=EgressDestinationResponse
)
async def update_egress_destination(
    org_id: OrgId,
    slug: str,
    data: EgressDestinationUpdate,
    db: graph.Pool,
    store: harness.Store,
    auth: WriteAuth,
) -> EgressDestinationResponse:
    """Change an egress destination.

    A change to ``cidrs``, ``hostnames``, or ``ports`` starts a new
    generation: new chains do not get a CIDR destination until the
    sync applies it, and get a host name destination at once. Running
    chains keep the generation that they have.

    Raises:
        404: No such live destination.
        409: ``egress_destination_in_use``: it becomes global and
            agents have it.
        422: A CIDR, host name, or port is not valid, the changed
            destination has both or neither of ``cidrs`` and
            ``hostnames``, a host name destination with a port other
            than 443/TCP, or a CIDR gets more than 24 port pairs.

    """
    changes: dict[str, typing.Any] = {}
    fields = data.model_fields_set
    if data.name is not None:
        changes['name'] = data.name
    if 'description' in fields:
        changes['description'] = data.description
    if data.cidrs is not None:
        changes['cidrs'] = data.cidrs
    if data.hostnames is not None:
        changes['hostnames'] = data.hostnames
    if data.ports is not None:
        changes['ports'] = [p.model_dump() for p in data.ports]
    if data.global_ is not None:
        changes['is_global'] = data.global_
    agents = await _agents_by_destination(db, org_id)
    if changes.get('is_global') and agents.get(slug):
        # An agent may not name a global destination; the agent
        # editor could not save it again.
        raise _in_use(slug, agents[slug])
    try:
        row = await store.update_egress_destination(
            org_id, slug, changes, auth.principal_name
        )
    except harness.EgressPortLimit as err:
        raise _port_limit(err) from err
    except ValueError as err:
        raise fastapi.HTTPException(status_code=422, detail=str(err)) from err
    if row is None:
        raise _not_found(slug)
    return _responses([row], agents)[0]


@egress_destinations_router.delete('/{slug}', status_code=204)
async def delete_egress_destination(
    org_id: OrgId,
    slug: str,
    db: graph.Pool,
    store: harness.Store,
    auth: WriteAuth,
) -> None:
    """Delete an egress destination. New chains stop getting it at
    once. Running chains keep it until they end; to stop them, delete
    their runner pods.

    Raises:
        404: No such live destination.
        409: ``egress_destination_in_use``: agents have it.

    """
    agents = (await _agents_by_destination(db, org_id)).get(slug)
    if agents:
        raise _in_use(slug, agents)
    if not await store.delete_egress_destination(
        org_id, slug, auth.principal_name
    ):
        raise _not_found(slug)


@egress_destinations_router.get(
    '/{slug}/changes', response_model=list[EgressDestinationChange]
)
async def list_egress_destination_changes(
    org_id: OrgId,
    slug: str,
    store: harness.Store,
    _auth: ReadAuth,
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=500)] = 100,
) -> list[Row]:
    """The audit trail of an egress destination, the newest first."""
    return await store.egress_changes(org_id, slug, limit)

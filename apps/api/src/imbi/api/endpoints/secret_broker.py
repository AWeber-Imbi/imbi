"""Management endpoints of the secrets broker (ADR 0022, plan 9.3).

Providers, bindings, grants, resolutions, and audit events of one
organization. No response contains secret material, a handle, or a
provider lease id: the response models have no field for them.

The runtime routes (create, materialize, release by the executor) are
in :mod:`imbi.api.endpoints.harness`, behind the agent token and the
executor credential. They call
:class:`imbi.api.secret_broker.broker.Broker`.

Every route needs the caller to be a member of the organization
(``MEMBER_OF``): see :mod:`imbi.api.auth.organizations`.
"""

import contextlib
import datetime
import typing
import uuid
from collections import abc

import fastapi
import pydantic

from imbi.api import secret_broker, teams, workflows
from imbi.api.auth import autonomous, organizations, permissions
from imbi.api.endpoints._helpers import (
    conflict_on_unique_violation,
    fetch_or_404,
)
from imbi.api.secret_broker import (
    audit,
    broker,
    identity,
    model_key,
    providers,
    store,
)
from imbi.common import graph
from imbi.common.auth import permissions as auth_permissions
from imbi.common.plugins import identity as plugin_identity
from imbi.common.plugins import secrets as plugin_secrets
from imbi.common.workflows.registry import http as http_step

OrgId = organizations.MemberOrgId

DeliveryMode = broker.DeliveryMode
Purpose = typing.Annotated[
    str, pydantic.StringConstraints(pattern=r'^[a-z][a-z0-9_]{0,63}$')
]
FieldName = typing.Annotated[
    str, pydantic.StringConstraints(pattern=r'^[A-Za-z0-9_-]{1,128}$')
]
DeliveryTarget = typing.Annotated[
    str, pydantic.StringConstraints(pattern=r'^[A-Za-z0-9_.-]{1,128}$')
]


def _host_name(value: str) -> str:
    if broker.HOST_NAME.fullmatch(value) is None:
        raise ValueError(f'{value!r} is not a lower case host name')
    return value


HostName = typing.Annotated[str, pydantic.AfterValidator(_host_name)]
Ttl = typing.Annotated[int, pydantic.Field(ge=1, le=broker.MAX_TTL_SECONDS)]
Name = typing.Annotated[
    str, pydantic.StringConstraints(pattern=r'^[a-z0-9][a-z0-9_-]{0,99}$')
]
Id = typing.Annotated[
    str, pydantic.StringConstraints(min_length=1, max_length=256)
]


ProviderRead = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('secret_provider:read')),
]
ProviderWrite = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('secret_provider:write')),
]
BindingRead = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('secret_binding:read')),
]
BindingWrite = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('secret_binding:write')),
]
GrantRead = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('secret_grant:read')),
]
GrantWrite = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('secret_grant:write')),
]
ResolutionRead = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('secret_resolution:read')),
]
ResolutionManage = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(
        permissions.require_permission('secret_resolution:manage')
    ),
]
AuditRead = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('secret_audit:read')),
]


def broker_error(err: providers.BrokerError) -> fastapi.HTTPException:
    detail = {
        'error': err.code,
        'reason': err.reason,
        'message': err.code.replace('_', ' ').capitalize(),
    }
    if err.hint:
        detail['hint'] = err.hint
    return fastapi.HTTPException(status_code=err.status, detail=detail)


def _invalid(
    message: str, code: str = 'invalid_configuration'
) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=422,
        detail={'error': code, 'message': message},
    )


def _event(
    event_type: audit.EventType,
    auth: permissions.AuthContext,
    id_field: str | None = None,
    **values: str,
) -> store.AuditEvent:
    """Return the audit event of a change, built from the changed row.

    The store writes it in the transaction of the change. ``id_field``
    names the event field for ``row['id']``; ``None`` for a row with no
    id.
    """

    def build(row: store.Row) -> audit.Event:
        ids = {id_field: str(row['id'])} if id_field else {}
        return audit.Event.model_validate(
            {
                'organization_id': row['organization_id'],
                'type': event_type,
                'actor': auth.principal_name,
            }
            | ids
            | values
        )

    return build


# --- Schemas -----------------------------------------------------------


class SecretProviderCreate(pydantic.BaseModel):
    name: Name
    type: str
    enabled: bool = True
    config: dict[str, typing.Any] = {}


class SecretProviderPatch(pydantic.BaseModel):
    name: Name | None = None
    enabled: bool | None = None
    config: dict[str, typing.Any] | None = None


class SecretProvider(pydantic.BaseModel):
    id: uuid.UUID
    name: str
    type: str
    enabled: bool
    config: dict[str, typing.Any]
    capabilities: list[str]
    health_status: str | None
    health_reason: str | None
    health_checked_at: datetime.datetime | None
    created_by: str
    created_at: datetime.datetime
    updated_at: datetime.datetime


class SecretProviderType(pydantic.BaseModel):
    type: str
    label: str
    capabilities: list[str]
    #: The credential classes that a binding of this type can use.
    credential_classes: list[str]
    #: The JSON Schema of the provider configuration, or ``None``.
    config_schema: dict[str, typing.Any] | None
    #: The JSON Schema of a binding locator, or ``None`` when the
    #: provider has no model. The admin form draws its fields from it.
    locator_schema: dict[str, typing.Any] | None


class SecretProviderTest(pydantic.BaseModel):
    status: str
    reason: str | None
    checked_at: datetime.datetime | None
    capabilities: list[str]
    identity: dict[str, str]


class ProviderKeyUsage(pydantic.BaseModel):
    """Marks a binding as a provider key, for example a GitHub App key.

    Only imbi-api reads such a binding, for the listed ``github_app``
    bindings on this host and App id. No grant gives it to a task.
    """

    model_config = pydantic.ConfigDict(extra='forbid')

    host: str = pydantic.Field(
        description='github.com, <tenant>.ghe.com, or an operator GHES host'
    )
    app_id: str = pydantic.Field(pattern=r'^[0-9]{1,20}$')
    consumers: list[uuid.UUID] = pydantic.Field(
        default=[], description='The github_app bindings that may use the key'
    )

    @pydantic.field_validator('host')
    @classmethod
    def _host(cls, value: str) -> str:
        # The github_app provider is the one that reads provider keys,
        # so it sets the allowed hosts.
        try:
            consumer = providers.get('github_app')
        except providers.BrokerError:
            raise ValueError(
                'the github_app secret provider is not installed'
            ) from None
        return consumer.check_key_host(value)


class McpServerUsage(pydantic.BaseModel):
    """The MCP servers of the organization that may use the binding as
    their credential. The assistant and the Slack bot get the value
    through imbi-api; no grant gives it to a task. Adding a server
    stores its current URL and token URL, and a later save keeps them.
    When either changes, the server cannot use the binding until a
    binding writer removes it from the list and adds it again."""

    model_config = pydantic.ConfigDict(extra='forbid')

    servers: list[str] = pydantic.Field(
        default=[], description='The ids of the MCP servers'
    )


class SecretLocatorCheck(pydantic.BaseModel):
    """A locator to check before a binding is saved."""

    provider_id: uuid.UUID
    credential_class: providers.CredentialClass
    locator: dict[str, typing.Any]


class SecretBindingCreate(pydantic.BaseModel):
    reference: str = pydantic.Field(
        description='secret://<scope>/<path>, without a field'
    )
    provider_id: uuid.UUID
    credential_class: providers.CredentialClass
    locator: dict[str, typing.Any]
    allowed_fields: list[FieldName] = []
    allowed_delivery_modes: list[DeliveryMode] = pydantic.Field(min_length=1)
    allowed_delivery_targets: list[DeliveryTarget] = pydantic.Field(
        default=[],
        description='When not empty, the only targets allowed. It does '
        'not limit file_descriptor or http_header delivery. The denylist '
        'of unsafe environment names still applies.',
    )
    allowed_hosts: list[HostName] = pydantic.Field(
        default=[],
        description='The lower case hosts that http_header delivery may '
        'send the secret to. Empty allows no host.',
    )
    max_ttl_seconds: Ttl = 900
    enabled: bool = True
    description: str = ''
    grantable: bool = pydantic.Field(
        default=False,
        description='A caller without secret_binding:write can grant '
        'it to agents of a team that the caller is in.',
    )
    provider_key_usage: ProviderKeyUsage | None = None
    mcp_server_usage: McpServerUsage | None = None


class SecretBindingPatch(pydantic.BaseModel):
    credential_class: providers.CredentialClass | None = None
    locator: dict[str, typing.Any] | None = None
    allowed_fields: list[FieldName] | None = None
    allowed_delivery_targets: list[DeliveryTarget] | None = None
    allowed_hosts: list[HostName] | None = None
    allowed_delivery_modes: list[DeliveryMode] | None = pydantic.Field(
        default=None, min_length=1
    )
    max_ttl_seconds: Ttl | None = None
    enabled: bool | None = None
    description: str | None = None
    grantable: bool | None = None
    provider_key_usage: ProviderKeyUsage | None = None
    mcp_server_usage: McpServerUsage | None = None


class SecretBinding(pydantic.BaseModel):
    id: uuid.UUID
    reference: str
    provider_id: uuid.UUID
    credential_class: str
    locator: dict[str, typing.Any]
    allowed_fields: list[str]
    allowed_delivery_modes: list[str]
    allowed_delivery_targets: list[str]
    allowed_hosts: list[str] = []
    max_ttl_seconds: int
    enabled: bool
    description: str
    grantable: bool = False
    provider_key_usage: dict[str, typing.Any] | None = None
    mcp_server_usage: dict[str, typing.Any] | None = None
    created_by: str
    created_at: datetime.datetime
    updated_at: datetime.datetime


class SecretBindingValidation(pydantic.BaseModel):
    valid: bool
    reason: str | None = None
    metadata: dict[str, typing.Any] = {}


class SecretGrantCreate(pydantic.BaseModel):
    description: str = ''
    agent_ids: list[Id] = []
    workflow_ids: list[uuid.UUID] = pydantic.Field(
        default=[],
        description='Workflows whose HTTP request steps may use the '
        'bindings. A grant names at least one agent or workflow.',
    )
    project_ids: list[Id] = pydantic.Field(
        default=[], description='Empty allows any project, and no project.'
    )
    binding_ids: list[uuid.UUID] = pydantic.Field(min_length=1)
    purposes: list[Purpose] = pydantic.Field(min_length=1)
    delivery_modes: list[DeliveryMode] = pydantic.Field(min_length=1)
    max_ttl_seconds: Ttl = 900
    enabled: bool = True

    @pydantic.model_validator(mode='after')
    def _check_subjects(self) -> typing.Self:
        if not (self.agent_ids or self.workflow_ids):
            raise ValueError('A grant names at least one agent or workflow')
        return self


class SecretGrantPatch(pydantic.BaseModel):
    description: str | None = None
    agent_ids: list[Id] | None = None
    workflow_ids: list[uuid.UUID] | None = None
    project_ids: list[Id] | None = None
    binding_ids: list[uuid.UUID] | None = pydantic.Field(
        default=None, min_length=1
    )
    purposes: list[Purpose] | None = pydantic.Field(default=None, min_length=1)
    delivery_modes: list[DeliveryMode] | None = pydantic.Field(
        default=None, min_length=1
    )
    max_ttl_seconds: Ttl | None = None
    enabled: bool | None = None


class SecretGrant(pydantic.BaseModel):
    id: uuid.UUID
    description: str
    agent_ids: list[str]
    workflow_ids: list[uuid.UUID] = []
    project_ids: list[str]
    binding_ids: list[uuid.UUID]
    purposes: list[str]
    delivery_modes: list[str]
    max_ttl_seconds: int
    enabled: bool
    created_by: str
    created_at: datetime.datetime
    updated_at: datetime.datetime


class SecretGrantEvaluate(pydantic.BaseModel):
    agent_id: Id | None = None
    #: In place of ``agent_id``: a workflow, for its HTTP request steps.
    workflow_id: uuid.UUID | None = None
    #: The projects of the task. A grant with project ids must list all.
    project_ids: list[Id] = pydantic.Field(default_factory=list, max_length=50)
    reference: str
    purpose: Purpose
    delivery_mode: DeliveryMode
    ttl_seconds: Ttl = 300
    #: A host name of ``allowed_hosts`` for ``http_header`` delivery.
    delivery_target: DeliveryTarget | HostName | None = None

    @pydantic.model_validator(mode='after')
    def _check_subject(self) -> typing.Self:
        if (self.agent_id is None) == (self.workflow_id is None):
            raise ValueError('Give an agent_id or a workflow_id')
        return self


class SecretGrantDecision(pydantic.BaseModel):
    allowed: bool
    error: str | None = None
    reason: str | None = None
    grant_id: uuid.UUID | None = None
    binding_id: uuid.UUID | None = None


class SecretProviderLease(pydantic.BaseModel):
    """Lease state only. The lease id never leaves imbi-api."""

    present: bool
    revocation_state: str
    revocation_reason: str | None
    revocation_attempted_at: datetime.datetime | None


class SecretResolution(pydantic.BaseModel):
    id: uuid.UUID
    #: ``None`` for a model key resolution (``secret://imbi/model``):
    #: it has no binding, grant, or secret provider, and
    #: ``ai_provider_id`` is the AI provider of the task.
    binding_id: uuid.UUID | None
    grant_id: uuid.UUID | None
    provider_id: uuid.UUID | None
    ai_provider_id: str | None = None
    reference: str
    agent_id: str
    project_ids: list[str]
    task_id: uuid.UUID
    runner_id: str
    purpose: str
    delivery_mode: str
    delivery_target: str | None
    state: str
    failure_reason: str | None
    materialization_limit: int
    materialization_count: int
    last_materialized_at: datetime.datetime | None
    credential_expires_at: datetime.datetime | None
    provider_lease: SecretProviderLease
    release_reason: str | None
    created_at: datetime.datetime
    expires_at: datetime.datetime
    released_at: datetime.datetime | None


class SecretAuditEvent(pydantic.BaseModel):
    event_id: str
    at: datetime.datetime
    type: str
    result: str
    reason: str
    actor: str
    agent_id: str
    project_id: str
    task_id: str
    runner_id: str
    provider_id: str
    binding_id: str
    grant_id: str
    resolution_id: str
    purpose: str
    delivery_mode: str
    workflow_id: str = ''
    workflow_run_id: str = ''
    node_key: str = ''


def _resolution(row: store.Row) -> dict[str, typing.Any]:
    return {
        **row,
        'provider_lease': {
            'present': row['lease_id'] is not None,
            'revocation_state': row['revocation_state'],
            'revocation_reason': row['revocation_reason'],
            'revocation_attempted_at': row['revocation_attempted_at'],
        },
    }


# --- Providers -----------------------------------------------------------

providers_router = fastapi.APIRouter(
    tags=['Secrets'],
)


def _plugin(provider_type: str) -> providers.Provider:
    try:
        return providers.get(provider_type)
    except providers.BrokerError:
        raise _invalid(f'Unknown provider type {provider_type!r}') from None


@contextlib.contextmanager
def _role_conflict() -> abc.Generator[None]:
    """Translate :class:`store.RoleInUse` into a 409."""
    try:
        yield
    except store.RoleInUse as err:
        raise fastapi.HTTPException(
            status_code=409,
            detail={'error': 'role_arn_in_use', 'message': str(err)},
        ) from None


async def _config(
    plugin: providers.Provider,
    config: dict[str, typing.Any],
    org_id: str,
) -> dict[str, typing.Any]:
    """Validate a configuration, then check it against the provider."""
    try:
        config = plugin.validate_config(config)
        await plugin.check_config(config, org_id)
    except providers.InvalidConfiguration as err:
        raise _invalid(str(err), err.code) from None
    return config


@providers_router.get('/types', response_model=list[SecretProviderType])
async def list_provider_types(_: ProviderRead) -> list[dict[str, typing.Any]]:
    """Return the installed secret provider types, with the capabilities
    and credential classes of each, and the JSON Schemas of its
    configuration and of a binding locator."""
    return [
        {
            'type': plugin.type,
            'label': plugin.label,
            'capabilities': sorted(plugin.capabilities),
            'credential_classes': [
                c
                for c in typing.get_args(plugin_secrets.CredentialClass)
                if broker.required_capability(c) in plugin.capabilities
            ],
            'config_schema': plugin.config_schema(),
            'locator_schema': plugin.locator_schema(),
        }
        for plugin in providers.all_providers()
    ]


@providers_router.get('/', response_model=list[SecretProvider])
async def list_providers(
    org_id: OrgId, secrets: secret_broker.Store, _: ProviderRead
) -> list[store.Row]:
    """Return the secret providers of the organization, oldest first,
    with their configuration and health. A configuration holds no
    credentials."""
    return await secrets.list_all('providers', org_id)


@providers_router.post('/', status_code=201, response_model=SecretProvider)
async def create_provider(
    org_id: OrgId,
    data: SecretProviderCreate,
    secrets: secret_broker.Store,
    auth: ProviderWrite,
) -> store.Row:
    """Create a provider. Its configuration holds no credentials.

    Raises:
        409: The name is in use, or the role cannot be used
            (``role_arn_in_use``).
        422: Unknown type, or the configuration is not valid, or the
            role does not require the ExternalId
            (``role_does_not_require_external_id``).

    """
    plugin = _plugin(data.type)
    config = await _config(plugin, data.config, org_id)
    with (
        conflict_on_unique_violation(f'Provider {data.name!r} exists'),
        _role_conflict(),
    ):
        row = await secrets.create(
            'providers',
            org_id,
            {
                'name': data.name,
                'type': data.type,
                'enabled': data.enabled,
                'config': config,
                'capabilities': sorted(plugin.capabilities),
                'created_by': auth.principal_name,
            },
            event=_event('secret_provider_created', auth, 'provider_id'),
        )
    return row


@providers_router.get('/{provider_id}', response_model=SecretProvider)
async def get_provider(
    org_id: OrgId,
    provider_id: uuid.UUID,
    secrets: secret_broker.Store,
    _: ProviderRead,
) -> store.Row:
    """Return the secret provider with the id ``provider_id``, with its
    configuration and health.

    Raises:
        404: No such provider.

    """
    return await fetch_or_404(
        secrets.get,
        'providers',
        org_id,
        provider_id,
        detail='Provider not found',
    )


@providers_router.patch('/{provider_id}', response_model=SecretProvider)
async def update_provider(
    org_id: OrgId,
    provider_id: uuid.UUID,
    data: SecretProviderPatch,
    secrets: secret_broker.Store,
    auth: ProviderWrite,
) -> store.Row:
    """Change a provider. Disabling it stops every unused handle.

    Raises:
        404: No such provider.
        409: The name is in use, or the role cannot be used
            (``role_arn_in_use``).
        422: The configuration is not valid, or the role does not
            require the ExternalId.

    """
    current = await get_provider(org_id, provider_id, secrets, auth)
    changes = data.model_dump(exclude_unset=True, exclude_none=True)
    if 'config' in changes:
        plugin = _plugin(current['type'])
        changes['config'] = await _config(plugin, changes['config'], org_id)
        # The bindings of the provider must hold for the new configuration.
        for binding in await secrets.list_all('bindings', org_id):
            if binding['provider_id'] != provider_id:
                continue
            try:
                await plugin.check_locator(
                    changes['config'], binding['locator'], org_id
                )
            except providers.InvalidConfiguration as err:
                raise _invalid(str(err), err.code) from None
    if not changes:
        return current
    with (
        conflict_on_unique_violation('The provider name is in use'),
        _role_conflict(),
    ):
        row = await fetch_or_404(
            secrets.update,
            'providers',
            org_id,
            provider_id,
            changes,
            event=_event('secret_provider_updated', auth, 'provider_id'),
            detail='Provider not found',
        )
    return row


@providers_router.delete('/{provider_id}', status_code=204)
async def delete_provider(
    org_id: OrgId,
    provider_id: uuid.UUID,
    secrets: secret_broker.Store,
    auth: ProviderWrite,
) -> None:
    """Delete a provider that no binding uses.

    Raises:
        404: No such provider.
        409: A binding uses the provider.

    """
    try:
        deleted = await secrets.delete(
            'providers',
            org_id,
            provider_id,
            event=_event('secret_provider_deleted', auth, 'provider_id'),
        )
    except store.InUse as err:
        raise fastapi.HTTPException(status_code=409, detail=str(err)) from None
    if not deleted:
        raise fastapi.HTTPException(
            status_code=404, detail='Provider not found'
        )


@providers_router.post(
    '/{provider_id}/test', response_model=SecretProviderTest
)
async def test_provider(
    org_id: OrgId,
    provider_id: uuid.UUID,
    secrets: secret_broker.Store,
    auth: ProviderWrite,
) -> dict[str, typing.Any]:
    """Check the provider: identity metadata, health, and capabilities.

    Raises:
        404: No such provider.
        422: The provider has no health check.

    """
    current = await get_provider(org_id, provider_id, secrets, auth)
    plugin = _plugin(current['type'])
    try:
        health = await plugin.health(current['config'], org_id)
    except providers.BrokerError as err:
        raise broker_error(err) from None
    row = await secrets.set_health(
        org_id,
        provider_id,
        health.status,
        health.reason,
        event=_event(
            'secret_provider_tested',
            auth,
            'provider_id',
            result='succeeded' if health.status == 'healthy' else 'failed',
            reason=health.reason or '',
        ),
    )
    return {
        'status': health.status,
        'reason': health.reason,
        'checked_at': row['health_checked_at'] if row else None,
        'capabilities': sorted(plugin.capabilities),
        'identity': health.identity,
    }


# --- Bindings ------------------------------------------------------------

bindings_router = fastapi.APIRouter(
    tags=['Secrets'],
)


async def _locator(
    secrets: store.SecretStore,
    org_id: str,
    provider_id: uuid.UUID,
    locator: dict[str, typing.Any],
    credential_class: providers.CredentialClass,
    auth: permissions.AuthContext | None = None,
) -> dict[str, typing.Any]:
    """Validate and check a locator.

    With ``auth`` (a save), the first ``github_app`` binding of a key
    binding marks the key as a provider key for its host and App id.
    Without ``auth`` (a check), nothing is written. A key that a grant
    names is not marked: the mark would take it away from tasks.
    """
    provider = await secrets.get('providers', org_id, provider_id)
    if provider is None:
        raise _invalid('The provider is not in the organization')
    plugin = _plugin(provider['type'])
    needed = broker.required_capability(credential_class)
    if needed not in plugin.capabilities:
        raise _invalid(
            f'A {credential_class} binding needs the {needed} capability'
        )
    try:
        locator = plugin.validate_locator(locator, credential_class)
        key = await _key_binding(secrets, org_id, provider, locator)
        if (
            key is not None
            and not key['provider_key_usage']
            and not await secrets.binding_granted(key['id'])
        ):
            if auth is None:
                return locator  # The save marks the key.
            # ponytail: not in the binding's transaction. A save that
            # fails later leaves the key marked with no consumer, the
            # state an admin made by hand before. Use one transaction
            # if that matters.
            await _mark_key(secrets, org_id, key, provider, locator, auth)
        await plugin.check_locator(provider['config'], locator, org_id)
    except providers.InvalidConfiguration as err:
        raise _invalid(str(err), err.code) from None
    return locator


async def _key_binding(
    secrets: store.SecretStore,
    org_id: str,
    provider: store.Row,
    locator: dict[str, typing.Any],
) -> store.Row | None:
    """The non-dynamic key binding that a ``github_app`` locator names
    in ``private_key``, or ``None``."""
    if provider['type'] != 'github_app':
        return None
    key = await secrets.binding_by_reference(
        org_id, broker.parse_reference(locator['private_key']).binding
    )
    return None if key is None or key['credential_class'] == 'dynamic' else key


def _host(provider: store.Row) -> str:
    """The GitHub host of a ``github_app`` provider."""
    return str(provider['config'].get('host', 'github.com'))


async def _mark_key(
    secrets: store.SecretStore,
    org_id: str,
    key: store.Row,
    provider: store.Row,
    locator: dict[str, typing.Any],
    auth: permissions.AuthContext,
) -> None:
    """Mark a key binding as the provider key of a ``github_app``
    binding: the host of its provider and the App id of its locator.

    The host comes from the stored provider configuration, so a change
    to the provider later fails :func:`update_provider` as before.
    """
    try:
        usage = ProviderKeyUsage(
            host=_host(provider),
            app_id=locator['app_id'],
        )
    except pydantic.ValidationError as err:
        raise _invalid(str(err), 'provider_key_mismatch') from None
    # A concurrent save can mark the key first. The store then writes
    # nothing, and check_locator refuses a binding for another App.
    await secrets.mark_provider_key(
        org_id,
        key['id'],
        usage.model_dump(mode='json'),
        event=_event('secret_binding_updated', auth, 'binding_id'),
    )


async def _add_consumer(
    secrets: store.SecretStore,
    org_id: str,
    binding: store.Row,
    auth: permissions.AuthContext,
) -> None:
    """Add a saved ``github_app`` binding to the consumers of its key,
    when the key is for the same host and App id."""
    provider = await secrets.get('providers', org_id, binding['provider_id'])
    if provider is None:  # pragma: no cover - the foreign key keeps it
        return
    key = await _key_binding(secrets, org_id, provider, binding['locator'])
    if key is None or not key['provider_key_usage']:
        return
    await secrets.add_provider_key_consumer(
        org_id,
        key['id'],
        binding['id'],
        host=_host(provider),
        app_id=str(binding['locator'].get('app_id')),
        event=_event('secret_binding_updated', auth, 'binding_id'),
    )


def _key_usage(
    usage: ProviderKeyUsage | None, credential_class: str
) -> dict[str, typing.Any] | None:
    """The stored form of a provider key mark. A key is not dynamic."""
    if usage is None:
        return None
    if credential_class == 'dynamic':
        raise _invalid('A provider key binding cannot be dynamic')
    return usage.model_dump(mode='json')


_MCP_SERVERS_IN_ORG: typing.LiteralString = """
MATCH (s:MCPServer)
WHERE s.org_id = {org_id} AND s.id IN {ids}
RETURN s.id AS id, s.url AS url, s.oauth_token_url AS token_url,
       s.auth_type AS auth_type, s.verify_ssl AS verify_ssl
"""


async def _mcp_usage(
    db: graph.Graph,
    org_id: str,
    usage: McpServerUsage | None,
    credential_class: str,
    stored: dict[str, typing.Any] | None = None,
) -> dict[str, typing.Any] | None:
    """The stored form of the MCP server list of a binding: each server
    with its current URL and token URL, which the broker then requires
    (:func:`broker.mcp_usage_entry`). Each server must be in the
    organization, and the credential must not be dynamic (an MCP
    connection keeps its credential).

    A server that ``stored`` (the list before the change) has keeps its
    pin: a save does not approve a moved server. To approve the new URL,
    remove the server from the binding, save, add it again, and save.
    """
    if usage is None:
        return None
    if credential_class == 'dynamic':
        raise _invalid('A binding for MCP servers cannot be dynamic')
    ids = sorted(set(usage.servers))
    found: dict[str, dict[str, typing.Any]] = {}
    for r in await db.execute(
        _MCP_SERVERS_IN_ORG,
        {'org_id': org_id, 'ids': ids},
        ['id', 'url', 'token_url', 'auth_type', 'verify_ssl'],
    ):
        token_url = graph.parse_agtype(r['token_url'])
        # The same form as the MCPServer model gives the broker.
        target = broker.McpServerTarget(
            id=str(graph.parse_agtype(r['id'])),
            url=str(pydantic.HttpUrl(str(graph.parse_agtype(r['url'])))),
            token_url=(
                str(pydantic.HttpUrl(str(token_url))) if token_url else None
            ),
            auth_type=str(graph.parse_agtype(r['auth_type']) or 'none'),
            verify_ssl=graph.parse_agtype(r['verify_ssl']) is not False,
        )
        found[target.id] = broker.mcp_usage_entry(target)
    missing = [i for i in ids if i not in found]
    if missing:
        raise _invalid(
            'MCP servers not in the organization: ' + ', '.join(missing)
        )
    pinned = {
        entry['id']: entry for entry in (stored or {}).get('servers', [])
    }
    return {'servers': [pinned.get(i, found[i]) for i in ids]}


async def _check_consumers(
    secrets: store.SecretStore,
    org_id: str,
    usage: dict[str, typing.Any] | None,
) -> None:
    """Each consumer of a provider key must be a ``github_app`` binding
    for the key's host and App id. Else the consumer loses the key, and
    the failure shows only when it asks for a token. A consumer that is
    not in the organization any more is ignored: it cannot use the key.
    """
    if not usage:
        return
    for consumer_id in usage['consumers']:
        consumer = await secrets.get(
            'bindings', org_id, uuid.UUID(consumer_id)
        )
        if consumer is None:
            continue
        provider = await secrets.get(
            'providers', org_id, consumer['provider_id']
        )
        if (
            provider is None
            or provider['type'] != 'github_app'
            or _host(provider) != usage['host']
            or consumer['locator'].get('app_id') != usage['app_id']
        ):
            raise _invalid(
                f'Consumer {consumer["reference"]} is not a github_app '
                f'binding for host {usage["host"]} and App {usage["app_id"]}',
                'provider_key_mismatch',
            )


@bindings_router.get('/', response_model=list[SecretBinding])
async def list_bindings(
    org_id: OrgId, secrets: secret_broker.Store, _: BindingRead
) -> list[store.Row]:
    """Return the secret bindings of the organization, by reference.
    A binding maps a ``secret://`` reference to a location in a
    provider, with the limits on its use."""
    return await secrets.list_all('bindings', org_id)


@bindings_router.post('/', status_code=201, response_model=SecretBinding)
async def create_binding(
    org_id: OrgId,
    data: SecretBindingCreate,
    secrets: secret_broker.Store,
    db: graph.Pool,
    auth: BindingWrite,
) -> store.Row:
    """Map a reference to a provider location.

    Raises:
        409: The reference is bound already.
        422: The reference, provider, or locator is not valid.

    """
    try:
        reference = broker.parse_reference(data.reference, field=False)
        if reference.scope == model_key.SCOPE:
            raise providers.BrokerError(
                'invalid_secret_reference',
                hint=f'the {model_key.SCOPE} scope is reserved',
            )
    except providers.BrokerError as err:
        raise broker_error(err) from None
    values = data.model_dump()
    values['reference'] = str(reference)
    values['locator'] = await _locator(
        secrets,
        org_id,
        data.provider_id,
        data.locator,
        data.credential_class,
        auth,
    )
    values['provider_key_usage'] = _key_usage(
        data.provider_key_usage, data.credential_class
    )
    await _check_consumers(secrets, org_id, values['provider_key_usage'])
    values['mcp_server_usage'] = await _mcp_usage(
        db, org_id, data.mcp_server_usage, data.credential_class
    )
    values['created_by'] = auth.principal_name
    with conflict_on_unique_violation(f'{reference} is bound already'):
        row = await secrets.create(
            'bindings',
            org_id,
            values,
            event=_event('secret_binding_created', auth, 'binding_id'),
        )
    await _add_consumer(secrets, org_id, row, auth)
    return row


@bindings_router.get('/{binding_id}', response_model=SecretBinding)
async def get_binding(
    org_id: OrgId,
    binding_id: uuid.UUID,
    secrets: secret_broker.Store,
    _: BindingRead,
) -> store.Row:
    """Return the secret binding with the id ``binding_id``: its
    reference, its provider and locator, and the limits on its use.

    Raises:
        404: No such binding.

    """
    return await fetch_or_404(
        secrets.get,
        'bindings',
        org_id,
        binding_id,
        detail='Binding not found',
    )


@bindings_router.patch('/{binding_id}', response_model=SecretBinding)
async def update_binding(
    org_id: OrgId,
    binding_id: uuid.UUID,
    data: SecretBindingPatch,
    secrets: secret_broker.Store,
    db: graph.Pool,
    auth: BindingWrite,
) -> store.Row:
    """Change a binding. The reference and the provider do not change.

    Raises:
        404: No such binding.
        409: The change sets or clears the provider key mark while a
            grant uses the binding.
        422: The locator is not valid.

    """
    current = await get_binding(org_id, binding_id, secrets, auth)
    changes = data.model_dump(exclude_unset=True, exclude_none=True)
    if 'locator' in changes or 'credential_class' in changes:
        changes['locator'] = await _locator(
            secrets,
            org_id,
            current['provider_id'],
            typing.cast(
                dict[str, typing.Any],
                changes.get('locator', current['locator']),
            ),
            typing.cast(
                providers.CredentialClass,
                changes.get('credential_class', current['credential_class']),
            ),
            auth,
        )
    credential_class = str(
        changes.get('credential_class', current['credential_class'])
    )
    if 'provider_key_usage' in data.model_fields_set:
        # An explicit null clears the mark.
        changes['provider_key_usage'] = _key_usage(
            data.provider_key_usage, credential_class
        )
        await _check_consumers(secrets, org_id, changes['provider_key_usage'])
    elif current['provider_key_usage'] and credential_class == 'dynamic':
        raise _invalid('A provider key binding cannot be dynamic')
    if 'mcp_server_usage' in data.model_fields_set:
        # An explicit null clears the list.
        changes['mcp_server_usage'] = await _mcp_usage(
            db,
            org_id,
            data.mcp_server_usage,
            credential_class,
            current['mcp_server_usage'],
        )
    elif current['mcp_server_usage'] and credential_class == 'dynamic':
        raise _invalid('A binding for MCP servers cannot be dynamic')
    if not changes:
        return current
    try:
        row = await fetch_or_404(
            secrets.update,
            'bindings',
            org_id,
            binding_id,
            changes,
            event=_event('secret_binding_updated', auth, 'binding_id'),
            detail='Binding not found',
        )
    except store.InUse as err:
        raise fastapi.HTTPException(status_code=409, detail=str(err)) from None
    if 'locator' in changes:
        await _add_consumer(secrets, org_id, row, auth)
    return row


@bindings_router.delete('/{binding_id}', status_code=204)
async def delete_binding(
    org_id: OrgId,
    binding_id: uuid.UUID,
    secrets: secret_broker.Store,
    auth: BindingWrite,
) -> None:
    """Delete a binding that no grant, no active resolution, and no
    unrevoked provider lease uses.

    Raises:
        404: No such binding.
        409: A grant, an active resolution, or an unrevoked provider
            lease uses the binding.

    """
    try:
        deleted = await secrets.delete(
            'bindings',
            org_id,
            binding_id,
            event=_event('secret_binding_deleted', auth, 'binding_id'),
        )
    except store.InUse as err:
        raise fastapi.HTTPException(status_code=409, detail=str(err)) from None
    if not deleted:
        raise fastapi.HTTPException(
            status_code=404, detail='Binding not found'
        )


@bindings_router.post('/locator-check', status_code=204)
async def check_locator(
    org_id: OrgId,
    data: SecretLocatorCheck,
    secrets: secret_broker.Store,
    _: BindingWrite,
) -> None:
    """Check a locator as a save does, and store nothing.

    Raises:
        422: The provider or the locator is not valid.

    """
    await _locator(
        secrets, org_id, data.provider_id, data.locator, data.credential_class
    )


@bindings_router.post(
    '/{binding_id}/validate', response_model=SecretBindingValidation
)
async def validate_binding(
    org_id: OrgId,
    binding_id: uuid.UUID,
    secrets: secret_broker.Store,
    auth: BindingWrite,
) -> dict[str, typing.Any]:
    """Ask the provider for metadata of the bound secret, not its value.

    Raises:
        404: No such binding.

    """
    binding = await get_binding(org_id, binding_id, secrets, auth)
    provider = await secrets.get('providers', org_id, binding['provider_id'])
    if provider is None:  # pragma: no cover - the foreign key keeps it
        raise fastapi.HTTPException(status_code=404, detail='No provider')
    try:
        metadata = await _plugin(provider['type']).validate_binding(
            provider['config'],
            binding['locator'],
            org_id,
            binding_id=binding['id'],
        )
    except providers.BrokerError as err:
        return {'valid': False, 'reason': err.reason}
    return {'valid': True, 'metadata': metadata}


# --- Grants --------------------------------------------------------------

grants_router = fastapi.APIRouter(
    tags=['Secrets'],
)


def _check_setup_delivery(
    purposes: abc.Iterable[str], delivery_modes: abc.Iterable[str]
) -> None:
    """Raise 422 when a grant gives a setup purpose with a delivery
    mode other than ``file_descriptor``. The broker refuses such a
    request anyway, so the grant could never be used. A retired
    purpose is refused for the same reason."""
    if retired := sorted(set(purposes) & broker.RETIRED_PURPOSES):
        raise _invalid(
            f'The purposes {", ".join(retired)} are retired',
            'retired_purpose',
        )
    setup = sorted(set(purposes) & broker.SETUP_PURPOSES)
    if setup and set(delivery_modes) != {'file_descriptor'}:
        raise _invalid(
            f'The purposes {", ".join(setup)} are for the runner only: '
            'their grant needs the delivery mode file_descriptor and no '
            'other',
            'setup_purpose_file_descriptor_only',
        )


def _ids(values: abc.Iterable[uuid.UUID]) -> list[str]:
    return [str(value) for value in values]


async def _check_workflows(
    store: workflows.WorkflowStore, org_id: str, workflow_ids: list[str]
) -> None:
    """Raise 422 ``unknown_workflow`` unless each workflow is in the
    organization."""
    ids = set(workflow_ids)
    if ids and len(await store.owner_teams(org_id, ids)) != len(ids):
        raise _invalid(
            'A workflow is not in the organization', 'unknown_workflow'
        )


def _writes_bindings(auth: permissions.AuthContext) -> bool:
    return auth.is_admin or auth_permissions.holds(
        'secret_binding:write', auth.permissions
    )


async def _owns_workflows(
    db: graph.Graph,
    store: workflows.WorkflowStore,
    auth: permissions.AuthContext,
    org_id: str,
    workflow_ids: abc.Iterable[str],
) -> bool:
    """Whether every workflow is in the organization, and the caller is
    a member of its owner team."""
    ids = set(workflow_ids)
    owners = await store.owner_teams(org_id, ids)
    if len(owners) != len(ids):
        return False
    for team_id in set(owners.values()):
        if not await teams.is_member(db, auth, team_id):
            return False
    return True


async def _scoped_grant_writer(
    db: graph.Graph,
    store: workflows.WorkflowStore,
    auth: permissions.AuthContext,
    org_id: str,
    agent_ids: abc.Iterable[str],
    workflow_ids: abc.Iterable[str] = (),
) -> bool:
    """Whether the caller may grant only ``grantable`` bindings (#871).

    A caller with ``secret_binding:write`` can set the flag, so no limit
    applies to such a caller. Any other caller must be a member of the
    owner team of each agent and of each workflow, or this raises 403
    ``grant_agent_forbidden`` or ``grant_workflow_forbidden``.
    """
    if _writes_bindings(auth):
        return False
    agents, flows = set(agent_ids), set(workflow_ids)
    if (agents or not flows) and not await teams.owns_agents(
        db, auth, org_id, agents
    ):
        raise autonomous.forbidden(
            'grant_agent_forbidden',
            'You can grant only to agents of a team that you are in',
        )
    if flows and not await _owns_workflows(db, store, auth, org_id, flows):
        raise autonomous.forbidden(
            'grant_workflow_forbidden',
            'You can grant only to workflows of a team that you are in',
        )
    return True


async def may_grant_to_workflow(
    db: graph.Graph,
    secrets: store.SecretStore,
    auth: permissions.AuthContext,
    is_admin: bool,
    org_id: str,
    owner_team_id: str,
    references: abc.Iterable[str],
) -> bool:
    """Whether the principal that the request acts for
    (:attr:`~permissions.AuthContext.accountable_principal`) may give a
    workflow of ``owner_team_id`` the bindings of ``references``
    (:func:`http_step.may_grant`). This agrees with the run-time check
    of ``activated_by``. ``is_admin`` is theirs, and
    ``auth.permissions`` are already limited to theirs
    (``narrow_to_accountable``).
    """

    async def grantable(wanted: set[str]) -> set[str]:
        return await secrets.grantable_references(org_id, wanted)

    async def owner_team_member() -> bool:
        return await teams.has_member(
            db, auth.accountable_principal, owner_team_id
        )

    return await http_step.may_grant(
        set(references),
        is_admin=is_admin,
        held=auth.permissions,
        grantable=grantable,
        owner_team_member=owner_team_member,
    )


def _grant_gone(scoped: bool) -> fastapi.HTTPException:
    """A grant write that matched no row: 404, or for a scoped caller
    409, because the grant may have changed its agents meanwhile."""
    if scoped:
        return fastapi.HTTPException(
            status_code=409,
            detail='The grant was changed or deleted. Reload it and retry.',
        )
    return fastapi.HTTPException(status_code=404, detail='Grant not found')


def _no_subject() -> fastapi.HTTPException:
    return _invalid(
        'A grant names at least one agent or workflow', 'no_subject'
    )


def _not_grantable(err: store.NotGrantable) -> fastapi.HTTPException:
    return autonomous.forbidden('grant_binding_forbidden', str(err))


@grants_router.get('/', response_model=list[SecretGrant])
async def list_grants(
    org_id: OrgId, secrets: secret_broker.Store, _: GrantRead
) -> list[store.Row]:
    """Return the secret grants of the organization, oldest first. A
    grant allows agents or workflows to resolve bindings for the listed
    purposes and delivery modes."""
    return await secrets.list_all('grants', org_id)


@grants_router.post('/', status_code=201, response_model=SecretGrant)
async def create_grant(
    org_id: OrgId,
    data: SecretGrantCreate,
    db: graph.Pool,
    secrets: secret_broker.Store,
    flows: workflows.Store,
    auth: GrantWrite,
) -> store.Row:
    """Create an allow rule with exact ids.

    Raises:
        403: The caller has no ``secret_binding:write`` and names an
            agent (``grant_agent_forbidden``) or a workflow
            (``grant_workflow_forbidden``) of a team that the caller is
            not in, or a binding that is not ``grantable``
            (``grant_binding_forbidden``).
        422: A binding or a workflow (``unknown_workflow``) is not in
            the organization, a binding is a provider key binding, or a
            setup purpose has a delivery mode other than
            ``file_descriptor``.

    """
    _check_setup_delivery(data.purposes, data.delivery_modes)
    workflow_ids = _ids(data.workflow_ids)
    values = data.model_dump() | {
        'workflow_ids': workflow_ids,
        'created_by': auth.principal_name,
    }
    await _check_workflows(flows, org_id, workflow_ids)
    scoped = await _scoped_grant_writer(
        db, flows, auth, org_id, data.agent_ids, workflow_ids
    )
    try:
        row = await secrets.create(
            'grants',
            org_id,
            values,
            event=_event('secret_grant_created', auth, 'grant_id'),
            require_grantable=scoped,
        )
    except (store.UnknownBindings, store.ProviderKeyBinding) as err:
        raise _invalid(str(err)) from None
    except store.NotGrantable as err:
        raise _not_grantable(err) from None
    return row


@grants_router.post('/evaluate', response_model=SecretGrantDecision)
async def evaluate_grants(
    org_id: OrgId,
    data: SecretGrantEvaluate,
    secrets: secret_broker.Store,
    _: GrantRead,
) -> dict[str, typing.Any]:
    """Say whether the grants allow a request of an agent or of a
    workflow. No provider call, and no resolution."""
    try:
        reference = broker.parse_reference(data.reference)
        target = broker.check_delivery(
            data.delivery_mode, data.delivery_target
        )
        decision = await secrets.evaluate(
            org_id,
            data.agent_id,
            data.project_ids,
            reference,
            data.purpose,
            data.delivery_mode,
            data.ttl_seconds,
            target,
            workflow_id=None
            if data.workflow_id is None
            else str(data.workflow_id),
        )
    except providers.BrokerError as err:
        return {'allowed': False, 'error': err.code, 'reason': err.reason}
    return {
        'allowed': True,
        'grant_id': decision.grant['id'],
        'binding_id': decision.binding['id'],
    }


@grants_router.get('/{grant_id}', response_model=SecretGrant)
async def get_grant(
    org_id: OrgId,
    grant_id: uuid.UUID,
    secrets: secret_broker.Store,
    _: GrantRead,
) -> store.Row:
    """Return the secret grant with the id ``grant_id``: the agents,
    workflows, projects, and bindings that it names, and the purposes
    and delivery modes that it allows.

    Raises:
        404: No such grant.

    """
    return await fetch_or_404(
        secrets.get, 'grants', org_id, grant_id, detail='Grant not found'
    )


@grants_router.patch('/{grant_id}', response_model=SecretGrant)
async def update_grant(
    org_id: OrgId,
    grant_id: uuid.UUID,
    data: SecretGrantPatch,
    db: graph.Pool,
    secrets: secret_broker.Store,
    flows: workflows.Store,
    auth: GrantWrite,
) -> store.Row:
    """Change a grant. Disabling it stops every unused handle.

    Raises:
        403: The caller has no ``secret_binding:write``, and the grant
            names, before or after the change, an agent or a workflow
            of a team that the caller is not in, or after the change a
            binding that is not ``grantable``.
        404: No such grant.
        409: For a caller without ``secret_binding:write``: the
            grant's agents, workflows, or bindings changed during the
            request.
        422: A binding or a workflow (``unknown_workflow``) is not in
            the organization, a binding is a provider key binding, a
            setup purpose has a delivery mode other than
            ``file_descriptor``, or the change leaves the grant with no
            agent and no workflow (``no_subject``).

    """
    changes = data.model_dump(exclude_unset=True, exclude_none=True)
    if 'workflow_ids' in changes:
        changes['workflow_ids'] = _ids(changes['workflow_ids'])
        await _check_workflows(flows, org_id, changes['workflow_ids'])
    current = await get_grant(org_id, grant_id, secrets, auth)
    if not changes:
        return current
    merged: store.Row = current | changes
    if not (merged['agent_ids'] or merged['workflow_ids']):
        raise _no_subject()
    scoped = await _scoped_grant_writer(
        db,
        flows,
        auth,
        org_id,
        {*current['agent_ids'], *merged['agent_ids']},
        {*current['workflow_ids'], *merged['workflow_ids']},
    )
    if 'purposes' in changes or 'delivery_modes' in changes:
        _check_setup_delivery(merged['purposes'], merged['delivery_modes'])
    try:
        row = await secrets.update(
            'grants',
            org_id,
            grant_id,
            changes,
            event=_event('secret_grant_updated', auth, 'grant_id'),
            require_grantable=scoped,
            # The subjects were checked above: write only if they stay.
            expect_agent_ids=current['agent_ids'] if scoped else None,
            expect_workflow_ids=current['workflow_ids'] if scoped else None,
        )
    except (store.UnknownBindings, store.ProviderKeyBinding) as err:
        raise _invalid(str(err)) from None
    except store.NotGrantable as err:
        raise _not_grantable(err) from None
    except store.NoSubject:
        raise _no_subject() from None
    if row is None:
        raise _grant_gone(scoped)
    return row


@grants_router.delete('/{grant_id}', status_code=204)
async def delete_grant(
    org_id: OrgId,
    grant_id: uuid.UUID,
    db: graph.Pool,
    secrets: secret_broker.Store,
    flows: workflows.Store,
    auth: GrantWrite,
) -> None:
    """Delete a grant. Unused handles that it allowed stop working.

    Raises:
        403: The caller has no ``secret_binding:write`` and the grant
            names an agent or a workflow of a team that the caller is
            not in. Use
            ``DELETE /{grant_id}/agents/{agent_id}`` to remove only
            the caller's agent.
        404: No such grant.
        409: For a caller without ``secret_binding:write``: the
            grant's agents or workflows changed during the request.

    """
    current = await get_grant(org_id, grant_id, secrets, auth)
    scoped = await _scoped_grant_writer(
        db, flows, auth, org_id, current['agent_ids'], current['workflow_ids']
    )
    if not await secrets.delete(
        'grants',
        org_id,
        grant_id,
        event=_event('secret_grant_deleted', auth, 'grant_id'),
        expect_agent_ids=current['agent_ids'] if scoped else None,
        expect_workflow_ids=current['workflow_ids'] if scoped else None,
    ):
        raise _grant_gone(scoped)


@grants_router.delete('/{grant_id}/agents/{agent_id}', status_code=204)
async def remove_grant_agent(
    org_id: OrgId,
    grant_id: uuid.UUID,
    agent_id: Id,
    db: graph.Pool,
    secrets: secret_broker.Store,
    flows: workflows.Store,
    auth: GrantWrite,
) -> None:
    """Remove one agent from a grant. A grant left with no agent and no
    workflow is deleted. The other agents of a shared grant keep it.

    Raises:
        403: The caller has no ``secret_binding:write`` and the agent
            is of a team that the caller is not in.
        404: The grant does not name the agent.

    """
    await _scoped_grant_writer(db, flows, auth, org_id, [agent_id])
    if not await secrets.remove_agent_from_grant(
        org_id, grant_id, agent_id, auth.principal_name
    ):
        raise fastapi.HTTPException(
            status_code=404, detail='The grant does not name the agent'
        )


@grants_router.delete('/{grant_id}/workflows/{workflow_id}', status_code=204)
async def remove_grant_workflow(
    org_id: OrgId,
    grant_id: uuid.UUID,
    workflow_id: uuid.UUID,
    db: graph.Pool,
    secrets: secret_broker.Store,
    flows: workflows.Store,
    auth: GrantWrite,
) -> None:
    """Remove one workflow from a grant. A grant left with no agent and
    no workflow is deleted.

    Raises:
        403: The caller has no ``secret_binding:write`` and the
            workflow is of a team that the caller is not in.
        404: The grant does not name the workflow.

    """
    await _scoped_grant_writer(db, flows, auth, org_id, [], [str(workflow_id)])
    if not await secrets.remove_workflow_from_grant(
        org_id, grant_id, str(workflow_id), auth.principal_name
    ):
        raise fastapi.HTTPException(
            status_code=404, detail='The grant does not name the workflow'
        )


# --- Resolutions ---------------------------------------------------------

resolutions_router = fastapi.APIRouter(
    tags=['Secrets'],
)


@resolutions_router.get('/', response_model=list[SecretResolution])
async def list_resolutions(
    org_id: OrgId,
    secrets: secret_broker.Store,
    _: ResolutionRead,
    state: typing.Literal['active', 'released', 'expired', 'failed']
    | None = None,
    task_id: uuid.UUID | None = None,
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=500)] = 100,
) -> list[dict[str, typing.Any]]:
    """Return resolutions, newest first."""
    found = await secrets.resolutions(
        org_id, state=state, task_id=task_id, limit=limit
    )
    return [_resolution(row) for row in found]


@resolutions_router.get('/{resolution_id}', response_model=SecretResolution)
async def get_resolution(
    org_id: OrgId,
    resolution_id: uuid.UUID,
    secrets: secret_broker.Store,
    _: ResolutionRead,
) -> dict[str, typing.Any]:
    """Return the secret resolution with the id ``resolution_id``: the
    reference, agent, and task that it was made for, its state, and its
    provider lease. No secret value is returned.

    Raises:
        404: No such resolution.

    """
    row = await fetch_or_404(
        secrets.resolution,
        org_id,
        resolution_id,
        detail='Resolution not found',
    )
    return _resolution(row)


@resolutions_router.post(
    '/{resolution_id}/release', response_model=SecretResolution
)
async def release_resolution(
    org_id: OrgId,
    resolution_id: uuid.UUID,
    service: secret_broker.Broker,
    auth: ResolutionManage,
) -> dict[str, typing.Any]:
    """Release a resolution and revoke its provider lease. Idempotent.

    A failed revocation shows in ``provider_lease.revocation_state``.

    Raises:
        404: No such resolution.

    """
    try:
        row = await service.release(
            resolution_id,
            reason='released_by_operator',
            actor=auth.principal_name,
            organization_id=org_id,
        )
    except providers.BrokerError as err:
        raise broker_error(err) from None
    return _resolution(row)


@resolutions_router.post(
    '/{resolution_id}/revoke-provider-lease', response_model=SecretResolution
)
async def revoke_provider_lease(
    org_id: OrgId,
    resolution_id: uuid.UUID,
    service: secret_broker.Broker,
    auth: ResolutionManage,
) -> dict[str, typing.Any]:
    """Revoke the provider lease of a resolution, or retry a failure.

    Raises:
        404: No such resolution.
        409: The resolution has no revocable lease.
        502: The provider did not revoke the lease.

    """
    try:
        row = await service.revoke_provider_lease(
            org_id, resolution_id, auth.principal_name
        )
    except providers.BrokerError as err:
        raise broker_error(err) from None
    return _resolution(row)


# --- Workload identity (WIF plan 4.1) -------------------------------------

identity_router = fastapi.APIRouter(
    tags=['Secrets'],
)


class IdentitySourceType(pydantic.BaseModel):
    type: str
    label: str


class TokenExchangerType(pydantic.BaseModel):
    vendor: str
    label: str
    target_help: str


class WorkloadIdentityPut(pydantic.BaseModel):
    type: str
    config: dict[str, typing.Any] = {}


class WorkloadIdentity(WorkloadIdentityPut):
    updated_by: str
    updated_at: datetime.datetime


@identity_router.get('/types', response_model=list[IdentitySourceType])
async def list_identity_source_types(
    _: ProviderRead,
) -> list[dict[str, str]]:
    """Return the installed workload identity source types, with the
    type and label of each."""
    return [
        {'type': source.type, 'label': source.label}
        for source in identity.all_sources()
    ]


@identity_router.get('/exchangers', response_model=list[TokenExchangerType])
async def list_token_exchangers(_: ProviderRead) -> list[dict[str, str]]:
    """The installed token exchangers: the vendors that can use
    workload identity, with help text for the target."""
    # An exchanger from before the label and target_help class variables
    # gets defaults, so that it does not break the list.
    return [
        {
            'vendor': e.vendor,
            'label': getattr(e, 'label', e.vendor),
            'target_help': getattr(e, 'target_help', ''),
        }
        for e in identity.all_exchangers()
    ]


@identity_router.get('/', response_model=WorkloadIdentity)
async def get_workload_identity(
    org_id: OrgId, secrets: secret_broker.Store, _: ProviderRead
) -> store.Row:
    """Return the workload identity source of the organization: its
    type and configuration.

    Raises:
        404: Workload identity is not configured.

    """
    row = await secrets.identity_source(org_id)
    if row is None:
        raise fastapi.HTTPException(
            status_code=404, detail='Workload identity is not configured'
        )
    return row


@identity_router.put('/', response_model=WorkloadIdentity)
async def put_workload_identity(
    org_id: OrgId,
    data: WorkloadIdentityPut,
    secrets: secret_broker.Store,
    auth: ProviderWrite,
) -> store.Row:
    """Set the identity source of the organization. No JWT is minted.

    Raises:
        422: Unknown type, or the configuration is not valid.

    """
    try:
        source = identity.get(data.type)
    except plugin_identity.IdentityError:
        raise _invalid(f'Unknown identity source type {data.type!r}') from None
    try:
        config = source.validate_config(data.config)
        await source.check_config(config, org_id)
    except providers.InvalidConfiguration as err:
        raise _invalid(str(err), err.code) from None
    return await secrets.put_identity_source(
        org_id,
        data.type,
        config,
        auth.principal_name,
        event=_event('workload_identity_updated', auth),
    )


@identity_router.delete('/', status_code=204)
async def delete_workload_identity(
    org_id: OrgId, secrets: secret_broker.Store, auth: ProviderWrite
) -> None:
    """Remove the workload identity source of the organization.

    Raises:
        404: Workload identity is not configured.

    """
    deleted = await secrets.delete_identity_source(
        org_id, event=_event('workload_identity_deleted', auth)
    )
    if not deleted:
        raise fastapi.HTTPException(
            status_code=404, detail='Workload identity is not configured'
        )


# --- Audit ---------------------------------------------------------------

audit_router = fastapi.APIRouter(
    tags=['Secrets'],
)


@audit_router.get('/', response_model=list[SecretAuditEvent])
async def list_audit_events(
    org_id: OrgId,
    _: AuditRead,
    resolution_id: uuid.UUID | None = None,
    event_types: typing.Annotated[
        list[audit.EventType] | None, fastapi.Query(alias='type')
    ] = None,
    result: audit.Result | None = None,
    before: datetime.datetime | None = None,
    before_event_id: str = '',
    limit: typing.Annotated[int, fastapi.Query(ge=1, le=500)] = 100,
) -> list[dict[str, typing.Any]]:
    """Return audit events, newest first.

    Repeat ``type`` to match any of the types. ``result`` matches one
    result.

    To page, send the ``at`` and ``event_id`` of the last event as
    ``before`` and ``before_event_id``. Events with the same ``at`` are
    then not skipped.

    Raises:
        503: ClickHouse is not available.

    """
    try:
        return await audit.search(
            org_id,
            resolution_id=str(resolution_id) if resolution_id else '',
            event_types=event_types or (),
            result=result or '',
            before=before,
            before_event_id=before_event_id,
            limit=limit,
        )
    except Exception:  # noqa: BLE001 - ClickHouse is down
        raise fastapi.HTTPException(
            status_code=503, detail='Audit events are not available'
        ) from None

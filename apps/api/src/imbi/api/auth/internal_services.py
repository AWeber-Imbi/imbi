"""Service accounts for Imbi's own services.

``imbi-scheduler`` runs every ``api``-target task as its own service
account -- per ADR 0002 there is no credential store, so a client
credential of its own is the only identity a system task can run as --
and ``imbi-gateway`` calls back into imbi-api with a bearer token to
patch projects and record releases. Neither is created by hand any more:
``imbi-api setup`` seeds both, and ``setup-service-accounts`` brings an
existing install up to date. ``imbi-workflows`` calls imbi-api as its
own account for the deploy and rollback steps of a workflow (ADR 0021).

imbi-assistant and imbi-slackbot forward the *caller's* token for
their tool calls. Their own accounts only call models through imbi-api
(``POST /ai/v1/messages`` and ``/ai/v1/decide``, ``ai_provider:token``).
imbi-pm calls imbi-api as its own account to do the work of the PM
agent (ADR 0040). imbi-mcp has no entry.

Credentials come from the environment when it supplies them, so a
deployment whose secret already lives in a Helm values file or an
``.env`` gets an account matching the value it already hands the
service. Otherwise one is generated and returned for the caller to
print once -- it cannot be read back afterward.
"""

import asyncio
import logging
import os
import secrets
import typing

import psycopg

from imbi.api import models
from imbi.api.auth import password
from imbi.common import graph
from imbi.common.auth import permissions as common_permissions

LOGGER = logging.getLogger(__name__)

#: What ``seed_internal_services`` did with a service's credential.
#: ``supplied`` -- written to match the environment; ``generated`` -- a
#: new one was minted and must be emitted; ``unchanged`` -- a credential
#: was already present and was left alone.
Outcome = typing.Literal['supplied', 'generated', 'unchanged']


class InternalService(typing.NamedTuple):
    """One of Imbi's services, and how it authenticates to imbi-api."""

    slug: str
    display_name: str
    description: str
    role_slug: str
    #: ``client_credential`` mints a token per run through
    #: ``/auth/token``; ``api_key`` is a static bearer sent as-is.
    credential: typing.Literal['client_credential', 'api_key']
    #: Environment variable carrying the public half. ``None`` for API
    #: keys, whose ``ik_<id>_<secret>`` form carries both halves in
    #: ``secret_var``.
    client_id_var: str | None
    secret_var: str
    #: Skip this service, with a warning, when its role is not seeded.
    #: Set for services added after release: an upgrade that has not
    #: run ``setup-permissions`` yet must not stop the existing ones.
    optional: bool = False


INTERNAL_SERVICES: tuple[InternalService, ...] = (
    InternalService(
        slug=common_permissions.SCHEDULER_ACCOUNT,
        display_name='Imbi Scheduler',
        description=(
            'Runs scheduled tasks that target the Imbi API (ADR 0002)'
        ),
        role_slug=common_permissions.SCHEDULER_ACCOUNT,
        credential='client_credential',
        client_id_var='IMBI_SCHEDULER_SA_CLIENT_ID',
        secret_var='IMBI_SCHEDULER_SA_CLIENT_SECRET',
    ),
    InternalService(
        slug=common_permissions.GATEWAY_ACCOUNT,
        display_name='Imbi Gateway',
        description=(
            'Attributes inbound webhook events and patches projects '
            'and releases on their behalf'
        ),
        role_slug=common_permissions.GATEWAY_ACCOUNT,
        credential='api_key',
        client_id_var=None,
        secret_var='IMBI_GATEWAY_API_TOKEN',
    ),
    InternalService(
        slug=common_permissions.WORKFLOWS_ACCOUNT,
        display_name='Imbi Workflows',
        description='Runs the side effects of workflow steps (ADR 0021)',
        role_slug=common_permissions.WORKFLOWS_ACCOUNT,
        credential='client_credential',
        client_id_var='IMBI_WORKFLOWS_SA_CLIENT_ID',
        secret_var='IMBI_WORKFLOWS_SA_CLIENT_SECRET',
    ),
    InternalService(
        slug=common_permissions.ASSISTANT_ACCOUNT,
        display_name='Imbi Assistant',
        description='Calls its AI models through imbi-api (#1046)',
        role_slug=common_permissions.ASSISTANT_ACCOUNT,
        credential='api_key',
        client_id_var=None,
        secret_var='IMBI_ASSISTANT_API_TOKEN',
        optional=True,
    ),
    InternalService(
        slug=common_permissions.SLACKBOT_ACCOUNT,
        display_name='Imbi Slackbot',
        description='Calls its AI models through imbi-api (#1046)',
        role_slug=common_permissions.SLACKBOT_ACCOUNT,
        credential='api_key',
        client_id_var=None,
        secret_var='IMBI_SLACKBOT_API_TOKEN',
        optional=True,
    ),
    InternalService(
        slug=common_permissions.PM_ACCOUNT,
        display_name='Imbi PM',
        description='Does the work of the PM agent (ADR 0040)',
        role_slug=common_permissions.PM_ACCOUNT,
        credential='client_credential',
        client_id_var='IMBI_PM_SA_CLIENT_ID',
        secret_var='IMBI_PM_SA_CLIENT_SECRET',
        optional=True,
    ),
)


class SeededService(typing.NamedTuple):
    """Result of seeding one :class:`InternalService`."""

    service: InternalService
    account_created: bool
    outcome: Outcome
    #: Environment assignments a deployment must adopt. Populated only
    #: when ``outcome`` is ``generated`` -- the values are unrecoverable
    #: once the caller discards them.
    env: dict[str, str]


class SeedError(Exception):
    """Seeding could not complete.

    Raised rather than logged so ``setup`` exits non-zero: a service
    account without its role grants nothing, and a malformed supplied
    credential authenticates nobody.
    """


async def seed_internal_services(
    db: graph.Graph,
    org_slug: str,
    environ: typing.Mapping[str, str] | None = None,
) -> list[SeededService]:
    """Seed a service account and credential for each internal service.

    Idempotent: an account that exists is left in place (including a
    role an operator has since widened, and an ``is_active`` they have
    since cleared), and an existing credential is never rotated. What
    the environment supplies is always written, so a values file stays
    the source of truth for its own secret.

    Args:
        db: Graph database connection.
        org_slug: Organization the accounts become members of.
        environ: Environment to read credentials from. Defaults to
            ``os.environ``.

    Returns:
        One :class:`SeededService` per :data:`INTERNAL_SERVICES`, in
        declaration order, less any optional service whose role is
        missing.

    Raises:
        SeedError: A role or the organization is missing, or a supplied
            credential is malformed.

    """
    env = os.environ if environ is None else environ
    # Check every account, role, and supplied credential before any
    # write. A failure after an earlier service got a generated
    # credential would keep that credential but lose its secret, and a
    # retry reports it unchanged.
    skipped: set[str] = set()
    # The service that gives each supplied client id or key id.
    supplied: dict[tuple[str, str], str] = {}
    for service in INTERNAL_SERVICES:
        try:
            await _refuse_org_account(db, service)
        except SeedError as err:
            # An optional service without a credential must not stop
            # the others. Its account gets no role.
            if not service.optional or env.get(service.secret_var):
                raise
            LOGGER.warning('Skipping service account: %s', err)
            skipped.add(service.slug)
            continue
        if service.optional and not await _role_exists(db, service):
            if env.get(service.secret_var):
                # The deployment gives this key to its service. Skipped,
                # the key authenticates nobody and each call gets a 401.
                raise SeedError(
                    f'{service.secret_var} is set but the role '
                    f'{service.role_slug!r} is not found: run '
                    f'imbi-api setup-permissions first'
                )
            LOGGER.warning(
                'Skipping service account %s: role %s not found. '
                'Run imbi-api setup-permissions to seed it.',
                service.slug,
                service.role_slug,
            )
            skipped.add(service.slug)
        else:
            identifier = await _refuse_bad_credential(db, service, env)
            if identifier is None:
                continue
            other = supplied.setdefault(identifier, service.slug)
            if other != service.slug:
                raise SeedError(
                    f'{other!r} and {service.slug!r} are given the same '
                    f'{identifier[0]} {identifier[1]!r}: each service needs '
                    f'its own'
                )
    results: list[SeededService] = []
    for service in INTERNAL_SERVICES:
        if service.slug in skipped:
            continue
        created = await _ensure_account(db, service, org_slug)
        if service.credential == 'client_credential':
            outcome, emit = await _ensure_client_credential(db, service, env)
        else:
            outcome, emit = await _ensure_api_key(db, service, env)
        LOGGER.info(
            'Service account %s: account %s, credential %s',
            service.slug,
            'created' if created else 'already existed',
            outcome,
        )
        results.append(SeededService(service, created, outcome, emit))
    return results


async def _role_exists(db: graph.Graph, service: InternalService) -> bool:
    """Report whether the role of *service* is seeded."""
    return bool(
        await db.execute(
            'MATCH (r:Role {{slug: {role_slug}}}) RETURN r.slug AS slug',
            {'role_slug': service.role_slug},
            ['slug'],
        )
    )


async def _refuse_org_account(
    db: graph.Graph, service: InternalService
) -> None:
    """Refuse an account of the service's slug that an organization
    owns (``org_id``). An admin of that organization made it and can
    hold its credentials: the seed must not give it a service role."""
    for account in await db.match(
        models.ServiceAccount, {'slug': service.slug}
    ):
        if getattr(account, 'org_id', None):
            raise SeedError(
                f'The service account {service.slug!r} belongs to an '
                f'organization: delete or rename it, then seed again'
            )


async def _ensure_account(
    db: graph.Graph,
    service: InternalService,
    org_slug: str,
) -> bool:
    """Create the ``ServiceAccount`` node and its membership.

    Returns True when the account was newly created.
    """
    existing = await db.match(models.ServiceAccount, {'slug': service.slug})
    created = not existing
    if created:
        await db.create(
            models.ServiceAccount(
                slug=service.slug,
                display_name=service.display_name,
                description=service.description,
                is_active=True,
            )
        )
    await _ensure_membership(db, service, org_slug)
    return created


async def _ensure_membership(
    db: graph.Graph,
    service: InternalService,
    org_slug: str,
) -> None:
    """Give the account its role in *org_slug*, once.

    The role is set on the edge only when the edge is new. Re-seeding
    must not undo a role an operator widened deliberately -- silently
    narrowing a running service's privileges is the kind of failure
    that surfaces as a 403 in an unrelated scheduled task hours later.
    """
    edge = await db.execute(
        'MATCH (s:ServiceAccount {{slug: {slug}}})'
        '-[m:MEMBER_OF]->(o:Organization {{slug: {org_slug}}})'
        ' RETURN m.role AS role',
        {'slug': service.slug, 'org_slug': org_slug},
        ['role'],
    )
    if edge:
        return
    records = await db.execute(
        'MATCH (s:ServiceAccount {{slug: {slug}}})'
        ' MATCH (o:Organization {{slug: {org_slug}}})'
        ' MATCH (r:Role {{slug: {role_slug}}})'
        ' MERGE (s)-[m:MEMBER_OF]->(o)'
        ' SET m.role = {role_slug}'
        ' RETURN m',
        {
            'slug': service.slug,
            'org_slug': org_slug,
            'role_slug': service.role_slug,
        },
        ['m'],
    )
    if not records:
        # Empty result means the MATCH did not bind, so no edge was
        # written. An account with no membership resolves to an empty
        # permission set, which reads as a plain 403 at the far end.
        raise SeedError(
            f'Cannot grant {service.slug!r} the {service.role_slug!r} '
            f'role in organization {org_slug!r}: role or organization '
            f'not found'
        )


def _refuse_half_credential(
    service: InternalService, env: typing.Mapping[str, str]
) -> None:
    """Refuse a supplied client id without its secret, or the reverse."""
    id_var = service.client_id_var
    client_id = env.get(id_var) if id_var else None
    secret = env.get(service.secret_var)
    if bool(client_id) != bool(secret):
        present, missing = (
            (id_var, service.secret_var)
            if client_id
            else (service.secret_var, id_var)
        )
        raise SeedError(
            f'{present} is set but {missing} is not: a client credential '
            f'for {service.slug!r} needs both halves. Set {missing}, or '
            f'unset {present} to have one generated.'
        )


async def _refuse_bad_credential(
    db: graph.Graph,
    service: InternalService,
    env: typing.Mapping[str, str],
) -> tuple[str, str] | None:
    """Refuse a supplied credential that the write would refuse.

    Returns the node label and the identifier that the environment
    supplies, or None when it supplies none.
    """
    supplied = env.get(service.secret_var)
    if service.credential == 'api_key':
        if not supplied:
            return None
        key_id, _secret = _supplied_api_key(service, supplied)
        await _reject_foreign_owner(
            db, 'APIKey', 'key_id', key_id, service.slug
        )
        return 'APIKey', key_id
    _refuse_half_credential(service, env)
    id_var = service.client_id_var
    client_id = env.get(id_var) if id_var else None
    if not client_id:
        return None
    await _reject_foreign_owner(
        db, 'ClientCredential', 'client_id', client_id, service.slug
    )
    return 'ClientCredential', client_id


async def _ensure_client_credential(
    db: graph.Graph,
    service: InternalService,
    env: typing.Mapping[str, str],
) -> tuple[Outcome, dict[str, str]]:
    """Ensure the account owns a usable ``ClientCredential``.

    Both halves are required to adopt an environment-supplied
    credential: a client id without its secret cannot be verified, and a
    secret without its id names nothing to verify it against. Half of one
    raises rather than falling through to generation -- the deployment
    holds a value it means to be in use, and quietly seeding a different
    credential instead would start the service with one that
    authenticates nobody.
    """
    _refuse_half_credential(service, env)
    id_var = service.client_id_var
    client_id = env.get(id_var) if id_var else None
    secret = env.get(service.secret_var)
    if client_id and secret:
        await _write_client_credential(db, service, client_id, secret)
        return 'supplied', {}
    if await _has_credential(db, service.slug, 'ClientCredential'):
        return 'unchanged', {}
    client_id = f'cc_{secrets.token_urlsafe(16)}'
    secret = secrets.token_urlsafe(32)
    await _write_client_credential(db, service, client_id, secret)
    emit = {service.secret_var: secret}
    if id_var:
        emit[id_var] = client_id
    return 'generated', emit


async def _write_client_credential(
    db: graph.Graph,
    service: InternalService,
    client_id: str,
    secret: str,
) -> None:
    """Create the credential, or point an existing one at *secret*.

    Rewriting the hash of a credential the environment names is not a
    rotation: the plaintext the deployment holds is unchanged, and the
    stored hash is what has to follow it.
    """
    secret_hash = await asyncio.to_thread(password.hash_password, secret)
    repoint: typing.LiteralString = (
        'MATCH (c:ClientCredential {{client_id: {client_id}}})'
        '-[:OWNED_BY]->(s:ServiceAccount {{slug: {slug}}})'
        ' SET c.client_secret_hash = {secret_hash}, c.revoked = false'
        ' RETURN c'
    )
    params = {
        'client_id': client_id,
        'slug': service.slug,
        'secret_hash': secret_hash,
    }
    await _reject_foreign_owner(
        db, 'ClientCredential', 'client_id', client_id, service.slug
    )
    if await db.execute(repoint, params, ['c']):
        return
    credential = models.ClientCredential(
        client_id=client_id,
        client_secret_hash=secret_hash,
        name=f'{service.display_name} (seeded)',
        description=(
            f'Seeded by imbi-api setup for {service.slug}. '
            f'Supplied via {service.secret_var}.'
        ),
    )
    props = credential.model_dump(mode='json')
    props.pop('service_account', None)
    try:
        await _create_owned_node(db, 'ClientCredential', props, service.slug)
    except psycopg.errors.UniqueViolation:
        # ``client_id`` carries a unique index (see schemata.toml), so
        # losing this race means a concurrent setup created the node
        # first -- two `all`-mode replicas booting together both run
        # `setup-service-accounts`. Re-point what they created instead
        # of failing: concurrent runs have to end up as idempotent as
        # sequential ones.
        await _reject_foreign_owner(
            db, 'ClientCredential', 'client_id', client_id, service.slug
        )
        if not await db.execute(repoint, params, ['c']):
            raise


async def _ensure_api_key(
    db: graph.Graph,
    service: InternalService,
    env: typing.Mapping[str, str],
) -> tuple[Outcome, dict[str, str]]:
    """Ensure the account owns a usable ``APIKey``."""
    supplied = env.get(service.secret_var)
    if supplied:
        key_id, secret = _supplied_api_key(service, supplied)
        await _write_api_key(db, service, key_id, secret)
        return 'supplied', {}
    if await _has_credential(db, service.slug, 'APIKey'):
        return 'unchanged', {}
    key_id = f'ik_{secrets.token_hex(16)}'
    secret = secrets.token_urlsafe(32)
    await _write_api_key(db, service, key_id, secret)
    return 'generated', {service.secret_var: f'{key_id}_{secret}'}


def _supplied_api_key(service: InternalService, value: str) -> tuple[str, str]:
    """Parse the key that the environment gives for *service*."""
    parsed = _parse_api_key(value)
    if parsed is None:
        raise SeedError(
            f'{service.secret_var} is not a valid Imbi API key: '
            f'expected the ik_<id>_<secret> form issued by '
            f'POST /service-accounts/{service.slug}/api-keys'
        )
    return parsed


def _parse_api_key(value: str) -> tuple[str, str] | None:
    """Split ``ik_<id>_<secret>`` into ``(key_id, secret)``.

    Mirrors the split in ``imbi.common.auth.permissions``
    ``authenticate_api_key``; anything it would reject at request time
    is rejected here instead of being seeded and never working.
    """
    parts = value.split('_', 2)
    if len(parts) != 3 or parts[0] != 'ik' or not parts[1] or not parts[2]:
        return None
    return f'ik_{parts[1]}', parts[2]


async def _write_api_key(
    db: graph.Graph,
    service: InternalService,
    key_id: str,
    secret: str,
) -> None:
    """Create the API key, or point an existing one at *secret*."""
    key_hash = await asyncio.to_thread(password.hash_password, secret)
    repoint: typing.LiteralString = (
        'MATCH (k:APIKey {{key_id: {key_id}}})'
        '-[:OWNED_BY]->(s:ServiceAccount {{slug: {slug}}})'
        ' SET k.key_hash = {key_hash}, k.revoked = false'
        ' RETURN k'
    )
    params = {
        'key_id': key_id,
        'slug': service.slug,
        'key_hash': key_hash,
    }
    await _reject_foreign_owner(db, 'APIKey', 'key_id', key_id, service.slug)
    if await db.execute(repoint, params, ['k']):
        return
    api_key = models.APIKey(
        key_id=key_id,
        key_hash=key_hash,
        name=f'{service.display_name} (seeded)',
        description=(
            f'Seeded by imbi-api setup for {service.slug}. '
            f'Supplied via {service.secret_var}.'
        ),
    )
    props = api_key.model_dump(mode='json')
    props.pop('user', None)
    try:
        await _create_owned_node(db, 'APIKey', props, service.slug)
    except psycopg.errors.UniqueViolation:
        # ``key_id`` is uniquely indexed too -- same race, same handling
        # as the client credential above.
        await _reject_foreign_owner(
            db, 'APIKey', 'key_id', key_id, service.slug
        )
        if not await db.execute(repoint, params, ['k']):
            raise


async def _reject_foreign_owner(
    db: graph.Graph,
    label: typing.Literal['ClientCredential', 'APIKey'],
    id_field: typing.Literal['client_id', 'key_id'],
    identifier: str,
    slug: str,
) -> None:
    """Fail when *identifier* already belongs to a different account.

    The write helpers re-point an existing credential through an
    owner-scoped ``MATCH``, which does not bind when the credential
    belongs to someone else -- so without this they would fall through
    and ``CREATE`` a second node carrying the same identifier. Nothing in
    the graph enforces uniqueness, and the token grant in
    ``endpoints/auth.py`` matches a ``client_id`` with no owner
    constraint and takes the first row, so a duplicate makes *which*
    account authenticates a matter of row order.

    Reachable because both identifiers can be operator-supplied: naming
    one that a human-created service account already holds would
    otherwise be silently accepted.
    """
    records = await db.execute(
        f'MATCH (c:{label} {{{{{id_field}: {{identifier}}}}}})'
        '-[:OWNED_BY]->(s:ServiceAccount)'
        ' WHERE s.slug <> {slug}'
        ' RETURN s.slug AS owner',
        {'identifier': identifier, 'slug': slug},
        ['owner'],
    )
    if not records:
        return
    owner = graph.parse_agtype(records[0].get('owner'))
    raise SeedError(
        f'{label} {identifier!r} already belongs to service account '
        f'{str(owner)!r}, not {slug!r}. Seeding it would create a second '
        f'credential with the same identifier, and authentication does '
        f'not distinguish them. Use a different value or remove the '
        f'existing credential.'
    )


async def _has_credential(
    db: graph.Graph,
    slug: str,
    label: typing.Literal['ClientCredential', 'APIKey'],
) -> bool:
    """Report whether *slug* already owns a live credential.

    Revoked credentials do not count: one left behind by an operator
    would otherwise suppress seeding forever, leaving the service with
    nothing it can authenticate with.

    ``coalesce`` because a bare ``c.revoked = false`` is null, not true,
    on a node predating the property -- and this is the query that
    decides whether to mint. Reading a live credential as missing would
    make every run add another and print another secret while the one in
    use stays active, which is the opposite of idempotent.
    """
    records = await db.execute(
        f'MATCH (c:{label})-[:OWNED_BY]->'
        '(s:ServiceAccount {{slug: {slug}}})'
        ' WHERE coalesce(c.revoked, false) = false'
        ' RETURN count(c) AS live',
        {'slug': slug},
        ['live'],
    )
    if not records:
        return False
    return bool(graph.parse_agtype(records[0].get('live')))


async def _create_owned_node(
    db: graph.Graph,
    label: typing.Literal['ClientCredential', 'APIKey'],
    props: dict[str, typing.Any],
    slug: str,
) -> None:
    """``CREATE`` *label* wired to the ``ServiceAccount`` *slug*."""
    prop_map = ', '.join(f'{key}: {{{key}}}' for key in props)
    records = await db.execute(
        f'MATCH (s:ServiceAccount {{{{slug: {{slug}}}}}})'
        f' CREATE (n:{label} {{{{{prop_map}}}}})'
        f'-[:OWNED_BY]->(s) RETURN n',
        {**props, 'slug': slug},
        ['n'],
    )
    if not records:
        raise SeedError(
            f'Cannot create {label} for service account {slug!r}: '
            f'account not found'
        )

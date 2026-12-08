"""Shared helpers for endpoint handlers."""

import collections.abc
import contextlib
import datetime
import json
import logging
import typing
import urllib.parse

import fastapi
import psycopg
import pydantic

from imbi.api.auth import permissions
from imbi.common import graph
from imbi.common import models as common_models
from imbi.common import patch as json_patch
from imbi.common.auth import permissions as common_permissions
from imbi.common.plugins import errors as plugin_errors
from imbi.common.plugins import registry as plugin_registry
from imbi.common.plugins.base import (
    PluginContext,
    ProjectDependency,
    ServiceConnection,
)

LOGGER = logging.getLogger(__name__)

T = typing.TypeVar('T')


_INTERNAL_SLUGS = common_permissions.INTERNAL_ACCOUNTS


class ErrorDetail(pydantic.BaseModel):
    """The JSON body of an ``HTTPException`` response.

    Use as the ``model`` of an error entry in a route ``responses``
    declaration, so that typed clients can read ``detail``.
    """

    detail: str


async def guard_internal_service_accounts(
    request: fastapi.Request,
    auth: typing.Annotated[
        permissions.AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> None:
    """Only an install admin can change an internal service account.

    Routes such as the MCP server credentials trust imbi-assistant and
    imbi-slackbot by slug. An org admin who could add a key, change a
    membership, or delete such an account could act as it.
    """
    if (
        request.method not in ('GET', 'HEAD')
        and request.path_params.get('slug') in _INTERNAL_SLUGS
        and not auth.is_admin
    ):
        raise fastapi.HTTPException(
            status_code=403,
            detail='Only an install admin can change an internal service '
            'account',
        )


async def fetch_or_404(
    fetch: collections.abc.Callable[..., collections.abc.Awaitable[T | None]],
    /,
    *args: typing.Any,
    detail: str,
    **kwargs: typing.Any,
) -> T:
    """Await ``fetch`` and raise 404 when it returns ``None``.

    Centralizes the ``await fetch(...) -> None -> raise 404`` pattern that
    every ``get_<resource>`` endpoint duplicates. ``detail`` is passed to
    the ``HTTPException`` unchanged.
    """
    result = await fetch(*args, **kwargs)
    if result is None:
        raise fastapi.HTTPException(status_code=404, detail=detail)
    return result


@contextlib.contextmanager
def conflict_on_unique_violation(
    detail: str,
) -> collections.abc.Generator[None]:
    """Translate ``psycopg.errors.UniqueViolation`` into a 409.

    Replaces the boilerplate try/except → ``HTTPException(409, ...)`` block
    that every create/update endpoint repeats around a single graph write
    that could collide on a unique edge or property.
    """
    try:
        yield
    except psycopg.errors.UniqueViolation as exc:
        raise fastapi.HTTPException(
            status_code=409,
            detail=detail,
        ) from exc


_USER_UPDATE_ROLE_QUERY: typing.LiteralString = """
MATCH (p:User {{email: {principal_value}}})
      -[m:MEMBER_OF]->(o:Organization {{slug: {org_slug}}})
SET m.role = {role_slug}
RETURN m.role AS role
"""

_SA_UPDATE_ROLE_QUERY: typing.LiteralString = """
MATCH (p:ServiceAccount {{slug: {principal_value}}})
      -[m:MEMBER_OF]->(o:Organization {{slug: {org_slug}}})
SET m.role = {role_slug}
RETURN m.role AS role
"""

_ROLE_EXISTS_QUERY: typing.LiteralString = (
    'MATCH (r:Role {{slug: {role_slug}}}) RETURN r.slug AS slug'
)

_USER_SET_MEMBERSHIP_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {email}}}), (o:Organization {{slug: {org_slug}}})
MERGE (u)-[m:MEMBER_OF]->(o)
SET m.role = {role_slug}
RETURN u.email AS email
"""

_USER_REMOVE_MEMBERSHIP_QUERY: typing.LiteralString = """
MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->
      (:Organization {{slug: {org_slug}}})
DELETE m
RETURN 1 AS removed
"""


async def set_user_membership(
    db: graph.Graph, email: str, org_slug: str, role_slug: str
) -> bool:
    """Make the user a member of the organization with ``role_slug``,
    or change the role. Return ``False`` when the user or the
    organization does not exist. The caller checks the role."""
    return bool(
        await db.execute(
            _USER_SET_MEMBERSHIP_QUERY,
            {'email': email, 'org_slug': org_slug, 'role_slug': role_slug},
            ['email'],
        )
    )


async def remove_user_membership(
    db: graph.Graph, email: str, org_slug: str
) -> bool:
    """Remove the user from the organization. Return ``False`` when the
    user is not a member."""
    return bool(
        await db.execute(
            _USER_REMOVE_MEMBERSHIP_QUERY,
            {'email': email, 'org_slug': org_slug},
            ['removed'],
        )
    )


async def update_membership_role(
    db: graph.Graph,
    principal_label: typing.Literal['User', 'ServiceAccount'],
    principal_match_prop: typing.Literal['email', 'slug'],
    principal_value: str,
    org_slug: str,
    role_slug: str,
) -> None:
    """Update a principal's role in an organization.

    Parameters:
        db: Graph pool.
        principal_label: Node label of the principal ('User' or
            'ServiceAccount').
        principal_match_prop: Property used to match the principal
            ('email' or 'slug'). Must align with ``principal_label``:
            ``email`` for ``User`` and ``slug`` for ``ServiceAccount``.
        principal_value: Value for ``principal_match_prop``.
        org_slug: Slug of the organization.
        role_slug: Slug of the new role.

    Raises:
        fastapi.HTTPException: HTTP 404 if the target role does not
            exist or the principal is not a member of the organization.

    """
    role_records = await db.execute(
        _ROLE_EXISTS_QUERY,
        {'role_slug': role_slug},
        ['slug'],
    )
    if not role_records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Role {role_slug!r} not found',
        )

    if principal_label == 'User' and principal_match_prop == 'email':
        query = _USER_UPDATE_ROLE_QUERY
    elif (
        principal_label == 'ServiceAccount' and principal_match_prop == 'slug'
    ):
        query = _SA_UPDATE_ROLE_QUERY
    else:
        raise ValueError(
            f'Unsupported principal_label/match_prop combination:'
            f' {principal_label}/{principal_match_prop}'
        )

    records = await db.execute(
        query,
        {
            'principal_value': principal_value,
            'org_slug': org_slug,
            'role_slug': role_slug,
        },
        ['role'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'{principal_label} {principal_value!r} is not a member'
                f' of organization {org_slug!r}'
            ),
        )


_SAFE_AUDIT_URL_SCHEMES: frozenset[str] = frozenset({'http', 'https'})


def safe_audit_url(value: str | None) -> str | None:
    """Drop plugin-supplied URLs that aren't plain http(s).

    Both ``run_url`` and ``release_url`` are surfaced by deployment
    plugins and rendered as ``<a href>`` in the operations-log UI.
    A malicious or buggy plugin could return a ``javascript:`` or
    ``data:`` URL that, if echoed verbatim into the DOM, would land
    as XSS. The UI already escapes attribute values, but defense in
    depth: drop anything that isn't ``http(s)://`` server-side so
    every consumer of the audit row sees a known-safe scheme.
    """
    if value is None:
        return None
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme.lower() not in _SAFE_AUDIT_URL_SCHEMES:
        LOGGER.warning(
            'Dropping audit URL with unsupported scheme %r', parsed.scheme
        )
        return None
    return value


def deployed_operation_log(
    *,
    project_id: str,
    organization_id: str,
    project_slug: str,
    environment_slug: str,
    recorded_by: str,
    performed_by: str | None,
    action: str,
    version: str | None,
    commit_sha: str | None = None,
    plugin_slug: str = '',
    run_url: str | None = None,
    release_url: str | None = None,
    from_environment: str | None = None,
    external_run_id: str | None = None,
    occurred_at: datetime.datetime | None = None,
    ci_status: str = 'unknown',
    ci_override: bool = False,
    credential: str | None = None,
) -> common_models.OperationLog:
    """Build a ``Deployed`` ``operations_log`` row, or a ``Released``
    row when ``environment_slug`` is empty.

    Shared by the in-product deploy/promote audit writer and the
    maintenance ops-log backfill so the history pane renders every
    deploy identically. Plugin-supplied URLs (``run_url`` /
    ``release_url``) are filtered through :func:`safe_audit_url` so
    non-http(s) schemes never reach the audit JSON or the ``link``.

    ``commit_sha`` is the committish the deploy shipped, recorded even
    when ``version`` is a tag: the operations-log UI correlates the rows
    of one release train across environments by tag *or* committish, and
    an untagged environment (testing deploys straight off a commit) only
    shares the committish with its later tagged promotions.

    ``occurred_at`` is only overridden when supplied; callers that
    backfill historical deploys pin it to the real deploy time because
    ``lookup_ops_log_performed_by`` ranks with
    ``argMax(performed_by, occurred_at)`` -- the row must sort by when
    the deploy actually happened, not when it was recorded. Omitting it
    keeps the model default (now).

    ``ci_status`` is the rolled-up CI state of ``commit_sha`` as observed
    when the promote / release was requested, and ``ci_override`` records
    that an operator acknowledged a failing one to get here (ENG-102).
    Both default to the "nothing was checked" case so the backfill and
    resync callers, which observe deployments rather than CI, need not
    supply them.

    ``credential`` names the Integration credential the action ran on
    when it was not the actor's own (e.g.
    ``'github-app installation 12345678'``), so a deploy made by an
    autonomous principal records the authority that carried it out and
    not only the service account that asked.  It goes in the description
    blob rather than into ``recorded_by`` / ``performed_by``: those stay
    bare identifiers, because the activity feed and
    ``lookup_ops_log_performed_by`` match on them.
    """
    safe_run_url = safe_audit_url(run_url)
    description = json.dumps(
        {
            'action': action,
            'ci_override': ci_override,
            'ci_status': ci_status,
            'commit_sha': commit_sha,
            'credential': credential,
            'plugin_slug': plugin_slug,
            'run_url': safe_run_url,
            'release_url': safe_audit_url(release_url),
            'from_environment': from_environment,
        },
        sort_keys=True,
    )
    fields: dict[str, typing.Any] = {
        'recorded_by': recorded_by,
        'performed_by': performed_by,
        'project_id': project_id,
        'organization_id': organization_id,
        'project_slug': project_slug,
        'environment_slug': environment_slug,
        'entry_type': 'Deployed' if environment_slug else 'Released',
        'description': description,
        'link': safe_run_url,
        'version': version,
        'plugin_slug': plugin_slug,
        'external_run_id': external_run_id,
    }
    if occurred_at is not None:
        fields['occurred_at'] = occurred_at
    return common_models.OperationLog(**fields)


# Only a row with an environment is a deployment. A hand-written
# 'Deployed' entry, or one from before 'Released' existed, can have no
# environment.
HAS_ENVIRONMENT: typing.LiteralString = "environment_slug != ''"
DEPLOYED_TO_ENVIRONMENT: typing.LiteralString = (
    "entry_type = 'Deployed' AND " + HAS_ENVIRONMENT
)

_ORG_ENVIRONMENTS_QUERY: typing.LiteralString = (
    'MATCH (e:Environment)-[:BELONGS_TO]->'
    '(:Organization {{slug: {org_slug}}}) '
    'WHERE e.slug IN {slugs} RETURN e.slug AS slug'
)


async def require_org_environments(
    db: graph.Graph,
    org_slug: str,
    slugs: collections.abc.Iterable[str | None],
) -> None:
    """Raise 422 for an environment slug that is not in the
    organization. A plugin puts the slug into its own queries (a log
    search, a parameter path), so another value could widen them to
    data that is not the project's."""
    wanted = sorted({slug for slug in slugs if slug})
    if not wanted:
        return
    records = await db.execute(
        _ORG_ENVIRONMENTS_QUERY,
        {'org_slug': org_slug, 'slugs': wanted},
        ['slug'],
    )
    found = {graph.parse_agtype(r['slug']) for r in records}
    if missing := [slug for slug in wanted if slug not in found]:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'Environment {missing[0]!r} is not in organization '
            f'{org_slug!r}',
        )


async def caller_org_ids(
    db: graph.Graph, auth: permissions.AuthContext
) -> list[str]:
    """The ids of the caller's organizations, for an ``IN`` filter on
    ``organization_id``. The ids come from the membership query itself:
    a second lookup by slug could return the id of another organization
    that took a renamed slug. An organization with no id yet is left
    out."""
    return list((await permissions.member_organizations(db, auth)).values())


async def lookup_project_slugs(
    db: graph.Graph,
    project_id: str,
) -> tuple[str, str | None]:
    """Look up the project's slug and the slug of its owning team.

    Returns ``('', None)`` on lookup failure or missing project — these
    are template-only inputs (never authorization-relevant) and audit
    writes also tolerate an empty slug.
    """
    slug, team_slug, _ = await lookup_project_owner(db, project_id)
    return slug, team_slug


async def lookup_project_owner(
    db: graph.Graph,
    project_id: str,
) -> tuple[str, str | None, str]:
    """:func:`lookup_project_slugs` and the id of the organization that
    owns the project, ``''`` when there is none, in one query."""
    query: typing.LiteralString = (
        'MATCH (p:Project {{id: {project_id}}}) '
        'OPTIONAL MATCH (p)-[:OWNED_BY]->(t:Team) '
        'OPTIONAL MATCH (t)-[:BELONGS_TO]->(o:Organization) '
        'RETURN p.slug AS slug, t.slug AS team_slug, o.id AS org_id'
    )
    try:
        records = await db.execute(
            query,
            {'project_id': project_id},
            ['slug', 'team_slug', 'org_id'],
        )
    except Exception:  # noqa: BLE001
        LOGGER.debug('Project slug lookup failed', exc_info=True)
        return '', None, ''
    if not records:
        return '', None, ''
    slug_raw = graph.parse_agtype(records[0]['slug'])
    team_raw = graph.parse_agtype(records[0].get('team_slug'))
    org_raw = graph.parse_agtype(records[0].get('org_id'))
    return (
        str(slug_raw) if slug_raw else '',
        str(team_raw) if team_raw else None,
        str(org_raw) if org_raw else '',
    )


_PROJECT_ORG_ID_QUERY: typing.LiteralString = (
    'MATCH (p:Project {{id: {project_id}}})-[:OWNED_BY]->(:Team)'
    '-[:BELONGS_TO]->(o:Organization) RETURN o.id AS id LIMIT 1'
)


async def lookup_project_organization_id(
    db: graph.Graph, project_id: str
) -> str:
    """The id of the organization that owns the project, or ``''``
    when the project or its owner is missing. An ``operations_log``
    row records it as ``organization_id``."""
    records = await db.execute(
        _PROJECT_ORG_ID_QUERY, {'project_id': project_id}, ['id']
    )
    value = graph.parse_agtype(records[0]['id']) if records else None
    return str(value) if value else ''


_PROJECT_ORG_SLUG_QUERY: typing.LiteralString = (
    'MATCH (p:Project {{id: {project_id}}})-[:OWNED_BY]->(:Team)'
    '-[:BELONGS_TO]->(o:Organization) RETURN o.slug AS slug LIMIT 1'
)


async def lookup_project_organization_slug(
    db: graph.Graph, project_id: str
) -> str | None:
    """The slug of the organization that owns the project, or ``None``
    when the project or its owner is missing."""
    records = await db.execute(
        _PROJECT_ORG_SLUG_QUERY, {'project_id': project_id}, ['slug']
    )
    value = graph.parse_agtype(records[0]['slug']) if records else None
    return str(value) if value else None


async def lookup_project_name_description(
    db: graph.Graph,
    project_id: str,
) -> tuple[str | None, str | None]:
    """Look up the project's display name and description.

    Returns ``(None, None)`` on lookup failure or missing project, and
    ``None`` for either field the project does not set.  The lifecycle
    dispatcher hydrates :class:`PluginContext` from this so a plugin
    sees the same values on every event, instead of only on the paths
    whose endpoint remembered to pass them (issue #254, defect 4).

    ``None`` here means "not set on the project", which plugins are
    expected to treat as "leave the remote field alone" rather than
    "clear it" -- a distinction the empty string cannot carry.
    """
    query: typing.LiteralString = (
        'MATCH (p:Project {{id: {project_id}}}) '
        'RETURN p.name AS name, p.description AS description'
    )
    try:
        records = await db.execute(
            query,
            {'project_id': project_id},
            ['name', 'description'],
        )
    except Exception:  # noqa: BLE001
        LOGGER.debug('Project name/description lookup failed', exc_info=True)
        return None, None
    if not records:
        return None, None
    name_raw = graph.parse_agtype(records[0]['name'])
    description_raw = graph.parse_agtype(records[0].get('description'))
    return (
        str(name_raw) if name_raw is not None else None,
        str(description_raw) if description_raw is not None else None,
    )


class ProjectLinksChangedError(Exception):
    """A project's links changed between reading and rewriting them."""


def _decode_links(raw: object) -> dict[str, str] | None:
    """Decode a stored ``p.links`` value; ``None`` when it is unreadable.

    ``links`` is persisted as a JSON-encoded string on the AGE node (not
    a property map), so ``parse_agtype`` returns ``str`` here -- decode
    it once more to recover the dict. Empty entries are dropped.
    """
    if raw is None:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except TypeError, ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    items = typing.cast('dict[object, object]', raw)
    return {str(k): str(v) for k, v in items.items() if v}


async def lookup_project_links(
    db: graph.Graph,
    project_id: str,
) -> dict[str, str]:
    """Return the project's external link map.

    Returns ``{}`` on lookup failure or when no links are set. Plugins
    use these as a side-channel for per-project state (e.g. resolving
    a GitHub owner/repo from the ``github-repository`` link) so that
    callers don't have to duplicate the data as assignment options.
    """
    try:
        return await read_project_links(db, project_id)
    except Exception:  # noqa: BLE001
        LOGGER.debug('Project links lookup failed', exc_info=True)
        return {}


async def read_project_links(
    db: graph.Graph,
    project_id: str,
) -> dict[str, str]:
    """Return the project's external link map, raising if unreadable.

    Unlike :func:`lookup_project_links`, a failed query raises and links
    that cannot be decoded raise :class:`ValueError`, so a caller can
    tell an unreadable map from an empty one. Returns ``{}`` when the
    project does not exist or has no links.
    """
    query: typing.LiteralString = (
        'MATCH (p:Project {{id: {project_id}}}) RETURN p.links AS links'
    )
    records = await db.execute(query, {'project_id': project_id}, ['links'])
    if not records:
        return {}
    links = _decode_links(graph.parse_agtype(records[0].get('links')))
    if links is None:
        raise ValueError(f'Project {project_id} has unreadable links')
    return links


async def update_project_link(
    db: graph.Graph,
    project_id: str,
    key: str,
    url: str,
    expected: str | None = None,
) -> bool:
    """Set a single entry in the project's external link map.

    Reads the current links, sets ``links[key] = url``, and writes the
    map back as the JSON-encoded string ``p.links`` is stored as on the
    AGE node. Returns ``True`` when a write happened and ``False`` when
    the link already had ``url`` or the project does not exist (a
    no-op). Used to self-heal a stale ``github-repository`` link after a
    deployment plugin reports the remote repository was renamed, and to
    bring links in line with their link definition's URL rules.

    The write replaces the whole map, so it never writes over links it
    could not read: a failed read raises, and the write applies only
    while ``p.links`` still holds the value read. A caller that derived
    ``url`` from a link it read earlier passes that link as ``expected``,
    so a change made before this read is not overwritten either.

    Raises:
        ProjectLinksChangedError: The link no longer holds ``expected``,
            or the links changed between the read and the write; nothing
            was written.
        ValueError: The stored links could not be decoded.

    """
    read: typing.LiteralString = (
        'MATCH (p:Project {{id: {project_id}}}) RETURN p.links AS links'
    )
    records = await db.execute(read, {'project_id': project_id}, ['links'])
    if not records:
        return False
    stored = graph.parse_agtype(records[0].get('links'))
    links = _decode_links(stored)
    if links is None:
        raise ValueError(f'Project {project_id} has unreadable links')
    if links.get(key) == url:
        return False
    if expected is not None and links.get(key) != expected:
        raise ProjectLinksChangedError(
            f'The {key} link of project {project_id} changed before it '
            f'was updated'
        )
    links[key] = url
    params: dict[str, typing.Any] = {
        'project_id': project_id,
        'links': json.dumps(links),
    }
    write: typing.LiteralString
    if stored is None:
        write = (
            'MATCH (p:Project {{id: {project_id}}}) WHERE p.links IS NULL '
            'SET p.links = {links} RETURN p.id AS id'
        )
    else:
        params['stored'] = stored
        write = (
            'MATCH (p:Project {{id: {project_id}}}) '
            'WHERE p.links = {stored} '
            'SET p.links = {links} RETURN p.id AS id'
        )
    if not await db.execute(write, params, ['id']):
        raise ProjectLinksChangedError(
            f'The links of project {project_id} changed while updating '
            f'the {key} link'
        )
    return True


async def persist_link_writeback(db: graph.Graph, ctx: PluginContext) -> None:
    """Persist a project-link URL a plugin reported on ``ctx``.

    A deployment / lifecycle plugin sets ``ctx.link_writeback`` when the
    canonical URL for one of the project's external links has changed --
    e.g. after creating a new repo, after a rename that returned a
    ``301``, or after a transfer to a new owner. Rewrite the project's
    stored link so later calls hit the canonical URL and the UI shows
    the current name. Best-effort: a write failure is logged and
    swallowed so persistence never fails the user-facing request whose
    result we already have.
    """
    writeback = ctx.link_writeback
    if writeback is None:
        return
    try:
        changed = await update_project_link(
            db, ctx.project_id, writeback.link_key, writeback.new_url
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Failed to persist link writeback for project %s',
            ctx.project_id,
            exc_info=True,
        )
        return
    if changed:
        LOGGER.info(
            'Persisted %s link for project %s (%s -> %s)',
            writeback.link_key,
            ctx.project_id,
            writeback.old_owner_repo,
            writeback.new_owner_repo,
        )


async def merge_project_links(
    db: graph.Graph,
    project_id: str,
    *,
    add: dict[str, str] | None = None,
    remove: collections.abc.Iterable[str] | None = None,
) -> bool:
    """Apply additions and removals to the project's external link map.

    Reads the current links once, applies ``add`` (set/overwrite) and
    ``remove`` (drop keys), and writes the map back as the JSON-encoded
    string ``p.links`` is stored as on the AGE node. Returns ``True``
    when the map changed. Companion to :func:`update_project_link` for
    the multi-key / removal case driven by a service writeback.
    """
    links = await lookup_project_links(db, project_id)
    updated = dict(links)
    for key, url in (add or {}).items():
        if url:
            updated[key] = url
    for key in remove or ():
        updated.pop(key, None)
    if updated == links:
        return False
    query: typing.LiteralString = (
        'MATCH (p:Project {{id: {project_id}}}) '
        'SET p.links = {links} RETURN p.id AS id'
    )
    await db.execute(
        query,
        {'project_id': project_id, 'links': json.dumps(updated)},
        ['id'],
    )
    return True


async def lookup_project_exists_in(
    db: graph.Graph,
    project_id: str,
) -> list[ServiceConnection]:
    """Return the project's ``EXISTS_IN`` connections.

    One :class:`ServiceConnection` per
    ``(:Project)-[:EXISTS_IN]->(:Integration)`` edge, carrying the
    integration slug, the edge ``identifier``, and the canonical API
    URL. Returns ``[]`` when the project exists in no integrations. A
    failed query raises, so that a caller cannot take a database error
    for "not connected" (a plugin would then write a new edge or report
    the project as unlinked). Populated onto
    :attr:`PluginContext.service_connections` so plugins can read the
    relationship without re-querying the graph.
    """
    query: typing.LiteralString = (
        'MATCH (p:Project {{id: {project_id}}}) '
        '-[ei:EXISTS_IN]->(i:Integration) '
        'RETURN i.slug AS integration_slug, '
        'ei.identifier AS identifier, '
        'ei.canonical_url AS canonical_url, '
        'ei.verified_identifier AS verified_identifier'
    )
    records = await db.execute(
        query,
        {'project_id': project_id},
        [
            'integration_slug',
            'identifier',
            'canonical_url',
            'verified_identifier',
        ],
    )
    connections: list[ServiceConnection] = []
    for r in records:
        slug = graph.parse_agtype(r.get('integration_slug'))
        if not slug:
            continue
        identifier = graph.parse_agtype(r.get('identifier'))
        canonical_url = graph.parse_agtype(r.get('canonical_url'))
        verified = graph.parse_agtype(r.get('verified_identifier'))
        connections.append(
            ServiceConnection(
                integration_slug=str(slug),
                identifier='' if identifier is None else str(identifier),
                canonical_url=(
                    None if canonical_url is None else str(canonical_url)
                ),
                verified_identifier=None
                if verified is None
                else str(verified),
            )
        )
    return connections


_DEPENDENCY_QUERIES: dict[str, typing.LiteralString] = {
    'outbound': (
        'MATCH (p:Project {{id: {project_id}}})-[:DEPENDS_ON]->(n:Project) '
        'OPTIONAL MATCH (n)-[ei:EXISTS_IN]->(i:Integration) '
        'RETURN n.id AS project_id, n.slug AS project_slug, '
        'i.slug AS integration_slug, ei.identifier AS identifier, '
        'ei.canonical_url AS canonical_url'
    ),
    'inbound': (
        'MATCH (p:Project {{id: {project_id}}})<-[:DEPENDS_ON]-(n:Project) '
        'OPTIONAL MATCH (n)-[ei:EXISTS_IN]->(i:Integration) '
        'RETURN n.id AS project_id, n.slug AS project_slug, '
        'i.slug AS integration_slug, ei.identifier AS identifier, '
        'ei.canonical_url AS canonical_url'
    ),
}


async def lookup_project_dependencies(
    db: graph.Graph,
    project_id: str,
) -> list[ProjectDependency] | None:
    """Return the project's ``DEPENDS_ON`` neighbours in both directions.

    Each :class:`ProjectDependency` carries the neighbour's own
    ``EXISTS_IN`` connections.  Populated onto
    :attr:`PluginContext.dependencies`.  Returns ``None`` on lookup
    failure, so callers can tell "no dependencies" from "unknown".
    When the result is ``None``, the host must not wire
    :attr:`PluginContext.resolve_linked_identifiers`: without a
    resolver, capabilities do not remove remote state.
    """
    columns = [
        'project_id',
        'project_slug',
        'integration_slug',
        'identifier',
        'canonical_url',
    ]
    dependencies: list[ProjectDependency] = []
    for direction, query in _DEPENDENCY_QUERIES.items():
        try:
            records = await db.execute(
                query, {'project_id': project_id}, columns
            )
        except Exception:  # noqa: BLE001
            LOGGER.warning('Project dependency lookup failed', exc_info=True)
            return None
        by_id: dict[str, ProjectDependency] = {}
        for r in records:
            neighbour_id = graph.parse_agtype(r.get('project_id'))
            if not neighbour_id:
                continue
            dep = by_id.get(str(neighbour_id))
            if dep is None:
                dep = ProjectDependency(
                    direction=typing.cast(
                        typing.Literal['inbound', 'outbound'], direction
                    ),
                    project_id=str(neighbour_id),
                    project_slug=str(
                        graph.parse_agtype(r.get('project_slug')) or ''
                    ),
                )
                by_id[dep.project_id] = dep
            slug = graph.parse_agtype(r.get('integration_slug'))
            identifier = graph.parse_agtype(r.get('identifier'))
            if not slug or not identifier:
                continue
            canonical_url = graph.parse_agtype(r.get('canonical_url'))
            dep.service_connections.append(
                ServiceConnection(
                    integration_slug=str(slug),
                    identifier=str(identifier),
                    canonical_url=(
                        None if canonical_url is None else str(canonical_url)
                    ),
                )
            )
        dependencies.extend(by_id.values())
    return dependencies


async def lookup_linked_identifiers(
    db: graph.Graph,
    org_slug: str,
    integration_slug: str,
    identifiers: list[str],
) -> set[str]:
    """Return the ``identifiers`` bound to a project in ``org_slug``.

    Matches ``EXISTS_IN`` edges to the ``integration_slug`` Integration
    from any project owned by a team in the organization.  Returns an
    empty set on lookup failure, so a caller that removes remote state
    only for linked identifiers fails safe.
    """
    if not identifiers:
        return set()
    query: typing.LiteralString = (
        'MATCH (:Organization {{slug: {org_slug}}})<-[:BELONGS_TO]-(:Team)'
        '<-[:OWNED_BY]-(:Project)-[ei:EXISTS_IN]->'
        '(:Integration {{slug: {integration_slug}}}) '
        'WHERE ei.identifier IN {identifiers} '
        'RETURN DISTINCT ei.identifier AS identifier'
    )
    try:
        records = await db.execute(
            query,
            {
                'org_slug': org_slug,
                'integration_slug': integration_slug,
                'identifiers': identifiers,
            },
            ['identifier'],
        )
    except Exception:  # noqa: BLE001
        LOGGER.debug('Linked identifier lookup failed', exc_info=True)
        return set()
    return {
        str(value)
        for r in records
        if (value := graph.parse_agtype(r.get('identifier')))
    }


def linked_identifier_resolver(
    db: graph.Graph, org_slug: str, integration_slug: str | None
) -> (
    collections.abc.Callable[[list[str]], collections.abc.Awaitable[set[str]]]
    | None
):
    """Build the :attr:`PluginContext.resolve_linked_identifiers` hook.

    Returns ``None`` for a capability not bound to an Integration.
    """
    if not integration_slug:
        return None
    slug = integration_slug

    async def _resolve(identifiers: list[str]) -> set[str]:
        return await lookup_linked_identifiers(db, org_slug, slug, identifiers)

    return _resolve


#: Plugins whose verified identifier only an admin can change: the
#: ``github_app`` secret provider issues tokens for it (#402), and the
#: SonarQube lifecycle deletes the project it names (#775).
_ADMIN_REPOINT_PLUGINS = ['github', 'sonarqube']

#: The verified identifier of a project's ``EXISTS_IN`` edge to an
#: Integration of one of ``plugins``.
_VERIFIED_IDENTIFIER: typing.LiteralString = (
    'MATCH (:Project {{id: {project_id}}})-[ei:EXISTS_IN]->'
    '(i:Integration {{slug: {integration_slug}}}) '
    'WHERE i.plugin IN {plugins} '
    'RETURN ei.verified_identifier AS verified_identifier'
)


async def _repoint_refusal(
    db: graph.Graph, ctx: PluginContext, slug: str, identifier: str
) -> str | None:
    """Return why a non-admin cannot write ``identifier``, or ``None``.

    A plugin derives the identifier from data that any project writer
    can edit, so only an admin can change the verified identifier of an
    ``EXISTS_IN`` edge to a plugin in :data:`_ADMIN_REPOINT_PLUGINS`.
    """
    records = await db.execute(
        _VERIFIED_IDENTIFIER,
        {
            'project_id': ctx.project_id,
            'integration_slug': slug,
            'plugins': _ADMIN_REPOINT_PLUGINS,
        },
        ['verified_identifier'],
    )
    for row in records:
        verified = graph.parse_agtype(row.get('verified_identifier'))
        if verified is not None and str(verified) != identifier:
            return (
                f'Refusing to change the verified identifier from '
                f'{verified} to {identifier}: only an admin can point '
                'the project at a different remote.'
            )
    return None


#: Another project in the organization with an ``EXISTS_IN`` edge to
#: the same Integration and identifier.
_IDENTIFIER_HOLDER: typing.LiteralString = (
    'MATCH (o:Organization {{slug: {org_slug}}})<-[:BELONGS_TO]-(:Team)'
    '<-[:OWNED_BY]-(p:Project)-[ei:EXISTS_IN]->'
    '(i:Integration {{slug: {integration_slug}}})-[:BELONGS_TO]->(o) '
    'WHERE ei.identifier = {identifier} AND p.id <> {project_id} '
)
_IDENTIFIER_HOLDER_RETURN: typing.LiteralString = (
    'RETURN i.plugin AS plugin, p.slug AS project_slug LIMIT 1'
)
#: Only a holder whose edge the plugin verified from the remote API.
_VERIFIED_HOLDER: typing.LiteralString = (
    'AND ei.verified_identifier = ei.identifier '
)
#: Another project in the organization with an ``EXISTS_IN`` edge with
#: the same identifier to any Integration of the same plugin. Two
#: Integrations can point at one remote server, so a check that guards
#: a remote delete must not stop at one Integration slug.
_PLUGIN_IDENTIFIER_HOLDER: typing.LiteralString = (
    'MATCH (o:Organization {{slug: {org_slug}}})'
    '<-[:BELONGS_TO]-(src:Integration {{slug: {integration_slug}}}) '
    'MATCH (o)<-[:BELONGS_TO]-(:Team)<-[:OWNED_BY]-(p:Project)'
    '-[ei:EXISTS_IN]->(i:Integration)-[:BELONGS_TO]->(o) '
    'WHERE i.plugin = src.plugin AND ei.identifier = {identifier} '
    'AND p.id <> {project_id} '
)


async def identifier_holder(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    integration_slug: str,
    identifier: str,
) -> str | None:
    """Return the slug of another project that holds ``identifier``.

    Looks for an ``EXISTS_IN`` edge with ``identifier`` to any
    Integration of the same plugin as ``integration_slug``, from a
    project in ``org_slug`` other than ``project_id``. Returns ``None``
    when there is none. A lookup failure raises, so a caller that
    removes remote state stops.
    """
    records = await db.execute(
        _PLUGIN_IDENTIFIER_HOLDER + _IDENTIFIER_HOLDER_RETURN,
        {
            'org_slug': org_slug,
            'integration_slug': integration_slug,
            'identifier': identifier,
            'project_id': project_id,
        },
        ['plugin', 'project_slug'],
    )
    for row in records:
        return str(graph.parse_agtype(row.get('project_slug')))
    return None


class SharedIdentifierRefused(Exception):
    """:func:`claim_identifier` refused the write; the message says why."""


async def claim_identifier(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    slug: str,
    identifier: str,
    write: collections.abc.Callable[
        [graph.CypherExecute], collections.abc.Awaitable[T]
    ],
    *,
    verified: bool = False,
) -> T:
    """Run ``write`` unless :func:`shared_identifier_refusal` refuses.

    The holder check and ``write`` run in one transaction under an
    advisory lock on the organization, Integration, and identifier.
    Thus two projects that claim one unused identifier at the same
    time cannot both get an ``EXISTS_IN`` edge to it: AGE has no
    unique constraint that stops the second edge.

    Raises :class:`SharedIdentifierRefused`, and writes nothing, when
    the check refuses.
    """

    async def claim(execute: graph.CypherExecute) -> T:
        refusal = await shared_identifier_refusal(
            execute, org_slug, project_id, slug, identifier, verified=verified
        )
        if refusal is not None:
            raise SharedIdentifierRefused(refusal)
        return await write(execute)

    return await db.locked(f'exists-in:{org_slug}:{slug}:{identifier}', claim)


async def shared_identifier_refusal(
    execute: graph.CypherExecute,
    org_slug: str,
    project_id: str,
    slug: str,
    identifier: str,
    *,
    verified: bool = False,
) -> str | None:
    """Return why ``identifier`` cannot be shared, or ``None``.

    Refuses when another project in the organization already holds
    ``identifier`` for the same Integration and the plugin declares
    ``shareable_service_identifier = False`` (issue #639). A plugin
    that is not loaded is treated as shareable.

    Set ``verified`` for a plugin writeback that verified
    ``identifier`` from the remote API. Then only a verified holder
    refuses, so a manual link made first cannot squat the identifier.
    A manual link is refused by any holder.
    """
    query: typing.LiteralString = (
        _IDENTIFIER_HOLDER
        + (_VERIFIED_HOLDER if verified else '')
        + _IDENTIFIER_HOLDER_RETURN
    )
    records = await execute(
        query,
        {
            'org_slug': org_slug,
            'integration_slug': slug,
            'identifier': identifier,
            'project_id': project_id,
        },
        ['plugin', 'project_slug'],
    )
    for row in records:
        plugin = str(graph.parse_agtype(row.get('plugin')))
        try:
            entry = plugin_registry.get_plugin(plugin)
        except plugin_errors.PluginNotFoundError:
            return None
        if entry.manifest.shareable_service_identifier:
            return None
        holder = graph.parse_agtype(row.get('project_slug'))
        return (
            f'Refusing to link {identifier!r}: project {holder!r} is '
            f'already linked to it in the {slug!r} integration.'
        )
    return None


async def persist_service_writeback(
    db: graph.Graph, ctx: PluginContext, auth: permissions.AuthContext
) -> str | None:
    """Persist a project's service relationship a plugin reported on ``ctx``.

    A lifecycle plugin sets ``ctx.service_writeback`` when a call
    created, moved, or tore down the project's relationship with the
    Integration it is bound to (``ctx.integration_slug``). Upsert the
    ``EXISTS_IN`` edge (identifier + canonical API URL) and merge any
    dashboard links into ``Project.links`` -- or, when ``remove`` is set,
    delete the edge and drop those link keys. Best-effort: a write
    failure is logged and swallowed so persistence never fails the
    user-facing request whose result we already have.

    Returns a refusal message, and writes nothing, when a caller that
    is not an admin would change the verified identifier of a GitHub
    or SonarQube edge (see :func:`_repoint_refusal`), or when another
    project already
    holds an identifier the plugin declares not shareable. Otherwise
    returns ``None``.
    """
    writeback = ctx.service_writeback
    if writeback is None:
        return None
    slug = ctx.integration_slug
    if not slug:
        LOGGER.warning(
            'Service writeback for project %s has no bound '
            'integration_slug; skipping',
            ctx.project_id,
        )
        return None
    try:
        if writeback.remove:
            await _delete_exists_in(db, ctx.org_slug, ctx.project_id, slug)
            await merge_project_links(
                db, ctx.project_id, remove=writeback.dashboard_links.keys()
            )
        else:
            refusal = None
            if not auth.is_admin:
                refusal = await _repoint_refusal(
                    db, ctx, slug, writeback.identifier
                )
            if refusal is None:
                try:
                    await claim_identifier(
                        db,
                        ctx.org_slug,
                        ctx.project_id,
                        slug,
                        writeback.identifier,
                        lambda execute: _merge_exists_in(
                            execute,
                            ctx.org_slug,
                            ctx.project_id,
                            slug,
                            writeback.identifier,
                            writeback.canonical_url,
                            writeback.webhook_secret_enc,
                        ),
                        verified=True,
                    )
                except SharedIdentifierRefused as exc:
                    refusal = str(exc)
            if refusal is not None:
                LOGGER.warning(
                    'Refused service writeback for project %s (%s): %s',
                    ctx.project_id,
                    slug,
                    refusal,
                )
                return refusal
            await merge_project_links(
                db, ctx.project_id, add=writeback.dashboard_links
            )
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Failed to persist service writeback for project %s (%s)',
            ctx.project_id,
            slug,
            exc_info=True,
        )
        return None
    LOGGER.info(
        'Persisted EXISTS_IN edge for project %s -> %s (%s)',
        ctx.project_id,
        slug,
        'removed' if writeback.remove else writeback.identifier,
    )
    return None


async def _merge_exists_in(
    execute: graph.CypherExecute,
    org_slug: str,
    project_id: str,
    integration_slug: str,
    identifier: str,
    canonical_url: str,
    webhook_secret_enc: str | None = None,
) -> None:
    """Upsert the ``EXISTS_IN`` edge for ``(project, integration)``.

    ``webhook_secret_enc`` is an opaque, already-encrypted secret (the
    plugin encrypts it; this never decrypts or re-encrypts it) stored on
    the edge alongside ``identifier`` for a gateway to read back at
    webhook-delivery time. When ``None`` the ``SET`` omits it, so an
    existing edge's secret is left untouched.

    ``verified_identifier`` records that the plugin wrote this
    identifier from the remote API. Only this path sets it: the project
    services endpoints write free-text identifiers and never touch it.
    The ``github_app`` secret provider trusts only this property.
    """
    # Conditionally append the secret to the SET clause so a writeback
    # without one cannot null out a previously-stored secret. Both
    # branches are string literals, keeping the query a ``LiteralString``.
    secret_set: typing.LiteralString = (
        ',\n        ei.webhook_secret_enc = {webhook_secret_enc}'
        if webhook_secret_enc is not None
        else ''
    )
    query: typing.LiteralString = (
        """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    MATCH (i:Integration {{slug: {integration_slug}}})
          -[:BELONGS_TO]->(o)
    MERGE (p)-[ei:EXISTS_IN]->(i)
    SET ei.identifier = {identifier},
        ei.verified_identifier = {identifier},
        ei.canonical_url = {canonical_url}"""
        + secret_set
        + """
    RETURN ei.identifier AS identifier
    """
    )
    params: dict[str, typing.Any] = {
        'org_slug': org_slug,
        'project_id': project_id,
        'integration_slug': integration_slug,
        'identifier': identifier,
        'canonical_url': canonical_url,
    }
    if webhook_secret_enc is not None:
        params['webhook_secret_enc'] = webhook_secret_enc
    await execute(query, params, ['identifier'])


async def _delete_exists_in(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    integration_slug: str,
) -> None:
    """Remove the ``EXISTS_IN`` edge for ``(project, integration)``.

    Idempotent.
    """
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (p)-[ei:EXISTS_IN]->
          (i:Integration {{slug: {integration_slug}}})
    DELETE ei
    """
    await db.execute(
        query,
        {
            'org_slug': org_slug,
            'project_id': project_id,
            'integration_slug': integration_slug,
        },
        [],
    )


async def lookup_project_type_slugs(
    db: graph.Graph,
    project_id: str,
) -> list[str]:
    """Return slugs for every ProjectType the project is tagged with.

    Returns ``[]`` on lookup failure or when the project has no type
    edges. Plugins use this list as a side-channel for per-project
    discovery (e.g. ``owner`` derivation when the project lacks an
    explicit GitHub Repository link).
    """
    query: typing.LiteralString = (
        'MATCH (p:Project {{id: {project_id}}})-[:TYPE]->(pt:ProjectType) '
        'RETURN pt.slug AS slug'
    )
    try:
        records = await db.execute(query, {'project_id': project_id}, ['slug'])
    except Exception:  # noqa: BLE001
        LOGGER.debug('Project type lookup failed', exc_info=True)
        return []
    slugs: list[str] = []
    for row in records:
        raw = graph.parse_agtype(row.get('slug'))
        if isinstance(raw, str) and raw:
            slugs.append(raw)
    return slugs


def extract_role_slug(
    operations: list[json_patch.PatchOperation],
) -> str:
    """Extract ``role_slug`` from a JSON Patch membership update.

    The body must be a single ``replace`` (or ``add``) operation
    targeting ``/role_slug`` with a non-empty string value.

    Parameters:
        operations: The parsed JSON Patch operations.

    Returns:
        The new role slug.

    Raises:
        fastapi.HTTPException: HTTP 400 if the patch is malformed.

    """
    if len(operations) != 1:
        raise fastapi.HTTPException(
            status_code=400,
            detail=('Membership patch must contain exactly one operation'),
        )
    op = operations[0]
    if op.op not in ('replace', 'add'):
        raise fastapi.HTTPException(
            status_code=400,
            detail="Membership patch op must be 'replace' or 'add'",
        )
    if op.path != '/role_slug':
        raise fastapi.HTTPException(
            status_code=400,
            detail="Membership patch path must be '/role_slug'",
        )
    if not isinstance(op.value, str) or not op.value:
        raise fastapi.HTTPException(
            status_code=400,
            detail='role_slug value must be a non-empty string',
        )
    return op.value

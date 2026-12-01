"""Lifecycle plugin fan-out for project state-change endpoints.

When a project state changes -- create, update, archive, unarchive,
delete, or relocate -- the API dispatches the event to every plugin
assigned to ``plugin_type='lifecycle'`` (project or project-type level).
Plugins receive a :class:`PluginContext` with hydrated identity and
return a :class:`LifecycleResult` describing their per-plugin outcome.

Only ``on_project_archived`` is a required plugin hook; every other
event's missing hook resolves to ``status='skipped'``.  Failure of one
plugin never poisons the others and never rolls back the Imbi-side
state change -- the operator's intent is authoritative.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import functools
import logging
import typing

import fastapi
import httpx
import nanoid
import pydantic

from imbi.api.auth import permissions
from imbi.api.identity.host_integration import call_with_identity_retry
from imbi.api.plugins import call_with_timeout
from imbi.api.plugins.resolution import (
    ResolvedCapability,
    build_plugin_context,
    resolve_all_capabilities,
)
from imbi.api.settings import get_server_config
from imbi.common import graph, iggy
from imbi.common.plugins import decrypt_integration_credentials
from imbi.common.plugins.base import (
    LifecycleCapability,
    LifecycleResult,
    LinkWriteback,
    PluginContext,
    ProjectDependency,
    ServiceConnection,
    ServiceWriteback,
)
from imbi.common.plugins.errors import PluginCredentialsMissing

# ``_helpers`` lives in ``imbi.api.endpoints`` whose package ``__init__``
# imports every endpoint module (including ``projects``).  Since
# ``projects`` re-imports this module to call :func:`dispatch_lifecycle`,
# a top-level ``from imbi.api.endpoints._helpers import ...`` would
# create a circular import.  Pull the helpers in lazily inside
# :func:`dispatch_lifecycle` to keep both modules free of the cycle.

LOGGER = logging.getLogger(__name__)

LifecycleEvent = typing.Literal[
    'created',
    'updated',
    'archived',
    'unarchived',
    'deleted',
    'relocated',
    'dependencies_changed',
]

#: Map of lifecycle events to the matching ``LifecycleCapability`` hook
#: name.  Centralized here so both the dispatcher and any future
#: capability checks read from the same source.
_EVENT_METHOD: dict[LifecycleEvent, str] = {
    'created': 'on_project_created',
    'updated': 'on_project_updated',
    'archived': 'on_project_archived',
    'unarchived': 'on_project_unarchived',
    'deleted': 'on_project_deleted',
    'relocated': 'on_project_relocated',
    'dependencies_changed': 'on_project_dependencies_changed',
}


def build_project_ui_url(project_id: str) -> str | None:
    """Resolve the canonical UI deep link for a project.

    The UI's project detail route is ``/projects/{project_id}`` (see
    ``ui/src/App.tsx`` and the UI's ``llms.txt``); projects are keyed
    by id alone, so the organization is not part of the path.

    Returns ``None`` when ``IMBI_UI_URL`` is unset so lifecycle plugins
    can skip writing the equivalent of a GitHub repo ``homepage``
    without falling back to a localhost URL that would point at
    nothing meaningful for a third party.

    Lives here rather than in the endpoint module because
    :func:`dispatch_lifecycle` derives the value for every event and the
    GitHub doctor compares the repo ``homepage`` against it; it is pure
    -- configuration plus one argument -- so it needs no lookup and has
    no place in :class:`LifecycleContextBundle`.
    """
    base = get_server_config().ui_url
    if not base:
        return None
    return f'{base}/projects/{project_id}'


class _Unset:
    """Marker for a dispatch argument the caller did not supply.

    ``None`` is a real value on the context -- it means "not set on the
    project", which plugins read as "leave the remote field alone".  So
    an omitted argument cannot be spelled ``None`` without collapsing
    the two, which is how a sync came to clear repo metadata it had no
    value for (issue #254, defect 4).  A caller that supplies ``None``
    explicitly still overrides the hydrated value.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return '<unset>'


_UNSET = _Unset()


@dataclasses.dataclass(slots=True)
class LifecycleContextBundle:
    """Pre-fetched project context for the lifecycle dispatcher.

    The delete endpoint needs the project's slug / links / type slugs
    *before* ``DETACH DELETE`` runs (otherwise the helpers would look
    up a project that no longer exists).  Callers that already hold the
    data -- including the rest of the lifecycle path that could
    short-circuit a round trip -- pass a bundle through to
    :func:`dispatch_lifecycle`.  Callers that don't hold it can let the
    dispatcher fetch it implicitly (the archive / unarchive path still
    does this for back-compat).
    """

    project_slug: str
    team_slug: str | None
    project_links: dict[str, str]
    project_type_slugs: list[str]
    service_connections: list[ServiceConnection] = dataclasses.field(
        default_factory=list
    )
    project_name: str | None = None
    project_description: str | None = None
    # ``None`` when the dependency lookup failed.
    dependencies: list[ProjectDependency] | None = dataclasses.field(
        default_factory=list
    )
    #: The id of the organization that owns the project, for the
    #: ``events`` rows of the dispatch.
    organization_id: str = ''


async def build_lifecycle_context_bundle(
    db: graph.Graph, project_id: str
) -> LifecycleContextBundle:
    """Pre-fetch lifecycle context the dispatcher would otherwise look up.

    Use this before a ``DETACH DELETE`` so the bundle survives the
    write, and pass it as ``bundle=`` to :func:`dispatch_lifecycle`.
    """
    from imbi.api.endpoints._helpers import (
        lookup_project_dependencies,
        lookup_project_exists_in,
        lookup_project_links,
        lookup_project_name_description,
        lookup_project_owner,
        lookup_project_type_slugs,
    )

    # Independent DB lookups; gather them concurrently so each lifecycle
    # dispatch pays one round-trip latency rather than several.
    (
        (project_slug, team_slug, organization_id),
        project_links,
        project_type_slugs,
        service_connections,
        (project_name, project_description),
        dependencies,
    ) = await asyncio.gather(
        lookup_project_owner(db, project_id),
        lookup_project_links(db, project_id),
        lookup_project_type_slugs(db, project_id),
        lookup_project_exists_in(db, project_id),
        lookup_project_name_description(db, project_id),
        lookup_project_dependencies(db, project_id),
    )
    return LifecycleContextBundle(
        project_slug=project_slug,
        team_slug=team_slug,
        project_links=project_links,
        project_type_slugs=project_type_slugs,
        service_connections=service_connections,
        project_name=project_name,
        project_description=project_description,
        dependencies=dependencies,
        organization_id=organization_id,
    )


class LifecycleInvocation(pydantic.BaseModel):
    """Per-plugin outcome surfaced to the operator after a lifecycle event."""

    integration_id: str
    plugin_slug: str
    status: typing.Literal['ok', 'skipped', 'failed']
    message: str | None = None
    artifacts: dict[str, str] = {}


async def dispatch_lifecycle(
    db: graph.Graph,
    project_id: str,
    org_slug: str,
    event: LifecycleEvent,
    auth: permissions.AuthContext,
    *,
    bundle: LifecycleContextBundle | None = None,
    resolved_list: list[ResolvedCapability] | None = None,
    previous_project_slug: str | None = None,
    previous_project_type_slugs: list[str] | None = None,
    previous_team_slug: str | None = None,
    project_name: str | _Unset | None = _UNSET,
    project_description: str | _Unset | None = _UNSET,
    project_ui_url: str | _Unset | None = _UNSET,
) -> list[LifecycleInvocation]:
    """Invoke every lifecycle plugin assigned to ``project_id``.

    Returns one :class:`LifecycleInvocation` per plugin.  Empty list
    when no lifecycle plugins are assigned.  All exceptions are caught
    and translated into a ``status='failed'`` result so the caller can
    surface them without rolling back the Imbi state change.

    Pass ``bundle`` for events like ``'deleted'`` where the caller
    needs to capture project context before a destructive write;
    otherwise the dispatcher looks the data up.  ``resolved_list`` is
    the sibling escape hatch for the bound capabilities: on ``'deleted'``
    the project node is already gone by dispatch time, so resolving its
    bindings here would raise ``LookupError`` ("Project not found") --
    the caller resolves them before the ``DETACH DELETE`` and passes
    them in.  The optional ``previous_*`` fields populate
    :class:`PluginContext` for plugins that need a before/after view
    (``'updated'`` / ``'relocated'``).
    """
    # Lazy import to avoid the endpoints/_helpers <-> this-module cycle.
    from imbi.api.endpoints._helpers import (
        identifier_holder,
        linked_identifier_resolver,
    )

    if resolved_list is None:
        resolved_list = await resolve_all_capabilities(
            db, project_id, 'lifecycle'
        )
    if not resolved_list:
        return []

    if bundle is None:
        bundle = await build_lifecycle_context_bundle(db, project_id)

    # Hydrated from the project unless the caller supplied a value.
    # Every event gets them this way, so a handler can no longer see a
    # populated field on one dispatch path and an empty one on another.
    resolved_name = (
        bundle.project_name
        if isinstance(project_name, _Unset)
        else project_name
    )
    resolved_description = (
        bundle.project_description
        if isinstance(project_description, _Unset)
        else project_description
    )
    # Derived from configuration plus an argument this function already
    # has, so it needs no lookup and does not belong in the bundle
    # (which carries graph state read before a destructive write).
    resolved_ui_url = (
        build_project_ui_url(project_id)
        if isinstance(project_ui_url, _Unset)
        else project_ui_url
    )

    results: list[LifecycleInvocation] = []
    for resolved in resolved_list:
        ctx = PluginContext(
            project_id=project_id,
            project_slug=bundle.project_slug,
            org_slug=org_slug,
            org_id=bundle.organization_id,
            team_slug=bundle.team_slug,
            assignment_options=resolved.capability_options,
            project_links=bundle.project_links,
            project_type_slugs=bundle.project_type_slugs,
            previous_project_slug=previous_project_slug,
            previous_project_type_slugs=previous_project_type_slugs or [],
            previous_team_slug=previous_team_slug,
            project_name=resolved_name,
            project_description=resolved_description,
            project_ui_url=resolved_ui_url,
            integration_slug=resolved.integration_slug,
            integration_options=resolved.integration_options,
            capability_options=resolved.capability_options,
            service_connections=bundle.service_connections,
            dependencies=bundle.dependencies or [],
            # No resolver when the dependency lookup failed, so a
            # capability does not remove remote state on partial data.
            resolve_linked_identifiers=(
                None
                if bundle.dependencies is None
                else linked_identifier_resolver(
                    db, org_slug, resolved.integration_slug
                )
            ),
            resolve_identifier_holder=(
                functools.partial(
                    identifier_holder,
                    db,
                    org_slug,
                    project_id,
                    resolved.integration_slug,
                )
                if resolved.integration_slug
                else None
            ),
        )
        invocation = await _invoke_one(db, ctx, resolved, event, auth)
        results.append(invocation)
    # H17: emit all per-plugin events in a single publish
    # rather than one round-trip per plugin. The dispatch loop hits N
    # plugins serially, so a project assigned to a handful of plugins
    # was paying N CH round trips on every lifecycle tick.
    if results:
        await _emit_events_batch(
            project_id,
            event,
            resolved_list,
            results,
            auth,
            organization_id=bundle.organization_id,
        )
    return results


async def _invoke_one(
    db: graph.Graph,
    ctx: PluginContext,
    resolved: ResolvedCapability,
    event: LifecycleEvent,
    auth: permissions.AuthContext,
) -> LifecycleInvocation:
    """Run a single plugin and return its :class:`LifecycleInvocation`.

    Failures from the plugin, missing credentials, missing identity,
    timeouts, and ``NotImplementedError`` (for plugins without a hook
    for this event) are all translated to a
    :class:`LifecycleInvocation` instead of bubbling.
    """
    handler = typing.cast(LifecycleCapability, resolved.capability_cls())
    method_name = _EVENT_METHOD[event]

    # Detect a truly-unimplemented hook (the plugin inherits the base
    # ``LifecycleCapability`` stub) *before* we call into it.  This lets
    # a real ``NotImplementedError`` raised by an implemented hook
    # surface as ``status='failed'`` via the generic exception handler
    # instead of being misreported as ``skipped``.  ``on_project_archived``
    # is the only required hook -- a missing impl there still maps to
    # ``failed``.
    method = getattr(handler, method_name)
    base_method = getattr(LifecycleCapability, method_name, None)
    if (
        base_method is not None
        and getattr(method, '__func__', method) is base_method
    ):
        if event == 'archived':
            return LifecycleInvocation(
                integration_id=resolved.integration_id,
                plugin_slug=resolved.plugin_slug,
                status='failed',
                message=f'Plugin does not implement {method_name}',
            )
        return LifecycleInvocation(
            integration_id=resolved.integration_id,
            plugin_slug=resolved.plugin_slug,
            status='skipped',
            message=f'Plugin does not implement {method_name}',
        )

    # call_with_identity_retry re-attaches identity onto a fresh context
    # before invoking ``_call`` (attached defaults to False here), so the
    # plugin mutates that inner context, not ``ctx``. Capture any link
    # writeback it reports through the closure so we can persist the
    # link after the call regardless of which context instance was used.
    captured_writeback: list[LinkWriteback] = []
    captured_service_writeback: list[ServiceWriteback] = []

    async def _call(c: PluginContext) -> LifecycleResult:
        credentials = resolve_credentials(c, resolved)
        method = getattr(handler, method_name)
        res: LifecycleResult = await call_with_timeout(method(c, credentials))
        if c.link_writeback is not None:
            captured_writeback.append(c.link_writeback)
        if c.service_writeback is not None:
            captured_service_writeback.append(c.service_writeback)
        return res

    try:
        result = await call_with_identity_retry(
            db, ctx, resolved, auth, fn=_call
        )
    except fastapi.HTTPException as exc:
        return LifecycleInvocation(
            integration_id=resolved.integration_id,
            plugin_slug=resolved.plugin_slug,
            status='failed',
            message=_extract_http_detail(exc),
        )
    except PluginCredentialsMissing as exc:
        return LifecycleInvocation(
            integration_id=resolved.integration_id,
            plugin_slug=resolved.plugin_slug,
            status='failed',
            message=str(exc),
        )
    except httpx.HTTPStatusError as exc:
        # The remote refused the change (e.g. a 403 on a repo
        # transfer). The result tells the caller; it is not a bug.
        LOGGER.warning(
            'Lifecycle plugin %s (%s) on %s for project %s: remote '
            'answered HTTP %s',
            resolved.plugin_slug,
            resolved.integration_id,
            event,
            ctx.project_id,
            exc.response.status_code,
        )
        return LifecycleInvocation(
            integration_id=resolved.integration_id,
            plugin_slug=resolved.plugin_slug,
            status='failed',
            message=f'{type(exc).__name__}: {exc}',
        )
    except Exception as exc:
        LOGGER.exception(
            'Lifecycle plugin %s (%s) raised on %s for project %s',
            resolved.plugin_slug,
            resolved.integration_id,
            event,
            ctx.project_id,
        )
        return LifecycleInvocation(
            integration_id=resolved.integration_id,
            plugin_slug=resolved.plugin_slug,
            status='failed',
            message=f'{type(exc).__name__}: {exc}',
        )

    if captured_writeback or captured_service_writeback:
        # Lazy import to avoid the endpoints/_helpers <-> this-module
        # cycle described above.
        from imbi.api.endpoints._helpers import (
            persist_link_writeback,
            persist_service_writeback,
        )

        if captured_writeback:
            ctx.link_writeback = captured_writeback[-1]
            await persist_link_writeback(db, ctx)
        if captured_service_writeback:
            ctx.service_writeback = captured_service_writeback[-1]
            refusal = await persist_service_writeback(db, ctx, auth)
            if refusal is not None:
                return LifecycleInvocation(
                    integration_id=resolved.integration_id,
                    plugin_slug=resolved.plugin_slug,
                    status='failed',
                    message=refusal,
                )

    return LifecycleInvocation(
        integration_id=resolved.integration_id,
        plugin_slug=resolved.plugin_slug,
        status=result.status,
        message=result.message,
        artifacts=result.artifacts,
    )


async def check_archive_access(
    db: graph.Graph,
    project_id: str,
    org_slug: str,
    auth: permissions.AuthContext,
) -> None:
    """Refuse an archive or restore that a lifecycle remote would refuse.

    Call it before the Imbi write.  Each lifecycle plugin that
    overrides :meth:`LifecycleCapability.check_archive_access` is asked
    with the credentials its hook would get.  The first refusal raises
    ``403``.  A probe that fails for any other reason does not block
    the request: the hook then reports the failure, as before.
    """
    resolved_list = [
        resolved
        for resolved in await resolve_all_capabilities(
            db, project_id, 'lifecycle'
        )
        if typing.cast(
            type[LifecycleCapability], resolved.capability_cls
        ).check_archive_access
        is not LifecycleCapability.check_archive_access
    ]
    if not resolved_list:
        return
    bundle = await build_lifecycle_context_bundle(db, project_id)
    for resolved in resolved_list:
        handler = typing.cast(LifecycleCapability, resolved.capability_cls())
        ctx = build_plugin_context(
            resolved,
            project_id=project_id,
            project_slug=bundle.project_slug,
            org_slug=org_slug,
            org_id=bundle.organization_id,
            team_slug=bundle.team_slug,
            project_links=bundle.project_links,
            project_type_slugs=bundle.project_type_slugs,
        )

        async def _call(
            c: PluginContext,
            handler: LifecycleCapability = handler,
            resolved: ResolvedCapability = resolved,
        ) -> str | None:
            return await call_with_timeout(
                handler.check_archive_access(
                    c, resolve_credentials(c, resolved)
                )
            )

        try:
            reason = await call_with_identity_retry(
                db, ctx, resolved, auth, fn=_call
            )
        except Exception as exc:
            # An identity 401 must reach the client: the hook after
            # the write needs the same identity and would fail.
            if (
                isinstance(exc, fastapi.HTTPException)
                and exc.status_code == 401
            ):
                raise
            LOGGER.exception(
                'Archive access check of %s failed for project %s',
                resolved.plugin_slug,
                project_id,
            )
            continue
        if reason:
            raise fastapi.HTTPException(status_code=403, detail=reason)


def resolve_credentials(
    ctx: PluginContext,
    resolved: ResolvedCapability,
) -> dict[str, str]:
    """Pick the credentials for a lifecycle call.

    Prefers the per-user identity bearer token when one is hydrated,
    otherwise falls back to the plugin's own credential blob (service
    account PAT).  Raises :class:`PluginCredentialsMissing` when
    neither is available so the dispatcher surfaces a clear ``failed``
    invocation.

    The blob is validated against the plugin manifest's *required*
    :class:`CredentialField` names rather than a fixed
    ``access_token``/``token`` pair -- api-token plugins name their
    field differently (PagerDuty ``api_key``, Logz.io ``api_token``)
    and were being rejected despite being fully configured.
    """
    if ctx.identity is not None and ctx.identity.access_token:
        return {'access_token': ctx.identity.access_token}
    credentials = decrypt_integration_credentials(
        resolved.encrypted_credentials
    )
    required = [
        field.name
        for field in resolved.entry.manifest.credentials
        if field.required
    ]
    missing = [name for name in required if not credentials.get(name)]
    if not credentials or missing:
        detail = (
            f'missing {", ".join(missing)}'
            if missing
            else 'bind an identity or configure a service-account token'
        )
        raise PluginCredentialsMissing(
            f'No credentials available for plugin '
            f'{resolved.plugin_slug!r}: {detail}.'
        )
    return credentials


def _extract_http_detail(exc: fastapi.HTTPException) -> str:
    detail: object = exc.detail
    if isinstance(detail, dict):
        detail_dict = typing.cast(dict[str, object], detail)
        error = str(detail_dict.get('error') or 'http_error')
        integration_id = detail_dict.get('integration_id')
        # ``identity_required`` carries a ``start_url`` the UI needs to
        # surface; preserve it in the formatted string so the lifecycle
        # event log can reproduce the original re-auth handoff.
        start_url = detail_dict.get('start_url')
        parts: list[str] = []
        if integration_id:
            parts.append(f'integration_id={integration_id}')
        if start_url:
            parts.append(f'start_url={start_url}')
        if parts:
            return f'{error} ({", ".join(parts)})'
        return error
    return str(detail)


async def _emit_events_batch(
    project_id: str,
    event: LifecycleEvent,
    resolved_list: list[ResolvedCapability],
    invocations: list[LifecycleInvocation],
    auth: permissions.AuthContext,
    *,
    organization_id: str,
) -> None:
    """Publish all per-plugin lifecycle events in one batch.

    Errors here never bubble — the operator action already succeeded
    and a stream hiccup must not poison the response. H17: this
    replaces the per-invocation write that was paying N round trips
    for an N-plugin lifecycle dispatch.
    """
    if not invocations:
        return
    now = datetime.datetime.now(datetime.UTC)
    principal = auth.principal_name
    rows: list[dict[str, typing.Any]] = [
        {
            'id': nanoid.generate(),
            'project_id': project_id,
            'recorded_at': now,
            'type': f'plugin.lifecycle.{event}',
            'integration': resolved.integration_slug,
            'attributed_to': principal,
            'metadata': {'plugin_id': invocation.integration_id},
            'payload': {
                'status': invocation.status,
                'message': invocation.message,
                'artifacts': invocation.artifacts,
            },
            'organization_id': organization_id,
        }
        for resolved, invocation in zip(
            resolved_list, invocations, strict=True
        )
    ]
    try:
        await iggy.publish_rows('events', 'lifecycle', rows)
    except Exception:
        LOGGER.exception(
            'Failed to emit %d lifecycle events for project %s',
            len(rows),
            project_id,
        )

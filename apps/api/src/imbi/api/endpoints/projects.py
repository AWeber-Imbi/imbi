"""Project management endpoints.

Projects are identified by a Nano-ID (``id`` field) and may
belong to multiple project types.  See ADR-0006 for rationale.
"""

import asyncio
import collections.abc
import datetime
import hashlib
import json
import logging
import typing

import fastapi
import nanoid
import psycopg
import pydantic

from imbi.api import (
    blueprint_attributes,
    blueprint_sections,
    link_policy,
    secret_broker,
)
from imbi.api import release_periods as periods_core
from imbi.api.auth import organizations, permissions
from imbi.api.domain import scoring as scoring_models
from imbi.api.domain.models import ExistsInResponse
from imbi.api.endpoints import (
    _search_index,
    documents,
    project_stars,
    pull_requests,
)
from imbi.api.endpoints._helpers import conflict_on_unique_violation
from imbi.api.endpoints._json_fields import (
    JSONFields,
    deserialize_json_fields,
    serialize_json_fields,
)
from imbi.api.graph_sql import escape_prop, props_template, set_clause
from imbi.api.plugins import assignments as plugin_assignments
from imbi.api.plugins.lifecycle_dispatch import (
    LifecycleInvocation,
    build_lifecycle_context_bundle,
    check_archive_access,
    dispatch_lifecycle,
)
from imbi.api.plugins.resolution import resolve_all_capabilities
from imbi.api.relationships import RelationshipSpec, build_relationships
from imbi.api.scoring import OptionalValkeyClient
from imbi.api.scoring import queue as score_queue
from imbi.common import blueprints, clickhouse, graph, iggy, models, versioning
from imbi.common import deployments as deployment_nodes
from imbi.common import environments as environment_chains
from imbi.common import patch as json_patch
from imbi.common.clickhouse import client as ch_client
from imbi.common.graph import cypher as graph_cypher
from imbi.common.plugins.base import (
    LifecycleCapability,
    PluginContext,
    RelocationTarget,
)
from imbi.common.scoring import compute_score

LOGGER = logging.getLogger(__name__)

projects_router = fastapi.APIRouter(tags=['Projects'])


# -- Request / Response models ------------------------------------------


class EnvironmentRef(models.Environment):
    """Environment with dynamic edge properties from DEPLOYED_IN.

    Edge properties are defined by relationship blueprints and
    accepted via ``extra='allow'`` so they flow through to the
    response without hard-coding field names.
    """

    model_config = pydantic.ConfigDict(extra='allow')


class ProjectCreate(pydantic.BaseModel):
    """Request body for creating a project.

    Blueprint-defined fields are accepted as extra properties.
    """

    model_config = pydantic.ConfigDict(extra='allow')

    name: str
    slug: str
    description: str | None = None
    icon: pydantic.HttpUrl | str | None = None
    team_slug: str
    project_type_slugs: list[str] = pydantic.Field(min_length=1)
    environments: dict[str, dict[str, typing.Any]] = pydantic.Field(
        default_factory=dict,
        description=(
            'Map of environment slug to edge properties. '
            'Example: {"production": {"url": "https://..."}, '
            '"staging": {}}'
        ),
    )
    links: dict[str, pydantic.AnyUrl] = {}
    identifiers: dict[str, int | str] = {}
    delivery_mode: models.DeliveryMode = 'project-type'

    @pydantic.field_validator('project_type_slugs')
    @classmethod
    def _deduplicate_type_slugs(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(v))


class ProjectUpdate(pydantic.BaseModel):
    """Request body for updating a project.

    Blueprint-defined fields are accepted as extra properties.
    """

    model_config = pydantic.ConfigDict(extra='allow')

    name: str | None = None
    slug: str | None = None
    description: str | None = None
    icon: pydantic.HttpUrl | str | None = None
    team_slug: str | None = None
    project_type_slugs: list[str] | None = pydantic.Field(
        default=None, min_length=1
    )

    @pydantic.field_validator('project_type_slugs')
    @classmethod
    def _deduplicate_type_slugs(
        cls,
        v: list[str] | None,
    ) -> list[str] | None:
        if v is not None:
            return list(dict.fromkeys(v))
        return v

    environments: dict[str, dict[str, typing.Any]] | None = pydantic.Field(
        default=None,
        description=(
            'Map of environment slug to edge properties. '
            'Replaces all environment assignments when provided.'
        ),
    )
    links: dict[str, pydantic.AnyUrl] | None = None
    identifiers: dict[str, int | str] | None = None
    delivery_mode: models.DeliveryMode | None = None
    tag_formats: list[models.TagFormat] | None = None


# ProjectRelationships now lives in imbi.common.models so the OpenAPI
# schema emitted from ``make_response_model(Project)`` matches the
# runtime shape that this endpoint actually returns. Re-export under
# the historical name for callers in this module.
ProjectRelationships = models.ProjectRelationships


class ReleaseInfo(pydantic.BaseModel):
    """Current release for a project in an environment.

    The release the provider is serving: the newest deployment attempt
    whose latest status is ``success``.  An in-flight or failed attempt
    made since is reported separately, as ``LatestDeployment``, so a
    failed rollout never reads as the deployed release.

    ``tag`` is the optional human-readable label (e.g. ``1.0.0``);
    ``committish`` is the 7-char short SHA. The UI displays
    ``tag ?? committish`` and uses ``committish`` equality to group
    environments showing the same release.
    """

    deployed_at: datetime.datetime
    performed_by: str | None = None
    tag: str | None = None
    committish: str | None = None


class LatestDeployment(pydantic.BaseModel):
    """Newest deployment attempt in an environment, whatever its state.

    Reported only when it is *not* the attempt serving traffic -- when
    the newest attempt is the current release the two would say the
    same thing, so this is omitted rather than duplicated.  So a
    present value always means "something happened here after the
    release that is serving": a deploy in flight, or one that failed.
    """

    status: deployment_nodes.DeploymentStatus
    #: The attempt's last status change.
    deployed_at: datetime.datetime
    #: When the attempt started; ``None`` when the node does not say.
    started_at: datetime.datetime | None = None
    tag: str | None = None
    committish: str | None = None
    #: The attempt's provider run, when the node records one.
    run_url: str | None = None

    @classmethod
    def from_node(
        cls, deployment: deployment_nodes.ProjectDeployment
    ) -> LatestDeployment:
        """Report one ``Deployment`` node as the latest attempt."""
        release = deployment.release or {}
        return cls(
            status=deployment.event.status,
            deployed_at=deployment.event.timestamp,
            started_at=deployment.started_at,
            tag=release.get('tag') or None,
            committish=release.get('committish') or None,
            run_url=deployment.event.external_run_url,
        )


class ReleaseSummary(pydantic.BaseModel):
    """Minimal release-drift summary for the projects-list view.

    head_sha is the latest commit on main; latest_tag is the current
    release tag, ranked by
    :func:`~imbi.common.versioning.latest_release_tag` so it matches the
    project's Releases tab; commits_since_tag is the number of unreleased
    commits, and drift_detected says whether any of them matters.
    """

    head_sha: str | None = None
    head_short_sha: str | None = None
    head_author: str | None = None
    head_author_login: str | None = None
    head_authored_at: datetime.datetime | None = None
    latest_tag: str | None = None
    latest_tag_sha: str | None = None
    latest_tag_at: datetime.datetime | None = None
    latest_tag_author: str | None = None
    commits_since_tag: int = 0
    #: True unless CI positively answered ``false`` for every commit
    #: since the tag: one ``true``, or one commit with no verdict at
    #: all, means the project needs releasing.  Fail closed -- only
    #: proven clean is clean.  A range of ignorable commits (docs, CI
    #: config) still counts toward ``commits_since_tag`` but is answered
    #: ``false`` and so not toward this.
    drift_detected: bool = False
    #: How many commits in that range carry a verdict at all.  Says how
    #: much of the range's ``drift_detected`` rests on verdicts rather
    #: than on the fail-closed default.
    drift_answered: int = 0
    #: When the oldest unreleased commit that needs action landed:
    #: the same commits ``drift_detected`` counts, so a commit CI
    #: answered ``false`` is skipped.  ``None`` when none needs action.
    oldest_actionable_at: datetime.datetime | None = None


class ProjectListTeamRef(pydantic.BaseModel):
    """Minimal team identity for the projects-list view."""

    name: str
    slug: str


class ProjectListProjectTypeRef(pydantic.BaseModel):
    """Minimal project-type identity for the projects-list view."""

    name: str
    slug: str
    deployable: bool = False
    releasable: bool = False


class ProjectListEnvironmentRef(pydantic.BaseModel):
    """Minimal environment identity for the projects-list view."""

    name: str
    slug: str
    label_color: str | None = None
    sort_order: int = 0
    terminal: bool = False


class DriftPair(pydantic.BaseModel):
    """One promotion step the projects list shows as drifted.

    ``head`` runs code that ``base``, the next environment down its
    pipeline, does not.  ``oldest`` is when the oldest commit that needs
    action in the range landed; ``None`` when the server has no date.
    """

    head: ProjectListEnvironmentRef
    base: ProjectListEnvironmentRef
    oldest: datetime.datetime | None = None


class ProjectListItem(pydantic.BaseModel):
    """Slim project payload returned from ``GET /projects/?slim=true``.

    Stripped to the fields the projects-list page actually reads --
    no ``links``, ``identifiers``, ``relationships``, embedded
    organizations, blueprint dynamic fields, or ``DEPLOYED_IN`` edge
    properties. Cuts the response shape from kilobytes-per-project
    down to a few hundred bytes.

    The page-equivalent fetcher in imbi-ui calls this endpoint with
    ``slim=true`` to keep the cached array compact in memory.
    """

    id: str
    name: str
    slug: str
    description: str | None = None
    archived: bool = False
    score: float | None = None
    team: ProjectListTeamRef
    project_types: list[ProjectListProjectTypeRef] = []
    environments: list[ProjectListEnvironmentRef] = []
    delivery_mode: models.DeliveryMode = 'project-type'
    open_pr_count: int = 0
    closed_pr_count: int = 0
    viewer_open_pr_count: int = 0
    viewer_closed_pr_count: int = 0
    current_releases: dict[str, ReleaseInfo] = pydantic.Field(
        default_factory=dict
    )
    #: Newest deployment attempt per environment slug, present only
    #: where it is not the attempt serving traffic -- an in-flight or
    #: failed rollout the current release has not been replaced by.
    latest_deployments: dict[str, LatestDeployment] = pydantic.Field(
        default_factory=dict
    )
    release_summary: ReleaseSummary | None = None
    #: ``"<base>..<head>"`` -> whether that range needs action: any
    #: commit in it CI called ``true``, or any commit CI never answered.
    #: ``false`` means every commit was positively answered ``false``.
    #: Keyed by the two committishes so the client needs no agreement
    #: about environment naming: it already knows both endpoints of
    #: every pair it draws.  A pair with no entry was never evaluated,
    #: which the client must fail closed on and show.
    drift_ranges: dict[str, bool] = pydantic.Field(default_factory=dict)
    #: The drift verdict that the projects list, the Slack card, and
    #: other clients show.  See :func:`_apply_drift_verdict`.
    drift_pairs: list[DriftPair] = []
    #: The environments whose promotion waits for a release approval,
    #: as on ``GET /release-approvals/pending`` (active periods only).
    held_environments: list[str] = []
    release_drifted: bool = False
    #: Whether a deployment plugin serves the project.  The project page
    #: shows its Deployments tab only then, so the list links to it only
    #: then.
    has_deployment_plugin: bool = False
    #: Whether the caller starred the project.
    starred: bool = False


class ProjectResponse(pydantic.BaseModel):
    """Response body for a project."""

    model_config = pydantic.ConfigDict(extra='allow')

    id: str | None = None
    name: str
    slug: str
    description: str | None = None
    icon: pydantic.HttpUrl | str | None = None
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None
    archived: bool = False
    archived_at: datetime.datetime | None = None
    team: models.Team
    project_types: list[models.ProjectType] = []
    environments: list[EnvironmentRef] = []
    links: dict[str, pydantic.AnyUrl] = {}
    identifiers: dict[str, int | str] = {}
    delivery_mode: models.DeliveryMode = 'project-type'
    # The project's EXISTS_IN connections, one entry per
    # ``(:Project)-[:EXISTS_IN]->(:Integration)`` edge.  Read-only
    # structured surface (identifier + canonical API URL + the dashboard
    # URL from ``links``); maintained through the project-services
    # endpoints, not by editing ``identifiers``.
    services: list[ExistsInResponse] = []
    score: float | None = None
    breakdown: scoring_models.ScoreBreakdown | None = None
    relationships: ProjectRelationships | None = None
    open_pr_count: int = 0
    closed_pr_count: int = 0
    viewer_open_pr_count: int = 0
    viewer_closed_pr_count: int = 0
    current_releases: dict[str, ReleaseInfo] = pydantic.Field(
        default_factory=dict
    )
    #: See ``ProjectListItem.latest_deployments``.  Like
    #: ``current_releases`` above, only the *list* endpoint fills this in:
    #: the detail page reads both from ``/releases/current``, which
    #: carries the release train it needs anyway, so a single-project GET
    #: does not pay for the deployment read.  Clients must treat an empty
    #: mapping here as "not asked", never as "nothing deployed".
    latest_deployments: dict[str, LatestDeployment] = pydantic.Field(
        default_factory=dict
    )

    @pydantic.field_validator(
        'links',
        'identifiers',
        mode='before',
    )
    @classmethod
    def _parse_json_strings(
        cls,
        value: typing.Any,
    ) -> typing.Any:
        """Graph stores dicts as JSON strings."""
        if isinstance(value, str):
            return json.loads(value)
        return value

    @pydantic.model_validator(mode='before')
    @classmethod
    def _build_services(cls, data: typing.Any) -> typing.Any:
        """Build the ``services`` list from the EXISTS_IN edges.

        The read fragment returns a ``service_edges`` list of
        ``{slug, name, identifier, canonical_url}`` from each
        ``(:Project)-[:EXISTS_IN]->(:Integration)`` edge.  Pair each
        with the matching ``Project.links[slug]`` dashboard URL and expose
        the result as the read-only ``services`` field.  ``identifiers``
        is intentionally left as the node property -- edge identifiers are
        *not* merged into it, so the editable identifier map and the
        service relationship never collide.
        """
        if not isinstance(data, dict):
            return data
        values = typing.cast('dict[str, typing.Any]', data)
        raw_edges = values.pop('service_edges', None)
        if not raw_edges or not isinstance(raw_edges, list):
            return values
        edges = typing.cast('list[dict[str, typing.Any]]', raw_edges)
        raw_links: typing.Any = values.get('links') or {}
        if isinstance(raw_links, str):
            raw_links = json.loads(raw_links) or {}
        links = typing.cast('dict[str, typing.Any]', raw_links)
        services: list[dict[str, typing.Any]] = []
        for edge in edges:
            slug = edge.get('slug')
            if not slug or not isinstance(slug, str):
                continue
            identifier = edge.get('identifier')
            dashboard = links.get(slug)
            services.append(
                {
                    'integration_slug': slug,
                    'integration_name': edge.get('name') or slug,
                    'identifier': ''
                    if identifier is None
                    else str(identifier),
                    'canonical_url': edge.get('canonical_url'),
                    'dashboard_url': str(dashboard) if dashboard else None,
                }
            )
        values['services'] = services
        return values


class ProjectMutationResponse(ProjectResponse):
    """Response for any project mutation that triggers a lifecycle dispatch.

    Mirrors :class:`ProjectResponse` and appends one
    :class:`LifecycleInvocation` per assigned lifecycle plugin so the
    UI can surface third-party outcomes (GitHub repo created /
    renamed, archive succeeded, etc.) without a follow-up request.
    Used by create / patch / archive / unarchive.  Empty when no
    lifecycle plugins are assigned.
    """

    lifecycle_results: list[LifecycleInvocation] = []


# Back-compat alias: pre-2.8 the archive / unarchive endpoints
# returned ``ArchiveProjectResponse``.  The shape is now shared with
# create / patch so the canonical name is ``ProjectMutationResponse``;
# this alias keeps OpenAPI clients and existing tests building.
ArchiveProjectResponse = ProjectMutationResponse


class ProjectDeletedResponse(pydantic.BaseModel):
    """Response for a successful project delete.

    The project node is gone by the time the response is built, so
    the body carries only the per-plugin lifecycle results -- empty
    when ``delete_repository=false`` short-circuits the dispatch.
    """

    lifecycle_results: list[LifecycleInvocation] = []


class LifecyclePreviewEntry(pydantic.BaseModel):
    """One row of the ``/lifecycle/preview`` response.

    Lets the UI decide whether to surface a "move repository" affordance
    for the hypothetical ``project_type_slugs`` set: ``would_relocate``
    is true when the plugin would route the link somewhere different
    than where it points today.  ``current_target`` may be ``None`` if
    the project has no project types assigned today (a brand-new
    project being type-tagged for the first time).
    """

    integration_id: str
    plugin_slug: str
    current_target: RelocationTarget | None = None
    next_target: RelocationTarget | None = None
    would_relocate: bool = False


class LifecyclePreviewResponse(pydantic.BaseModel):
    """Per-plugin preview for a hypothetical project-type change.

    Empty ``previews`` when the project has no lifecycle plugins
    assigned, or when none of the assigned plugins implement
    :meth:`LifecycleCapability.resolve_relocation_target` (the default
    base implementation returns ``None``).
    """

    previews: list[LifecyclePreviewEntry] = []


# -- Helpers ------------------------------------------------------------


def _env_entries_template(
    entries: list[dict[str, typing.Any]],
) -> tuple[str, dict[str, typing.Any]]:
    """Build an inline Cypher list of maps for env entries.

    Each entry is a dict with ``slug`` plus arbitrary edge
    properties.  Returns ``(template_fragment, params_dict)``
    where the template uses indexed placeholders and the params
    dict maps those keys to scalar values.

    """
    if not entries:
        return '[]', {}
    maps: list[str] = []
    params: dict[str, typing.Any] = {}
    for i, entry in enumerate(entries):
        pairs: list[str] = []
        for key, value in entry.items():
            param = f'env_{i}_{key}'
            pairs.append(f'{escape_prop(key)}: {{{param}}}')
            params[param] = value
        maps.append('{{' + ', '.join(pairs) + '}}')
    return '[' + ', '.join(maps) + ']', params


def _edge_props_map(
    entries: list[dict[str, typing.Any]],
) -> str:
    """Build a Cypher property map for DEPLOYED_IN edge writes.

    Used for both ``CREATE … []`` (project creation) and
    ``MERGE … SET r =`` (project update).  Returns a string like
    ``{{`url`: entry.`url`}}`` derived from the union of all entries'
    keys (excluding ``slug``).  Returns an empty string when there are
    no edge properties.

    """
    if not entries:
        return ''
    all_keys: dict[str, None] = {}
    for entry in entries:
        for k in entry:
            if k != 'slug':
                all_keys[k] = None
    prop_keys = list(all_keys)
    if not prop_keys:
        return ''
    pairs = [f'{escape_prop(k)}: entry.{escape_prop(k)}' for k in prop_keys]
    return ' {{' + ', '.join(pairs) + '}}'


async def _validate_env_slugs(
    db: graph.Pool,
    org_slug: str,
    env_slugs: list[str],
) -> None:
    """Validate that all environment slugs exist in the org.

    Raises HTTPException 422 if any are missing.
    """
    env_check: typing.LiteralString = """
    MATCH (o:Organization {{slug: {org_slug}}})
    UNWIND {env_slugs} AS env_slug
    OPTIONAL MATCH (e:Environment {{slug: env_slug}})
             -[:BELONGS_TO]->(o)
    RETURN env_slug, e IS NOT NULL AS found
    """
    records = await db.execute(
        env_check,
        {
            'org_slug': org_slug,
            'env_slugs': env_slugs,
        },
        ['env_slug', 'found'],
    )
    missing = [
        graph.parse_agtype(r['env_slug'])
        for r in records
        if not graph.parse_agtype(r['found'])
    ]
    if missing:
        raise fastapi.HTTPException(
            status_code=422,
            detail=(f'Environment slug(s) not found: {sorted(missing)!r}'),
        )


async def _fetch_pr_counts(
    project_ids: list[str],
    viewer: str | None = None,
) -> dict[str, tuple[int, int, int, int]]:
    """Return {project_id: (open, closed, viewer_open, viewer_closed)}.

    Draft PRs are not counted.  Errors are swallowed — PR counts are
    best-effort and should not fail the project list endpoint.
    """
    if not project_ids:
        return {}
    params: dict[str, typing.Any] = {}
    if viewer:
        sql = (
            'SELECT project_id,'
            " countIf(state = 'open') AS open_count,"
            " countIf(state = 'closed') AS closed_count,"
            " countIf(state = 'open' AND author = {viewer:String})"
            ' AS viewer_open_count,'
            " countIf(state = 'closed' AND author = {viewer:String})"
            ' AS viewer_closed_count'
            ' FROM pull_requests FINAL'
            ' WHERE project_id IN (SELECT project_id FROM project_ids)'
            ' AND NOT draft'
            ' GROUP BY project_id'
        )
        params['viewer'] = viewer
    else:
        sql = (
            'SELECT project_id,'
            " countIf(state = 'open') AS open_count,"
            " countIf(state = 'closed') AS closed_count,"
            ' 0 AS viewer_open_count,'
            ' 0 AS viewer_closed_count'
            ' FROM pull_requests FINAL'
            ' WHERE project_id IN (SELECT project_id FROM project_ids)'
            ' AND NOT draft'
            ' GROUP BY project_id'
        )
    try:
        rows = await clickhouse.query(sql, params, project_ids=project_ids)
    except Exception:  # noqa: BLE001
        LOGGER.warning('Failed to fetch PR counts for projects', exc_info=True)
        return {}
    return {
        str(r['project_id']): (
            int(r['open_count']),
            int(r['closed_count']),
            int(r['viewer_open_count']),
            int(r['viewer_closed_count']),
        )
        for r in rows
    }


async def _resolve_display_names(
    db: graph.Graph,
    emails: list[str],
) -> dict[str, str]:
    """Return {email: display_name} for known User nodes.

    Best-effort enrichment: callers fall back to the local-part of
    the email when a name is not returned, so DB errors should never
    surface as a 500.
    """
    if not emails:
        return {}
    query: typing.LiteralString = (
        'MATCH (u:User) WHERE u.email IN {emails}'
        ' RETURN u.email AS email, u.display_name AS display_name'
    )
    try:
        records = await db.execute(
            query, {'emails': emails}, ['email', 'display_name']
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Failed to resolve performer display names', exc_info=True
        )
        return {}
    return {
        str(graph.parse_agtype(r['email'])): str(
            graph.parse_agtype(r['display_name'])
        )
        for r in records
        if r.get('email') and r.get('display_name')
    }


def ops_log_version_candidates(
    tag: str | None, committish: str | None
) -> list[str]:
    """Ordered, distinct version keys to probe in ``operations_log``.

    The audit writer records ``version = matched_tag or committish_short``
    (see ``project_deployments``), so a deploy from a branch/SHA stores the
    short committish while the release still carries a tag. Probe the tag
    first, then the committish, so the backfill join resolves the deployer
    regardless of which the audit row captured.
    """
    candidates: list[str] = []
    for value in (tag, committish):
        if value and value not in candidates:
            candidates.append(value)
    return candidates


async def lookup_ops_log_performed_by(
    targets: list[tuple[str, str, str | None, str | None]],
) -> dict[tuple[str, str], str]:
    """Map ``(project_id, environment_slug)`` → ``performed_by``.

    Each target is ``(project_id, environment_slug, tag, committish)``.
    The audit writer records ``version = tag or committish``, so each
    target's version candidates are probed tag-first, committish-second
    (via :func:`ops_log_version_candidates`) and the first match wins —
    folding the dual-key rule in here so callers don't expand and then
    collapse it themselves.

    Backfills the deployer for releases whose
    ``DeploymentEvent.performed_by`` on the AGE edge is null.
    The in-product deploy/promote handlers intentionally leave that
    field empty because the audit row in ``operations_log`` already
    carries the operator (see
    ``project_deployments._record_deployment_audit``).

    Errors are swallowed — performer attribution is best-effort.
    """
    if not targets:
        return {}
    project_ids = sorted({t[0] for t in targets})
    sql = (
        'SELECT project_id, environment_slug, version,'
        ' argMax(performed_by, occurred_at) AS performed_by'
        ' FROM operations_log FINAL'
        " WHERE entry_type = 'Deployed'"
        ' AND is_deleted = 0'
        ' AND project_id IN (SELECT project_id FROM project_ids)'
        ' GROUP BY project_id, environment_slug, version'
    )
    try:
        rows = await ch_client.Clickhouse.get_instance().query(
            sql, project_ids=project_ids
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Failed to enrich performed_by from operations_log',
            exc_info=True,
        )
        return {}
    by_version: dict[tuple[str, str, str], str] = {}
    for row in rows:
        performed_by = row.get('performed_by')
        if not performed_by:
            continue
        key = (
            str(row.get('project_id') or ''),
            str(row.get('environment_slug') or ''),
            str(row.get('version') or ''),
        )
        by_version[key] = str(performed_by)
    result: dict[tuple[str, str], str] = {}
    for project_id, env_slug, tag, committish in targets:
        for version in ops_log_version_candidates(tag, committish):
            looked_up = by_version.get((project_id, env_slug, version))
            if looked_up:
                result[(project_id, env_slug)] = looked_up
                break
    return result


class CurrentReleaseState(typing.NamedTuple):
    """Per-project current releases and latest attempts, by env slug."""

    current: dict[str, dict[str, ReleaseInfo]]
    latest: dict[str, dict[str, LatestDeployment]]


async def _fetch_current_releases(
    db: graph.Graph,
    project_ids: list[str],
    *,
    strict: bool = False,
) -> CurrentReleaseState:
    """Return the current release and latest attempt per environment.

    Both keyed ``{project_id: {env_slug: ...}}``.  ``Deployment`` nodes
    are read through ``current_and_latest_from_state``: the ids that the
    project-detail ``/releases/current`` reader picked, stored on each
    project after every deployment write (issue #998), so both views
    agree on which attempt is current.  Each environment has two
    attempts: the newest *successful* one is the current release, and
    the newest attempt of any status is returned as the latest when it
    is a different attempt.

    ``performed_by`` is null for in-product deploy/promote actions
    (which capture the operator on the ``operations_log`` audit row
    instead).  For those rows we look up the deployer in
    ``operations_log`` keyed on ``(project_id, environment_slug,
    version)`` -- where ``version`` is ``tag if tag else committish``,
    matching the audit writer.

    Errors are swallowed -- release data is best-effort -- unless
    ``strict`` is set: then a failed read of the deployment state raises.
    """
    if not project_ids:
        return CurrentReleaseState({}, {})
    try:
        states = await deployment_nodes.current_and_latest_from_state(
            db, project_ids
        )
    except Exception:
        if strict:
            raise
        LOGGER.warning(
            'Failed to read deployment state for projects', exc_info=True
        )
        return CurrentReleaseState({}, {})
    current: dict[str, dict[str, ReleaseInfo]] = {}
    latest: dict[str, dict[str, LatestDeployment]] = {}
    for state in states:
        env_slug = str(state.environment.get('slug') or '')
        serving = state.current
        if serving is not None and serving.release is not None:
            current.setdefault(state.project_id, {})[env_slug] = ReleaseInfo(
                tag=serving.release.get('tag') or None,
                committish=serving.release.get('committish') or None,
                performed_by=serving.event.performed_by,
                deployed_at=serving.event.timestamp,
            )
        # The reader hands back the same node as both attempts when the
        # newest one is the one serving traffic, so the two compare
        # equal and there is nothing extra to report.
        if state.latest.release is not None and state.latest != serving:
            latest.setdefault(state.project_id, {})[env_slug] = (
                LatestDeployment.from_node(state.latest)
            )

    # Backfill performed_by from operations_log where the node left it
    # null (in-product deploy/promote path).
    missing = [
        (pid, env_slug, info.tag, info.committish)
        for pid, by_env in current.items()
        for env_slug, info in by_env.items()
        if info.performed_by is None
    ]
    found = await lookup_ops_log_performed_by(missing)
    for (pid, env_slug), performed_by in found.items():
        current[pid][env_slug] = current[pid][env_slug].model_copy(
            update={'performed_by': performed_by}
        )
    return CurrentReleaseState(current, latest)


class ActionableCommit(typing.NamedTuple):
    """One commit :func:`_fetch_actionable_commit_times` returned.

    ``at`` is the commit time the range is evaluated by; ``landed`` is
    when the commit reached the default branch, which is what a range
    that needs action is dated by.
    """

    sha: str
    at: datetime.datetime
    landed: datetime.datetime


async def _fetch_actionable_commit_times(
    windows: dict[str, tuple[datetime.datetime, datetime.datetime]],
) -> dict[str, list[ActionableCommit]] | None:
    """Return {project_id: [commits in the window not proven clean]}.

    Actionable means the verdict is ``true`` or there is no verdict at
    all -- the rule suppresses a commit only when CI positively said
    ``false``.  Expressed as an ANTI JOIN against the answered-``false``
    verdicts so the exclusion cannot depend on unmatched-row default
    semantics.

    Unanswered commits are most commits, so the scan is bounded to one
    ``[min lo, max hi]`` window per project -- the union of that
    project's promotion ranges.  Commits in gaps between ranges come
    back too; the caller's per-pair check discards them.  The lower
    bound is inclusive and the short sha rides along because a distinct
    commit can share the base commit's one-second timestamp: the caller
    excludes exactly the base commit, not everything at its time.

    ``committed_at`` for the same reason as
    :func:`_fetch_release_summaries`: a rebase or cherry-pick leaves the
    author date pointing before the release it landed after.

    ``pushed_at`` rides along as ``landed``: when the commit reached the
    default branch, which is what the caller dates a range by.  Neither
    commit date says that for a merged pull request's own commits --
    they keep the dates they were made with on the branch, and the
    merge that brought them onto the mainline can be hours or days
    later.  The sync only records pushes to the default branch, so the
    merge push is what stamps every commit it carried.

    Errors are swallowed and return ``None`` -- distinct from "no
    actionable commits" -- so the caller can mark every evaluable range
    actionable instead of clean.  Failing closed: an unavailable verdict
    store must not read as proof of cleanliness.
    """
    if not windows:
        return {}
    try:
        rows = await clickhouse.query(
            'SELECT c.project_id AS project_id, c.short_sha AS short_sha,'
            ' COALESCE(c.committed_at, c.authored_at) AS at,'
            ' c.pushed_at AS landed'
            ' FROM commits AS c FINAL'
            ' INNER JOIN project_ids AS w ON w.project_id = c.project_id'
            ' LEFT ANTI JOIN (SELECT project_id, sha'
            ' FROM commit_drift FINAL'
            ' WHERE NOT drift_detected'
            ' AND project_id IN (SELECT project_id FROM project_ids)) AS d'
            ' ON d.project_id = c.project_id AND d.sha = c.sha'
            ' WHERE c.project_id IN (SELECT project_id FROM project_ids)'
            ' AND COALESCE(c.committed_at, c.authored_at) >= w.lo'
            ' AND COALESCE(c.committed_at, c.authored_at) <= w.hi',
            project_ids=[
                (pid, clickhouse.ch_time(lo), clickhouse.ch_time(hi))
                for pid, (lo, hi) in windows.items()
            ],
            columns=(
                'project_id String',
                "lo DateTime64(3, 'UTC')",
                "hi DateTime64(3, 'UTC')",
            ),
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning('Failed to fetch actionable commits', exc_info=True)
        return None
    out: dict[str, list[ActionableCommit]] = {}
    for row in rows:
        pid = str(row.get('project_id') or '')
        sha = str(row.get('short_sha') or '')
        at = clickhouse.as_utc_or_none(row.get('at'))
        landed = clickhouse.as_utc_or_none(row.get('landed'))
        if pid and at is not None:
            out.setdefault(pid, []).append(
                ActionableCommit(sha, at, landed if landed else at)
            )
    return out


async def _fetch_commit_times(
    project_ids: list[str], short_shas: list[str]
) -> dict[tuple[str, str], datetime.datetime]:
    """Return {(project_id, short_sha): when that commit landed}.

    Resolves the endpoints of an environment pair.  Keyed on
    ``short_sha`` because a ``Release.committish`` is the 7-char form.
    """
    if not project_ids or not short_shas:
        return {}
    try:
        rows = await clickhouse.query(
            'SELECT project_id, short_sha,'
            ' COALESCE(committed_at, authored_at) AS at'
            ' FROM commits FINAL'
            ' WHERE project_id IN (SELECT project_id FROM project_ids)'
            ' AND short_sha IN (SELECT id FROM short_shas)',
            project_ids=project_ids,
            tables={'short_shas': short_shas},
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning('Failed to resolve commit times', exc_info=True)
        return {}
    out: dict[tuple[str, str], datetime.datetime] = {}
    for row in rows:
        pid = str(row.get('project_id') or '')
        sha = str(row.get('short_sha') or '')
        at = clickhouse.as_utc_or_none(row.get('at'))
        if pid and sha and at is not None:
            out[(pid, sha)] = at
    return out


def _environment_ranges(
    project_data: dict[str, typing.Any],
) -> list[tuple[str, str]]:
    """The (base, head) committish pairs a project's pipeline implies.

    Promotion steps come from :mod:`imbi.common.environments`: adjacent
    pairs within one pipeline, never across a ``terminal`` boundary.
    The *lower* ``sort_order`` runs the newer code -- testing tracks
    HEAD while staging and production run tags -- so the range runs
    from the later environment's commit up to the earlier one's.

    Only pairs where both sides have a committish and the two differ: a
    pair with nothing to compare has no range, and an identical pair has
    an empty one.
    """
    out: list[tuple[str, str]] = []
    for _, _, head, base in _promotion_releases(project_data):
        head_sha = head.committish or '' if head else ''
        base_sha = base.committish or '' if base else ''
        if head_sha and base_sha and head_sha != base_sha:
            out.append((base_sha, head_sha))
    return out


def _promotion_releases(
    project_data: dict[str, typing.Any],
) -> collections.abc.Iterator[
    tuple[
        dict[str, typing.Any],
        dict[str, typing.Any],
        ReleaseInfo | None,
        ReleaseInfo | None,
    ]
]:
    """Each promotion step as ``(head_env, base_env, head, base)``.

    ``head``/``base`` are the releases the two environments run, or
    ``None`` where nothing is deployed.
    """
    envs = [
        e
        for e in typing.cast(
            list[dict[str, typing.Any]], project_data.get('environments') or []
        )
        if e.get('slug')
    ]
    releases = typing.cast(
        'dict[str, ReleaseInfo]',
        project_data.get('current_releases') or {},
    )
    for head_env, base_env in environment_chains.promotion_pairs(envs):
        yield (
            head_env,
            base_env,
            releases.get(str(head_env['slug'])),
            releases.get(str(base_env['slug'])),
        )


def _range_key(base: str, head: str) -> str:
    """The wire key for one range, as the UI reconstructs it."""
    return f'{base}..{head}'


def held_pairs(
    project_data: dict[str, typing.Any],
    blocked: dict[str, datetime.datetime],
    approved: dict[tuple[str, str, str], datetime.datetime],
) -> list[DriftPair]:
    """The drifted pairs of a project that wait for a release approval.

    A pair waits when a release period blocks its ``base`` environment
    (``blocked``: environment slug to the end of the block), its
    ``head`` environment has a known release, and no approval
    (``approved``, from :func:`periods_core.approved_until`) covers
    that release until the block ends.  Call after
    :func:`_apply_drift_verdict`.
    """
    releases = typing.cast(
        dict[str, ReleaseInfo], project_data.get('current_releases') or {}
    )
    held: list[DriftPair] = []
    for pair in typing.cast(
        list[DriftPair], project_data.get('drift_pairs') or []
    ):
        until_end = blocked.get(pair.base.slug)
        head = releases.get(pair.head.slug)
        if until_end is None or head is None or not head.committish:
            # Not blocked, or nothing to approve: the preceding
            # environment has no known release.
            continue
        until = approved.get(
            (str(project_data['id']), pair.base.slug, head.committish)
        )
        if until and until >= until_end:
            continue
        held.append(pair)
    return held


async def _held_inputs(
    db: graph.Graph, org_slug: str
) -> tuple[
    dict[str, datetime.datetime],
    dict[tuple[str, str, str], datetime.datetime],
]:
    """The ``blocked`` and ``approved`` arguments of :func:`held_pairs`.

    Reads no approvals when no release period is active. A failure
    gives no held environments: they are a display hint only, so they
    must not fail the projects list.
    """
    try:
        org = await periods_core.load(db, org_slug)
        blocked = periods_core.blocked_until(org)
        if not blocked:
            return {}, {}
        return blocked, periods_core.approved_until(
            await periods_core.approvals(db, org.org_id)
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Failed to read the held environments for %s',
            org_slug,
            exc_info=True,
        )
        return {}, {}


def _apply_drift_verdict(
    project_data: dict[str, typing.Any], summary: ReleaseSummary | None
) -> None:
    """Set ``drift_pairs`` and ``release_drifted`` on a listed project.

    The one copy of the drift rule; clients read the result.  A
    promotion pair is drifted when its two sides run different code:
    committish against committish when both have one, else the tag (or
    the committish) of each side.  A pair with both committishes is
    hidden only when the server evaluated its range and CI answered
    ``false`` for every commit in it; a range not evaluated shows.  A
    releasable project drifts when commits past its latest tag need
    action (``ReleaseSummary.drift_detected``).
    """
    delivery = _delivery_of(project_data)
    pairs: list[DriftPair] = []
    if delivery.deployable:
        ranges = typing.cast(
            dict[str, bool], project_data.get('drift_ranges') or {}
        )
        oldest = typing.cast(
            dict[str, datetime.datetime],
            project_data.get('drift_range_oldest') or {},
        )
        for head_env, base_env, head, base in _promotion_releases(
            project_data
        ):
            head_sha = head.committish if head else None
            base_sha = base.committish if base else None
            key = (
                _range_key(base_sha, head_sha) if head_sha and base_sha else ''
            )
            if key:
                drifted = head_sha != base_sha and ranges.get(key) is not False
            else:
                drifted = ((head.tag if head else None) or head_sha) != (
                    (base.tag if base else None) or base_sha
                )
            if drifted:
                pairs.append(
                    DriftPair.model_validate(
                        {
                            'head': head_env,
                            'base': base_env,
                            'oldest': oldest.get(key),
                        }
                    )
                )
    project_data['drift_pairs'] = pairs
    project_data['release_drifted'] = bool(
        delivery.releasable
        and summary is not None
        and summary.head_sha
        and summary.commits_since_tag > 0
        and summary.drift_detected
    )


class EnvironmentDrift(typing.NamedTuple):
    """The per-project results of :func:`_evaluate_environment_drift`.

    Both map project id -> range key -> value.  ``ranges`` is whether
    the range needs action; ``oldest`` is when its oldest commit that
    needs action landed.
    """

    ranges: dict[str, dict[str, bool]]
    oldest: dict[str, dict[str, datetime.datetime]]


async def _evaluate_environment_drift(
    project_data_list: list[dict[str, typing.Any]],
) -> EnvironmentDrift:
    """Apply the rule to every project's promotion steps.

    Two sequential reads: the endpoint commit times first, then the
    actionable commits inside one window per project spanning that
    project's ranges.  Sequential because the second read's window comes
    from the first; the ranges are then evaluated here rather than in
    SQL, since per-pair windowed queries would cost more than the
    comparison saves.

    A range whose endpoints cannot both be dated is left out entirely
    rather than reported clean; the UI reads an absent key as "not
    evaluated" and shows the pair.  Every evaluable pair gets an
    explicit boolean, ``false`` included -- with absent-means-show, a
    sparse dict of positives would mark every clean pair drifted.

    Differing shas whose endpoint times tie or reverse (``hi <= lo``,
    possible at git's one-second timestamp precision) are actionable:
    timestamp order could not establish the range, and an unorderable
    range must not read as clean.  The same precision means a distinct
    commit can share the *base* commit's timestamp, so the lower bound
    is inclusive and only the base commit itself is excluded, by sha.

    The oldest date comes from the same in-range commits, so it needs no
    third read.  Membership goes by commit time, the date by when the
    commit *landed* on the default branch: a merged pull request's
    commits keep their branch-era commit dates, so dating the range by
    those over-reports how long it has waited by however long the pull
    request was open.  A range that needs action only because its
    endpoints are unorderable or the verdict read failed gets no date.
    """
    ranges_by_pid: dict[str, list[tuple[str, str]]] = {}
    for project_data in project_data_list:
        pid = str(project_data.get('id', ''))
        if not pid:
            continue
        found = _environment_ranges(project_data)
        if found:
            ranges_by_pid[pid] = found
    if not ranges_by_pid:
        return EnvironmentDrift({}, {})
    pids = list(ranges_by_pid)
    shas = sorted(
        {
            sha
            for pairs in ranges_by_pid.values()
            for pair in pairs
            for sha in pair
        }
    )
    times = await _fetch_commit_times(pids, shas)
    windows: dict[str, tuple[datetime.datetime, datetime.datetime]] = {}
    for pid, pairs in ranges_by_pid.items():
        bounds = [
            (lo, hi)
            for base, head in pairs
            if (lo := times.get((pid, base))) is not None
            and (hi := times.get((pid, head))) is not None
            and lo < hi
        ]
        if bounds:
            windows[pid] = (
                min(lo for lo, _ in bounds),
                max(hi for _, hi in bounds),
            )
    actionable = await _fetch_actionable_commit_times(windows)
    out: dict[str, dict[str, bool]] = {}
    oldest: dict[str, dict[str, datetime.datetime]] = {}
    for pid, pairs in ranges_by_pid.items():
        marks = actionable.get(pid, []) if actionable is not None else None
        for base, head in pairs:
            lo = times.get((pid, base))
            hi = times.get((pid, head))
            if lo is None or hi is None:
                continue
            key = _range_key(base, head)
            if hi <= lo or marks is None:
                out.setdefault(pid, {})[key] = True
                continue
            in_range = [
                landed
                for sha, at, landed in marks
                if (lo < at <= hi) or (at == lo and sha != base)
            ]
            out.setdefault(pid, {})[key] = bool(in_range)
            if in_range:
                oldest.setdefault(pid, {})[key] = min(in_range)
    return EnvironmentDrift(out, oldest)


def _release_range_cutoffs(
    latest_by_pid: dict[str, dict[str, typing.Any] | None],
    authored_by_project: dict[str, dict[str, datetime.datetime]],
    tagged_pids: list[str],
) -> list[tuple[str, datetime.datetime, int]]:
    """Return ``(project_id, cutoff, mode)`` for the unreleased range.

    The cutoff is the *selected tag commit's* ``authored_at``, the same
    boundary the per-project release-drift endpoint filters on, so both
    views report one ``commits_since_tag``.  Ranking the tag by its
    commit but then measuring from when the tag was cut is what let a
    delayed tag hide the commits in between: 1.0.0 naming a January
    commit but pushed in February counted only commits after February,
    dropping January's unreleased work from the count and from
    ``drift_detected`` (#279).

    ``mode`` picks the column to compare against.  Mode 1 compares
    ``authored_at``, matching release-drift.  Mode 0 is the degraded
    fallback for a tag whose commit never synced: with no authored time
    to measure from it keeps the tag timestamp, compared against
    ``COALESCE(committed_at, authored_at)`` -- against a tag *creation*
    time the committer date is the better proxy for when a commit
    landed, since a cherry-pick or a rebase keeps the original author
    date but resets the committer date (15% of synced commits have the
    two disagreeing).  A tag with neither is dropped rather than
    counting all of history.
    """
    cutoffs: list[tuple[str, datetime.datetime, int]] = []
    for pid in tagged_pids:
        tag = latest_by_pid[pid] or {}
        sha = str(tag.get('sha') or '').lower()
        authored = authored_by_project.get(pid, {}).get(sha)
        if authored is not None:
            cutoffs.append((pid, authored, 1))
            continue
        fallback = clickhouse.as_utc_or_none(
            tag.get('tagged_at') or tag.get('recorded_at')
        )
        if fallback is not None:
            cutoffs.append((pid, fallback, 0))
    return cutoffs


async def _fetch_authored_times(
    shas_by_project: dict[str, list[str]],
) -> dict[str, dict[str, datetime.datetime]]:
    """Return {project_id: {sha: authored_at}} for tagged commits.

    ``authored_at`` -- not ``committed_at`` -- because this feeds the tag
    ranking, and the release-drift and release-history endpoints rank on
    ``authored_at``; ranking on a different column here is exactly how
    the two views came to disagree.  Grouped by project then sha since
    one sha can appear under several projects.

    One query: the project IDs and shas go as the ``project_ids``
    external table, which the form-field limit does not cover.  A bound
    array of every tagged sha in the org exceeded that limit, and
    because the caller degrades a missing authored time to
    highest-version ordering, that one failure silently took *every*
    project's ranking back to the behaviour #274/#280 replaced (#281).
    """
    pairs = sorted(
        {(pid, sha) for pid, shas in shas_by_project.items() for sha in shas}
    )
    if not pairs:
        return {}
    try:
        rows = await clickhouse.query(
            'SELECT project_id, sha, authored_at'
            ' FROM commits FINAL'
            ' WHERE project_id IN (SELECT project_id FROM project_ids)'
            ' AND (project_id, lower(sha)) IN'
            ' (SELECT project_id, sha FROM project_ids)',
            project_ids=pairs,
            columns=('project_id String', 'sha String'),
        )
    except Exception:
        # Not merely a failed query: these projects fall back to
        # highest-version ranking.  Say so, so a silent regression to the
        # pre-#280 behaviour is visible rather than reading like ordinary
        # missing tag data.
        LOGGER.exception(
            'Failed to fetch authored times for %d tagged projects; '
            'their release tags fall back to highest-version ranking',
            len(shas_by_project),
        )
        return {}
    authored_by_project: dict[str, dict[str, datetime.datetime]] = {}
    for row in rows:
        at = clickhouse.as_utc_or_none(row.get('authored_at'))
        if not (row.get('project_id') and row.get('sha') and at):
            continue
        by_sha = authored_by_project.setdefault(str(row['project_id']), {})
        by_sha[str(row['sha']).lower()] = at
    return authored_by_project


def _delivery_of(project_data: dict[str, typing.Any]) -> models.Delivery:
    """Resolve a listed project's delivery flags from its graph record."""
    project_types = typing.cast(
        list[dict[str, typing.Any]], project_data.get('project_types') or []
    )
    return models.resolve_delivery(
        project_data.get('delivery_mode'),
        deployable=any(pt.get('deployable') for pt in project_types),
        releasable=any(pt.get('releasable') for pt in project_types),
    )


async def _fetch_release_summaries(
    project_ids: list[str],
) -> dict[str, ReleaseSummary]:
    """Return {project_id: ReleaseSummary} for releasable projects.

    ClickHouse queries: one for tags, one for each project's latest
    commit, and one for the authored time of the commits those tags
    point at.  That third query is what lets this rank tags with the shared
    :func:`~imbi.common.versioning.latest_release_tag`, the same way the
    per-project release-drift and release-history endpoints do -- so the
    projects list and a project's Releases tab name the same current
    release (#279).  It also bounds the unreleased-commit range, which
    starts at the selected tag commit's authored time rather than at
    whenever the tag itself was pushed, so ``commits_since_tag`` and
    ``drift_detected`` agree with the Releases tab too.  Errors are
    swallowed — release data is best-effort.
    """
    if not project_ids:
        return {}
    try:
        tag_rows, head_rows = await asyncio.gather(
            clickhouse.query(
                'SELECT project_id, name, sha, tagged_at, recorded_at,'
                ' tagger_name'
                ' FROM tags FINAL'
                ' WHERE project_id IN (SELECT project_id FROM project_ids)',
                project_ids=project_ids,
            ),
            clickhouse.query(
                'SELECT project_id, sha, short_sha,'
                ' author_name, author_user, authored_at'
                ' FROM commits FINAL'
                ' WHERE project_id IN (SELECT project_id FROM project_ids)'
                ' ORDER BY pushed_at DESC, authored_at DESC'
                ' LIMIT 1 BY project_id',
                project_ids=project_ids,
            ),
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Failed to fetch release summaries for projects',
            exc_info=True,
        )
        return {}

    tags_by_project: dict[str, list[dict[str, typing.Any]]] = {}
    for row in tag_rows:
        pid = str(row.get('project_id', ''))
        if pid:
            tags_by_project.setdefault(pid, []).append(row)

    head_by_project: dict[str, dict[str, typing.Any]] = {
        str(row['project_id']): row
        for row in head_rows
        if row.get('project_id') and row.get('sha')
    }

    shas_by_project: dict[str, list[str]] = {}
    for row in tag_rows:
        pid = str(row.get('project_id') or '')
        sha = str(row.get('sha') or '').lower()
        if pid and sha:
            shas_by_project.setdefault(pid, []).append(sha)
    authored_by_project = await _fetch_authored_times(shas_by_project)

    # Resolve each project's latest release tag and its timestamp so we
    # can query commit counts after that point.
    all_pids = set(tags_by_project.keys()) | set(head_by_project.keys())
    latest_by_pid: dict[str, dict[str, typing.Any] | None] = {
        pid: versioning.latest_release_tag(
            tags_by_project.get(pid, []),
            authored_by_project.get(pid, {}),
        )
        for pid in all_pids
    }

    # Batch-fetch commit counts since each project's latest tag, so a
    # single ClickHouse query covers every project's unreleased range.
    tagged_pids = [
        pid for pid, tag in latest_by_pid.items() if tag is not None
    ]
    counts_since_tag: dict[str, int] = {}
    drift_by_pid: dict[str, tuple[bool, int]] = {}
    oldest_by_pid: dict[str, datetime.datetime] = {}
    if tagged_pids:
        try:
            pid_cutoff = _release_range_cutoffs(
                latest_by_pid, authored_by_project, tagged_pids
            )
            if pid_cutoff:
                # Each project's cutoff and mode go as columns of the
                # ``project_ids`` external table, joined on project_id.
                # The verdict join rides along on the same scan.  A
                # LEFT JOIN cannot distinguish "no verdict row" from a
                # real ``false`` -- Bool defaults to 0 -- so the
                # subquery carries an explicit ``answered`` marker.
                # ``oldest_actionable_at`` is ``pushed_at``, not a
                # commit date: a merged pull request's commits keep
                # their branch-era dates, and the push that merged
                # them is when they started waiting for a release.
                count_rows = await clickhouse.query(
                    'SELECT c.project_id AS project_id,'
                    ' count() AS c,'
                    ' countIf(d.answered = 1 AND d.drift_detected)'
                    ' AS drifted,'
                    ' countIf(d.answered = 1) AS answered,'
                    ' countIf(d.answered = 0 OR d.drift_detected)'
                    ' AS actionable,'
                    ' minIf(c.pushed_at,'
                    ' d.answered = 0 OR d.drift_detected)'
                    ' AS oldest_actionable_at'
                    ' FROM commits AS c FINAL'
                    ' INNER JOIN project_ids AS r'
                    ' ON r.project_id = c.project_id'
                    ' LEFT JOIN (SELECT project_id, sha, drift_detected,'
                    ' toUInt8(1) AS answered FROM commit_drift FINAL'
                    ' WHERE project_id IN'
                    ' (SELECT project_id FROM project_ids)) AS d'
                    ' ON d.project_id = c.project_id AND d.sha = c.sha'
                    ' WHERE c.project_id IN'
                    ' (SELECT project_id FROM project_ids)'
                    ' AND if(r.mode = 1, c.authored_at,'
                    ' COALESCE(c.committed_at, c.authored_at)) > r.cut'
                    ' GROUP BY c.project_id',
                    project_ids=[
                        (
                            pid,
                            cut.astimezone(datetime.UTC).strftime(
                                '%Y-%m-%d %H:%M:%S.%f'
                            )[:-3],
                            str(mode),
                        )
                        for pid, cut, mode in pid_cutoff
                    ],
                    columns=(
                        'project_id String',
                        "cut DateTime64(3, 'UTC')",
                        'mode UInt8',
                    ),
                )
                # Projects whose range is empty drop out of the result
                # rather than returning a zero row; both callers below
                # default to "nothing there".
                counts_since_tag = {
                    str(row['project_id']): int(row['c'])
                    for row in count_rows
                    if row.get('project_id') is not None
                }
                # Fail closed: a commit needs action unless CI
                # positively answered ``false`` for it, so the range is
                # clean only when every commit is answered and none
                # drifted.
                drift_by_pid = {
                    str(row['project_id']): (
                        int(row['drifted']) > 0
                        or int(row['answered']) < int(row['c']),
                        int(row['answered']),
                    )
                    for row in count_rows
                    if row.get('project_id') is not None
                }
                # ``minIf`` over no matching rows gives the type's zero
                # (the epoch), not NULL, so read it only when a commit
                # needs action.
                oldest_by_pid = {
                    str(row['project_id']): at
                    for row in count_rows
                    if row.get('project_id') is not None
                    and int(row.get('actionable') or 0) > 0
                    and (
                        at := clickhouse.as_utc_or_none(
                            row.get('oldest_actionable_at')
                        )
                    )
                    is not None
                }
        except Exception:  # noqa: BLE001
            # Without counts a summary shows 0 unreleased commits and
            # hides "Cut a release", so drop the summaries instead.
            LOGGER.warning(
                'Failed to fetch commit counts since tag',
                exc_info=True,
            )
            return {}

    release_result: dict[str, ReleaseSummary] = {}
    for pid in all_pids:
        latest = latest_by_pid.get(pid)
        head_row = head_by_project.get(pid)
        head_sha = str(head_row['sha']) if head_row else None
        short_sha = (
            str(head_row.get('short_sha') or head_sha or '')[:7] or None
            if head_row
            else None
        )
        raw_author = (
            head_row.get('author_name') or head_row.get('author_user')
            if head_row
            else None
        )
        head_author = str(raw_author) if raw_author else None
        raw_login = head_row.get('author_user') if head_row else None
        head_author_login = str(raw_login) if raw_login else None
        head_authored_at = clickhouse.as_utc_or_none(
            head_row.get('authored_at') if head_row else None
        )
        latest_tag = str(latest['name']) if latest else None
        latest_tag_sha = str(latest['sha']) if latest else None
        latest_tag_at = clickhouse.as_utc_or_none(
            (latest.get('tagged_at') or latest.get('recorded_at'))
            if latest
            else None
        )
        tagger = latest.get('tagger_name') if latest else None
        latest_tag_author = str(tagger) if tagger else None
        release_result[pid] = ReleaseSummary(
            head_sha=head_sha,
            head_short_sha=short_sha,
            head_author=head_author,
            head_author_login=head_author_login,
            head_authored_at=head_authored_at,
            latest_tag=latest_tag,
            latest_tag_sha=latest_tag_sha,
            latest_tag_at=latest_tag_at,
            latest_tag_author=latest_tag_author,
            commits_since_tag=counts_since_tag.get(pid, 0),
            drift_detected=drift_by_pid.get(pid, (False, 0))[0],
            drift_answered=drift_by_pid.get(pid, (False, 0))[1],
            oldest_actionable_at=oldest_by_pid.get(pid),
        )
    return release_result


_EVENT_SKIP_FIELDS: frozenset[str] = frozenset(
    {
        'id',
        'created_at',
        'updated_at',
        'score',
        'breakdown',
        'relationships',
    }
)


async def _emit_change_events(
    project_id: str,
    principal: str,
    before: dict[str, typing.Any],
    after: dict[str, typing.Any],
    *,
    organization_id: str,
) -> None:
    """Publish one ``events`` row per changed field to the Iggy stream.

    Errors are logged but do not bubble up — the graph write already
    succeeded and we do not want a streaming hiccup to fail the request.
    """
    now = datetime.datetime.now(datetime.UTC)
    rows: list[dict[str, typing.Any]] = []
    for key in set(before) | set(after):
        if key in _EVENT_SKIP_FIELDS:
            continue
        old_val = before.get(key)
        new_val = after.get(key)
        if old_val == new_val:
            continue
        rows.append(
            {
                'id': nanoid.generate(),
                'project_id': project_id,
                'recorded_at': now,
                'type': 'project-change',
                'integration': 'internal',
                'attributed_to': principal,
                'metadata': {},
                'payload': {'field': key, 'old': old_val, 'new': new_val},
                'organization_id': organization_id,
            }
        )
    if not rows:
        return
    try:
        await iggy.publish_rows('events', 'projects', rows)
    except Exception:
        LOGGER.exception(
            'Failed to emit change events for project %s', project_id
        )


_RESERVED_FIELDS = frozenset(
    {
        'id',
        'team',
        'project_types',
        'environments',
        'created_at',
        'updated_at',
        'archived',
        'archived_at',
        # Written only by ``sync_deployment_state`` (issue #998).
        'deployment_state',
    }
)

#: Project node properties that AGE stores as JSON strings.
_PROJECT_JSON_FIELDS: JSONFields = {'links': {}, 'identifiers': {}}


_PROTECTED_ENV_KEYS = frozenset(
    {
        'id',
        'name',
        'slug',
        'sort_order',
        'organization',
        'created_at',
        'updated_at',
        'label_color',
        'description',
        'icon',
        'can_deploy',
        'can_promote',
        'terminal',
    }
)


def _flatten_edge_props(
    project: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    """Merge ``_edge`` sub-dicts into each environment entry.

    The Cypher return fragment stores relationship properties
    under a nested ``_edge`` key.  This flattens them into the
    top-level environment dict so they appear as peer fields.
    Protected environment keys are excluded to prevent
    accidental overwrites.

    Also strips empty dicts that AGE can inject via null map
    projections (collect(node{...}) when OPTIONAL MATCH found nothing).
    """
    raw_pts: list[typing.Any] = project.get('project_types') or []
    project['project_types'] = [
        pt for pt in raw_pts if isinstance(pt, dict) and pt
    ]
    raw_envs: list[typing.Any] = project.get('environments') or []
    envs: list[dict[str, typing.Any]] = [
        e for e in raw_envs if isinstance(e, dict) and e
    ]
    project['environments'] = envs
    for env in envs:
        raw_edge = env.pop('_edge', None)
        if raw_edge:
            edge: dict[str, typing.Any] = (
                json.loads(raw_edge) if isinstance(raw_edge, str) else raw_edge
            )
            env.update(
                {k: v for k, v in edge.items() if k not in _PROTECTED_ENV_KEYS}
            )
    return project


# Project lookup scoped to its organization, shared by the update
# statements and their read-back.
_UPDATE_MATCH_FRAGMENT: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    WITH DISTINCT p, o
    """


# -- Return fragment used by all read queries ---------------------------

_RETURN_FRAGMENT: typing.LiteralString = """
    MATCH (p)-[:OWNED_BY]->(t:Team)-[:BELONGS_TO]->(o)
    WITH p, o, t
    OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)
          -[:BELONGS_TO]->(o)
    WITH p, o, t, collect(CASE WHEN pt IS NOT NULL
                          THEN pt{{.*, organization: o{{.*}}}}
                          END) AS pts
    OPTIONAL MATCH (p)-[d:DEPLOYED_IN]->(env:Environment)
          -[:BELONGS_TO]->(o)
    WITH p, o, t, pts,
         collect(CASE WHEN env IS NOT NULL
                 THEN env{{.*,
                          sort_order: coalesce(env.sort_order, 0),
                          _edge: properties(d),
                          organization: o{{.*}}}}
                 END) AS envs
    OPTIONAL MATCH (p)-[:DEPENDS_ON]->(out:Project)
    WITH p, o, t, pts, envs, count(out) AS outbound_count
    OPTIONAL MATCH (p)<-[:DEPENDS_ON]-(in_:Project)
    WITH p, o, t, pts, envs, outbound_count,
         count(in_) AS inbound_count
    OPTIONAL MATCH (p)-[ei:EXISTS_IN]->(integration:Integration)
    WITH p, o, t, pts, envs, outbound_count, inbound_count,
         collect(CASE WHEN integration IS NOT NULL
                 THEN {{slug: integration.slug,
                        name: integration.name,
                        identifier: ei.identifier,
                        canonical_url: ei.canonical_url}}
                 END) AS service_edges
    RETURN p{{.*,
        team: t{{.*, organization: o{{.*}}}},
        project_types: pts,
        environments: envs,
        service_edges: service_edges
    }} AS project,
    outbound_count,
    inbound_count
"""


# Slim variant: drops blueprint dynamic fields, embedded organizations,
# DEPLOYED_IN edge props, DEPENDS_ON counts, and every Project node
# field the projects-list page doesn't read (links, identifiers,
# icon, created_at, archived_at, ...). Cuts the per-project payload
# by an order of magnitude.
_SLIM_RETURN_FRAGMENT: typing.LiteralString = """
    MATCH (p)-[:OWNED_BY]->(t:Team)-[:BELONGS_TO]->(o)
    WITH p, t
    OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)
    WITH p, t,
         collect(CASE WHEN pt IS NOT NULL
                      THEN pt{{.slug, .name,
                               deployable: coalesce(pt.deployable, false),
                               releasable: coalesce(pt.releasable, false)}}
                      END) AS pts
    OPTIONAL MATCH (p)-[:DEPLOYED_IN]->(env:Environment)
    WITH p, t, pts,
         collect(CASE WHEN env IS NOT NULL
                      THEN env{{.slug, .name, .label_color,
                                sort_order: coalesce(env.sort_order, 0),
                                terminal: coalesce(env.terminal, false)}}
                      END) AS envs
    RETURN p{{.id, .name, .slug, .description, .score,
              archived: coalesce(p.archived, false),
              delivery_mode: coalesce(p.delivery_mode, 'project-type'),
              team: t{{.name, .slug}},
              project_types: pts,
              environments: envs}} AS project
"""


async def _deployment_plugin_projects(
    db: graph.Graph, org_slug: str, project_ids: list[str]
) -> set[str]:
    """Return the ids in ``project_ids`` with a deployment plugin.

    Errors give an empty set, so the list shows no deployment links.
    """
    try:
        return await plugin_assignments.bound_project_ids(
            db, org_slug, project_ids, 'deployment'
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning('Failed to read deployment plugins', exc_info=True)
        return set()


# -- Endpoints ----------------------------------------------------------


@projects_router.post('/', status_code=201)
async def create_project(
    org_slug: str,
    data: ProjectCreate,
    request: fastapi.Request,
    background: fastapi.BackgroundTasks,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:create'),
        ),
    ],
) -> ProjectMutationResponse:
    """Create a new project in an organization."""
    dynamic_model = await blueprints.get_model(
        db,
        models.Project,
        context={
            'project_type': data.project_type_slugs,
            'environment': list(data.environments),
        },
    )

    project_id = nanoid.generate()

    try:
        project = dynamic_model(
            id=project_id,
            team=models.Team(
                name='',
                slug=data.team_slug,
                organization=models.Organization(
                    name='',
                    slug=org_slug,
                ),
            ),
            project_types=[],
            environments=[],
            name=data.name,
            slug=data.slug,
            description=data.description,
            icon=data.icon,
            links=data.links,
            delivery_mode=data.delivery_mode,
            **{
                k: v
                for k, v in typing.cast(
                    dict[str, typing.Any],
                    {
                        'identifiers': data.identifiers,
                        **(data.model_extra or {}),
                    },
                ).items()
                if k not in _RESERVED_FIELDS
            },
        )
    except pydantic.ValidationError as e:
        LOGGER.warning(
            'Validation error creating project: %s',
            e,
        )
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    await link_policy.validate_links(db, org_slug, data.links)

    now = datetime.datetime.now(datetime.UTC)
    project.created_at = now
    project.updated_at = now
    props = project.model_dump(
        mode='json',
        exclude={
            'team',
            'project_types',
            'environments',
        },
    )
    props = serialize_json_fields(props, _PROJECT_JSON_FIELDS)

    # Pre-validate that all project type slugs exist before creating
    # anything, to avoid orphaned Project nodes when slugs are invalid.
    validate_query: typing.LiteralString = """
    MATCH (o:Organization {{slug: {org_slug}}})
    UNWIND {pt_slugs} AS pt_slug
    OPTIONAL MATCH (pt:ProjectType {{slug: pt_slug}})
             -[:BELONGS_TO]->(o)
    RETURN pt_slug, pt IS NOT NULL AS found
    """
    validation = await db.execute(
        validate_query,
        {
            'org_slug': org_slug,
            'pt_slugs': data.project_type_slugs,
        },
        ['pt_slug', 'found'],
    )
    missing = [
        graph.parse_agtype(r['pt_slug'])
        for r in validation
        if not graph.parse_agtype(r['found'])
    ]
    if missing:
        raise fastapi.HTTPException(
            status_code=422,
            detail=(f'Project type slug(s) not found: {sorted(missing)!r}'),
        )

    # Pre-validate that all environment slugs exist
    if data.environments:
        await _validate_env_slugs(
            db,
            org_slug,
            list(data.environments.keys()),
        )

    create_tpl = props_template(props)
    env_entries = [{'slug': s, **ep} for s, ep in data.environments.items()]
    env_tpl, env_params = _env_entries_template(env_entries)
    edge_props_tpl = _edge_props_map(env_entries)

    query: str = (
        '\nMATCH (o:Organization {{slug: {org_slug}}})'
        '\nMATCH (t:Team {{slug: {team_slug}}})'
        '\n      -[:BELONGS_TO]->(o)'
        '\nCREATE (p:Project ' + create_tpl + ')'
        '\nCREATE (p)-[:OWNED_BY]->(t)'
        '\nWITH p, t, o'
        '\nUNWIND {pt_slugs} AS pt_slug'
        '\nMATCH (pt:ProjectType {{slug: pt_slug}})'
        '\n      -[:BELONGS_TO]->(o)'
        '\nCREATE (p)-[:TYPE]->(pt)'
        '\nWITH DISTINCT p, t, o'
    )
    if data.environments:
        query += (
            '\nUNWIND ' + env_tpl + ' AS entry'
            '\nMATCH (e:Environment {{slug: entry.slug}})'
            '\n      -[:BELONGS_TO]->(o)'
            '\nCREATE (p)-[:DEPLOYED_IN' + edge_props_tpl + ']->(e)'
            '\nWITH DISTINCT p, t, o'
        )
    query += _RETURN_FRAGMENT
    with conflict_on_unique_violation(
        f'Project with id {project_id!r} already exists',
    ):
        records = await db.execute(
            query,
            {
                'org_slug': org_slug,
                'team_slug': data.team_slug,
                'pt_slugs': data.project_type_slugs,
                **props,
                **env_params,
            },
            ['project', 'outbound_count', 'inbound_count'],
        )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Organization {org_slug!r}, team'
                f' {data.team_slug!r}, or project type(s)'
                f' {data.project_type_slugs!r} not found'
            ),
        )

    project_data = graph.parse_agtype(records[0]['project'])
    _flatten_edge_props(project_data)
    _attach_project_relationships(
        project_data,
        org_slug,
        request,
        graph.parse_agtype(records[0]['outbound_count']),
        graph.parse_agtype(records[0]['inbound_count']),
    )
    await score_queue.enqueue_recompute(
        valkey_client, project_id, 'attribute_change'
    )
    # Fire the lifecycle ``created`` event so plugins (e.g. the
    # GitHub lifecycle plugin) can provision the backing repo and
    # write the resulting canonical link back via ``LinkWriteback``.
    # The project node already committed; never let a dispatch hiccup
    # turn a successful create into a 500.
    lifecycle_results: list[LifecycleInvocation] = []
    try:
        lifecycle_results = await dispatch_lifecycle(
            db,
            project_id,
            org_slug,
            'created',
            auth,
            project_name=project.name,
            project_description=project.description,
        )
    except Exception:
        LOGGER.exception(
            'Lifecycle dispatch failed after creating project %s',
            project_id,
        )
    background.add_task(
        _search_index.index,
        db,
        models.Project,
        project_id,
    )
    return ProjectMutationResponse(
        **ProjectResponse.model_validate(project_data).model_dump(),
        lifecycle_results=lifecycle_results,
    )


def _attach_project_relationships(
    project: dict[str, typing.Any],
    org_slug: str,
    request: fastapi.Request,
    outbound_count: int = 0,
    inbound_count: int = 0,
) -> None:
    """Attach relationships sub-object to a project dict."""
    project_id = project.get('id') or ''
    team = project.get('team', {})
    team_slug = team.get('slug', '') if team else ''
    project_url = request.app.url_path_for(
        'get_project', org_slug=org_slug, project_id=project_id
    )
    team_url = (
        request.app.url_path_for('get_team', org_slug=org_slug, slug=team_slug)
        if team_slug
        else ''
    )
    rels: dict[str, typing.Any] = dict(
        build_relationships(
            '',
            {
                'team': RelationshipSpec(team_url, 1 if team_slug else 0),
                'environments': RelationshipSpec(
                    f'{project_url}/environments',
                    len(project.get('environments') or []),
                ),
            },
        )
    )
    rels['href'] = request.app.url_path_for(
        'get_project_relationships',
        org_slug=org_slug,
        project_id=project_id,
    )
    rels['outbound_count'] = outbound_count
    rels['inbound_count'] = inbound_count
    project['relationships'] = rels


async def _resolve_release_display_names(
    db: graph.Graph,
    releases: dict[str, dict[str, ReleaseInfo]],
) -> None:
    """Replace ``performed_by`` emails with the user's display name.

    Operates in-place on the releases map. Emails with no matching
    user fall back to the local-part; anything else is left alone.
    """
    emails = list(
        {
            info.performed_by
            for env_map in releases.values()
            for info in env_map.values()
            if info.performed_by
        }
    )
    display_names = await _resolve_display_names(db, emails)
    for env_map in releases.values():
        for slug, info in env_map.items():
            if not info.performed_by:
                continue
            if info.performed_by in display_names:
                name: str = display_names[info.performed_by]
            elif '@' in info.performed_by:
                name = info.performed_by.split('@')[0]
            else:
                continue
            env_map[slug] = info.model_copy(update={'performed_by': name})


def _list_where_clause(
    include_archived: bool, by_team: bool, by_ids: bool = False
) -> typing.LiteralString:
    """The ``WHERE`` of the projects-list match: archived, team, ids."""
    conditions: list[typing.LiteralString] = []
    if not include_archived:
        conditions.append('coalesce(p.archived, false) = false')
    if by_team:
        conditions.append('owner.slug IN {teams}')
    if by_ids:
        conditions.append('p.id IN {project_ids}')
    return 'WHERE ' + ' AND '.join(conditions) if conditions else ''


#: Core project fields that ``filter`` accepts beside blueprint
#: attributes, so an agent can look a project up by slug or name.
_CORE_FILTERS = {
    name: blueprint_attributes.FilterableAttribute(field=name, type='string')
    for name in ('slug', 'name')
}


async def _type_and_attribute_filter(
    db: graph.Graph, project_type: str | None, filters: list[str] | None
) -> tuple[str, dict[str, typing.Any]]:
    """The project-type ``MATCH`` and the blueprint attribute ``WHERE``
    that follow ``WITH DISTINCT p, o``, with their bound params."""
    query = (
        'MATCH (p)-[:TYPE]->(filter_pt:ProjectType {{slug: {project_type}}})'
        if project_type
        else ''
    )
    if not filters:
        return query, {}
    whitelist = blueprint_attributes.resolve(
        await blueprint_attributes.project_blueprints(db), project_type
    )
    for field, attribute in _CORE_FILTERS.items():
        whitelist.setdefault(field, attribute)
    fragment, params = _build_attribute_filter(filters, whitelist)
    return query + ('\n    ' + fragment + '\n' if fragment else ''), params


def _build_attribute_filter(
    filters: list[str],
    whitelist: dict[str, blueprint_attributes.FilterableAttribute],
) -> tuple[str, dict[str, typing.Any]]:
    """Translate ``field:op[:value]`` predicates into a Cypher WHERE.

    Returns ``(fragment, params)`` where ``fragment`` is empty or a
    ``WHERE`` clause (predicates joined by AND) referencing the ``p``
    project node, and ``params`` holds the bound values. ``ne`` and
    ``not_in`` use plain inequality, so projects without the attribute
    set are excluded. See :func:`blueprint_attributes.parse_filters`
    for the checks and the 400 errors.
    """
    clauses: list[str] = []
    params: dict[str, typing.Any] = {}
    parsed = blueprint_attributes.parse_filters(filters, whitelist)
    for index, (field, op, values) in enumerate(parsed):
        if op in ('exists', 'not_exists'):
            null_op = 'IS NOT NULL' if op == 'exists' else 'IS NULL'
            clauses.append(f'p.{field} {null_op}')
            continue
        comparator = '=' if op in ('eq', 'in') else '<>'
        joiner = ' OR ' if op in ('eq', 'in') else ' AND '
        terms: list[str] = []
        for value_index, item in enumerate(values):
            key = f'f{index}_{value_index}'
            params[key] = item
            terms.append(f'p.{field} {comparator} {{{key}}}')
        clauses.append(
            terms[0] if len(terms) == 1 else '(' + joiner.join(terms) + ')'
        )
    if not clauses:
        return '', params
    return 'WHERE ' + ' AND '.join(clauses), params


@projects_router.get('/', name='list_projects')
async def list_projects(
    org_slug: str,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
    project_type: str | None = None,
    include_archived: bool = False,
    slim: bool = False,
    integration_slug: typing.Annotated[
        str | None,
        fastapi.Query(
            description=(
                'Restrict results to projects that have an EXISTS_IN '
                'relationship to the integration with this slug '
                'in the organization. Combine with ``identifier`` to '
                'match a specific external identifier on that integration.'
            ),
        ),
    ] = None,
    identifier: typing.Annotated[
        str | None,
        fastapi.Query(
            description=(
                'Restrict results to projects whose EXISTS_IN edge to '
                '``integration_slug`` carries this external '
                'identifier (exact match). Requires '
                '``integration_slug``.'
            ),
        ),
    ] = None,
    project_id: typing.Annotated[
        str | None,
        fastapi.Query(
            description=(
                'Restrict results to the project with this id, so a '
                'project page reads the same list-only fields (e.g. '
                '``drift_ranges``) as the projects list.'
            ),
        ),
    ] = None,
    team: typing.Annotated[
        list[str] | None,
        fastapi.Query(
            description=(
                'Restrict results to projects owned by the team with this '
                'slug (repeatable; a project of any of the teams matches).'
            ),
        ),
    ] = None,
    # ponytail: interim for issue #998. When DEPLOYED_IN holds the
    # reader result (docs plan, phase 3), current releases are cheap;
    # then deprecate releases=false.
    include_releases: typing.Annotated[
        bool,
        fastapi.Query(
            alias='releases',
            description=(
                'Read the current release and latest deployment of each '
                'environment. ``false`` skips that read: '
                '``current_releases`` and ``latest_deployments`` are then '
                'empty. With ``slim=true``, ``drift_ranges`` and '
                '``drift_pairs`` are also empty, and ``release_summary`` '
                'and ``release_drifted`` are still set.'
            ),
        ),
    ] = True,
    filters: typing.Annotated[
        list[str] | None,
        fastapi.Query(
            alias='filter',
            description=(
                'Filter projects by ``slug``, ``name``, or blueprint '
                'attribute, as '
                '``field:op[:value]`` (repeatable; combined with AND). '
                'Operators: eq, ne, in, not_in (comma-separated values), '
                'exists, not_exists. ne/not_in exclude projects where the '
                'attribute is unset. Valid fields and enum values per '
                'project type come from the project-type listing with '
                '``include_schema=true``. Example: '
                'framework:ne:http-service-lib'
            ),
        ),
    ] = None,
) -> list[ProjectListItem] | list[ProjectResponse]:
    """List projects in the organization. Pass ``slim=true`` unless you
    need full records: the full listing of a large organization runs to
    megabytes.

    By default archived projects are excluded.  Pass
    ``include_archived=true`` to include them.

    ``filter`` predicates match against blueprint-defined attributes
    stored on the project (e.g. ``framework``, ``programming_language``)
    using the field/operator grammar described on the parameter.

    ``integration_slug`` restricts the listing to projects that
    have an ``EXISTS_IN`` relationship to that integration within the
    organization; adding ``identifier`` further restricts to the
    project(s) whose edge carries that external identifier. ``identifier``
    is only meaningful alongside ``integration_slug`` and is
    rejected on its own. An unknown integration slug simply matches nothing.

    ``team`` (repeatable) restricts the listing to projects of those
    teams. ``releases=false`` skips the current releases and the
    environment drift, for a caller that reads only the release
    summary.

    ``slim=true`` returns a stripped payload tailored to the
    projects-list UI: only the fields the list view reads (id, name,
    score, team slug+name, project_type slug+name+deployable,
    environment slug+name+label_color+sort_order, PR counts,
    current releases). Strips the embedded organization,
    blueprint dynamic fields, ``links``, ``identifiers``,
    DEPLOYED_IN edge properties, and the hypermedia
    ``relationships`` block. Cuts the response from megabytes to
    kilobytes for large orgs.
    """
    if identifier is not None and integration_slug is None:
        raise fastapi.HTTPException(
            status_code=422,
            detail=(
                'identifier requires integration_slug; an '
                'external identifier is only meaningful for a specific '
                'integration'
            ),
        )
    # Restrict to projects linked to an integration (and,
    # optionally, a specific external identifier on that edge). Closed
    # with ``WITH DISTINCT p, o`` so the optional ``identifier`` WHERE
    # never lands adjacent to the attribute filter's WHERE below.
    service_filter: typing.LiteralString = ''
    if integration_slug is not None:
        identifier_clause: typing.LiteralString = (
            'WHERE ei.identifier = {identifier}\n'
            if identifier is not None
            else ''
        )
        service_filter = (
            'MATCH (p)-[ei:EXISTS_IN]->'
            '(integration:Integration {{slug: {integration_slug}}})'
            '-[:BELONGS_TO]->(o)\n'
            + identifier_clause
            + 'WITH DISTINCT p, o\n'
        )
    where_clause = _list_where_clause(include_archived, bool(team))
    return_fragment: typing.LiteralString = (
        _SLIM_RETURN_FRAGMENT if slim else _RETURN_FRAGMENT
    )
    type_attr_filter, attr_params = await _type_and_attribute_filter(
        db, project_type, filters
    )
    project_pattern: typing.LiteralString = (
        '(p:Project {{id: {project_id}}})' if project_id else '(p:Project)'
    )
    query: str = (
        """
    MATCH """
        + project_pattern
        + """-[:OWNED_BY]->(owner:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    """
        + where_clause
        + """
    WITH DISTINCT p, o
    """
        + service_filter
        + type_attr_filter
        + return_fragment
        + """
    ORDER BY p.name
    """
    )
    columns: list[str] = (
        ['project'] if slim else ['project', 'outbound_count', 'inbound_count']
    )
    records = await db.execute(
        query,
        {
            'org_slug': org_slug,
            'project_type': project_type,
            'integration_slug': integration_slug,
            'identifier': identifier,
            'project_id': project_id,
            'teams': team or [],
            **attr_params,
        },
        columns,
    )
    project_data_list: list[dict[str, typing.Any]] = []
    for record in records:
        project_data = graph.parse_agtype(record['project'])
        if not slim:
            _flatten_edge_props(project_data)
            _attach_project_relationships(
                project_data,
                org_slug,
                request,
                graph.parse_agtype(record['outbound_count']),
                graph.parse_agtype(record['inbound_count']),
            )
        else:
            # Strip null/empty entries AGE can inject when
            # ``collect(CASE WHEN ... END)`` matches nothing.
            for key in ('project_types', 'environments'):
                raw: list[typing.Any] = project_data.get(key) or []
                project_data[key] = [
                    item for item in raw if isinstance(item, dict) and item
                ]
        project_data_list.append(project_data)

    project_ids = [
        str(p.get('id', '')) for p in project_data_list if p.get('id')
    ]
    releasable_ids = [
        str(p.get('id', ''))
        for p in project_data_list
        if p.get('id') and _delivery_of(p).releasable
    ]
    # No projects, no PR counts: skip the identity read. PR counts are
    # best-effort, so a failed read gives the aggregate counts.
    viewer = None
    if project_ids:
        try:
            viewer = await pull_requests.github_login(db, auth)
        except Exception:  # noqa: BLE001
            LOGGER.warning('Failed to read the GitHub login', exc_info=True)
    (
        pr_counts,
        releases,
        release_summaries,
        deployment_ids,
        starred_ids,
        held_inputs,
    ) = await asyncio.gather(
        _fetch_pr_counts(project_ids, viewer=viewer),
        _fetch_current_releases(db, project_ids)
        if include_releases
        else asyncio.sleep(0, CurrentReleaseState({}, {})),
        _fetch_release_summaries(releasable_ids),
        # Only ``ProjectListItem`` carries ``has_deployment_plugin``.
        _deployment_plugin_projects(db, org_slug, project_ids)
        if slim
        else asyncio.sleep(0, set[str]()),
        # Only ``ProjectListItem`` carries ``starred``.
        project_stars.starred_project_ids(db, auth.principal_name, project_ids)
        if slim and project_ids
        else asyncio.sleep(0, set[str]()),
        # Only ``ProjectListItem`` carries ``held_environments``.
        _held_inputs(db, org_slug)
        if slim and project_ids
        else asyncio.sleep(0, ({}, {})),
    )

    await _resolve_release_display_names(db, releases.current)

    # Environment-pair verdicts.  ``current_releases`` has to be on each
    # project before the ranges can be derived, so this runs after the
    # gather rather than inside it.
    for project_data in project_data_list:
        pid = str(project_data.get('id', ''))
        project_data['current_releases'] = releases.current.get(pid, {})
        project_data['latest_deployments'] = releases.latest.get(pid, {})
    # Only ``ProjectListItem`` carries ``drift_ranges``, so the two
    # reads behind it are pure waste on the full-response path.
    drift = (
        await _evaluate_environment_drift(project_data_list)
        if slim
        else EnvironmentDrift({}, {})
    )

    for project_data in project_data_list:
        pid = str(project_data.get('id', ''))
        open_count, closed_count, viewer_open, viewer_closed = pr_counts.get(
            pid, (0, 0, 0, 0)
        )
        project_data['open_pr_count'] = open_count
        project_data['closed_pr_count'] = closed_count
        project_data['viewer_open_pr_count'] = viewer_open
        project_data['viewer_closed_pr_count'] = viewer_closed
        project_data['drift_ranges'] = drift.ranges.get(pid, {})
        project_data['drift_range_oldest'] = drift.oldest.get(pid, {})
        summary = release_summaries.get(pid)
        if summary is not None:
            project_data['release_summary'] = summary.model_dump()

    if slim:
        for project_data in project_data_list:
            pid = str(project_data.get('id', ''))
            project_data['has_deployment_plugin'] = pid in deployment_ids
            project_data['starred'] = pid in starred_ids
            _apply_drift_verdict(project_data, release_summaries.get(pid))
            project_data['held_environments'] = [
                pair.base.slug
                for pair in held_pairs(project_data, *held_inputs)
            ]
        return [ProjectListItem.model_validate(p) for p in project_data_list]
    return [ProjectResponse.model_validate(p) for p in project_data_list]


async def promotion_drift(
    db: graph.Graph, org_slug: str
) -> list[dict[str, typing.Any]]:
    """The deployable projects of an org with their drifted pairs.

    The same rule as the slim projects list: each project carries
    ``team``, ``current_releases`` and ``drift_pairs`` (the promotion
    steps that need action). The release-period approval queue reads it.
    """
    query: typing.LiteralString = (
        """
    MATCH (p:Project)-[:OWNED_BY]->(owner:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    WHERE coalesce(p.archived, false) = false
    WITH DISTINCT p, o
    """
        + _SLIM_RETURN_FRAGMENT
    )
    records = await db.execute(query, {'org_slug': org_slug}, ['project'])
    projects: list[dict[str, typing.Any]] = []
    for record in records:
        data = graph.parse_agtype(record['project'])
        for key in ('project_types', 'environments'):
            raw: list[typing.Any] = data.get(key) or []
            data[key] = [i for i in raw if isinstance(i, dict) and i]
        if _delivery_of(data).deployable:
            projects.append(data)
    ids = [str(p['id']) for p in projects]
    try:
        # Strict: an empty queue must mean no pending change, not a
        # failed read.
        releases = await _fetch_current_releases(db, ids, strict=True)
    except Exception as err:
        LOGGER.warning('Failed to read the deployment state', exc_info=True)
        raise fastapi.HTTPException(
            status_code=503,
            detail='The deployment state cannot be read; try again',
        ) from err
    for data in projects:
        data['current_releases'] = releases.current.get(str(data['id']), {})
    drift = await _evaluate_environment_drift(projects)
    for data in projects:
        pid = str(data['id'])
        data['drift_ranges'] = drift.ranges.get(pid, {})
        data['drift_range_oldest'] = drift.oldest.get(pid, {})
        _apply_drift_verdict(data, None)
    return projects


async def range_commit_counts(
    ranges: list[tuple[str, str, str]],
) -> dict[tuple[str, str, str], tuple[int, int]]:
    """``(commits, commits without a verdict)`` per ``(pid, base, head)``.

    For display only: the rule itself is :func:`_apply_drift_verdict`.
    Ranges whose endpoints cannot be dated are left out.
    """
    times = await _fetch_commit_times(
        sorted({pid for pid, _, _ in ranges}),
        sorted({sha for _, b, h in ranges for sha in (b, h)}),
    )
    bounds = [
        (pid, lo, hi, base, head)
        for pid, base, head in dict.fromkeys(ranges)
        if (lo := times.get((pid, base))) is not None
        and (hi := times.get((pid, head))) is not None
        and lo < hi
    ]
    if not bounds:
        return {}
    try:
        rows = await clickhouse.query(
            'SELECT w.project_id AS project_id, w.base AS base,'
            ' w.head AS head, count() AS commits,'
            " countIf(d.sha = '') AS unanswered"
            ' FROM commits AS c FINAL'
            ' INNER JOIN project_ids AS w ON w.project_id = c.project_id'
            ' LEFT JOIN (SELECT project_id, sha FROM commit_drift FINAL'
            ' WHERE project_id IN (SELECT project_id FROM project_ids)) AS d'
            ' ON d.project_id = c.project_id AND d.sha = c.sha'
            ' WHERE c.project_id IN (SELECT project_id FROM project_ids)'
            ' AND COALESCE(c.committed_at, c.authored_at) >= w.lo'
            ' AND COALESCE(c.committed_at, c.authored_at) <= w.hi'
            ' AND c.short_sha != w.base'
            ' GROUP BY w.project_id, w.base, w.head',
            project_ids=[
                (pid, clickhouse.ch_time(lo), clickhouse.ch_time(hi), b, h)
                for pid, lo, hi, b, h in bounds
            ],
            columns=(
                'project_id String',
                "lo DateTime64(3, 'UTC')",
                "hi DateTime64(3, 'UTC')",
                'base String',
                'head String',
            ),
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning('Failed to count range commits', exc_info=True)
        return {}
    return {
        (str(r['project_id']), str(r['base']), str(r['head'])): (
            int(r['commits']),
            int(r['unanswered']),
        )
        for r in rows
    }


class ProjectSchemaResponse(pydantic.BaseModel):
    """Fully resolved, blueprint-grouped schema for a project."""

    sections: list[blueprint_sections.BlueprintSection]


async def _schema_for(
    db: graph.Pool,
    type_slugs: set[str],
    env_slugs: set[str],
) -> ProjectSchemaResponse:
    """Build the blueprint schema for a set of type and environment slugs."""

    def _build_section(
        bp: models.Blueprint,
        scope: typing.Literal['project', 'environment'],
    ) -> blueprint_sections.BlueprintSection | None:
        """Build a schema section from a blueprint, or ``None`` to skip.

        A blueprint is skipped when its filter doesn't intersect the
        project's own types/envs, or when it declares no properties. A
        blueprint with no filter matches everything; a ``project_type``
        filter matches if any of the project's types appear in it (same
        for ``environment``).
        """
        f = bp.filter
        if f is not None:
            if f.project_type and not type_slugs.intersection(f.project_type):
                return None
            if f.environment and not env_slugs.intersection(f.environment):
                return None
        return blueprint_sections.build_section(bp, scope)

    # Node blueprints (project-level attributes) ...
    node_blueprints = await db.match(
        models.Blueprint,
        {'type': 'Project', 'enabled': True},
        order_by='priority',
    )
    # ... and relationship blueprints on the
    # ``Project -[:DEPLOYED_IN]-> Environment`` edge (per-environment edge
    # attributes), which carry the same JSON-Schema + ``x-ui`` metadata so
    # the UI renders them with the shared attribute-display logic.
    rel_blueprints = await db.match(
        models.Blueprint,
        {'kind': 'relationship', 'enabled': True},
        order_by='priority',
    )

    sections: list[blueprint_sections.BlueprintSection] = []
    for bp in node_blueprints:
        section = _build_section(bp, 'project')
        if section is not None:
            sections.append(section)
    for bp in rel_blueprints:
        if (
            bp.source != 'Project'
            or bp.target != 'Environment'
            or bp.edge != 'DEPLOYED_IN'
        ):
            continue
        section = _build_section(bp, 'environment')
        if section is not None:
            sections.append(section)

    return ProjectSchemaResponse(sections=sections)


@projects_router.get('/schema')
async def get_new_project_schema(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
    project_type: typing.Annotated[list[str] | None, fastapi.Query()] = None,
    environment: typing.Annotated[list[str] | None, fastapi.Query()] = None,
) -> ProjectSchemaResponse:
    """Return the blueprint schema for a project that does not exist yet.

    The New Project form uses this to show the blueprint fields that
    apply to the selected project type and environments, so it can
    collect required values before it creates the project.
    """
    return await _schema_for(
        db, set(project_type or []), set(environment or [])
    )


class ProjectCount(pydantic.BaseModel):
    count: int


@projects_router.get('/count')
async def count_projects(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
    project_type: str | None = None,
    team: typing.Annotated[list[str] | None, fastapi.Query()] = None,
    filters: typing.Annotated[
        list[str] | None,
        fastapi.Query(
            alias='filter',
            description=(
                'Blueprint attribute predicates as ``field:op[:value]``, '
                'the same syntax as ``filter`` on ``list_projects``.'
            ),
        ),
    ] = None,
    include_archived: bool = False,
) -> ProjectCount:
    """Count the projects that match the filters.

    The filters are the ones of ``list_projects`` and
    ``bulk-update``, and combine with AND. Report ``count`` as given;
    do not count list items instead.

    """
    projects = await _bulk_match(
        db,
        org_slug,
        BulkProjectUpdate(
            project_type=project_type,
            team=team,
            filters=filters,
            include_archived=include_archived,
        ),
    )
    return ProjectCount(count=len(projects))


class ProjectGraphType(pydantic.BaseModel):
    """The project type of a node in the project graph."""

    slug: str
    icon: str | None = None


class ProjectGraphNode(pydantic.BaseModel):
    """A project in the project graph."""

    id: str
    name: str
    project_types: list[ProjectGraphType] = []


class ProjectGraphEdge(pydantic.BaseModel):
    """A DEPENDS_ON edge: ``source`` depends on ``target``."""

    source: str
    target: str


class ProjectGraphResponse(pydantic.BaseModel):
    """The dependency graph of the organization's projects."""

    nodes: list[ProjectGraphNode]
    edges: list[ProjectGraphEdge]


# The DEPENDS_ON targets are not filtered here: the endpoint drops
# each edge whose target is not a node (archived or another org).
_PROJECT_GRAPH_QUERY: typing.LiteralString = """
    MATCH (p:Project)-[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    WHERE coalesce(p.archived, false) = false
    WITH DISTINCT p
    OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)
    WITH p, collect(CASE WHEN pt IS NOT NULL
                         THEN pt{{.slug, .icon}} END) AS project_types
    OPTIONAL MATCH (p)-[:DEPENDS_ON]->(dep:Project)
    RETURN p{{.id, .name, project_types: project_types}} AS node,
           collect(DISTINCT dep.id) AS depends_on
"""


@projects_router.get('/graph', name='get_projects_graph')
async def get_projects_graph(
    org_slug: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
) -> ProjectGraphResponse:
    """Return the DEPENDS_ON graph of the organization's projects.

    ``nodes`` are the projects that are not archived. ``edges`` are
    the DEPENDS_ON edges between two of these projects. Use this
    instead of one ``relationships`` call per project.
    """
    records = await db.execute(
        _PROJECT_GRAPH_QUERY, {'org_slug': org_slug}, ['node', 'depends_on']
    )
    nodes: list[ProjectGraphNode] = []
    depends_on: list[tuple[str, list[str]]] = []
    for record in records:
        node = graph.parse_agtype(record['node'])
        # AGE can put null maps in ``collect`` when nothing matched.
        types: list[typing.Any] = node.get('project_types') or []
        node['project_types'] = [t for t in types if isinstance(t, dict) and t]
        nodes.append(ProjectGraphNode.model_validate(node))
        depends_on.append(
            (node['id'], graph.parse_agtype(record['depends_on']) or [])
        )
    node_ids = {n.id for n in nodes}
    edges = [
        ProjectGraphEdge(source=source, target=target)
        for source, targets in depends_on
        for target in targets
        if target in node_ids
    ]
    return ProjectGraphResponse(nodes=nodes, edges=edges)


@projects_router.get(
    '/{project_id}/schema', dependencies=organizations.PROJECT_MEMBER
)
async def get_project_schema(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
) -> ProjectSchemaResponse:
    """Return the merged blueprint schema for a specific project.

    Resolves the project's own types and environments, matches every
    applicable blueprint, and returns the properties grouped by
    blueprint so the UI can render labelled sections.
    """
    # Fetch the project's type slugs and environment slugs
    lookup: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)
          -[:BELONGS_TO]->(o)
    WITH p, o, collect(pt.slug) AS type_slugs
    OPTIONAL MATCH (p)-[:DEPLOYED_IN]->(env:Environment)
          -[:BELONGS_TO]->(o)
    WITH type_slugs, collect(env.slug) AS env_slugs
    RETURN type_slugs, env_slugs
    """
    records = await db.execute(
        lookup,
        {
            'project_id': project_id,
            'org_slug': org_slug,
        },
        ['type_slugs', 'env_slugs'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Project {project_id!r} not found',
        )

    type_slugs: set[str] = set(
        graph.parse_agtype(records[0]['type_slugs']) or []
    )
    env_slugs: set[str] = set(
        graph.parse_agtype(records[0]['env_slugs']) or []
    )
    return await _schema_for(db, type_slugs, env_slugs)


class EnvironmentEdgeUpdate(pydantic.BaseModel):
    """Edge-property updates for a project's ``DEPLOYED_IN`` edge.

    Keys are blueprint-defined edge attributes (accepted via
    ``extra='allow'``). A non-null value sets the property; a ``null``
    value removes it.
    """

    model_config = pydantic.ConfigDict(extra='allow')


@projects_router.patch(
    '/{project_id}/environments/{env_slug}',
    dependencies=organizations.PROJECT_MEMBER,
)
async def patch_project_environment(
    org_slug: str,
    project_id: str,
    env_slug: str,
    updates: EnvironmentEdgeUpdate,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:write')),
    ],
) -> dict[str, typing.Any]:
    """Update ``DEPLOYED_IN`` edge properties for a single environment.

    Performs targeted per-key ``SET`` / ``REMOVE`` on the one
    ``(project)-[:DEPLOYED_IN]->(environment)`` edge, so it neither
    rewrites the other environments' edges nor relies on edge deletion
    (both of which behave unreliably on some Apache AGE builds). Protected
    structural keys are rejected. Returns the updated edge properties.
    """
    extra = updates.model_extra or {}
    protected_keys = sorted(k for k in extra if k in _PROTECTED_ENV_KEYS)
    if protected_keys:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                'Protected environment fields are not editable via this '
                f'endpoint: {protected_keys!r}'
            ),
        )
    props = dict(extra)
    if not props:
        raise fastapi.HTTPException(
            status_code=400,
            detail='No editable edge properties provided',
        )

    params: dict[str, typing.Any] = {
        'project_id': project_id,
        'org_slug': org_slug,
        'env_slug': env_slug,
    }
    set_parts: list[str] = []
    remove_parts: list[str] = []
    for i, (key, value) in enumerate(props.items()):
        if value is None:
            remove_parts.append(f'r.{escape_prop(key)}')
        else:
            param = f'edge_{i}'
            set_parts.append(f'r.{escape_prop(key)} = {{{param}}}')
            params[param] = value

    mutations = ''
    if set_parts:
        mutations += ' SET ' + ', '.join(set_parts)
    if remove_parts:
        mutations += ' REMOVE ' + ', '.join(remove_parts)

    query: str = (
        'MATCH (p:Project {{id: {project_id}}})'
        '-[:OWNED_BY]->(:Team)'
        '-[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})'
        ' MATCH (p)-[r:DEPLOYED_IN]->'
        '(e:Environment {{slug: {env_slug}}})-[:BELONGS_TO]->(o)'
        + mutations
        + ' RETURN properties(r) AS props'
    )
    records = await db.execute(query, params, ['props'])
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Project {project_id!r} is not deployed in '
                f'environment {env_slug!r}'
            ),
        )
    edge_props: dict[str, typing.Any] = (
        graph.parse_agtype(records[0]['props']) or {}
    )
    # Edge attributes feed edge_attribute scoring policies.
    await score_queue.enqueue_recompute(
        valkey_client, project_id, 'attribute_change'
    )
    return {
        k: v for k, v in edge_props.items() if k not in _PROTECTED_ENV_KEYS
    }


@projects_router.get(
    '/{project_id}',
    name='get_project',
    dependencies=organizations.PROJECT_MEMBER,
)
async def get_project(
    org_slug: str,
    project_id: str,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
    breakdown: bool = False,
) -> ProjectResponse:
    """Get a project by ID.

    ``project_id`` is the id of the project, not its slug. To find the
    id from a slug, list projects with ``filter=slug:eq:<slug>`` and
    ``include_archived=true``, so that archived projects also match.
    """
    response = await fetch_project(db, org_slug, project_id, request)
    if breakdown:
        try:
            score, bd = await compute_score(db, project_id)
            if score is not None:
                response.score = score
                response.breakdown = bd
        except ValueError:
            LOGGER.warning(
                'compute_score failed for project %s',
                project_id,
                exc_info=True,
            )
    return response


async def fetch_project(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    request: fastapi.Request,
) -> ProjectResponse:
    """Read one project, as ``GET /projects/{id}`` returns it.

    The caller checks ``project:read``. The prompt CMS ``project()``
    template provider also uses this function.

    Raises:
        fastapi.HTTPException: 404 when the project is not in the
            organization.

    """
    query: typing.LiteralString = (
        """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    WITH DISTINCT p, o
    """
        + _RETURN_FRAGMENT
    )
    records = await db.execute(
        query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
        },
        ['project', 'outbound_count', 'inbound_count'],
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Project {project_id!r} not found',
        )
    project_data = graph.parse_agtype(records[0]['project'])
    _flatten_edge_props(project_data)
    _attach_project_relationships(
        project_data,
        org_slug,
        request,
        graph.parse_agtype(records[0]['outbound_count']),
        graph.parse_agtype(records[0]['inbound_count']),
    )
    return ProjectResponse.model_validate(project_data)


class ProjectRelationshipSummary(pydantic.BaseModel):
    """Summary of the project on the other end of an edge."""

    id: str
    name: str
    slug: str
    namespace: str | None = None
    project_type: str | None = None
    project_type_icon: str | None = None
    deprecated: bool = False

    @pydantic.field_validator('deprecated', mode='before')
    @classmethod
    def _coerce_deprecated(cls, value: object) -> bool:
        """Normalise AGE's mixed bool/string storage to a real bool."""
        if isinstance(value, str):
            return value.strip().lower() == 'true'
        return bool(value)


class ProjectRelationship(pydantic.BaseModel):
    """A single DEPENDS_ON edge touching the project."""

    direction: typing.Literal['inbound', 'outbound']
    type: typing.Literal['depends_on'] = 'depends_on'
    project: ProjectRelationshipSummary


class ProjectRelationshipsResponse(pydantic.BaseModel):
    """Wrapped list of relationships."""

    relationships: list[ProjectRelationship]


_RELATIONSHIPS_QUERY: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    WITH p
    OPTIONAL MATCH (p)-[r:DEPENDS_ON]-(other:Project)
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(otherOrg:Organization)
    OPTIONAL MATCH (other)-[:TYPE]->(pt:ProjectType)
    WITH p, r, other, otherOrg, pt
    ORDER BY pt.slug
    WITH p, r, other, otherOrg,
         collect(pt.slug)[0] AS pt_slug,
         collect(pt.icon)[0] AS pt_icon,
         CASE WHEN r IS NULL THEN null
              WHEN startNode(r) = p THEN 'outbound'
              ELSE 'inbound'
         END AS direction
    RETURN direction,
           CASE WHEN other IS NULL THEN null
                ELSE other{{.id, .name, .slug, .deprecated,
                           namespace: otherOrg.slug,
                           project_type: pt_slug,
                           project_type_icon: pt_icon}}
           END AS other
    ORDER BY CASE direction WHEN 'inbound' THEN 0
                            WHEN 'outbound' THEN 1
                            ELSE 2 END,
             other.name,
             other.id
"""


async def _fetch_relationships(
    db: graph.Pool,
    project_id: str,
    org_slug: str,
) -> list[ProjectRelationship]:
    """Fetch all DEPENDS_ON edges for a project, sorted inbound-first."""
    records = await db.execute(
        _RELATIONSHIPS_QUERY,
        {'project_id': project_id, 'org_slug': org_slug},
        ['direction', 'other'],
    )
    relationships: list[ProjectRelationship] = []
    for record in records:
        direction = graph.parse_agtype(record['direction'])
        other = graph.parse_agtype(record['other'])
        if not direction or not other:
            continue
        relationships.append(
            ProjectRelationship(
                direction=direction,
                project=ProjectRelationshipSummary.model_validate(other),
            ),
        )
    return relationships


@projects_router.get(
    '/{project_id}/relationships',
    name='get_project_relationships',
    dependencies=organizations.PROJECT_MEMBER,
)
async def list_project_relationships(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
) -> ProjectRelationshipsResponse:
    """List every DEPENDS_ON edge touching the project.

    Returns both inbound and outbound edges in a flat list with a
    ``direction`` field. Rows are sorted inbound first, then by
    the related project's name.
    """
    return ProjectRelationshipsResponse(
        relationships=await _fetch_relationships(db, project_id, org_slug),
    )


async def _dispatch_dependencies_changed(
    db: graph.Pool,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
) -> None:
    """Tell lifecycle plugins the source project's dependencies changed.

    Only the source is dispatched: its plugin reconciles the dependency
    in both directions, so the target needs no second call.  Failures
    are logged and never undo the Imbi-side edge change.
    """
    try:
        await dispatch_lifecycle(
            db, project_id, org_slug, 'dependencies_changed', auth
        )
    except Exception:
        LOGGER.exception(
            'Lifecycle dependencies_changed dispatch failed for project %s',
            project_id,
        )


@projects_router.post(
    '/{project_id}/relationships/{target_id}',
    status_code=204,
    dependencies=organizations.PROJECT_MEMBER,
)
async def create_project_relationship(
    org_slug: str,
    project_id: str,
    target_id: str,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:write'),
        ),
    ],
) -> None:
    """Create a single ``DEPENDS_ON`` edge from source to target project.

    Idempotent: if the edge already exists, returns 204 without error.

    Raises:
        400: ``project_id`` equals ``target_id`` (self-reference).
        404: Source or target project does not exist within ``org_slug``.
    """
    if project_id == target_id:
        raise fastapi.HTTPException(
            status_code=400,
            detail='A project cannot depend on itself',
        )

    query: typing.LiteralString = """
    MATCH (src:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    MATCH (tgt:Project {{id: {target_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    MERGE (src)-[:DEPENDS_ON]->(tgt)
    RETURN src.id AS source_id
    """
    records = await db.execute(
        query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
            'target_id': target_id,
        },
        ['source_id'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Project {project_id!r} or target {target_id!r} not found'
            ),
        )
    await _dispatch_dependencies_changed(db, org_slug, project_id, auth)
    # The source project gained a dependency, which can change a
    # condition-policy score that reads its neighbours. No-op unless a
    # condition policy exists.
    if await score_queue.condition_policies_exist(db):
        await score_queue.enqueue_recompute(
            valkey_client, project_id, 'dependency_change'
        )


@projects_router.delete(
    '/{project_id}/relationships/{target_id}',
    status_code=204,
    dependencies=organizations.PROJECT_MEMBER,
)
async def delete_project_relationship(
    org_slug: str,
    project_id: str,
    target_id: str,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:write'),
        ),
    ],
) -> None:
    """Remove a ``DEPENDS_ON`` edge from source to target project.

    Raises:
        404: The edge does not exist (source, target, or the edge
            itself may be missing).
    """
    query: typing.LiteralString = """
    MATCH (src:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    MATCH (tgt:Project {{id: {target_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    MATCH (src)-[r:DEPENDS_ON]->(tgt)
    DELETE r
    RETURN src.id AS source_id
    """
    records = await db.execute(
        query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
            'target_id': target_id,
        },
        ['source_id'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Relationship from {project_id!r} to {target_id!r} not found'
            ),
        )
    await _dispatch_dependencies_changed(db, org_slug, project_id, auth)
    # The source project lost a dependency; re-score it so a condition
    # policy reading its neighbours reflects the change. No-op unless a
    # condition policy exists.
    if await score_queue.condition_policies_exist(db):
        await score_queue.enqueue_recompute(
            valkey_client, project_id, 'dependency_change'
        )


async def _validate_update_refs(
    db: graph.Pool,
    org_slug: str,
    data: ProjectUpdate,
) -> None:
    """Validate team, project type, and environment references.

    Raises HTTPException 422 if any referenced slugs do not exist.
    Called by the PATCH handler before executing the update.
    """
    if data.team_slug:
        team_check: typing.LiteralString = """
        MATCH (t:Team {{slug: {team_slug}}})
              -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
        RETURN t.slug AS slug
        """
        team_records = await db.execute(
            team_check,
            {'team_slug': data.team_slug, 'org_slug': org_slug},
            ['slug'],
        )
        if not team_records:
            raise fastapi.HTTPException(
                status_code=422,
                detail=(
                    f'Team {data.team_slug!r} not found in'
                    f' organization {org_slug!r}'
                ),
            )

    if data.project_type_slugs is not None:
        pt_check: typing.LiteralString = """
        MATCH (o:Organization {{slug: {org_slug}}})
        UNWIND {pt_slugs} AS pt_slug
        OPTIONAL MATCH (pt:ProjectType {{slug: pt_slug}})
                 -[:BELONGS_TO]->(o)
        RETURN pt_slug, pt IS NOT NULL AS found
        """
        pt_records = await db.execute(
            pt_check,
            {
                'org_slug': org_slug,
                'pt_slugs': data.project_type_slugs,
            },
            ['pt_slug', 'found'],
        )
        missing = [
            graph.parse_agtype(r['pt_slug'])
            for r in pt_records
            if not graph.parse_agtype(r['found'])
        ]
        if missing:
            raise fastapi.HTTPException(
                status_code=422,
                detail=(
                    f'Project type slug(s) not found: {sorted(missing)!r}'
                ),
            )

    if data.environments is not None and data.environments:
        await _validate_env_slugs(
            db,
            org_slug,
            list(data.environments.keys()),
        )


def _build_update_clauses(
    data: ProjectUpdate,
) -> tuple[str, dict[str, typing.Any]]:
    """Build Cypher relationship-change clauses for a project update.

    Returns ``(rel_clauses, env_params)`` where ``rel_clauses`` is
    appended to the main update query and ``env_params`` must be
    merged into the query parameter dict.
    """
    rel_clauses: str = ''
    if data.team_slug:
        # MERGE (not CREATE) so the retry loop in
        # _execute_project_update cannot accumulate duplicate edges
        # if AGE rolls back the SET phase but not the edge write.
        rel_clauses += """
    WITH p, o
    MATCH (new_t:Team {{slug: {new_team_slug}}})
          -[:BELONGS_TO]->(o)
    OPTIONAL MATCH (p)-[old_own:OWNED_BY]->(:Team)
    DELETE old_own
    MERGE (p)-[:OWNED_BY]->(new_t)
    """
    if data.project_type_slugs is not None:
        # MERGE (not CREATE) so the retry loop in
        # _execute_project_update cannot accumulate duplicate edges
        # if AGE rolls back the SET phase but not the edge write.
        rel_clauses += """
    WITH DISTINCT p, o
    OPTIONAL MATCH (p)-[old_type:TYPE]->(:ProjectType)
    DELETE old_type
    WITH DISTINCT p, o
    UNWIND {new_type_slugs} AS new_pt_slug
    MATCH (new_pt:ProjectType {{slug: new_pt_slug}})
          -[:BELONGS_TO]->(o)
    MERGE (p)-[:TYPE]->(new_pt)
    """
    new_env_entries = [
        {'slug': s, **ep} for s, ep in (data.environments or {}).items()
    ]
    new_env_tpl, new_env_params = _env_entries_template(new_env_entries)
    new_edge_props_tpl = _edge_props_map(new_env_entries)

    if data.environments is not None:
        # Replace the project's DEPLOYED_IN edges wholesale: delete the
        # existing ones, then re-create them with inline edge properties
        # (mirroring ``create_project``). We deliberately avoid
        # ``MERGE (p)-[r]->(e) SET r = {map}``: some Apache AGE builds
        # silently no-op a full-property ``SET r = {map}`` on a
        # relationship, dropping every edge attribute, whereas inline
        # ``CREATE ... {props}`` persists reliably. The DELETE and CREATE
        # run in the same transaction as one ``execute`` call, so a
        # retried attempt (see _execute_project_update) rolls back wholly
        # and cannot accumulate duplicate edges.
        rel_clauses += (
            ' WITH DISTINCT p, o'
            ' OPTIONAL MATCH'
            ' (p)-[old_env:DEPLOYED_IN]->(:Environment)'
            ' DELETE old_env'
        )
        if new_env_entries:
            rel_clauses += (
                ' WITH DISTINCT p, o'
                f' UNWIND {new_env_tpl} AS entry'
                ' MATCH (e:Environment'
                ' {{slug: entry.slug}})-[:BELONGS_TO]->(o)'
                ' CREATE (p)-[:DEPLOYED_IN' + new_edge_props_tpl + ']->(e)'
            )

    return rel_clauses, new_env_params


async def _execute_project_update(
    project_id: str,
    org_slug: str,
    data: ProjectUpdate,
    existing_p: dict[str, typing.Any],
    existing_team: str,
    existing_types: list[str],
    request: fastapi.Request,
    db: graph.Pool,
    touched: set[str],
) -> ProjectResponse:
    """Execute the shared update logic for the PATCH handler.

    Merges ``data`` with the existing project node, validates
    references, builds and runs the Cypher update query, and
    returns the updated ``ProjectResponse``.

    Args:
        project_id: The project's nano-ID.
        org_slug: Organization slug from the URL path.
        data: Validated ``ProjectUpdate`` instance with the new values.
        existing_p: Current project node properties (flat dict).
        existing_team: Current team slug.
        existing_types: Current project-type slugs.
        db: Graph connection pool.
        touched: Top-level fields the patch operations name. A
            required blueprint property that is missing is refused
            only when the patch touches it, so a valid write is not
            blocked by an unrelated missing property (#640).

    """
    effective_team = data.team_slug or existing_team
    effective_types = data.project_type_slugs or existing_types
    existing_envs: list[typing.Any] = existing_p.get('environments') or []
    effective_envs: list[str] = (
        list(data.environments)
        if data.environments is not None
        else [e['slug'] for e in existing_envs]
    )

    dynamic_model = await blueprints.get_model(
        db,
        models.Project,
        context={
            'project_type': effective_types,
            'environment': effective_envs,
        },
    )

    # Pre-parse JSON-string fields that the graph stores as strings.
    existing_json = deserialize_json_fields(existing_p, _PROJECT_JSON_FIELDS)
    existing_links: dict[str, typing.Any] = existing_json['links']
    existing_identifiers: dict[str, typing.Any] = existing_json['identifiers']

    if data.links is not None:
        await link_policy.validate_links(
            db, org_slug, data.links, existing_links
        )

    # Merge provided fields with existing values.
    merged = {
        'name': data.name or existing_p.get('name', ''),
        'slug': data.slug or existing_p.get('slug', ''),
        'description': (
            data.description
            if data.description is not None
            else existing_p.get('description')
        ),
        'icon': (
            data.icon if data.icon is not None else existing_p.get('icon')
        ),
        'links': (data.links if data.links is not None else existing_links),
        'identifiers': (
            data.identifiers
            if data.identifiers is not None
            else existing_identifiers
        ),
        'delivery_mode': (
            data.delivery_mode
            or existing_p.get('delivery_mode')
            or 'project-type'
        ),
    }
    # The patch handler sets ``tag_formats`` only when the patch
    # touches it. An untouched value stays out of the write, so a
    # concurrent override is not written back with the stale value.
    if data.tag_formats is not None:
        merged['tag_formats'] = data.tag_formats
    # A removed or null-replaced base field takes the model default; a
    # required one then fails validation (#675, #699).
    for name in touched & merged.keys():
        if getattr(data, name) is None:
            del merged[name]

    # Merge blueprint extra fields: start from existing unknown keys,
    # then overlay any extras supplied by the caller.
    base_fields = set(ProjectUpdate.model_fields)
    skip = {
        'id',
        'team',
        'project_types',
        'environments',
        'created_at',
        'updated_at',
    }
    extra_fields = {
        k: v
        for k, v in existing_p.items()
        if k not in base_fields and k not in skip
    }
    extra_fields.update(
        {
            k: v
            for k, v in (data.model_extra or {}).items()
            if k not in _RESERVED_FIELDS
        }
    )
    # A touched property that the patched document no longer has was
    # removed: clear it, as ``replace`` with null does, instead of
    # keeping the existing value (#675).
    for name in touched & (
        extra_fields.keys() - (data.model_extra or {}).keys()
    ):
        extra_fields[name] = None

    # Relax required blueprint properties that the node does not have
    # and the patch does not touch: they are already missing, and this
    # write does not make that worse. Values that are set still get
    # the full validation.
    untouched_missing: dict[str, typing.Any] = {
        name: (typing.Any, None)
        for name, field in dynamic_model.model_fields.items()
        if field.is_required()
        and name not in merged
        and name not in extra_fields
        and name not in touched
        and name not in {'id', 'team', 'project_types', 'environments'}
    }
    if untouched_missing:
        dynamic_model = pydantic.create_model(
            dynamic_model.__name__,
            __base__=dynamic_model,
            **untouched_missing,
        )

    try:
        project = dynamic_model(
            id=project_id,
            team=models.Team(
                name='',
                slug=effective_team,
                organization=models.Organization(
                    name='',
                    slug=org_slug,
                ),
            ),
            project_types=[],
            environments=[],
            **merged,  # type: ignore[arg-type]
            **extra_fields,
        )
    except pydantic.ValidationError as e:
        LOGGER.warning('Validation error updating project: %s', e)
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    raw_created = existing_p.get('created_at')
    project.created_at = (
        datetime.datetime.fromisoformat(raw_created)
        if raw_created
        else datetime.datetime.now(datetime.UTC)
    )
    project.updated_at = datetime.datetime.now(datetime.UTC)
    # Leave the relaxed properties out of the write: their None is
    # synthetic, and SET to null removes a value that a concurrent
    # request can write.
    props = project.model_dump(
        mode='json',
        exclude={
            'team',
            'project_types',
            'environments',
            *untouched_missing,
            *({'tag_formats'} - touched),
        },
    )
    props = serialize_json_fields(props, _PROJECT_JSON_FIELDS)

    # Pre-validate referenced slugs before mutating to prevent
    # partial writes (team, project types, environments).
    await _validate_update_refs(db, org_slug, data)

    rel_clauses, new_env_params = _build_update_clauses(data)
    set_stmt = set_clause('p', props)

    # AGE refuses to run a query whose Cypher SET clause ends up under
    # a nested-loop join: "cypher SET clause cannot be rescanned".
    # The relationship clauses (their ``UNWIND``/``MATCH`` pairs) and
    # the read-back fragment are exactly such joins, and whether the
    # planner picks a nested loop over a hash join depends on table
    # statistics -- so a single combined statement fails only on some
    # databases.  Keep SET alone in its own statement, run the
    # relationship changes in a second one, and read the project back
    # separately.  Both writes go through ``_execute_batch`` so they
    # still commit or roll back together.
    write_params: dict[str, typing.Any] = {
        'project_id': project_id,
        'org_slug': org_slug,
        **props,
        'new_team_slug': data.team_slug or '',
        'new_type_slugs': data.project_type_slugs or [],
        **new_env_params,
    }
    statements: list[graph_cypher.Statement] = []
    if set_stmt:
        statements.append(
            graph_cypher.Statement(
                cypher=_UPDATE_MATCH_FRAGMENT + set_stmt + ' RETURN p',
                params=write_params,
            ),
        )
    if rel_clauses:
        statements.append(
            graph_cypher.Statement(
                cypher=(
                    _UPDATE_MATCH_FRAGMENT
                    + rel_clauses
                    + ' WITH DISTINCT p, o RETURN p'
                ),
                params=write_params,
            ),
        )
    read_query: str = _UPDATE_MATCH_FRAGMENT + _RETURN_FRAGMENT
    # AGE sporadically raises "Entity failed to be updated" on
    # multi-stage MATCH/SET queries even when the entity exists.
    # The error is non-deterministic and resolves on retry, so wrap
    # the update in a short bounded retry loop.  ``UniqueViolation``
    # is a real conflict and is surfaced as 409 immediately.
    updated: list[dict[str, typing.Any]] = []
    for attempt in range(3):
        try:
            # imbi-common exposes ``_execute_batch`` as the host-side
            # transactional primitive (see ``project_analysis``); it is
            # single-underscore by convention, not truly private.
            await db._execute_batch(  # pyright: ignore[reportPrivateUsage]
                statements,
            )
            updated = await db.execute(
                read_query,
                {'project_id': project_id, 'org_slug': org_slug},
                ['project', 'outbound_count', 'inbound_count'],
            )
            break
        except psycopg.errors.UniqueViolation as e:
            raise fastapi.HTTPException(
                status_code=409,
                detail=str(e),
            ) from e
        except psycopg.errors.InternalError as e:
            if 'Entity failed to be updated' not in str(e) or attempt == 2:
                raise
            LOGGER.warning(
                'AGE update retry %d/3 for project %r: %s',
                attempt + 1,
                project_id,
                e,
            )
            await asyncio.sleep(0.05 * (attempt + 1))

    if not updated:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Project {project_id!r} not found',
        )

    updated_data = graph.parse_agtype(updated[0]['project'])
    _flatten_edge_props(updated_data)
    _attach_project_relationships(
        updated_data,
        org_slug,
        request,
        graph.parse_agtype(updated[0]['outbound_count']),
        graph.parse_agtype(updated[0]['inbound_count']),
    )
    return ProjectResponse.model_validate(updated_data)


@projects_router.patch(
    '/{project_id}', dependencies=organizations.PROJECT_MEMBER
)
async def patch_project(
    org_slug: str,
    project_id: str,
    operations: list[json_patch.PatchOperation],
    request: fastapi.Request,
    background: fastapi.BackgroundTasks,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:write'),
        ),
    ],
    transfer_repository: bool = False,
) -> ProjectMutationResponse:
    """Partially update a project using JSON Patch (RFC 6902).

    Parameters:
        org_slug: Organization slug from URL path.
        project_id: Project nano-ID from URL.
        operations: JSON Patch operations list.
        transfer_repository: When the patch changes
            ``project_type_slugs`` and the operator opted in (via the
            ``/lifecycle/preview`` UI affordance), also dispatch
            ``'relocated'`` so lifecycle plugins can move the backing
            remote (e.g. a GitHub repo transfer) to the new mapping.
            Defaults to ``False`` so a type change alone never moves
            the remote.

    Returns:
        The updated project.

    Raises:
        400: Invalid patch or read-only path.
        404: Project not found.
        409: Slug conflict.
        422: Patch test failed or environment validation failed.

    """
    # Fetch full current state (same query as get_project).
    fetch_query: typing.LiteralString = (
        """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    WITH DISTINCT p, o
    """
        + _RETURN_FRAGMENT
    )
    records = await db.execute(
        fetch_query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
        },
        ['project', 'outbound_count', 'inbound_count'],
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Project {project_id!r} not found',
        )

    project_data = graph.parse_agtype(records[0]['project'])
    _flatten_edge_props(project_data)

    # Build patchable document from ProjectUpdate-compatible fields.
    parsed_json = deserialize_json_fields(project_data, _PROJECT_JSON_FIELDS)
    parsed_links: dict[str, typing.Any] = parsed_json['links']
    parsed_identifiers: dict[str, typing.Any] = parsed_json['identifiers']

    team_data: typing.Any = project_data.get('team') or {}
    current_team_slug: str = typing.cast(str, team_data.get('slug') or '')

    pts: list[typing.Any] = project_data.get('project_types') or []
    current_type_slugs: list[str] = [
        typing.cast(str, pt['slug']) for pt in pts if pt and pt.get('slug')
    ]

    envs: list[typing.Any] = project_data.get('environments') or []
    current_environments: dict[str, dict[str, typing.Any]] = {}
    for env in envs:
        if env and env.get('slug'):
            env_slug: str = typing.cast(str, env['slug'])
            edge_props: dict[str, typing.Any] = {
                k: v for k, v in env.items() if k not in _PROTECTED_ENV_KEYS
            }
            current_environments[env_slug] = edge_props

    base_fields = set(ProjectUpdate.model_fields)
    extras = {
        k: v
        for k, v in project_data.items()
        if k not in base_fields and k not in _RESERVED_FIELDS
    }
    patchable: dict[str, typing.Any] = {
        'name': project_data.get('name', ''),
        'slug': project_data.get('slug', ''),
        'description': project_data.get('description'),
        'icon': project_data.get('icon'),
        'team_slug': current_team_slug,
        'project_type_slugs': current_type_slugs,
        'environments': current_environments,
        'links': parsed_links,
        'identifiers': parsed_identifiers,
        'delivery_mode': project_data.get('delivery_mode') or 'project-type',
        'tag_formats': project_data.get('tag_formats') or [],
        **extras,
    }

    before_snapshot = dict(patchable)
    patched = json_patch.apply_patch(patchable, operations)
    # The fields the patch writes: a ``test`` path and a ``copy`` source
    # are only read, and a ``move`` source is removed.
    touched = {
        path.split('/')[1]
        for op in operations
        for path in (
            op.path if op.op != 'test' else None,
            op.from_ if op.op == 'move' else None,
        )
        if path
    }

    # Validate ``tag_formats`` only when the patch touches it, so a
    # malformed stored value does not block an unrelated edit.
    try:
        update_data = ProjectUpdate(
            **{
                k: v
                for k, v in patched.items()
                if k != 'tag_formats' or 'tag_formats' in touched
            }
        )
    except pydantic.ValidationError as e:
        LOGGER.warning('Validation error patching project: %s', e)
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    response = await _execute_project_update(
        project_id,
        org_slug,
        update_data,
        project_data,
        current_team_slug,
        current_type_slugs,
        request,
        db,
        touched,
    )
    if response.name != project_data.get(
        'name'
    ) or response.description != project_data.get('description'):
        background.add_task(
            _search_index.index,
            db,
            models.Project,
            project_id,
        )
    await score_queue.enqueue_recompute(
        valkey_client, project_id, 'attribute_change'
    )
    # A changed attribute (e.g. ``deprecated``) can flip a condition
    # policy on any project that depends on this one, so re-score the
    # one-hop dependents too. No-op unless a condition policy exists.
    await score_queue.enqueue_dependents(valkey_client, db, project_id)
    # H13: ClickHouse insert is non-critical for the response, so move
    # it off the hot path. The graph write already succeeded; the
    # events row exists to feed the activity log and can lag by
    # milliseconds without anyone noticing.
    organization = typing.cast(
        'dict[str, typing.Any]', team_data.get('organization') or {}
    )
    background.add_task(
        _emit_change_events,
        project_id,
        auth.principal_name,
        before_snapshot,
        patched,
        organization_id=str(organization.get('id') or ''),
    )
    # Only dispatch ``updated`` when the slug or description actually
    # changed: lifecycle plugins translate those into remote rename /
    # description writes, and firing on every PATCH (e.g. an icon
    # change) would pay an HTTP round trip for nothing.  Name does not
    # gate the dispatch because GitHub has no display-name field --
    # the plugin would always no-op.
    previous_slug = str(before_snapshot.get('slug') or '') or None
    previous_description = before_snapshot.get('description')
    slug_changed = previous_slug is not None and response.slug != previous_slug
    description_changed = response.description != previous_description
    lifecycle_results: list[LifecycleInvocation] = []
    if slug_changed or description_changed:
        try:
            lifecycle_results = await dispatch_lifecycle(
                db,
                project_id,
                org_slug,
                'updated',
                auth,
                previous_project_slug=previous_slug if slug_changed else None,
                project_name=response.name,
                project_description=response.description,
            )
        except Exception:
            LOGGER.exception(
                'Lifecycle dispatch failed after updating project %s',
                project_id,
            )
    # ``transfer_repository`` is a deliberate opt-in: it never fires for
    # an unchanged project-type set, and never fires implicitly on a
    # type change.  The UI surfaces the would-relocate preview from
    # ``/lifecycle/preview`` and only sets this flag when the operator
    # checks the "Also move repository" box.
    new_type_slugs_raw: typing.Any = patched.get('project_type_slugs') or []
    new_type_slugs: list[str] = [
        s
        for s in typing.cast(list[typing.Any], new_type_slugs_raw)
        if isinstance(s, str) and s
    ]
    types_changed = set(new_type_slugs) != set(current_type_slugs)
    # A team reassignment is also a relocation for team-keyed lifecycle
    # plugins (e.g. PagerDuty repoints the service's escalation policy to
    # the new team's).  Unlike the type-driven repo move, it is not gated
    # on ``transfer_repository`` -- it fires whenever the owning team
    # changes.  Type-keyed plugins (e.g. GitHub) see ``current_type_slugs``
    # unchanged and no-op.
    new_team_slug = update_data.team_slug
    team_changed = bool(new_team_slug) and new_team_slug != current_team_slug
    if (transfer_repository and types_changed) or team_changed:
        try:
            relocate_results = await dispatch_lifecycle(
                db,
                project_id,
                org_slug,
                'relocated',
                auth,
                previous_project_slug=previous_slug if slug_changed else None,
                previous_project_type_slugs=current_type_slugs,
                previous_team_slug=current_team_slug if team_changed else None,
                project_name=response.name,
                project_description=response.description,
            )
            lifecycle_results = [*lifecycle_results, *relocate_results]
        except Exception:
            LOGGER.exception(
                'Lifecycle relocate dispatch failed after updating project %s',
                project_id,
            )
    return ProjectMutationResponse(
        **response.model_dump(),
        lifecycle_results=lifecycle_results,
    )


class BulkProjectUpdate(pydantic.BaseModel):
    """Select projects with a filter and apply one JSON Patch to each."""

    project_type: str | None = None
    team: list[str] | None = None
    filters: list[str] | None = pydantic.Field(
        default=None,
        description=(
            'Blueprint attribute predicates as ``field:op[:value]``, '
            'the same syntax as the ``filter`` parameter of '
            '``list_projects``.'
        ),
    )
    project_ids: list[str] | None = None
    include_archived: bool = False
    operations: list[json_patch.PatchOperation] = pydantic.Field(
        default_factory=list[json_patch.PatchOperation],
        description=(
            'JSON Patch operations applied to every match. Required when '
            '``dry_run`` is false; omit them to only count the matches.'
        ),
    )
    dry_run: bool = pydantic.Field(
        default=True,
        description=(
            'When true (the default), only return the matching projects. '
            'Set false to apply the patch.'
        ),
    )
    match_token: str | None = pydantic.Field(
        default=None,
        description=(
            'The ``match_token`` of the dry run. When set and the filters '
            'now match other projects, or ``operations`` differ, nothing '
            'is changed and the response is ``409``.'
        ),
    )

    @pydantic.model_validator(mode='after')
    def _operations_to_apply(self) -> typing.Self:
        if not self.dry_run and not self.operations:
            raise ValueError('operations are required when dry_run is false')
        return self


class BulkProjectRef(pydantic.BaseModel):
    id: str
    slug: str
    name: str


class BulkProjectFailure(BulkProjectRef):
    error: str


#: The most entries ``projects`` returns, so the response fits in the
#: tool-result limit of the assistant and the Slack bot. ``failed`` is
#: always complete, because the user must act on each failure.
BULK_LIST_LIMIT = 100


class BulkProjectUpdateResponse(pydantic.BaseModel):
    dry_run: bool
    matched: int
    match_token: str = pydantic.Field(
        description=(
            'A hash of the matched project IDs and the operations. Send it '
            'as ``match_token`` to apply exactly what the dry run showed.'
        )
    )
    updated: int
    failed_count: int
    failed: list[BulkProjectFailure] = pydantic.Field(
        description='Every project that failed, with its error.'
    )
    projects: list[BulkProjectRef] = pydantic.Field(
        description=f'The first {BULK_LIST_LIMIT} matched projects.'
    )
    truncated: bool = pydantic.Field(
        description=(
            '``true`` when ``projects`` holds only the first '
            f'{BULK_LIST_LIMIT} entries. The counts are always complete.'
        )
    )


async def _bulk_match(
    db: graph.Graph, org_slug: str, data: BulkProjectUpdate
) -> list[BulkProjectRef]:
    """The projects of ``org_slug`` that match the filters of ``data``."""
    type_attr_filter, attr_params = await _type_and_attribute_filter(
        db, data.project_type, data.filters
    )
    query: str = (
        """
    MATCH (p:Project)-[:OWNED_BY]->(owner:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    """
        + _list_where_clause(
            # An empty list matches nothing; only None means no filter.
            data.include_archived,
            data.team is not None,
            data.project_ids is not None,
        )
        + """
    WITH DISTINCT p, o
    """
        + type_attr_filter
        + """
    RETURN p.id AS id, p.slug AS slug, p.name AS name
    ORDER BY p.name
    """
    )
    records = await db.execute(
        query,
        {
            'org_slug': org_slug,
            'project_type': data.project_type,
            'project_ids': data.project_ids or [],
            'teams': data.team or [],
            **attr_params,
        },
        ['id', 'slug', 'name'],
    )
    return [
        BulkProjectRef(
            id=graph.parse_agtype(r['id']),
            slug=graph.parse_agtype(r['slug']),
            name=graph.parse_agtype(r['name']),
        )
        for r in records
    ]


def _bulk_match_token(
    projects: list[BulkProjectRef],
    operations: list[json_patch.PatchOperation],
) -> str:
    """A short hash of the matched project IDs and the operations."""
    payload = json.dumps(
        [
            sorted(p.id for p in projects),
            [op.model_dump(mode='json') for op in operations],
        ],
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


@projects_router.post('/bulk-update')
async def bulk_update_projects(
    org_slug: str,
    data: BulkProjectUpdate,
    request: fastapi.Request,
    background: fastapi.BackgroundTasks,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:write'),
        ),
    ],
) -> BulkProjectUpdateResponse:
    """Apply one JSON Patch to every project that matches a filter.

    All filters combine with AND. With no filter, every project in the
    organization matches. ``dry_run`` defaults to true: check
    ``matched`` and the project list before you apply. The counts in
    the response come from the server; report them as given.

    Each project is patched as ``PATCH /projects/{project_id}`` does.
    A project that fails does not stop the others; it is listed in
    ``failed`` with the error.

    """
    projects = await _bulk_match(db, org_slug, data)
    match_token = _bulk_match_token(projects, data.operations)
    if (
        not data.dry_run
        and data.match_token is not None
        and data.match_token != match_token
    ):
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                'The matched projects or the operations differ from the '
                'dry run. Nothing was changed. Run the dry run again.'
            ),
        )
    failed: list[BulkProjectFailure] = []
    if not data.dry_run:
        # ponytail: in-request fan-out sized for the assistant's 30s
        # tool timeout; move to a background job if orgs outgrow it.
        semaphore = asyncio.Semaphore(8)

        async def apply(project_id: str) -> str | None:
            """Patch one project; return its error, or None."""
            async with semaphore:
                try:
                    await patch_project(
                        org_slug=org_slug,
                        project_id=project_id,
                        operations=data.operations,
                        request=request,
                        background=background,
                        db=db,
                        valkey_client=valkey_client,
                        auth=auth,
                    )
                except fastapi.HTTPException as exc:
                    return str(exc.detail)
                except Exception:  # keep the counts exact
                    # The write can commit before a later step fails.
                    LOGGER.exception('Bulk update of %s failed', project_id)
                    return (
                        'Internal error; the patch may have been applied. '
                        'Check the project before you retry.'
                    )
                return None

        errors = await asyncio.gather(*(apply(p.id) for p in projects))
        failed = [
            BulkProjectFailure(**p.model_dump(), error=e)
            for p, e in zip(projects, errors, strict=True)
            if e is not None
        ]
    return BulkProjectUpdateResponse(
        dry_run=data.dry_run,
        matched=len(projects),
        match_token=match_token,
        updated=0 if data.dry_run else len(projects) - len(failed),
        failed_count=len(failed),
        failed=failed,
        projects=projects[:BULK_LIST_LIMIT],
        truncated=len(projects) > BULK_LIST_LIMIT,
    )


@projects_router.get(
    '/{project_id}/lifecycle/preview',
    dependencies=organizations.PROJECT_MEMBER,
)
async def preview_lifecycle(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:read'),
        ),
    ],
    project_type_slugs: typing.Annotated[
        list[str],
        fastapi.Query(
            description=(
                'Hypothetical project-type slug set to evaluate. '
                'Repeatable, e.g. '
                '``?project_type_slugs=api&project_type_slugs=consumer``.'
            ),
        ),
    ],
) -> LifecyclePreviewResponse:
    """Preview the relocation outcome of a project-type change.

    Resolves every lifecycle plugin assigned to the project (project- +
    project-type-level), then asks each plugin's
    :meth:`LifecycleCapability.resolve_relocation_target` what target it
    would route to *today* vs *given the hypothetical type set*.  The UI
    uses ``would_relocate=True`` rows to surface the "Also move
    repository to ``<display>``?" opt-in checkbox on the project-type
    edit dialog.

    The plugin contract requires ``resolve_relocation_target`` to be
    local-only (no remote calls), so this endpoint is cheap to poll on
    every selection change.  Per-plugin exceptions are swallowed -- a
    broken plugin must not block the rest of the preview.
    """
    del auth  # read-only preview; authorization handled by the dependency.
    exists_query: typing.LiteralString = (
        'MATCH (p:Project {{id: {project_id}}}) '
        '-[:OWNED_BY]->(:Team) '
        '-[:BELONGS_TO]->(:Organization {{slug: {org_slug}}}) '
        'RETURN p.id AS id'
    )
    exists = await db.execute(
        exists_query,
        {'project_id': project_id, 'org_slug': org_slug},
        ['id'],
    )
    if not exists:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Project {project_id!r} not found',
        )
    bundle = await build_lifecycle_context_bundle(db, project_id)
    resolved = await resolve_all_capabilities(db, project_id, 'lifecycle')
    if not resolved:
        return LifecyclePreviewResponse(previews=[])

    # Strip empties + duplicates while preserving order so the
    # hypothetical type set behaves like the stored one.
    next_types: list[str] = []
    seen: set[str] = set()
    for slug in project_type_slugs:
        slug = slug.strip()
        if slug and slug not in seen:
            next_types.append(slug)
            seen.add(slug)

    previews: list[LifecyclePreviewEntry] = []
    for plugin in resolved:
        handler = typing.cast(LifecycleCapability, plugin.capability_cls())
        current_ctx = PluginContext(
            project_id=project_id,
            project_slug=bundle.project_slug,
            org_slug=org_slug,
            team_slug=bundle.team_slug,
            assignment_options=plugin.capability_options,
            integration_slug=plugin.integration_slug,
            integration_options=plugin.integration_options,
            capability_options=plugin.capability_options,
            project_links=bundle.project_links,
            project_type_slugs=bundle.project_type_slugs,
        )
        next_ctx = current_ctx.model_copy(
            update={'project_type_slugs': next_types}
        )
        current_target = await _safe_resolve_target(handler, current_ctx)
        next_target = await _safe_resolve_target(handler, next_ctx)
        would_relocate = next_target is not None and (
            current_target is None
            or current_target.identifier != next_target.identifier
        )
        previews.append(
            LifecyclePreviewEntry(
                integration_id=plugin.integration_id,
                plugin_slug=plugin.plugin_slug,
                current_target=current_target,
                next_target=next_target,
                would_relocate=would_relocate,
            )
        )
    return LifecyclePreviewResponse(previews=previews)


async def _safe_resolve_target(
    handler: LifecycleCapability,
    ctx: PluginContext,
) -> RelocationTarget | None:
    """Call ``resolve_relocation_target``, swallowing plugin errors.

    A broken plugin must not poison the preview for the others; log and
    return ``None`` so the row reports ``would_relocate=False``.  The
    plugin contract guarantees the call is local-only, so credentials
    can be an empty dict.
    """
    try:
        return await handler.resolve_relocation_target(ctx, {})
    except Exception:
        LOGGER.exception(
            'resolve_relocation_target raised for integration %s '
            'on project %s',
            ctx.integration_slug,
            ctx.project_id,
        )
        return None


_UNLINK_DEPENDENCIES_QUERY: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})-[r:DEPENDS_ON]-(other:Project)
    WITH r, CASE WHEN startNode(r) = p THEN p.id ELSE other.id END AS src
    DELETE r
    RETURN src AS source_id
"""


async def _unlink_dependencies(
    db: graph.Pool,
    org_slug: str,
    project_id: str,
    valkey_client: OptionalValkeyClient,
    auth: permissions.AuthContext,
) -> None:
    """Remove every ``DEPENDS_ON`` edge into or out of an archived project.

    One lifecycle dispatch for the archived project is enough: its
    plugin reconciles each removed pair in both directions.  Every
    project that lost an edge as the source is re-scored.
    """
    records = await db.execute(
        _UNLINK_DEPENDENCIES_QUERY, {'project_id': project_id}, ['source_id']
    )
    source_ids = sorted({graph.parse_agtype(r['source_id']) for r in records})
    if not source_ids:
        return
    await _dispatch_dependencies_changed(db, org_slug, project_id, auth)
    if await score_queue.condition_policies_exist(db):
        await score_queue.enqueue_recompute_bulk(
            valkey_client, source_ids, 'dependency_change'
        )


async def _set_archived_state(
    org_slug: str,
    project_id: str,
    archived: bool,
    request: fastapi.Request,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: permissions.AuthContext,
) -> ProjectResponse:
    """Toggle archived state on a project and return the updated entity.

    Archiving also removes the project's dependency edges.
    """
    # The lifecycle hooks run after the write; refuse first when a
    # remote would refuse them, so Imbi and the remote stay in step.
    # Find the project in this organization first: the check runs the
    # plugins with the project's own bindings and can return their
    # reason to the caller.
    if not await db.execute(
        _UPDATE_MATCH_FRAGMENT + ' RETURN p.id',
        {'project_id': project_id, 'org_slug': org_slug},
        ['id'],
    ):
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Project {project_id!r} not found',
        )
    await check_archive_access(db, project_id, org_slug, auth)
    now = datetime.datetime.now(datetime.UTC).isoformat()
    archived_at: str | None = now if archived else None
    # Write and read back as separate statements: AGE aborts a query
    # whose SET clause ends up under a nested-loop join (see
    # ``_execute_project_update``), and the read-back fragment is a
    # chain of exactly such joins.
    write_query: typing.LiteralString = (
        _UPDATE_MATCH_FRAGMENT
        + """
    SET p.archived = {archived},
        p.archived_at = {archived_at},
        p.updated_at = {updated_at}
    RETURN p
    """
    )
    written = await db.execute(
        write_query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
            'archived': archived,
            'archived_at': archived_at,
            'updated_at': now,
        },
        ['project'],
    )
    if not written:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Project {project_id!r} not found',
        )
    if archived:
        await _unlink_dependencies(
            db, org_slug, project_id, valkey_client, auth
        )
    records = await db.execute(
        _UPDATE_MATCH_FRAGMENT + _RETURN_FRAGMENT,
        {'project_id': project_id, 'org_slug': org_slug},
        ['project', 'outbound_count', 'inbound_count'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Project {project_id!r} not found',
        )
    project_data = graph.parse_agtype(records[0]['project'])
    _flatten_edge_props(project_data)
    _attach_project_relationships(
        project_data,
        org_slug,
        request,
        graph.parse_agtype(records[0]['outbound_count']),
        graph.parse_agtype(records[0]['inbound_count']),
    )
    return ProjectResponse.model_validate(project_data)


@projects_router.post(
    '/{project_id}/archive', dependencies=organizations.PROJECT_MEMBER
)
async def archive_project(
    org_slug: str,
    project_id: str,
    request: fastapi.Request,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:write'),
        ),
    ],
) -> ArchiveProjectResponse:
    """Archive a project (soft-hide from default listings)."""
    project = await _set_archived_state(
        org_slug, project_id, True, request, db, valkey_client, auth
    )
    # State change is already committed; never let an unexpected
    # dispatcher failure turn a successful archive into a 500.
    try:
        results = await dispatch_lifecycle(
            db, project_id, org_slug, 'archived', auth
        )
    except Exception:
        LOGGER.exception(
            'Lifecycle dispatch failed after archiving project %s',
            project_id,
        )
        results = []
    return ArchiveProjectResponse(
        **project.model_dump(),
        lifecycle_results=results,
    )


@projects_router.post(
    '/{project_id}/unarchive', dependencies=organizations.PROJECT_MEMBER
)
async def unarchive_project(
    org_slug: str,
    project_id: str,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:write'),
        ),
    ],
) -> ArchiveProjectResponse:
    """Restore an archived project to the active state."""
    project = await _set_archived_state(
        org_slug, project_id, False, request, db, None, auth
    )
    # State change is already committed; never let an unexpected
    # dispatcher failure turn a successful unarchive into a 500.
    try:
        results = await dispatch_lifecycle(
            db, project_id, org_slug, 'unarchived', auth
        )
    except Exception:
        LOGGER.exception(
            'Lifecycle dispatch failed after unarchiving project %s',
            project_id,
        )
        results = []
    return ArchiveProjectResponse(
        **project.model_dump(),
        lifecycle_results=results,
    )


@projects_router.delete(
    '/{project_id}', dependencies=organizations.PROJECT_MEMBER
)
async def delete_project(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    secrets: secret_broker.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:delete'),
        ),
    ],
    delete_repository: bool = True,
) -> ProjectDeletedResponse:
    """Delete a project, and remove it from the secret grants.

    When ``delete_repository`` is true (the default), each assigned
    lifecycle plugin's ``on_project_deleted`` hook is also invoked so
    the backing remote (e.g. a GitHub repo) is removed alongside the
    Imbi project node.  Set ``delete_repository=false`` to keep the
    remote in place -- useful when the repository has historical value
    that should survive the project being retired.

    Returns a 200 with the per-plugin :class:`LifecycleInvocation`
    list rather than the bare 204 the pre-2.8 endpoint emitted.  An
    empty ``lifecycle_results`` list means either no lifecycle plugins
    were assigned, or ``delete_repository=false`` short-circuited the
    dispatch.
    """
    # Capture the lifecycle context bundle *and* the resolved plugin
    # bindings *before* the DETACH DELETE so both survive the write and
    # the downstream dispatcher never looks them up against a node that
    # no longer exists.  Resolving bindings after the delete raised
    # ``LookupError`` -> a spurious "Project not found" (IMBI-3T).
    bundle = None
    resolved_lifecycle = None
    if delete_repository:
        try:
            bundle = await build_lifecycle_context_bundle(db, project_id)
            resolved_lifecycle = await resolve_all_capabilities(
                db, project_id, 'lifecycle'
            )
        except Exception:
            LOGGER.exception(
                'Unable to snapshot lifecycle bindings for project %s; '
                'proceeding with delete and skipping dispatch',
                project_id,
            )
            bundle = None
            resolved_lifecycle = None

    params = {'project_id': project_id, 'org_slug': org_slug}
    records = await documents.delete_attached(
        db,
        """
    MATCH (target:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    """,
        params,
        """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(o:Organization {{slug: {org_slug}}})
    DETACH DELETE p
    RETURN o.id AS org_id
    """,
        ['org_id'],
        documents.attachment_lock_key('project', org_slug, project_id),
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Project {project_id!r} not found',
        )
    await _search_index.drop(db, models.Project, project_id)

    # Project node is gone; never let a dispatch hiccup turn a
    # successful delete into a 500.  ``delete_repository=false`` skips
    # the dispatch entirely so the operator can retire the project
    # without nuking the remote.
    lifecycle_results: list[LifecycleInvocation] = []
    if delete_repository and bundle is not None:
        try:
            lifecycle_results = await dispatch_lifecycle(
                db,
                project_id,
                org_slug,
                'deleted',
                auth,
                bundle=bundle,
                resolved_list=resolved_lifecycle,
            )
        except Exception:
            LOGGER.exception(
                'Lifecycle dispatch failed after deleting project %s',
                project_id,
            )
    # After the graph delete and the dispatch: if this fails, a grant
    # keeps an id that no project has, which matches nothing.  Log the
    # failure and keep the successful delete response.
    try:
        await secrets.remove_project(
            organizations.organization_id(
                graph.parse_agtype(records[0]['org_id']), org_slug
            ),
            project_id,
            auth.principal_name,
        )
    except Exception:
        LOGGER.exception(
            'Unable to remove deleted project %s from secret grants',
            project_id,
        )
    return ProjectDeletedResponse(lifecycle_results=lifecycle_results)

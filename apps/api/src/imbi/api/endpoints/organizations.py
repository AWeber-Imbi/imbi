"""Organization management endpoints."""

import contextlib
import datetime
import json
import logging
import typing
from collections import abc

import fastapi
import psycopg
import pydantic
from psycopg import sql

from imbi.api import memory, realtime, settings, upload_orgs
from imbi.api.auth import organizations as org_auth
from imbi.api.auth import permissions
from imbi.api.endpoints._helpers import conflict_on_unique_violation
from imbi.api.harness import auth as harness_auth
from imbi.api.relationships import RelationshipSpec, build_relationships
from imbi.api.secret_broker import store as secret_store
from imbi.common import graph, models, relational
from imbi.common import patch as json_patch

from .agent_platform import (
    agent_marketplaces_router,
    agent_platform_config_router,
)
from .agent_usage import agent_usage_router
from .agents import agents_router
from .ai_model_defaults import ai_model_defaults_router
from .ai_models import ai_models_router, ai_provider_imports_router
from .ai_providers import ai_providers_router
from .client_credentials import client_credentials_router
from .comments import (
    attention_router,
    comments_router,
    document_comment_operation_id,
)
from .components import (
    component_releases_router,
    component_reports_router,
    components_router,
)
from .dashboard import dashboard_org_router
from .deploy_approvals import deploy_approvals_router
from .document_analytics import (
    document_analytics_org_router,
    document_analytics_router,
)
from .document_likes import document_likes_router
from .document_presence import document_presence_router
from .document_templates import document_templates_router
from .document_versions import document_versions_router
from .documents import (
    documents_agent_router,
    documents_initiative_router,
    documents_project_router,
    documents_project_type_router,
    documents_router,
    documents_user_router,
)
from .egress_destinations import egress_destinations_router
from .environments import environments_router
from .events import events_org_router, events_project_router
from .initiatives import initiatives_router, pm_agent_router
from .integration_workflow_steps import integration_workflow_steps_router
from .integrations import integrations_router
from .link_definitions import link_definitions_router
from .mcp_servers import mcp_servers_router
from .memory import memory_router
from .operations_log import (
    operations_log_org_router,
    operations_log_project_router,
)
from .org_logs import org_logs_router
from .org_members import org_members_router
from .project_analysis import project_analysis_router
from .project_commit_sync import project_commit_sync_router
from .project_configuration import project_configuration_router
from .project_deployments import project_deployments_router
from .project_errors import org_errors_router, project_errors_router
from .project_incidents import project_incidents_router
from .project_integrations import project_integrations_router
from .project_lifecycle import project_lifecycle_router
from .project_logs import project_logs_router
from .project_plugins import project_plugins_router
from .project_pr_sync import project_pr_sync_router
from .project_stars import project_stars_router
from .project_types import project_types_router
from .projects import projects_router
from .prompts import (
    delete_org_prompts,
    move_org_prompts,
    prompt_render_router,
)
from .pull_requests import pull_requests_project_router, pull_requests_router
from .release_periods import (
    release_period_status_router,
    release_periods_router,
)
from .releases import releases_router
from .sa_api_keys import sa_api_keys_router
from .scoring import org_scores_router, project_scoring_router
from .search import search_router
from .secret_broker import (
    audit_router as secret_audit_router,
)
from .secret_broker import (
    bindings_router as secret_bindings_router,
)
from .secret_broker import grants_router as secret_grants_router
from .secret_broker import (
    identity_router as secret_identity_router,
)
from .secret_broker import (
    providers_router as secret_providers_router,
)
from .secret_broker import (
    resolutions_router as secret_resolutions_router,
)
from .service_accounts import (
    org_service_account_manager,
    org_service_accounts_router,
)
from .slack_channels import slack_channels_router
from .swarm_harness import swarm_harness_router
from .swarm_sources import swarm_sources_router
from .swarms import swarms_router
from .tags import tags_router
from .teams import teams_router
from .ticket_harness import ticket_harness_router
from .ticket_todo import ticket_todo_router
from .tickets import (
    ticket_files_router,
    ticket_operation_id,
    tickets_router,
)
from .uploads import upload_files_router, uploads_router
from .webhooks import project_services_router, webhooks_router
from .workflow_runs import workflow_attention_router, workflow_runs_router
from .workflows import step_types_router, workflows_router

LOGGER = logging.getLogger(__name__)


class OrganizationMember(pydantic.BaseModel):
    id: str
    email: str
    display_name: str | None = None
    role: str | None = None
    is_active: bool


organizations_router = fastapi.APIRouter(prefix='/organizations')


# Every route under /organizations/{org_slug} checks that the caller is a
# member of the organization. Mount each org sub-router here, not on
# organizations_router.
org_router = fastapi.APIRouter(
    prefix='/{org_slug}',
    dependencies=[fastapi.Depends(org_auth.member_org_id)],
)

org_router.include_router(org_members_router)
org_router.include_router(slack_channels_router, prefix='/slack')
org_router.include_router(
    teams_router,
    prefix='/teams',
)
# The organization owns these service accounts (``org_id``). The key
# and credential routers have ``/service-accounts/{slug}`` in their
# own prefix.
org_router.include_router(org_service_accounts_router)
for _router in (sa_api_keys_router, client_credentials_router):
    org_router.include_router(
        _router,
        dependencies=[
            *org_auth.SERVICE_ACCOUNT_MEMBER,
            fastapi.Depends(org_service_account_manager),
        ],
    )
org_router.include_router(
    ai_providers_router,
    prefix='/ai-providers',
)
org_router.include_router(
    ai_provider_imports_router,
    prefix='/ai-providers',
)
org_router.include_router(
    ai_models_router,
    prefix='/ai-models',
)
org_router.include_router(
    ai_model_defaults_router,
)
# Prompts are global; only rendering is org-scoped, because the
# ``project()`` template provider reads organization data.
org_router.include_router(
    prompt_render_router,
    prefix='/prompts',
)
org_router.include_router(
    environments_router,
    prefix='/environments',
)
org_router.include_router(
    link_definitions_router,
    prefix='/link-definitions',
)
org_router.include_router(
    project_types_router,
    prefix='/project-types',
)
org_router.include_router(
    projects_router,
    prefix='/projects',
)
# Every route under /projects/{project_id} also checks that the project
# is in the organization. Mount each project sub-router here.
# projects_router stays on org_router with its own per-route checks,
# because it shares paths with /projects/{project_type_slug}/{slug}.
project_router = fastapi.APIRouter(
    prefix='/projects/{project_id}',
    dependencies=org_auth.PROJECT_MEMBER,
)
project_router.include_router(project_stars_router)
project_router.include_router(
    events_project_router,
    prefix='/events',
)
project_router.include_router(
    operations_log_project_router,
    prefix='/operations-log',
)
project_router.include_router(
    releases_router,
    prefix='/releases',
)
project_router.include_router(
    project_services_router,
    prefix='/services',
)
project_router.include_router(release_period_status_router)
project_router.include_router(deploy_approvals_router)
project_router.include_router(
    documents_project_router,
    prefix='/documents',
)
project_router.include_router(
    comments_router,
    prefix='/documents/{document_id}/comments',
)
project_router.include_router(
    project_configuration_router,
    prefix='/configuration',
)
project_router.include_router(
    project_logs_router,
    prefix='/logs',
)
project_router.include_router(
    project_incidents_router,
    prefix='/incidents',
)
project_router.include_router(
    project_errors_router,
    prefix='/errors',
)
project_router.include_router(
    project_lifecycle_router,
    prefix='/lifecycle',
)
project_router.include_router(
    project_deployments_router,
    prefix='/deployments',
)
project_router.include_router(
    project_analysis_router,
    prefix='/analysis',
)
project_router.include_router(
    project_commit_sync_router,
    prefix='/commits',
)
project_router.include_router(
    project_pr_sync_router,
    prefix='/pull-requests',
)
project_router.include_router(
    pull_requests_project_router,
    prefix='/pull-requests',
)
project_router.include_router(
    project_integrations_router,
    prefix='/integrations',
)
project_router.include_router(
    project_plugins_router,
    prefix='/plugins',
)
project_router.include_router(
    project_scoring_router,
    prefix='/score',
)
org_router.include_router(project_router)
org_router.include_router(org_errors_router, prefix='/errors')
org_router.include_router(
    integrations_router,
    prefix='/integrations',
)
org_router.include_router(
    integration_workflow_steps_router,
    prefix='/integrations/{integration_slug}/workflow-steps',
)
org_router.include_router(
    webhooks_router,
    prefix='/webhooks',
)
org_router.include_router(
    events_org_router,
    prefix='/events',
)
org_router.include_router(
    operations_log_org_router,
    prefix='/operations-log',
)
org_router.include_router(
    dashboard_org_router,
    prefix='/dashboard',
)
org_router.include_router(
    tags_router,
    prefix='/tags',
)
org_router.include_router(
    release_periods_router,
)
org_router.include_router(
    documents_router,
    prefix='/documents',
)
# A sibling of ``/documents`` rather than a path under it: nested, its
# literal ``/analytics`` segment competes with ``GET /documents/{document_id}``
# and only wins while it is registered first. Mirrors ``document-templates``.
org_router.include_router(
    document_analytics_org_router,
    prefix='/document-analytics',
)
org_router.include_router(
    document_versions_router,
    prefix='/documents/{document_id}/versions',
)
org_router.include_router(
    document_likes_router,
    prefix='/documents/{document_id}',
)
org_router.include_router(
    documents_project_type_router,
    prefix='/project-types/{type_slug}/documents',
)
org_router.include_router(
    documents_user_router,
    prefix='/users/{email}/documents',
)
org_router.include_router(
    documents_agent_router,
    prefix='/agents/{agent_slug}/documents',
)
org_router.include_router(
    documents_initiative_router,
    prefix='/initiatives/{key}/documents',
)
# Attachment-agnostic comment routes — the same handlers resolve the
# document through whichever vertex it is attached to.
org_router.include_router(
    comments_router,
    prefix='/documents/{document_id}/comments',
    generate_unique_id_function=document_comment_operation_id,
)
org_router.include_router(
    attention_router,
    prefix='/comments',
)
org_router.include_router(
    document_templates_router,
    prefix='/document-templates',
)
org_router.include_router(
    agents_router,
    prefix='/agents',
)
org_router.include_router(
    mcp_servers_router,
    prefix='/mcp-servers',
)
# ADR 0028: tickets at /tickets, with ticket operation ids. The To do
# list goes first, so that ``/{short_id}`` does not match ``/todo``.
org_router.include_router(
    ticket_todo_router,
    prefix='/tickets',
    generate_unique_id_function=ticket_operation_id,
)
org_router.include_router(
    tickets_router,
    prefix='/tickets',
    generate_unique_id_function=ticket_operation_id,
)
org_router.include_router(
    agent_platform_config_router,
    prefix='/agent-platform-config',
)
org_router.include_router(
    agent_marketplaces_router,
    prefix='/agent-marketplaces',
)
org_router.include_router(
    agent_usage_router,
    prefix='/agent-usage',
)
org_router.include_router(
    workflows_router,
    prefix='/workflows',
)
org_router.include_router(
    workflow_runs_router,
    prefix='/workflows',
)
org_router.include_router(
    step_types_router,
    prefix='/workflow-step-types',
)
org_router.include_router(
    workflow_attention_router,
    prefix='/workflow-runs',
)
org_router.include_router(
    initiatives_router,
    prefix='/initiatives',
)
org_router.include_router(
    memory_router,
    prefix='/memory',
)
org_router.include_router(
    pm_agent_router,
    prefix='/pm-agent',
)
org_router.include_router(
    swarms_router,
    prefix='/swarms',
)
org_router.include_router(
    swarm_sources_router,
    prefix='/swarm-sources',
)
org_router.include_router(
    egress_destinations_router,
    prefix='/egress-destinations',
)
org_router.include_router(
    secret_providers_router,
    prefix='/secret-providers',
)
org_router.include_router(
    secret_bindings_router,
    prefix='/secret-bindings',
)
org_router.include_router(
    secret_grants_router,
    prefix='/secret-grants',
)
org_router.include_router(
    secret_resolutions_router,
    prefix='/secret-resolutions',
)
org_router.include_router(
    secret_identity_router,
    prefix='/workload-identity',
)
org_router.include_router(
    secret_audit_router,
    prefix='/secret-audit-events',
)
org_router.include_router(org_logs_router, prefix='/logs')
org_router.include_router(
    pull_requests_router,
    prefix='/pull-requests',
)
org_router.include_router(
    components_router,
    prefix='/components',
)
org_router.include_router(
    component_releases_router,
    prefix='/component-releases',
)
org_router.include_router(
    component_reports_router,
    prefix='/reports',
)
org_router.include_router(
    search_router,
)
org_router.include_router(
    org_scores_router,
    prefix='/scores',
)
org_router.include_router(
    uploads_router,
    prefix='/uploads',
)
organizations_router.include_router(org_router)
# The routes that serve upload files stay out of org_router: the
# browser loads them as <img> subresources with the access cookie and
# no Authorization header, which member_org_id does not accept.
organizations_router.include_router(
    upload_files_router,
    prefix='/{org_slug}/uploads',
    dependencies=[fastapi.Depends(org_auth.cookie_member_org_id)],
)
organizations_router.include_router(
    ticket_files_router,
    prefix='/{org_slug}/tickets',
    dependencies=[fastapi.Depends(org_auth.cookie_member_org_id)],
)
# The document presence router and all of the document analytics
# router (the read-event heartbeat, GET /analytics, and
# GET /analytics/readers) stay out of org_router, because the presence
# and heartbeat routes are polled. They use cached_member_org_id, which
# caches the membership check in Valkey for a short TTL (#1112).
organizations_router.include_router(
    document_presence_router,
    prefix='/{org_slug}/documents/{document_id}/editing',
    dependencies=[fastapi.Depends(org_auth.cached_member_org_id)],
)
organizations_router.include_router(
    document_analytics_router,
    prefix='/{org_slug}/documents/{document_id}',
    dependencies=[fastapi.Depends(org_auth.cached_member_org_id)],
)
# The harness routes take the organization-membership dependency of the
# task routes, in the variant that also accepts an agent token (ADR
# 0022), so no route under /tickets can skip it. They are not in
# org_router, because member_org_id does not accept an agent token.
organizations_router.include_router(
    ticket_harness_router,
    prefix='/{org_slug}/tickets',
    dependencies=[fastapi.Depends(harness_auth.harness_member_org_id)],
    generate_unique_id_function=ticket_operation_id,
)
# The runner routes of swarm tickets (ADR 0029), with the dependency of
# the harness routes above.
organizations_router.include_router(
    swarm_harness_router,
    prefix='/{org_slug}/tickets',
    dependencies=[fastapi.Depends(harness_auth.harness_member_org_id)],
)


def _check_slack_team_id(
    auth: permissions.AuthContext, old: str | None, new: str | None
) -> None:
    """Only an install admin can set or change ``slack_team_id``.

    The team ID picks the organization of a Slack workspace's bot. An
    organization admin who could set it could take another
    organization's workspace.
    """
    if old != new and not auth.is_admin:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Only an install admin can set the Slack team ID',
        )


@organizations_router.post('/', status_code=201, tags=['Organizations'])
async def create_organization(
    org: models.Organization,
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('organization:create'),
        ),
    ],
) -> dict[str, typing.Any]:
    """Create a new organization.

    Parameters:
        org: Organization data.

    Returns:
        The created organization.

    Raises:
        403: The ``swarm`` settings are not the defaults and the caller
            lacks ``swarm_source:write``, or the
            ``initiative_weights`` are not the defaults and the caller
            is not a person with ``initiative:weights``, or the
            ``promotion`` policy is not the default and the caller is
            not a person with ``initiative:process``.
        409: Organization with slug already exists.

    """
    _check_slack_team_id(auth, None, org.slack_team_id)
    if org.swarm != models.SwarmSettings() and not (
        auth.is_admin
        or permissions.holds('swarm_source:write', auth.permissions)
    ):
        # The same gate as a PATCH of the swarm settings.
        raise fastapi.HTTPException(
            status_code=403,
            detail='Setting the swarm settings requires swarm_source:write',
        )
    if org.initiative_weights != models.InitiativeWeights():
        _check_initiative_weights(auth)
    if org.promotion != models.PromotionPolicy():
        _check_promotion(auth)
    now = datetime.datetime.now(datetime.UTC)
    org.created_at = now
    org.updated_at = now
    with conflict_on_unique_violation(
        f'Organization with slug {org.slug!r} already exists',
    ):
        created = await db.create(org)
    result = created.model_dump()
    slug = result['slug']
    result['relationships'] = build_relationships(
        request.app.url_path_for('get_organization', slug=slug),
        {
            'teams': RelationshipSpec('/teams', 0),
            'members': RelationshipSpec('/members', 0),
            'projects': RelationshipSpec('/projects', 0),
        },
    )
    return result


def _check_initiative_weights(auth: permissions.AuthContext) -> None:
    """Raise 403 unless the caller is a person with
    ``initiative:weights``. The weights are a limit on agents (ADR 0040).
    """
    if auth.user is None or not (
        auth.is_admin
        or permissions.holds('initiative:weights', auth.permissions)
    ):
        raise fastapi.HTTPException(
            status_code=403,
            detail='Changing the initiative weights requires a person with '
            'initiative:weights',
        )


def _check_promotion(auth: permissions.AuthContext) -> None:
    """Raise 403 unless the caller is a person with ``initiative:process``.
    The policy says which projects Imbi deploys with no person
    (ADR 0039), so an agent cannot widen it."""
    if auth.user is None or not (
        auth.is_admin
        or permissions.holds('initiative:process', auth.permissions)
    ):
        raise fastapi.HTTPException(
            status_code=403,
            detail='Changing the promotion policy requires a person with '
            'initiative:process',
        )


def _default_settings(org_data: dict[str, typing.Any]) -> None:
    """Fill the settings that a stored organization can lack, and parse
    the ones that the graph stores as JSON strings."""
    field_groups: typing.Any = org_data.get('field_groups') or []
    if isinstance(field_groups, str):
        # AGE can return a nested list as a JSON string.
        field_groups = json.loads(field_groups)
    org_data['field_groups'] = field_groups
    org_data['stage_targets'] = models.StageTargets.model_validate(
        org_data.get('stage_targets') or {}
    ).model_dump()
    org_data['initiative_weights'] = models.InitiativeWeights.model_validate(
        org_data.get('initiative_weights') or {}
    ).model_dump()
    org_data['promotion'] = models.PromotionPolicy.model_validate(
        org_data.get('promotion') or {}
    ).model_dump()
    org_data['opslog_ticket_required'] = (
        org_data.get('opslog_ticket_required') or []
    )


@organizations_router.get('/', tags=['Organizations'])
async def list_organizations(
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('organization:read'),
        ),
    ],
) -> list[dict[str, typing.Any]]:
    """Retrieve the caller's organizations ordered by name. A platform
    operator (``is_admin``) gets all organizations. A token of one
    organization gets only that organization.

    Returns:
        List of organizations with relationships.

    """
    token_org: str | None = getattr(request.state, 'token_org_slug', None)
    list_all = auth.is_admin and token_org is None
    mine = (
        []
        if list_all
        else list(
            (
                await permissions.member_organizations(
                    db, auth, org_slug=token_org
                )
            ).values()
        )
    )
    query: typing.LiteralString = (
        'MATCH (o:Organization)'
        ' WHERE {all} OR o.id IN {org_ids}'
        ' OPTIONAL MATCH (t:Team)-[:BELONGS_TO]->(o)'
        ' OPTIONAL MATCH (u:User)-[:MEMBER_OF]->(o)'
        ' WITH o, count(DISTINCT t) AS team_count,'
        '        count(DISTINCT u) AS member_count'
        ' OPTIONAL MATCH (t2:Team)-[:BELONGS_TO]->(o)'
        ' OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(t2)'
        ' WITH o, team_count, member_count,'
        '      count(DISTINCT p) AS project_count'
        ' RETURN o, team_count, member_count, project_count'
        ' ORDER BY o.name'
    )
    organizations: list[dict[str, typing.Any]] = []
    records = await db.execute(
        query,
        {'all': list_all, 'org_ids': mine},
        columns=['o', 'team_count', 'member_count', 'project_count'],
    )
    for record in records:
        org_data = graph.parse_agtype(record['o'])
        _default_settings(org_data)
        team_count = graph.parse_agtype(record['team_count'])
        member_count = graph.parse_agtype(record['member_count'])
        project_count = graph.parse_agtype(record['project_count'])
        slug = org_data['slug']
        org_data['relationships'] = build_relationships(
            request.app.url_path_for('get_organization', slug=slug),
            {
                'teams': RelationshipSpec('/teams', team_count),
                'members': RelationshipSpec('/members', member_count),
                'projects': RelationshipSpec('/projects', project_count),
            },
        )
        organizations.append(org_data)
    return organizations


@organizations_router.get(
    '/{slug}', name='get_organization', tags=['Organizations']
)
async def get_organization(
    slug: str,
    request: fastapi.Request,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(org_auth.org_access('organization:read')),
    ],
) -> dict[str, typing.Any]:
    """Retrieve an organization by slug.

    Parameters:
        slug: Organization slug identifier.

    Returns:
        The organization with relationships.

    Raises:
        403: The caller is not a member, or has no
            ``organization:read`` in it.
        404: Organization not found.

    """
    query: typing.LiteralString = (
        'MATCH (o:Organization {{slug: {slug}}})'
        ' OPTIONAL MATCH (t:Team)-[:BELONGS_TO]->(o)'
        ' OPTIONAL MATCH (u:User)-[:MEMBER_OF]->(o)'
        ' WITH o, count(DISTINCT t) AS team_count,'
        '        count(DISTINCT u) AS member_count'
        ' OPTIONAL MATCH (t2:Team)-[:BELONGS_TO]->(o)'
        ' OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(t2)'
        ' WITH o, team_count, member_count,'
        '      count(DISTINCT p) AS project_count'
        ' RETURN o, team_count, member_count, project_count'
    )
    records = await db.execute(
        query,
        {'slug': slug},
        columns=['o', 'team_count', 'member_count', 'project_count'],
    )

    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Organization with slug {slug!r} not found',
        )
    org_data: dict[str, typing.Any] = graph.parse_agtype(records[0]['o'])
    slug = org_data['slug']
    _default_settings(org_data)
    org_data['relationships'] = build_relationships(
        request.app.url_path_for('get_organization', slug=slug),
        {
            'teams': RelationshipSpec(
                '/teams',
                graph.parse_agtype(records[0]['team_count']),
            ),
            'members': RelationshipSpec(
                '/members',
                graph.parse_agtype(records[0]['member_count']),
            ),
            'projects': RelationshipSpec(
                '/projects',
                graph.parse_agtype(records[0]['project_count']),
            ),
        },
    )
    return org_data


async def _rename_history(
    execute: graph.CypherExecute, original_slug: str, org_id: str
) -> list[str]:
    """Return ``previous_slugs`` with ``original_slug`` added.

    Raises:
        HTTPException 404: The organization ``org_id`` does not have
            ``original_slug``.

    """
    records = await execute(
        'MATCH (n:Organization {{id: {org_id}, slug: {original_slug}}})'
        ' RETURN n.previous_slugs AS previous_slugs',
        {'original_slug': original_slug, 'org_id': org_id},
        ['previous_slugs'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Organization with slug {original_slug!r} not found',
        )
    prior_raw = graph.parse_agtype(records[0]['previous_slugs'])
    prior: list[str] = (
        [str(s) for s in typing.cast(list[object], prior_raw)]
        if isinstance(prior_raw, list)
        else []
    )
    if original_slug not in prior:
        prior.append(original_slug)
    return prior


def _keep_stored(
    org_dict: dict[str, typing.Any],
    node: dict[str, typing.Any],
    keep: dict[str, bool],
) -> None:
    """Put the stored value of each setting that ``keep`` marks in
    ``org_dict``, in place of the value of the caller's read."""
    _default_settings(node)
    node['timezone'] = node.get('timezone') or 'UTC'
    node['swarm'] = node.get('swarm') or org_dict['swarm']
    for key, kept in keep.items():
        if kept:
            org_dict[key] = node.get(key)


async def _persist_organization(
    original_slug: str,
    org_id: str,
    org: models.Organization,
    request: fastapi.Request,
    db: graph.Pool,
    *,
    keep_team_id: bool,
    keep_timezone: bool = False,
    keep_swarm: bool = False,
    keep_field_groups: bool = False,
    keep_stage_targets: bool = False,
    keep_initiative_weights: bool = False,
    keep_opslog_ticket_required: bool = False,
    keep_promotion: bool = False,
) -> dict[str, typing.Any]:
    """Execute the Cypher SET + count queries to update an organization.

    Parameters:
        original_slug: The slug that currently identifies the node.
        org_id: The id of the organization the caller read. Every
            match requires it, so a different organization that has
            taken ``original_slug`` since is not changed.
        org: Validated organization model with updated fields.
        db: Graph database connection.
        keep_team_id: Keep the stored ``slack_team_id``. Set for a
            caller who cannot change it, so a write from an older read
            cannot restore a value that an install admin changed.
        keep_timezone: Keep the stored ``timezone``. Set when the patch
            does not change it, so a write from an older read cannot
            restore a time zone that another request changed.
        keep_swarm: Keep the stored ``swarm`` settings, as
            ``keep_timezone`` does.
        keep_field_groups: Keep the stored ``field_groups``, as
            ``keep_timezone`` does.
        keep_stage_targets: Keep the stored ``stage_targets``, as
            ``keep_timezone`` does.
        keep_initiative_weights: Keep the stored ``initiative_weights``,
            as ``keep_timezone`` does.
        keep_opslog_ticket_required: Keep the stored
            ``opslog_ticket_required``, as ``keep_timezone`` does.
        keep_promotion: Keep the stored ``promotion`` policy, as
            ``keep_timezone`` does.

    Returns:
        Organization dict with relationship counts.

    Raises:
        HTTPException 409: Slug rename conflicts with existing org.
        HTTPException 404: Organization vanished between fetch and update.

    """
    # L9: when the slug changes, capture the old one so future lookups
    # can redirect the stale URL. Fetched here as a pre-step (one
    # extra round-trip on the rename path only) so the SET below
    # gets a fully-formed list parameter and we don't have to ask
    # AGE to do list-concat in Cypher (which is finicky).
    previous_slugs: list[str] | None = None
    if org.slug != original_slug:
        previous_slugs = await _rename_history(
            db.execute, original_slug, org_id
        )

    update_query: typing.LiteralString
    if previous_slugs is not None:
        update_query = (
            'MATCH (n:Organization {{id: {org_id}, slug: {original_slug}}})'
            ' SET n.name = {name},'
            ' n.slug = {slug},'
            ' n.description = {description},'
            ' n.icon = {icon},'
            ' n.tag_formats = {tag_formats},'
            ' n.opslog_ticket_required = CASE WHEN'
            ' {keep_opslog_ticket_required} THEN n.opslog_ticket_required'
            ' ELSE {opslog_ticket_required} END,'
            ' n.field_groups = CASE WHEN {keep_field_groups}'
            ' THEN n.field_groups ELSE {field_groups} END,'
            ' n.stage_targets = CASE WHEN {keep_stage_targets}'
            ' THEN n.stage_targets ELSE {stage_targets} END,'
            ' n.initiative_weights = CASE WHEN {keep_initiative_weights}'
            ' THEN n.initiative_weights ELSE {initiative_weights} END,'
            ' n.promotion = CASE WHEN {keep_promotion}'
            ' THEN n.promotion ELSE {promotion} END,'
            ' n.swarm = CASE WHEN {keep_swarm}'
            ' THEN n.swarm ELSE {swarm} END,'
            ' n.timezone = CASE WHEN {keep_timezone}'
            ' THEN n.timezone ELSE {timezone} END,'
            ' n.slack_team_id = CASE WHEN {keep_team_id}'
            ' THEN n.slack_team_id ELSE {slack_team_id} END,'
            ' n.updated_at = {updated_at},'
            ' n.previous_slugs = {previous_slugs}'
            ' RETURN n'
        )
    else:
        update_query = (
            'MATCH (n:Organization {{id: {org_id}, slug: {original_slug}}})'
            ' SET n.name = {name},'
            ' n.slug = {slug},'
            ' n.description = {description},'
            ' n.icon = {icon},'
            ' n.tag_formats = {tag_formats},'
            ' n.opslog_ticket_required = CASE WHEN'
            ' {keep_opslog_ticket_required} THEN n.opslog_ticket_required'
            ' ELSE {opslog_ticket_required} END,'
            ' n.field_groups = CASE WHEN {keep_field_groups}'
            ' THEN n.field_groups ELSE {field_groups} END,'
            ' n.stage_targets = CASE WHEN {keep_stage_targets}'
            ' THEN n.stage_targets ELSE {stage_targets} END,'
            ' n.initiative_weights = CASE WHEN {keep_initiative_weights}'
            ' THEN n.initiative_weights ELSE {initiative_weights} END,'
            ' n.promotion = CASE WHEN {keep_promotion}'
            ' THEN n.promotion ELSE {promotion} END,'
            ' n.swarm = CASE WHEN {keep_swarm}'
            ' THEN n.swarm ELSE {swarm} END,'
            ' n.timezone = CASE WHEN {keep_timezone}'
            ' THEN n.timezone ELSE {timezone} END,'
            ' n.slack_team_id = CASE WHEN {keep_team_id}'
            ' THEN n.slack_team_id ELSE {slack_team_id} END,'
            ' n.updated_at = {updated_at}'
            ' RETURN n'
        )
    props = org.model_dump(mode='json')
    params: dict[str, typing.Any] = {
        'original_slug': original_slug,
        'name': props['name'],
        'slug': props['slug'],
        'description': props.get('description'),
        'icon': props.get('icon'),
        'tag_formats': props.get('tag_formats', []),
        'opslog_ticket_required': props['opslog_ticket_required'],
        'field_groups': props['field_groups'],
        'stage_targets': props['stage_targets'],
        'initiative_weights': props['initiative_weights'],
        'promotion': props['promotion'],
        'swarm': props['swarm'],
        'slack_team_id': props.get('slack_team_id'),
        'timezone': props['timezone'],
        'keep_timezone': keep_timezone,
        'keep_swarm': keep_swarm,
        'keep_field_groups': keep_field_groups,
        'keep_stage_targets': keep_stage_targets,
        'keep_initiative_weights': keep_initiative_weights,
        'keep_opslog_ticket_required': keep_opslog_ticket_required,
        'keep_promotion': keep_promotion,
        'keep_team_id': keep_team_id,
        'updated_at': props['updated_at'],
        'org_id': org_id,
    }
    if previous_slugs is not None:
        params['previous_slugs'] = previous_slugs

    async def rename(
        execute: graph.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> list[dict[str, typing.Any]]:
        # Read the history again under the lock: a rename that
        # committed since the first read changed it. The lookup and
        # the SET match the id too: another organization can have
        # taken ``original_slug`` since, and then nothing changes.
        params['previous_slugs'] = await _rename_history(
            execute, original_slug, org_id
        )
        renamed = await execute(update_query, params)
        if renamed:
            await move_org_prompts(
                execute, conn, org_id, original_slug, org.slug
            )
            await upload_orgs.move(execute, org_id, original_slug, org.slug)
            # A scheduler task calls the API under the slug that it
            # stores (SCH-3). A legacy task has no organization_id yet,
            # so the old slug finds it. The table is not there when
            # imbi-scheduler did not make it.
            with contextlib.suppress(psycopg.errors.UndefinedTable):
                async with conn.transaction():
                    await conn.execute(
                        sql.SQL(
                            'UPDATE {} SET organization = %s'
                            ' WHERE organization_id = %s'
                            ' OR (organization_id IS NULL'
                            ' AND organization = %s)'
                        ).format(
                            sql.Identifier(
                                settings.scheduler_schema(), 'tasks'
                            )
                        ),
                        (org.slug, org_id, original_slug),
                    )
        return renamed

    with conflict_on_unique_violation(
        f'Another organization has the slug {org.slug!r} or the Slack '
        f'team id {org.slack_team_id!r}',
    ):
        if previous_slugs is None:
            records = await db.execute(update_query, params)
        else:
            # The rename and the moves of the prompts and of the
            # references to them are one transaction. The delete lock
            # makes a delete of the organization wait for it.
            records = await db.locked_with_connection(
                relational.organization_delete_lock_key(org_id), rename
            )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Organization with slug {original_slug!r} not found',
        )
    if previous_slugs is not None:
        # The rename is committed: purge before a later step can fail.
        await org_auth.forget_member_cache(original_slug)
    count_query: typing.LiteralString = (
        'MATCH (o:Organization {{slug: {slug}}})'
        ' OPTIONAL MATCH (t:Team)-[:BELONGS_TO]->(o)'
        ' OPTIONAL MATCH (u:User)-[:MEMBER_OF]->(o)'
        ' WITH o, count(DISTINCT t) AS team_count,'
        '        count(DISTINCT u) AS member_count'
        ' OPTIONAL MATCH (t2:Team)-[:BELONGS_TO]->(o)'
        ' OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(t2)'
        ' WITH o, team_count, member_count,'
        '      count(DISTINCT p) AS project_count'
        ' RETURN team_count, member_count, project_count'
    )
    count_records = await db.execute(
        count_query,
        {'slug': org.slug},
        columns=['team_count', 'member_count', 'project_count'],
    )
    counts = count_records[0] if count_records else {}
    org_dict = org.model_dump()
    if previous_slugs is not None and props.get('icon'):
        # upload_orgs.move changed the stored icon to the new slug.
        org_dict['icon'] = props['icon'].replace(
            f'/organizations/{original_slug}/uploads/',
            f'/organizations/{org.slug}/uploads/',
        )
    # The stored values, which can differ from the caller's read.
    stored = graph.parse_agtype(records[0]['n'])
    if isinstance(stored, dict):
        _keep_stored(
            org_dict,
            typing.cast('dict[str, typing.Any]', stored),
            {
                'slack_team_id': keep_team_id,
                'timezone': keep_timezone,
                'swarm': keep_swarm,
                'field_groups': keep_field_groups,
                'stage_targets': keep_stage_targets,
                'initiative_weights': keep_initiative_weights,
                'opslog_ticket_required': keep_opslog_ticket_required,
                'promotion': keep_promotion,
            },
        )
    org_dict['relationships'] = build_relationships(
        request.app.url_path_for('get_organization', slug=org.slug),
        {
            'teams': RelationshipSpec(
                '/teams',
                graph.parse_agtype(counts.get('team_count', 0)),
            ),
            'members': RelationshipSpec(
                '/members',
                graph.parse_agtype(counts.get('member_count', 0)),
            ),
            'projects': RelationshipSpec(
                '/projects',
                graph.parse_agtype(counts.get('project_count', 0)),
            ),
        },
    )
    return org_dict


@organizations_router.patch('/{slug}', tags=['Organizations'])
async def patch_organization(
    slug: str,
    operations: list[json_patch.PatchOperation],
    request: fastapi.Request,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(org_auth.org_access('organization:update')),
    ],
) -> dict[str, typing.Any]:
    """Partially update an organization using JSON Patch (RFC 6902).

    Parameters:
        slug: Organization slug from URL.
        operations: List of JSON Patch operations.

    Returns:
        The updated organization.

    Raises:
        400: Invalid patch, read-only path, or validation error.
        403: The caller is not a member, or has no
            ``organization:update`` in it. Or the caller is not an
            install admin and the patch changes
            ``slack_team_id``, or the caller lacks
            ``release_period:write`` and the patch changes ``timezone``,
            or the caller lacks ``swarm_source:write`` and the patch
            changes ``swarm``, or the caller is not a person with
            ``initiative:weights`` and the patch changes
            ``initiative_weights``.
        404: Organization not found.
        409: Slug rename conflicts with existing organization.
        422: Patch test operation failed.

    """
    results = await db.match(models.Organization, {'slug': slug})
    existing = results[0] if results else None
    if existing is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Organization with slug {slug!r} not found',
        )
    current = existing.model_dump(mode='json')
    current.pop('created_at', None)
    current.pop('updated_at', None)

    patched = json_patch.apply_patch(current, operations)

    try:
        org = models.Organization(**patched)
    except pydantic.ValidationError as e:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Validation error: {e.errors()}',
        ) from e

    _check_slack_team_id(auth, existing.slack_team_id, org.slack_team_id)
    keep_timezone = org.timezone == existing.timezone
    if not keep_timezone and not (
        auth.is_admin
        or permissions.holds('release_period:write', auth.permissions)
    ):
        # The time zone moves the dates of every release period.
        raise fastapi.HTTPException(
            status_code=403,
            detail='Changing the time zone requires release_period:write',
        )
    keep_swarm = org.swarm == existing.swarm
    if not keep_swarm and not (
        auth.is_admin
        or permissions.holds('swarm_source:write', auth.permissions)
    ):
        # The limits of every swarm run of the organization.
        raise fastapi.HTTPException(
            status_code=403,
            detail='Changing the swarm settings requires swarm_source:write',
        )
    keep_initiative_weights = (
        org.initiative_weights == existing.initiative_weights
    )
    if not keep_initiative_weights:
        _check_initiative_weights(auth)
    keep_promotion = org.promotion == existing.promotion
    if not keep_promotion:
        _check_promotion(auth)
    org.created_at = existing.created_at
    org.updated_at = datetime.datetime.now(datetime.UTC)
    return await _persist_organization(
        slug,
        existing.id,
        org,
        request,
        db,
        keep_team_id=not auth.is_admin,
        keep_timezone=keep_timezone,
        keep_swarm=keep_swarm,
        keep_field_groups=org.field_groups == existing.field_groups,
        keep_stage_targets=org.stage_targets == existing.stage_targets,
        keep_initiative_weights=keep_initiative_weights,
        keep_opslog_ticket_required=(
            org.opslog_ticket_required == existing.opslog_ticket_required
        ),
        keep_promotion=keep_promotion,
    )


@organizations_router.get(
    '/{slug}/members', name='list_organization_members', tags=['Organizations']
)
async def list_organization_members(
    slug: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(org_auth.org_access('organization:read')),
    ],
) -> list[OrganizationMember]:
    """List all members of an organization with their roles.

    Parameters:
        slug: Organization slug identifier.

    Returns:
        Members with id, email, display_name, role, and is_active.

    Raises:
        403: The caller is not a member, or has no
            ``organization:read`` in it.
        404: Organization not found.

    """
    query: typing.LiteralString = (
        'MATCH (o:Organization {{slug: {slug}}})'
        ' OPTIONAL MATCH (u:User)-[m:MEMBER_OF]->(o)'
        ' RETURN o, collect({{id: u.id, email: u.email,'
        ' display_name: u.display_name,'
        ' role: m.role,'
        ' is_active: coalesce(u.is_active, false)}}) AS members'
    )
    records = await db.execute(
        query,
        {'slug': slug},
        columns=['o', 'members'],
    )
    if not records or not records[0].get('o'):
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Organization with slug {slug!r} not found'),
        )
    raw_members: typing.Any = graph.parse_agtype(
        records[0].get('members', '[]')
    )
    if isinstance(raw_members, str):
        raw_members = []
    return [
        OrganizationMember.model_validate(m)
        for m in raw_members
        if m.get('email')
    ]


# Rows that block an organization delete, by the name the 409 shows,
# with the condition that makes a row block. The condition has the
# parameters ``org_id`` and ``slug``.
# A table, by schema and name. A schema that only the environment
# gives is a function, called for each delete.
type _Table = tuple[str | abc.Callable[[], str], str]

_OF_ORG: typing.LiteralString = 'organization_id = %(org_id)s'

_ORG_BLOCKING_ROWS: dict[str, tuple[_Table, typing.LiteralString]] = {
    'workflows': (('workflows', 'workflows'), _OF_ORG),
    'workflow trigger bindings': (('workflows', 'trigger_bindings'), _OF_ORG),
    'secret providers': (('secrets', 'providers'), _OF_ORG),
    'identity sources': (('secrets', 'identity_sources'), _OF_ORG),
    'active secret resolutions or unrevoked provider leases': (
        ('secrets', 'resolutions'),
        _OF_ORG + ' AND ' + secret_store.UNSETTLED_RESOLUTION,
    ),
    # A scheduler task of a deleted organization fires forever (SCH-3).
    # Its own delete also removes its leases. A task made before the
    # scheduler-org-backfill has only the slug of its organization.
    'scheduled jobs': (
        (settings.scheduler_schema, 'tasks'),
        '(' + _OF_ORG + ' OR (organization_id IS NULL'
        ' AND organization = %(slug)s))',
    ),
}

# Rows that an organization delete removes. Children come before the
# tables that they refer to with ON DELETE RESTRICT. The other child
# tables of tasks and runs cascade, and so do the nonces of
# resolutions.
_ORG_OWNED_TABLES: tuple[tuple[str, str], ...] = (
    ('swarms', 'project_runs'),
    ('swarms', 'selections'),
    ('swarms', 'runs'),
    ('swarms', 'swarm_files'),
    ('swarms', 'swarm_versions'),
    ('swarms', 'swarms'),
    ('swarms', 'swarm_sources'),
    ('tickets', 'ticket_dependencies'),
    ('tickets', 'ticket_projects'),
    ('tickets', 'tickets'),
    ('tickets', 'ticket_prefixes'),
    ('tickets', 'initiatives'),
    ('tickets', 'merge_checks'),
    ('tickets', 'pm_agents'),
    ('tickets', 'deploy_approvals'),
    ('tickets', 'share_pools'),
    ('tickets', 'ticket_id_sequences'),
    ('workflow_runtime', 'plugin_step_calls'),
    ('workflow_runtime', 'runs'),
    ('ai_runtime', 'ai_model_calls'),
    ('ai_runtime', 'decision_spend'),
    ('secrets', 'grants'),
    ('secrets', 'resolutions'),
)


@organizations_router.delete(
    '/{slug}',
    status_code=204,
    tags=['Organizations'],
    dependencies=[fastapi.Depends(realtime.publishes_permissions)],
)
async def delete_organization(
    slug: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('organization:delete'),
        ),
    ],
) -> None:
    """Delete an empty organization.

    Its memberships, agent tasks, initiatives, swarms and their runs,
    workflow runs, plugin step calls,
    AI model calls, ``workflows/<org>.*`` and ``agents/<org>.*``
    prompts, agent memory, secret grants, and settled secret
    resolutions go with it.
    Its ClickHouse rows stay for ``IMBI_PURGE_GRACE_DAYS``;
    then the ``org-purge`` maintenance operation deletes them. It
    deletes only rows that have the organization ID, in the tables of
    ``imbi.api.org_purge.TABLES`` and ``score_latest_org_data``. A row
    with no organization ID, and a table with no organization column
    (``document_versions``, the release components),
    stay. One exception: in
    ``score_latest_org_data`` it deletes all rows of each project whose
    latest score is of the organization, also the aggregate states of
    that project for other or empty organization IDs. A row that
    arrives after the run that finds no rows of the organization
    stays. The ``orphan-purge`` operation later deletes the rows of
    deleted projects and documents in its tables, also
    ``document_versions``, the release components, and rows with no
    organization ID. It does not delete a row with no project or
    document ID.

    Parameters:
        slug: Organization slug to delete.

    Raises:
        404: Organization not found.
        409: The organization still has nodes that belong to it (teams,
            agents, integrations, ...), secret providers, an
            identity source, workflows, workflow trigger bindings, or
            scheduler tasks.
            Delete them first, so that each delete does its own
            cleanup. An active secret resolution or a provider lease
            that is not revoked also blocks the delete.

    """
    records = await db.execute(
        'MATCH (o:Organization {{slug: {slug}}}) RETURN o.id AS id',
        {'slug': slug},
        ['id'],
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(f'Organization with slug {slug!r} not found'),
        )
    org_id = org_auth.organization_id(
        graph.parse_agtype(records[0]['id']), slug
    )

    async def check_and_delete(
        execute: graph.CypherExecute,
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> str:
        contents = await execute(
            'MATCH (n)-[:BELONGS_TO]->(:Organization {{id: {org_id}}})'
            " WHERE label(n) <> 'Initiative'"
            ' RETURN label(n) AS label, count(n) AS n',
            {'org_id': org_id},
            ['label', 'n'],
        )
        in_use = {
            str(graph.parse_agtype(r['label'])): int(
                graph.parse_agtype(r['n'])
            )
            for r in contents
        }
        for name, (table, condition) in _ORG_BLOCKING_ROWS.items():
            in_use[name] = await _count_org_rows(
                conn, table, condition, org_id, slug
            )
        found = ', '.join(
            f'{name} ({n})' for name, n in sorted(in_use.items()) if n
        )
        if found:
            raise fastapi.HTTPException(
                status_code=409,
                detail=(
                    f'Organization {slug!r} is not empty: {found}. '
                    'Delete these first.'
                ),
            )
        await memory.purge(conn, org_id, '')
        for table in _ORG_OWNED_TABLES:
            await conn.execute(
                sql.SQL('DELETE FROM {} WHERE organization_id = %s').format(
                    sql.Identifier(*table)
                ),
                (org_id,),
            )
        await execute(
            'MATCH (i:Initiative)-[:BELONGS_TO]->'
            '(:Organization {{id: {org_id}}}) DETACH DELETE i RETURN 1 AS ok',
            {'org_id': org_id},
            ['ok'],
        )
        await delete_org_prompts(execute, org_id)
        # Match by id: a rename since the slug lookup must not leave
        # the organization in place or delete a new one with the slug.
        deleted = await execute(
            'MATCH (o:Organization {{id: {org_id}}})'
            ' WITH o, o.slug AS deleted'
            ' DETACH DELETE o RETURN deleted',
            {'org_id': org_id},
            ['deleted'],
        )
        if not deleted:
            raise fastapi.HTTPException(
                status_code=409,
                detail=f'Organization {slug!r} changed during the delete',
            )
        # A writer that read the organization before this delete gets
        # the lock after the commit; the marker makes it stop.
        await relational.mark_organization_deleted(conn, org_id)
        # The slug under the lock: a rename since the lookup changed it.
        return str(graph.parse_agtype(deleted[0]['deleted']))

    # The writers of the relational rows take this lock shared
    # (relational.lock_organization_shared). ponytail: graph writers do
    # not, so a node added during the delete can still be left behind.
    deleted_slug = await db.locked_with_connection(
        relational.organization_delete_lock_key(org_id), check_and_delete
    )
    await org_auth.forget_member_cache(deleted_slug)


async def _count_org_rows(
    conn: psycopg.AsyncConnection[typing.Any],
    table: _Table,
    condition: typing.LiteralString,
    org_id: str,
    slug: str,
) -> int:
    """Count the rows of the organization. A table that is not there
    (imbi-scheduler did not make its table) has no rows."""
    schema, name = table
    if not isinstance(schema, str):
        schema = schema()
    try:
        async with conn.transaction():
            cursor = await conn.execute(
                sql.SQL('SELECT count(*) FROM {} WHERE {}').format(
                    sql.Identifier(schema, name),
                    sql.SQL(condition),
                ),
                {'org_id': org_id, 'slug': slug},
            )
            row = await cursor.fetchone()
    except psycopg.errors.UndefinedTable:
        return 0
    return row[0] if row else 0

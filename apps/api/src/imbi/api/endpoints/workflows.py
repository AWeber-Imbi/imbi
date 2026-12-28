"""Workflow definition endpoints (ADR 0021).

Definitions live in the ``workflows`` Postgres schema. Each save writes
one immutable version and moves ``latest_version``. Activation sets
``active_version``, the only version that triggers run, so a save never
changes what runs.

Activation needs a version with no validation issues, and a caller who
holds every permission that the version's steps need, so a workflow
cannot do more than the person who activated it.

Activation and pause also write the desired trigger bindings; the
reconciler in imbi-workflows syncs the scheduler and the gateway.

Every route needs the caller to be a member of the organization
(``MEMBER_OF``): see :mod:`imbi.api.auth.organizations`.
"""

import asyncio
import dataclasses
import datetime
import functools
import logging
import re
import typing
import uuid
from collections import abc

import fastapi
import psycopg
import pydantic
import slugify

from imbi.api import secret_broker, swarms, teams, workflows
from imbi.api import tags as org_tags
from imbi.api.auth import autonomous, organizations, permissions
from imbi.api.endpoints import prompts
from imbi.api.endpoints import secret_broker as secrets_api
from imbi.api.endpoints._helpers import conflict_on_unique_violation
from imbi.api.llm import prompted
from imbi.api.llm.dependencies import InjectAnthropicClient
from imbi.api.workflows import manual
from imbi.common import graph, lifespan
from imbi.common.auth import permissions as common_permissions
from imbi.common.llm import AnthropicClient
from imbi.common.prompts import resolve as prompt_resolve
from imbi.common.prompts import system as system_prompts
from imbi.common.workflows import graph as wf
from imbi.common.workflows import (
    history,
    registry,
    script_runner,
    validation,
)
from imbi.common.workflows.registry import agent as agent_step
from imbi.common.workflows.registry import (
    create_ticket,
    deployment_recorded,
    model_decision,
    release_recorded,
    slack_message,
    slack_reaction,
    ticket_commented,
    ticket_fields_changed,
    ticket_labels_changed,
    ticket_state_changed,
    update_ticket,
)
from imbi.common.workflows.registry import http as http_step
from imbi.common.workflows.registry import llm_call as llm_call_step
from imbi.common.workflows.registry import run_swarm as run_swarm_step
from imbi.common.workflows.registry import run_workflow as run_workflow_step
from imbi.common.workflows.registry import script as script_step

LOGGER = logging.getLogger(__name__)

OrgId = organizations.MemberOrgId

Status = typing.Literal['draft', 'active', 'paused']

#: Trigger types that get a binding: a scheduler task, a gateway rule,
#: or (``ticket_state_changed``, ``ticket_commented``,
#: ``ticket_fields_changed``, ``ticket_labels_changed``,
#: ``deployment_recorded``, ``release_recorded``) only the binding,
#: which imbi-api reads when a ticket changes, a deployment finishes,
#: or a library is released. imbi-slackbot reads ``slack_message`` and
#: ``slack_reaction``.
BOUND_TRIGGERS = (
    'schedule',
    'webhook',
    ticket_state_changed.TYPE,
    ticket_commented.TYPE,
    ticket_fields_changed.TYPE,
    ticket_labels_changed.TYPE,
    deployment_recorded.TYPE,
    release_recorded.TYPE,
    slack_message.TYPE,
    slack_reaction.TYPE,
)


# --- Schemas -----------------------------------------------------------


class WorkflowVersion(pydantic.BaseModel):
    version: int
    graph: wf.Graph
    settings: wf.Settings
    validation: wf.ValidationResult
    created_by: str
    created_at: datetime.datetime


class WorkflowSummary(pydantic.BaseModel):
    #: The ID that a Secret Grant names.
    id: uuid.UUID
    slug: str
    name: str
    description: str
    owner_team_slug: str | None = pydantic.Field(
        description='None when the owner team was deleted.'
    )
    owner_team_name: str | None = pydantic.Field(
        description='None when the owner team was deleted.'
    )
    #: The org tags that label the workflow. A deleted tag is left out.
    tags: list[org_tags.TagRef] = []
    status: Status
    latest_version: int
    active_version: int | None
    #: The trigger types of the latest version.
    trigger_types: list[str]
    #: The trigger types of the active version. A run starts this one.
    active_trigger_types: list[str]
    #: The agents that the agent steps of the latest version use.
    agent_ids: list[str] = []
    #: The email of the user that made the workflow.
    created_by: str
    created_at: datetime.datetime
    updated_at: datetime.datetime
    #: From ClickHouse ``workflow_runs``. ``None`` when ClickHouse is
    #: not available.
    runs_30d: int | None = None
    last_run_at: datetime.datetime | None = None
    last_run_status: str | None = None
    #: Whether the caller starred the workflow. Set only by the list.
    starred: bool = False


class TriggerBinding(pydantic.BaseModel):
    """The scheduler task or gateway rule of a trigger (ADR 0021).

    The reconciler in imbi-workflows syncs it after each activation and
    pause, and on a schedule. A trigger whose binding is not ``synced``
    does not start runs.
    """

    node_id: str
    type: str
    enabled: bool
    sync_state: typing.Literal['pending', 'synced', 'failed']
    error: str | None
    target_id: str | None
    synced_at: datetime.datetime | None


class Workflow(WorkflowSummary):
    activated_by: str | None
    activated_at: datetime.datetime | None
    bindings: list[TriggerBinding]
    #: The latest version.
    version: WorkflowVersion


class WorkflowSave(pydantic.BaseModel):
    """A workflow save. A model writes the description."""

    name: str = pydantic.Field(min_length=1)
    owner_team_slug: str = pydantic.Field(min_length=1)
    tags: list[str] = pydantic.Field(
        default=[], description='Tag slugs. Must already exist in the org.'
    )
    graph: wf.Graph = pydantic.Field(default_factory=wf.Graph)
    settings: wf.Settings = pydantic.Field(default_factory=wf.Settings)


class WorkflowCreate(WorkflowSave):
    slug: str | None = pydantic.Field(
        default=None,
        pattern=r'^[a-z0-9]+(-[a-z0-9]+)*$',
        description='Defaults to a slug of the name.',
    )


class WorkflowValidate(pydantic.BaseModel):
    graph: wf.Graph
    settings: wf.Settings = pydantic.Field(default_factory=wf.Settings)


class WorkflowActivate(pydantic.BaseModel):
    version: int | None = pydantic.Field(
        default=None, gt=0, description='Defaults to the latest version.'
    )


class StepType(pydantic.BaseModel):
    type: str
    category: typing.Literal['trigger', 'logic', 'action']
    label: str
    description: str
    trigger: bool
    ports: list[str] | None = pydantic.Field(
        description='None: one port per entry of params.branches.'
    )
    params_schema: dict[str, typing.Any]
    output_schema: dict[str, typing.Any]
    sample_output: dict[str, typing.Any]
    side_effect: bool
    idempotent: bool
    timeout_seconds: int | None
    retries: int
    raw_params: list[str] = pydantic.Field(
        default=[],
        description='Params that are never templates, such as the code '
        'of a script.',
    )
    plugin: str | None = pydantic.Field(
        default=None,
        description='The slug of the plugin that gives this type (ADR '
        '0032), else null.',
    )
    icon: str | None = pydantic.Field(
        default=None, description='The icon of the plugin.'
    )


# --- Helpers -----------------------------------------------------------


async def _team_id(db: graph.Graph, org_id: str, team_slug: str) -> str:
    found = await teams.ids_by_slug(db, org_id, [team_slug])
    if team_slug not in found:
        raise fastapi.HTTPException(
            status_code=422,
            detail=f'Team {team_slug!r} is not in the organization',
        )
    return found[team_slug]


async def _teams(
    db: graph.Graph, org_id: str, rows: list[workflows.Row]
) -> dict[str, dict[str, str]]:
    ids = sorted({str(r['owner_team_id']) for r in rows})
    return await teams.by_id(db, org_id, ids)


async def _tags(
    db: graph.Graph, org_id: str, rows: list[workflows.Row]
) -> dict[str, dict[str, typing.Any]]:
    """Return ``{id: tag}`` for the tags of the rows."""
    ids = [t for r in rows for t in r['tag_ids']]
    return await org_tags.by_id(db, org_id, ids)


#: For each kind of resource that a step names by id: the ids in
#: ``ids`` that are in the organization.
_ORG_RESOURCE_QUERIES: dict[str, typing.LiteralString] = {
    'project': """
MATCH (r:Project)-[:OWNED_BY]->(:Team)-[:BELONGS_TO]->
      (:Organization {{id: {org}}})
WHERE r.id IN {ids}
RETURN DISTINCT r.id AS id
""",
    'webhook': """
MATCH (r:Webhook)-[:BELONGS_TO]->(:Organization {{id: {org}}})
WHERE r.id IN {ids}
RETURN r.id AS id
""",
    'team': """
MATCH (r:Team)-[:BELONGS_TO]->(:Organization {{id: {org}}})
WHERE r.id IN {ids}
RETURN r.id AS id
""",
    'user': """
MATCH (r:User)-[:MEMBER_OF]->(:Organization {{id: {org}}})
WHERE r.id IN {ids}
RETURN r.id AS id
""",
    'agent': """
MATCH (r:Agent)-[:BELONGS_TO]->(:Organization {{id: {org}}})
WHERE r.id IN {ids}
RETURN r.id AS id
""",
}

#: A resource id param may be one plain reference to a run-time value:
#: ``trigger`` or a node key, then one or more attribute names. No
#: filters, calls, literals, or other text, so it cannot hide a literal
#: id from the organization check.
_PLAIN_REFERENCE = re.compile(
    r'\{\{\s*[a-z][a-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+\s*\}\}'
)

#: Jinja delimiters. A value with none of them renders to itself.
_TEMPLATE_MARKERS = ('{{', '{%', '{#')

#: Resource kinds that must be a literal id: activation binds a webhook
#: before any run, and the Agents delete lock reads the agent ids in
#: the graph. The project of an agent step can be a reference, such as
#: the output of an earlier step.
_LITERAL_ONLY = frozenset({'webhook', 'agent'})


def _resource_ids(
    wf_graph: wf.Graph,
) -> tuple[dict[str, list[tuple[str, str]]], list[tuple[str, str, bool]]]:
    """Return the literal resource ids in step params, and bad templates.

    The ids are by kind, each entry (node id, resource id). A plain
    reference is left out: the engine checks its value when the step
    runs. Any other template is returned as (node id, kind, literal
    only), because it could render to an id from another organization.
    """
    found: dict[str, list[tuple[str, str]]] = {}
    invalid: list[tuple[str, str, bool]] = []

    def add(
        kind: str, node_id: str, value: typing.Any, literal: bool = False
    ) -> None:
        if not isinstance(value, str) or not value:
            return
        literal = literal or kind in _LITERAL_ONLY
        if not any(m in value for m in _TEMPLATE_MARKERS):
            found.setdefault(kind, []).append((node_id, value))
        elif literal or not _PLAIN_REFERENCE.fullmatch(value):
            invalid.append((node_id, kind, literal))

    for node in wf_graph.nodes:
        params = node.params
        if node.type in ('deploy', 'rollback', 'release', 'search_logs'):
            add('project', node.id, params.get('project_id'))
        elif node.type == 'webhook':
            add('webhook', node.id, params.get('webhook_id'))
        elif node.type in (deployment_recorded.TYPE, release_recorded.TYPE):
            # A trigger's project filter cannot be a template.
            for project_id in _listed(params.get('projects')):
                add('project', node.id, project_id, literal=True)
        elif node.type in ('agent', ticket_state_changed.TYPE):
            # A trigger's agent filter cannot be a template.
            add(
                'agent',
                node.id,
                params.get('agent_id'),
                literal=node.type == ticket_state_changed.TYPE,
            )
            if node.type == 'agent':
                add('project', node.id, params.get('project_id'))
        else:
            for kind, value in _step_ids(node.type, params):
                add(kind, node.id, value)
    return found, invalid


def _listed(value: typing.Any) -> list[typing.Any]:
    """Return ``value`` when it is a list, else nothing: a value that
    is not a list is an ``invalid_param`` issue already."""
    if not isinstance(value, list):
        return []
    return list(typing.cast(abc.Iterable[typing.Any], value))


def _step_ids(
    step_type: str, params: dict[str, typing.Any]
) -> list[tuple[str, typing.Any]]:
    """Return the ``(kind, id)`` of the resources of an
    update_ticket, create_ticket, or email step."""
    if step_type == create_ticket.STEP.type:
        return [
            ('agent', params.get('agent_id')),
            ('project', params.get('project')),
        ]
    if step_type == update_ticket.STEP.type:
        return [('agent', _hand_off_agent(params))]
    if step_type == 'email':
        return _email_recipients(params.get('to'))
    return []


def _hand_off_agent(params: dict[str, typing.Any]) -> typing.Any:
    """Return the agent of the hand-off of an update_ticket step."""
    hand_off: typing.Any = params.get('hand_off')
    if not isinstance(hand_off, dict):
        return None
    return typing.cast(dict[str, typing.Any], hand_off).get('agent_id')


def _email_recipients(raw: typing.Any) -> list[tuple[str, typing.Any]]:
    """Return the ``(kind, id)`` of each user and team recipient of an
    email step."""
    if not isinstance(raw, list):
        return []
    found: list[tuple[str, typing.Any]] = []
    for recipient in typing.cast(abc.Iterable[typing.Any], raw):
        if isinstance(recipient, dict):
            item = typing.cast(dict[str, typing.Any], recipient)
            if item.get('kind') in ('user', 'team'):
                found.append((str(item['kind']), item.get('id')))
    return found


async def _validate(
    db: graph.Graph,
    org_id: str,
    wf_graph: wf.Graph,
    settings: wf.Settings,
) -> wf.ValidationResult:
    """Return the issues of a graph, with the checks that need the org.

    A literal id in step params must name a resource in the org: a
    project, a gateway Webhook, a team, an agent, or a user who is a
    member. The model of a ``model_decision`` step must be an enabled
    decision model of the org (:func:`_check_decision_models`).
    One graph query runs for each kind of resource.
    """
    result = validation.validate(wf_graph, settings)
    if any(i.code in validation.LIMIT_CODES for i in result.issues):
        return result
    found, invalid = _resource_ids(wf_graph)
    for node_id, kind, literal in invalid:
        result.issues.append(
            wf.ValidationIssue(
                severity='error',
                code='invalid_reference',
                message=(
                    f'The {kind} id must be a literal id'
                    if literal
                    else f'The {kind} id must be a literal id or one '
                    'reference such as {{ trigger.project }}'
                ),
                node_id=node_id,
            )
        )
    _check_trigger_project(wf_graph, result)
    for kind, refs in found.items():
        records = await db.execute(
            _ORG_RESOURCE_QUERIES[kind],
            {'org': org_id, 'ids': sorted({value for _, value in refs})},
            ['id'],
        )
        known = {str(graph.parse_agtype(r['id'])) for r in records}
        for node_id, value in refs:
            if value not in known:
                result.issues.append(
                    wf.ValidationIssue(
                        severity='error',
                        code='resource_not_in_organization',
                        message=f'No {kind} {value!r} in the organization',
                        node_id=node_id,
                    )
                )
    await _check_decision_models(db, org_id, wf_graph, result)
    return result


#: The models of the org whose id or slug is in ``names``.
_DECISION_MODELS_QUERY: typing.LiteralString = """
MATCH (m:AIModel)-[:BELONGS_TO]->(:Organization {{id: {org}}})
WHERE m.id IN {names} OR m.slug IN {names}
RETURN m.id AS id, m.slug AS slug, m.enabled AS enabled,
       m.model_type AS model_type
"""


async def _check_decision_models(
    db: graph.Graph,
    org_id: str,
    wf_graph: wf.Graph,
    result: wf.ValidationResult,
) -> None:
    """Report each ``model_decision`` step whose model would fail.

    The step names its model by id or slug, as the executor resolves
    it. A model that is missing, disabled, or not a decision model
    fails every run at the step with ``model_unavailable``. A templated
    ``model_id`` is only known at run time and is not checked.
    """
    refs = [
        (node.id, str(node.params['model_id']))
        for node in wf_graph.nodes
        if node.type == model_decision.STEP.type
        and isinstance(node.params.get('model_id'), str)
        and node.params['model_id']
        and not any(m in node.params['model_id'] for m in _TEMPLATE_MARKERS)
    ]
    if not refs:
        return
    records = await db.execute(
        _DECISION_MODELS_QUERY,
        {'org': org_id, 'names': sorted({name for _, name in refs})},
        ['id', 'slug', 'enabled', 'model_type'],
    )
    found: dict[str, dict[str, typing.Any]] = {}
    for record in records:
        row = {k: graph.parse_agtype(v) for k, v in record.items()}
        found[str(row['id'])] = row
        found[str(row['slug'])] = row
    for node_id, name in refs:
        model = found.get(name)
        if model is None:
            code, message = (
                'model_not_found',
                f'No AI model {name!r} in the organization',
            )
        elif model['enabled'] is False:
            code, message = (
                'model_disabled',
                f'AI model {name!r} is disabled',
            )
        elif model['model_type'] != 'decision':
            code, message = (
                'model_not_decision',
                f'AI model {name!r} is not a decision model',
            )
        else:
            continue
        result.issues.append(
            wf.ValidationIssue(
                severity='error', code=code, message=message, node_id=node_id
            )
        )


def _check_trigger_project(
    wf_graph: wf.Graph, result: wf.ValidationResult
) -> None:
    """An agent or run swarm step that takes the webhook's project needs
    every trigger to be a webhook: other runs have no project.
    """
    if all(
        n.type == 'webhook'
        for n in wf_graph.nodes
        if (step := registry.get(n.type)) and step.trigger
    ):
        return
    for node in wf_graph.nodes:
        if (
            node.type == 'agent'
            and node.params.get('project_id') == agent_step.TRIGGER_PROJECT
        ) or (
            node.type == run_swarm_step.STEP.type
            and node.params.get('target', 'project_ids') == 'project_ids'
            and run_swarm_step.TRIGGER_PROJECT
            in _listed(node.params.get('project_ids'))
        ):
            result.issues.append(
                wf.ValidationIssue(
                    severity='error',
                    code='trigger_project_needs_webhook',
                    message='Only a webhook trigger has a project. '
                    'Remove the other triggers or choose a project.',
                    node_id=node.id,
                )
            )


async def _run_workflow_problem(
    db: graph.Graph,
    store: workflows.WorkflowStore,
    org_id: str,
    slug: str,
    node: wf.Node,
    activator: str,
    is_admin: bool,
) -> tuple[str, str] | None:
    """Return the code and message of what is wrong with the target of
    a ``run_workflow`` step, or ``None``. ``who`` applies to
    ``activator``, as it does at run time to ``activated_by``.

    Return ``None`` for a step whose params are not valid: validation
    already reports them as an issue of the step.
    """
    try:
        params = run_workflow_step.Params.model_validate(node.params)
    except pydantic.ValidationError:
        return None
    target_slug = params.workflow
    if target_slug == slug:
        return 'workflow_is_self', 'A workflow cannot start itself'
    target = await store.get(org_id, target_slug)
    if target is None:
        return 'workflow_not_found', f'No workflow {target_slug!r}'
    if target['status'] != 'active' or target['active_graph'] is None:
        return (
            'workflow_not_active',
            f'Workflow {target_slug!r} is not active',
        )
    try:
        trigger = manual.manual_trigger(
            wf.Graph.model_validate(target['active_graph']),
            params.trigger,
        )
        await manual.check_who(
            db,
            trigger,
            target['owner_team_id'],
            activator,
            is_admin,
        )
    except manual.Refused as error:
        return error.code, f'Workflow {target_slug!r}: {error}'
    declared = {str(i['name']) for i in trigger.params.get('inputs', [])}
    if declared != set(params.inputs):
        return (
            'invalid_inputs',
            f'Workflow {target_slug!r} takes the inputs '
            f'{sorted(declared)}, not {sorted(params.inputs)}',
        )
    return None


async def _run_swarm_problem(
    swarm_store: swarms.SwarmStore, org_id: str, node: wf.Node
) -> tuple[str, str] | None:
    """Return the code and message of what is wrong with the swarm of a
    ``run_swarm`` step, or ``None``. The step's permissions check that
    the caller can start it."""
    try:
        params = run_swarm_step.Params.model_validate(node.params)
    except pydantic.ValidationError:
        return None
    swarm = await swarm_store.get(org_id, params.swarm)
    if swarm is None:
        return 'swarm_not_found', f'No swarm {params.swarm!r}'
    if swarm['active_version'] is None:
        return (
            'swarm_not_active',
            f'Swarm {params.swarm!r} has no active version',
        )
    return None


async def _check_run_workflow_steps(
    db: graph.Graph,
    store: workflows.WorkflowStore,
    swarm_store: swarms.SwarmStore,
    org_id: str,
    slug: str,
    wf_graph: wf.Graph,
    activator: str,
    is_admin: bool,
) -> list[wf.ValidationIssue]:
    """Return an issue for each ``run_workflow`` step whose target
    ``activator`` cannot activate the workflow with.

    The target must exist, be active, and not be the workflow itself.
    Its manual trigger must be the only one or the one the step names,
    its ``who`` must include ``activator``, and its inputs must be the
    names in the step's ``inputs``. The swarm of a ``run_swarm`` step
    must be in the organization and have an active version.
    """
    issues: list[wf.ValidationIssue] = []
    for node in wf_graph.nodes:
        if node.type == run_workflow_step.STEP.type:
            problem = await _run_workflow_problem(
                db, store, org_id, slug, node, activator, is_admin
            )
        elif node.type == run_swarm_step.STEP.type:
            problem = await _run_swarm_problem(swarm_store, org_id, node)
        else:
            continue
        if problem is not None:
            issues.append(
                wf.ValidationIssue(
                    severity='error',
                    code=problem[0],
                    message=problem[1],
                    node_id=node.id,
                )
            )
    return issues


_LLM_CALL_MODEL_QUERY: typing.LiteralString = """
MATCH (m:AIModel {{slug: {slug}}})
      -[:BELONGS_TO]->(:Organization {{id: {org_id}}})
RETURN m.supports_structured_output AS structured, m.kind AS kind,
       m.access_scope AS access_scope
"""


def _llm_call_ref(org_slug: str, slug: str, key: str) -> str:
    """The CMS prompt of the LLM Call node ``key`` of a workflow."""
    return f'{prompts.WORKFLOWS_NAMESPACE}/{org_slug}.{slug}.{key}'


#: The lowest ``timeout_seconds`` of an LLM Call node. A step that times
#: out is retried with a new key, so its timeout must outlast the API's
#: stale limit of one model call, or a retry can pay for a second call.
MIN_LLM_CALL_TIMEOUT = int(prompts.STALE_AFTER) + 10


async def _check_llm_call(
    db: graph.Graph,
    org_id: str,
    org_slug: str,
    slug: str,
    wf_graph: wf.Graph,
    auth: permissions.AuthContext,
    owner_team_id: str,
) -> None:
    """Check each LLM Call node and its prompt.

    The model is a model of the organization ``org_id``.

    The node timeout is at least :data:`MIN_LLM_CALL_TIMEOUT`. The
    prompt is the node's own (see :func:`_llm_call_ref`) and is
    generative, the pinned version exists, its model is a chat model, and
    with ``output_fields`` the model supports structured output. Invalid
    params are left to the validation issues of the version.

    A ``restricted`` model must allow the owner team, because the
    workflows service runs the step for that team (#782). The caller
    must also be a member of an allowed team, unless an admin.

    Raises:
        403: ``model_not_allowed``: a restricted model does not allow
            the caller or the owner team.
        422: A check fails.

    """
    for node in wf_graph.nodes:
        if node.type != llm_call_step.STEP.type:
            continue
        if (
            node.timeout_seconds is not None
            and node.timeout_seconds < MIN_LLM_CALL_TIMEOUT
        ):
            raise _llm_call_error(
                node,
                f'the timeout must be at least {MIN_LLM_CALL_TIMEOUT} '
                'seconds, so that a retry does not make a second model call',
            )
        try:
            params = llm_call_step.Params.model_validate(node.params)
        except pydantic.ValidationError:
            continue
        ref = _llm_call_ref(org_slug, slug, node.key)
        if params.prompt_ref != ref:
            raise _llm_call_error(node, f'the prompt must be {ref!r}')
        try:
            prompt, version, _ = await prompt_resolve.resolve(
                db, f'{ref}@{params.prompt_version}', org_id=org_id
            )
        except prompt_resolve.PromptError as e:
            raise _llm_call_error(node, str(e)) from e
        if prompt.kind != 'generative':
            raise _llm_call_error(node, 'the prompt must be generative')
        records = await db.execute(
            _LLM_CALL_MODEL_QUERY,
            {'slug': version.model or '', 'org_id': org_id},
            ['structured', 'kind', 'access_scope'],
        )
        # The run refuses a model that is not in the organization's
        # catalog, so the save refuses it too.
        if version.model and not records:
            raise _llm_call_error(
                node, f'the model {version.model!r} is not in the catalog'
            )
        model = (
            {k: graph.parse_agtype(v) for k, v in records[0].items()}
            if records
            else {}
        )
        # The run sends chat requests only (see prompts._run_generative).
        if (model.get('kind') or 'chat') != 'chat':
            raise _llm_call_error(
                node,
                f'the model {version.model!r} is a completion model; '
                'choose a chat model',
            )
        if params.output_fields and model.get('structured') is not True:
            raise _llm_call_error(
                node,
                f'the model {version.model!r} does not support structured '
                'output; remove the output fields or choose another model',
            )
        if model.get('access_scope') == 'restricted':
            await _check_model_teams(
                db, auth, org_id, version.model or '', owner_team_id, node
            )


async def _check_model_teams(
    db: graph.Graph,
    auth: permissions.AuthContext,
    org_id: str,
    model: str,
    owner_team_id: str,
    node: wf.Node,
) -> None:
    """Refuse a restricted model that the caller or the owner team
    may not use."""
    message = (
        f'Step {node.key!r}: the model {model!r} is restricted to teams '
        'that do not include you or the owner team'
    )
    if auth.is_admin:
        email = None
    elif auth.user is None:
        raise prompt_resolve.ModelNotAllowed(message)
    else:
        email = auth.user.email
    await prompt_resolve.check_model_teams(
        db,
        model,
        message,
        org_ids=[org_id],
        email=email,
        team_id=owner_team_id,
    )


def _llm_call_error(node: wf.Node, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=422, detail=f'Step {node.key!r}: {message}'
    )


def _llm_call_keys(wf_graph: dict[str, typing.Any]) -> set[str]:
    """The keys of the LLM Call nodes of a stored graph."""
    return {
        str(n['key'])
        for n in wf_graph.get('nodes', [])
        if n.get('type') == llm_call_step.STEP.type
    }


async def _require_org_slug(
    db: graph.Graph,
    conn: psycopg.AsyncConnection[typing.Any],
    org_id: str,
    org_slug: str,
) -> None:
    """Raise 409 when the organization no longer has ``org_slug``.

    The store calls this under the shared lock on the organization. A
    rename that committed after :func:`_check_llm_call` changed the
    prompt references that it checked, so the write must not commit.
    The check runs on ``conn``, the connection of the store, so that it
    does not wait for a graph pool connection while it holds the lock.
    """
    # The workflows pool does not put AGE on the search path.
    await conn.execute('SET LOCAL search_path = ag_catalog, "$user", public')
    if not await db.execute(
        'MATCH (o:Organization {{id: {org_id}, slug: {org_slug}}})'
        ' RETURN o.id AS id',
        {'org_id': org_id, 'org_slug': org_slug},
        ['id'],
        conn=conn,
    ):
        raise fastapi.HTTPException(
            status_code=409,
            detail={
                'error': 'conflict',
                'message': f'Organization {org_slug!r} was renamed during '
                'the save; read the workflow again and retry',
            },
        )


async def _archive_prompts(
    db: graph.Graph,
    conn: psycopg.AsyncConnection[typing.Any],
    org_slug: str,
    slug: str,
    keys: abc.Iterable[str],
) -> None:
    """Archive the prompts of the workflow, except those of ``keys``
    (plan D8).

    The archive runs on ``conn``, in the transaction of the workflow
    write, so it commits or rolls back with that write. All prompts of
    the workflow are checked, not only the removed nodes, so the next
    save or delete archives what an earlier one left.

    """
    # The workflows pool does not put AGE on the search path.
    await conn.execute('SET LOCAL search_path = ag_catalog, "$user", public')
    prefix = f'{org_slug}.{slug}.'
    await prompts.archive_prompts_except(
        functools.partial(db.execute, conn=conn),
        prompts.WORKFLOWS_NAMESPACE,
        prefix,
        [prefix + key for key in keys],
    )


def _version(row: workflows.Row) -> dict[str, typing.Any]:
    return {
        'version': row['version'],
        'graph': row['graph'],
        'settings': row['settings'],
        'validation': row['validation'],
        'created_by': row['created_by'],
        'created_at': row['created_at'],
    }


def _trigger_types(wf_graph: dict[str, typing.Any]) -> list[str]:
    found: list[str] = []
    for node in wf_graph.get('nodes', []):
        step = registry.get(node.get('type'))
        if step is not None and step.trigger and step.type not in found:
            found.append(step.type)
    return found


def _workflow(
    row: workflows.Row,
    team_map: dict[str, dict[str, str]],
    tag_map: dict[str, dict[str, typing.Any]],
) -> dict[str, typing.Any]:
    team = team_map.get(row['owner_team_id'], {})
    return {
        **row,
        'owner_team_slug': team.get('slug'),
        'owner_team_name': team.get('name'),
        'tags': sorted(
            (tag_map[t] for t in row['tag_ids'] if t in tag_map),
            key=lambda t: t['slug'],
        ),
        'trigger_types': _trigger_types(row['graph']),
        'active_trigger_types': _trigger_types(row['active_graph'] or {}),
        'agent_ids': workflows.agent_ids(row['graph']),
        'version': _version(
            {
                **row,
                'version': row['latest_version'],
                'created_by': row['version_created_by'],
                'created_at': row['version_created_at'],
            }
        ),
    }


async def _get(
    store: workflows.WorkflowStore,
    db: graph.Graph,
    org_id: str,
    slug: str,
) -> dict[str, typing.Any]:
    row = await store.get(org_id, slug)
    if row is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Workflow {slug!r} not found'
        )
    team_map, tag_map, bindings = await asyncio.gather(
        _teams(db, org_id, [row]),
        _tags(db, org_id, [row]),
        store.bindings(row['id']),
    )
    return {**_workflow(row, team_map, tag_map), 'bindings': bindings}


async def _definition(
    db: graph.Graph,
    org_id: str,
    org_slug: str,
    data: WorkflowSave,
    auth: permissions.AuthContext,
) -> workflows.Definition:
    """Validate a save. A graph over the size limits is refused.

    Raises:
        422: The graph is too large, or the team or a tag is not in
            the org.

    """
    result = await _validate(db, org_id, data.graph, data.settings)
    limits = [i for i in result.issues if i.code in validation.LIMIT_CODES]
    if limits:
        raise fastapi.HTTPException(
            status_code=422, detail=[i.model_dump() for i in limits]
        )
    owner_team_id, tag_ids = await asyncio.gather(
        _team_id(db, org_id, data.owner_team_slug),
        org_tags.require_ids(db, org_slug, data.tags),
    )
    return workflows.Definition(
        name=data.name,
        description='',
        owner_team_id=owner_team_id,
        tag_ids=list(tag_ids.values()),
        graph=data.graph.model_dump(mode='json'),
        settings=data.settings.model_dump(mode='json'),
        validation=result.model_dump(mode='json'),
        author=auth.principal_name,
    )


_AGENT_NAMES_QUERY: typing.LiteralString = """
MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
WHERE a.id IN {ids}
RETURN a.id AS id, a.name AS name
"""


def _outline(
    name: str, wf_graph: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """Return the parts of a workflow that its description reads.

    The layout and the step params are not in it (a step keeps its
    agent), so a save that only moves steps keeps the description.
    """
    keys = {n['id']: n['key'] for n in wf_graph.get('nodes', [])}
    steps: list[dict[str, typing.Any]] = []
    for node in wf_graph.get('nodes', []):
        step = registry.get(node['type'])
        outline = {
            'key': node['key'],
            'title': node['title'],
            'type': step.label if step else node['type'],
        }
        # An agent step, or a trigger that filters on an agent. A
        # value that is not a string is a validation issue, not an agent.
        agent_id = node.get('params', {}).get('agent_id')
        if isinstance(agent_id, str) and agent_id:
            outline['agent'] = agent_id
        steps.append(outline)
    return {
        'name': name,
        'steps': steps,
        'connections': [
            f'{keys.get(e["source"])}:{e["port"]} -> {keys.get(e["target"])}'
            for e in wf_graph.get('edges', [])
        ],
    }


async def _describe(
    db: graph.Graph,
    anthropic: AnthropicClient,
    org_id: str,
    org_slug: str,
    outline: dict[str, typing.Any],
    current: str,
    auth: permissions.AuthContext,
) -> str:
    """Write a description of the workflow with the
    ``imbi-api/workflow-description`` prompt. Agent ids are sent as agent
    names. ``current`` is kept when the workflow has no steps or no model
    answers.
    """
    if not outline['steps'] or not anthropic.available:
        return current
    ids = [s['agent'] for s in outline['steps'] if s.get('agent')]
    names: dict[str, str] = {}
    if ids:
        rows = await db.execute(
            _AGENT_NAMES_QUERY,
            {'org_slug': org_slug, 'ids': ids},
            ['id', 'name'],
        )
        names = {
            graph.parse_agtype(r['id']): graph.parse_agtype(r['name'])
            for r in rows
        }
    sent = {
        **outline,
        'steps': [
            {**s, 'agent': names.get(s['agent'], s['agent'])}
            if 'agent' in s
            else s
            for s in outline['steps']
        ],
    }
    return await prompted.describe(
        db,
        anthropic,
        system_prompts.WORKFLOW_DESCRIPTION,
        sent,
        current,
        auth,
        org_id=org_id,
    )


# --- Endpoints ---------------------------------------------------------

workflows_router = fastapi.APIRouter(
    tags=['Workflows'],
)

step_types_router = fastapi.APIRouter(
    tags=['Workflows'],
)


ReadAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('workflow:read')),
]
CreateAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('workflow:create')),
]
WriteAuth = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission('workflow:write')),
]


@step_types_router.get('/', response_model=list[StepType])
async def list_step_types(
    _: ReadAuth,
) -> list[dict[str, typing.Any]]:
    """Return the step types that a workflow can use."""
    return [step.describe() for step in registry.all_types().values()]


_AGENT_ID_QUERY: typing.LiteralString = """
MATCH (a:Agent)-[:BELONGS_TO]->(:Organization {{id: {org}}})
WHERE a.id = {ref} OR a.slug = {ref}
RETURN a.id AS id
"""


async def _agent_id(
    db: graph.Graph, org_id: str, ref: str | None
) -> str | None:
    """Return the id of the org's agent with the id or slug ``ref``."""
    if ref is None:
        return None
    records = await db.execute(
        _AGENT_ID_QUERY, {'org': org_id, 'ref': ref}, ['id']
    )
    if not records:
        return None
    return str(graph.parse_agtype(records[0]['id']))


@workflows_router.get('/', response_model=list[WorkflowSummary])
async def list_workflows(
    org_id: OrgId,
    db: graph.Pool,
    store: workflows.Store,
    auth: ReadAuth,
    agent: typing.Annotated[
        str | None,
        fastapi.Query(
            min_length=1,
            description='An agent id or slug. Returns only the workflows '
            'whose active version has an agent step that uses the agent. '
            'Paused workflows are included.',
        ),
    ] = None,
) -> list[dict[str, typing.Any]]:
    """Return the workflows with their runs in 30 days and last run.

    The run figures read ClickHouse. When it is not available, they are
    ``None`` and the list still loads (ADR 0021).
    """
    rows, starred, agent_id = await asyncio.gather(
        store.list_all(org_id),
        store.starred(org_id, auth.principal_name),
        _agent_id(db, org_id, agent),
    )
    if agent is not None:
        if agent_id is None:
            return []
        rows = [
            row
            for row in rows
            if agent_id in workflows.agent_ids(row['active_graph'] or {})
        ]
        if not rows:
            return []
    team_map, tag_map = await asyncio.gather(
        _teams(db, org_id, rows), _tags(db, org_id, rows)
    )
    try:
        stats = await history.stats(org_id)
    except Exception:  # noqa: BLE001 -- the list loads without them
        LOGGER.warning('Workflow run stats are not available', exc_info=True)
        stats = None
    found: list[dict[str, typing.Any]] = []
    for row in rows:
        item = _workflow(row, team_map, tag_map)
        item['starred'] = row['slug'] in starred
        if stats is not None:
            run = stats.get(str(row['id']), {})
            item['runs_30d'] = run.get('runs_30d', 0)
            item['last_run_at'] = run.get('last_run_at')
            item['last_run_status'] = run.get('last_status')
        found.append(item)
    return found


@workflows_router.put('/{slug}/star', status_code=204)
async def star_workflow(
    org_id: OrgId, slug: str, store: workflows.Store, auth: ReadAuth
) -> None:
    """Star the workflow as the calling principal. Idempotent."""
    if not await store.star(org_id, slug, auth.principal_name):
        raise fastapi.HTTPException(
            status_code=404, detail=f'Workflow {slug!r} not found'
        )


@workflows_router.delete('/{slug}/star', status_code=204)
async def unstar_workflow(
    org_id: OrgId, slug: str, store: workflows.Store, auth: ReadAuth
) -> None:
    """Remove the caller's star. Idempotent."""
    await store.unstar(org_id, slug, auth.principal_name)


@workflows_router.post('/', status_code=201, response_model=Workflow)
async def create_workflow(
    org_id: OrgId,
    org_slug: str,
    data: WorkflowCreate,
    db: graph.Pool,
    store: workflows.Store,
    anthropic: InjectAnthropicClient,
    auth: CreateAuth,
) -> dict[str, typing.Any]:
    """Make a workflow in ``draft`` with its version 1.

    Raises:
        403: The graph has an LLM Call step and the caller does not
            have ``workflow:write``; ``owner_team_forbidden``: the caller
            is not an admin or a member of the owner team; or
            ``model_not_allowed`` (see :func:`_check_llm_call`).
        409: The slug is in use in the org.
        422: The graph is too large, the team is not in the org, the
            name gives an empty slug and no slug is supplied, or the
            prompt of an LLM Call step is not valid.

    """
    # The editor creates the workflow, then writes the prompts of its
    # LLM Call steps and pins them with an update. Without
    # workflow:write that update fails and leaves a partial workflow.
    if not (auth.is_admin or 'workflow:write' in auth.permissions) and any(
        n.type == llm_call_step.STEP.type for n in data.graph.nodes
    ):
        raise fastapi.HTTPException(
            status_code=403,
            detail='Permission denied: workflow:write required to create '
            'a workflow with an LLM Call step',
        )
    slug = data.slug or slugify.slugify(data.name)
    if not slug:
        raise fastapi.HTTPException(
            status_code=422,
            detail='The name gives an empty slug; supply a slug',
        )
    definition = await _definition(db, org_id, org_slug, data, auth)
    if not auth.is_admin and not await teams.is_member(
        db, auth, definition.owner_team_id
    ):
        raise fastapi.HTTPException(
            status_code=403,
            detail={
                'error': 'owner_team_forbidden',
                'message': 'Only an admin or a member of the owner team '
                'can make a workflow for that team',
            },
        )
    await _check_llm_call(
        db, org_id, org_slug, slug, data.graph, auth, definition.owner_team_id
    )
    definition = dataclasses.replace(
        definition,
        description=await _describe(
            db,
            anthropic,
            org_id,
            org_slug,
            _outline(definition.name, definition.graph),
            '',
            auth,
        ),
    )
    with conflict_on_unique_violation(f'Workflow {slug!r} already exists'):
        await store.create(
            org_id,
            slug,
            definition,
            on_created=lambda conn: _require_org_slug(
                db, conn, org_id, org_slug
            ),
        )
    return await _get(store, db, org_id, slug)


@workflows_router.get('/{slug}', response_model=Workflow)
async def get_workflow(
    org_id: OrgId,
    slug: str,
    db: graph.Pool,
    store: workflows.Store,
    _: ReadAuth,
) -> dict[str, typing.Any]:
    """Return the workflow with the slug ``slug``, with its latest
    version, its owner team, its tags, and its trigger bindings.

    Raises:
        404: No such workflow.

    """
    return await _get(store, db, org_id, slug)


@workflows_router.put('/{slug}', response_model=Workflow)
async def save_workflow(
    org_id: OrgId,
    org_slug: str,
    slug: str,
    data: WorkflowSave,
    db: graph.Pool,
    store: workflows.Store,
    anthropic: InjectAnthropicClient,
    auth: WriteAuth,
) -> dict[str, typing.Any]:
    """Save a new version. The active version does not change.

    A model writes the description again when the name, the steps, or
    the connections change, or when the description is empty. The
    description does not change when no model answers or the workflow
    has no steps.

    The version is stored with its validation issues.

    Only an admin or a member of the current owner team can change the
    owner team, because the owner team controls the runs.

    The CMS prompt of each LLM Call node that the save removes is
    archived, and an archived prompt of a node of the graph is
    restored.

    Raises:
        403: ``owner_team_forbidden``: the caller changes the owner team
            and is not an admin or a member of the current owner team;
            ``model_not_allowed`` (see :func:`_check_llm_call`).
        404: No such workflow.
        409: ``conflict``: the workflow changed owner team or was
            deleted between the check and the save.
        422: The graph is too large, the team is not in the org, or
            the prompt of an LLM Call step is not valid.

    """
    current = await store.get(org_id, slug)
    if current is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Workflow {slug!r} not found'
        )
    definition = await _definition(db, org_id, org_slug, data, auth)
    # A save without `tags` keeps the stored tags; `[]` clears them.
    if 'tags' not in data.model_fields_set:
        definition = dataclasses.replace(
            definition, tag_ids=current['tag_ids']
        )
    if (
        definition.owner_team_id != current['owner_team_id']
        and not auth.is_admin
        and not await teams.is_member(db, auth, current['owner_team_id'])
    ):
        raise fastapi.HTTPException(
            status_code=403,
            detail={
                'error': 'owner_team_forbidden',
                'message': 'Only an admin or a member of the current owner '
                'team can change the owner team',
            },
        )
    await _check_llm_call(
        db, org_id, org_slug, slug, data.graph, auth, definition.owner_team_id
    )
    outline = _outline(definition.name, definition.graph)
    description = current['description']
    if not description or outline != _outline(
        current['name'], current['graph']
    ):
        description = await _describe(
            db, anthropic, org_id, org_slug, outline, description, auth
        )
    definition = dataclasses.replace(definition, description=description)

    # The archive runs under the row lock of the save: a second save
    # waits, so an older key set cannot archive a prompt of a newer
    # graph.
    async def on_saved(conn: psycopg.AsyncConnection[typing.Any]) -> None:
        await _require_org_slug(db, conn, org_id, org_slug)
        await _archive_prompts(
            db, conn, org_slug, slug, _llm_call_keys(definition.graph)
        )

    if not await store.save(
        org_id, slug, definition, current['owner_team_id'], on_saved
    ):
        raise fastapi.HTTPException(
            status_code=409,
            detail={
                'error': 'conflict',
                'message': f'Workflow {slug!r} changed or was deleted '
                'during the save; read it again and retry',
            },
        )
    return await _get(store, db, org_id, slug)


@workflows_router.delete('/{slug}', status_code=204)
async def delete_workflow(
    org_id: OrgId,
    org_slug: str,
    slug: str,
    db: graph.Pool,
    store: workflows.Store,
    secrets: secret_broker.Store,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_any_permission(
                'workflow:write', 'workflow:delete'
            )
        ),
    ],
) -> None:
    """Delete a workflow that has no open runs.

    The CMS prompts of its LLM Call nodes are archived, and the workflow
    is removed from the Secret Grants that name it.
    ``workflow:delete`` deletes any workflow. With only
    ``workflow:write``, the caller must be a member of the owner team.

    Raises:
        403: ``owner_team_forbidden``: the caller has no
            ``workflow:delete`` and is not a member of the owner team.
        404: No such workflow.
        409: A run of the workflow is queued or running, the
            organization was renamed during the delete, or the owner
            team changed during the delete.

    """
    current = await store.get(org_id, slug)
    # A missing workflow falls through to the 404 of ``store.delete``.
    # A caller checked by owner team deletes only while the workflow
    # keeps that owner team.
    owner_team_id: str | None = None
    if (
        current is not None
        and not auth.is_admin
        and 'workflow:delete' not in auth.permissions
    ):
        owner_team_id = team_id = current['owner_team_id']
        if not await teams.is_member(db, auth, team_id):
            raise autonomous.forbidden(
                'owner_team_forbidden',
                'Only a member of the owner team can delete this workflow',
            )

    # The archive runs before the delete commits: a create of the same
    # slug waits, so the archive cannot reach the prompts of the new
    # workflow. A failed archive rolls the delete back.
    async def on_deleted(conn: psycopg.AsyncConnection[typing.Any]) -> None:
        await _require_org_slug(db, conn, org_id, org_slug)
        await _archive_prompts(db, conn, org_slug, slug, ())

    result = await store.delete(
        org_id, slug, on_deleted=on_deleted, owner_team_id=owner_team_id
    )
    if result == 'owner_changed':
        raise fastapi.HTTPException(
            status_code=409,
            detail={
                'error': 'conflict',
                'message': f'Workflow {slug!r} changed during the delete;'
                ' read it again and retry',
            },
        )
    if result == 'open_runs':
        raise fastapi.HTTPException(
            status_code=409, detail=f'Workflow {slug!r} has open runs'
        )
    if result == 'missing' or current is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Workflow {slug!r} not found'
        )
    # After the delete: if this fails, a grant keeps an id that no
    # workflow has, which matches nothing.
    await secrets.remove_workflow(
        org_id, str(current['id']), auth.principal_name
    )


@workflows_router.get('/{slug}/versions', response_model=list[WorkflowVersion])
async def list_workflow_versions(
    org_id: OrgId,
    slug: str,
    db: graph.Pool,
    store: workflows.Store,
    _: ReadAuth,
) -> list[dict[str, typing.Any]]:
    """Return the versions of a workflow, newest first."""
    rows = await store.versions(org_id, slug)
    if not rows:
        await _get(store, db, org_id, slug)  # 404 for no workflow
    return [_version(row) for row in rows]


@workflows_router.get(
    '/{slug}/versions/{version}', response_model=WorkflowVersion
)
async def get_workflow_version(
    org_id: OrgId,
    slug: str,
    version: int,
    store: workflows.Store,
    _: ReadAuth,
) -> dict[str, typing.Any]:
    """Return version ``version`` of the workflow with the slug
    ``slug``: its graph, its settings, and its validation issues.

    Raises:
        404: No such workflow or version.

    """
    row = await store.version(org_id, slug, version)
    if row is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Workflow {slug!r} has no version {version}',
        )
    return _version(row)


@workflows_router.post('/{slug}/validate', response_model=wf.ValidationResult)
async def validate_workflow(
    org_id: OrgId,
    # Unused: validation needs no stored workflow. Declared so the
    # OpenAPI schema lists the path parameter.
    _slug: typing.Annotated[str, fastapi.Path(alias='slug')],
    data: WorkflowValidate,
    db: graph.Pool,
    _: ReadAuth,
) -> wf.ValidationResult:
    """Return the issues of a graph. Nothing is written."""
    return await _validate(db, org_id, data.graph, data.settings)


@workflows_router.post('/{slug}/activate', response_model=Workflow)
async def activate_workflow(
    org_id: OrgId,
    slug: str,
    db: graph.Pool,
    store: workflows.Store,
    swarm_store: swarms.Store,
    secrets: secret_broker.Store,
    auth: WriteAuth,
    data: WorkflowActivate | None = None,
) -> dict[str, typing.Any]:
    """Make a version the active version.

    The version is validated again, because the step types can change
    after a save.

    Runs of the workflow act for the activator: for a scheduled task,
    the principal accountable for the task, not the scheduler (#1303).

    Raises:
        403: ``missing_permissions``: the caller does not hold every
            permission that the steps of the version need.
            ``secret_grant_forbidden``: an HTTP request step declares a
            secret that the activator cannot grant to the workflow.
            ``internal_accountable``: only one of Imbi's own services is
            accountable for the request (see
            :func:`autonomous.refuse_internal`).
        404: No such workflow or version.
        409: ``conflict``: the owner team of the workflow changed, or
            the workflow was deleted, during the activation.
        422: ``validation_failed``: the version has issues other than
            advisory warnings, a ``run_workflow`` step has a target
            that the activator cannot start, or a ``run_swarm`` step has a
            swarm that is missing or not active.

    """
    activator = auth.accountable_principal
    autonomous.refuse_internal(activator, 'a workflow')
    # The gates use the admin flag of the activator, as the engine does.
    is_admin = (
        auth.is_admin
        if activator == auth.principal_name
        else await manual.is_admin(db, activator)
    )
    workflow = await _get(store, db, org_id, slug)
    number = (data.version if data else None) or workflow['latest_version']
    row = await store.version(org_id, slug, number)
    if row is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Workflow {slug!r} has no version {number}',
        )
    wf_graph = wf.Graph.model_validate(row['graph'])
    result = await _validate(
        db, org_id, wf_graph, wf.Settings.model_validate(row['settings'])
    )
    blocking = [
        issue
        for issue in result.issues
        if issue.code not in validation.ADVISORY_CODES
    ] + await _check_run_workflow_steps(
        db,
        store,
        swarm_store,
        org_id,
        slug,
        wf_graph,
        activator,
        is_admin,
    )
    if blocking:
        raise fastapi.HTTPException(
            status_code=422,
            detail={
                'error': 'validation_failed',
                'issues': [issue.model_dump() for issue in blocking],
            },
        )
    required: set[str] = set()
    for node in wf_graph.nodes:
        step = registry.require(node.type)
        required |= step.required_permissions(node.params)
    missing = (
        set[str]()
        if auth.is_admin
        else {
            name
            for name in required
            if not common_permissions.holds(name, auth.permissions)
        }
    )
    if missing:
        raise fastapi.HTTPException(
            status_code=403,
            detail={
                'error': 'missing_permissions',
                'permissions': sorted(missing),
            },
        )
    if not await secrets_api.may_grant_to_workflow(
        db,
        secrets,
        auth,
        is_admin,
        org_id,
        workflow['owner_team_id'],
        http_step.secret_references(wf_graph.nodes),
    ):
        raise autonomous.forbidden(
            'secret_grant_forbidden',
            'An HTTP request step uses a secret that you cannot grant to '
            'this workflow: it needs secret_grant:write, and '
            'secret_binding:write or a grantable binding and membership '
            'in the owner team',
        )
    if not await store.activate(
        org_id,
        slug,
        number,
        activator,
        [
            workflows.Trigger(node.id, node.type, node.params)
            for node in wf_graph.nodes
            if node.type in BOUND_TRIGGERS
        ],
        workflow_id=str(workflow['id']),
        owner_team_id=workflow['owner_team_id'],
    ):
        raise fastapi.HTTPException(
            status_code=409,
            detail={
                'error': 'conflict',
                'message': f'Workflow {slug!r} changed during the activation;'
                ' read it again and retry',
            },
        )
    return await _get(store, db, org_id, slug)


@workflows_router.post('/{slug}/pause', response_model=Workflow)
async def pause_workflow(
    org_id: OrgId,
    slug: str,
    db: graph.Pool,
    store: workflows.Store,
    _: WriteAuth,
) -> dict[str, typing.Any]:
    """Pause an active workflow. Its triggers start no runs.

    Raises:
        404: No such workflow.
        409: The workflow is not active.

    """
    workflow = await _get(store, db, org_id, slug)
    if workflow['status'] != 'active':
        raise fastapi.HTTPException(
            status_code=409, detail=f'Workflow {slug!r} is not active'
        )
    await store.pause(org_id, slug)
    return await _get(store, db, org_id, slug)


class ScriptPreview(script_step.Params):
    """The params of a script step, with sample values as ``inputs``."""


class ScriptPreviewResult(pydantic.BaseModel):
    """The output and port of a script, or the error that stopped it."""

    output: script_step.Output | None = None
    port: int | None = None
    #: An error code of ADR 0027, such as ``script_error``.
    error: str | None = None
    message: str | None = None


def _script_runner(
    context: lifespan.InjectLifespan,
) -> script_runner.Runner | None:
    # Imported here: the lifespans import the endpoints.
    from imbi.api import lifespans

    return context.get_state(lifespans.script_preview_hook)


ScriptRunner = typing.Annotated[
    script_runner.Runner | None, fastapi.Depends(_script_runner)
]


@workflows_router.post('/script-preview', response_model=ScriptPreviewResult)
async def preview_script(
    data: ScriptPreview,
    runner: ScriptRunner,
    _: WriteAuth,
) -> ScriptPreviewResult:
    """Run the code of a script step with sample inputs (ADR 0027).

    ``inputs`` are the values that the script gets: no reference is
    rendered. Nothing is stored. The script runs in the same sandbox,
    with the same limits, as in a run.

    Raises:
        503: The sandbox is not running, or every worker is busy.

    """
    if runner is None:
        raise fastapi.HTTPException(
            status_code=503, detail='The script sandbox is not running'
        )
    try:
        done = await runner.run(data)
    except script_runner.Busy as e:
        raise fastapi.HTTPException(
            status_code=503,
            detail='Every script sandbox worker is busy; try again',
        ) from e
    except script_runner.ScriptError as e:
        return ScriptPreviewResult(error=e.code, message=e.message or None)
    return ScriptPreviewResult(
        output=script_step.Output.model_validate(done.output), port=done.port
    )

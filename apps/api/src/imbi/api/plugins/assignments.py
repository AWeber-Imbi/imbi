"""Effective capability bindings, the default-all rule, and helpers.

This is the one place the ``USES {capability}`` graph model is read for
resolution. A capability is bound to a project through:

* a project-level ``(:Project)-[:USES {capability}]->(:Integration)`` edge
  (an explicit override), or
* a project-type-level
  ``(:ProjectType)-[:USES {capability}]->(:Integration)`` edge on one of
  the project's types, or
* the **default-all rule** (spec §4.2): an Integration whose capability is
  enabled but which has *zero* project-type ``USES {capability}`` edges
  anywhere in its organization applies to every project type -- and hence
  every project -- in that org. Any explicit project-type assignment for
  that capability narrows it back to the assigned types.
"""

import asyncio
import json
import typing

from imbi.api.plugins import parse_options
from imbi.api.plugins.lifecycle import get_enabled_map
from imbi.common import graph
from imbi.common.plugins.errors import PluginNotFoundError
from imbi.common.plugins.registry import get_plugin

#: Enumerated capability kinds that participate in ``USES`` assignment.
CapabilityKind = str


class CapabilityBinding(typing.NamedTuple):
    """One Integration bound to a project for a capability kind."""

    integration: dict[str, typing.Any]  # hydrated Integration node props
    source: typing.Literal[
        'project', 'project_type', 'default_all', 'organization'
    ]
    default: bool
    capability_options: dict[str, typing.Any]
    env_payloads: dict[str, dict[str, typing.Any]]
    identity_integration_id: str | None


def hydrate_integration(props: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Decode an Integration node's JSON-string map fields into dicts.

    AGE stores nested maps (``options``, ``capabilities``,
    ``encrypted_credentials``, ``links``, ``identifiers``) as JSON
    strings, and ``Integration`` has a required edge field so the graph
    client reconstructs it with ``model_construct`` (no validators). This
    normalizes those fields back to dicts for callers.
    """
    out = dict(props)
    for field in (
        'options',
        'capabilities',
        'encrypted_credentials',
        'links',
        'identifiers',
    ):
        out[field] = parse_options(props.get(field))
    return out


def capability_state(
    integration: dict[str, typing.Any], kind: str
) -> dict[str, typing.Any]:
    """Return the ``{enabled, options}`` state for ``kind`` on a hydrated
    Integration, defaulting to ``{}`` when the capability is absent."""
    caps: dict[str, typing.Any] = integration.get('capabilities') or {}
    state: typing.Any = caps.get(kind)
    if isinstance(state, dict):
        return typing.cast('dict[str, typing.Any]', state)
    return {}


def capability_enabled(integration: dict[str, typing.Any], kind: str) -> bool:
    """Whether ``kind`` is enabled on a hydrated Integration."""
    return bool(capability_state(integration, kind).get('enabled'))


def plugin_declares(plugin_slug: str, kind: str) -> bool:
    """Whether the plugin ``plugin_slug`` is loaded and declares
    ``kind``.  The caller checks the ``PluginRegistration`` flag."""
    try:
        entry = get_plugin(plugin_slug)
    except PluginNotFoundError:
        return False
    return entry.manifest.get_capability(kind) is not None


def merge_env_payloads(
    ptype_raw: typing.Any,
    project_raw: typing.Any,
) -> dict[str, dict[str, typing.Any]]:
    """Two-tier ``env_payloads`` merge (project edge wins per env slug)."""
    merged: dict[str, dict[str, typing.Any]] = {}
    for slug, payload in parse_options(ptype_raw).items():
        if isinstance(payload, dict):
            merged[slug] = typing.cast('dict[str, typing.Any]', payload)
    for slug, payload in parse_options(project_raw).items():
        if isinstance(payload, dict):
            typed = typing.cast('dict[str, typing.Any]', payload)
            merged[slug] = {**merged.get(slug, {}), **typed}
    return merged


def coerce_id(raw: typing.Any) -> str | None:
    """Return ``raw`` when it is a non-empty string, else ``None``."""
    return str(raw) if isinstance(raw, str) and raw else None


_PROJECT_CONTEXT: typing.LiteralString = """
MATCH (proj:Project {{id: {project_id}}})-[:OWNED_BY]->(:Team)
  -[:BELONGS_TO]->(org:Organization)
OPTIONAL MATCH (proj)-[pe:USES]->(pi:Integration)
  WHERE pe.capability = {kind}
OPTIONAL MATCH (proj)-[:TYPE]->(:ProjectType)-[pte:USES]->(pti:Integration)
  WHERE pte.capability = {kind}
WITH org,
  collect(DISTINCT {{id: pi.id, options: pe.options,
    env_payloads: pe.env_payloads, default: pe.default,
    identity_integration_id: pe.identity_integration_id}}) AS proj_edges,
  collect(DISTINCT {{id: pti.id, options: pte.options,
    env_payloads: pte.env_payloads, default: pte.default,
    identity_integration_id: pte.identity_integration_id}}) AS ptype_edges
RETURN org.slug AS org_slug, proj_edges, ptype_edges
"""

_ORG_INTEGRATIONS: typing.LiteralString = """
MATCH (i:Integration)-[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
RETURN i
"""

_ASSIGNED_TYPE_IDS: typing.LiteralString = """
MATCH (:ProjectType)-[e:USES]->(i:Integration)-[:BELONGS_TO]->
  (:Organization {{slug: {org_slug}}})
WHERE e.capability = {kind}
RETURN collect(DISTINCT i.id) AS ids
"""


async def effective_bindings(
    db: graph.Graph,
    project_id: str,
    kind: str,
) -> list[CapabilityBinding]:
    """Return every Integration bound to ``project_id`` for ``kind``.

    Applies the default-all rule and filters to Integrations that are
    not ``inactive`` and whose ``capabilities[kind].enabled`` is true.
    Registry / registration
    filtering is left to :mod:`imbi.api.plugins.resolution`.

    Raises:
        LookupError: the project does not exist.
    """
    records = await db.execute(
        _PROJECT_CONTEXT,
        {'project_id': project_id, 'kind': kind},
        ['org_slug', 'proj_edges', 'ptype_edges'],
    )
    if not records:
        raise LookupError(project_id)
    org_slug = graph.parse_agtype(records[0]['org_slug'])
    if not org_slug:
        raise LookupError(project_id)

    proj_edges = _edges_by_id(records[0]['proj_edges'])
    ptype_edges = _edges_by_id(records[0]['ptype_edges'])

    integrations = await org_integrations(db, str(org_slug))
    assigned_ids = await _assigned_type_ids(db, str(org_slug), kind)
    return _bind(integrations, assigned_ids, proj_edges, ptype_edges, kind)


_PROJECTS_CONTEXT: typing.LiteralString = """
MATCH (p:Project)
WHERE p.id IN {project_ids}
OPTIONAL MATCH (p)-[pe:USES]->(pi:Integration)
  WHERE pe.capability = {kind}
OPTIONAL MATCH (p)-[:TYPE]->(:ProjectType)-[pte:USES]->(pti:Integration)
  WHERE pte.capability = {kind}
RETURN p.id AS project_id,
  collect(DISTINCT {{id: pi.id, options: pe.options,
    env_payloads: pe.env_payloads, default: pe.default,
    identity_integration_id: pe.identity_integration_id}}) AS proj_edges,
  collect(DISTINCT {{id: pti.id, options: pte.options,
    env_payloads: pte.env_payloads, default: pte.default,
    identity_integration_id: pte.identity_integration_id}}) AS ptype_edges
"""


async def projects_bindings(
    db: graph.Graph, org_slug: str, project_ids: list[str], kind: str
) -> dict[str, list[CapabilityBinding]]:
    """:func:`effective_bindings` for many projects of one organization,
    with the organization reads done once. The caller makes sure that
    the projects are in ``org_slug``."""
    if not project_ids:
        return {}
    integrations, assigned_ids, records = await asyncio.gather(
        org_integrations(db, org_slug),
        _assigned_type_ids(db, org_slug, kind),
        db.execute(
            _PROJECTS_CONTEXT,
            {'project_ids': project_ids, 'kind': kind},
            ['project_id', 'proj_edges', 'ptype_edges'],
        ),
    )
    return {
        str(graph.parse_agtype(r['project_id'])): _bind(
            integrations,
            assigned_ids,
            _edges_by_id(r['proj_edges']),
            _edges_by_id(r['ptype_edges']),
            kind,
        )
        for r in records
    }


def _bind(
    integrations: dict[str, dict[str, typing.Any]],
    assigned_ids: set[str],
    proj_edges: dict[str, dict[str, typing.Any]],
    ptype_edges: dict[str, dict[str, typing.Any]],
    kind: str,
) -> list[CapabilityBinding]:
    bindings: list[CapabilityBinding] = []
    for iid, integration in integrations.items():
        if not capability_enabled(integration, kind):
            continue
        proj_edge = proj_edges.get(iid)
        ptype_edge = ptype_edges.get(iid)
        default_all = iid not in assigned_ids
        if proj_edge is None and ptype_edge is None and not default_all:
            continue

        base_options: typing.Any = capability_state(integration, kind).get(
            'options'
        )
        base: dict[str, typing.Any] = (
            typing.cast('dict[str, typing.Any]', base_options)
            if isinstance(base_options, dict)
            else {}
        )
        capability_options: dict[str, typing.Any] = {
            **base,
            **parse_options((ptype_edge or {}).get('options')),
            **parse_options((proj_edge or {}).get('options')),
        }
        env_payloads = merge_env_payloads(
            (ptype_edge or {}).get('env_payloads'),
            (proj_edge or {}).get('env_payloads'),
        )
        identity_integration_id = coerce_id(
            (proj_edge or {}).get('identity_integration_id')
        ) or coerce_id((ptype_edge or {}).get('identity_integration_id'))

        source: typing.Literal['project', 'project_type', 'default_all']
        if proj_edge is not None:
            source = 'project'
            default = bool(proj_edge.get('default'))
        elif ptype_edge is not None:
            source = 'project_type'
            default = bool(ptype_edge.get('default'))
        else:
            source = 'default_all'
            default = False

        bindings.append(
            CapabilityBinding(
                integration=integration,
                source=source,
                default=default,
                capability_options=capability_options,
                env_payloads=env_payloads,
                identity_integration_id=identity_integration_id,
            )
        )
    return bindings


_PROJECTS_USES: typing.LiteralString = """
MATCH (p:Project)
WHERE p.id IN {project_ids}
OPTIONAL MATCH (p)-[pe:USES]->(pi:Integration)
  WHERE pe.capability = {kind}
OPTIONAL MATCH (p)-[:TYPE]->(:ProjectType)-[pte:USES]->(pti:Integration)
  WHERE pte.capability = {kind}
RETURN p.id AS project_id,
       collect(DISTINCT pi.id) AS project_ids,
       collect(DISTINCT pti.id) AS type_ids
"""


async def bound_project_ids(
    db: graph.Graph, org_slug: str, project_ids: list[str], kind: str
) -> set[str]:
    """Return the ids in ``project_ids`` that ``kind`` is bound to.

    The batch form of :func:`effective_bindings`, for lists: the same
    rules, plus the loaded-and-enabled plugin check, with the org-level
    reads done once and one query for the edges of all projects.
    """
    if not project_ids:
        return set()
    integrations, enabled, assigned = await asyncio.gather(
        org_integrations(db, org_slug),
        get_enabled_map(db),
        _assigned_type_ids(db, org_slug, kind),
    )
    live: set[str] = set()
    for iid, integration in integrations.items():
        slug = str(integration.get('plugin') or '')
        if (
            capability_enabled(integration, kind)
            and enabled.get(slug)
            and plugin_declares(slug, kind)
        ):
            live.add(iid)
    if not live:
        return set()
    if live - assigned:  # the default-all rule
        return set(project_ids)
    rows = await db.execute(
        _PROJECTS_USES,
        {'project_ids': project_ids, 'kind': kind},
        ['project_id', 'project_ids', 'type_ids'],
    )
    out: set[str] = set()
    for row in rows:
        bound: list[typing.Any] = [
            *(graph.parse_agtype(row['project_ids']) or []),
            *(graph.parse_agtype(row['type_ids']) or []),
        ]
        if live.intersection(str(i) for i in bound if i):
            out.add(str(graph.parse_agtype(row['project_id'])))
    return out


def _edges_by_id(raw: typing.Any) -> dict[str, dict[str, typing.Any]]:
    rows: list[dict[str, typing.Any]] = graph.parse_agtype(raw) or []
    out: dict[str, dict[str, typing.Any]] = {}
    for row in rows:
        iid = row.get('id')
        if iid:
            out[str(iid)] = row
    return out


async def org_integrations(
    db: graph.Graph, org_slug: str
) -> dict[str, dict[str, typing.Any]]:
    records = await db.execute(
        _ORG_INTEGRATIONS, {'org_slug': org_slug}, ['i']
    )
    out: dict[str, dict[str, typing.Any]] = {}
    for record in records:
        raw: typing.Any = graph.parse_agtype(record['i'])
        if not isinstance(raw, dict):
            continue
        props = typing.cast('dict[str, typing.Any]', raw)
        # A disabled Integration serves no capability (issue #481).
        if props.get('status') == 'inactive':
            continue
        if props.get('id'):
            out[str(props['id'])] = hydrate_integration(props)
    return out


async def org_bindings(
    db: graph.Graph, org_slug: str, kind: str
) -> list[CapabilityBinding]:
    """Return each Integration of ``org_slug`` with ``kind`` enabled, as
    a binding with no project.

    The options and ``identity_integration_id`` come from the
    Integration capability state. Registry / registration filtering is
    left to :mod:`imbi.api.plugins.resolution`.
    """
    out: list[CapabilityBinding] = []
    for integration in (await org_integrations(db, org_slug)).values():
        state = capability_state(integration, kind)
        if not state.get('enabled'):
            continue
        out.append(
            CapabilityBinding(
                integration=integration,
                source='organization',
                default=False,
                capability_options=parse_options(state.get('options')),
                env_payloads={},
                identity_integration_id=coerce_id(
                    state.get('identity_integration_id')
                ),
            )
        )
    return out


async def _assigned_type_ids(
    db: graph.Graph, org_slug: str, kind: str
) -> set[str]:
    records = await db.execute(
        _ASSIGNED_TYPE_IDS, {'org_slug': org_slug, 'kind': kind}, ['ids']
    )
    if not records:
        return set()
    ids: list[typing.Any] = graph.parse_agtype(records[0]['ids']) or []
    return {str(i) for i in ids if i}


def encode_options(options: dict[str, typing.Any]) -> str:
    """JSON-encode an options dict for storage on a ``USES`` edge."""
    return json.dumps(options or {})

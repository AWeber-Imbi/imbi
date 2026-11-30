"""Link existing agent and workflow prompts to their organization.

An organization's prompt now ``BELONGS_TO`` the organization and has a
copy of its id in ``org_id`` (ADR 0035). Prompts made before that
change have neither. The ``prompt-org-backfill`` maintenance operation
runs :func:`backfill` one time after the upgrade; a linked prompt is
never read again.

A prompt named ``<org>.<rest>`` goes to the organization with that
slug. An older agent prompt with no prefix goes to the organization of
the agents that use it, when they are all in one organization.
Otherwise the prompt stays unlinked and is logged. Default prompts
(other namespaces) have no organization and are not changed.
"""

import collections
import logging
import typing

from imbi.api.endpoints import prompts
from imbi.common import graph

LOGGER = logging.getLogger(__name__)

_CANDIDATES: typing.LiteralString = """
MATCH (p:Prompt)
WHERE p.org_id IS NULL AND p.namespace IN {namespaces}
RETURN p.id AS id, p.namespace AS namespace, p.slug AS slug
"""
_ORGS: typing.LiteralString = """
MATCH (o:Organization)
WHERE o.id IS NOT NULL
RETURN o.id AS id, o.slug AS slug
"""
_AGENT_REFS: typing.LiteralString = """
MATCH (a:Agent)-[:BELONGS_TO]->(o:Organization)
WHERE a.prompt_ref IS NOT NULL
RETURN a.prompt_ref AS ref, o.id AS org
"""
_LINK: typing.LiteralString = """
MATCH (p:Prompt {{id: {prompt}}}), (o:Organization {{id: {org}}})
WHERE p.org_id IS NULL
MERGE (p)-[:BELONGS_TO]->(o)
SET p.org_id = o.id
RETURN p.id AS id
"""


def _value(record: dict[str, typing.Any], key: str) -> str:
    return str(graph.parse_agtype(record[key]))


async def backfill(db: graph.Graph) -> int:
    """Link each agent and workflow prompt without an organization;
    return the count of prompts linked."""
    candidates = await db.execute(
        _CANDIDATES,
        {'namespaces': list(prompts._ORG_NAMESPACES)},  # pyright: ignore[reportPrivateUsage]
        ['id', 'namespace', 'slug'],
    )
    if not candidates:
        return 0
    org_ids = {
        _value(r, 'slug'): _value(r, 'id')
        for r in await db.execute(_ORGS, {}, ['id', 'slug'])
    }
    # The organizations of the agents that use each agent prompt.
    agent_orgs: dict[str, set[str]] = collections.defaultdict(set)
    for record in await db.execute(_AGENT_REFS, {}, ['ref', 'org']):
        key = _value(record, 'ref').partition('@')[0]
        agent_orgs[key].add(_value(record, 'org'))
    linked = 0
    for record in candidates:
        namespace = _value(record, 'namespace')
        slug = _value(record, 'slug')
        prefix = prompts._prompt_org(namespace, slug)  # pyright: ignore[reportPrivateUsage]
        if prefix is not None:
            org_id = org_ids.get(prefix)
        else:
            orgs = agent_orgs.get(f'{namespace}/{slug}', set())
            org_id = next(iter(orgs)) if len(orgs) == 1 else None
        if org_id is None:
            LOGGER.warning(
                'Prompt %s/%s has no organization: no organization has '
                'its slug prefix, and no single organization has agents '
                'that use it',
                namespace,
                slug,
            )
            continue
        rows = await db.execute(
            _LINK, {'prompt': _value(record, 'id'), 'org': org_id}, ['id']
        )
        linked += len(rows)
    LOGGER.info('Linked %d prompts to their organization', linked)
    return linked

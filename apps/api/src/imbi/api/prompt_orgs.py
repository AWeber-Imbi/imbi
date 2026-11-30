"""Link existing agent and workflow prompts to their organization.

An organization's prompt now ``BELONGS_TO`` the organization and has a
copy of its id in ``org_id`` (ADR 0035). Prompts made before that
change have neither. The ``prompt-org-backfill`` maintenance operation
runs :func:`backfill` one time after the upgrade; a linked prompt is
never read again.

A prompt named ``<org>.<rest>`` goes to the organization with that
slug. An older agent prompt with no prefix goes to the organization of
the agents that use it, when they are all in one organization. When
agents of more than one organization use it, each of those
organizations gets a copy ``agents/<org>.<slug>`` with all versions,
and its agents use the copy. The original stays, with no organization
and no agents, for an installation administrator to delete. Other
prompts stay unlinked and are logged. A prompt with no organization is
a default prompt. Default prompts (other namespaces) are not changed.
"""

import collections
import logging
import typing

import nanoid

from imbi.api.endpoints import prompts
from imbi.api.graph_sql import props_template
from imbi.common import graph, relational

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
_ORG_SLUG: typing.LiteralString = (
    'MATCH (o:Organization {{id: {org_id}}}) RETURN o.slug AS slug'
)
_PROMPT: typing.LiteralString = 'MATCH (p:Prompt {{id: {id}}}) RETURN p'


def _value(record: dict[str, typing.Any], key: str) -> str:
    return str(graph.parse_agtype(record[key]))


async def _create_copy(
    execute: graph.CypherExecute, prompt_id: str, slug: str, org_id: str
) -> None:
    """Copy a prompt and all its versions into an organization.

    The copy has new ids and the slug ``slug``. All other properties,
    and the version numbers, are the same.
    """
    rows = await execute(_PROMPT, {'id': prompt_id}, ['p'])
    copy: dict[str, typing.Any] = {
        **graph.parse_agtype(rows[0]['p']),
        'id': nanoid.generate(),
        'slug': slug,
        'org_id': org_id,
    }
    await execute(
        'MATCH (o:Organization {{id: {org_id}}})'
        f' CREATE (p:Prompt {props_template(copy)})'
        ' CREATE (p)-[:BELONGS_TO]->(o)',
        copy,
        [],
    )
    for row in await execute(
        prompts._VERSIONS_QUERY,  # pyright: ignore[reportPrivateUsage]
        {'prompt_id': prompt_id},
        ['v'],
    ):
        version: dict[str, typing.Any] = {
            **graph.parse_agtype(row['v']),
            'id': nanoid.generate(),
            'prompt_id': copy['id'],
        }
        await execute(
            'MATCH (p:Prompt {{id: {prompt_id}}})'
            f' CREATE (v:PromptVersion {props_template(version)})'
            ' CREATE (v)-[:VERSION_OF]->(p)',
            version,
            [],
        )


async def _copy_to_org(
    db: graph.Graph, prompt_id: str, namespace: str, slug: str, org_id: str
) -> int:
    """Give an organization its own copy of a shared agent prompt.

    The agents of the organization then use the copy. The copy and the
    changes to the references are one transaction. When the
    organization has the copy already, only the references change.
    Return 1 when a copy was made, else 0.
    """

    async def work(execute: graph.CypherExecute) -> int:
        rows = await execute(_ORG_SLUG, {'org_id': org_id}, ['slug'])
        if not rows:
            return 0
        new_slug = f'{_value(rows[0], "slug")}.{slug}'
        exists = await execute(
            prompts._PROMPT_QUERY,  # pyright: ignore[reportPrivateUsage]
            {'namespace': namespace, 'slug': new_slug},
            ['p', 'latest'],
        )
        if not exists:
            await _create_copy(execute, prompt_id, new_slug, org_id)
        await prompts.rewrite_agent_refs(
            execute,
            org_id,
            {f'{namespace}/{slug}': f'{namespace}/{new_slug}'},
        )
        return 0 if exists else 1

    return await db.locked(
        relational.organization_delete_lock_key(org_id), work
    )


async def backfill(db: graph.Graph) -> int:
    """Link each agent and workflow prompt without an organization, and
    copy each shared agent prompt into its organizations. Return the
    count of prompts linked plus the count of copies made."""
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
            if len(orgs) > 1:
                for org in sorted(orgs):
                    linked += await _copy_to_org(
                        db, _value(record, 'id'), namespace, slug, org
                    )
                LOGGER.warning(
                    'Prompt %s/%s is not used by an agent now: each '
                    'organization that used it has a copy. An '
                    'installation administrator may delete it',
                    namespace,
                    slug,
                )
                continue
            org_id = next(iter(orgs)) if orgs else None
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
    LOGGER.info('Linked or copied %d prompts to their organization', linked)
    return linked

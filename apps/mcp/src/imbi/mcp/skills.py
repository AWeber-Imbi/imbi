"""Skills: the prompts of the ``mcp-skills`` namespace, served with the
MCP Skills extension (SEP-2640).

Each generative prompt in :data:`NAMESPACE` is one skill when its
``stable`` label (else its default label) points at a version. The slug
is the skill name, the description tells the client when to use the
skill, and the system template of that version is the body of
``SKILL.md``. The template is not rendered: rendering needs an
organization, and the client gives the skill its input in the
conversation.

The prompts are read from the Imbi API with the caller's credentials,
so a caller without ``prompt:read`` gets no skills. A token with an
``org_slug`` claim reads the skills of that organization: its own and
the default skills it does not override (ADR 0035). Any other caller
gets the default skills.
"""

import asyncio
import logging
import typing

import fastmcp.skills
import httpx2
from fastmcp.server.dependencies import get_access_token
from fastmcp.skills import provider

from imbi.common import cache
from imbi.common.prompts import namespaces

LOGGER = logging.getLogger(__name__)

NAMESPACE = namespaces.MCP_SKILLS

LABEL = 'stable'

#: The longest description that the Skills extension accepts.
MAX_DESCRIPTION = 1024

#: The most version bodies kept. A version never changes, so a body is
#: kept until a newer one pushes it out.
CACHE_ENTRIES = 256

type Body = dict[str, typing.Any]


def _version(prompt: Body) -> int | None:
    """The version that ``stable``, else the default label, points at."""
    by_name = {label['name']: label['version'] for label in prompt['labels']}
    return by_name.get(LABEL) or by_name.get(prompt['default_label'])


class PromptSkills(provider.SkillCatalogProvider):
    """Serve the :data:`NAMESPACE` prompts as skills.

    ``load_skills`` runs once per MCP request that reads skills.

    Args:
        client: The Imbi API client, which sends the caller's
            Authorization header.
        prefix: The mount prefix of the API routes.

    """

    def __init__(self, client: httpx2.AsyncClient, prefix: str) -> None:
        super().__init__()
        self._client = client
        self._prefix = prefix
        # Keyed by prompt id: a body is cached only after the API says
        # that it belongs to that prompt, and a version never changes.
        # The list call checks each caller's access; this cache only
        # saves the version fetch.
        self._bodies: cache.LRUCache[tuple[str, int], str] = cache.LRUCache(
            CACHE_ENTRIES
        )

    def _org_slug(self) -> str | None:
        """The organization of the caller's token, if it names one."""
        token = get_access_token()
        org_slug = (token.claims or {}).get('org_slug') if token else None
        return str(org_slug) if org_slug else None

    async def load_skills(self) -> list[fastmcp.skills.Skill]:
        """The skills that the caller can read. Never raises."""
        org_slug = self._org_slug()
        path = (
            f'{self._prefix}/organizations/{org_slug}/prompts'
            if org_slug
            else f'{self._prefix}/prompts'
        )
        try:
            response = await self._client.get(
                f'{path}/', params={'namespace': NAMESPACE}
            )
            if response.status_code == int(httpx2.codes.FORBIDDEN):
                return []
            response.raise_for_status()
            prompts: list[Body] = response.json()
        except (httpx2.HTTPError, ValueError):
            LOGGER.warning('Could not list the skills', exc_info=True)
            return []
        skills = await asyncio.gather(
            *(
                self._skill(path, prompt, version)
                for prompt in prompts
                if prompt.get('kind') == 'generative'
                # With no organization, the list can also hold the
                # prompts of the caller's organizations.
                and (org_slug or prompt.get('scope', 'default') == 'default')
                and (version := _version(prompt)) is not None
            )
        )
        return [skill for skill in skills if skill is not None]

    async def _skill(
        self, path: str, prompt: Body, version: int
    ) -> fastmcp.skills.Skill | None:
        """The skill of one prompt, or ``None`` when it is not valid."""
        slug = prompt['slug']
        try:
            key = (prompt['id'], version)
            system = self._bodies.get(key)
            if system is None:
                response = await self._client.get(
                    f'{path}/{NAMESPACE}/{slug}/versions/{version}'
                )
                response.raise_for_status()
                body = response.json()
                if body['prompt_id'] != prompt['id']:
                    # The slug moved to another prompt after the list.
                    LOGGER.info('Skill %s changed; skipped', slug)
                    return None
                system = body['system']
                self._bodies.set(key, system)
            description = (
                ' '.join((prompt.get('description') or '').split())
                or prompt['name']
            )
            return fastmcp.skills.Skill(
                name=slug,
                description=description[:MAX_DESCRIPTION],
                instructions=system,
            )
        except (httpx2.HTTPError, ValueError, KeyError):
            # ValueError includes a slug that is not a valid skill name.
            LOGGER.warning('Could not load the skill %s', slug, exc_info=True)
            return None

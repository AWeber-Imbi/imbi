"""URL rules a link definition sets for the links that use it.

A link definition carries three flags: ``allow_query_parameters``,
``allow_authorization`` (a ``user:password@`` segment), and
``require_https``. :func:`violations` reports how a URL breaks them,
:func:`normalize` rewrites a URL to satisfy them (used to migrate stored
links when a definition changes), and :func:`validate_links` refuses a
project write whose new links break them.
"""

import collections.abc
import dataclasses
import typing
import urllib.parse

import fastapi
import pydantic

from imbi.common import graph, models


def _stored_default(flag: str) -> bool:
    """The value a stored definition that lacks ``flag`` reads as."""
    return bool(models.LinkDefinition.model_fields[flag].default)


@dataclasses.dataclass(frozen=True)
class LinkPolicy:
    """The URL rules of one link definition.

    The defaults are those of a definition stored before the rules
    existed, taken from :class:`imbi.common.models.LinkDefinition`: none
    of them restricts a link, so adding the rules changes nothing until
    an administrator turns one on.
    """

    allow_query_parameters: bool = _stored_default('allow_query_parameters')
    allow_authorization: bool = _stored_default('allow_authorization')
    require_https: bool = _stored_default('require_https')

    @classmethod
    def from_node(
        cls, node: collections.abc.Mapping[str, typing.Any]
    ) -> LinkPolicy:
        """Build from a stored node; a missing flag takes its default."""
        values = {
            flag: node[flag] is True
            for flag in FLAGS
            if node.get(flag) is not None
        }
        return cls(**values)

    def tightens(self, previous: LinkPolicy) -> bool:
        """Whether this policy refuses something ``previous`` allowed."""
        return (
            (
                previous.allow_query_parameters
                and not self.allow_query_parameters
            )
            or (previous.allow_authorization and not self.allow_authorization)
            or (self.require_https and not previous.require_https)
        )


#: The names of the URL rule flags, in declaration order.
FLAGS: tuple[str, ...] = tuple(f.name for f in dataclasses.fields(LinkPolicy))

#: The rules of a definition stored before the rules existed.
STORED_DEFAULT = LinkPolicy()

#: The rules a newly created link definition starts with.
NEW_DEFINITION = LinkPolicy(
    allow_query_parameters=True,
    allow_authorization=False,
    require_https=True,
)


def violations(url: str, policy: LinkPolicy) -> list[str]:
    """Return a description of each rule ``url`` breaks."""
    parts = urllib.parse.urlsplit(url)
    found: list[str] = []
    if policy.require_https and parts.scheme.lower() != 'https':
        found.append('must use https')
    if not policy.allow_authorization and '@' in parts.netloc:
        found.append('must not include an authorization segment')
    if not policy.allow_query_parameters and parts.query:
        found.append('must not include query parameters')
    return found


def normalize(url: str, policy: LinkPolicy) -> str:
    """Rewrite ``url`` to satisfy ``policy`` where it can.

    Upgrades ``http`` to ``https``, drops the authorization segment, and
    drops the query string, each only when the policy calls for it. A
    scheme other than ``http`` is left alone.
    """
    parts = urllib.parse.urlsplit(url)
    if policy.require_https and parts.scheme.lower() == 'http':
        parts = parts._replace(scheme='https')
    if not policy.allow_authorization and '@' in parts.netloc:
        parts = parts._replace(netloc=parts.netloc.rpartition('@')[2])
    if not policy.allow_query_parameters and parts.query:
        parts = parts._replace(query='')
    return urllib.parse.urlunsplit(parts)


async def load_policies(
    db: graph.Graph, org_slug: str
) -> dict[str, LinkPolicy]:
    """Return the policy of every link definition in the organization."""
    query: typing.LiteralString = """
    MATCH (ld:LinkDefinition)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    RETURN ld
    """
    records = await db.execute(query, {'org_slug': org_slug}, ['ld'])
    policies: dict[str, LinkPolicy] = {}
    for record in records:
        node = graph.parse_agtype(record['ld'])
        if not isinstance(node, dict):
            continue
        node_map = typing.cast('dict[str, typing.Any]', node)
        if node_map.get('slug'):
            policies[str(node_map['slug'])] = LinkPolicy.from_node(node_map)
    return policies


def _as_url(value: object) -> str:
    """Render a stored link as the API parses it, or as-is if it cannot.

    A request's links are ``AnyUrl`` values, which rewrite some strings
    (``http://host`` becomes ``http://host/``), so a stored link written
    by another path compares equal to the same link sent back.
    """
    if not value:
        return ''
    try:
        return str(pydantic.AnyUrl(str(value)))
    except pydantic.ValidationError:
        return str(value)


async def validate_links(
    db: graph.Graph,
    org_slug: str,
    links: collections.abc.Mapping[str, object],
    existing: collections.abc.Mapping[str, object] | None = None,
) -> None:
    """Refuse links that break their link definition's rules.

    Only links that are new or changed relative to ``existing`` are
    checked, so a stored link that predates a rule does not block an
    unrelated edit.

    Raises:
        fastapi.HTTPException: 400 naming each offending link.

    """
    existing = existing or {}
    changed = {
        slug: str(url)
        for slug, url in links.items()
        if url and str(url) != _as_url(existing.get(slug))
    }
    if not changed:
        return
    policies = await load_policies(db, org_slug)
    errors = [
        f'{slug}: {", ".join(problems)}'
        for slug, url in changed.items()
        if slug in policies and (problems := violations(url, policies[slug]))
    ]
    if errors:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Invalid links: {"; ".join(errors)}',
        )

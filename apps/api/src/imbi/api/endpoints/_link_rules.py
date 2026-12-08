"""Link definition URL rule check for Project Doctor.

Compares each of a project's links with the URL rules of its link
definition (see :mod:`imbi.api.link_policy`) and emits an
:class:`~imbi.common.plugins.base.AnalysisResultItem` for each link that
breaks them.  A link that :func:`~imbi.api.link_policy.normalize` can
bring in line carries a fix.

This is a *built-in* check, like the blueprint compliance check: it
queries the graph directly.  It catches the links that the best-effort
rewrite on a link definition edit failed to fix.  The caller wraps the
returned items into ``AnalysisResult`` objects (adding ``plugin_slug``
and ``plugin_id``).
"""

import logging

from imbi.api import link_policy
from imbi.api.endpoints._helpers import (
    ProjectLinksChangedError,
    read_project_links,
    update_project_link,
)
from imbi.common import graph
from imbi.common.plugins.base import (
    AnalysisResultItem,
    RemediationOffer,
    RemediationResult,
)

LOGGER = logging.getLogger(__name__)

LINK_RULES_PLUGIN_SLUG = 'link-rules'
LINK_RULES_PLUGIN_ID = 'built-in-link-rules'

# Remediation id prefix round-tripped through ``RemediationOffer.id``;
# the suffix is the link definition slug.
_NORMALIZE = 'normalize-link'


def _finding(
    link_slug: str, url: str, policy: link_policy.LinkPolicy
) -> AnalysisResultItem | None:
    """Return a finding for a link that breaks ``policy``, or ``None``.

    The description names the broken rules but not the URL, which can
    hold an authorization segment.
    """
    try:
        problems = link_policy.violations(url, policy)
    except ValueError:
        return AnalysisResultItem(
            slug=f'{LINK_RULES_PLUGIN_SLUG}:{link_slug}',
            title=f'Link cannot be parsed: {link_slug}',
            description=(
                f'The `{link_slug}` link is not a valid URL, so its link '
                f'definition rules cannot be checked. Edit the project '
                f'link to fix it.'
            ),
            status='warn',
        )
    if not problems:
        return None
    fixed = link_policy.normalize(url, policy)
    fixable = not link_policy.violations(fixed, policy)
    description = (
        f'The `{link_slug}` link {"; ".join(problems)}, by the URL '
        f'rules of its link definition.'
    )
    remediation = None
    if fixable:
        remediation = RemediationOffer(
            id=f'{_NORMALIZE}:{link_slug}',
            label=f'Rewrite the {link_slug} link to follow its rules',
            confirm=(
                f'Rewrite the `{link_slug}` link so it follows its rules? '
                f'The parts removed from it cannot be restored.'
            ),
            destructive=True,
        )
    else:
        description += ' Edit the project link to fix it.'
    return AnalysisResultItem(
        slug=f'{LINK_RULES_PLUGIN_SLUG}:{link_slug}',
        title=f'Link breaks its link definition rules: {link_slug}',
        description=description,
        status='warn',
        remediation=remediation,
    )


async def check_link_rules(
    db: graph.Graph, org_slug: str, project_id: str
) -> list[AnalysisResultItem]:
    """Return a finding for each project link that breaks its rules.

    Returns a single ``pass`` item when every link follows its rules,
    so the Doctor card always shows something for this check.
    """
    try:
        links = await read_project_links(db, project_id)
    except Exception:
        LOGGER.exception('Could not read the links of %s', project_id)
        return [
            AnalysisResultItem(
                slug=f'{LINK_RULES_PLUGIN_SLUG}:unreadable',
                title='Project links could not be read',
                description=(
                    'The project links could not be read, so they were '
                    'not checked against their link definition rules.'
                ),
                status='warn',
            )
        ]
    policies = await link_policy.load_policies(db, org_slug) if links else {}
    items = [
        item
        for link_slug, url in sorted(links.items())
        if url
        and link_slug in policies
        and (item := _finding(link_slug, url, policies[link_slug]))
    ]
    if items:
        return items
    return [
        AnalysisResultItem(
            slug=f'{LINK_RULES_PLUGIN_SLUG}:ok',
            title='Project links follow their link definition rules',
            description=(
                'Every link of the project follows the URL rules of its '
                'link definition.'
            ),
            status='pass',
        )
    ]


async def remediate_link_rules(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    remediation_id: str,
) -> RemediationResult:
    """Rewrite one project link to follow its link definition's rules.

    ``remediation_id`` is ``normalize-link:<link definition slug>``.
    Idempotent: returns a ``noop`` when the link already follows the
    rules or no longer exists.
    """
    action, _, link_slug = remediation_id.partition(':')
    if action != _NORMALIZE or not link_slug:
        return RemediationResult(
            status='failed',
            message=f'Unknown link rule remediation {remediation_id!r}.',
        )
    try:
        url = (await read_project_links(db, project_id)).get(link_slug)
    except Exception:
        LOGGER.exception('Could not read the links of %s', project_id)
        return RemediationResult(
            status='failed',
            message='The project links could not be read.',
        )
    if not url:
        return RemediationResult(
            status='noop',
            message=f'The project has no `{link_slug}` link.',
        )
    policy = (await link_policy.load_policies(db, org_slug)).get(link_slug)
    try:
        problems = policy is not None and link_policy.violations(url, policy)
    except ValueError:
        return RemediationResult(
            status='failed',
            message=(
                f'The `{link_slug}` link is not a valid URL. Edit the '
                f'project link to fix it.'
            ),
        )
    if policy is None or not problems:
        return RemediationResult(
            status='noop',
            message=f'The `{link_slug}` link already follows its rules.',
        )
    fixed = link_policy.normalize(url, policy)
    if link_policy.violations(fixed, policy):
        return RemediationResult(
            status='failed',
            message=(
                f'The `{link_slug}` link cannot be fixed automatically. '
                f'Edit the project link to fix it.'
            ),
        )
    try:
        await update_project_link(
            db, project_id, link_slug, fixed, expected=url
        )
    except ProjectLinksChangedError:
        return RemediationResult(
            status='failed',
            message=(
                f'The project links changed while fixing the '
                f'`{link_slug}` link. Run the check again.'
            ),
        )
    LOGGER.info(
        'Rewrote the %s link of %s to follow its rules', link_slug, project_id
    )
    return RemediationResult(
        status='fixed',
        message=f'Rewrote the `{link_slug}` link to follow its rules.',
    )

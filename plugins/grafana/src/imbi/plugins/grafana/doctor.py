"""Grafana project doctor.

Checks that the project has an ``EXISTS_IN`` edge to the Grafana
integration, that the plugin verified it, and that the edge and the
``grafana`` link match the integration options. The identifier is
the project ID, which the alert rules must carry in the label.

With the optional ``api_token``, the doctor also asks Grafana whether
the token works, whether alert rules carry the label, and whether a
dashboard has the ``<label>:<value>`` tag. Without it, it skips these
checks.
"""

from __future__ import annotations

import asyncio
import typing
import urllib.parse

from imbi.common.plugins import errors
from imbi.common.plugins.base import (
    AnalysisCapability,
    AnalysisResultItem,
    AnalysisResultStatus,
    PluginContext,
    RemediationOffer,
    RemediationResult,
    ServiceWriteback,
)
from imbi.plugins.grafana import links, steps

#: Write the edge and link for the project ID.
_LINK = 'link-project'
#: Rewrite an existing edge and link; does nothing without an edge.
_REFRESH = 'refresh-link'

_LINK_OFFER = RemediationOffer(
    id=_LINK,
    label='Link the project to Grafana',
    confirm=(
        'This writes the Grafana link of this project. The alert rules '
        'must carry the project ID in the configured label.'
    ),
    destructive=True,
)

#: Refresh an existing edge. The ``sync-fixes`` sweep may apply it: it
#: changes only the edge and the link in Imbi, not Grafana.
_REFRESH_OFFER = RemediationOffer(
    id=_REFRESH,
    label='Refresh the Grafana link',
    confirm=(
        'This rewrites the Grafana link of this project with the project '
        'ID and the configured label.'
    ),
    sweepable=True,
)


def _item(
    slug: str,
    title: str,
    status: AnalysisResultStatus,
    description: str,
    remediation: RemediationOffer | None = None,
) -> AnalysisResultItem:
    return AnalysisResultItem(
        slug=slug,
        title=title,
        status=status,
        description=description,
        remediation=remediation,
    )


def _count_rules(data: object, name: str, value: str) -> int:
    """Count the rules with the label. The filter is also applied here,
    because a Grafana without ``rule_matcher`` returns every rule."""
    groups = typing.cast(
        'list[dict[str, list[dict[str, typing.Any]]]]',
        typing.cast('dict[str, typing.Any]', data)['data']['groups'],
    )
    return sum(
        1
        for group in groups
        for rule in group.get('rules', [])
        if typing.cast('dict[str, str]', rule.get('labels') or {}).get(name)
        == value
    )


class GrafanaDoctor(AnalysisCapability):
    """Validate and repair the project's Grafana edge and link."""

    async def analyze(
        self, ctx: PluginContext, credentials: dict[str, str]
    ) -> list[AnalysisResultItem]:
        if not ctx.integration_slug:
            return [
                _item(
                    'exists-in',
                    'Grafana link',
                    'warn',
                    'This capability is not bound to an Integration.',
                )
            ]
        try:
            expected = links.writeback(ctx)
        except links.GrafanaConfigError as exc:
            return [_item('exists-in', 'Grafana link', 'warn', str(exc))]
        items = [self._check_link(ctx, expected)]
        if credentials.get('api_token', '').strip():
            items.extend(await self._check_grafana(ctx, credentials))
        return items

    @staticmethod
    async def _check_grafana(
        ctx: PluginContext, credentials: dict[str, str]
    ) -> list[AnalysisResultItem]:
        """Ask Grafana for the alert rules and dashboards of the project."""
        name = links.label(ctx)
        value = links.identifier(ctx)
        tag = f'`{name}:{value}`'
        pair = f'`{name}={value}`'
        try:
            rules, search = await asyncio.gather(
                steps.request(
                    ctx, credentials, 'GET', links.rules_path(name, value)
                ),
                steps.request(
                    ctx,
                    credentials,
                    'GET',
                    '/api/search?'
                    + urllib.parse.urlencode(
                        {'type': 'dash-db', 'tag': f'{name}:{value}'}
                    ),
                ),
            )
            count = _count_rules(rules, name, value)
            found = (
                len(typing.cast('list[object]', search))
                if isinstance(search, list)
                else None
            )
        except errors.PluginAuthenticationFailed as exc:
            return [_item('api-token', 'Grafana token', 'fail', str(exc))]
        except Exception as exc:  # noqa: BLE001 - report, do not fail the run
            return [
                _item(
                    'api-token',
                    'Grafana token',
                    'warn',
                    f'Could not reach Grafana: {exc}',
                )
            ]
        return [
            _item(
                'api-token',
                'Grafana token',
                'pass',
                'Grafana accepted the service account token.',
            ),
            _item(
                'alert-rules',
                'Grafana alert rules',
                'pass' if count else 'warn',
                f'{count} alert rule(s) carry {pair}.'
                if count
                else f'No alert rule carries {pair}, so Grafana '
                'sends no alerts for this project. Add the label to its '
                'rules.',
            ),
            _item(
                'dashboards',
                'Grafana dashboards',
                'warn',
                'Grafana returned an invalid search response.',
            )
            if found is None
            else _item(
                'dashboards',
                'Grafana dashboards',
                'pass' if found else 'warn',
                f'{found} dashboard(s) have the tag {tag}.'
                if found
                else f'No dashboard has the tag {tag}. Add the tag to the '
                'dashboards of this project.',
            ),
        ]

    @staticmethod
    def _check_link(
        ctx: PluginContext, expected: ServiceWriteback
    ) -> AnalysisResultItem:
        name = links.label(ctx)
        conn = links.connection(ctx)
        if links.matches(ctx, expected):
            return _item(
                'exists-in',
                'Grafana link',
                'pass',
                f'Linked to Grafana alert rules with '
                f'`{name}={expected.identifier}`.',
            )
        if conn is None:
            return _item(
                'exists-in',
                'Grafana link',
                'fail',
                'The project has no Grafana link, so the gateway cannot '
                'route Grafana deliveries to it. Use the Fix action to link '
                f'it as `{name}={expected.identifier}`.',
                _LINK_OFFER,
            )
        return _item(
            'exists-in',
            'Grafana link',
            'warn',
            f'The Grafana link `{name}={expected.identifier}` exists, but '
            'the edge or the alert rules link does not match the '
            'integration options. Use the Fix action to refresh it.',
            _REFRESH_OFFER,
        )

    async def remediate(
        self,
        ctx: PluginContext,
        credentials: dict[str, str],
        remediation_id: str,
    ) -> RemediationResult:
        if remediation_id not in (_LINK, _REFRESH):
            return await super().remediate(ctx, credentials, remediation_id)
        if remediation_id == _REFRESH and links.connection(ctx) is None:
            # The sweep must not create an edge that was deleted after
            # the analysis.
            return RemediationResult(
                status='noop', message='The project has no Grafana link.'
            )
        value = links.identifier(ctx)
        try:
            expected = links.writeback(ctx)
        except links.GrafanaConfigError as exc:
            return RemediationResult(status='failed', message=str(exc))
        if links.matches(ctx, expected):
            return RemediationResult(
                status='noop',
                message=f'Already linked as {links.label(ctx)}={value!r}.',
            )
        ctx.service_writeback = expected
        return RemediationResult(
            status='fixed',
            message=f'Linked the project as {links.label(ctx)}={value!r}.',
        )

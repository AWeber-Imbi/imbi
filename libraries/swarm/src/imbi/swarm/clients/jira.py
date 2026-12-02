# Moved from imbi-automations (ADR 0029): not yet clean under the
# repository lint rules.
# ruff: noqa: PLR0913
"""Jira Cloud REST API client, through the broker."""

import json
import logging
import typing

import httpx

from imbi.swarm import adf, broker, models

from . import http

LOGGER = logging.getLogger(__name__)


class Jira(http.BaseURLHTTPClient):
    """Jira Cloud REST v3 client through the broker.

    The broker calls the Jira integration that the agent is bound to,
    with its credential. ``domain`` is the Jira site, for browse URLs.
    """

    def __init__(self, config: models.Configuration, domain: str) -> None:
        super().__init__(config)
        self._base_url = f'{broker.BASE_URL}/jira'
        self._browse_base = f'https://{domain}/browse'
        self.add_header('Accept', 'application/json')

    def browse_url(self, key: str) -> str:
        """Return the Jira browse URL for an issue key."""
        return f'{self._browse_base}/{key}'

    async def create_issue(
        self,
        *,
        project_key: str,
        summary: str,
        issue_type: str = 'Task',
        description: str | None = None,
        labels: list[str] | None = None,
        components: list[str] | None = None,
        priority: str | None = None,
        extra_fields: dict[str, typing.Any] | None = None,
    ) -> models.JiraIssueCreated | broker.DryRunValue:
        """Create a Jira issue. Returns a ``DryRunValue`` in a dry run.

        `description` is accepted as a markdown string and converted to an
        Atlassian Document Format (ADF) document — callers should not
        hand-author ADF.
        """
        fields: dict[str, typing.Any] = {
            'project': {'key': project_key},
            'summary': summary,
            'issuetype': {'name': issue_type},
        }
        if description is not None:
            fields['description'] = adf.markdown_to_adf(description)
        if labels:
            fields['labels'] = labels
        if components:
            fields['components'] = [{'name': c} for c in components]
        if priority:
            fields['priority'] = {'name': priority}
        if extra_fields:
            fields.update(extra_fields)

        body = {'fields': fields}
        LOGGER.debug(
            'POST /rest/api/3/issue (project=%s, type=%s) body=%s',
            project_key,
            issue_type,
            json.dumps(body, default=str),
        )
        response = await self.post('/rest/api/3/issue', json=body)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError:
            safe_fields = dict(fields)
            if 'description' in safe_fields:
                safe_fields['description'] = '<redacted>'
            if 'summary' in safe_fields:
                safe_fields['summary'] = '<redacted>'
            LOGGER.error(
                'Failed to create Jira issue in %s: HTTP %d\n'
                'Request body (redacted): %s\n'
                'Response body (truncated): %s',
                project_key,
                response.status_code,
                json.dumps({'fields': safe_fields}, default=str),
                response.text[:2000],
            )
            raise
        return http.answer(response, models.JiraIssueCreated)

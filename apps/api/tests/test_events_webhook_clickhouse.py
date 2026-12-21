"""The ``webhook_id`` filter of the events list against a live ClickHouse."""

import json
import uuid

import fastapi

from apps.api.tests import support
from imbi.api.endpoints import events
from imbi.common import iggy, models


class WebhookFilterTestCase(support.LiveClickhouseTestCase):
    async def _list(
        self, webhook_id: str | None, org_id: str | None = None
    ) -> list[str]:
        request = fastapi.Request(
            {
                'type': 'http',
                'method': 'GET',
                'scheme': 'http',
                'server': ('test', 80),
                'path': '/organizations/eng/events/',
                'query_string': b'',
                'headers': [],
            }
        )
        response = await events._list_impl(
            request=request,
            forced_filters={'organization_id': org_id} if org_id else None,
            query_filters={'type': 'webhook'},
            webhook_id=webhook_id,
        )
        body = json.loads(bytes(response.body))
        return [row['id'] for row in body['data']]

    async def test_filters_integration_and_org_webhooks(self) -> None:
        integration_hook = f'wh-{uuid.uuid4().hex[:10]}'
        org_hook = f'wh-{uuid.uuid4().hex[:10]}'
        # The org webhook row has no project and no integration, as the
        # gateway records a delivery to a webhook with no integration.
        rows = [
            models.Event(
                project_id='p1',
                type='webhook',
                integration='github',
                metadata={'webhook_id': integration_hook},
            ),
            models.Event(
                project_id='',
                type='webhook',
                integration='',
                metadata={'webhook_id': org_hook},
            ),
        ]
        with support.sink_to_clickhouse():
            await iggy.publish('events', 'gateway', rows)

        self.assertEqual(await self._list(integration_hook), [rows[0].id])
        self.assertEqual(await self._list(org_hook), [rows[1].id])

    async def test_reads_only_the_deliveries_of_the_organization(self) -> None:
        org_a, org_b = (f'org-{uuid.uuid4().hex[:10]}' for _ in range(2))
        hook_a, hook_b = (f'wh-{uuid.uuid4().hex[:10]}' for _ in range(2))
        rows = [
            models.Event(
                project_id='',
                type='webhook',
                integration='',
                metadata={'webhook_id': hook},
                organization_id=org,
            )
            for org, hook in ((org_a, hook_a), (org_b, hook_b))
        ]
        with support.sink_to_clickhouse():
            await iggy.publish('events', 'gateway', rows)

        self.assertEqual(await self._list(None, org_a), [rows[0].id])
        # The webhook of organization B does not open its deliveries.
        self.assertEqual(await self._list(hook_b, org_a), [])

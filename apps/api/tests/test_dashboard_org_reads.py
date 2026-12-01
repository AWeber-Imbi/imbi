"""Dashboard counts against a live ClickHouse: rows of an organization
that is not the caller's do not count (#1162)."""

import datetime
import unittest
import uuid
import zoneinfo
from unittest import mock

from apps.api.tests import support
from imbi.api.endpoints import dashboard
from imbi.common import clickhouse, graph, iggy
from imbi.common.clickhouse import client


class DashboardOrgReadsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # The client binds to the loop that opened it; take a private
        # instance, as test_clickhouse_orgs does.
        self._previous = client.Clickhouse._instance
        client.Clickhouse._instance = None
        self.addAsyncCleanup(self._restore_singleton)
        await clickhouse.initialize()
        await clickhouse.setup_schema()

    async def _restore_singleton(self) -> None:
        await clickhouse.aclose()
        client.Clickhouse._instance = self._previous

    async def test_counts_only_the_caller_orgs(self) -> None:
        suffix = uuid.uuid4().hex
        own_org, other_org = f'org-{suffix}', f'other-{suffix}'
        own, other = f'project-{suffix}', f'other-project-{suffix}'
        now = datetime.datetime.now(datetime.UTC)
        with support.sink_to_clickhouse():
            await iggy.publish_rows(
                'events',
                'projects',
                [
                    {
                        'id': uuid.uuid4().hex,
                        'project_id': project,
                        'recorded_at': now,
                        'metadata': {},
                        'payload': {},
                        'organization_id': org,
                    }
                    for project, org in ((own, own_org), (other, other_org))
                ],
            )
            await iggy.publish_rows(
                'pull_requests',
                'github',
                [
                    {
                        'project_id': project,
                        'pr_id': uuid.uuid4().hex,
                        'pr_number': 1,
                        'title': 't',
                        'url': 'u',
                        'state': 'open',
                        'author': 'a',
                        'draft': False,
                        'merged': False,
                        'created_at': now,
                        'updated_at': now,
                        'additions': 0,
                        'deletions': 0,
                        'changed_files': 0,
                        'recorded_at': now,
                        'organization_id': org,
                    }
                    for project, org in ((own, own_org), (other, other_org))
                ],
            )
        # Both projects are active, so only the organization filter
        # keeps the other row out.
        db = mock.AsyncMock(spec=graph.Graph)
        db.execute.return_value = [{'id': f'"{own}"'}, {'id': f'"{other}"'}]
        with mock.patch.object(
            dashboard,
            'caller_org_ids',
            mock.AsyncMock(return_value=[own_org]),
        ):
            metrics = await dashboard.get_dashboard_metrics(
                db, mock.Mock(), zoneinfo.ZoneInfo('UTC')
            )
        self.assertEqual(1, metrics.events.total)
        self.assertEqual(1, metrics.pull_requests.total)

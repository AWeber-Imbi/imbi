"""The PR states of the To do list against a live ClickHouse."""

import datetime
import unittest
import uuid
from unittest import mock

from apps.api.tests import support
from imbi.api.endpoints import pull_requests, ticket_todo
from imbi.common import clickhouse, iggy
from imbi.common.clickhouse import client
from imbi.common.models import PullRequestRecord

NOW = datetime.datetime.now(datetime.UTC)


def _ago(days: int) -> datetime.datetime:
    return NOW - datetime.timedelta(days=days)


class TodoPullRequestsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._previous = client.Clickhouse._instance
        client.Clickhouse._instance = None
        self.addAsyncCleanup(self._restore_singleton)
        await clickhouse.initialize()
        await clickhouse.setup_schema()
        self.project = f'todo-{uuid.uuid4().hex[:10]}'
        # A project of another organization.
        self.other = f'todo-other-{uuid.uuid4().hex[:10]}'

    async def _restore_singleton(self) -> None:
        await clickhouse.aclose()
        client.Clickhouse._instance = self._previous

    def _pr(
        self,
        n: int,
        merged_days_ago: int | None,
        project: str | None = None,
    ) -> PullRequestRecord:
        merged = merged_days_ago is not None
        project = project or self.project
        return PullRequestRecord(
            project_id=project,
            pr_id=f'{project}-{n}',
            pr_number=n,
            title='PR',
            url=f'https://github.com/octo/{project}/pull/{n}',
            state='closed' if merged else 'open',
            author='octocat',
            draft=False,
            merged=merged,
            created_at=_ago(30),
            updated_at=_ago(1),
            merged_at=_ago(merged_days_ago) if merged else None,
            recorded_at=NOW,
        )

    async def test_states_and_unshipped(self) -> None:
        records = [
            self._pr(1, None),
            self._pr(2, 5),
            self._pr(3, 20),
            self._pr(4, 5, project=self.other),
        ]
        with support.sink_to_clickhouse():
            await iggy.publish('pull_requests', 'github', records)
        deployed = [
            (
                self.project,
                _ago(10).strftime('%Y-%m-%d %H:%M:%S.000'),
                'production',
            )
        ]
        urls = [r.url for r in records] + ['https://example.test/none']
        deploys = mock.AsyncMock(return_value=deployed)
        with (
            mock.patch.object(
                pull_requests,
                '_fetch_org_projects',
                mock.AsyncMock(return_value={self.project: 'Demo'}),
            ),
            mock.patch.object(
                pull_requests,
                '_last_terminal_deploys',
                deploys,
            ),
        ):
            found = await ticket_todo._pull_requests(
                mock.Mock(),
                'octo',
                urls,
                [{'slug': 'production', 'sort_order': 1, 'terminal': True}],
            )
        self.assertEqual(
            {(p.number, p.state, p.unshipped) for p in found.values()},
            {
                (1, 'open', False),
                (2, 'merged', True),
                (3, 'merged', False),
                # The PR of another organization, and an unsynced URL.
                (None, 'unknown', False),
            },
        )
        self.assertEqual('unknown', found[records[3].url].state)
        # Only the projects of the organization are read for deploys.
        self.assertEqual([self.project], deploys.call_args.args[1])
        self.assertEqual(['production'], deploys.call_args.args[2])

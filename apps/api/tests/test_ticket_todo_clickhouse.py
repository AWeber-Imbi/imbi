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

    async def _restore_singleton(self) -> None:
        await clickhouse.aclose()
        client.Clickhouse._instance = self._previous

    def _pr(self, n: int, merged_days_ago: int | None) -> PullRequestRecord:
        merged = merged_days_ago is not None
        return PullRequestRecord(
            project_id=self.project,
            pr_id=f'{self.project}-{n}',
            pr_number=n,
            title='PR',
            url=f'https://github.com/octo/{self.project}/pull/{n}',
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
        records = [self._pr(1, None), self._pr(2, 5), self._pr(3, 20)]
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
        with (
            mock.patch.object(
                pull_requests,
                '_fetch_terminal_environments',
                mock.AsyncMock(return_value={'production': 'Production'}),
            ),
            mock.patch.object(
                pull_requests,
                '_last_terminal_deploys',
                mock.AsyncMock(return_value=deployed),
            ),
        ):
            found = await ticket_todo._pull_requests(mock.Mock(), 'octo', urls)
        self.assertEqual(
            {(p.number, p.state, p.unshipped) for p in found.values()},
            {(1, 'open', False), (2, 'merged', True), (3, 'merged', False)},
        )

"""Grouped pull request counts against a live ClickHouse."""

import datetime
import unittest
import uuid
from unittest import mock

from apps.api.tests import support
from imbi.api.endpoints import pull_requests
from imbi.common import clickhouse, iggy
from imbi.common.clickhouse import client
from imbi.common.models import PullRequestRecord

NOW = datetime.datetime.now(datetime.UTC)


def _ago(days: int) -> datetime.datetime:
    return NOW - datetime.timedelta(days=days)


class PullRequestCountsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._previous = client.Clickhouse._instance
        client.Clickhouse._instance = None
        self.addAsyncCleanup(self._restore_singleton)
        await clickhouse.initialize()
        await clickhouse.setup_schema()
        suffix = uuid.uuid4().hex[:10]
        self.p1, self.p2, self.p3 = (f'{n}-{suffix}' for n in 'abc')
        self.n = 0

    async def _restore_singleton(self) -> None:
        await clickhouse.aclose()
        client.Clickhouse._instance = self._previous

    def _pr(
        self,
        project_id: str,
        *,
        merged_days_ago: int | None = None,
        draft: bool = False,
    ) -> PullRequestRecord:
        self.n += 1
        merged = merged_days_ago is not None
        return PullRequestRecord(
            project_id=project_id,
            pr_id=f'{project_id}-{self.n}',
            pr_number=self.n,
            title='PR',
            url='https://github.com/octo/demo/pull/1',
            state='closed' if merged else 'open',
            author='octocat',
            draft=draft,
            merged=merged,
            created_at=_ago(400),
            updated_at=_ago(1),
            merged_at=_ago(merged_days_ago) if merged else None,
            recorded_at=NOW,
        )

    async def test_counts_by_project_and_team_with_no_window(self) -> None:
        records = [
            self._pr(self.p1),
            self._pr(self.p1),
            self._pr(self.p1, draft=True),
            # Merged after the last deploy, outside the 90-day window.
            self._pr(self.p1, merged_days_ago=200),
            # Merged before the last deploy: shipped.
            self._pr(self.p1, merged_days_ago=310),
            self._pr(self.p2, merged_days_ago=5),
            # No terminal deploy: nothing to ship to.
            self._pr(self.p3),
            self._pr(self.p3, merged_days_ago=5),
        ]
        with support.sink_to_clickhouse():
            await iggy.publish('pull_requests', 'github', records)
        teams = {self.p1: 'team-a', self.p2: 'team-b', self.p3: 'team-a'}
        stamp = '%Y-%m-%d %H:%M:%S.000'
        deployed = [
            (self.p1, _ago(300).strftime(stamp), 'production'),
            (self.p2, _ago(10).strftime(stamp), 'production'),
        ]
        with (
            mock.patch.object(
                pull_requests,
                '_fetch_project_teams',
                mock.AsyncMock(return_value=teams),
            ),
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
            result = await pull_requests.get_pull_request_counts(
                'octo',
                mock.Mock(),
                mock.Mock(),
            )
        self.assertEqual(['production'], result.environments)
        by_project = {
            c.project_id: (c.open, c.unshipped) for c in result.projects
        }
        self.assertEqual(
            {self.p1: (2, 1), self.p2: (0, 1), self.p3: (1, 0)}, by_project
        )
        by_team = {c.team_slug: (c.open, c.unshipped) for c in result.teams}
        self.assertEqual({'team-a': (3, 1), 'team-b': (0, 1)}, by_team)
        # The paged list agrees when its window covers every merge.
        _, total = await pull_requests._list_pending_deploy(
            deployed=deployed, author=None, since=_ago(3650)
        )
        self.assertEqual(2, total)

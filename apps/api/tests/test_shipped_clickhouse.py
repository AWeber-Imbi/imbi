"""The pull requests of a commit range, against a live ClickHouse."""

import datetime
import uuid

from apps.api.tests import support
from imbi.api.workflows import shipped
from imbi.common import iggy
from imbi.common.models import CommitRecord, PullRequestRecord

T0 = datetime.datetime(2026, 12, 1, 18, 0, tzinfo=datetime.UTC)
SECOND = datetime.timedelta(seconds=1)
HOUR = datetime.timedelta(hours=1)


class MergedBetweenTestCase(support.LiveClickhouseTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.project_id = f'shipped-{uuid.uuid4().hex[:10]}'
        # Three merges, one hour apart.
        self.shas = [digit * 40 for digit in 'abc']
        commits = [
            CommitRecord(
                project_id=self.project_id,
                sha=sha,
                short_sha=sha[:7],
                ref='main',
                message='Merge',
                authored_at=T0 + HOUR * index,
                pushed_at=T0 + HOUR * index,
            )
            for index, sha in enumerate(self.shas)
        ]
        with support.sink_to_clickhouse():
            await iggy.publish('commits', 'github', commits)

    async def _merge(
        self, number: int, merged_at: datetime.datetime, sha: str = ''
    ) -> None:
        record = PullRequestRecord(
            project_id=self.project_id,
            pr_id=str(number),
            pr_number=number,
            title='PR',
            url=f'https://github.com/octo/demo/pull/{number}',
            state='closed',
            author='octocat',
            draft=False,
            merged=True,
            created_at=T0 - HOUR,
            updated_at=merged_at,
            merged_at=merged_at,
            merge_commit_sha=sha,
        )
        with support.sink_to_clickhouse():
            await iggy.publish('pull_requests', 'github', [record])

    async def _between(self, previous: str, sha: str) -> list[int]:
        rows = await shipped.PullRequests._merged_between(
            self.project_id, previous[:7], sha[:7], None
        )
        return [row['pr_number'] for row in rows]

    async def test_merged_at_after_the_merge_commit(self) -> None:
        """GitHub sets ``merged_at`` about one second after the commit
        time: each deployment has its own pull request, not the one
        of the deployment before it."""
        for index, sha in enumerate(self.shas):
            await self._merge(index + 1, T0 + HOUR * index + SECOND, sha)
        first, second, third = self.shas
        self.assertEqual(await self._between(first, second), [2])
        self.assertEqual(await self._between(second, third), [3])
        self.assertEqual(await self._between(first, third), [2, 3])

    async def test_unknown_merge_commit_uses_the_merge_time(self) -> None:
        half = HOUR / 2
        await self._merge(1, T0 + half)
        await self._merge(2, T0 + half + SECOND, 'd' * 40)
        await self._merge(3, T0 + HOUR + half)
        self.assertEqual(
            await self._between(self.shas[0], self.shas[1]), [1, 2]
        )

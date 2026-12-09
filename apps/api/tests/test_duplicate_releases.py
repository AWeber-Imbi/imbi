"""Tests for the duplicate-release check and merge, on the real graph."""

from __future__ import annotations

import unittest
import uuid

from imbi.api import duplicate_releases
from imbi.api.release_promote import service as release_promote_service
from imbi.common import graph


class MergeDuplicateReleasesTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.p = f'proj-{uuid.uuid4().hex[:10]}'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self.graph.close)
        # Two Releases of tag 1.0.0 (the newer one has a deployment and a
        # blocker), one of 2.0.0, and one untagged.
        await self._run(
            """
            CREATE (p:Project {{id: {p}}}),
                   (env:Environment {{id: {p} + '-env'}}),
                   (p)-[:HAS_RELEASE]->(old:Release {{id: {p} + '-old',
                       tag: '1.0.0', created_at: '2026-01-01'}}),
                   (p)-[:HAS_RELEASE]->(new:Release {{id: {p} + '-new',
                       tag: '1.0.0', created_at: '2026-02-01'}}),
                   (p)-[:HAS_RELEASE]->(:Release {{id: {p} + '-two',
                       tag: '2.0.0', created_at: '2026-01-01'}}),
                   (p)-[:HAS_RELEASE]->(:Release {{id: {p} + '-untagged',
                       committish: 'abc1234'}}),
                   (new)-[:HAS_DEPLOYMENT]->(:Deployment {{id: {p} + '-d'}}),
                   (new)-[:BLOCKED_BY]->(:Blocker {{id: {p} + '-b'}}),
                   (new)-[:DEPLOYED_TO]->(env)
            """
        )
        self.addAsyncCleanup(self._cleanup)

    async def _run(self, query: str) -> list[dict[str, object]]:
        return await self.graph.execute(
            query + ' RETURN 1 AS ok', {'p': self.p}, ['ok']
        )

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (n) WHERE n.id STARTS WITH {p} DETACH DELETE n'
            ' RETURN 1 AS ok',
            {'p': self.p},
            ['ok'],
        )

    async def _ids(self) -> list[str]:
        rows = await self.graph.execute(
            'MATCH (:Project {{id: {p}}})-[:HAS_RELEASE]->(r:Release)'
            ' RETURN r.id AS id',
            {'p': self.p},
            ['id'],
        )
        return sorted(str(graph.parse_agtype(r['id'])) for r in rows)

    async def test_dry_run_changes_nothing(self) -> None:
        before = await self._ids()
        summary = await duplicate_releases.merge_duplicate_releases(
            self.graph, self.p, dry_run=True
        )
        self.assertEqual(
            duplicate_releases.DuplicateSummary(tags=1, duplicates=1),
            summary,
        )
        self.assertEqual(before, await self._ids())

    async def test_merges_into_the_oldest_and_moves_the_edges(self) -> None:
        summary = await duplicate_releases.merge_duplicate_releases(
            self.graph, self.p
        )
        self.assertEqual(1, summary.merged)
        self.assertEqual(
            sorted(f'{self.p}-{s}' for s in ('old', 'two', 'untagged')),
            await self._ids(),
        )
        rows = await self.graph.execute(
            'MATCH (r:Release {{id: {rid}}})'
            ' OPTIONAL MATCH (r)-[:HAS_DEPLOYMENT]->(d:Deployment)'
            ' OPTIONAL MATCH (r)-[:BLOCKED_BY]->(b:Blocker)'
            ' OPTIONAL MATCH (r)-[:DEPLOYED_TO]->(e:Environment)'
            ' RETURN d.id AS d, b.id AS b, e.id AS e',
            {'rid': f'{self.p}-old'},
            ['d', 'b', 'e'],
        )
        self.assertEqual(
            [f'{self.p}-d', f'{self.p}-b', f'{self.p}-env'],
            [graph.parse_agtype(rows[0][k]) for k in ('d', 'b', 'e')],
        )
        # A second run finds nothing to do.
        self.assertEqual(
            duplicate_releases.DuplicateSummary(),
            await duplicate_releases.merge_duplicate_releases(
                self.graph, self.p
            ),
        )

    async def _building_since(self, at: str) -> None:
        await self.graph.execute(
            'MATCH (r:Release {{id: {rid}}})'
            " SET r.promote_status = 'building', r.promote_at = {at}"
            ' RETURN 1 AS ok',
            {'rid': f'{self.p}-new', 'at': at},
            ['ok'],
        )

    async def test_skips_a_tag_with_a_promote_in_flight(self) -> None:
        """The promote holds an id the merge could delete."""
        await self._building_since(release_promote_service.now_iso())
        summary = await duplicate_releases.merge_duplicate_releases(
            self.graph, self.p
        )
        self.assertEqual(
            duplicate_releases.DuplicateSummary(
                tags=1, duplicates=1, skipped=1
            ),
            summary,
        )
        self.assertIn(f'{self.p}-old', await self._ids())
        self.assertIn(f'{self.p}-new', await self._ids())

    async def test_merges_a_tag_whose_promote_status_is_stale(self) -> None:
        """No watcher finishes a stale status, so it must not block."""
        await self._building_since('2000-01-01T00:00:00+00:00')
        summary = await duplicate_releases.merge_duplicate_releases(
            self.graph, self.p
        )
        self.assertEqual(1, summary.merged)
        self.assertNotIn(f'{self.p}-new', await self._ids())

    async def test_empty_tags_are_not_duplicates(self) -> None:
        """PATCH can store '' on releases of different commits."""
        await self._run(
            """
            MATCH (p:Project {{id: {p}}})
            CREATE (p)-[:HAS_RELEASE]->(:Release {{id: {p} + '-e1',
                       tag: '', committish: 'aaaaaaa'}}),
                   (p)-[:HAS_RELEASE]->(:Release {{id: {p} + '-e2',
                       tag: '', committish: 'bbbbbbb'}})
            """
        )
        summary = await duplicate_releases.merge_duplicate_releases(
            self.graph, self.p
        )
        self.assertEqual(1, summary.tags)
        self.assertIn(f'{self.p}-e1', await self._ids())
        self.assertIn(f'{self.p}-e2', await self._ids())

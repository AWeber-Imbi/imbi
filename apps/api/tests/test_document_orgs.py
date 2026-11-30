"""Tests for the document organization backfill, on the real graph."""

import unittest
import uuid
from unittest import mock

from imbi.api import document_orgs
from imbi.common import graph


class BackfillTestCase(unittest.IsolatedAsyncioTestCase):
    """Org A has a project, a project type and a user in A only; the
    user ``many`` is in A and B. Each document has no org edge."""

    async def asyncSetUp(self) -> None:
        s = uuid.uuid4().hex[:10]
        self.p = {
            'a': f'doa-{s}',
            'b': f'dob-{s}',
            'team': f'dot-{s}',
            'proj': f'dop-{s}',
            'ptype': f'dopt-{s}',
            'one': f'one-{s}@example.com',
            'many': f'many-{s}@example.com',
            'd_proj': f'dd-proj-{s}',
            'd_ptype': f'dd-ptype-{s}',
            'd_one': f'dd-one-{s}',
            'd_many': f'dd-many-{s}',
            'd_orphan': f'dd-orphan-{s}',
            'd_linked': f'dd-linked-{s}',
        }
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (a:Organization {{id: {a}, slug: {a}, name: {a}}})
            CREATE (b:Organization {{id: {b}, slug: {b}, name: {b}}})
            CREATE (t:Team {{id: {team}, slug: {team}, name: {team}}})
            CREATE (t)-[:BELONGS_TO]->(a)
            CREATE (p:Project {{id: {proj}, slug: {proj}, name: {proj}}})
            CREATE (p)-[:OWNED_BY]->(t)
            CREATE (pt:ProjectType {{id: {ptype}, slug: {ptype},
                                     name: {ptype}}})
            CREATE (pt)-[:BELONGS_TO]->(a)
            CREATE (one:User {{id: {one}, email: {one}}})
            CREATE (one)-[:MEMBER_OF]->(a)
            CREATE (many:User {{id: {many}, email: {many}}})
            CREATE (many)-[:MEMBER_OF]->(a)
            CREATE (many)-[:MEMBER_OF]->(b)
            CREATE (:Document {{id: {d_proj}}})-[:ATTACHED_TO]->(p)
            CREATE (:Document {{id: {d_ptype}}})-[:ATTACHED_TO]->(pt)
            CREATE (:Document {{id: {d_one}}})-[:ATTACHED_TO]->(one)
            CREATE (:Document {{id: {d_many}}})-[:ATTACHED_TO]->(many)
            CREATE (:Document {{id: {d_orphan}}})
            CREATE (l:Document {{id: {d_linked}}})-[:ATTACHED_TO]->(many)
            CREATE (l)-[:BELONGS_TO]->(b)
            RETURN 1 AS ok
            """,
            self.p,
            ['ok'],
        )

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': list(self.p.values())},
            ['ok'],
        )
        await self.graph.close()

    async def orgs(self, document_id: str) -> list[str]:
        records = await self.graph.execute(
            'MATCH (:Document {{id: {id}}})-[:BELONGS_TO]->(o:Organization)'
            ' RETURN o.id AS id',
            {'id': document_id},
            ['id'],
        )
        return sorted(str(graph.parse_agtype(r['id'])) for r in records)

    async def test_backfill(self) -> None:
        with self.assertLogs('imbi.api.document_orgs', 'WARNING') as logs:
            await document_orgs.backfill(self.graph)
        a, b = self.p['a'], self.p['b']
        self.assertEqual(await self.orgs(self.p['d_proj']), [a])
        self.assertEqual(await self.orgs(self.p['d_ptype']), [a])
        self.assertEqual(await self.orgs(self.p['d_one']), [a])
        self.assertEqual(await self.orgs(self.p['d_many']), [])
        self.assertEqual(await self.orgs(self.p['d_orphan']), [])
        self.assertEqual(await self.orgs(self.p['d_linked']), [b])
        logged = '\n'.join(logs.output)
        self.assertIn(self.p['d_many'], logged)
        self.assertIn(self.p['d_orphan'], logged)

    async def test_second_run_links_nothing_more(self) -> None:
        with self.assertLogs('imbi.api.document_orgs', 'WARNING'):
            await document_orgs.backfill(self.graph)
        with self.assertLogs('imbi.api.document_orgs', 'WARNING'):
            self.assertEqual(await document_orgs.backfill(self.graph), 0)
        self.assertEqual(await self.orgs(self.p['d_proj']), [self.p['a']])


class ClickHouseOperationTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_clickhouse_operation_calls_its_backfill(self) -> None:
        from imbi.api.maintenance import registry

        definition = registry.OPERATIONS['document-clickhouse-org-backfill']
        self.assertFalse(definition.items_are_projects)
        db, ctx = mock.AsyncMock(), mock.Mock()
        with mock.patch.object(
            document_orgs,
            'clickhouse_backfill',
            mock.AsyncMock(return_value=5),
        ) as backfill:
            items = await definition.enumerate(db)
            outcome = await definition.execute(
                db, mock.AsyncMock(), items[0], ctx=ctx
            )
        self.assertEqual(outcome, 'succeeded')
        backfill.assert_awaited_once_with(db)
        self.assertEqual(ctx.log.record.call_args.kwargs['changed'], 5)

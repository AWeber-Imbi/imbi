"""Document org scope on the real graph: the ``BELONGS_TO`` edge."""

import unittest
import uuid
from unittest import mock

import psycopg

from imbi.api.endpoints import _document_scope, documents, search
from imbi.common import graph


class DocumentOrgScopeTestCase(unittest.IsolatedAsyncioTestCase):
    """Org A has a project (with a document, a thread and a comment), an
    archived project (with a document), a user document of a user who
    left A, and a user document of a deleted user (no attachment). Org B
    has one document."""

    async def asyncSetUp(self) -> None:
        s = uuid.uuid4().hex[:10]
        self.p = {
            'a': f'sca-{s}',
            'b': f'scb-{s}',
            'team': f'sct-{s}',
            'proj': f'scp-{s}',
            'old': f'sco-{s}',
            'pt_b': f'scpt-{s}',
            'gone': f'gone-{s}@example.com',
            'd_proj': f'sd-proj-{s}',
            'd_old': f'sd-old-{s}',
            'd_gone': f'sd-gone-{s}',
            'd_deleted': f'sd-deleted-{s}',
            'd_b': f'sd-b-{s}',
            'thread': f'sth-{s}',
            'comment': f'scm-{s}',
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
            CREATE (o:Project {{id: {old}, slug: {old}, name: {old},
                                archived: true}})
            CREATE (o)-[:OWNED_BY]->(t)
            CREATE (pt:ProjectType {{id: {pt_b}, slug: {pt_b},
                                     name: {pt_b}}})
            CREATE (pt)-[:BELONGS_TO]->(b)
            CREATE (gone:User {{id: {gone}, email: {gone}}})
            CREATE (dp:Document {{id: {d_proj}, title: 'p'}})
            CREATE (dp)-[:ATTACHED_TO]->(p)
            CREATE (dp)-[:BELONGS_TO]->(a)
            CREATE (dold:Document {{id: {d_old}, title: 'o'}})
            CREATE (dold)-[:ATTACHED_TO]->(o)
            CREATE (dold)-[:BELONGS_TO]->(a)
            CREATE (dg:Document {{id: {d_gone}, title: 'g'}})
            CREATE (dg)-[:ATTACHED_TO]->(gone)
            CREATE (dg)-[:BELONGS_TO]->(a)
            CREATE (dd:Document {{id: {d_deleted}, title: 'd'}})
            CREATE (dd)-[:BELONGS_TO]->(a)
            CREATE (db:Document {{id: {d_b}, title: 'b'}})
            CREATE (db)-[:ATTACHED_TO]->(pt)
            CREATE (db)-[:BELONGS_TO]->(b)
            CREATE (th:CommentThread {{id: {thread}}})
            CREATE (th)-[:ON_DOCUMENT]->(dp)
            CREATE (:Comment {{id: {comment}}})-[:IN_THREAD]->(th)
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

    async def ids(self, query: str, org: str) -> set[str]:
        records = await self.graph.execute(query, {'org_slug': org}, ['id'])
        return {str(graph.parse_agtype(r['id'])) for r in records}

    async def test_all_in_org_follows_the_edge(self) -> None:
        query = _document_scope.ALL_IN_ORG + '    RETURN DISTINCT d.id AS id'
        mine = {
            self.p['d_proj'],
            self.p['d_old'],
            self.p['d_gone'],
            self.p['d_deleted'],
        }
        self.assertEqual(await self.ids(query, self.p['a']) & self.all, mine)
        self.assertEqual(
            await self.ids(query, self.p['b']) & self.all, {self.p['d_b']}
        )

    @property
    def all(self) -> set[str]:
        return {
            self.p['d_proj'],
            self.p['d_old'],
            self.p['d_gone'],
            self.p['d_deleted'],
            self.p['d_b'],
        }

    async def test_search_scope_skips_archived_project_documents(
        self,
    ) -> None:
        node_ids = await search._get_org_node_ids(self.graph, self.p['a'])
        assert node_ids is not None
        self.assertIn(self.p['d_proj'], node_ids)
        self.assertIn(self.p['d_gone'], node_ids)
        self.assertIn(self.p['d_deleted'], node_ids)
        self.assertIn(self.p['comment'], node_ids)
        self.assertNotIn(self.p['d_old'], node_ids)
        self.assertNotIn(self.p['d_b'], node_ids)

    async def test_delete_attached_removes_documents_and_comments(
        self,
    ) -> None:
        with mock.patch.object(
            documents._search_index, 'drop', mock.AsyncMock()
        ) as drop:
            records = await documents.delete_attached(
                self.graph,
                'MATCH (target:Project {{id: {project_id}}})',
                {'project_id': self.p['proj']},
                'MATCH (p:Project {{id: {project_id}}}) '
                'DETACH DELETE p RETURN 1 AS ok',
                ['ok'],
                'test-lock',
            )
        self.assertEqual(len(records), 1)
        remaining = await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} RETURN n.id AS id',
            {
                'ids': [
                    self.p['d_proj'],
                    self.p['thread'],
                    self.p['comment'],
                    self.p['d_old'],
                ]
            },
            ['id'],
        )
        self.assertEqual(
            {str(graph.parse_agtype(r['id'])) for r in remaining},
            {self.p['d_old']},
        )
        dropped = {c.args[2] for c in drop.await_args_list}
        self.assertEqual(dropped, {self.p['d_proj'], self.p['comment']})

    async def test_delete_attached_rolls_back_when_delete_fails(
        self,
    ) -> None:
        with self.assertRaises(psycopg.Error):
            await documents.delete_attached(
                self.graph,
                'MATCH (target:Project {{id: {project_id}}})',
                {'project_id': self.p['proj']},
                'MATCH (p:Project {{id: {project_id}}}) '
                'RETURN no_such_function(p) AS ok',
                ['ok'],
                'test-lock',
            )
        remaining = await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} RETURN n.id AS id',
            {'ids': [self.p['d_proj'], self.p['thread'], self.p['comment']]},
            ['id'],
        )
        self.assertEqual(len(remaining), 3)

    async def test_delete_attached_rolls_back_when_nothing_deleted(
        self,
    ) -> None:
        records = await documents.delete_attached(
            self.graph,
            'MATCH (target:Project {{id: {project_id}}})',
            {'project_id': self.p['proj']},
            'MATCH (p:Project {{id: {project_id}}}) '
            'WHERE false RETURN 1 AS ok',
            ['ok'],
            'test-lock',
        )
        self.assertEqual(records, [])
        remaining = await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} RETURN n.id AS id',
            {'ids': [self.p['d_proj'], self.p['thread'], self.p['comment']]},
            ['id'],
        )
        self.assertEqual(len(remaining), 3)

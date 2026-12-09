"""Run the organization project-graph query against a real AGE graph."""

import unittest
import uuid
from unittest import mock

from imbi.api.endpoints import projects
from imbi.common import graph


class ProjectsGraphTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        s = uuid.uuid4().hex[:10]
        self.ids = {
            k: f'pg-{k}-{s}'
            for k in 'org org2 team team2 api p1 p2 p3 p4'.split()
        }
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (o2:Organization {{id: {org2}, slug: {org2},
                                      name: {org2}}})
            CREATE (t:Team {{id: {team}, slug: {team}, name: {team}}})
            CREATE (t2:Team {{id: {team2}, slug: {team2}, name: {team2}}})
            CREATE (t)-[:BELONGS_TO]->(o)
            CREATE (t2)-[:BELONGS_TO]->(o2)
            CREATE (api:ProjectType {{id: {api}, slug: {api}, name: {api},
                                      icon: 'server'}})
            CREATE (p1:Project {{id: {p1}, slug: 'a', name: 'A'}})
            CREATE (p2:Project {{id: {p2}, slug: 'b', name: 'B'}})
            CREATE (p3:Project {{id: {p3}, slug: 'c', name: 'C',
                                 archived: true}})
            CREATE (p4:Project {{id: {p4}, slug: 'd', name: 'D'}})
            CREATE (p1)-[:OWNED_BY]->(t)
            CREATE (p2)-[:OWNED_BY]->(t)
            CREATE (p3)-[:OWNED_BY]->(t)
            CREATE (p4)-[:OWNED_BY]->(t2)
            CREATE (p1)-[:TYPE]->(api)
            CREATE (p1)-[:DEPENDS_ON]->(p2)
            CREATE (p1)-[:DEPENDS_ON]->(p3)
            CREATE (p2)-[:DEPENDS_ON]->(p4)
            RETURN o.id AS id
            """,
            self.ids,
            ['id'],
        )

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n',
            {'ids': list(self.ids.values())},
        )
        await self.graph.close()

    async def test_nodes_and_edges_in_org(self) -> None:
        """Archived and other-org projects are neither nodes nor edges."""
        result = await projects.get_projects_graph(
            self.ids['org'], self.graph, mock.Mock()
        )
        nodes = {n.id: n for n in result.nodes}
        self.assertEqual(set(nodes), {self.ids['p1'], self.ids['p2']})
        self.assertEqual(
            [(t.slug, t.icon) for t in nodes[self.ids['p1']].project_types],
            [(self.ids['api'], 'server')],
        )
        self.assertEqual(nodes[self.ids['p2']].project_types, [])
        self.assertEqual(
            [(e.source, e.target) for e in result.edges],
            [(self.ids['p1'], self.ids['p2'])],
        )

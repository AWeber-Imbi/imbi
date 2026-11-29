"""Run the bulk-update match query against a real AGE graph."""

import unittest
import uuid
from unittest import mock

from imbi.api import blueprint_attributes
from imbi.api.endpoints import projects
from imbi.common import graph


class BulkMatchGraphTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        s = uuid.uuid4().hex[:10]
        self.ids = {
            k: f'bulk-{k}-{s}'
            for k in (
                'org',
                'team',
                'other_team',
                'api',
                'lib',
                'p1',
                'p2',
                'p3',
                'p4',
            )
        }
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (t:Team {{id: {team}, slug: {team}, name: {team}}})
            CREATE (t2:Team {{id: {other_team}, slug: {other_team},
                              name: {other_team}}})
            CREATE (t)-[:BELONGS_TO]->(o)
            CREATE (t2)-[:BELONGS_TO]->(o)
            CREATE (api:ProjectType {{id: {api}, slug: {api}, name: {api}}})
            CREATE (lib:ProjectType {{id: {lib}, slug: {lib}, name: {lib}}})
            CREATE (p1:Project {{id: {p1}, slug: 'a', name: 'A',
                                 language: 'python'}})
            CREATE (p2:Project {{id: {p2}, slug: 'b', name: 'B',
                                 language: 'go'}})
            CREATE (p3:Project {{id: {p3}, slug: 'c', name: 'C',
                                 language: 'python', archived: true}})
            CREATE (p4:Project {{id: {p4}, slug: 'd', name: 'D',
                                 language: 'python'}})
            CREATE (p1)-[:OWNED_BY]->(t)
            CREATE (p2)-[:OWNED_BY]->(t)
            CREATE (p3)-[:OWNED_BY]->(t)
            CREATE (p4)-[:OWNED_BY]->(t2)
            CREATE (p1)-[:TYPE]->(api)
            CREATE (p2)-[:TYPE]->(api)
            CREATE (p3)-[:TYPE]->(api)
            CREATE (p4)-[:TYPE]->(lib)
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

    async def match(self, **filters: object) -> list[str]:
        data = projects.BulkProjectUpdate(**filters)
        whitelist = {
            'language': blueprint_attributes.FilterableAttribute(
                field='language', type='string'
            )
        }
        with (
            mock.patch.object(
                blueprint_attributes, 'project_blueprints', return_value=[]
            ),
            mock.patch.object(
                blueprint_attributes, 'resolve', return_value=whitelist
            ),
        ):
            refs = await projects._bulk_match(
                self.graph, self.ids['org'], data
            )
        return [r.slug for r in refs]

    async def test_no_filter_skips_archived(self) -> None:
        self.assertEqual(await self.match(), ['a', 'b', 'd'])

    async def test_include_archived(self) -> None:
        self.assertEqual(
            await self.match(include_archived=True), ['a', 'b', 'c', 'd']
        )

    async def test_project_type(self) -> None:
        self.assertEqual(
            await self.match(project_type=self.ids['api']), ['a', 'b']
        )

    async def test_team(self) -> None:
        self.assertEqual(
            await self.match(team=[self.ids['other_team']]), ['d']
        )

    async def test_all_filters_combine(self) -> None:
        self.assertEqual(
            await self.match(
                project_type=self.ids['api'],
                project_ids=[self.ids['p1'], self.ids['p2'], self.ids['p4']],
                filters=['language:eq:python'],
            ),
            ['a'],
        )

    async def test_empty_selectors_match_nothing(self) -> None:
        self.assertEqual(await self.match(project_ids=[]), [])
        self.assertEqual(await self.match(team=[]), [])

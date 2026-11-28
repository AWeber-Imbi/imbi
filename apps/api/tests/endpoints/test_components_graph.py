"""The per-organization governance queries of
:mod:`imbi.api.endpoints.components` against a real AGE graph (#1044).

Organizations ``a`` and ``b`` both use one component version. What
``a`` records (mark, note, advisory) must not show in ``b``.
"""

import re
import unittest
import uuid
from unittest import mock

from imbi.api import component_governance_orgs
from imbi.api.endpoints import components
from imbi.common import graph


def _returns(query: str) -> list[str]:
    """The column names of the RETURN clause: AGE needs all of them."""
    _, _, tail = query.rpartition('RETURN ')
    return re.findall(r'AS (\w+)', tail)


class GovernanceGraphTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        suffix = uuid.uuid4().hex[:10]
        self.ids = {
            name: f'cg-{name}-{suffix}'
            for name in ('a', 'b', 'component', 'release')
        }
        self.cve = f'CVE-2099-{suffix}'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (:Organization {{id: {a}, slug: {a}, name: {a}}})
            CREATE (:Organization {{id: {b}, slug: {b}, name: {b}}})
            CREATE (c:Component {{id: {component}, purl_name: {component},
                                  name: {component}, ecosystem: 'npm'}})
            CREATE (cr:ComponentRelease {{id: {release}, version: '1.0.0'}})
            CREATE (c)-[:HAS_RELEASE]->(cr)
            RETURN c.id AS id
            """,
            self.ids,
            ['id'],
        )

    async def _cleanup(self) -> None:
        await self.graph.execute(
            """
            MATCH (cr:ComponentRelease {{id: {release}}})-[:HAS_NOTE]->(n)
            DETACH DELETE n
            """,
            self.ids,
        )
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n',
            {'ids': list(self.ids.values())},
        )
        await self.graph.execute(
            'MATCH (a:Advisory {{cve_id: {cve}}}) DETACH DELETE a',
            {'cve': self.cve},
        )
        await self.graph.close()

    async def run_query(
        self, query: str, org: str, keep: list[str], **params: object
    ) -> list[dict]:
        """Run ``query`` for ``org`` and keep the ``keep`` columns."""
        rows = await self.graph.execute(
            query, {'org_id': self.ids[org], **params}, _returns(query)
        )
        return [{k: graph.parse_agtype(row[k]) for k in keep} for row in rows]

    async def versions(self, org: str) -> list[dict]:
        return await self.run_query(
            components._COMPONENT_VERSIONS,
            org,
            ['component_release_id', 'version_status', 'version_status_by'],
            component_id=self.ids['component'],
        )

    async def header(self, org: str) -> dict:
        (row,) = await self.run_query(
            components._GET_COMPONENT,
            org,
            ['status', 'version_count'],
            component_id=self.ids['component'],
        )
        return row

    async def governed(self, org: str) -> set[tuple]:
        out: set[tuple] = set()
        for query in components._GOVERNED_VERSIONS:
            for row in await self.run_query(
                query,
                org,
                ['component_release_id', 'component_status', 'version_status'],
            ):
                out.add(tuple(row.values()))
        return out

    async def test_marks_are_per_organization(self) -> None:
        await self.run_query(
            components.SET_COMPONENT_MARK,
            'a',
            ['id'],
            target_id=self.ids['component'],
            status='deprecated',
            status_at='2026-11-28T00:00:00+00:00',
            status_by='me@example.com',
        )
        await self.run_query(
            components.SET_RELEASE_MARK,
            'a',
            ['id'],
            target_id=self.ids['release'],
            status='forbidden',
            status_at='2026-11-28T00:00:00+00:00',
            status_by='me@example.com',
        )
        self.assertEqual(
            await self.header('a'),
            {'status': 'deprecated', 'version_count': 1},
        )
        self.assertEqual(
            await self.header('b'), {'status': None, 'version_count': 1}
        )
        self.assertEqual(
            (await self.versions('a'))[0]['version_status'], 'forbidden'
        )
        self.assertIsNone((await self.versions('b'))[0]['version_status'])
        self.assertEqual(
            await self.governed('a'),
            {(self.ids['release'], 'deprecated', 'forbidden')},
        )
        self.assertEqual(await self.governed('b'), set())

        # A re-mark updates the one edge; a clear deletes it.
        await self.run_query(
            components.SET_RELEASE_MARK,
            'a',
            ['id'],
            target_id=self.ids['release'],
            status='deprecated',
            status_at='2026-11-29T00:00:00+00:00',
            status_by='me@example.com',
        )
        self.assertEqual(len(await self.versions('a')), 1)
        for query, target in (
            (components._CLEAR_COMPONENT_MARK, 'component'),
            (components._CLEAR_RELEASE_MARK, 'release'),
        ):
            await self.graph.execute(
                query,
                {'org_id': self.ids['a'], 'target_id': self.ids[target]},
            )
        self.assertIsNone((await self.header('a'))['status'])
        self.assertEqual(await self.governed('a'), set())

    async def test_notes_are_per_organization(self) -> None:
        await self.run_query(
            components.CREATE_NOTE,
            'a',
            ['id'],
            component_release_id=self.ids['release'],
            note_id=f'{self.ids["release"]}-n1',
            author='me@example.com',
            body='Pinned until the fix ships.',
            now='2026-11-28T00:00:00+00:00',
        )
        params = {'component_release_id': self.ids['release']}
        listed = {
            org: await self.run_query(
                components._LIST_NOTES, org, ['body'], **params
            )
            for org in ('a', 'b')
        }
        self.assertEqual(
            listed['a'], [{'body': 'Pinned until the fix ships.'}]
        )
        self.assertEqual(listed['b'], [])
        counts = await self.run_query(
            components._NOTE_COUNTS_FOR_RELEASES,
            'b',
            ['note_count'],
            ids=[self.ids['release']],
        )
        self.assertEqual(counts, [])

    async def upsert(self, org: str, title: str) -> None:
        await self.run_query(
            components.UPSERT_ADVISORY,
            org,
            ['cve_id'],
            component_release_id=self.ids['release'],
            cve_id=self.cve,
            advisory_id=uuid.uuid4().hex,
            url=f'https://example.com/{org}',
            title=title,
            created_by=f'{org}@example.com',
            now='2026-11-28T00:00:00+00:00',
        )

    async def advisories(self, org: str) -> list[dict]:
        return await self.run_query(
            components._LIST_ADVISORIES,
            org,
            ['cve_id', 'title', 'created_by'],
            component_release_id=self.ids['release'],
        )

    async def test_advisories_are_per_organization(self) -> None:
        await self.upsert('a', 'A title')
        self.assertEqual(await self.advisories('b'), [])
        self.assertEqual(await self.governed('b'), set())
        await self.upsert('b', 'B title')
        await self.upsert('a', 'A title, edited')
        self.assertEqual(
            await self.advisories('a'),
            [
                {
                    'cve_id': self.cve,
                    'title': 'A title, edited',
                    'created_by': 'a@example.com',
                }
            ],
        )
        self.assertEqual(
            [row['title'] for row in await self.advisories('b')], ['B title']
        )
        by_release = await self.run_query(
            components._ADVISORIES_FOR_RELEASES,
            'a',
            ['component_release_id', 'title'],
            ids=[self.ids['release']],
        )
        self.assertEqual(
            by_release,
            [
                {
                    'component_release_id': self.ids['release'],
                    'title': 'A title, edited',
                }
            ],
        )

        # Detaching a's edge keeps b's edge and the shared node.
        deleted = await self.run_query(
            components._DELETE_ADVISORY_EDGE,
            'a',
            ['deleted'],
            component_release_id=self.ids['release'],
            cve_id=self.cve,
        )
        self.assertEqual(len(deleted), 1)
        await self.graph.execute(
            components._GC_ORPHAN_ADVISORY, {'cve_id': self.cve}
        )
        self.assertEqual(await self.advisories('a'), [])
        self.assertEqual(len(await self.advisories('b')), 1)

    async def test_backfill_copies_old_records_to_the_using_orgs(
        self,
    ) -> None:
        """Before #1044 the mark, note, and advisory had no
        organization. Both ``a`` and ``b`` use the version, so each gets
        its own copy, and the old records are gone."""
        await self.graph.execute(
            """
            MATCH (c:Component {{id: {component}}})
                  -[:HAS_RELEASE]->(cr:ComponentRelease {{id: {release}}})
            SET c.status = 'deprecated', c.status_by = 'old@example.com',
                cr.status = 'forbidden'
            CREATE (cr)-[:HAS_NOTE]->(:ComponentNote {{
                id: {note}, author: 'old@example.com', body: 'Old note',
                created_at: '2026-01-01T00:00:00+00:00'}})
            CREATE (cr)-[:HAS_ADVISORY]->(:Advisory {{
                cve_id: {cve}, url: 'https://example.com/old',
                title: 'Old title', created_by: 'old@example.com',
                created_at: '2026-01-01T00:00:00+00:00'}})
            RETURN c.id AS id
            """,
            {
                **self.ids,
                'note': f'{self.ids["release"]}-old',
                'cve': self.cve,
            },
            ['id'],
        )
        # Organization b set its own version mark and advisory after the
        # upgrade: the backfill must not replace them.
        await self.run_query(
            components.SET_RELEASE_MARK,
            'b',
            ['id'],
            target_id=self.ids['release'],
            status='deprecated',
            status_at='2026-11-28T00:00:00+00:00',
            status_by='b@example.com',
        )
        await self.upsert('b', 'B title')
        # An unused version keeps its old edge to the shared Advisory,
        # so the Advisory keeps its old URL, title, and author.
        self.ids['component2'] = f'{self.ids["component"]}-2'
        self.ids['release2'] = f'{self.ids["release"]}-2'
        await self.graph.execute(
            """
            MATCH (a:Advisory {{cve_id: {cve}}})
            CREATE (c:Component {{id: {component2}, purl_name: {component2},
                                  name: {component2}, ecosystem: 'npm'}})
            CREATE (cr:ComponentRelease {{id: {release2}, version: '2.0.0'}})
            CREATE (c)-[:HAS_RELEASE]->(cr)-[:HAS_ADVISORY]->(a)
            RETURN cr.id AS id
            """,
            {**self.ids, 'cve': self.cve},
            ['id'],
        )
        ours = {self.ids['component']}

        async def old_records() -> list[int]:
            """How many old records each clear and removal guard finds."""
            return [
                len(await self.graph.execute(query, params, _returns(query)))
                for query, params in (
                    (
                        components._OLD_COMPONENT_MARK,
                        {'target_id': self.ids['component']},
                    ),
                    (
                        components._OLD_RELEASE_MARK,
                        {'target_id': self.ids['release']},
                    ),
                    (
                        components._OLD_ADVISORY_EDGE,
                        {
                            'component_release_id': self.ids['release'],
                            'cve_id': self.cve,
                        },
                    ),
                )
            ]

        # Until the backfill runs, a clear or removal is refused (409).
        self.assertEqual(await old_records(), [1, 1, 1])

        async def in_org(projects: list[str], component_id: str, *_: str):
            return component_id in ours and bool(projects)

        async def ids_in_org(projects: list[str], ids: list[str]) -> set[str]:
            return set(ids) & ours if projects else set()

        with (
            mock.patch.object(
                component_governance_orgs.component_facts,
                'org_project_ids',
                mock.AsyncMock(side_effect=lambda db, slug: [f'p-{slug}']),
            ),
            mock.patch.object(
                component_governance_orgs.component_facts,
                'component_ids_in_org',
                side_effect=ids_in_org,
            ),
            mock.patch.object(
                component_governance_orgs.component_facts,
                'component_release_in_org',
                side_effect=in_org,
            ),
        ):
            copied = await component_governance_orgs.backfill(self.graph)
            # Other tests' old records may share the graph; ours are 4.
            self.assertGreaterEqual(copied, 4)
            self.assertEqual(
                await component_governance_orgs.backfill(self.graph), 0
            )
        self.assertEqual(await old_records(), [0, 0, 0])
        for org, version_status, title, author in (
            ('a', 'forbidden', 'Old title', 'old@example.com'),
            ('b', 'deprecated', 'B title', 'b@example.com'),
        ):
            with self.subTest(org=org):
                self.assertEqual(
                    (await self.header(org))['status'], 'deprecated'
                )
                versions = await self.versions(org)
                self.assertEqual(len(versions), 1)
                self.assertEqual(versions[0]['version_status'], version_status)
                notes = await self.run_query(
                    components._LIST_NOTES,
                    org,
                    ['body'],
                    component_release_id=self.ids['release'],
                )
                self.assertEqual(notes, [{'body': 'Old note'}])
                self.assertEqual(
                    await self.advisories(org),
                    [
                        {
                            'cve_id': self.cve,
                            'title': title,
                            'created_by': author,
                        }
                    ],
                )
        (kept,) = await self.graph.execute(
            'MATCH (a:Advisory {{cve_id: {cve}}}) RETURN a.title AS title',
            {'cve': self.cve},
            ['title'],
        )
        self.assertEqual(graph.parse_agtype(kept['title']), 'Old title')
        old = await self.graph.execute(
            """
            MATCH (c:Component {{id: {component}}})
                  -[:HAS_RELEASE]->(cr:ComponentRelease)
            OPTIONAL MATCH (cr)-[e:HAS_ADVISORY]->()
            WHERE e.org_id IS NULL
            RETURN c.status AS c, cr.status AS cr, count(e) AS edges
            """,
            self.ids,
            ['c', 'cr', 'edges'],
        )
        self.assertEqual(
            {k: graph.parse_agtype(v) for k, v in old[0].items()},
            {'c': None, 'cr': None, 'edges': 0},
        )

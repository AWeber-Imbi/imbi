"""The organization of uploads: the backfill, the rename, and the
purges, against the live graph and Postgres."""

import contextlib
import unittest
import uuid
from collections import abc
from unittest import mock

from imbi.api import org_purge, orphan_purge, upload_orgs
from imbi.common import graph, relational


class UploadOrgsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await relational.initialize_deleted_organizations()
        await graph.initialize()
        self.db = graph.Graph()
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        sfx = uuid.uuid4().hex[:10]
        self.a, self.b = f'upa-{sfx}', f'upb-{sfx}'
        self.ids = {
            name: f'{name}-{sfx}'
            for name in ('one', 'org', 'proj', 'multi', 'unused', 'stolen')
        }
        self.nodes = [
            f'{n}-{sfx}' for n in ('ta', 'ta2', 'tb', 'p', 'sa', 'ta3', 'out')
        ]
        # A member of b only: the icon of an object of a does not make
        # their upload one of a.
        self.outsider = f'out-{sfx}@example.com'
        self.addAsyncCleanup(self._cleanup)
        u = self.ids
        await self.db.execute(
            """
            CREATE (a:Organization {{id: {a}, slug: {a}, name: {a},
                                     icon: {org_icon}}})
            CREATE (b:Organization {{id: {b}, slug: {b}, name: {b}}})
            CREATE (ta:Team {{id: {ta}, slug: {ta}, name: 'A',
                              icon: {one_icon}}})-[:BELONGS_TO]->(a)
            CREATE (:Team {{id: {ta2}, slug: {ta2}, name: 'A2',
                            icon: {multi_icon}}})-[:BELONGS_TO]->(a)
            CREATE (:Team {{id: {tb}, slug: {tb}, name: 'B',
                            icon: {multi_icon}}})-[:BELONGS_TO]->(b)
            CREATE (:Project {{id: {p}, slug: {p}, name: 'P',
                               icon: {proj_icon}}})-[:OWNED_BY]->(ta)
            CREATE (:ServiceAccount {{id: {sa}, slug: {sa},
                                      display_name: 'SA',
                                      avatar_url: {sa_avatar}}})
                   -[:MEMBER_OF]->(a)
            CREATE (:Team {{id: {ta3}, slug: {ta3}, name: 'A3',
                            icon: {stolen_icon}}})-[:BELONGS_TO]->(a)
            CREATE (:User {{id: {out}, email: {outsider},
                            display_name: 'Out', is_active: true}})
                   -[:MEMBER_OF]->(b)
            RETURN 1 AS ok
            """,
            {
                'a': self.a,
                'b': self.b,
                'ta': self.nodes[0],
                'ta2': self.nodes[1],
                'tb': self.nodes[2],
                'p': self.nodes[3],
                'sa': self.nodes[4],
                'ta3': self.nodes[5],
                'out': self.nodes[6],
                'outsider': self.outsider,
                'stolen_icon': f'/uploads/{u["stolen"]}',
                'org_icon': f'/uploads/{u["org"]}',
                'one_icon': f'/uploads/{u["one"]}',
                'multi_icon': f'/uploads/{u["multi"]}',
                'proj_icon': f'/uploads/{u["proj"]}',
                'sa_avatar': f'/api/uploads/{u["one"]}',
            },
            ['ok'],
        )
        # The service account (a member of a) made `one`; the others
        # have an uploader that no longer exists.
        uploaders = {u['one']: self.nodes[4], u['stolen']: self.outsider}
        for upload in u.values():
            await self.db.execute(
                'CREATE (:Upload {{id: {id}, filename: "i.png",'
                ' content_type: "image/png", size: 1,'
                ' s3_key: {key}, has_thumbnail: true,'
                ' thumbnail_s3_key: {thumb}, uploaded_by: {by}}})'
                ' RETURN 1 AS ok',
                {
                    'by': uploaders.get(upload, 'x@example.com'),
                    'id': upload,
                    'key': f'uploads/{upload}/i.png',
                    'thumb': f'uploads/{upload}/thumbnail.webp',
                },
                ['ok'],
            )
        self.storage = mock.AsyncMock()

        @contextlib.asynccontextmanager
        async def storage_hook() -> abc.AsyncGenerator[mock.AsyncMock]:
            yield self.storage

        patcher = mock.patch('imbi.api.storage.storage_hook', storage_hook)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _cleanup(self) -> None:
        ids = [*self.ids.values(), *self.nodes, self.a, self.b]
        await self.db.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': ids},
            ['ok'],
        )
        async with self.db.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM organizations.orphans WHERE item_id = ANY(%s)',
                (list(self.ids.values()),),
            )

    async def value(self, node: str, field: str = 'icon') -> object:
        rows = await self.db.execute(
            'MATCH (n {{id: {id}}}) RETURN n.icon AS icon,'
            ' n.avatar_url AS avatar',
            {'id': node},
            ['icon', 'avatar'],
        )
        return graph.parse_agtype(rows[0][field])

    async def orgs(self) -> dict[str, object]:
        rows = await self.db.execute(
            'MATCH (u:Upload) WHERE u.id IN {ids}'
            ' RETURN u.id AS id, u.org_id AS org',
            {'ids': list(self.ids.values())},
            ['id', 'org'],
        )
        return {
            str(graph.parse_agtype(r['id'])): graph.parse_agtype(r['org'])
            for r in rows
        }

    async def test_backfill_rename_and_purges(self) -> None:
        u = self.ids
        with self.assertLogs('imbi.api.upload_orgs', 'WARNING') as logs:
            await upload_orgs.backfill(self.db)
        output = '\n'.join(logs.output)
        self.assertIn(u['multi'], output)
        self.assertIn(u['unused'], output)
        self.assertIn(f'{u["stolen"]} is shown by objects', output)
        self.assertIn(f'{u["org"]}: its uploader', output)
        self.assertNotIn(f'{u["one"]}: its uploader', output)
        self.assertEqual(
            {
                u['one']: self.a,
                u['org']: self.a,
                u['proj']: self.a,
                u['multi']: None,
                u['unused']: None,
                u['stolen']: None,
            },
            await self.orgs(),
        )
        ta, ta2, tb, p, sa, ta3, _ = self.nodes
        self.assertEqual(await self.value(ta3), f'/uploads/{u["stolen"]}')
        new = f'/organizations/{self.a}/uploads'
        self.assertEqual(await self.value(ta), f'{new}/{u["one"]}')
        self.assertEqual(await self.value(self.a), f'{new}/{u["org"]}')
        self.assertEqual(await self.value(p), f'{new}/{u["proj"]}')
        self.assertEqual(
            await self.value(sa, 'avatar'), f'/api{new}/{u["one"]}'
        )
        self.assertEqual(await self.value(ta2), f'/uploads/{u["multi"]}')
        self.assertEqual(await self.value(tb), f'/uploads/{u["multi"]}')

        # A second run changes nothing.
        await upload_orgs.backfill(self.db)
        self.assertEqual(await self.value(ta), f'{new}/{u["one"]}')

        # A rename moves the values to the new slug.
        await upload_orgs.move(self.db.execute, self.a, self.a, 'renamed')
        renamed = f'/organizations/renamed/uploads/{u["one"]}'
        self.assertEqual(await self.value(ta), renamed)
        self.assertEqual(await self.value(sa, 'avatar'), f'/api{renamed}')
        self.assertEqual(
            await self.value(self.a),
            f'/organizations/renamed/uploads/{u["org"]}',
        )
        self.assertEqual(
            await self.value(p), f'/organizations/renamed/uploads/{u["proj"]}'
        )
        # Another organization is not read.
        await upload_orgs.move(self.db.execute, self.b, self.a, 'other')
        self.assertEqual(await self.value(ta), renamed)

        # The orphan purge records the unused upload, then deletes it
        # after the grace period. An upload that an object shows stays.
        await orphan_purge._purge_uploads(self.db, 1)
        self.storage.delete_many.assert_not_called()
        async with self.db.pool.connection() as conn:
            await conn.execute(
                'UPDATE organizations.orphans'
                " SET found_at = NOW() - INTERVAL '2 days'"
                ' WHERE item_id = ANY(%s)',
                (list(u.values()),),
            )
        await orphan_purge._purge_uploads(self.db, 1)
        self.assertNotIn(u['unused'], await self.orgs())
        self.assertIn(u['multi'], await self.orgs())
        self.storage.delete_many.assert_awaited_once_with(
            [
                f'uploads/{u["unused"]}/i.png',
                f'uploads/{u["unused"]}/thumbnail.webp',
            ]
        )

        # The org purge deletes the uploads of the organization.
        self.storage.delete_many.reset_mock()
        self.assertEqual(3, await org_purge.purge_uploads(self.db, self.a))
        self.assertEqual({u['multi'], u['stolen']}, set(await self.orgs()))
        (keys,) = self.storage.delete_many.await_args.args
        self.assertEqual(6, len(keys))

    async def test_backfill_service_account_of_two_orgs(self) -> None:
        # The avatar of a service account of a and b does not tell the
        # organization of the upload.
        sa, upload = f'sa2-{self.a}', f'sa2up-{self.a}'
        self.addAsyncCleanup(
            self.db.execute,
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': [sa, upload]},
            ['ok'],
        )
        await self.db.execute(
            """
            MATCH (a:Organization {{id: {a}}}), (b:Organization {{id: {b}}})
            CREATE (s:ServiceAccount {{id: {sa}, slug: {sa},
                                       display_name: 'SA2',
                                       avatar_url: {avatar}}})
            CREATE (s)-[:MEMBER_OF]->(a)
            CREATE (s)-[:MEMBER_OF]->(b)
            CREATE (:Upload {{id: {up}, filename: 'i.png',
                              content_type: 'image/png', size: 1,
                              s3_key: 'k', has_thumbnail: false,
                              uploaded_by: {sa}}})
            RETURN 1 AS ok
            """,
            {
                'a': self.a,
                'b': self.b,
                'sa': sa,
                'up': upload,
                'avatar': f'/uploads/{upload}',
            },
            ['ok'],
        )
        with self.assertLogs('imbi.api.upload_orgs', 'WARNING') as logs:
            await upload_orgs.backfill(self.db)
        self.assertIn(
            f'{upload} is shown by objects of 2', '\n'.join(logs.output)
        )
        self.assertEqual(await self.value(sa, 'avatar'), f'/uploads/{upload}')

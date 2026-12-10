"""Integration PATCH on the real graph: a concurrent change is not lost
(#1375)."""

import asyncio
import json
import typing
import unittest
import uuid
from unittest import mock

import psycopg

from apps.api.tests import support
from imbi.api.domain import models
from imbi.api.endpoints import integrations
from imbi.api.plugins.assignments import hydrate_integration
from imbi.common import graph


class IntegrationUpdateLockTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        s = uuid.uuid4().hex[:10]
        self.org = f'iul-org-{s}'
        self.slug = f'iul-int-{s}'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        # Cleanups run last-in first-out: delete, then close.
        self.addAsyncCleanup(self.graph.close)
        self.addAsyncCleanup(self._delete_fixtures)
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (i:Integration {{id: {slug}, slug: {slug}, name: {slug},
                                    plugin: 'none', capabilities: {caps}}})
            CREATE (i)-[:BELONGS_TO]->(o)
            RETURN 1 AS ok
            """,
            {
                'org': self.org,
                'slug': self.slug,
                'caps': json.dumps(
                    {'issues': {'enabled': True, 'options': {}}}
                ),
            },
            ['ok'],
        )

    async def _delete_fixtures(self) -> None:
        await self.graph.execute(
            'MATCH (n) WHERE n.slug IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': [self.org, self.slug]},
            ['ok'],
        )

    async def test_patch_waits_for_a_concurrent_disable(self) -> None:
        held, release = asyncio.Event(), asyncio.Event()
        holder: list[psycopg.AsyncConnection[typing.Any]] = []

        async def disable(
            execute: graph.CypherExecute,
            conn: psycopg.AsyncConnection[typing.Any],
        ) -> None:
            holder.append(conn)
            held.set()
            await release.wait()
            await execute(
                'MATCH (i:Integration {{slug: {slug}}})'
                ' SET i.capabilities = {caps} RETURN 1 AS ok',
                {
                    'slug': self.slug,
                    'caps': json.dumps(
                        {'issues': {'enabled': False, 'options': {}}}
                    ),
                },
                ['ok'],
            )

        disabling = asyncio.create_task(
            self.graph.locked_with_connection(
                integrations.integration_lock(self.org, self.slug), disable
            )
        )
        tasks: list[asyncio.Task[typing.Any]] = [disabling]
        try:
            waiter = asyncio.ensure_future(held.wait())
            try:
                async with asyncio.timeout(10):
                    await asyncio.wait(
                        {waiter, disabling},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
            finally:
                waiter.cancel()
            if not held.is_set():
                disabling.result()  # Raises the error of the holder.
                self.fail('The lock holder ended before it took the lock')
            patching = asyncio.create_task(
                integrations.update_integration(
                    self.org,
                    self.slug,
                    models.IntegrationUpdate(
                        capabilities={
                            'issues': models.CapabilityToggleUpdate(
                                options={'label': 'bug'}
                            )
                        }
                    ),
                    self.graph,  # pyright: ignore[reportArgumentType]
                    mock.Mock(),
                )
            )
            tasks.append(patching)
            await support.until_blocked_by(self.graph.pool, holder[0])
        except BaseException:
            # Stop both tasks so that no lock is held during teardown.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        release.set()
        await disabling
        await patching

        records = await self.graph.execute(
            'MATCH (i:Integration {{slug: {slug}}}) RETURN i{{.*}} AS i',
            {'slug': self.slug},
            ['i'],
        )
        caps = hydrate_integration(graph.parse_agtype(records[0]['i']))[
            'capabilities'
        ]
        self.assertEqual(
            caps['issues'], {'enabled': False, 'options': {'label': 'bug'}}
        )

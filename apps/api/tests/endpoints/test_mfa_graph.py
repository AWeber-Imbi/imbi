"""MFA setup against a real AGE graph (SEC-1, SEC-7)."""

import asyncio
import datetime
import unittest
import uuid
from unittest import mock

import fastapi

from imbi.api import models
from imbi.api.auth import permissions
from imbi.api.endpoints import mfa
from imbi.common import graph

_NODES_QUERY = """
MATCH (u:User {{email: {email}}})<-[:MFA_FOR]-(t:TOTPSecret)
RETURN t.secret AS secret, t.enabled AS enabled
"""


class SetupMFAGraphTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.email = f'mfa-{uuid.uuid4().hex[:10]}@example.com'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        self.user = models.User(
            email=self.email,
            display_name='MFA Test',
            is_active=True,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        await self.graph.merge(self.user)
        self.auth = permissions.AuthContext(
            user=self.user,
            session_id='s',
            auth_method='jwt',
            permissions=set(),
        )

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}})'
            ' OPTIONAL MATCH (u)<-[:MFA_FOR]-(t:TOTPSecret)'
            ' DETACH DELETE t, u',
            {'email': self.email},
        )
        await self.graph.close()

    async def _nodes(self) -> list[dict[str, object]]:
        records = await self.graph.execute(
            _NODES_QUERY, {'email': self.email}, ['secret', 'enabled']
        )
        return [
            {k: graph.parse_agtype(v) for k, v in r.items()} for r in records
        ]

    async def test_setup_refuses_when_mfa_enabled(self) -> None:
        """SEC-1: setup must not replace an enabled secret."""
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}})'
            ' CREATE (:TOTPSecret {{id: {id}, secret: {secret},'
            ' enabled: true, backup_codes: []}})-[:MFA_FOR]->(u)',
            {'email': self.email, 'id': uuid.uuid4().hex, 'secret': 'OLD'},
        )

        with self.assertRaises(fastapi.HTTPException) as ctx:
            await mfa.setup_mfa(self.graph, self.auth)

        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(
            await self._nodes(), [{'secret': 'OLD', 'enabled': True}]
        )

    async def test_setup_replaces_pending_secret(self) -> None:
        await mfa.setup_mfa(self.graph, self.auth)
        first = await self._nodes()
        await mfa.setup_mfa(self.graph, self.auth)
        second = await self._nodes()

        self.assertEqual(len(second), 1)
        self.assertNotEqual(first[0]['secret'], second[0]['secret'])
        self.assertFalse(second[0]['enabled'])

    async def test_concurrent_setups_leave_one_secret(self) -> None:
        """SEC-7: two setups that both delete before either creates.

        The gate holds each create until both setups reach it. With
        the per-user lock the second setup cannot reach it, so the
        gate times out and the setups run one after the other.
        Without the lock both reach it in milliseconds.
        """
        barrier = asyncio.Barrier(2)
        execute_on = self.graph._execute_on

        async def gated(conn, query, *args, **kwargs):
            if query.startswith('MERGE (n:TOTPSecret'):
                try:
                    async with asyncio.timeout(0.3):
                        await barrier.wait()
                except (TimeoutError, asyncio.BrokenBarrierError):
                    pass
            return await execute_on(conn, query, *args, **kwargs)

        with mock.patch.object(self.graph, '_execute_on', gated):
            await asyncio.gather(
                mfa.setup_mfa(self.graph, self.auth),
                mfa.setup_mfa(self.graph, self.auth),
            )

        self.assertEqual(len(await self._nodes()), 1)

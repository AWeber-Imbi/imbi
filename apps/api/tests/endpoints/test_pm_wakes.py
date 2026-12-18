"""Tests for the wakes and the claims of the PM agent (ADR 0040), against
the live Postgres that ``root:services`` boots."""

import typing
import uuid

from apps.api.tests.endpoints import test_pm_agent
from imbi.api import initiatives


class PMWakeTests(test_pm_agent.PMAgentTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= {'initiative:plan'}
        await self.turn(enabled=True)

    async def turn(self, **body: bool) -> None:
        response = await self.client.put(self.pm(), json=body)
        self.assertEqual(response.status_code, 200, response.text)

    async def wakes(self) -> list[tuple[typing.Any, ...]]:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT i.key, jsonb_array_length(w.reasons)'
                ' FROM tickets.initiative_wakes AS w'
                ' JOIN tickets.initiatives AS i ON i.id = w.initiative_id'
                ' WHERE w.organization_id = %s ORDER BY i.key',
                (self.org,),
            )
            return await cursor.fetchall()

    async def due(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.initiative_wakes SET due_at = now()'
                " - interval '1 minute' WHERE organization_id = %s",
                (self.org,),
            )

    async def claim(self) -> dict[str, typing.Any] | None:
        response = await self.client.post(f'{self.pm()}/claims')
        if response.status_code == 204:
            return None
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def done(self, claim: dict[str, typing.Any]) -> int:
        response = await self.client.post(
            f'{self.pm()}/claims/{claim["id"]}/done'
        )
        return response.status_code

    async def test_many_changes_make_one_wake(self) -> None:
        for _ in range(55):
            await self.ticket(initiative='LEADS')
        # One row for the initiative; the reasons stop at 50.
        self.assertEqual(await self.wakes(), [('LEADS', 50)])

    async def test_no_wake_when_off(self) -> None:
        await self.turn(enabled=False)
        await self.ticket(initiative='LEADS')
        self.assertEqual(await self.wakes(), [])

    async def test_a_wake_is_claimed_once_and_done(self) -> None:
        await self.ticket(initiative='LEADS')
        # Not due yet: the daily pass comes first.
        first = await self.claim()
        assert first is not None
        self.assertEqual(first['kind'], 'pass')
        await self.due()
        wake = await self.claim()
        assert wake is not None
        self.assertEqual(wake['kind'], 'wake')
        self.assertEqual(wake['initiative']['key'], 'LEADS')
        self.assertEqual(wake['initiative']['documents'], [])
        self.assertEqual(len(wake['reasons']), 1)
        # The open claims are not given again.
        self.assertIsNone(await self.claim())
        # A change after the claim stays for the next wake.
        await self.ticket(initiative='LEADS')
        self.assertEqual(await self.done(wake), 204)
        self.assertEqual(await self.wakes(), [('LEADS', 1)])
        self.assertEqual(await self.done(wake), 404)
        self.assertEqual(await self.done(first), 204)
        # The pass waits 24 hours, and the new reason is not due yet.
        self.assertIsNone(await self.claim())

    async def test_an_old_claim_opens_again(self) -> None:
        first = await self.claim()
        assert first is not None
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.pm_agents SET pass_claimed_at = now()'
                " - interval '11 minutes' WHERE organization_id = %s",
                (self.org,),
            )
        again = await self.claim()
        assert again is not None
        self.assertNotEqual(again['id'], first['id'])
        self.assertEqual(await self.done(first), 404)

    async def test_an_ended_initiative_has_no_wake(self) -> None:
        await self.ticket(initiative='LEADS')
        await self.claim()  # the daily pass
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.initiatives SET status = 'done'"
                " WHERE organization_id = %s AND key = 'LEADS'",
                (self.org,),
            )
        await self.due()
        self.assertIsNone(await self.claim())

    async def test_a_paused_pm_agent_has_no_work(self) -> None:
        await self.turn(enabled=True, paused=True)
        await self.ticket(initiative='LEADS')
        await self.due()
        self.assertIsNone(await self.claim())
        # The wake waits for the pause to end.
        self.assertEqual(await self.wakes(), [('LEADS', 1)])

    async def test_only_with_the_permission(self) -> None:
        self.permissions -= {'initiative:plan'}
        response = await self.client.post(f'{self.pm()}/claims')
        self.assertEqual(response.status_code, 403, response.text)

    async def test_a_document_without_a_version_is_version_1(self) -> None:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT id FROM tickets.initiatives'
                " WHERE organization_id = %s AND key = 'LEADS'",
                (self.org,),
            )
            row = await cursor.fetchone()
        assert row is not None
        doc = f'pm-doc-{uuid.uuid4().hex[:8]}'
        await self.graph.execute(
            'MATCH (i:Initiative {{id: {id}}})'
            " CREATE (:Document {{id: {doc}, title: 'Spec'}})"
            '-[:ATTACHED_TO]->(i) RETURN 1 AS ok',
            {'id': str(row[0]), 'doc': doc},
            ['ok'],
        )
        self.assertEqual(
            await initiatives.documents(self.graph, row[0]),
            [{'id': doc, 'title': 'Spec', 'version': 1}],
        )

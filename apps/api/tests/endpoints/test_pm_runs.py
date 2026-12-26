import typing
import uuid

from apps.api.tests.endpoints import test_pm_proposals
from imbi.api import pm_chat
from imbi.api.auth import permissions


class PMRunTests(test_pm_proposals.PMProposalTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions.update({'initiative:write', 'initiative:process'})

    async def runs(self) -> test_pm_proposals.Row:
        return (await self.client.get(self.path('LEADS/pm-agent/runs'))).json()

    async def code(self) -> str | None:
        response = await self.client.get(self.path('LEADS'))
        return response.json()['pm_failure_code']

    async def test_waiting_runs_are_limited_and_all_claimed(self) -> None:
        url = self.path('LEADS/pm-agent/runs')
        sent = [f'Run {n}' for n in range(pm_chat.MAX_CLAIMED)]
        for message in sent:
            response = await self.client.post(url, json={'message': message})
            self.assertEqual(response.status_code, 201, response.text)
        response = await self.client.post(url)
        self.assertEqual(response.status_code, 409, response.text)
        # A newer message puts the first run outside the newest ones.
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO tickets.pm_messages (organization_id,'
                ' initiative_id, kind, author, body)'
                " SELECT organization_id, initiative_id, 'pm', 'pm', 'Late'"
                ' FROM tickets.pm_messages WHERE organization_id = %s'
                ' LIMIT 1',
                (self.org,),
            )
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            self.robot
        )
        claim = (await self.client.post(f'{self.pm()}/claims')).json()
        self.assertEqual(
            [m['body'] for m in claim['initiative']['messages']],
            [*sent, 'Late'],
        )

    async def test_a_message_has_no_nul(self) -> None:
        url = self.path('LEADS/pm-agent/runs')
        response = await self.client.post(url, json={'message': 'a\x00b'})
        self.assertEqual(response.status_code, 422, response.text)

    async def test_a_run_is_due_at_once_and_always_answers(self) -> None:
        response = await self.client.post(
            self.path('LEADS/pm-agent/runs'), json={'message': 'Audit first'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.robot
        claim = (await self.client.post(f'{self.pm()}/claims')).json()
        claimed = claim['initiative']['messages']
        self.assertEqual(
            [(m['body'], m['waiting']) for m in claimed],
            [('Audit first', True)],
        )
        # A claim that no longer holds the wake cannot take the run.
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT initiative_id FROM tickets.pm_messages'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            found = await cursor.fetchone()
            self.assertIsNotNone(found)
            initiative_id = typing.cast('tuple[uuid.UUID]', found)[0]
            await pm_chat.take(conn, self.org, initiative_id, uuid.uuid4())
            cursor = await conn.execute(
                'SELECT claim FROM tickets.pm_messages'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            self.assertEqual(
                await cursor.fetchone(), (uuid.UUID(claim['id']),)
            )
        base = f'{self.pm()}/claims/{claim["id"]}'
        for _ in range(2):
            response = await self.client.post(
                f'{base}/failed', json={'code': '502', 'error': 'No model'}
            )
            self.assertEqual(response.status_code, 204, response.text)
        overrides[permissions.get_current_user] = self.person
        self.assertEqual(await self.code(), '502')
        self.assertEqual(
            [m['kind'] for m in await self.runs()], ['person', 'error']
        )
        overrides[permissions.get_current_user] = self.robot
        response = await self.client.post(
            f'{base}/done', json={'summary': 'Nothing to do'}
        )
        self.assertEqual(response.status_code, 204, response.text)
        overrides[permissions.get_current_user] = self.person
        self.assertIsNone(await self.code())
        self.assertEqual((await self.runs())[-1]['body'], 'Nothing to do')

    async def test_a_message_needs_the_process_permission(self) -> None:
        self.permissions.discard('initiative:process')
        url = self.path('LEADS/pm-agent/runs')
        response = await self.client.post(url, json={'message': 'Do this'})
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.post(url)
        self.assertEqual(response.status_code, 201, response.text)

    async def test_only_a_person_runs_it(self) -> None:
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.robot
        response = await self.client.post(self.path('LEADS/pm-agent/runs'))
        self.assertEqual(response.status_code, 403, response.text)

    async def test_refused_when_paused(self) -> None:
        await self.turn(paused=True)
        response = await self.client.post(self.path('LEADS/pm-agent/runs'))
        self.assertEqual(response.status_code, 409, response.text)

"""Tests for the proposals of the PM agent that change, close, and rank
tickets, recommend a level, and for the wake of a document change (plan
slice 3.3), against the live Postgres that ``root:services`` boots."""

import typing

from apps.api.tests.endpoints import test_pm_proposals

Row = dict[str, typing.Any]


class PMTicketChangeTestCase(test_pm_proposals.PMProposalTestCase):
    async def person_ticket(self, key: str = 'LEADS') -> str:
        made = await self.ticket(
            initiative=key,
            title='Old title',
            assignee_kind='person',
            assignee=None,
            agent_slug=None,
        )
        return str(made['short_id'])

    async def column(self, short_id: str, name: str) -> typing.Any:
        row = await self.store.get(self.org, short_id)
        assert row is not None
        return row[name]

    async def clear_wakes(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.initiative_wakes'
                ' WHERE organization_id = %s',
                (self.org,),
            )

    async def wakes(self) -> list[typing.Any]:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT reasons FROM tickets.initiative_wakes'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            return [row[0] for row in await cursor.fetchall()]


class ChangeTests(PMTicketChangeTestCase):
    async def test_change_ticket_records_before_and_after(self) -> None:
        short_id = await self.person_ticket()
        prerequisite = (await self.ticket(initiative='LEADS'))['short_id']
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': short_id.lower(),
                'title': 'New title',
                'assignee': self.member,
                'prerequisites': prerequisite,
                'reason': 'Version 2 of the spec renames it.',
            }
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'applied', action)
        self.assertEqual(action['ticket'], short_id)
        self.assertEqual(
            action['changes'],
            {
                'title': {'from': 'Old title', 'to': 'New title'},
                'assignee': {'from': None, 'to': self.member},
                'prerequisites': {'from': None, 'to': [prerequisite]},
            },
        )
        self.assertEqual(await self.column(short_id, 'title'), 'New title')
        self.assertEqual(await self.column(short_id, 'assignee'), self.member)
        # The ticket has its own record, by the PM agent, and no wake.
        events = await self.get(f'{short_id}/events')
        title = next(e for e in events if e['type'] == 'title.changed')
        self.assertEqual(title['actor_id'], f'sa-{self.org}')
        self.assertEqual(await self.wakes(), [])

    async def test_close_ticket(self) -> None:
        short_id = await self.person_ticket()
        proposal = await self.propose(
            {
                'action': 'close_ticket',
                'ticket': short_id,
                'reason': 'The spec drops part 2.',
            }
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'applied', action)
        self.assertEqual(
            action['changes'], {'status': {'from': 'open', 'to': 'closed'}}
        )
        self.assertEqual(await self.column(short_id, 'status'), 'closed')
        self.assertEqual(await self.column(short_id, 'outcome'), 'superseded')

    async def test_rank_ticket_and_a_person_placement(self) -> None:
        first = (await self.ticket(initiative='LEADS'))['short_id']
        second = (await self.ticket(initiative='LEADS'))['short_id']
        proposal = await self.propose(
            {'action': 'rank_ticket', 'ticket': second, 'reason': 'Urgent.'}
        )
        self.assertEqual(proposal['actions'][0]['state'], 'applied')
        self.assertEqual(
            proposal['actions'][0]['changes']['rank']['to'], 'first'
        )
        self.assertEqual(await self.column(second, 'rank_placed_by'), 'agent')
        # A person places the first ticket. The PM agent cannot move it.
        response = await self.client.post(
            self.url(f'{first}/rank'), json={'after': None}
        )
        self.assertEqual(response.status_code, 200, response.text)
        rank = await self.column(first, 'backlog_rank')
        proposal = await self.propose(
            {
                'action': 'rank_ticket',
                'ticket': first,
                'after': second,
                'reason': 'Less urgent.',
            }
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'failed')
        self.assertIn('person placed', action['reason'])
        self.assertEqual(await self.column(first, 'backlog_rank'), rank)

    async def test_recommend_level_changes_nothing(self) -> None:
        await self.turn(propose_only=True)
        proposal = await self.propose(
            {
                'action': 'recommend_level',
                'level': 'high',
                'reason': 'The target date is close.',
            }
        )
        self.assertEqual(proposal['status'], 'applied')
        self.assertEqual(proposal['actions'][0]['state'], 'recommended')
        response = await self.client.get(self.path('LEADS'))
        self.assertEqual(response.json()['level'], 'medium')

    async def test_a_ticket_of_another_initiative_is_refused(self) -> None:
        other = await self.person_ticket('SEARCH')
        # Else the claim takes the wake of SEARCH first.
        await self.clear_wakes()
        proposal = await self.propose(
            {'action': 'close_ticket', 'ticket': other, 'reason': 'Done.'},
            {
                'action': 'change_ticket',
                'ticket': 'LEADS-999',
                'title': 'X',
                'reason': 'Rename.',
            },
        )
        self.assertEqual(
            [a['state'] for a in proposal['actions']], ['refused'] * 2
        )
        self.assertIn(
            'not in the initiative', proposal['actions'][0]['reason']
        )
        self.assertEqual(await self.column(other, 'status'), 'open')

    async def test_a_change_waits_with_propose_only(self) -> None:
        await self.turn(propose_only=True)
        short_id = await self.person_ticket()
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': short_id,
                'title': 'New title',
                'reason': 'Rename.',
            }
        )
        self.assertEqual(proposal['status'], 'pending')
        self.assertEqual(await self.column(short_id, 'title'), 'Old title')


class DocumentWakeTests(PMTicketChangeTestCase):
    async def test_a_new_version_of_a_spec_wakes_the_pm_agent(self) -> None:
        self.permissions |= {
            'document:create',
            'document:read',
            'document:write',
        }
        made = await self.client.post(
            self.path('LEADS/documents/'),
            json={'title': 'Spec', 'content': 'What to build.'},
        )
        self.assertEqual(made.status_code, 201, made.text)
        document = made.json()['id']
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (d:Document {{id: {id}}}) DETACH DELETE d RETURN 1 AS ok',
            {'id': document},
            ['ok'],
        )
        await self.clear_wakes()
        response = await self.client.patch(
            f'/organizations/{self.org}/documents/{document}',
            json=[{'op': 'replace', 'path': '/content', 'value': 'More.'}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(await self.wakes(), [['document.changed Spec v2']])

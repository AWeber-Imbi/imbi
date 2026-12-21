"""Tests for the routing of the PM agent: assign and hand off with a new
assignee of ``change_ticket``, state a conflict, and the facts of a wake
that they use (plan slice 4.1), against the live Postgres that
``root:services`` boots."""

import datetime
import typing

from apps.api.tests.endpoints import test_pm_ticket_changes
from imbi.api import preferences, tickets
from imbi.api.auth import permissions

Row = dict[str, typing.Any]

WHY = 'Jo knows the billing code, and the agent failed twice.'


class RoutingTests(test_pm_ticket_changes.PMTicketChangeTestCase):
    async def handoff_note(self, short_id: str) -> str | None:
        """The hand-off note that To do shows to the member."""
        found = await self.store.todo(self.org, self.member)
        return next(r for r in found if r['short_id'] == short_id)[
            'handoff_note'
        ]

    async def test_assign_a_ticket_with_no_assignee(self) -> None:
        short_id = await self.person_ticket()
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': short_id,
                'assignee': self.member,
                'reason': WHY,
            }
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'applied', action)
        self.assertEqual(
            action['changes'], {'assignee': {'from': None, 'to': self.member}}
        )
        self.assertEqual(await self.column(short_id, 'assignee'), self.member)
        # The reason shows in the hand-off note of the person (G9).
        self.assertEqual(await self.handoff_note(short_id), WHY)
        self.assertEqual(await self.wakes(), [])

    async def test_an_agent_ticket_does_not_go_to_an_agent(self) -> None:
        made = await self.ticket(initiative='LEADS')
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': made['short_id'],
                'assignee': 'triage',
                'reason': WHY,
            }
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'failed', action)
        self.assertIn('agent_ticket', action['reason'])
        kind = await self.column(made['short_id'], 'assignee_kind')
        self.assertEqual(kind, 'agent')

    async def test_hand_off_an_agent_ticket_to_a_person(self) -> None:
        made = await self.ticket(initiative='LEADS')
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': made['short_id'],
                'assignee': self.member,
                'reason': WHY,
            }
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'applied', action)
        short_id = made['short_id']
        self.assertEqual(
            await self.column(short_id, 'assignee_kind'), 'person'
        )
        self.assertEqual(await self.handoff_note(short_id), WHY)

    async def test_hand_off_a_person_ticket_to_an_agent(self) -> None:
        short_id = await self.person_ticket()
        await self.store.hand_off(
            self.org,
            short_id,
            tickets.HandOff('person', self.member),
            tickets.Actor('human', self.email, 'web'),
        )
        await self.clear_wakes()
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': short_id,
                'assignee': 'triage',
                'reason': 'An agent can do this work.',
            }
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'applied', action)
        self.assertEqual(await self.column(short_id, 'assignee_kind'), 'agent')
        self.assertEqual(await self.column(short_id, 'status'), 'queued')

    async def test_a_hand_off_waits_with_propose_only(self) -> None:
        await self.turn(propose_only=True)
        short_id = await self.person_ticket()
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': short_id,
                'assignee': self.member,
                'reason': WHY,
            }
        )
        self.assertEqual(proposal['status'], 'pending')
        self.assertIsNone(await self.column(short_id, 'assignee'))
        response = await self.decide(proposal, 'accept')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['actions'][0]['state'], 'applied')
        self.assertEqual(await self.handoff_note(short_id), WHY)


class ConflictTests(test_pm_ticket_changes.PMTicketChangeTestCase):
    async def events(self, key: str) -> list[Row]:
        response = await self.client.get(self.path(f'{key}/events'))
        self.assertEqual(response.status_code, 200, response.text)
        return [e for e in response.json() if e['type'] == 'conflict.stated']

    async def test_a_conflict_is_recorded_on_both(self) -> None:
        proposal = await self.propose(
            {
                'action': 'state_conflict',
                'other': 'search',
                'first': 'LEADS',
                'need': self.member,
                'effect': 'SEARCH moves one week later.',
                'reason': 'LEADS has the higher level.',
            },
            {
                'action': 'state_conflict',
                'other': 'NOPE',
                'first': 'LEADS',
                'need': self.member,
                'effect': 'None.',
                'reason': 'No such initiative.',
            },
        )
        self.assertEqual(
            [a['state'] for a in proposal['actions']], ['applied', 'refused']
        )
        for key in ('LEADS', 'SEARCH'):
            [event] = await self.events(key)
            conflict = event['changes']['conflict']['to']
            self.assertEqual(conflict['initiatives'], ['LEADS', 'SEARCH'])
            self.assertEqual(conflict['first'], 'LEADS')
            self.assertEqual(conflict['proposal'], proposal['id'])
            self.assertEqual(event['actor_kind'], 'system')
        self.assertEqual(await self.wakes(), [])

    async def test_a_conflict_waits_with_propose_only(self) -> None:
        await self.turn(propose_only=True)
        proposal = await self.propose(
            {
                'action': 'state_conflict',
                'other': 'SEARCH',
                'first': 'SEARCH',
                'need': 'web',
                'effect': 'LEADS moves two days later.',
                'reason': 'SEARCH has the earlier target date.',
            }
        )
        self.assertEqual(proposal['status'], 'pending')
        self.assertEqual(await self.events('SEARCH'), [])


class WakeFactTests(test_pm_ticket_changes.PMTicketChangeTestCase):
    async def test_a_wake_gives_shares_the_blocker_and_the_others(
        self,
    ) -> None:
        blocker = (await self.ticket(initiative='LEADS'))['short_id']
        actor = tickets.Actor('human', self.email, 'web')
        for _ in range(2):
            waits = (await self.ticket(initiative='LEADS'))['short_id']
            await self.store.add_dependency(self.org, waits, blocker, actor)
        await self.ticket(
            initiative='SEARCH',
            assignee_kind='person',
            assignee=self.member,
            agent_slug=None,
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.initiative_wakes SET due_at = now()'
                " - interval '1 minute' WHERE organization_id = %s"
                ' AND initiative_id = (SELECT id FROM tickets.initiatives'
                " WHERE organization_id = %s AND key = 'LEADS')",
                (self.org, self.org),
            )
        today = datetime.datetime.now(datetime.UTC).date().isoformat()
        async with self.pool.connection() as conn:
            await preferences.put(
                conn,
                self.member,
                preferences.Namespace.availability,
                {'time_off': [{'start': today, 'end': today}]},
                0,
            )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.robot
        try:
            response = await self.client.post(f'{self.pm()}/claims')
        finally:
            overrides[permissions.get_current_user] = self.person
        self.assertEqual(response.status_code, 200, response.text)
        claim = response.json()
        self.assertEqual(claim['kind'], 'wake')
        initiative = claim['initiative']
        self.assertEqual(initiative['level'], 'medium')
        # The people of the other initiatives, with their hours (PRD G3).
        self.assertEqual(
            initiative['people'][self.member.lower()]['off_until'], today
        )
        most = initiative['blocks_most']
        self.assertEqual(most['short_id'], blocker)
        self.assertEqual(most['waiting'], 2)
        # The actions name an agent by its slug.
        self.assertEqual(most['assignee'], 'triage')
        self.assertIsNotNone(most['agent_id'])
        self.assertFalse(most['analysis'])
        self.assertEqual(
            {t['assignee'] for t in initiative['tickets']}, {'triage'}
        )
        # Three queued agent tickets: LEADS has a due share of the agents.
        [agents] = [s for s in initiative['shares'] if s['pool'] == 'agents']
        self.assertIsNotNone(agents['due_share'])
        [search] = claim['initiatives']
        self.assertEqual(search['key'], 'SEARCH')
        self.assertEqual(search['people'], [self.member])

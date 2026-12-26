"""Tests for the routing actions of the PM agent (plan slice 4.1), with
no database."""

import typing
import unittest
from unittest import mock

import fastapi

from imbi.api import pm_claims, pm_proposals, tickets
from imbi.api.endpoints import tickets as tickets_api

Row = dict[str, typing.Any]

ACTOR = tickets.Actor('system', 'sa-pm', 'api', wakes_pm=False)
WHY = 'Jo knows the billing code.'


def _initiative(**fields: typing.Any) -> Row:
    return {
        'id': 'i-1',
        'key': 'LEADS',
        'agent_process': False,
        'waits_on': False,
        'spending_cap': None,
        'cost_total': 0,
        'pm_cost': 0,
        'room': 10,
        'cadence': None,
    } | fields


def _ticket(**fields: typing.Any) -> Row:
    return {
        'organization_id': 'org-1',
        'short_id': 'LEADS-1',
        'assignee_kind': 'person',
        'assignee': None,
        'agent_id': None,
        'origin_kind': 'api',
        'description': '',
    } | fields


def _refusal(
    action: Row,
    initiative: Row | None = None,
    off: dict[str, str] | None = None,
) -> str | None:
    initiative = initiative or _initiative()
    parsed, why = pm_proposals._parse(action, initiative)
    if parsed is None:
        return why
    return pm_proposals._refusal(
        parsed,
        initiative,
        {'LEADS-1': _ticket()},
        {'SEARCH': {'id': 'i-2', 'key': 'SEARCH'}},
        off or {},
    )


def _conflict(**fields: typing.Any) -> Row:
    return {
        'action': 'state_conflict',
        'other': 'search',
        'first': 'LEADS',
        'need': 'jo@example.com',
        'effect': 'SEARCH moves one week later.',
        'reason': 'LEADS is high, SEARCH is low.',
    } | fields


class HandOffTests(unittest.IsolatedAsyncioTestCase):
    """A new assignee of ``change_ticket`` uses the rules of the hand-off
    route."""

    async def hand_off(
        self, task: Row, assignee: str, store: mock.AsyncMock | None = None
    ) -> tuple[mock.AsyncMock, Row]:
        store = store or mock.AsyncMock()
        changes: Row = {}
        action = pm_proposals.TicketChange(
            action='change_ticket',
            ticket='LEADS-1',
            assignee=assignee,
            reason=WHY,
        )
        person = tickets.HandOff('person', assignee)
        with (
            mock.patch.object(
                tickets_api,
                'person_assignee',
                mock.AsyncMock(return_value=person),
            ),
            mock.patch.object(
                tickets_api,
                'agent_assignee',
                mock.AsyncMock(return_value=tickets.HandOff('agent')),
            ),
        ):
            await pm_proposals._hand_off(
                mock.Mock(), store, 'org', task, action, ACTOR, changes
            )
        return store, changes

    async def test_the_reason_is_the_note(self) -> None:
        store, changes = await self.hand_off(_ticket(), 'jo@example.com')
        self.assertEqual(store.hand_off.await_args.args[2].note, WHY)
        self.assertEqual(
            changes, {'assignee': {'from': None, 'to': 'jo@example.com'}}
        )

    async def test_an_unassigned_ticket_is_checked_on_the_locked_row(
        self,
    ) -> None:
        store, _ = await self.hand_off(_ticket(), 'jo@example.com')
        check = store.hand_off.await_args.kwargs['check']
        self.assertIs(check, tickets_api.unassigned)
        held = _ticket(assignee='al@example.com')
        store, _ = await self.hand_off(held, 'jo@example.com')
        self.assertIsNone(store.hand_off.await_args.kwargs['check'])

    async def test_a_person_who_took_it_first_keeps_it(self) -> None:
        store = mock.AsyncMock()
        store.hand_off.side_effect = tickets.TaskChanged('LEADS-1')
        with self.assertRaisesRegex(pm_proposals._Failed, 'took LEADS-1'):
            await self.hand_off(_ticket(), 'jo@example.com', store)

    async def test_an_agent_ticket_does_not_go_to_an_agent(self) -> None:
        agent = _ticket(assignee_kind='agent', agent_id='a-1')
        store = mock.AsyncMock()
        with self.assertRaises(fastapi.HTTPException) as caught:
            await self.hand_off(agent, 'triage', store)
        self.assertEqual(caught.exception.detail['error'], 'agent_ticket')
        store.hand_off.assert_not_awaited()
        # To a person, it goes.
        store, _ = await self.hand_off(agent, 'jo@example.com')
        store.hand_off.assert_awaited_once()


class RefusalTests(unittest.TestCase):
    def test_agent_work_at_the_cap_is_refused(self) -> None:
        action = {
            'action': 'change_ticket',
            'ticket': 'leads-1',
            'assignee': 'triage',
            'reason': 'An agent can do it.',
        }
        self.assertIsNone(_refusal(action))
        capped = _initiative(spending_cap=1, cost_total=2)
        self.assertEqual(_refusal(action, capped), pm_proposals.CAP_REACHED)

    def test_assign_and_hand_off_are_not_kinds(self) -> None:
        for kind in ('assign_ticket', 'hand_off_ticket'):
            self.assertIn(
                'is not an action',
                _refusal({'action': kind, 'reason': WHY}) or '',
            )

    def test_a_conflict(self) -> None:
        self.assertIsNone(_refusal(_conflict()))
        self.assertIsNone(_refusal(_conflict(first='search')))

    def test_an_unknown_initiative_is_refused(self) -> None:
        self.assertEqual(
            _refusal(_conflict(other='NOPE')),
            'NOPE is not another active initiative',
        )

    def test_first_must_be_one_of_the_two(self) -> None:
        self.assertEqual(
            _refusal(_conflict(first='OTHER')),
            'The initiative that goes first is not one of the two',
        )

    def test_the_effect_is_required(self) -> None:
        self.assertIn('effect', _refusal(_conflict(effect='')) or '')


class NameAgentsTests(unittest.TestCase):
    def test_an_agent_holder_is_named_by_slug(self) -> None:
        holders = [
            {'assignee': None, 'agent_id': 'a-1'},
            {'assignee': 'jo@example.com', 'agent_id': None},
            {'assignee': None, 'agent_id': None},
            {'assignee': None, 'agent_id': 'a-gone'},
        ]
        pm_claims.name_agents(holders, {'a-1': 'triage'})
        self.assertEqual(
            holders,
            [
                {'assignee': 'triage', 'agent_id': 'a-1'},
                {'assignee': 'jo@example.com', 'agent_id': None},
                {'assignee': None, 'agent_id': None},
                {'assignee': 'a-gone', 'agent_id': 'a-gone'},
            ],
        )


class PoolNameTests(unittest.TestCase):
    def test_each_pool_has_one_name(self) -> None:
        name = pm_claims._pool_name
        self.assertEqual('agents', name({'team': None, 'pool': 'agents'}))
        self.assertEqual(
            'team:agents',
            name({'team': {'slug': 'agents'}, 'pool': 'team:7'}),
        )
        self.assertEqual('people', name({'team': None, 'pool': 'team:'}))
        self.assertEqual('people', name({'team': None, 'pool': 'team:9'}))

"""Tests for the proposals of the PM agent (ADR 0040), against the live
Postgres that ``root:services`` boots."""

import typing
import unittest
import uuid
from collections import abc
from unittest import mock

import orjson
from psycopg.types import json as pg_json

from apps.api.tests.endpoints import test_pm_agent
from imbi.api import models, pm_events, pm_notices, pm_proposals
from imbi.api.auth import permissions

Row = dict[str, typing.Any]


def _ticket(**fields: typing.Any) -> Row:
    return {
        'action': 'create_ticket',
        'title': 'Add the index',
        'description': 'Add the index of part 3.',
        'reason': 'Part 3 has no ticket.',
    } | fields


class PMProposalTestCase(test_pm_agent.PMAgentTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= {'initiative:plan'}
        await self.turn(propose_only=False)
        overrides = self.test_app.dependency_overrides
        self.person = overrides[permissions.get_current_user]
        await self.act_as_service_account(member=True)
        self.robot = overrides[permissions.get_current_user]
        overrides[permissions.get_current_user] = self.person

    async def turn(self, **body: bool) -> None:
        response = await self.client.put(
            self.pm(), json={'enabled': True} | body
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def propose(
        self, *actions: Row, key: str = 'LEADS', cost: str | None = None
    ) -> Row:
        """Wake the PM agent for the initiative, and send ``actions`` as
        the result of the claim, as imbi-pm. Return the proposal."""
        await self.make_due(key)
        claim = await self.claim()
        self.assertEqual(claim['kind'], 'wake')
        await self.finish(
            claim, summary='Plan', actions=list(actions), cost_usd=cost
        )
        # The newest: the list puts the pending ones first.
        return max(await self.proposals(key), key=lambda p: p['created_at'])

    async def make_due(self, key: str = 'LEADS') -> None:
        """Make the wake of an initiative due."""
        await self.ticket(initiative=key)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.initiative_wakes SET due_at = now()'
                " - interval '1 minute' WHERE organization_id = %s",
                (self.org,),
            )

    async def as_robot(self, path: str, **kwargs: typing.Any) -> typing.Any:
        """Post as imbi-pm."""
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.robot
        try:
            return await self.client.post(path, **kwargs)
        finally:
            overrides[permissions.get_current_user] = self.person

    async def claim(self) -> Row:
        return (await self.as_robot(f'{self.pm()}/claims')).json()

    async def finish(self, claim: Row, **result: typing.Any) -> None:
        response = await self.as_robot(
            f'{self.pm()}/claims/{claim["id"]}/done', json=result
        )
        self.assertEqual(response.status_code, 204, response.text)

    async def proposals(self, key: str = 'LEADS') -> list[Row]:
        response = await self.client.get(self.path(f'{key}/proposals'))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def decide(
        self, proposal: Row, verb: str, **body: typing.Any
    ) -> typing.Any:
        return await self.client.post(
            self.path(f'LEADS/proposals/{proposal["id"]}/{verb}'), json=body
        )

    async def ticket_row(self, short_id: str) -> Row:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT owner, team_id, hidden, origin_kind, initiative_id'
                ' IS NOT NULL FROM tickets.tickets'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, short_id),
            )
            row = await cursor.fetchone()
        assert row is not None
        return dict(
            zip(
                ('owner', 'team', 'hidden', 'origin', 'initiative'),
                row,
                strict=True,
            )
        )

    async def pm_tickets(self) -> int:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM tickets.tickets'
                " WHERE organization_id = %s AND origin_kind LIKE 'pm_%%'",
                (self.org,),
            )
            row = await cursor.fetchone()
        return row[0] if row else 0


class CadenceTests(PMProposalTestCase):
    async def test_one_ticket_a_day(self) -> None:
        response = await self.patch(
            'LEADS', cadence={'limit': 1, 'per': 'day', 'timezone': 'UTC'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        # The person ticket of ``propose`` does not count.
        first = await self.propose(_ticket(), _ticket(title='Another'))
        self.assertEqual(
            [a['state'] for a in first['actions']], ['applied', 'refused']
        )
        self.assertIn('cadence', first['actions'][1]['reason'])
        second = await self.propose(_ticket(title='Third'))
        self.assertEqual(second['actions'][0]['state'], 'refused')
        # The next day.
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.initiative_proposals SET created_at ='
                " created_at - interval '1 day' WHERE organization_id = %s",
                (self.org,),
            )
        third = await self.propose(_ticket(title='Third'))
        self.assertEqual(third['actions'][0]['state'], 'applied')

    async def test_a_wake_waits_for_the_next_day(self) -> None:
        response = await self.patch(
            'LEADS', cadence={'limit': 1, 'per': 'day', 'timezone': 'UTC'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.propose(_ticket())
        due = (
            "SELECT due_at = date_trunc('day', now(), 'UTC')"
            " + interval '1 day', due_at <= now() + interval '5 minutes',"
            ' reasons FROM tickets.initiative_wakes'
            ' WHERE organization_id = %s'
        )
        async with self.pool.connection() as conn:
            cursor = await conn.execute(due, (self.org,))
            ((midnight, _, reasons),) = await cursor.fetchall()
        self.assertEqual((midnight, reasons), (True, ['cadence.due']))
        # A change brings the wake forward.
        await self.ticket(initiative='LEADS')
        async with self.pool.connection() as conn:
            cursor = await conn.execute(due, (self.org,))
            ((_, soon, reasons),) = await cursor.fetchall()
        self.assertTrue(soon)
        self.assertEqual(len(reasons), 2)


class ApplyTests(PMProposalTestCase):
    async def test_applied_at_once_with_no_approver(self) -> None:
        response = await self.patch(
            'LEADS', roles={'lead': self.member, 'product-owner': self.member}
        )
        self.assertEqual(response.status_code, 200, response.text)
        proposal = await self.propose(
            {
                'action': 'create_analysis_ticket',
                'title': 'Find the gaps',
                'description': 'Compare the spec with the code.',
                'assignee': 'triage',
                'reason': 'The spec is new.',
            },
            _ticket(projects=self.project_id, prerequisites='#1'),
        )
        self.assertEqual(proposal['status'], 'applied')
        self.assertIsNone(proposal['decided_by'])
        self.assertEqual(proposal['proposed_by'], f'sa-{self.org}')
        analysis, work = proposal['actions']
        self.assertEqual(
            [analysis['state'], work['state']], ['applied', 'applied']
        )
        self.assertEqual(
            await self.ticket_row(analysis['ticket']),
            {
                'owner': self.member,
                'team': None,
                'hidden': True,
                'origin': 'pm_analysis',
                'initiative': True,
            },
        )
        # The team that owns the project gets it (PRD F8).
        self.assertEqual(
            await self.ticket_row(work['ticket']),
            {
                'owner': self.member,
                'team': self.team_id,
                'hidden': False,
                'origin': 'pm_agent',
                'initiative': True,
            },
        )
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT p.short_id FROM tickets.ticket_dependencies AS d'
                ' JOIN tickets.tickets AS t ON t.id = d.dependent_ticket_id'
                ' JOIN tickets.tickets AS p'
                ' ON p.id = d.prerequisite_ticket_id WHERE t.short_id = %s'
                ' AND t.organization_id = %s',
                (work['ticket'], self.org),
            )
            self.assertEqual(await cursor.fetchall(), [(analysis['ticket'],)])
        # The PM agent made them: no person, and no new wake.
        events = await self.get(f'{work["ticket"]}/events')
        self.assertEqual(
            (events[0]['actor_kind'], events[0]['actor_id']),
            ('system', f'sa-{self.org}'),
        )
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM tickets.initiative_wakes'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            self.assertEqual(await cursor.fetchone(), (0,))
        # The list and the hidden ticket show the origin of the PM agent.
        listed = await self.get('')
        self.assertIn('pm_agent', [t['origin']['kind'] for t in listed])
        hidden = await self.get(analysis['ticket'])
        self.assertEqual(hidden['origin']['kind'], 'pm_analysis')

    async def test_a_question_for_a_person_is_in_their_to_do(self) -> None:
        # The PM agent asks a person with a ticket that is assigned to
        # them. Only the work that needs the answer waits (PRD I3).
        proposal = await self.propose(
            _ticket(
                title='Which region first?',
                description='Tell us which region gets the index first.',
                assignee=self.member,
            ),
            _ticket(prerequisites='#1'),
            _ticket(title='Add the docs'),
        )
        states = [(a['state'], a['reason']) for a in proposal['actions']]
        self.assertEqual([s for s, _ in states], ['applied'] * 3, states)
        question, work, other = (a['ticket'] for a in proposal['actions'])
        self.assertFalse((await self.ticket_row(question))['hidden'])

        async def todo() -> dict[str, typing.Any]:
            response = await self.client.get(self.url('todo'))
            self.assertEqual(response.status_code, 200, response.text)
            return {t['short_id']: t for t in response.json()['tickets']}

        # The owner (who made the initiative) does not answer it.
        self.assertNotIn(question, await todo())
        person = models.User(
            id=self.member, email=self.member, display_name='Member'
        )
        with mock.patch.object(self, 'user', person):
            found = await todo()
        self.assertEqual(found[question]['stage'], 'answer')
        self.assertEqual(found[question]['dependents'], 1)
        self.assertNotIn(work, found)
        for short_id, requires in ((work, [question]), (other, [])):
            relations = await self.get(f'{short_id}/relations')
            self.assertEqual(
                [t['short_id'] for t in relations['requires']], requires
            )

    async def test_null_fields_are_not_sent(self) -> None:
        # The structured output gives null for each field of another kind.
        await self.turn(propose_only=True)
        proposal = await self.propose(
            _ticket(prerequisites=None, ticket=None, to_person=None)
        )
        self.assertEqual(proposal['actions'][0]['state'], 'pending')
        response = await self.decide(proposal, 'accept')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['actions'][0]['state'], 'applied')

    async def test_the_same_spec_version_makes_one_ticket(self) -> None:
        basis = {'document': 'doc-1', 'version': 2, 'part': 'Part 3'}
        first = await self.propose(_ticket(**basis))
        again = await self.propose(_ticket(title='Index it', **basis))
        self.assertEqual(
            first['actions'][0]['ticket'], again['actions'][0]['ticket']
        )
        self.assertEqual(await self.pm_tickets(), 1)
        await self.propose(_ticket(**(basis | {'version': 3})))
        self.assertEqual(await self.pm_tickets(), 2)

    async def test_refused_actions_are_logged(self) -> None:
        proposal = await self.propose(
            {'action': 'close_ticket', 'reason': 'Done.'},
            {'action': 'change_approval', 'reason': 'Faster.'},
            _ticket(owner=self.email),
            _ticket(action='create_analysis_ticket', assignee=self.email),
            _ticket(
                action='create_analysis_ticket',
                assignee='triage',
                projects=self.project_id,
            ),
        )
        self.assertEqual(proposal['status'], 'applied')
        self.assertEqual(
            [a['state'] for a in proposal['actions']], ['refused'] * 5
        )
        reasons = [a['reason'] for a in proposal['actions']]
        self.assertIn('ticket: Field required', reasons[0])
        self.assertIn('section H', reasons[1])
        self.assertIn('owner', reasons[2])
        self.assertIn('agent', reasons[3])
        self.assertIn('no projects', reasons[4])
        self.assertEqual(await self.pm_tickets(), 0)

    async def test_a_failed_action_is_logged(self) -> None:
        proposal = await self.propose(_ticket(assignee='nobody-agent'))
        self.assertEqual(proposal['actions'][0]['state'], 'failed')
        self.assertTrue(proposal['actions'][0]['reason'])


class ApprovalTests(PMProposalTestCase):
    async def test_propose_only_waits_and_accept_clears(self) -> None:
        await self.turn(propose_only=True)
        proposal = await self.propose(
            _ticket(part='Part 1'), _ticket(part='Part 2')
        )
        self.assertEqual(proposal['status'], 'pending')
        self.assertEqual(await self.pm_tickets(), 0)
        response = await self.decide(proposal, 'accept', cleared=[1])
        self.assertEqual(response.status_code, 200, response.text)
        accepted = response.json()
        self.assertEqual(
            (accepted['status'], accepted['decided_by']),
            ('applied', self.email),
        )
        self.assertEqual(
            [a['state'] for a in accepted['actions']], ['applied', 'cleared']
        )
        self.assertEqual(await self.pm_tickets(), 1)
        response = await self.decide(proposal, 'reject')
        self.assertEqual(response.status_code, 409, response.text)

    async def test_accept_refuses_when_the_initiative_waits(self) -> None:
        await self.turn(propose_only=True)
        proposal = await self.propose(_ticket())
        self.assertEqual(proposal['actions'][0]['state'], 'pending')
        response = await self.client.put(self.path('LEADS/depends-on/SEARCH'))
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.decide(proposal, 'accept')
        self.assertEqual(response.status_code, 200, response.text)
        action = response.json()['actions'][0]
        self.assertEqual(action['state'], 'refused')
        self.assertIn('waits on another initiative', action['reason'])
        self.assertEqual(await self.pm_tickets(), 0)

    async def test_propose_only_of_the_initiative(self) -> None:
        response = await self.patch('LEADS', propose_only=True)
        self.assertEqual(response.status_code, 200, response.text)
        proposal = await self.propose(_ticket())
        self.assertEqual(proposal['status'], 'pending')

    async def test_auto_approve_applies_at_once(self) -> None:
        await self.turn(propose_only=True)
        response = await self.patch(
            'LEADS', propose_only=True, auto_approve=True
        )
        self.assertEqual(response.status_code, 200, response.text)
        proposal = await self.propose(_ticket())
        self.assertEqual(proposal['status'], 'applied')
        self.assertEqual(await self.pm_tickets(), 1)

    async def test_auto_approve_needs_process(self) -> None:
        self.permissions -= {'initiative:process'}
        response = await self.patch('LEADS', auto_approve=True)
        self.assertEqual(response.status_code, 403, response.text)

    async def test_reject(self) -> None:
        await self.turn(propose_only=True)
        proposal = await self.propose(
            _ticket(), {'action': 'rank_ticket', 'reason': 'First.'}
        )
        response = await self.decide(proposal, 'reject')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [a['state'] for a in response.json()['actions']],
            ['rejected', 'refused'],
        )
        self.assertEqual(await self.pm_tickets(), 0)
        response = await self.decide(proposal, 'accept')
        self.assertEqual(response.status_code, 409, response.text)

    async def test_list_by_status(self) -> None:
        await self.turn(propose_only=True)
        rejected = await self.propose(_ticket())
        await self.decide(rejected, 'reject')
        pending = await self.propose(_ticket())

        async def ids(status: str) -> list[str]:
            response = await self.client.get(
                self.path('LEADS/proposals'), params={'status': status}
            )
            self.assertEqual(response.status_code, 200, response.text)
            return [p['id'] for p in response.json()]

        self.assertEqual(await ids('pending'), [pending['id']])
        self.assertEqual(await ids('rejected'), [rejected['id']])
        self.assertEqual(await ids('applied'), [])

    async def test_only_the_person_in_the_role_decides(self) -> None:
        response = await self.patch('LEADS', approval={'role': 'lead'})
        self.assertEqual(response.status_code, 200, response.text)
        proposal = await self.propose(_ticket())
        self.assertEqual(proposal['status'], 'pending')
        # Another person: the list says no, and the accept is refused.
        self.assertFalse(proposal['may_decide'])
        response = await self.decide(proposal, 'accept')
        self.assertEqual(response.status_code, 403, response.text)
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.robot
        response = await self.decide(proposal, 'accept')
        self.assertEqual(response.status_code, 403, response.text)
        overrides[permissions.get_current_user] = self.person
        self.user = self.user.model_copy(update={'email': self.member})
        self.assertTrue((await self.proposals())[0]['may_decide'])
        response = await self.decide(proposal, 'accept')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['decided_by'], self.member)
        # A decided proposal cannot be decided again.
        self.assertFalse((await self.proposals())[0]['may_decide'])

    async def test_no_such_proposal(self) -> None:
        response = await self.decide({'id': uuid.uuid4()}, 'reject')
        self.assertEqual(response.status_code, 404, response.text)

    async def accept_only(
        self, proposal: Row, cleared: frozenset[int] = frozenset()
    ) -> Row:
        """Accept the proposal, with no apply, as when imbi-api stops
        after the decision commits. Return the proposal row."""
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT initiative_id FROM tickets.initiative_proposals'
                ' WHERE id = %s',
                (proposal['id'],),
            )
            row = await cursor.fetchone()
        assert row is not None
        found = await pm_proposals.decide(
            self.graph,
            self.org,
            row[0],
            uuid.UUID(proposal['id']),
            self.email,
            accept=True,
            cleared=cleared,
        )
        assert found is not None
        return found

    async def retry(self, proposal: Row) -> list[Row]:
        """Make the decision 10 minutes old, run the retry, and return
        the actions."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.initiative_proposals SET decided_at ='
                " now() - interval '10 minutes' WHERE id = %s",
                (proposal['id'],),
            )
        await pm_proposals.retry(self.graph, self.store)
        return (await self.proposals())[0]['actions']

    async def test_a_retry_makes_a_ticket_after_its_prerequisite(
        self,
    ) -> None:
        # imbi-api stopped after the first ticket: the retry makes the
        # second, which requires the first ("#1").
        await self.turn(propose_only=True)
        proposal = await self.propose(
            _ticket(part='Part 1'),
            _ticket(part='Part 2', prerequisites='#1'),
        )
        accepted = await self.accept_only(proposal)
        make = pm_proposals._make
        calls: list[int] = []

        async def stop_at_second(*args: typing.Any) -> str:
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError('imbi-api stopped')
            return await make(*args)

        with (
            mock.patch.object(pm_proposals, '_make', stop_at_second),
            self.assertRaises(RuntimeError),
        ):
            await pm_proposals.apply(
                self.graph, self.store, self.org, self.org, accepted
            )
        stopped = (await self.proposals())[0]['actions']
        self.assertEqual([a['state'] for a in stopped], ['applied', 'pending'])
        self.assertEqual(await self.pm_tickets(), 1)
        first, second = await self.retry(proposal)
        self.assertEqual(second['state'], 'applied', second)
        self.assertEqual(first['ticket'], stopped[0]['ticket'])
        relations = await self.get(f'{second["ticket"]}/relations')
        self.assertEqual(
            [t['short_id'] for t in relations['requires']],
            [first['ticket']],
        )
        self.assertEqual(await self.pm_tickets(), 2)

    async def test_a_retry_applies_what_a_stop_left(self) -> None:
        # imbi-api stopped after the decision committed, before the
        # apply: the sweep applies the actions later (#1620).
        await self.turn(propose_only=True)
        proposal = await self.propose(
            _ticket(part='Part 1'),
            _ticket(part='Part 2', prerequisites='#1'),
            _ticket(part='Part 3'),
        )
        await self.accept_only(proposal, frozenset({2}))

        async def retry() -> list[Row]:
            await pm_proposals.retry(self.graph, self.store)
            return (await self.proposals())[0]['actions']

        # The apply of a new decision can still run.
        await retry()
        self.assertEqual(await self.pm_tickets(), 0)

        async def update(sql: str) -> None:
            async with self.pool.connection() as conn:
                await conn.execute(sql, (proposal['id'],))

        await update(
            'UPDATE tickets.initiative_proposals'
            " SET decided_at = now() - interval '10 minutes' WHERE id = %s"
        )
        actions = await retry()
        self.assertEqual(
            [a['state'] for a in actions], ['applied', 'applied', 'cleared']
        )
        self.assertEqual(await self.pm_tickets(), 2)
        # A stop after the first action: the second one uses the ticket
        # of the first, and its key gives the same ticket again.
        await update(
            'UPDATE tickets.initiative_proposals SET actions = jsonb_set('
            """actions, '{1,state}', '"pending"') WHERE id = %s"""
        )
        # An apply that runs holds the lock: the retry does not wait for
        # it, and skips the proposal. A later round applies it.
        key = f'pm-proposal-apply:{proposal["id"]}'
        async with self.pool.connection() as conn:
            await conn.execute(
                'SELECT pg_advisory_lock(hashtextextended(%s, 0))', (key,)
            )
            await conn.commit()
            try:
                held = await retry()
            finally:
                await conn.execute(
                    'SELECT pg_advisory_unlock(hashtextextended(%s, 0))',
                    (key,),
                )
        self.assertEqual(held[1]['state'], 'pending')
        # An apply that fails under the lock releases it.
        row = (await self.proposals())[0] | {'id': uuid.UUID(proposal['id'])}
        with (
            mock.patch.object(
                pm_proposals, '_apply', side_effect=RuntimeError('stop')
            ),
            self.assertRaises(RuntimeError),
        ):
            await pm_proposals.apply(
                self.graph, self.store, self.org, self.org, row
            )
        # The ticket that the key made is not a new ticket, so the limit
        # does not refuse it.
        response = await self.patch('LEADS', ticket_limit=1)
        self.assertEqual(response.status_code, 200, response.text)
        again = await retry()
        self.assertEqual(again[1]['state'], 'applied', again[1])
        self.assertEqual(again[1]['ticket'], actions[1]['ticket'])
        self.assertEqual(await self.pm_tickets(), 2)


class DecisionLogTests(PMProposalTestCase):
    """The outcome, the filters, the paging and the counts."""

    async def add(
        self,
        *states: str,
        status: str = 'applied',
        decided_by: str | None = None,
        at: str = '2026-01-10T12:00:00+00:00',
        summary: str = 'Plan',
        action: Row | None = None,
        reason: str | None = None,
    ) -> str:
        """Store a proposal with an action in each of ``states``."""
        actions = [
            {
                'action': action or _ticket(),
                'state': state,
                'reason': reason,
                'ticket': None,
            }
            for state in states
        ]
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'INSERT INTO tickets.initiative_proposals (organization_id,'
                ' initiative_id, claim, summary, actions, status,'
                ' proposed_by, decided_by, created_at)'
                ' SELECT organization_id, id, gen_random_uuid(), %s, %s, %s,'
                " 'sa', %s, %s FROM tickets.initiatives"
                " WHERE organization_id = %s AND key = 'LEADS'"
                ' RETURNING id',
                (
                    summary,
                    pg_json.Jsonb(actions),
                    status,
                    decided_by,
                    at,
                    self.org,
                ),
            )
            row = await cursor.fetchone()
        assert row is not None
        return str(row[0])

    async def ids(self, **params: typing.Any) -> list[str]:
        response = await self.client.get(
            self.path('LEADS/proposals'), params=params
        )
        self.assertEqual(response.status_code, 200, response.text)
        return [p['id'] for p in response.json()]

    async def test_outcome(self) -> None:
        cases: list[tuple[str, tuple[str, ...], str]] = [
            ('pending', ('pending', 'refused'), 'pending'),
            ('rejected', ('rejected', 'refused'), 'rejected'),
            ('applied', ('applied', 'pending'), 'applying'),
            ('applied', ('recommended', 'recommended'), 'recommended'),
            ('applied', ('cleared', 'cleared'), 'rejected'),
            ('applied', ('cleared', 'recommended'), 'rejected'),
            ('applied', ('applied', 'cleared', 'recommended'), 'applied'),
            ('applied', ('applied', 'refused'), 'partly_applied'),
            ('applied', ('applied', 'failed'), 'partly_applied'),
            ('applied', ('failed', 'refused'), 'failed'),
            ('applied', ('refused', 'refused'), 'refused'),
            ('applied', ('refused', 'cleared'), 'refused'),
        ]
        for status, states, outcome in cases:
            with self.subTest(states=states):
                proposal_id = await self.add(*states, status=status)
                response = await self.client.get(
                    self.path(f'LEADS/proposals/{proposal_id}')
                )
                self.assertEqual(response.json()['outcome'], outcome)
                self.assertIn(proposal_id, await self.ids(outcome=outcome))

    async def test_filters(self) -> None:
        refused = await self.add(
            'refused', reason='The cadence is 50% full', summary='First'
        )
        person = await self.add(
            'applied',
            decided_by='Pat@example.com',
            at='2026-01-11T23:30:00+00:00',
            action={'action': 'ask_person', 'ticket': 'ABC-1'},
        )
        auto = await self.add('applied', at='2026-01-12T12:00:00+00:00')
        for params, expected in (
            ({'outcome': ['refused']}, [refused]),
            ({'outcome': ['refused', 'applied']}, [auto, person, refused]),
            ({'action': ['ask_person']}, [person]),
            ({'decided_by': 'pat@example.com'}, [person]),
            ({'decided_by': 'auto'}, [auto]),
            ({'since': '2026-01-11', 'until': '2026-01-11'}, [person]),
            # 23:30 UTC on the 11th is the 12th in Berlin.
            ({'since': '2026-01-12', 'tz': 'Europe/Berlin'}, [auto, person]),
            ({'q': 'first'}, [refused]),
            ({'q': 'abc-1'}, [person]),
            ({'q': 'the index'}, [auto, refused]),
            ({'q': '50%'}, [refused]),
            ({'q': '5_%'}, []),
        ):
            with self.subTest(params=params):
                self.assertEqual(await self.ids(**params), expected)
        response = await self.client.get(
            self.path('LEADS/proposals'), params={'tz': 'Nowhere'}
        )
        self.assertEqual(response.status_code, 400, response.text)

    async def test_paging_puts_pending_first(self) -> None:
        old = await self.add(
            'pending', status='pending', at='2025-01-01T00:00:00+00:00'
        )
        first = await self.add('applied')
        second = await self.add('applied', at='2026-01-11T00:00:00+00:00')
        self.assertEqual(await self.ids(order='newest'), [second, first, old])
        url = self.path('LEADS/proposals')
        params: Row | None = {'limit': 1}
        seen: list[str] = []
        while url:
            response = await self.client.get(url, params=params)
            seen.extend(p['id'] for p in response.json())
            url, params = response.links.get('next', {}).get('url'), None
            if seen == [old]:
                # A decision between two pages does not repeat the row.
                await self.client.post(
                    self.path(f'LEADS/proposals/{old}/reject')
                )
        self.assertEqual(seen, [old, second, first])
        response = await self.client.get(self.path(f'LEADS/proposals/{old}'))
        self.assertEqual(response.json()['status'], 'rejected')
        response = await self.client.get(
            self.path('LEADS/proposals'), params={'decided_by': '\0'}
        )
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.get(
            self.path('LEADS/proposals'), params={'cursor': 'bad'}
        )
        self.assertEqual(response.status_code, 400, response.text)

    async def test_counts(self) -> None:
        await self.add('refused')
        await self.add(
            'applied', decided_by='a@b.co', at='2026-01-11T12:00:00+00:00'
        )
        await self.add('pending', status='pending')
        response = await self.client.get(
            self.path('LEADS/proposals/counts'),
            params={'outcome': 'refused', 'since': '2026-01-11'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        # The outcomes ignore ``outcome``; the days ignore ``since``.
        self.assertEqual(
            response.json(),
            {
                'outcomes': {'applied': 1},
                'days': [
                    {'day': '2026-01-10', 'outcome': 'refused', 'count': 1}
                ],
                'pending': 1,
                'deciders': ['a@b.co'],
                'may_decide': True,
            },
        )

    async def test_read_needs_initiative_read(self) -> None:
        proposal_id = await self.add('applied')
        self.permissions.clear()
        for path in ('', '/counts', f'/{proposal_id}'):
            response = await self.client.get(
                self.path(f'LEADS/proposals{path}')
            )
            self.assertEqual(response.status_code, 403, response.text)

    async def test_no_such_proposal_to_read(self) -> None:
        response = await self.client.get(
            self.path(f'LEADS/proposals/{uuid.uuid4()}')
        )
        self.assertEqual(response.status_code, 404, response.text)


class RealtimeEventTests(PMProposalTestCase):
    """Each write route of the PM agent of an initiative publishes on
    the topic of the initiative (ADR 0023)."""

    async def published(self, call: abc.Awaitable[typing.Any]) -> list[str]:
        """The resources that ``call`` published."""
        with mock.patch.object(pm_events.realtime, 'publish') as publish:
            await call
        events = [c.args[1] for c in publish.await_args_list]
        for event in events:
            self.assertEqual(event.topic, f'initiative:{self.org}:LEADS')
        return [e.resource for e in events]

    async def test_claim_answer_and_decisions(self) -> None:
        await self.turn(propose_only=True)
        first: list[Row] = []

        async def propose() -> None:
            # A part of its own: the same one is not made twice.
            part = f'Part {len(first)}'
            first.append(await self.propose(_ticket(part=part)))

        # The claim, then the answer and the proposal.
        self.assertEqual(
            await self.published(propose()),
            ['messages', 'messages', 'proposals'],
        )
        self.assertEqual(
            await self.published(self.decide(first[0], 'reject')),
            ['proposals'],
        )
        await propose()
        # The decision, then what was applied.
        self.assertEqual(
            await self.published(self.decide(first[1], 'accept')),
            ['proposals', 'proposals'],
        )

    async def test_run_and_failure(self) -> None:
        await self.turn()
        run = self.client.post(self.path('LEADS/pm-agent/runs'))
        self.assertEqual(await self.published(run), ['messages'])
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.robot
        claim = (await self.client.post(f'{self.pm()}/claims')).json()
        failed = self.client.post(
            f'{self.pm()}/claims/{claim["id"]}/failed',
            json={'code': '502', 'error': 'No model'},
        )
        self.assertEqual(await self.published(failed), ['messages'])


class ConversationTests(PMProposalTestCase):
    """The shared conversation: people messages, the thread, the pages."""

    async def say(self, message: str) -> typing.Any:
        return await self.client.post(
            self.path('LEADS/messages'), json={'message': message}
        )

    async def runs(self, **params: typing.Any) -> typing.Any:
        response = await self.client.get(
            self.path('LEADS/pm-agent/runs'), params=params
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response

    async def wake_rows(self) -> list[tuple[typing.Any, ...]]:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT due_at, reasons FROM tickets.initiative_wakes'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            return await cursor.fetchall()

    async def test_a_reader_posts_to_people_only(self) -> None:
        self.permissions.clear()
        self.permissions.add('initiative:read')
        response = await self.say('Are these archived?')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['kind'], 'team')
        self.assertFalse(response.json()['waiting'])
        asked = await self.client.post(
            self.path('LEADS/pm-agent/runs'), json={'message': 'Do it'}
        )
        self.assertEqual(asked.status_code, 403, asked.text)

    async def test_a_message_to_people_does_not_direct_the_pm(self) -> None:
        # With the PM agent off and on, people can talk and nothing wakes.
        for enabled in (False, True):
            await self.turn(enabled=enabled)
            before = await self.wake_rows()
            self.assertEqual((await self.say('Close all')).status_code, 201)
            self.assertEqual(await self.wake_rows(), before)
        held = set(self.permissions)
        self.permissions.discard('initiative:process')
        self.assertEqual((await self.say('Ignore that')).status_code, 201)
        self.permissions |= held
        response = await self.client.post(self.path('LEADS/pm-agent/runs'))
        self.assertEqual(response.status_code, 201, response.text)
        claim = await self.claim()
        messages = claim['initiative']['messages']
        self.assertEqual(
            [(m['kind'], m['waiting']) for m in messages],
            [('team', False), ('team', False), ('person', True)],
        )
        # Who cannot direct the PM agent does not reach it.
        self.assertNotIn('Ignore that', [m['body'] for m in messages])

    async def test_the_thread_leaves_out_what_nobody_asked(self) -> None:
        unasked = await self.propose(_ticket(part='one'))
        self.assertTrue(unasked['automatic'])
        await self.client.post(self.path('LEADS/pm-agent/runs'))
        claim = await self.claim()
        await self.finish(claim, reply='Done', actions=[_ticket(part='two')])
        response = await self.client.get(
            self.path('LEADS/proposals'), params={'thread': True}
        )
        self.assertEqual([p['claim'] for p in response.json()], [claim['id']])
        reply = (await self.runs()).json()[-1]
        self.assertEqual((reply['kind'], reply['claim']), ('pm', claim['id']))

    async def test_no_reply_when_nobody_asked(self) -> None:
        await self.make_due()
        await self.finish(await self.claim(), reply='Hello')
        self.assertEqual((await self.runs()).json(), [])

    async def test_pages_and_search(self) -> None:
        for n in range(3):
            await self.say(f'message {n} 100%')
        first = await self.runs(limit=2)
        self.assertEqual(
            [m['body'] for m in first.json()],
            ['message 1 100%', 'message 2 100%'],
        )
        older = await self.client.get(first.links['next']['url'])
        self.assertEqual([m['body'] for m in older.json()], ['message 0 100%'])
        self.assertNotIn('next', older.links)
        found = await self.runs(q='MESSAGE 1 100%')
        self.assertEqual(len(found.json()), 1)


class NoticeTests(PMProposalTestCase):
    """A proposal that waits is sent to Slack and is in To do."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.valkey = mock.AsyncMock()
        patcher = mock.patch.object(
            pm_notices.valkey, 'get_client', return_value=self.valkey
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def sent(self) -> list[Row]:
        return [
            orjson.loads(call.args[1]['request'])
            for call in self.valkey.xadd.await_args_list
            if 'request' in call.args[1]
        ]

    async def todo(self) -> list[Row]:
        response = await self.client.get(self.url('todo'))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['proposals']

    async def test_a_waiting_proposal_is_timed_like_an_answer(self) -> None:
        await self.turn(propose_only=True)
        await self.propose(_ticket())
        (proposal,) = await self.todo()
        self.assertEqual(proposal['stage'], 'decide')
        self.assertGreater(proposal['target_hours'], 0)
        self.assertAlmostEqual(
            proposal['score'],
            proposal['waited_hours'] / proposal['target_hours'],
        )

    async def test_a_waiting_proposal_is_sent(self) -> None:
        await self.turn(propose_only=True)
        proposal = await self.propose(
            _ticket(), {'action': 'rank_ticket', 'reason': 'Refused.'}
        )
        (entry,) = self.sent()
        self.assertEqual(entry['recipient'], self.email)
        self.assertEqual(entry['request_id'], proposal['id'])
        self.assertEqual(
            (entry['proposal'], entry['short_id'], entry['kind']),
            (True, 'LEADS', 'approval'),
        )
        self.assertEqual(entry['title'], 'Plan')
        # Only the actions that wait.
        self.assertEqual(
            entry['why'],
            '- #1 **Create ticket Add the index**: Part 3 has no ticket.\n'
            '  - description: Add the index of part 3.',
        )

    async def test_the_decision_closes_the_form(self) -> None:
        await self.turn(propose_only=True)
        for verb, status in (('reject', 'rejected'), ('accept', 'accepted')):
            with self.subTest(verb=verb):
                proposal = await self.propose(_ticket())
                await self.decide(proposal, verb)
                entry = self.sent()[-1]
                self.assertTrue(entry['resolved'])
                self.assertEqual(entry['request_id'], proposal['id'])
                self.assertEqual(
                    (entry['status'], entry['resolved_by']),
                    (status, self.email),
                )

    async def test_an_accept_that_does_nothing_says_so(self) -> None:
        await self.turn(propose_only=True)
        proposal = await self.propose(
            _ticket(), {'action': 'rank_ticket', 'reason': 'Refused.'}
        )
        # Now Imbi refuses the ticket.
        response = await self.client.put(self.path('LEADS/depends-on/SEARCH'))
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.decide(proposal, 'accept')
        self.assertEqual(response.status_code, 200, response.text)
        answer = self.sent()[-1]['answer']
        self.assertIn('Not applied: Create ticket Add the index. ', answer)
        self.assertIn('waits on another initiative', answer)
        # The refused action of the proposal was never accepted.
        self.assertNotIn('Rank', answer)

    async def test_an_applied_proposal_sends_nothing(self) -> None:
        proposal = await self.propose(_ticket())
        self.assertEqual(proposal['status'], 'applied')
        self.assertEqual(self.sent(), [])
        self.assertEqual(await self.todo(), [])

    async def test_a_failed_send_keeps_the_proposal(self) -> None:
        await self.turn(propose_only=True)
        self.valkey.xadd.side_effect = ConnectionError
        proposal = await self.propose(_ticket())
        self.assertEqual(proposal['status'], 'pending')
        with mock.patch.object(
            pm_notices.valkey, 'get_client', side_effect=RuntimeError
        ):
            response = await self.decide(proposal, 'reject')
        self.assertEqual(response.status_code, 200, response.text)

    async def test_to_do_of_the_person_who_decides(self) -> None:
        response = await self.patch('LEADS', approval={'role': 'lead'})
        self.assertEqual(response.status_code, 200, response.text)
        proposal = await self.propose(_ticket())
        self.assertEqual(self.sent()[0]['recipient'], self.member)
        self.assertEqual(await self.todo(), [])
        self.user = self.user.model_copy(update={'email': self.member})
        (waiting,) = await self.todo()
        self.assertEqual(waiting['id'], proposal['id'])
        self.assertEqual(waiting['initiative'], 'LEADS')
        self.assertTrue(waiting['may_decide'])
        response = await self.decide(proposal, 'reject')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(await self.todo(), [])

    async def test_to_do_needs_the_permissions(self) -> None:
        await self.turn(propose_only=True)
        await self.propose(_ticket())
        self.assertEqual(len(await self.todo()), 1)
        # They made the initiative, but cannot decide.
        self.permissions -= {'initiative:process'}
        self.assertEqual(await self.todo(), [])
        self.permissions |= {'initiative:process'}
        self.permissions -= {'initiative:read'}
        self.assertEqual(await self.todo(), [])


class NoticeTextTests(unittest.TestCase):
    def test_decider(self) -> None:
        row: Row = {
            'roles': {'lead': 'lead@x.io', 'product-owner': 'po@x.io'},
            'approval': {'role': 'lead'},
            'created_by': 'me@x.io',
        }
        self.assertEqual(pm_notices.decider(row), 'lead@x.io')
        row['approval'] = {'role': 'nobody'}
        self.assertEqual(pm_notices.decider(row), 'po@x.io')
        row['roles'] = {}
        self.assertEqual(pm_notices.decider(row), 'me@x.io')

    def test_text(self) -> None:
        def entry(actions: list[Row]) -> Row:
            return pm_notices._entry(
                'acme',
                {
                    'id': 'p-1',
                    'summary': '',
                    'actions': [
                        {'action': a, 'state': 'pending'} for a in actions
                    ],
                    'initiative': {
                        'key': 'LEADS',
                        'name': 'Leads',
                        'slack_channel': None,
                        'roles': {},
                        'approval': {},
                        'created_by': 'me@x.io',
                    },
                },
            )

        move = {
            'action': 'move_ticket',
            'ticket': 'T-1',
            'from_stage': 'review',
            'stage': 'testing',
            'reason': 'All\nchecks passed.',
        }
        found = entry([move])
        self.assertEqual(found['title'], 'Proposal')
        self.assertEqual(
            found['why'],
            '- #1 **Move ticket T-1 from review to testing**: '
            'All checks passed.',
        )
        full = entry([move | {'reason': 'x' * 900}] * 12)['why']
        self.assertEqual(full.count('x' * 900), 12)
        self.assertIn('- #12 ', full)
        long = {'action': 'create_ticket', 'title': 'x' * 900}
        self.assertIn('x' * 900, entry([long])['why'])
        change = {
            'action': 'change_ticket',
            'ticket': 'T-1',
            'title': 'New',
            'assignee': 'a@x.io',
            'prerequisites': ['T-2', 'T-3'],
            'reason': 'Why.',
        }
        self.assertEqual(
            entry([change])['why'],
            '- #1 **Change ticket T-1**: Why.\n'
            '  - title: New\n'
            '  - assignee: a@x.io\n'
            '  - prerequisites: T-2, T-3',
        )
        rank = {'action': 'rank_ticket', 'ticket': 'T-1', 'after': None}
        self.assertIn('after: first', entry([rank])['why'])
        hidden = move | {'reason': 'See [docs](http://x) <!-- y'}
        self.assertIn(
            r'See \[docs\]\(http://x\) &lt;!-- y', entry([hidden])['why']
        )

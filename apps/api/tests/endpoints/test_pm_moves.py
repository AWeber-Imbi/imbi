"""Tests for the moves of the PM agent between the stages of a process,
and for what a wake says about a ticket, against the live Postgres that
``root:services`` boots."""

import datetime
import typing
import unittest
import uuid
from unittest import mock

from apps.api.tests.endpoints import test_pm_ticket_changes
from imbi.api import pm_claims, tickets
from imbi.api.auth import permissions
from imbi.api.tickets import stages, store, wakes

Row = dict[str, typing.Any]

STAGES: list[Row] = [
    {
        'stage': 'implementing',
        'exit': 'finished',
        'holder': {'roles': ['engineer']},
    },
    {
        'stage': 'review',
        'exit': 'finished',
        'holder': {'roles': ['engineer']},
    },
    {
        'stage': 'testing',
        'exit': 'decision',
        'approver': {'role': 'product-owner'},
        'on_no': 'implementing',
    },
    {'stage': 'production', 'exit': 'fact', 'fact': 'merged'},
]


class PMMoveTestCase(test_pm_ticket_changes.PMTicketChangeTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.process(STAGES)

    async def process(self, table: list[Row]) -> None:
        response = await self.patch(
            'LEADS', roles={'product-owner': self.member}, stages=table
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def stage(self, short_id: str) -> str | None:
        row = await self.store.get(self.org, short_id)
        assert row is not None
        return stages.current(row)

    async def put(self, short_id: str, stage: str) -> None:
        """Put the ticket in a stage, whatever the gates say."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET custom_fields ='
                " jsonb_build_object('stage', %s::text)"
                ' WHERE organization_id = %s AND short_id = %s',
                (stage, self.org, short_id),
            )

    async def comment(self, short_id: str, body: str) -> None:
        response = await self.client.post(
            self.url(f'{short_id}/reply'), json={'body': body}
        )
        self.assertLess(response.status_code, 300, response.text)

    async def move(
        self, short_id: str, from_stage: str, stage: str, **fields: object
    ) -> Row:
        proposal = await self.propose(
            {
                'action': 'move_ticket',
                'ticket': short_id,
                'from_stage': from_stage,
                'stage': stage,
                'reason': 'Chris: the save button does nothing in testing.',
            }
            | fields
        )
        return proposal['actions'][0]

    async def wake(self) -> Row:
        """Claim a due wake as imbi-pm. Return its initiative."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.initiative_wakes SET due_at = now()'
                " - interval '1 minute' WHERE organization_id = %s",
                (self.org,),
            )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.robot
        try:
            response = await self.client.post(f'{self.pm()}/claims')
        finally:
            overrides[permissions.get_current_user] = self.person
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['kind'], 'wake')
        return response.json()['initiative']


class MoveTests(PMMoveTestCase):
    async def test_a_bug_in_testing_goes_back(self) -> None:
        short_id = await self.person_ticket()
        await self.put(short_id, 'testing')
        action = await self.move(short_id, 'testing', 'implementing')
        self.assertEqual(action['state'], 'applied', action)
        self.assertEqual(
            action['changes']['stage'],
            {'from': 'testing', 'to': 'implementing'},
        )
        self.assertEqual(await self.stage(short_id), 'implementing')
        events = await self.get(f'{short_id}/events')
        self.assertTrue(
            any(
                'save button' in str(e['payload'].get('note'))
                for e in events
                if e['actor_id'] == f'sa-{self.org}'
            ),
            events,
        )
        # Nobody said yes or no, and the move is not a decision.
        self.assertNotIn('stage.decided', [e['type'] for e in events])

    async def test_it_moves_on_past_finished_work_only(self) -> None:
        short_id = await self.person_ticket()
        action = await self.move(short_id, 'implementing', 'testing')
        self.assertEqual(action['state'], 'applied', action)
        action = await self.move(short_id, 'testing', 'production')
        self.assertEqual(action['state'], 'failed', action)
        self.assertIn('approver', action['reason'])
        self.assertEqual(await self.stage(short_id), 'testing')

    async def test_a_ticket_that_moved_stays(self) -> None:
        short_id = await self.person_ticket()
        action = await self.move(short_id, 'testing', 'implementing')
        self.assertEqual(action['state'], 'refused', action)
        self.assertIn("'implementing' now", action['reason'])
        # Also when it moves between the check and the write.
        with self.assertRaises(tickets.TaskChanged):
            await self.store.move_stage(
                self.org,
                short_id,
                'review',
                None,
                store.IMBI,
                check=lambda row: stages.current(row) == 'testing',
                pm=True,
            )

    async def test_an_unknown_stage_fails(self) -> None:
        short_id = await self.person_ticket()
        action = await self.move(short_id, 'implementing', 'nowhere')
        self.assertEqual(action['state'], 'failed', action)
        self.assertIn('nowhere', action['reason'])

    async def test_a_ticket_with_no_process(self) -> None:
        await self.process([])
        short_id = await self.person_ticket()
        action = await self.move(short_id, 'testing', 'implementing')
        self.assertEqual(action['state'], 'refused', action)
        self.assertIn('no process', action['reason'])

    async def test_the_loop_has_a_limit_until_a_person_acts(self) -> None:
        short_id = await self.person_ticket()
        for _ in range(store.MAX_PM_RETURNS):
            await self.put(short_id, 'testing')
            action = await self.move(short_id, 'testing', 'implementing')
            self.assertEqual(action['state'], 'applied', action)
        await self.put(short_id, 'testing')
        action = await self.move(short_id, 'testing', 'implementing')
        self.assertEqual(action['state'], 'failed', action)
        self.assertIn('a person decides', action['reason'])
        await self.comment(short_id, 'Still broken.')
        action = await self.move(short_id, 'testing', 'implementing')
        self.assertEqual(action['state'], 'applied', action)

    async def test_a_move_waits_for_approval(self) -> None:
        await self.turn(propose_only=True)
        short_id = await self.person_ticket()
        await self.put(short_id, 'testing')
        action = await self.move(short_id, 'testing', 'implementing')
        self.assertEqual(action['state'], 'pending', action)
        self.assertEqual(await self.stage(short_id), 'testing')


class StartTests(PMMoveTestCase):
    """The stage that a new ticket of the PM agent starts in."""

    async def start(self, **fields: object) -> Row:
        proposal = await self.propose(
            {
                'action': 'create_ticket',
                'title': 'Add the button',
                'description': 'The design is in another ticket.',
                'reason': 'The design needs a change in this repository.',
            }
            | fields
        )
        return proposal['actions'][0]

    async def test_the_first_stage_is_the_default(self) -> None:
        for stage in (None, ' '):
            action = await self.start(stage=stage, title=f'Part {stage!r}')
            self.assertEqual(action['state'], 'applied', action)
            self.assertEqual(
                await self.stage(action['ticket']), 'implementing'
            )

    async def test_a_later_stage(self) -> None:
        action = await self.start(stage='review')
        self.assertEqual(action['state'], 'applied', action)
        self.assertEqual(await self.stage(action['ticket']), 'review')
        # It never was in the stage before, so no workflow starts there.
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT e.payload->'to'->>'stage' FROM tickets.events AS e"
                ' JOIN tickets.tickets AS t ON t.id = e.ticket_id'
                ' WHERE t.organization_id = %s AND t.short_id = %s'
                " AND e.type = 'custom_fields.changed' ORDER BY e.seq",
                (self.org, action['ticket']),
            )
            self.assertEqual(await cursor.fetchall(), [('review',)])

    async def test_not_past_a_gate(self) -> None:
        # It uses no place of the limit, so the next one fits.
        response = await self.patch('LEADS', ticket_limit=1)
        self.assertEqual(response.status_code, 200, response.text)
        ticket = {
            'action': 'create_ticket',
            'description': 'The design is in another ticket.',
            'reason': 'The design needs a change in this repository.',
        }
        proposal = await self.propose(
            {**ticket, 'title': 'Part 1', 'stage': 'production'},
            {**ticket, 'title': 'Part 2'},
        )
        first, second = proposal['actions']
        self.assertEqual(first['state'], 'refused', first)
        self.assertIn('approver', first['reason'])
        self.assertEqual(second['state'], 'applied', second)
        self.assertEqual(await self.pm_tickets(), 1)

    async def test_a_process_that_goes_away_makes_no_ticket(self) -> None:
        make = self.store.create

        async def create(
            task: tickets.NewTask, *args: typing.Any
        ) -> typing.Any:
            if task.origin_kind == store.PM_ORIGIN:
                # After Imbi read the process, before it makes the ticket.
                async with self.pool.connection() as conn:
                    await conn.execute(
                        "UPDATE tickets.initiatives SET stages = '[]'"
                        ' WHERE organization_id = %s',
                        (self.org,),
                    )
            return await make(task, *args)

        with mock.patch.object(self.store, 'create', create):
            action = await self.start(stage='review')
        self.assertEqual(action['state'], 'failed', action)
        self.assertIn('no process', action['reason'])
        self.assertEqual(await self.pm_tickets(), 0)

    async def test_a_stage_that_is_not_there(self) -> None:
        action = await self.start(stage='nowhere')
        self.assertEqual(action['state'], 'refused', action)
        self.assertIn('nowhere', action['reason'])
        await self.process([])
        action = await self.start(stage='review')
        self.assertEqual(action['state'], 'refused', action)
        self.assertEqual(await self.pm_tickets(), 0)

    async def test_an_analysis_ticket_has_no_stage(self) -> None:
        action = await self.start(
            action='create_analysis_ticket', assignee='scout', stage='review'
        )
        self.assertEqual(action['state'], 'refused', action)
        self.assertIn('no process', action['reason'])


class FactTests(PMMoveTestCase):
    async def test_a_wake_shows_the_stages_and_the_signals(self) -> None:
        short_id = await self.person_ticket()
        bug = (await self.ticket(initiative='LEADS', title='Bug'))['short_id']
        await self.store.add_dependency(self.org, short_id, bug, store.IMBI)
        for body in ('one', 'two', 'three', 'x' * 2000):
            await self.comment(short_id, body)
        for verdict in ('pass', 'fail'):
            await self.store.report_check(
                self.org,
                short_id,
                {
                    'name': 'smoke',
                    'verdict': verdict,
                    'sha': 'abcdef1',
                    'timed_out': verdict == 'fail',
                },
                store.IMBI,
            )
        found = await self.wake()
        self.assertEqual(
            [(s['stage'], s['exit'], s['gate']) for s in found['stages']],
            [
                ('implementing', 'finished', False),
                ('review', 'finished', False),
                ('testing', 'decision', True),
                ('production', 'fact', False),
            ],
        )
        self.assertEqual(
            found['stages'][2]['approver'], {'role': 'product-owner'}
        )
        self.assertEqual(found['stages'][2]['on_no'], 'implementing')
        self.assertEqual(found['stages'][3]['fact'], 'merged')
        ticket = next(t for t in found['tickets'] if t['short_id'] == short_id)
        self.assertEqual(ticket['stage'], 'implementing')
        self.assertEqual(ticket['facts'], [])
        self.assertEqual(
            [c['body'] for c in ticket['comments']],
            ['two', 'three', 'x' * 1000],
        )
        (check,) = ticket['checks']
        self.assertEqual(
            (
                check['name'],
                check['verdict'],
                check['sha'],
                check['timed_out'],
            ),
            ('smoke', 'fail', 'abcdef1', True),
        )
        (required,) = ticket['requires']
        self.assertIsNotNone(required.pop('at'))
        self.assertEqual(required, {'ticket': bug, 'title': 'Bug'})

    async def test_no_stages_when_it_only_records(self) -> None:
        response = await self.patch('LEADS', record_only=True)
        self.assertEqual(response.status_code, 200, response.text)
        await self.person_ticket()
        self.assertEqual((await self.wake())['stages'], [])

    async def test_a_check_wakes_it_soon(self) -> None:
        short_id = await self.person_ticket()
        await self.clear_wakes()
        await self.store.report_check(
            self.org,
            short_id,
            {'name': 'smoke', 'verdict': 'fail'},
            store.IMBI,
        )
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT reasons, due_at - now() FROM tickets.initiative_wakes'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            row = await cursor.fetchone()
        assert row is not None
        self.assertEqual(row[0], [f'check.reported {short_id}'])
        self.assertLess(row[1], datetime.timedelta(minutes=2))

    async def test_its_own_move_wakes_it_soon(self) -> None:
        # The checks that the new stage waits for can be there already.
        short_id = await self.person_ticket()
        await self.put(short_id, 'testing')
        await self.clear_wakes()
        action = await self.move(short_id, 'testing', 'implementing')
        self.assertEqual(action['state'], 'applied', action)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT reasons, due_at - now() FROM tickets.initiative_wakes'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            row = await cursor.fetchone()
        assert row is not None
        self.assertIn(f'custom_fields.changed {short_id}', row[0])
        self.assertLess(row[1], datetime.timedelta(minutes=2))

    async def in_wake(self, short_id: str) -> tuple[Row, Row]:
        found = await self.wake()
        return found, next(
            t for t in found['tickets'] if t['short_id'] == short_id
        )

    async def test_a_comment_from_before_the_move_is_older(self) -> None:
        short_id = await self.person_ticket()
        await self.put(short_id, 'testing')
        await self.comment(short_id, 'The save button does nothing.')
        action = await self.move(short_id, 'testing', 'implementing')
        self.assertEqual(action['state'], 'applied', action)
        await self.comment(short_id, 'Also the cancel button.')
        # The ticket goes on, and the new comment still counts.
        response = await self.client.post(
            self.url(f'{short_id}/stage'), json={'stage': 'testing'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        _, ticket = await self.in_wake(short_id)
        self.assertEqual(ticket['stage'], 'testing')
        old, new = (c['at'] for c in ticket['comments'])
        self.assertLess(old, ticket['sent_back_at'])
        self.assertLess(ticket['sent_back_at'], new)

    async def test_a_comment_while_the_proposal_waits_is_newer(self) -> None:
        await self.turn(propose_only=True)
        short_id = await self.person_ticket()
        await self.put(short_id, 'testing')
        await self.move(short_id, 'testing', 'implementing')
        await self.comment(short_id, 'Also the cancel button.')
        (proposal,) = await self.proposals()
        # Newer proposals than a wake shows.
        limit = mock.patch.object(pm_claims, 'MAX_PROPOSALS', 0)
        limit.start()
        self.addCleanup(limit.stop)
        response = await self.decide(proposal, 'accept')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(await self.stage(short_id), 'implementing')
        _, ticket = await self.in_wake(short_id)
        self.assertLess(ticket['sent_back_at'], ticket['comments'][-1]['at'])

    async def test_a_failed_move_is_in_the_next_wake(self) -> None:
        short_id = await self.person_ticket()
        await self.put(short_id, 'testing')
        await self.comment(short_id, 'The save button does nothing.')
        with mock.patch.object(
            store, '_session_open', mock.AsyncMock(return_value=True)
        ):
            action = await self.move(short_id, 'testing', 'implementing')
        self.assertEqual(action['state'], 'failed', action)
        await self.comment(short_id, 'Hello?')
        found, ticket = await self.in_wake(short_id)
        (past,) = found['proposals'][0]['actions']
        self.assertEqual(
            (past['action'], past['ticket'], past['state'], past['stage']),
            ('move_ticket', short_id, 'failed', 'implementing'),
        )
        self.assertTrue(past['why'])
        # Nothing acted on the comment.
        self.assertIsNone(ticket['sent_back_at'])


class AskTests(PMMoveTestCase):
    async def ask(self, short_id: str) -> Row:
        proposal = await self.propose(
            {
                'action': 'ask_person',
                'ticket': short_id,
                'question': 'Chris, which button is broken?',
                'reason': 'The comment does not say.',
            }
        )
        return proposal['actions'][0]

    async def test_the_holder_gets_the_question(self) -> None:
        short_id = await self.person_ticket()
        # The gate gives the ticket to its approver.
        await self.move(short_id, 'implementing', 'testing')
        self.assertEqual(await self.column(short_id, 'assignee'), self.member)
        status = await self.column(short_id, 'status')
        action = await self.ask(short_id)
        self.assertEqual(action['state'], 'applied', action)
        events = await self.get(f'{short_id}/events')
        turn = next(e for e in events if e['type'] == 'turn')
        self.assertIn('which button', turn['payload']['body'])
        told = [e for e in events if e['type'] == 'handed_off'][-1]
        self.assertIn('which button', told['payload']['note'])
        self.assertEqual(await self.stage(short_id), 'testing')
        self.assertEqual(await self.column(short_id, 'status'), status)
        self.assertEqual(await self.column(short_id, 'assignee'), self.member)
        # One question at a time.
        action = await self.ask(short_id)
        self.assertEqual(action['state'], 'failed', action)
        self.assertIn('no answer', action['reason'])
        await self.comment(short_id, 'Save.')
        action = await self.ask(short_id)
        self.assertEqual(action['state'], 'applied', action)

    async def test_a_question_keeps_an_open_request(self) -> None:
        short_id = await self.person_ticket()
        await self.move(short_id, 'implementing', 'testing')
        _, request, _ = await self.store.open_request(
            self.org,
            short_id,
            store.NewRequest(
                kind='feedback',
                title='Which index?',
                why=None,
                options=None,
                artifacts=None,
                artifact_digests=None,
                expires_at=None,
                session_id=None,
            ),
            store.IMBI,
        )
        action = await self.ask(short_id)
        self.assertEqual(action['state'], 'applied', action)
        self.assertEqual(await self.column(short_id, 'status'), 'blocked')
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT status FROM tickets.requests WHERE id = %s',
                (request['id'],),
            )
            self.assertEqual(await cursor.fetchone(), ('open',))

    async def test_an_agent_that_took_the_ticket_gets_no_question(
        self,
    ) -> None:
        await self.process([])
        short_id = (await self.ticket(initiative='LEADS'))['short_id']
        with self.assertRaises(tickets.WrongAssigneeKind):
            await self.store.ask_holder(
                self.org, short_id, 'Which?', store.IMBI, comment_key='k'
            )
        events = await self.get(f'{short_id}/events')
        self.assertNotIn('turn', [e['type'] for e in events])

    async def test_a_retry_does_not_ask_again(self) -> None:
        short_id = await self.person_ticket()
        for key, asked in (('a', True), ('a', True), ('b', False)):
            self.assertIs(
                await self.store.ask_holder(
                    self.org, short_id, 'Which?', store.IMBI, comment_key=key
                ),
                asked,
            )
        events = await self.get(f'{short_id}/events')
        self.assertEqual([e['type'] for e in events].count('turn'), 1)

    async def test_one_proposal_has_no_repeats(self) -> None:
        await self.turn(propose_only=True)
        short_id = await self.person_ticket()
        move = {
            'action': 'move_ticket',
            'from_stage': 'implementing',
            'stage': 'review',
            'reason': 'Done.',
        }
        proposal = await self.propose(
            {**move, 'ticket': f' {short_id.lower()} '},
            {**move, 'ticket': short_id},
        )
        self.assertEqual(
            [a['state'] for a in proposal['actions']], ['pending', 'refused']
        )
        # The stored id has the spaces of the model.
        action = await self.move(short_id, 'implementing', 'review')
        self.assertEqual(action['state'], 'refused', action)
        self.assertIn('already waits', action['reason'])

    async def test_not_while_an_agent_holds_it(self) -> None:
        await self.process([])
        short_id = (await self.ticket(initiative='LEADS'))['short_id']
        action = await self.ask(short_id)
        self.assertEqual(action['state'], 'refused', action)
        self.assertIn('An agent holds', action['reason'])

    async def test_a_waiting_action_is_not_proposed_again(self) -> None:
        await self.turn(propose_only=True)
        short_id = await self.person_ticket()
        for ask in (
            lambda: self.ask(short_id),
            lambda: self.move(short_id, 'implementing', 'review'),
        ):
            self.assertEqual((await ask())['state'], 'pending')
            again = await ask()
            self.assertEqual(again['state'], 'refused', again)
            self.assertIn('already waits', again['reason'])


class RuleTests(unittest.TestCase):
    def table(self, **holder: typing.Any) -> list[Row]:
        return [
            {'stage': 'build', 'exit': 'finished', 'holder': {}},
            {
                'stage': 'merge',
                'exit': 'fact',
                'fact': 'merged',
                'holder': holder,
            },
            {'stage': 'verify', 'exit': 'finished', 'holder': {}},
        ]

    def test_a_fact_that_is_not_true_stops_it(self) -> None:
        with self.assertRaisesRegex(stages.StageRefused, 'waits for merged'):
            stages.check_pm_move(self.table(), 0, 2, ())

    def test_back_to_a_true_fact_needs_a_holder(self) -> None:
        with self.assertRaisesRegex(stages.StageRefused, 'already true'):
            stages.check_pm_move(self.table(), 2, 1, ('merged',))
        table = self.table(agent=str(uuid.uuid4()))
        stages.check_pm_move(table, 2, 1, ('merged',))
        stages.check_pm_move(self.table(), 2, 0, ('merged',))

    def test_the_checks_of_the_harness_do_not_wake_it(self) -> None:
        for channel, expected in (('harness', False), ('api', True)):
            actor = store.Actor('system', 'x', channel)  # type: ignore[arg-type]
            self.assertIs(
                wakes.wakes('check.reported', {}, actor), expected, channel
            )

    def test_only_a_change_of_the_stage_wakes_it(self) -> None:
        pm = store.Actor('system', 'sa-pm', 'api', wakes_pm=False)
        for before, after, expected in (
            ({'stage': 'a'}, {'stage': 'b'}, True),
            ({}, {'stage': 'a'}, True),
            ({'stage': 'a', 'x': 1}, {'stage': 'a', 'x': 2}, False),
        ):
            for actor in (pm, store.IMBI):
                self.assertIs(
                    wakes.wakes(
                        'custom_fields.changed',
                        {'from': before, 'to': after},
                        actor,
                    ),
                    expected,
                    (before, after),
                )

    def test_a_pending_check_does_not_wake_it(self) -> None:
        for verdict, expected in (('pending', False), ('pass', True)):
            self.assertIs(
                wakes.wakes(
                    'check.reported', {'verdict': verdict}, store.IMBI
                ),
                expected,
                verdict,
            )

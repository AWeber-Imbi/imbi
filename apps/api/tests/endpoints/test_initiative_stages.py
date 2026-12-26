"""Tests for the process of an initiative (ADR 0039), against the live
Postgres that ``root:services`` boots. Each path that can change the
stage, the assignee, or the status of a ticket must keep the gate."""

import typing
import unittest
import uuid
from unittest import mock

import httpx
from psycopg.types import json as pg_json

from apps.api.tests.endpoints import test_initiatives, test_order_of_work
from imbi.api import models, stage_agents, teams, tickets
from imbi.api.tickets import stages, store


def finished(stage: str, **holder: typing.Any) -> dict[str, typing.Any]:
    return {'stage': stage, 'exit': 'finished', 'holder': holder}


def decision(
    stage: str, on_no: str | None = None, **approver: typing.Any
) -> dict[str, typing.Any]:
    return {
        'stage': stage,
        'exit': 'decision',
        'approver': approver,
        'on_no': on_no,
    }


ACTOR = tickets.Actor('system', 'test', 'api')


class ProcessTestCase(test_order_of_work.OrderTestCase):
    """The stream ``LEADS``: triage and build by agents, decide and review
    by the product owner, who is ``member``."""

    patch = test_initiatives.InitiativeTestCase.patch

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        stage_agents.register(self.graph)
        self.addCleanup(tickets.register_agent_resolver, None)
        self.permissions |= {'initiative:override'}
        self.reviewer_id = await self.make_agent(
            'reviewer', name='Reviewer', settings=self.agent_settings
        )
        self.table = [
            finished('triage', agent='triage')
            | {'instructions': 'Reproduce it.'},
            decision('decide', role='product-owner'),
            finished('build', agent='triage'),
            decision('review', 'build', role='product-owner'),
        ]
        await self.made(
            key='LEADS',
            name='Leads',
            roles={'product-owner': self.member},
            stages=self.table,
        )

    # -- Helpers -------------------------------------------------------

    async def decide(
        self, short_id: str, stage: str, answer: str = 'yes', **body: object
    ) -> httpx.Response:
        person = models.User(
            id=self.member, email=self.member, display_name='P'
        )
        with (
            mock.patch.object(self, 'user', person),
            mock.patch.object(self, 'permissions', {'ticket:read'}),
        ):
            self.act_as_user()
            return await self.client.post(
                self.url(f'{short_id}/decision'),
                json={'stage': stage, 'decision': answer} | body,
            )

    async def work(
        self,
        short_id: str,
        outcome: str = 'done_acted',
        *,
        agent: str | None = None,
        **body: object,
    ) -> httpx.Response:
        """Open a session as the agent and end it with an outcome."""
        await self.act_as_agent(agent or self.agent_id)
        try:
            self.keys = getattr(self, 'keys', 0) + 1
            await self.open_session(f's-{self.keys}', short_id)
            return await self.post(
                'outcome', {'outcome': outcome} | body, short_id
            )
        finally:
            self.act_as_user()

    async def act_as_agent(self, agent_id: str) -> None:
        (account,) = await self.service_accounts(agent_id)
        self.act_as(
            models.ServiceAccount(
                id=account['id'], slug=account['slug'], display_name='Agent'
            )
        )

    async def at(
        self, short_id: str, stage: str | None, status: str, holder: str | None
    ) -> tickets.store.Row:
        row = await self.task_row(short_id)
        self.assertEqual(
            (
                stages.current(row),
                row['status'],
                row['agent_id'] or row['assignee'],
            ),
            (stage, status, holder),
        )
        return row

    async def person_stages(self, **approver: typing.Any) -> None:
        """Give ``LEADS`` two stages of work by people around a gate."""
        self.act_as_user()
        response = await self.patch(
            'LEADS',
            stages=[
                finished('one', roles=['engineer']),
                decision('gate', **approver),
                finished('two', roles=['engineer']),
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)

    def refused(self, response: httpx.Response, error: str) -> None:
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], error)


class ProcessTests(ProcessTestCase):
    async def test_the_lead_process_from_triage_to_done(self) -> None:
        lead = await self.person_ticket('LEADS')
        await self.at(lead, 'triage', 'queued', self.agent_id)
        self.assertEqual((await self.work(lead)).status_code, 200)
        await self.at(lead, 'decide', 'needs_review', self.member)
        response = await self.decide(lead, 'decide', note='Build it')
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(lead, 'build', 'queued', self.agent_id)
        await self.work(lead)
        await self.at(lead, 'review', 'needs_review', self.member)
        # A no goes back to the stage that the process names.
        await self.decide(lead, 'review', 'no', note='Add a test')
        await self.at(lead, 'build', 'queued', self.agent_id)
        await self.work(lead)
        await self.decide(lead, 'review')
        row = await self.at(lead, 'review', 'closed', self.member)
        self.assertEqual(row['outcome'], 'done_acted')
        decided = [
            (e['payload']['stage'], e['payload']['decision'], e['actor_id'])
            for e in await self.events(lead)
            if e['type'] == 'stage.decided'
        ]
        self.assertEqual(
            decided,
            [
                ('decide', 'yes', self.member),
                ('review', 'no', self.member),
                ('review', 'yes', self.member),
            ],
        )

    async def test_a_no_with_no_stage_closes_the_ticket(self) -> None:
        lead = await self.ticket('LEADS')
        await self.work(lead)
        await self.decide(lead, 'decide', 'no', note='Not now')
        row = await self.at(lead, 'decide', 'closed', self.member)
        self.assertEqual(row['outcome'], 'cancelled_by_human')

    async def test_no_approver_needs_no_person(self) -> None:
        await self.patch(
            'LEADS',
            stages=[
                finished('triage', agent='triage'),
                decision('decide'),
                finished('build', agent='triage'),
                decision('review'),
            ],
        )
        lead = await self.ticket('LEADS')
        await self.work(lead)
        await self.at(lead, 'build', 'queued', self.agent_id)
        await self.work(lead)
        row = await self.at(lead, 'review', 'closed', self.agent_id)
        self.assertEqual(row['outcome'], 'done_acted')
        self.assertNotIn(
            'needs_review',
            [e['payload'].get('to') for e in await self.events(lead)],
        )

    async def test_an_agent_that_fails_gives_the_ticket_to_the_owner(
        self,
    ) -> None:
        lead = await self.ticket('LEADS')
        await self.work(lead, 'failed_external', reason='no_access')
        await self.at(lead, 'triage', 'needs_review', self.email)

    async def test_the_holders_of_a_stage(self) -> None:
        for holder, kind, expected in (
            ({'team': self.team_id}, 'open', None),
            ({'roles': ['qa', 'product-owner']}, 'open', self.member),
            ({'roles': ['qa']}, 'open', self.email),
        ):
            with self.subTest(holder=holder):
                response = await self.patch(
                    'LEADS', stages=[finished('only', **holder)]
                )
                self.assertEqual(response.status_code, 200, response.text)
                lead = await self.ticket('LEADS')
                row = await self.at(lead, 'only', kind, expected)
                if 'team' in holder:
                    self.assertEqual(row['team_id'], self.team_id)

    async def test_the_team_that_owns_the_project_holds_a_stage(self) -> None:
        response = await self.patch(
            'LEADS', stages=[finished('only', owner_team=True)]
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.create_task(
            self.org, initiative='LEADS', project_ids=[self.project_id]
        )
        self.assertEqual(response.status_code, 201, response.text)
        row = await self.at(response.json()['short_id'], 'only', 'open', None)
        owner = await teams.only_owner(
            self.graph, row['organization_id'], [self.project_id]
        )
        self.assertIsNotNone(owner)
        self.assertEqual(row['team_id'], owner)

    async def test_internal_work_follows_no_process(self) -> None:
        lead = await self.ticket('LEADS')
        child = await self.delegate(await self.task_row(lead))
        self.assertEqual(child['status'], 'queued')
        self.assertIsNone(stages.current(child))


class GateTests(ProcessTestCase):
    """No path skips the gate."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.lead = await self.ticket('LEADS')
        await self.work(self.lead)
        await self.at(self.lead, 'decide', 'needs_review', self.member)

    async def kept(self) -> None:
        await self.at(self.lead, 'decide', 'needs_review', self.member)

    async def test_patch(self) -> None:
        response = await self.client.patch(
            self.url(self.lead), json={'custom_fields': {'stage': 'build'}}
        )
        self.refused(response, 'gate_open')
        response = await self.client.patch(
            self.url(self.lead), json={'custom_fields': {'stage': 'nope'}}
        )
        self.assertEqual(response.status_code, 422, response.text)
        await self.kept()

    async def test_status(self) -> None:
        response = await self.client.post(
            self.url(f'{self.lead}/status'), json={'status': 'in_progress'}
        )
        self.refused(response, 'gate_open')
        await self.kept()

    async def test_a_yes_waits_for_a_prerequisite(self) -> None:
        self.act_as_user()
        await self.patch('LEADS', stages=self.table[1:2])
        first = await self.person_ticket()
        lead = await self.person_ticket()
        await self.store.add_dependency(
            self.org, lead, first, ACTOR, gates=True
        )
        await self.client.put(
            self.url(f'{lead}/initiative'), json={'initiative': 'LEADS'}
        )
        await self.at(lead, 'decide', 'held', self.member)
        self.refused(await self.decide(lead, 'decide'), 'task_held')
        await self.store.set_person_status(
            self.org, first, 'closed', ACTOR, outcome='done_acted'
        )
        await self.at(lead, 'decide', 'needs_review', self.member)
        response = await self.decide(lead, 'decide')
        self.assertEqual(response.status_code, 200, response.text)

    async def test_a_gate_with_no_approver_waits_for_a_prerequisite(
        self,
    ) -> None:
        self.act_as_user()
        await self.patch('LEADS', stages=self.table[1:2])
        found = [await self.person_ticket() for _ in range(3)]
        # The release of ``lead`` comes first and also releases ``last``.
        first, lead, last = [
            row['short_id']
            for row in sorted(
                [await self.task_row(t) for t in found], key=lambda r: r['id']
            )
        ]
        for ticket, needs in ((lead, first), (last, first), (last, lead)):
            await self.store.add_dependency(
                self.org, ticket, needs, ACTOR, gates=True
            )
        await self.client.put(
            self.url(f'{lead}/initiative'), json={'initiative': 'LEADS'}
        )
        await self.patch('LEADS', stages=[decision('decide')])
        await self.at(lead, 'decide', 'held', self.member)
        self.assertEqual((await self.task_row(last))['status'], 'held')
        hook = mock.AsyncMock(__qualname__='hook')
        tickets.store.register_change_hook(hook)
        self.addCleanup(tickets.store.unregister_change_hook, hook)
        await self.store.set_person_status(
            self.org, first, 'closed', ACTOR, outcome='done_acted'
        )
        # Each ticket that the close changed is published one time.
        self.assertEqual(
            sorted(call.args[0]['short_id'] for call in hook.await_args_list),
            sorted([first, lead, last]),
        )
        row = await self.at(lead, 'decide', 'closed', self.member)
        self.assertEqual(row['outcome'], 'done_acted')
        self.assertEqual((await self.task_row(last))['status'], 'open')

    async def test_hand_off(self) -> None:
        for to in (
            {'assignee_kind': 'agent', 'agent_slug': 'triage'},
            {'assignee_kind': 'person', 'assignee': self.email},
        ):
            response = await self.post('hand-off', to, self.lead)
            self.refused(response, 'gate_open')
        await self.kept()

    async def test_close(self) -> None:
        response = await self.client.post(
            self.url(f'{self.lead}/status'),
            json={'status': 'closed', 'outcome': 'done_acted'},
        )
        self.refused(response, 'gate_open')
        await self.kept()
        # Each person who can close the ticket can still drop it.
        response = await self.client.post(
            self.url(f'{self.lead}/status'),
            json={'status': 'closed', 'outcome': 'superseded'},
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_reopen(self) -> None:
        await self.decide(self.lead, 'decide', 'no')
        response = await self.post(
            'reopen',
            {
                'reason': 'Look again',
                'assignee_kind': 'agent',
                'agent_slug': 'triage',
            },
            self.lead,
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.kept()

    async def test_reopen_at_a_gate_with_no_approver(self) -> None:
        await self.decide(self.lead, 'decide', 'no')
        self.act_as_user()
        self.table[1] = decision('decide')
        await self.patch('LEADS', stages=self.table)
        response = await self.post(
            'reopen',
            {
                'reason': 'Look again',
                'assignee_kind': 'person',
                'assignee': self.email,
            },
            self.lead,
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(self.lead, 'build', 'queued', self.agent_id)

    async def test_move(self) -> None:
        response = await self.post('stage', {'stage': 'build'}, self.lead)
        self.refused(response, 'gate_open')
        await self.kept()
        # Back is always possible, and then the gate is there again.
        response = await self.post(
            'stage', {'stage': 'triage', 'note': 'Again'}, self.lead
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(self.lead, 'triage', 'queued', self.agent_id)

    async def test_create_in_a_later_stage(self) -> None:
        response = await self.create_task(
            initiative='LEADS', custom_fields={'stage': 'build'}
        )
        self.refused(response, 'gate_open')

    async def test_leave_the_process(self) -> None:
        self.permissions -= {'initiative:process'}
        for initiative in ('HIGH', None):
            response = await self.client.put(
                self.url(f'{self.lead}/initiative'),
                json={'initiative': initiative},
            )
            self.refused(response, 'gate_open')
        parent = await self.person_ticket('HIGH')
        response = await self.client.put(
            self.url(f'{self.lead}/parent'), json={'parent': parent}
        )
        self.refused(response, 'gate_open')
        await self.kept()
        self.permissions |= {'initiative:process'}
        response = await self.client.put(
            self.url(f'{self.lead}/initiative'), json={'initiative': 'HIGH'}
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_a_closed_ticket_joins_and_reopens(self) -> None:
        self.permissions -= {'initiative:process'}
        other = await self.person_ticket('HIGH')
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET custom_fields = %s'
                ' WHERE organization_id = %s AND short_id = %s',
                (pg_json.Jsonb({'stage': 'build'}), self.org, other),
            )
        await self.client.post(
            self.url(f'{other}/status'),
            json={'status': 'closed', 'outcome': 'superseded'},
        )
        response = await self.client.put(
            self.url(f'{other}/initiative'), json={'initiative': 'LEADS'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.post('reopen', {'reason': 'Again'}, other)
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(other, 'triage', 'queued', self.agent_id)

    async def test_only_the_role_of_the_initiative_decides(self) -> None:
        # The ticket says that its owner has the role. It does not count.
        await self.client.patch(
            self.url(self.lead), json={'roles': {'product-owner': self.email}}
        )
        response = await self.post(
            'decision', {'stage': 'decide', 'decision': 'yes'}, self.lead
        )
        self.assertEqual(response.status_code, 403, response.text)
        await self.act_as_service_account(member=True)
        for path, body in (
            ('decision', {'stage': 'decide', 'decision': 'yes'}),
            ('override', {'stage': 'decide', 'reason': 'x'}),
            ('stage', {'stage': 'triage'}),
        ):
            response = await self.post(path, body, self.lead)
            self.assertEqual(response.status_code, 403, response.text)
        await self.kept()

    async def test_override(self) -> None:
        response = await self.post(
            'override',
            {'stage': 'decide', 'reason': 'They are out'},
            self.lead,
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(self.lead, 'build', 'queued', self.agent_id)
        (event,) = [
            e
            for e in await self.events(self.lead)
            if e['type'] == 'stage.decided'
        ]
        self.assertEqual(
            (event['payload']['override'], event['payload']['note']),
            (True, 'They are out'),
        )
        self.permissions -= {'initiative:override'}
        response = await self.post(
            'override', {'stage': 'decide', 'reason': 'x'}, self.lead
        )
        self.assertEqual(response.status_code, 403, response.text)

    async def test_a_decision_for_another_stage(self) -> None:
        self.refused(await self.decide(self.lead, 'review'), 'stage_changed')

    async def test_only_the_approver_has_it_in_to_do(self) -> None:
        self.assertEqual(await self.todo(), [])
        person = models.User(
            id=self.member, email=self.member, display_name='P'
        )
        with mock.patch.object(self, 'user', person):
            (item,) = await self.todo()
        self.assertEqual(
            (item['stage'], item['initiative'], item['process_stage']),
            ('review', 'LEADS', 'decide'),
        )

    async def todo(self) -> list[dict[str, typing.Any]]:
        self.act_as_user()
        response = await self.client.get(self.url('todo'))
        self.assertEqual(response.status_code, 200, response.text)
        return [
            t for t in response.json()['tickets'] if t['short_id'] == self.lead
        ]

    async def test_nobody_has_the_role(self) -> None:
        response = await self.patch('LEADS', roles={})
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(self.lead, 'decide', 'needs_review', None)
        self.assertEqual(await self.todo(), [])
        await self.patch('LEADS', roles={'product-owner': self.member})
        await self.kept()

    async def test_the_approver_role_needs_the_process_permission(
        self,
    ) -> None:
        self.permissions -= {'initiative:process'}
        response = await self.patch(
            'LEADS', roles={'product-owner': self.email}
        )
        self.assertEqual(response.status_code, 403, response.text)


class AgentGateTests(ProcessTestCase):
    """An agent approves the work of a person."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.person_stages(agent='reviewer', role='product-owner')
        self.lead = await self.ticket('LEADS')
        await self.at(self.lead, 'one', 'open', self.email)
        await self.finish_person()

    async def finish_person(self) -> None:
        response = await self.client.post(
            self.url(f'{self.lead}/status'),
            json={'status': 'closed', 'outcome': 'done_acted'},
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def answer(self, value: str) -> None:
        row = await self.at(self.lead, 'gate', 'queued', self.reviewer_id)
        self.assertEqual(row['output_schema'], stages.DECISION_SCHEMA)
        response = await self.work(
            self.lead,
            agent=self.reviewer_id,
            structured_output={'decision': value, 'reason': 'Because'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        row = await self.task_row(self.lead)
        self.assertIsNone(row['output_schema'])
        self.assertIsNone(row['structured_output'])

    async def test_yes(self) -> None:
        await self.answer('yes')
        await self.at(self.lead, 'two', 'open', self.email)

    async def test_a_reopen_with_no_gate_is_work(self) -> None:
        await self.patch('LEADS', stages=[decision('gate', agent='reviewer')])
        lead = await self.ticket('LEADS')
        await self.store.set_control(self.org, lead, 'cancel', ACTOR)
        await self.patch('LEADS', stages=[decision('gate')])
        response = await self.post(
            'reopen',
            {
                'reason': 'Again',
                'assignee_kind': 'agent',
                'agent_slug': 'triage',
            },
            lead,
        )
        self.assertEqual(response.status_code, 200, response.text)
        row = await self.at(lead, 'gate', 'queued', self.agent_id)
        self.assertFalse(row['deciding'])
        self.assertIsNone(row['output_schema'])

    async def test_no(self) -> None:
        await self.answer('no')
        row = await self.task_row(self.lead)
        self.assertEqual(
            (row['status'], row['outcome']), ('closed', 'no_reason_to_run')
        )

    async def test_a_person_ends_a_loop_of_noes(self) -> None:
        await self.person_stages(
            on_no='one', agent='reviewer', role='product-owner'
        )
        for _ in range(store.MAX_AGENT_NOS):
            await self.answer('no')
            await self.at(self.lead, 'one', 'open', self.email)
            await self.finish_person()
        await self.answer('no')
        await self.at(self.lead, 'gate', 'needs_review', self.member)

    async def test_needs_person(self) -> None:
        await self.answer('needs_person')
        await self.at(self.lead, 'gate', 'needs_review', self.member)

    async def test_a_failure_goes_to_the_role(self) -> None:
        await self.work(
            self.lead, 'failed_external', agent=self.reviewer_id, reason='x'
        )
        await self.at(self.lead, 'gate', 'needs_review', self.member)

    async def test_the_owner_decides_for_an_agent_with_no_role(self) -> None:
        await self.person_stages(agent='reviewer')
        # Not before the agent passes the decision on.
        body = {'stage': 'gate', 'decision': 'yes'}
        response = await self.post('decision', body, self.lead)
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.post(
            'hand-off',
            {'assignee_kind': 'person', 'assignee': self.email},
            self.lead,
        )
        self.refused(response, 'gate_open')
        await self.answer('needs_person')
        await self.at(self.lead, 'gate', 'needs_review', self.email)
        response = await self.post(
            'decision', {'stage': 'gate', 'decision': 'yes'}, self.lead
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(self.lead, 'two', 'open', self.email)

    async def test_a_new_owner_gets_the_decision(self) -> None:
        await self.person_stages(agent='reviewer')
        await self.answer('needs_person')
        await self.store.set_owner(self.org, self.lead, self.member, ACTOR)
        await self.at(self.lead, 'gate', 'needs_review', self.member)

    async def test_a_new_owner_does_not_take_it_from_the_agent(self) -> None:
        await self.store.set_owner(self.org, self.lead, self.member, ACTOR)
        await self.at(self.lead, 'gate', 'queued', self.reviewer_id)

    async def test_an_agent_with_no_role_hands_off_to_the_owner(
        self,
    ) -> None:
        await self.person_stages(agent='reviewer')
        await self.act_as_agent(self.reviewer_id)
        session = await self.open_session('s', self.lead)
        response = await self.post(
            f'sessions/{session["session"]["id"]}/hand-off',
            {'note': 'Help'},
            self.lead,
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(self.lead, 'gate', 'needs_review', self.email)

    async def test_an_outcome_needs_a_session(self) -> None:
        await self.act_as_agent(self.reviewer_id)
        response = await self.post(
            'outcome',
            {
                'outcome': 'done_acted',
                'structured_output': {'decision': 'yes', 'reason': 'x'},
            },
            self.lead,
        )
        self.refused(response, 'session_closed')
        await self.at(self.lead, 'gate', 'queued', self.reviewer_id)

    async def test_the_agent_hands_off_to_the_wrong_person(self) -> None:
        await self.act_as_agent(self.reviewer_id)
        session = await self.open_session('s', self.lead)
        response = await self.post(
            f'sessions/{session["session"]["id"]}/hand-off',
            {'note': 'Help'},
            self.lead,
        )
        self.refused(response, 'gate_open')

    async def test_each_stage_has_the_budget_of_its_agent(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET cost_total = 5'
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, self.lead),
            )
        await self.post('stage', {'stage': 'one'}, self.lead)
        await self.finish_person()
        row = await self.at(self.lead, 'gate', 'queued', self.reviewer_id)
        self.assertEqual(row['budget'], 6)

    async def test_an_agent_cannot_approve_its_own_work(self) -> None:
        await self.answer('needs_person')
        await self.post('stage', {'stage': 'one'}, self.lead)
        response = await self.post(
            'hand-off',
            {'assignee_kind': 'agent', 'agent_slug': 'reviewer'},
            self.lead,
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.work(self.lead, agent=self.reviewer_id)
        await self.at(self.lead, 'gate', 'needs_review', self.member)
        response = await self.post(
            'hand-off',
            {'assignee_kind': 'agent', 'agent_slug': 'reviewer'},
            self.lead,
        )
        self.refused(response, 'gate_open')


class ChangeTests(ProcessTestCase):
    async def test_work_does_not_finish_a_stage_that_changed(self) -> None:
        """The process changed while the agent worked: the new stage still
        gets its work."""
        lead = await self.ticket('LEADS')
        await self.act_as_agent(self.agent_id)
        await self.open_session('s', lead)
        self.act_as_user()
        response = await self.patch(
            'LEADS', stages=[finished('only', agent='reviewer')]
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.act_as_agent(self.agent_id)
        response = await self.post('outcome', {'outcome': 'done_acted'}, lead)
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(lead, 'only', 'queued', self.reviewer_id)

    async def changed_while_working(
        self, *table: dict[str, typing.Any]
    ) -> tuple[str, uuid.UUID]:
        """A ticket and its open session, after the process changed."""
        lead = await self.ticket('LEADS')
        await self.act_as_agent(self.agent_id)
        session = await self.open_session('s', lead)
        self.act_as_user()
        response = await self.patch('LEADS', stages=[*table])
        self.assertEqual(response.status_code, 200, response.text)
        return lead, uuid.UUID(session['session']['id'])

    async def test_a_session_with_no_outcome_goes_to_the_new_holder(
        self,
    ) -> None:
        lead, session = await self.changed_while_working(
            finished('only', agent='reviewer')
        )
        await self.store.close_session(
            self.org, lead, session, 'shutdown', ACTOR
        )
        await self.at(lead, 'only', 'queued', self.reviewer_id)

    async def test_a_lost_runner_goes_to_the_new_holder(self) -> None:
        lead, _ = await self.changed_while_working(
            finished('only', agent='reviewer')
        )
        row = await self.task_row(lead)
        async with self.graph.pool.connection() as conn:
            await tickets.store.requeue_chain(
                conn, row['chain_id'] or row['id'], 2, ACTOR
            )
        await self.at(lead, 'only', 'queued', self.reviewer_id)

    async def test_a_pause_stays_with_the_new_holder(self) -> None:
        lead, session = await self.changed_while_working(
            finished('only', agent='reviewer')
        )
        await self.store.set_control(self.org, lead, 'pause', ACTOR)
        await self.store.close_session(
            self.org, lead, session, 'paused', ACTOR
        )
        row = await self.at(lead, 'only', 'paused', self.reviewer_id)
        self.assertEqual(row['control'], 'pause')

    async def test_a_cancel_stays_when_the_last_stage_passes(self) -> None:
        lead = await self.ticket('LEADS')
        await self.act_as_agent(self.agent_id)
        session = await self.open_session('s', lead)
        await self.store.set_control(self.org, lead, 'cancel', ACTOR)
        self.act_as_user()
        await self.patch('LEADS', stages=[decision('triage')])
        self.assertEqual((await self.task_row(lead))['status'], 'running')
        await self.store.close_session(
            self.org,
            lead,
            uuid.UUID(session['session']['id']),
            'cancelled',
            ACTOR,
        )
        row = await self.task_row(lead)
        self.assertEqual(
            (row['status'], row['outcome']), ('closed', 'cancelled_by_human')
        )

    async def test_an_approval_does_not_finish_work_of_the_same_name(
        self,
    ) -> None:
        self.act_as_user()
        await self.patch('LEADS', stages=[decision('review', agent='triage')])
        lead, _ = await self.changed_while_working(
            finished('review', agent='reviewer')
        )
        await self.act_as_agent(self.agent_id)
        response = await self.post(
            'outcome',
            {
                'outcome': 'done_acted',
                'structured_output': {'decision': 'yes', 'reason': 'Fine'},
            },
            lead,
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(lead, 'review', 'queued', self.reviewer_id)

    async def test_a_move_that_releases_another_moves_it_one_time(
        self,
    ) -> None:
        self.act_as_user()
        await self.patch(
            'LEADS',
            stages=[
                decision('one'),
                finished('build', roles=['qa']),
                decision('last'),
            ],
        )
        await self.patch(
            'HIGH',
            stages=[
                finished('one', roles=['qa']),
                finished('last', roles=['qa']),
            ],
        )
        found = [await self.person_ticket('HIGH') for _ in range(2)]
        # The move goes in the order of the ids.
        first, second = [
            row['short_id']
            for row in sorted(
                [await self.task_row(t) for t in found], key=lambda r: r['id']
            )
        ]
        self.act_as_user()
        response = await self.post('stage', {'stage': 'last'}, first)
        self.assertEqual(response.status_code, 200, response.text)
        await self.store.add_dependency(
            self.org, second, first, ACTOR, gates=True
        )
        await self.client.post(
            self.url('initiative'),
            params={'initiative': 'HIGH'},
            json={'initiative': 'LEADS'},
        )
        self.assertEqual((await self.task_row(first))['status'], 'closed')
        await self.at(second, 'build', 'open', self.email)
        changes = [
            e['payload']['to']
            for e in await self.events(second)
            if e['type'] == 'custom_fields.changed'
        ]
        self.assertEqual(changes, [{'stage': 'one'}, {'stage': 'build'}])

    async def test_a_repeat_does_not_finish_the_next_stage(self) -> None:
        self.act_as_user()
        await self.patch(
            'LEADS',
            stages=[
                finished('one', agent='triage'),
                finished('two', agent='triage'),
            ],
        )
        lead = await self.ticket('LEADS')
        await self.act_as_agent(self.agent_id)
        session = await self.open_session('one', lead)
        body = {
            'outcome': 'done_acted',
            'session_id': session['session']['id'],
        }
        await self.post('outcome', body, lead)
        await self.open_session('two', lead)
        self.refused(await self.post('outcome', body, lead), 'session_closed')
        await self.at(lead, 'two', 'running', self.agent_id)

    async def test_a_ticket_keeps_its_own_schema(self) -> None:
        schema = {'type': 'object'}
        self.act_as_user()
        await self.patch(
            'LEADS',
            stages=[
                decision('gate', agent='reviewer'),
                finished('two', roles=['engineer']),
            ],
        )
        lead = await self.person_ticket()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET output_schema = %s'
                ' WHERE organization_id = %s AND short_id = %s',
                (pg_json.Jsonb(schema), self.org, lead),
            )
        url = self.url(f'{lead}/initiative')
        for leave in (False, True):
            await self.client.put(url, json={'initiative': 'LEADS'})
            row = await self.at(lead, 'gate', 'queued', self.reviewer_id)
            self.assertEqual(row['output_schema'], stages.DECISION_SCHEMA)
            if leave:
                await self.work(
                    lead,
                    agent=self.reviewer_id,
                    structured_output={'decision': 'yes', 'reason': 'x'},
                )
                self.act_as_user()
            else:
                await self.client.put(url, json={'initiative': None})
            row = await self.task_row(lead)
            self.assertEqual(row['output_schema'], schema)

    async def test_a_ticket_leaves_a_gate_for_work(self) -> None:
        self.act_as_user()
        await self.patch('LEADS', stages=[decision('x', agent='reviewer')])
        await self.patch('HIGH', stages=[finished('x', roles=['qa'])])
        lead = await self.ticket('LEADS')
        row = await self.at(lead, 'x', 'queued', self.reviewer_id)
        self.assertEqual(row['output_schema'], stages.DECISION_SCHEMA)
        await self.client.put(
            self.url(f'{lead}/initiative'), json={'initiative': 'HIGH'}
        )
        row = await self.at(lead, 'x', 'queued', self.reviewer_id)
        self.assertFalse(row['deciding'])
        self.assertIsNone(row['output_schema'])

    async def test_a_stage_that_nobody_decides_is_passed(self) -> None:
        self.act_as_user()
        await self.patch(
            'LEADS', stages=[decision('decide'), finished('b', roles=['qa'])]
        )
        await self.patch('HIGH', stages=[finished('decide', roles=['qa'])])
        lead = await self.person_ticket('HIGH')
        await self.client.put(
            self.url(f'{lead}/initiative'), json={'initiative': 'LEADS'}
        )
        await self.at(lead, 'b', 'open', self.email)

    async def test_a_changed_table_keeps_the_stage(self) -> None:
        lead = await self.ticket('LEADS')
        await self.work(lead)
        await self.decide(lead, 'decide')
        before = await self.events(lead)
        self.act_as_user()
        response = await self.patch('LEADS', stages=[*self.table[1:]])
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(lead, 'build', 'queued', self.agent_id)
        self.assertEqual(await self.events(lead), before)
        self.act_as_user()
        # Its stage is gone: the nearest earlier one that is left.
        await self.patch(
            'LEADS',
            stages=[
                finished('triage', agent='triage'),
                decision('decide', role='product-owner'),
            ],
        )
        await self.at(lead, 'decide', 'needs_review', self.member)

    async def test_a_save_over_the_change_of_another_person(self) -> None:
        self.act_as_user()
        url = self.path('LEADS')
        saved = (await self.client.get(url)).json()['stages']
        test = {'op': 'test', 'path': '/stages', 'value': saved}
        save = {'op': 'replace', 'path': '/stages', 'value': saved[:1]}
        response = await self.client.patch(url, json=[test, save])
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.patch(url, json=[test, save])
        self.assertEqual(response.status_code, 422, response.text)

    async def test_tickets_that_join(self) -> None:
        lead = await self.person_ticket('HIGH')
        response = await self.client.post(
            self.url('initiative'),
            params={'initiative': 'HIGH'},
            json={'initiative': 'LEADS'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.at(lead, 'triage', 'queued', self.agent_id)

    async def test_a_ticket_that_joins_at_a_gate_gets_its_approver(
        self,
    ) -> None:
        await self.patch('LEADS', stages=self.table[1:])
        await self.patch('HIGH', stages=[finished('decide', roles=['qa'])])
        lead = await self.person_ticket('HIGH')
        await self.at(lead, 'decide', 'open', self.email)
        await self.client.put(
            self.url(f'{lead}/initiative'), json={'initiative': 'LEADS'}
        )
        await self.at(lead, 'decide', 'needs_review', self.member)

    async def test_a_move_waits_for_a_runner(self) -> None:
        lead = await self.ticket('LEADS')
        self.assertEqual(await self.take(), lead)
        self.act_as_user()
        await self.patch('LEADS', stages=[self.table[0], self.table[2]])
        response = await self.post('stage', {'stage': 'build'}, lead)
        self.refused(response, 'chain_pinned')

    async def test_the_table_is_checked(self) -> None:
        for table in (
            [finished('a')],
            [finished('a', agent='triage', roles=['qa'])],
            [finished('a', roles=['qa']), finished('a', roles=['qa'])],
            [decision('a', 'b', role='qa')],
            [decision('a', role='qa') | {'holder': {'roles': ['qa']}}],
            [finished('a', agent='triage'), decision('b', agent='triage')],
            [finished('A b', roles=['qa'])],
            [finished('a', team='nope')],
            [finished('a', agent='nope')],
        ):
            with self.subTest(table=table):
                response = await self.patch('LEADS', stages=table)
                self.assertIn(response.status_code, (400, 422), response.text)

    async def test_only_a_person_changes_the_stages(self) -> None:
        await self.act_as_service_account(member=True)
        response = await self.patch('LEADS', stages=[])
        self.assertEqual(response.status_code, 403, response.text)


class RunnerTests(ProcessTestCase):
    async def end_first_stage(self) -> tuple[str, typing.Any]:
        await self.patch(
            'LEADS',
            guidance='Work for the leads.',
            stages=[
                finished('one', agent='triage') | {'instructions': 'Do it.'},
                finished('two', agent='reviewer'),
            ],
        )
        lead = await self.ticket('LEADS')
        runner = await self.register()
        claim = await self.claim(runner)
        assert claim is not None
        prefix = claim['bundle']['config']['system_prompt_prefix']
        self.assertIn('Work for the leads.', prefix)
        self.assertIn('Do it.', prefix)
        await self.as_agent(
            claim['agent_token'],
            'POST',
            f'{lead}/sessions',
            {'session_key': 's'},
        )
        response = await self.as_agent(
            claim['agent_token'],
            'POST',
            f'{lead}/outcome',
            {'outcome': 'done_acted'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return lead, runner

    async def test_a_runner_that_started_the_next_agent_is_fenced(
        self,
    ) -> None:
        lead, runner = await self.end_first_stage()
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO tickets.sessions (id, ticket_id, agent_id,'
                ' session_key) SELECT gen_random_uuid(), id, agent_id, %s'
                ' FROM tickets.tickets'
                ' WHERE organization_id = %s AND short_id = %s',
                ('next', self.org, lead),
            )
        response = await self.runner_post(runner, 'finish')
        self.assertEqual(response.json()['chain_state'], 'fencing')

    async def test_the_next_agent_starts_at_once(self) -> None:
        """The runner that ends a stage does not stop the next one."""
        lead, runner = await self.end_first_stage()
        response = await self.runner_post(runner, 'finish')
        self.assertEqual(response.json()['chain_state'], 'queued')
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(claim['task']['short_id'], lead)
        await self.at(lead, 'two', 'queued', self.reviewer_id)


class StageRuleTests(unittest.TestCase):
    def test_nearest(self) -> None:
        def table(names: str) -> list[dict[str, typing.Any]]:
            return [finished(name) for name in names]

        for new, stage, expected in (
            ('abd', 'c', 1),
            ('ad', 'c', 0),
            ('xyd', 'c', 0),
            ('abd', 'gone', 0),
        ):
            self.assertEqual(
                stages.nearest(table('abcd'), table(new), stage), expected
            )

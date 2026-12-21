"""Tests for agent requests that follow the approval setting of the
initiative (plan slice 5.1), against the live Postgres that
``root:services`` boots."""

import typing
from unittest import mock

from psycopg.types import json as pg_json

from apps.api.tests.endpoints import test_pm_proposals
from imbi.api import agent_requests, stage_agents, tickets
from imbi.api.endpoints import tickets as tickets_api

Row = dict[str, typing.Any]


class AgentRequestTestCase(test_pm_proposals.PMProposalTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # The app lifespan registers it (stage_agents.hook); the test app
        # does not, and with no resolver no agent can approve.
        stage_agents.register(self.graph)
        self.addCleanup(tickets.register_agent_resolver, None)
        # The test graph has no roles, so no owner may make the ticket of
        # the agent approver; people in a real org hold ticket:create.
        patcher = mock.patch.object(
            tickets_api, 'may_create', mock.AsyncMock(return_value=True)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        response = await self.patch('LEADS', agents_answer_requests=True)
        self.assertEqual(response.status_code, 200, response.text)

    async def approval(self, **approval: str | None) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.initiatives SET approval = %s'
                " WHERE organization_id = %s AND key = 'LEADS'",
                (pg_json.Jsonb(approval), self.org),
            )

    async def ask(self, kind: str = 'feedback') -> tuple[Row, Row]:
        """Open a request of the agent of a new ticket of LEADS, as the
        harness route does. Return the ticket and the request."""
        made = await self.ticket(initiative='LEADS')
        task = await self.store.get(self.org, made['short_id'])
        assert task is not None
        answerer = await agent_requests.route(
            self.graph, self.store, task, kind
        )
        route_kind, who = answerer or (None, None)
        task, request, _ = await self.store.open_request(
            self.org,
            task['short_id'],
            tickets.NewRequest(
                kind=kind,  # type: ignore[arg-type]
                title='Which branch?',
                why=None,
                options=None,
                artifacts=None,
                artifact_digests=['sha256:1'] if kind == 'approval' else None,
                expires_at=None,
                session_id=None,
                answerer_kind=None if route_kind == 'nobody' else route_kind,
                answerer=who,
            ),
            tickets.Actor('agent', task['agent_id'], 'harness'),
        )
        if not agent_requests.for_person(answerer):
            task, request = await agent_requests.after_open(
                self.graph,
                self.store,
                self.org,
                task,
                request,
                nobody=route_kind == 'nobody',
            )
        return task, await self.request_row(request['id'])

    async def request_row(self, request_id: typing.Any) -> Row:
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT status, resolved_by, answerer_kind, answerer'
                ' FROM tickets.requests WHERE id = %s',
                (request_id,),
            )
            status, resolved_by, kind, answerer = await cursor.fetchone() or (
                None,
                None,
                None,
                None,
            )
        return {
            'id': request_id,
            'status': status,
            'resolved_by': resolved_by,
            'answerer': None if kind is None else (kind, answerer),
        }

    async def close_answer_task(self, output: Row | None) -> None:
        """Close the ticket of the agent approver with ``output``, as its
        outcome route does, then run the close hook."""
        answer_task = await self.answer_task()
        closed = await self.store.set_outcome(
            self.org,
            answer_task['short_id'],
            'done_acted' if output else 'cancelled_by_human',
            'Done.',
            tickets.Actor('agent', answer_task['agent_id'], 'harness'),
            output,
        )
        await agent_requests.answered(self.graph, self.store, closed)

    async def answer_task(self) -> Row:
        """The one ticket of an agent approver."""
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT short_id FROM tickets.tickets'
                ' WHERE organization_id = %s AND origin_kind = %s',
                (self.org, agent_requests.ORIGIN),
            )
            [(short_id,)] = await cursor.fetchall()
        found = await self.store.get(self.org, short_id)
        assert found is not None
        return found

    async def todo_request(self, email: str, short_id: str) -> typing.Any:
        """The request that To do shows to ``email`` on the ticket, or
        None. ``False``: the ticket is not in their To do."""
        found = await self.store.todo(self.org, email)
        row = next((r for r in found if r['short_id'] == short_id), None)
        return False if row is None else row['request_id']


class SettingOffTests(AgentRequestTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        response = await self.patch('LEADS', agents_answer_requests=False)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_no_approver_keeps_the_person_on_the_ticket(self) -> None:
        for kind in ('approval', 'feedback'):
            task, request = await self.ask(kind)
            self.assertEqual(request['status'], 'open')
            self.assertIsNone(request['answerer'])
            self.assertEqual(
                await self.todo_request(self.email, task['short_id']),
                request['id'],
            )

    async def test_an_approver_does_not_get_the_request(self) -> None:
        await self.approval(agent=await self.make_agent('reviewer'))
        task, request = await self.ask('approval')
        self.assertIsNone(request['answerer'])
        self.assertEqual(
            await self.todo_request(self.email, task['short_id']),
            request['id'],
        )


class NoApproverTests(AgentRequestTestCase):
    async def test_an_approval_is_approved_at_once(self) -> None:
        task, request = await self.ask('approval')
        self.assertEqual(request['status'], 'approved')
        self.assertEqual(request['resolved_by'], 'imbi')
        self.assertNotEqual(task['status'], 'blocked')
        self.assertIn(
            await self.todo_request(self.email, task['short_id']),
            (None, False),
        )

    async def test_a_question_goes_to_the_pm_agent(self) -> None:
        task, request = await self.ask()
        self.assertEqual(request['answerer'], ('pm', None))
        # No request in the To do of a person.
        self.assertIn(
            await self.todo_request(self.email, task['short_id']),
            (None, False),
        )
        proposal = await self.propose(
            {
                'action': 'answer_request',
                'ticket': task['short_id'],
                'request': str(request['id']),
                'answer': 'Use main, as the spec says.',
                'reason': 'The spec names the branch.',
            }
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'applied', action)
        answered = await self.request_row(request['id'])
        self.assertEqual(answered['status'], 'answered')
        self.assertEqual(answered['resolved_by'], f'sa-{self.org}')

    async def test_the_pm_agent_passes_a_question_to_a_person(self) -> None:
        task, request = await self.ask()
        proposal = await self.propose(
            {
                'action': 'answer_request',
                'ticket': task['short_id'],
                'request': str(request['id']),
                'to_person': True,
                'reason': 'The spec does not say.',
            }
        )
        self.assertEqual(proposal['actions'][0]['state'], 'applied')
        self.assertEqual(
            await self.todo_request(self.email, task['short_id']),
            request['id'],
        )

    async def test_with_the_pm_agent_off_a_person_answers(self) -> None:
        await self.turn(enabled=False)
        task, request = await self.ask()
        self.assertIsNone(request['answerer'])
        self.assertEqual(
            await self.todo_request(self.email, task['short_id']),
            request['id'],
        )


class ApproverTests(AgentRequestTestCase):
    async def test_a_role_gets_the_request(self) -> None:
        await self.approval(role='lead')
        task, request = await self.ask()
        self.assertEqual(request['answerer'], ('person', self.member))
        self.assertEqual(
            await self.todo_request(self.member, task['short_id']),
            request['id'],
        )
        self.assertIn(
            await self.todo_request(self.email, task['short_id']),
            (None, False),
        )

    async def test_an_expired_request_is_not_in_to_do(self) -> None:
        await self.approval(role='lead')
        task, request = await self.ask()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.requests'
                " SET expires_at = NOW() - INTERVAL '1 minute' WHERE id = %s",
                (request['id'],),
            )
        self.assertIs(
            await self.todo_request(self.member, task['short_id']), False
        )

    async def test_an_agent_approver_answers(self) -> None:
        reviewer = await self.make_agent('reviewer')
        # Each layer of the agent choice, so a failure names its layer.
        self.assertIsNotNone(
            await stage_agents.find(self.graph, self.org, reviewer)
        )
        made = await self.ticket(initiative='LEADS')
        found = await self.store.get(self.org, made['short_id'])
        assert found is not None
        self.assertEqual(
            await self.store.request_approver(found, {'agent': reviewer}, {}),
            tickets.HandOff(
                'agent',
                agent_id=reviewer,
                agent_version=3,
                prompt_version=7,
                service_account_id=mock.ANY,
            ),
        )
        await self.approval(agent=reviewer)
        _, request = await self.ask('approval')
        self.assertEqual(request['answerer'], ('agent', reviewer))
        answer_task = await self.answer_task()
        self.assertTrue(answer_task['hidden'])
        self.assertEqual(answer_task['agent_id'], reviewer)
        await self.close_answer_task(
            {'status': 'approved', 'answer': 'The change is small.'}
        )
        answered = await self.request_row(request['id'])
        self.assertEqual(answered['status'], 'approved')
        self.assertEqual(answered['resolved_by'], reviewer)

    async def test_needs_person_goes_to_the_role(self) -> None:
        reviewer = await self.make_agent('reviewer')
        await self.approval(agent=reviewer, role='lead')
        task, request = await self.ask()
        await self.close_answer_task(
            {'status': 'needs_person', 'answer': 'A person must decide.'}
        )
        rerouted = await self.request_row(request['id'])
        self.assertEqual(rerouted['status'], 'open')
        self.assertEqual(rerouted['answerer'], ('person', self.member))
        self.assertEqual(
            await self.todo_request(self.member, task['short_id']),
            request['id'],
        )
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT payload->>'reason' FROM tickets.events"
                " WHERE type = 'request.rerouted'"
                " AND payload->>'request_id' = %s",
                (str(request['id']),),
            )
            self.assertEqual(
                await cursor.fetchone(),
                ('The approver agent gave no answer that Imbi could use',),
            )

    async def test_a_cancel_gives_the_request_to_the_role(self) -> None:
        reviewer = await self.make_agent('reviewer')
        await self.approval(agent=reviewer, role='lead')
        task, request = await self.ask('approval')
        await self.close_answer_task(None)
        released = await self.request_row(request['id'])
        self.assertEqual(released['status'], 'open')
        self.assertEqual(released['answerer'], ('person', self.member))
        self.assertEqual(
            await self.todo_request(self.member, task['short_id']),
            request['id'],
        )


class OwnRequestTests(AgentRequestTestCase):
    async def test_its_own_approval_goes_to_a_person(self) -> None:
        made = await self.ticket(initiative='LEADS')
        await self.approval(agent=made['agent_id'])
        task, request = await self.ask('approval')
        self.assertEqual(request['status'], 'open')
        self.assertIsNone(request['answerer'])
        self.assertEqual(
            await self.todo_request(self.email, task['short_id']),
            request['id'],
        )

    async def test_an_agent_cannot_answer_its_own_request(self) -> None:
        made = await self.ticket(initiative='LEADS')
        agent_id = made['agent_id']
        await self.approval(agent=agent_id, role='lead')
        task, request = await self.ask()
        # The agent of the ticket is not its approver: the role is.
        self.assertEqual(request['answerer'], ('person', self.member))
        # Even a request that names it, it cannot answer.
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.requests SET answerer_kind = 'agent',"
                ' answerer = %s WHERE id = %s',
                (task['agent_id'], request['id']),
            )
        with self.assertRaises(tickets.NotAnswerer):
            await self.store.resolve_request(
                self.org,
                task['short_id'],
                request['id'],
                tickets.Resolution(
                    status='answered',
                    answer='Yes.',
                    constraints=None,
                    artifact_digests=None,
                ),
                tickets.Actor('agent', task['agent_id'], 'harness'),
            )

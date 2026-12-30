"""Tests for the proposals of the PM agent that change, close, and rank
tickets, recommend a level, and for the wake of a document change (plan
slice 3.3), against the live Postgres that ``root:services`` boots."""

import typing

from apps.api.tests.endpoints import test_pm_proposals
from imbi.api.auth import permissions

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
            proposal['actions'][0]['changes']['rank'],
            {
                'from': None,
                'to': await self.column(second, 'backlog_rank'),
                'after': None,
            },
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

    async def test_a_padded_after_resolves(self) -> None:
        first = (await self.ticket(initiative='LEADS'))['short_id']
        second = (await self.ticket(initiative='LEADS'))['short_id']
        proposal = await self.propose(
            {
                'action': 'rank_ticket',
                'ticket': second,
                'after': f'  {first.lower()} ',
                'reason': 'After the first.',
            },
            {
                'action': 'rank_ticket',
                'ticket': second,
                'after': '   ',
                'reason': 'First.',
            },
            {
                'action': 'rank_ticket',
                'ticket': first,
                'after': 5,
                'reason': 'Not a short id.',
            },
        )
        actions = proposal['actions']
        self.assertEqual(
            [a['state'] for a in actions], ['applied', 'applied', 'refused']
        )
        self.assertEqual(actions[0]['changes']['rank']['after'], first)
        self.assertIsNone(actions[1]['changes']['rank']['after'])

    async def test_blank_text_is_refused(self) -> None:
        short_id = await self.person_ticket()
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': short_id,
                'title': '   ',
                'reason': 'Rename.',
            },
            {
                'action': 'change_ticket',
                'ticket': short_id,
                'description': 'New text.',
                'reason': 'Explain.',
            },
        )
        actions = proposal['actions']
        self.assertEqual(actions[0]['state'], 'refused')
        self.assertIn('blank', actions[0]['reason'])
        # An omitted title is no change.
        self.assertEqual(actions[1]['state'], 'applied', actions[1])
        self.assertEqual(list(actions[1]['changes']), ['description'])
        self.assertEqual(await self.column(short_id, 'title'), 'Old title')

    async def test_a_long_description_is_not_replaced(self) -> None:
        short_id = await self.person_ticket()
        long_text = 'x' * 600
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET description = %s'
                ' WHERE organization_id = %s AND short_id = %s',
                (long_text, self.org, short_id),
            )
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': short_id,
                'description': 'New text.',
                'reason': 'Explain.',
            },
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'refused')
        self.assertIn('only the start', action['reason'])
        self.assertEqual(await self.column(short_id, 'description'), long_text)

    async def test_a_second_action_sees_the_first(self) -> None:
        short_id = await self.person_ticket()
        change = {
            'action': 'change_ticket',
            'ticket': short_id,
            'title': 'New title',
            'reason': 'Rename.',
        }
        proposal = await self.propose(
            change, change | {'title': 'Newer title'}, change
        )
        self.assertEqual(
            [a['changes'] for a in proposal['actions']],
            [
                {'title': {'from': 'Old title', 'to': 'New title'}},
                {'title': {'from': 'New title', 'to': 'Newer title'}},
                {'title': {'from': 'Newer title', 'to': 'New title'}},
            ],
        )

    async def test_close_an_agent_ticket_with_a_session(self) -> None:
        made = await self.ticket(initiative='LEADS')
        await self.open_session(made['id'])
        proposal = await self.propose(
            {
                'action': 'close_ticket',
                'ticket': made['short_id'],
                'reason': 'The spec drops it.',
            }
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'applied', action)
        # A cancel waits for the runner: the ticket is not closed yet.
        self.assertEqual(
            action['changes'], {'control': {'from': 'run', 'to': 'cancel'}}
        )
        status = await self.column(made['short_id'], 'status')
        self.assertEqual(status, 'running')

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

    async def test_accept_refuses_a_ticket_that_moved(self) -> None:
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
        self.assertEqual(proposal['actions'][0]['state'], 'pending')
        # A person moves the ticket to another initiative first.
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET initiative_id = (SELECT id FROM'
                ' tickets.initiatives WHERE organization_id = %s AND key ='
                " 'SEARCH') WHERE organization_id = %s AND short_id = %s",
                (self.org, self.org, short_id),
            )
        response = await self.decide(proposal, 'accept')
        self.assertEqual(response.status_code, 200, response.text)
        action = response.json()['actions'][0]
        self.assertEqual(action['state'], 'refused')
        self.assertIn('not in the initiative', action['reason'])
        self.assertEqual(await self.column(short_id, 'title'), 'Old title')

    async def test_assignee_changes_keep_the_gates(self) -> None:
        analysis = await self.person_ticket()
        waits = await self.person_ticket()
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET origin_kind = 'pm_analysis'"
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, analysis),
            )
        response = await self.client.put(self.path('LEADS/depends-on/SEARCH'))
        self.assertEqual(response.status_code, 204, response.text)
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': analysis,
                'assignee': self.member,
                'reason': 'A person reads it.',
            },
            {
                'action': 'change_ticket',
                'ticket': waits,
                'assignee': 'triage',
                'reason': 'An agent does it.',
            },
        )
        reasons = [a['reason'] for a in proposal['actions']]
        self.assertEqual(
            [a['state'] for a in proposal['actions']], ['refused'] * 2
        )
        self.assertIn('analysis ticket goes to an agent', reasons[0])
        self.assertIn('waits on another initiative', reasons[1])
        self.assertIsNone(await self.column(analysis, 'assignee'))
        self.assertIsNone(await self.column(waits, 'agent_id'))

    async def test_a_prerequisite_of_another_initiative_is_refused(
        self,
    ) -> None:
        other = await self.person_ticket('SEARCH')
        await self.clear_wakes()
        short_id = await self.person_ticket()
        proposal = await self.propose(
            {
                'action': 'change_ticket',
                'ticket': short_id,
                'prerequisites': other,
                'reason': 'It needs the search.',
            }
        )
        action = proposal['actions'][0]
        self.assertEqual(action['state'], 'refused')
        self.assertEqual(
            action['reason'], f'The ticket {other} is not in the initiative'
        )
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM tickets.ticket_dependencies'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            row = await cursor.fetchone()
        self.assertEqual(row, (0,))


class DocumentWakeTests(PMTicketChangeTestCase):
    async def spec(self) -> str:
        """Make a spec of LEADS. Return the URL of the document."""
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
        return f'/organizations/{self.org}/documents/{document}'

    async def test_a_new_version_of_a_spec_wakes_the_pm_agent(self) -> None:
        url = await self.spec()
        response = await self.client.patch(
            url,
            json=[{'op': 'replace', 'path': '/content', 'value': 'More.'}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        document = url.rsplit('/', 1)[1]
        self.assertEqual(
            await self.wakes(), [[f'document.changed {document} v2 Spec']]
        )
        # The claim of the wake has the text of the spec and the open
        # tickets of the initiative.
        open_ticket = await self.person_ticket()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.initiative_wakes SET due_at = now()'
                " - interval '1 minute' WHERE organization_id = %s",
                (self.org,),
            )
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.robot
        try:
            claim = (await self.client.post(f'{self.pm()}/claims')).json()
        finally:
            overrides[permissions.get_current_user] = self.person
        initiative = claim['initiative']
        self.assertEqual(
            initiative['documents'],
            [{'id': document, 'title': 'Spec', 'version': 2, 'text': 'More.'}],
        )
        self.assertIn(
            {
                'short_id': open_ticket,
                'title': 'Old title',
                'status': 'open',
                'assignee': None,
                'agent_id': None,
                'analysis': False,
                'spec': None,
                'description': 'Find why the build fails.',
                'stage': None,
                'sent_back_at': None,
                'facts': [],
                'comments': [],
                'checks': [],
                'requires': [],
            },
            initiative['tickets'],
        )

    async def test_a_change_of_the_tags_only_does_not_wake(self) -> None:
        url = await self.spec()
        self.permissions |= {'tag:create'}
        tag = await self.client.post(
            f'/organizations/{self.org}/tags/', json={'name': 'Runbook'}
        )
        self.assertEqual(tag.status_code, 201, tag.text)
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (t:Tag {{slug: {slug}}})-[:BELONGS_TO]->'
            '(:Organization {{slug: {org}}}) DETACH DELETE t RETURN 1 AS ok',
            {'slug': 'runbook', 'org': self.org},
            ['ok'],
        )
        response = await self.client.patch(
            url,
            json=[{'op': 'replace', 'path': '/tags', 'value': ['runbook']}],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['version'], 2)
        self.assertEqual(await self.wakes(), [])

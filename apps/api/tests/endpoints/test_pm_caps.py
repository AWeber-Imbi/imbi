"""Tests for the spending cap, the ticket limit, and the status digest
of the PM agent (plan slice 3.4), against the live Postgres that
``root:services`` boots."""

import types
import typing
from unittest import mock

from apps.api.tests.endpoints import test_pm_proposals
from imbi.api import pm_proposals
from imbi.api.auth import permissions
from imbi.common import slack_messages

Row = dict[str, typing.Any]

_ticket = test_pm_proposals._ticket  # pyright: ignore[reportPrivateUsage]


class CapTests(test_pm_proposals.PMProposalTestCase):
    async def read(self, key: str = 'LEADS') -> Row:
        response = await self.client.get(self.path(key))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_the_cap_refuses_agent_work_and_sets_the_flag(
        self,
    ) -> None:
        response = await self.patch('LEADS', spending_cap='1')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse((await self.read())['cap_reached'])
        # The model cost of the PM agent counts.
        await self.propose(
            {'action': 'recommend_level', 'level': 'high', 'reason': 'Late.'},
            cost='1.5',
        )
        initiative = await self.read()
        self.assertEqual(initiative['pm_cost'], '1.500000')
        self.assertTrue(initiative['cap_reached'])
        proposal = await self.propose(
            _ticket(assignee='triage', part='Agent'),
            _ticket(part='Person'),
        )
        agent, person = proposal['actions']
        self.assertEqual(
            (agent['state'], agent['reason']),
            ('refused', pm_proposals.CAP_REACHED),
        )
        self.assertEqual(person['state'], 'applied', person)

    async def test_the_process_can_make_a_new_ticket_agent_work(
        self,
    ) -> None:
        response = await self.patch(
            'LEADS',
            spending_cap='1',
            stages=[
                {
                    'stage': 'build',
                    'exit': 'finished',
                    'holder': {'agent': 'triage'},
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.propose(
            {'action': 'recommend_level', 'level': 'high', 'reason': 'Late.'},
            cost='1.5',
        )
        # No assignee: the first stage hands the ticket to its agent.
        proposal = await self.propose(_ticket(part='Routed'))
        self.assertEqual(
            proposal['actions'][0]['reason'], pm_proposals.CAP_REACHED
        )

    async def test_only_a_person_with_process_sets_the_cap(self) -> None:
        self.permissions -= {'initiative:process'}
        response = await self.patch('LEADS', spending_cap='10')
        self.assertEqual(response.status_code, 403, response.text)

    async def test_only_a_person_with_process_sets_the_channel(
        self,
    ) -> None:
        self.permissions -= {'initiative:process'}
        response = await self.patch('LEADS', slack_channel='C0123456789')
        self.assertEqual(response.status_code, 403, response.text)
        self.permissions |= {'initiative:process'}
        response = await self.patch('LEADS', slack_channel='C0123456789')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.read())['slack_channel'], 'C0123456789')
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.robot
        try:
            response = await self.patch('LEADS', slack_channel='C9999999999')
        finally:
            overrides[permissions.get_current_user] = self.person
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('person', response.json()['detail'])
        self.assertEqual((await self.read())['slack_channel'], 'C0123456789')

    async def test_the_ticket_limit_refuses_a_create(self) -> None:
        response = await self.patch('LEADS', ticket_limit=1)
        self.assertEqual(response.status_code, 200, response.text)
        proposal = await self.propose(
            _ticket(part='Part 1'), _ticket(part='Part 2')
        )
        first, second = proposal['actions']
        self.assertEqual(first['state'], 'applied', first)
        self.assertEqual(
            (second['state'], second['reason']),
            ('refused', pm_proposals.LIMIT_REACHED),
        )

    async def test_the_org_ticket_limit(self) -> None:
        response = await self.client.put(
            self.pm(), json={'enabled': True, 'ticket_limit': 0}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['ticket_limit'], 0)
        proposal = await self.propose(_ticket())
        self.assertEqual(
            proposal['actions'][0]['reason'], pm_proposals.LIMIT_REACHED
        )


class DigestTests(test_pm_proposals.PMProposalTestCase):
    async def pass_done(self) -> bool:
        """Claim the daily pass as imbi-pm and mark it done. False: no
        pass was due."""
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = self.robot
        try:
            response = await self.client.post(f'{self.pm()}/claims')
            if response.status_code == 204:
                return False
            claim = response.json()
            self.assertEqual(claim['kind'], 'pass', claim)
            response = await self.client.post(
                f'{self.pm()}/claims/{claim["id"]}/done'
            )
            self.assertEqual(response.status_code, 204, response.text)
        finally:
            overrides[permissions.get_current_user] = self.person
        return True

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # A fake imbi-slackbot.
        self.post = mock.AsyncMock(return_value={'channel': 'C0123456789'})
        for target, value in (
            ('imbi.api.slackbot.call', self.post),
            (
                'imbi.api.settings.get_internal_services',
                mock.Mock(
                    return_value=types.SimpleNamespace(
                        slackbot_url='http://slackbot'
                    )
                ),
            ),
        ):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_no_digest_when_it_is_off(self) -> None:
        response = await self.patch(
            'LEADS', slack_channel='C0123456789', daily_digest=False
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(await self.pass_done())
        self.post.assert_not_awaited()

    async def test_a_digest_for_each_initiative_once_a_day(self) -> None:
        response = await self.patch('LEADS', slack_channel='C0123456789')
        self.assertEqual(response.status_code, 200, response.text)
        blocked = await self.ticket(
            initiative='LEADS',
            title='[Approve](https://example.com)',
            assignee_kind='person',
            assignee=self.member,
            agent_slug=None,
        )
        # LEADS has a ready agent ticket and no start; SEARCH has one.
        await self.ticket(initiative='LEADS')
        search = await self.ticket(initiative='SEARCH')
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO tickets.starts (ticket_id, organization_id,'
                " pool, initiative_id) SELECT %s, %s, 'agents', id"
                ' FROM tickets.initiatives'
                " WHERE organization_id = %s AND key = 'SEARCH'",
                (search['id'], self.org, self.org),
            )
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'blocked'"
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, blocked['short_id']),
            )
        self.assertTrue(await self.pass_done())
        # SEARCH has no channel: no post.
        self.post.assert_awaited_once()
        url, path, post = self.post.await_args.args
        self.assertEqual(url, 'http://slackbot')
        self.assertEqual(path, slack_messages.POST_PATH)
        self.assertEqual(self.post.await_args.kwargs, {'posts': True})
        self.assertIsInstance(post, slack_messages.PostRequest)
        self.assertEqual(post.channel, 'C0123456789')
        self.assertIn('*Status of LEADS: ', post.text)
        self.assertIn('Progress: 0 of 2 tickets are closed.', post.text)
        self.assertIn(
            f'- {blocked["short_id"]} \\[Approve\\]\\(https://example.com\\)'
            f': blocked, on {self.member}',
            post.text,
        )
        self.assertIn('- Agents: 0%, due ', post.text)
        self.assertIn('Flags: none.', post.text)
        self.assertIn('Agent cost: $0.00', post.text)
        # The next pass is due in 24 hours.
        self.assertFalse(await self.pass_done())
        self.post.assert_awaited_once()

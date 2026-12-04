"""Tests for the Slack code channel of a ticket.

These run against the live Postgres that ``root:services`` boots.
"""

import typing
import unittest
from unittest import mock

import httpx
import orjson

from apps.api.tests.endpoints import test_agent_task_actions
from imbi.api import scoring
from imbi.api.tickets import code_channel
from imbi.common import valkey

CHANNEL = {'channel_id': 'C0456'}


class SlackChannelTests(test_agent_task_actions.ActionTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.valkey = mock.AsyncMock()
        patcher = mock.patch.object(
            code_channel.valkey, 'get_client', return_value=self.valkey
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def connect(self, body: typing.Any = None) -> httpx.Response:
        return await self.as_user(
            'PUT', 'T-1/slack-channel', json=body or CHANNEL
        )

    def entries(
        self, stream: str = valkey.TICKET_CONVERSATIONS_STREAM
    ) -> list[dict[str, typing.Any]]:
        values = []
        for call in self.valkey.xadd.await_args_list:
            name, fields = call.args
            if name == stream:
                values.append(orjson.loads(next(iter(fields.values()))))
        return values

    async def test_connect_sets_the_channel_and_posts_the_event(
        self,
    ) -> None:
        response = await self.connect()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['slack_channel_id'], 'C0456')
        (entry,) = self.entries()
        self.valkey.set.assert_awaited_once()
        key, value = self.valkey.set.await_args.args
        self.assertEqual(key, 'imbi:ticket-threads:channel:C0456')
        self.assertEqual(orjson.loads(value)['short_id'], 'T-1')
        self.assertEqual(entry['channel_id'], 'C0456')
        self.assertEqual(entry['short_id'], 'T-1')
        self.assertEqual(
            [e['type'] for e in entry['events']], ['slack_channel.connected']
        )

    async def test_same_channel_again_changes_nothing(self) -> None:
        await self.connect()
        last_seq = (await self.task_row())['last_seq']
        response = await self.connect()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.task_row())['last_seq'], last_seq)
        # A repeat writes the Valkey key again, to repair a lost one.
        self.assertEqual(self.valkey.set.await_count, 2)

    async def test_a_failed_key_write_is_503(self) -> None:
        self.valkey.set.side_effect = ConnectionError
        response = await self.connect()
        self.assertEqual(response.status_code, 503, response.text)

    async def test_clear_disconnects_the_channel(self) -> None:
        await self.connect()
        response = await self.as_user('DELETE', 'T-1/slack-channel')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['slack_channel_id'])
        self.valkey.delete.assert_awaited_once_with(
            'imbi:ticket-threads:channel:C0456'
        )
        response = await self.connect({'channel_id': 'C0789'})
        self.assertEqual(response.status_code, 200, response.text)

    async def test_start_when_the_add_fails_is_503(self) -> None:
        self.valkey.xadd.side_effect = ConnectionError
        response = await self.as_user('POST', 'T-1/slack-channel/start')
        self.assertEqual(response.status_code, 503, response.text)

    async def test_a_different_channel_is_a_conflict(self) -> None:
        await self.connect()
        response = await self.connect({**CHANNEL, 'channel_id': 'C0789'})
        self.assertEqual(response.status_code, 409, response.text)

    async def test_the_channel_of_another_ticket_is_a_conflict(
        self,
    ) -> None:
        await self.connect()
        self.act_as_user()
        created = await self.create_task(title='Other')
        self.act_as(self.account)
        self.assertEqual(created.status_code, 201, created.text)
        response = await self.as_user('PUT', 'T-2/slack-channel', json=CHANNEL)
        self.assertEqual(response.status_code, 409, response.text)

    async def test_connect_needs_a_person(self) -> None:
        response = await self.client.put(
            self.url('T-1/slack-channel'), json=CHANNEL
        )
        self.assertEqual(response.status_code, 403, response.text)

    async def test_connect_checks_the_ids(self) -> None:
        response = await self.connect({**CHANNEL, 'channel_id': 'x'})
        self.assertEqual(response.status_code, 422, response.text)

    async def test_reply_goes_to_the_channel(self) -> None:
        await self.connect()
        await self.as_user('POST', 'T-1/reply', json={'body': 'Hello.'})
        entry = self.entries()[-1]
        (event,) = entry['events']
        self.assertEqual(event['type'], 'turn')
        self.assertEqual(event['payload'], {'body': 'Hello.'})
        self.assertEqual(entry['ticket']['owner'], self.email)

    async def test_a_reply_keeps_its_slack_channel(self) -> None:
        await self.connect()
        response = await self.as_user(
            'POST',
            'T-1/reply',
            json={'body': 'Hi.', 'slack_channel_id': 'C0456'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        (event,) = self.entries()[-1]['events']
        self.assertEqual(event['payload']['slack_channel_id'], 'C0456')

    async def test_a_request_goes_to_the_code_channel(self) -> None:
        await self.connect()
        overrides = self.test_app.dependency_overrides
        overrides[scoring._inject_optional_client] = lambda: self.valkey
        self.addCleanup(overrides.pop, scoring._inject_optional_client)
        await self.open_request(test_agent_task_actions.FEEDBACK)
        (request,) = self.entries(valkey.TICKET_REQUESTS_STREAM)
        self.assertEqual(request['code_channel_id'], 'C0456')

    async def test_a_reply_from_another_channel_is_refused(self) -> None:
        await self.connect()
        response = await self.as_user(
            'POST',
            'T-1/reply',
            json={'body': 'Hi.', 'slack_channel_id': 'C0999'},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'slack_channel_not_connected'
        )

    async def test_no_channel_no_entry(self) -> None:
        await self.as_user('POST', 'T-1/reply', json={'body': 'Hello.'})
        self.assertEqual(self.entries(), [])

    async def test_start_asks_the_slackbot(self) -> None:
        response = await self.as_user('POST', 'T-1/slack-channel/start')
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(
            self.entries(valkey.TICKET_REQUESTS_STREAM),
            [
                {
                    'code_channel': True,
                    'org_slug': self.org,
                    'short_id': 'T-1',
                    'email': self.email,
                }
            ],
        )

    async def test_start_with_a_channel_is_a_conflict(self) -> None:
        await self.connect()
        response = await self.as_user('POST', 'T-1/slack-channel/start')
        self.assertEqual(response.status_code, 409, response.text)

    async def test_start_without_valkey(self) -> None:
        with mock.patch.object(
            code_channel.valkey, 'get_client', side_effect=RuntimeError
        ):
            response = await self.as_user('POST', 'T-1/slack-channel/start')
        self.assertEqual(response.status_code, 503, response.text)


def _event(type_: str, **kwargs: typing.Any) -> dict[str, typing.Any]:
    return {
        'seq': 1,
        'type': type_,
        'actor_kind': 'agent',
        'actor_id': 'sa',
        'channel': 'harness',
        'at': None,
        'payload': {},
        **kwargs,
    }


TICKET = {
    'id': 'id-1',
    'organization_id': 'o',
    'short_id': 'T-1',
    'slack_channel_id': 'C1',
}


class PublishTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.client = mock.AsyncMock()
        patcher = mock.patch.object(
            code_channel.valkey, 'get_client', return_value=self.client
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        code_channel._tool_calls.clear()

    async def test_other_events_are_not_sent(self) -> None:
        await code_channel.publish(TICKET, [_event('phase.changed')])
        self.client.xadd.assert_not_awaited()

    async def test_tool_calls_are_throttled(self) -> None:
        await code_channel.publish(TICKET, [_event('tool.called')] * 3)
        await code_channel.publish(TICKET, [_event('tool.called')])
        self.client.xadd.assert_awaited_once()
        entry = orjson.loads(self.client.xadd.await_args.args[1]['entry'])
        self.assertEqual(len(entry['events']), 1)

    async def test_tool_calls_with_a_turn_are_dropped(self) -> None:
        turn = _event('turn', payload={'body': 'Done.', 'extra': 1})
        await code_channel.publish(TICKET, [_event('tool.called'), turn])
        entry = orjson.loads(self.client.xadd.await_args.args[1]['entry'])
        self.assertEqual(
            [(e['type'], e['payload']) for e in entry['events']],
            [('turn', {'body': 'Done.'})],
        )

    async def test_an_add_failure_is_logged(self) -> None:
        self.client.xadd.side_effect = ConnectionError
        with self.assertLogs(code_channel.LOGGER, 'ERROR'):
            await code_channel.publish(TICKET, [_event('turn')])

    async def test_an_agent_ticket_sends_the_agent_name(self) -> None:
        db = mock.AsyncMock()
        db.execute.return_value = [{'name': '"Fixer"'}]
        ticket = TICKET | {'assignee_kind': 'agent', 'agent_id': 'a1'}
        with mock.patch('imbi.api.lifespans.get_graph', return_value=db):
            await code_channel.publish(ticket, [_event('handed_off')])
        entry = orjson.loads(self.client.xadd.await_args.args[1]['entry'])
        self.assertEqual(entry['ticket']['agent_name'], 'Fixer')

    async def test_a_turn_reads_no_agent(self) -> None:
        ticket = TICKET | {'assignee_kind': 'agent', 'agent_id': 'a1'}
        with mock.patch('imbi.api.lifespans.get_graph') as get_graph:
            await code_channel.publish(ticket, [_event('turn')])
        get_graph.assert_not_called()
        entry = orjson.loads(self.client.xadd.await_args.args[1]['entry'])
        self.assertNotIn('agent_name', entry['ticket'])

    async def test_close_drops_the_channel_of_the_ticket(self) -> None:
        closed = _event('state.changed', payload={'to': 'closed'})
        await code_channel.publish(TICKET, [closed])
        self.client.delete.assert_awaited_once_with(
            'imbi:ticket-threads:channel:C1'
        )

import contextlib
import json
import typing
import unittest
from unittest import mock

import httpx

from imbi.common.workflows.registry import slack_message, slack_reaction
from imbi.slackbot import identity, slack_handler, workflow_triggers

CHANNEL = 'C0123456789'
PRIVATE = 'C0987654321'
USER = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
EVENT = {
    'type': 'message',
    'channel': CHANNEL,
    'channel_type': 'channel',
    'user': 'U0123456789',
    'text': 'Deploy FAILED for billing',
    'ts': '1700000000.000100',
}


def rule(**params: typing.Any) -> workflow_triggers.Rule:
    return workflow_triggers.Rule(
        'b-1',
        'said',
        'triage',
        slack_message.Params.model_validate(params),
        'owner@example.com',
    )


class DispatchBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.requests: list[httpx.Request] = []
        self.statuses: list[int] = []
        self.resolve = mock.AsyncMock(return_value=USER)
        self.rules: list[workflow_triggers.Rule] = []
        self.slack = mock.AsyncMock()
        self.slack.conversations_info.return_value = {
            'channel': {'name': 'deploys'}
        }
        self.slack.users_info.return_value = {
            'user': {
                'name': 'ada',
                'real_name': 'Ada Lovelace',
                'profile': {'display_name': 'Countess'},
            }
        }
        self.slack.bots_info.return_value = {'bot': {'name': 'PagerDuty'}}
        self.slack.users_lookupByEmail.return_value = {'user': {'id': 'UOWN'}}
        self.members = ['UOWN']
        self.slack.conversations_members.side_effect = self._members
        workflow_triggers.clear_cache()
        self.addCleanup(workflow_triggers.clear_cache)

        def answer(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            status = self.statuses.pop(0) if self.statuses else 202
            return httpx.Response(status, json={})

        def client(**_kwargs: typing.Any) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                base_url='http://api', transport=httpx.MockTransport(answer)
            )

        for target, name, value in (
            (workflow_triggers, 'rules', mock.AsyncMock(side_effect=self._r)),
            (workflow_triggers, 'RETRY_DELAYS', (0.0, 0.0)),
            (workflow_triggers.api, 'Imbi', client),
            (workflow_triggers.identity, 'resolve', self.resolve),
            (
                workflow_triggers.identity,
                'workspace_org_slug',
                mock.AsyncMock(return_value='acme'),
            ),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _members(self, **_kwargs: typing.Any) -> typing.Any:
        async def pages() -> typing.Any:
            yield {'members': ['UOTHER']}
            yield {'members': self.members}

        return pages()

    async def _r(self) -> list[workflow_triggers.Rule]:
        return self.rules


class DispatchTests(DispatchBase):
    async def started(
        self, params: dict[str, typing.Any], **changes: typing.Any
    ) -> int:
        self.rules = [rule(**params)]
        before = len(self.requests)
        await workflow_triggers.dispatch(
            self.slack, {**EVENT, **changes}, 'UBOT', 'BIMBI'
        )
        return len(self.requests) - before

    async def test_a_match_starts_a_run_with_the_message(self) -> None:
        self.assertEqual(await self.started({'channels': [CHANNEL]}), 1)
        [request] = self.requests
        self.assertEqual(
            request.url.path, '/organizations/acme/workflows/triage/runs'
        )
        self.assertEqual(
            request.headers['X-Imbi-Slack-Message'],
            f'{CHANNEL}:1700000000.000100',
        )
        self.assertEqual(
            request.headers['Idempotency-Key'],
            f'{CHANNEL}:1700000000.000100:b-1',
        )
        body = json.loads(request.content)
        self.assertEqual((body['trigger'], body['binding']), ('said', 'b-1'))
        self.assertEqual(body['payload']['message'], EVENT)
        self.assertEqual(body['payload']['user_email'], 'ada@example.com')
        self.assertEqual(body['payload']['thread_ts'], EVENT['ts'])
        # The payload is what the step type declares.
        slack_message.Output.model_validate(body['payload'])

    async def test_filters(self) -> None:
        for params, expected in (
            ({'channels': [PRIVATE]}, 0),
            ({'contains_text': ['nope', 'deploy failed']}, 1),
            ({'contains_text': ['nope']}, 0),
            ({'pattern': r'FAILED for \w+$'}, 1),
            ({'pattern': r'failed'}, 0),
            ({'pattern': r'(?i)failed'}, 1),
            ({'users': ['U0123456789']}, 1),
            ({'users': ['Ada@Example.com']}, 1),
            ({'users': ['bob@example.com']}, 0),
            ({'channels': ['#Deploys']}, 1),
            ({'channels': ['deploy']}, 0),
            ({'users': ['countess']}, 1),
            ({'users': ['ada lovelace']}, 1),
            ({'users': ['@ada']}, 1),
            ({'users': ['Bob']}, 0),
            ({'pattern': '.', 'not_contains_text': ['x', 'BILLING']}, 0),
            ({'pattern': '.', 'not_contains_text': ['search']}, 1),
            ({'pattern': '.', 'sender': 'person'}, 1),
            ({'pattern': '.', 'sender': 'bot'}, 0),
            # Each filter that is set must match.
            ({'channels': [CHANNEL], 'contains_text': ['nope']}, 0),
            ({'users': ['U0123456789'], 'pattern': 'nope'}, 0),
        ):
            with self.subTest(params=params):
                self.assertEqual(await self.started(params), expected)

    async def test_names_are_looked_up_once(self) -> None:
        for _ in range(2):
            await self.started({'users': ['Countess']})
        self.slack.conversations_info.assert_awaited_once()
        self.slack.users_info.assert_awaited_once()
        payload = json.loads(self.requests[0].content)['payload']
        self.assertEqual(payload['channel_name'], 'deploys')
        self.assertEqual(payload['user_name'], 'Countess')
        self.assertEqual(payload['sender'], 'person')

    async def test_a_name_cannot_pass_for_an_email_or_an_id(self) -> None:
        self.resolve.return_value = None
        profile = self.slack.users_info.return_value['user']['profile']
        for name in ('boss@example.com', 'U0BOSS00000'):
            with self.subTest(name=name):
                workflow_triggers.clear_cache()
                profile['display_name'] = name
                self.assertEqual(await self.started({'users': [name]}), 0)
                bot = {'bot_id': 'B0123456789', 'username': name}
                self.assertEqual(
                    await self.started({'users': [name]}, **bot), 0
                )
        info = self.slack.conversations_info.return_value
        info['channel']['name'] = PRIVATE.lower()
        workflow_triggers.clear_cache()
        self.assertEqual(await self.started({'channels': [PRIVATE]}), 0)

    async def test_a_name_in_capital_letters(self) -> None:
        bot = {'bot_id': 'B0123456789', 'username': 'BUILDALERTS'}
        self.assertEqual(
            await self.started({'users': ['BUILDALERTS']}, **bot), 1
        )

    async def test_a_failed_lookup_is_tried_again(self) -> None:
        params = {'channels': ['deploys']}
        self.slack.conversations_info.side_effect = TimeoutError
        self.assertEqual(await self.started(params), 0)
        self.slack.conversations_info.side_effect = None
        self.assertEqual(await self.started(params), 1)

    async def test_the_names_of_a_bot(self) -> None:
        bot = {'bot_id': 'B0123456789', 'username': 'Prod alerts'}
        for params, expected in (
            ({'users': ['pagerduty']}, 1),
            ({'users': ['prod alerts'], 'sender': 'bot'}, 1),
            ({'users': ['pagerduty'], 'sender': 'person'}, 0),
        ):
            with self.subTest(params=params):
                self.assertEqual(await self.started(params, **bot), expected)

    async def test_no_lookup_and_no_call_without_a_match(self) -> None:
        await self.started({'contains_text': ['nope']})
        self.slack.conversations_info.assert_not_awaited()
        self.resolve.assert_not_awaited()
        self.assertEqual(self.requests, [])

    async def test_messages_that_never_start_a_run(self) -> None:
        params = {'pattern': '.'}
        for changes in (
            {'user': 'UBOT'},
            {'user': None, 'bot_id': 'BIMBI'},
            {'channel_type': 'im'},
            {'channel_type': 'mpim'},
            {'channel_type': 'group'},
            {'subtype': 'message_changed'},
            {'subtype': 'channel_join'},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(await self.started(params, **changes), 0)

    async def test_a_named_private_channel_starts_a_run(self) -> None:
        self.assertEqual(
            await self.started(
                {'channels': [PRIVATE]}, channel=PRIVATE, channel_type='group'
            ),
            1,
        )

    async def test_the_activator_must_be_in_the_private_channel(self) -> None:
        params = {'channels': [PRIVATE]}
        private = {'channel': PRIVATE, 'channel_type': 'group'}
        self.members = []
        self.assertEqual(await self.started(params, **private), 0)
        self.members = ['UOWN']
        workflow_triggers.clear_cache()
        self.slack.users_lookupByEmail.side_effect = TimeoutError
        self.assertEqual(await self.started(params, **private), 0)
        self.slack.users_lookupByEmail.side_effect = None
        self.slack.conversations_members.side_effect = TimeoutError
        self.assertEqual(await self.started(params, **private), 0)
        # A public channel needs no membership.
        self.assertEqual(await self.started({'channels': [CHANNEL]}), 1)
        body = json.loads(self.requests[-1].content)
        self.assertIsNone(body['activated_by'])
        self.slack.conversations_members.side_effect = self._members
        self.assertEqual(await self.started(params, **private), 1)
        # imbi-api refuses the run when another person activated it.
        body = json.loads(self.requests[-1].content)
        self.assertEqual(body['activated_by'], 'owner@example.com')

    async def test_a_failed_email_lookup(self) -> None:
        self.resolve.side_effect = TimeoutError
        self.assertEqual(await self.started({'channels': [CHANNEL]}), 1)
        self.assertEqual(
            await self.started({'users': ['someone@example.com']}), 0
        )

    async def test_the_attachment_of_another_bot(self) -> None:
        self.assertEqual(
            await self.started(
                {'users': ['B0123456789'], 'contains_text': ['disk full']},
                subtype='bot_message',
                user=None,
                bot_id='B0123456789',
                text='',
                attachments=[{'text': 'Disk full on db-1'}],
            ),
            1,
        )
        self.resolve.assert_not_awaited()

    async def test_a_reply_keeps_its_thread(self) -> None:
        await self.started({'pattern': '.'}, thread_ts='1600000000.000100')
        body = json.loads(self.requests[0].content)
        self.assertEqual(body['payload']['thread_ts'], '1600000000.000100')

    async def test_standalone_or_in_a_thread(self) -> None:
        reply = {'thread_ts': '1600000000.000100'}
        # Slack can set thread_ts on the first message of a thread.
        first = {'thread_ts': EVENT['ts']}
        for thread, changes, expected in (
            ('any', {}, 1),
            ('any', reply, 1),
            ('standalone', {}, 1),
            ('standalone', first, 1),
            ('standalone', reply, 0),
            ('in_thread', {}, 0),
            ('in_thread', first, 0),
            ('in_thread', reply, 1),
        ):
            with self.subTest(thread=thread, changes=changes):
                params = {'pattern': '.', 'thread': thread}
                self.assertEqual(
                    await self.started(params, **changes), expected
                )
                if expected:
                    body = json.loads(self.requests[-1].content)
                    self.assertIs(
                        body['payload']['in_thread'], changes is reply
                    )

    async def test_retries(self) -> None:
        for statuses, calls in (
            ([503, 202], 2),
            ([503, 503, 503], 3),
            ([409], 1),
            ([403], 1),
        ):
            with self.subTest(statuses=statuses):
                self.statuses = list(statuses)
                self.assertEqual(await self.started({'pattern': '.'}), calls)

    async def test_a_failure_is_only_logged(self) -> None:
        with mock.patch.object(
            workflow_triggers, 'rules', side_effect=RuntimeError
        ):
            with self.assertLogs(workflow_triggers.LOGGER, 'ERROR'):
                await self.started({'pattern': '.'})


class ReactionTests(DispatchBase):
    MESSAGE: typing.ClassVar[dict[str, typing.Any]] = {
        'type': 'message',
        'subtype': 'bot_message',
        'bot_id': 'B0123456789',
        'text': 'New RDP Report',
        'attachments': [{'text': 'Stored XSS'}],
        'ts': EVENT['ts'],
    }

    def setUp(self) -> None:
        super().setUp()
        self.slack.conversations_replies.return_value = {
            'messages': [self.MESSAGE]
        }

    async def reacted(
        self,
        params: dict[str, typing.Any] | None = None,
        channel: str = CHANNEL,
        **changes: typing.Any,
    ) -> int:
        self.rules = [
            # A message trigger never matches a reaction.
            rule(pattern='.'),
            workflow_triggers.Rule(
                'b-2',
                'reacted',
                'rdp',
                slack_reaction.Params.model_validate(
                    {'reactions': ['ticket'], **(params or {})}
                ),
                'owner@example.com',
            ),
        ]
        before = len(self.requests)
        await workflow_triggers.dispatch_reaction(
            self.slack,
            {
                'type': 'reaction_added',
                'user': 'U0123456789',
                'reaction': 'ticket',
                'item': {
                    'type': 'message',
                    'channel': channel,
                    'ts': EVENT['ts'],
                },
                **changes,
            },
            'UBOT',
        )
        return len(self.requests) - before

    def set_channel(self, **flags: bool) -> None:
        workflow_triggers.clear_cache()
        self.slack.conversations_info.return_value = {
            'channel': {'name': 'deploys', **flags}
        }

    async def test_a_match_starts_a_run_with_the_message(self) -> None:
        self.assertEqual(await self.reacted(), 1)
        [request] = self.requests
        self.assertEqual(
            request.url.path, '/organizations/acme/workflows/rdp/runs'
        )
        message = f'{CHANNEL}:{EVENT["ts"]}'
        self.assertEqual(request.headers['X-Imbi-Slack-Reaction'], message)
        self.assertNotIn('X-Imbi-Slack-Message', request.headers)
        self.assertEqual(request.headers['Idempotency-Key'], f'{message}:b-2')
        body = json.loads(request.content)
        self.assertEqual(body['actor'], 'ada@example.com')
        payload = body['payload']
        slack_reaction.Output.model_validate(payload)
        self.assertEqual(payload['message'], self.MESSAGE)
        self.assertEqual(payload['text'], 'New RDP Report\n\nStored XSS')
        self.assertEqual(payload['channel_name'], 'deploys')
        self.assertEqual(payload['sender'], 'bot')
        self.assertEqual(payload['user_name'], 'PagerDuty')
        self.assertIsNone(payload['user_email'])
        self.assertEqual(payload['thread_ts'], EVENT['ts'])
        self.assertEqual(payload['reaction'], 'ticket')
        self.assertEqual(payload['reactor'], 'U0123456789')
        self.assertEqual(payload['reactor_name'], 'Countess')
        self.assertEqual(payload['reactor_email'], 'ada@example.com')

    async def test_filters(self) -> None:
        for params, changes, expected in (
            ({}, {'reaction': 'eyes'}, 0),
            ({'reactions': ['+1']}, {'reaction': '+1::skin-tone-3'}, 1),
            ({'channels': ['deploys']}, {}, 1),
            ({'channels': ['other']}, {}, 0),
            ({'users': ['ada@example.com']}, {}, 1),
            # The sender of the message is not the reactor.
            ({'users': ['PagerDuty']}, {}, 0),
            ({'thread': 'standalone'}, {}, 1),
            ({'thread': 'in_thread'}, {}, 0),
            ({}, {'user': 'UBOT'}, 0),
            ({}, {'item': {'type': 'file', 'file': 'F1'}}, 0),
        ):
            with self.subTest(params=params, changes=changes):
                self.assertEqual(
                    await self.reacted(params, **changes), expected
                )

    async def test_no_lookup_for_another_emoji(self) -> None:
        await self.reacted(reaction='eyes')
        self.assertEqual(self.slack.mock_calls, [])

    async def test_a_reply_in_a_thread(self) -> None:
        self.slack.conversations_replies.return_value = {
            'messages': [{**self.MESSAGE, 'thread_ts': '1600000000.000100'}]
        }
        self.assertEqual(await self.reacted({'thread': 'standalone'}), 0)
        self.assertEqual(await self.reacted({'thread': 'in_thread'}), 1)
        payload = json.loads(self.requests[0].content)['payload']
        self.assertEqual(payload['thread_ts'], '1600000000.000100')
        self.assertTrue(payload['in_thread'])
        # Only the message with the reaction, not the first of the thread.
        self.slack.conversations_replies.assert_awaited_with(
            channel=CHANNEL,
            ts=EVENT['ts'],
            oldest=EVENT['ts'],
            latest=EVENT['ts'],
            inclusive=True,
        )

    async def test_a_message_that_cannot_start_a_run(self) -> None:
        for messages in (
            [],
            [{**self.MESSAGE, 'ts': '1600000000.000100'}],
            [{**self.MESSAGE, 'subtype': 'channel_join'}],
        ):
            with self.subTest(messages=messages):
                self.slack.conversations_replies.return_value = {
                    'messages': messages
                }
                self.assertEqual(await self.reacted(), 0)

    async def test_channel_types(self) -> None:
        named = {'channels': [PRIVATE]}
        for flags in ({'is_im': True}, {'is_mpim': True, 'is_private': True}):
            with self.subTest(flags=flags):
                self.set_channel(**flags)
                self.assertEqual(await self.reacted(named, PRIVATE), 0)
        self.set_channel(is_private=True)
        self.assertEqual(await self.reacted({}, PRIVATE), 0)
        self.assertEqual(await self.reacted(named, PRIVATE), 1)
        body = json.loads(self.requests[-1].content)
        self.assertEqual(body['activated_by'], 'owner@example.com')
        # The activator is not a member.
        self.set_channel(is_private=True)
        self.members = []
        self.assertEqual(await self.reacted(named, PRIVATE), 0)
        # Slack does not tell the type.
        self.set_channel()
        self.slack.conversations_info.side_effect = TimeoutError
        self.assertEqual(await self.reacted({'channels': [CHANNEL]}), 0)

    async def test_a_channel_that_becomes_private(self) -> None:
        named = {'channels': [CHANNEL]}
        self.members = []
        self.assertEqual(await self.reacted(named), 1)
        # The caches stay: the type must be read again.
        self.slack.conversations_info.return_value = {
            'channel': {'name': 'deploys', 'is_private': True}
        }
        self.assertEqual(await self.reacted(named), 0)

    async def test_a_failure_is_only_logged(self) -> None:
        self.slack.conversations_replies.side_effect = TimeoutError
        with self.assertLogs(workflow_triggers.LOGGER, 'ERROR'):
            self.assertEqual(await self.reacted(), 0)


class RulesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        workflow_triggers.clear_cache()
        self.addCleanup(workflow_triggers.clear_cache)
        self.load = mock.AsyncMock(return_value=[rule(pattern='a')])
        patcher = mock.patch.object(workflow_triggers, '_load', self.load)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_the_rules_are_kept(self) -> None:
        await workflow_triggers.rules()
        self.assertEqual(len(await workflow_triggers.rules()), 1)
        self.load.assert_awaited_once()

    async def test_a_failed_read_keeps_the_last_rules(self) -> None:
        await workflow_triggers.rules()
        self.load.side_effect = OSError
        with (
            mock.patch.object(workflow_triggers, '_expires_at', 0.0),
            self.assertLogs(workflow_triggers.LOGGER, 'ERROR'),
        ):
            self.assertEqual(len(await workflow_triggers.rules()), 1)


class LoadTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_rule_that_is_not_valid_is_skipped(self) -> None:
        row = {
            'binding': 'b',
            'node_id': 'n',
            'slug': 's',
            'activated_by': 'owner@example.com',
        }
        cursor = mock.AsyncMock()
        cursor.fetchall.return_value = [
            {**row, 'type': 'slack_message', 'params': {}},
            {**row, 'type': 'slack_message', 'params': {'pattern': 'a'}},
            {
                **row,
                'type': 'slack_reaction',
                'params': {'reactions': ['ticket']},
            },
        ]
        conn = mock.Mock()
        conn.cursor.return_value = contextlib.nullcontext(cursor)
        db = mock.Mock()
        db.pool.connection.return_value = contextlib.nullcontext(conn)
        with (
            mock.patch.object(identity, 'get_graph', return_value=db),
            mock.patch.object(identity, 'workspace_org_id', return_value='o'),
        ):
            found, reaction = await workflow_triggers._load()
        self.assertEqual(found.params.pattern, 'a')
        self.assertEqual(reaction.params.reactions, ['ticket'])
        self.assertEqual(cursor.execute.await_args.args[1][0], 'o')

    async def test_a_workspace_without_an_organization(self) -> None:
        with mock.patch.object(
            identity, 'workspace_org_id', return_value=None
        ):
            self.assertEqual(await workflow_triggers._load(), [])


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_message_of_another_bot_reaches_the_triggers(self) -> None:
        app = slack_handler._build_app('xoxb-test')
        listener = next(
            found.ack_function
            for found in app._async_listeners
            if found.ack_function.__name__ == '_on_message'
        )
        event = {**EVENT, 'bot_id': 'B1', 'subtype': 'bot_message'}
        client = mock.Mock()
        with mock.patch.object(workflow_triggers, 'dispatch') as dispatch:
            await listener(event=event, client=client)
        dispatch.assert_awaited_once_with(client, event, '', '')

    async def test_a_reaction_reaches_the_triggers(self) -> None:
        app = slack_handler._build_app('xoxb-test')
        listener = next(
            found.ack_function
            for found in app._async_listeners
            if found.ack_function.__name__ == '_on_reaction'
        )
        event = {'type': 'reaction_added'}
        client = mock.Mock()
        with mock.patch.object(
            workflow_triggers, 'dispatch_reaction'
        ) as dispatch:
            await listener(event=event, client=client)
        dispatch.assert_awaited_once_with(client, event, '')

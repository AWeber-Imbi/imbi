import typing
from unittest import mock

import httpx
import orjson
from slack_sdk import errors

from apps.slackbot.tests import helpers
from imbi.slackbot import code_channels, identity

USER = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')


class FakeSlack:
    def __init__(self, fail: dict[str, str] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, typing.Any]]] = []
        self.fail = fail or {}

    def _call(self, name: str, body: dict[str, typing.Any]) -> None:
        self.calls.append((name, body))
        if name in self.fail:
            error = self.fail[name]
            raise errors.SlackApiError(error, {'error': error})

    async def api_call(self, name, json):
        self._call(name, json)
        return {'ok': True, 'channel_id': 'C9'}

    async def chat_postMessage(self, **kw):
        self._call('chat.postMessage', kw)
        return {'ts': '1.0'}

    async def conversations_info(self, channel):
        kind = 'channel' if channel == 'C2' else 'agent_channel'
        return {
            'channel': {
                'properties': {'record_channel': {'record_type': kind}}
            }
        }

    async def reactions_add(self, **kw):
        self._call('reactions.add', kw)

    async def chat_postEphemeral(self, **kw):
        self._call('chat.postEphemeral', kw)

    async def conversations_invite(self, **kw):
        self._call('conversations.invite', kw)

    async def users_lookupByEmail(self, email):
        return {'user': {'id': 'U1'}}

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


class FakeValkey:
    def __init__(self) -> None:
        self.values: dict[str, typing.Any] = {}

    async def set(self, key, value):
        self.values[key] = value

    async def delete(self, key):
        self.values.pop(key, None)

    async def eval(self, script, numkeys, key, ticket_id):
        # The compare-and-delete of slack_threads.drop_channel.
        raw = self.values.get(key)
        if raw and orjson.loads(raw)['ticket_id'] == ticket_id:
            del self.values[key]

    async def get(self, key):
        return self.values.get(key)


def event(type_: str, **kw: typing.Any) -> dict[str, typing.Any]:
    return {
        'type': type_,
        'actor_kind': 'agent',
        'actor_id': 'sa',
        'channel': 'harness',
        'payload': {},
        **kw,
    }


def entry(*events: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {
        'channel_id': 'C1',
        'organization_id': 'org-1',
        'short_id': 'T-7',
        'ticket': {'title': 'Fix it', 'status': 'in_progress'},
        'events': list(events),
    }


class ValkeyTestCase(helpers.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.valkey = FakeValkey()
        patcher = mock.patch.object(
            code_channels.valkey, 'get_client', return_value=self.valkey
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        code_channels._kinds.clear()


class NameTests(helpers.TestCase):
    def test_channel_name(self) -> None:
        self.assertEqual(
            code_channels.channel_name('T-1234', 'Fix the Login (again)!'),
            't-1234-fix-the-login-again',
        )

    def test_long_name_is_cut(self) -> None:
        name = code_channels.channel_name('T-1', 'word ' * 40)
        self.assertLessEqual(len(name), 80)
        self.assertFalse(name.endswith('-'))


class PostTests(ValkeyTestCase):
    def setUp(self) -> None:
        super().setUp()
        for patcher in (
            mock.patch.object(
                identity,
                'workspace_org_id',
                new=mock.AsyncMock(return_value='org-1'),
            ),
            mock.patch.object(
                identity,
                'workspace_org_slug',
                new=mock.AsyncMock(return_value='acme'),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_turns_are_posted_and_the_status_is_set(self) -> None:
        slack = FakeSlack()
        await code_channels.post(
            slack,
            entry(
                event('session.opened'),
                event(
                    'turn',
                    actor_kind='human',
                    actor_id='ada@example.com',
                    channel='web',
                    payload={'body': 'Go.'},
                ),
                event('turn', payload={'body': 'Done.'}),
                event('session.closed'),
            ),
        )
        posts = [
            b['markdown_text']
            for n, b in slack.calls
            if n == 'chat.postMessage'
        ]
        self.assertEqual(posts, ['**ada@example.com**: Go.', 'Done.'])
        self.assertEqual(
            slack.calls[-1],
            (
                'agents.sessions.setStatus',
                {'channel_id': 'C1', 'status': 'active'},
            ),
        )

    async def test_a_request_suspends(self) -> None:
        slack = FakeSlack()
        await code_channels.post(slack, entry(event('request.opened')))
        self.assertEqual(
            slack.calls,
            [
                (
                    'agents.sessions.setStatus',
                    {'channel_id': 'C1', 'status': 'suspended'},
                )
            ],
        )

    async def test_close_archives(self) -> None:
        slack = FakeSlack()
        closed = event(
            'state.changed', payload={'from': 'in_progress', 'to': 'closed'}
        )
        await code_channels.post(slack, entry(closed, event('turn')))
        self.assertEqual(
            slack.names(),
            [
                'chat.postMessage',
                'agents.sessions.setStatus',
                'agents.conversations.archive',
            ],
        )
        self.assertEqual(slack.calls[1][1]['status'], 'closed')

    async def test_connected_posts_the_ticket_link(self) -> None:
        slack = FakeSlack()
        with mock.patch.object(
            code_channels.handoffs.links,
            'ticket_url',
            return_value='https://imbi.example.com/tickets/acme/T-7',
        ):
            await code_channels.post(
                slack, entry(event('slack_channel.connected'))
            )
        self.assertEqual(
            slack.calls[0][1]['markdown_text'],
            '**[T-7](https://imbi.example.com/tickets/acme/T-7)** · Fix it',
        )

    async def test_a_channel_that_is_not_a_code_channel_is_skipped(
        self,
    ) -> None:
        slack = FakeSlack()
        await code_channels.post(
            slack,
            {
                **entry(event('turn', payload={'body': 'x'})),
                'channel_id': 'C2',
            },
        )
        self.assertEqual(slack.names(), [])

    async def test_connected_sets_the_context_bar(self) -> None:
        slack = FakeSlack()
        with mock.patch.object(
            code_channels.links, 'ticket_url', return_value='https://i/T-7'
        ):
            await code_channels.post(
                slack, entry(event('slack_channel.connected'))
            )
        name, body = slack.calls[-1]
        self.assertEqual(name, 'agents.conversations.setProperties')
        items = body['code_channel']['context_bar_items']
        self.assertEqual(
            items[0],
            {
                'key': 'ticket',
                'label': 'T-7',
                'icon': 'link',
                'url': 'https://i/T-7',
            },
        )
        self.assertEqual(items[1]['label'], 'Status: in_progress')
        self.assertEqual(items[2]['label'], 'Assignee: Agent')

    async def test_the_context_bar_names_the_agent(self) -> None:
        slack = FakeSlack()
        value = entry(event('assignee.changed'))
        value['ticket'] |= {'assignee_kind': 'agent', 'agent_name': 'Fixer'}
        await code_channels.post(slack, value)
        items = slack.calls[-1][1]['code_channel']['context_bar_items']
        self.assertEqual(items[2]['label'], 'Assignee: Fixer')

    async def test_a_pull_request_link_is_a_view(self) -> None:
        slack = FakeSlack()
        url = 'https://github.com/acme/app/pull/12'
        other = event('link.added', payload={'url': 'https://example.com'})
        pr = event('link.added', payload={'url': url})
        await code_channels.post(slack, entry(other, pr))
        views = [
            b for n, b in slack.calls if n == 'agents.conversations.setView'
        ]
        self.assertEqual(
            views,
            [
                {
                    'channel_id': 'C1',
                    'type': 'pull_request',
                    'view_key': url,
                    'pr_url': url,
                }
            ],
        )

    async def test_a_refused_view_does_not_stop_the_post(self) -> None:
        slack = FakeSlack({'agents.conversations.setView': 'invalid_pr_url'})
        pr = event(
            'link.added', payload={'url': 'https://github.com/a/b/pull/1'}
        )
        await code_channels.post(
            slack, entry(pr, event('turn', payload={'body': 'x'}))
        )
        self.assertEqual(slack.names()[-1], 'chat.postMessage')

    async def test_a_rate_limit_before_a_post_is_tried_again(self) -> None:
        slack = FakeSlack({'chat.postMessage': 'ratelimited'})
        with self.assertRaises(code_channels.streams.Retry):
            await code_channels.post(
                slack, entry(event('turn', payload={'body': 'x'}))
            )

    async def test_another_organization_is_skipped(self) -> None:
        slack = FakeSlack()
        await code_channels.post(
            slack, {**entry(event('turn')), 'organization_id': 'org-2'}
        )
        self.assertEqual(slack.calls, [])

    async def test_a_gone_channel_is_dropped(self) -> None:
        slack = FakeSlack({'chat.postMessage': 'is_archived'})
        await code_channels.post(
            slack, entry(event('turn', payload={'body': 'x'}))
        )
        self.assertEqual(slack.names(), ['chat.postMessage'])


class CreateTests(ValkeyTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.requests: list[httpx.Request] = []
        self.ticket: dict[str, typing.Any] = {
            'short_id': 'T-7',
            'title': 'Fix it',
            'slack_channel_id': None,
        }

        self.me: dict[str, typing.Any] = {
            'organizations': [
                {'organization_slug': 'acme', 'permissions': ['ticket:manage']}
            ]
        }

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/users/me':
                return httpx.Response(200, json=self.me)
            self.requests.append(request)
            return httpx.Response(200, json=self.ticket)

        transport = httpx.MockTransport(handler)
        patcher = mock.patch.object(
            identity,
            'api_client',
            side_effect=lambda _user: httpx.AsyncClient(
                transport=transport, base_url='http://api'
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_create_makes_invites_and_connects(self) -> None:
        slack = FakeSlack()
        channel = await code_channels.create(slack, USER, 'U1', 'T-7')
        self.assertEqual(channel, 'C9')
        self.assertEqual(
            slack.calls[0],
            (
                'agents.conversations.create',
                {
                    'name': 't-7-fix-it',
                    'session_id': 'org-1:T-7',
                    'is_private': True,
                },
            ),
        )
        self.assertEqual(
            slack.calls[1],
            ('conversations.invite', {'channel': 'C9', 'users': 'U1'}),
        )
        put = self.requests[-1]
        self.assertEqual(put.method, 'PUT')
        self.assertEqual(
            put.url.path, '/organizations/acme/tickets/T-7/slack-channel'
        )
        self.assertEqual(put.read(), b'{"channel_id":"C9"}')

    async def test_a_ticket_with_a_channel_invites_only(self) -> None:
        self.ticket['slack_channel_id'] = 'C5'
        slack = FakeSlack()
        channel = await code_channels.create(slack, USER, 'U1', 'T-7')
        self.assertEqual(channel, 'C5')
        self.assertEqual(slack.names(), ['conversations.invite'])

    async def test_the_tool_makes_the_channel_from_the_message(
        self,
    ) -> None:
        slack = FakeSlack()
        text, is_error = await code_channels.run_tool(
            slack, USER, 'U1', ('C0', '1.5'), {'short_id': 't-7'}
        )
        self.assertEqual(
            (text, is_error), ('The code channel of T-7 is <#C9>.', False)
        )
        body = slack.calls[0][1]
        self.assertEqual(body['origin_channel_id'], 'C0')
        self.assertEqual(body['origin_message_ts'], '1.5')

    async def test_a_tool_refusal_is_an_error_result(self) -> None:
        slack = FakeSlack({'agents.conversations.create': 'name_taken'})
        text, is_error = await code_channels.run_tool(
            slack, USER, 'U1', ('C0', '1.5'), {'short_id': 'T-7'}
        )
        self.assertTrue(is_error)
        self.assertIn('name_taken', text)

    async def test_without_ticket_manage_nothing_is_made(self) -> None:
        self.ticket['slack_channel_id'] = 'C5'
        self.me['organizations'][0]['permissions'] = ['ticket:read']
        slack = FakeSlack()
        with self.assertRaisesRegex(
            code_channels.CreateError, 'ticket:manage'
        ):
            await code_channels.create(slack, USER, 'U1', 'T-7')
        self.assertEqual(slack.calls, [])

    async def test_a_refused_connect_archives_the_channel(self) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/users/me':
                return httpx.Response(200, json=self.me)
            if request.method == 'PUT':
                return httpx.Response(409, json={'detail': 'closed'})
            return httpx.Response(200, json=self.ticket)

        transport = httpx.MockTransport(refuse)
        identity.api_client.side_effect = lambda _user: httpx.AsyncClient(
            transport=transport, base_url='http://api'
        )
        slack = FakeSlack()
        with self.assertRaises(code_channels.CreateError):
            await code_channels.create(slack, USER, 'U1', 'T-7')
        self.assertEqual(
            slack.calls[-1],
            ('agents.conversations.archive', {'channel_id': 'C9'}),
        )

    async def test_an_unanswered_connect_keeps_the_channel(self) -> None:
        def unavailable(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/users/me':
                return httpx.Response(200, json=self.me)
            if request.method == 'PUT':
                return httpx.Response(503, json={'detail': 'later'})
            return httpx.Response(200, json=self.ticket)

        transport = httpx.MockTransport(unavailable)
        identity.api_client.side_effect = lambda _user: httpx.AsyncClient(
            transport=transport, base_url='http://api'
        )
        slack = FakeSlack()
        with self.assertRaises(code_channels.CreateError):
            await code_channels.create(slack, USER, 'U1', 'T-7')
        self.assertNotIn('agents.conversations.archive', slack.names())

    async def test_a_slack_refusal_is_a_create_error(self) -> None:
        slack = FakeSlack({'agents.conversations.create': 'name_taken'})
        with self.assertRaisesRegex(code_channels.CreateError, 'name_taken'):
            await code_channels.create(slack, USER, 'U1', 'T-7')

    async def test_start_tells_the_person(self) -> None:
        slack = FakeSlack()
        with mock.patch.object(
            identity, 'resolve', new=mock.AsyncMock(return_value=USER)
        ):
            await code_channels.start(
                slack,
                {'code_channel': True, 'short_id': 'T-7', 'email': USER.email},
            )
        self.assertEqual(
            slack.calls[-1],
            (
                'chat.postMessage',
                {'channel': 'U1', 'text': 'The code channel of T-7 is <#C9>.'},
            ),
        )


class InboundTests(ValkeyTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.requests: list[httpx.Request] = []
        self.status = 200

        self.detail: typing.Any = None

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(self.status, json={'detail': self.detail})

        transport = httpx.MockTransport(handler)
        for patcher in (
            mock.patch.object(
                identity,
                'api_client',
                side_effect=lambda _user: httpx.AsyncClient(
                    transport=transport, base_url='http://api'
                ),
            ),
            mock.patch.object(
                identity, 'resolve', new=mock.AsyncMock(return_value=USER)
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        await code_channels.slack_threads.put_channel(
            self.valkey,
            'C9',
            code_channels.slack_threads.TicketChannel('id-7', 'T-7', 'org-1'),
        )
        self.slack = FakeSlack()

    def message(self) -> dict[str, typing.Any]:
        return {'channel': 'C9', 'user': 'U1', 'ts': '5.0', 'text': 'Go.'}

    async def test_another_channel_is_not_a_reply(self) -> None:
        self.assertFalse(
            await code_channels.reply(
                self.slack, {**self.message(), 'channel': 'C1'}
            )
        )
        self.assertEqual(self.requests, [])

    async def test_a_message_is_a_reply_as_the_user(self) -> None:
        self.assertTrue(await code_channels.reply(self.slack, self.message()))
        (request,) = self.requests
        self.assertEqual(
            request.url.path, '/organizations/acme/tickets/T-7/reply'
        )
        self.assertEqual(
            request.read(), b'{"body":"Go.","slack_channel_id":"C9"}'
        )
        self.assertEqual(self.slack.names(), ['reactions.add'])

    async def test_a_refusal_is_shown_to_the_user(self) -> None:
        self.status = 409
        await code_channels.reply(self.slack, self.message())
        self.assertEqual(
            self.slack.calls,
            [
                (
                    'chat.postEphemeral',
                    {
                        'channel': 'C9',
                        'user': 'U1',
                        'text': 'T-7 is closed or gone. Use Imbi.',
                    },
                )
            ],
        )

    async def test_a_stale_route_is_dropped(self) -> None:
        self.status = 409
        self.detail = {
            'error': 'slack_channel_not_connected',
            'message': 'This Slack channel is not the code channel of T-7',
        }
        await code_channels.reply(self.slack, self.message())
        self.assertIsNone(
            await code_channels.slack_threads.find_channel(self.valkey, 'C9')
        )

    async def test_the_route_of_a_newer_ticket_stays(self) -> None:
        self.status = 409
        self.detail = {
            'message': 'This Slack channel is not the code channel of T-7'
        }
        newer = code_channels.slack_threads.TicketChannel(
            'id-8', 'T-8', 'org-1'
        )

        async def refuse_after_reconnect(*_args: typing.Any) -> str:
            # T-8 takes the channel between the lookup and the cleanup.
            await code_channels.slack_threads.put_channel(
                self.valkey, 'C9', newer
            )
            return (
                'This Slack channel is not the code channel of T-7. Use Imbi.'
            )

        with mock.patch.object(
            code_channels.handoffs, 'act', side_effect=refuse_after_reconnect
        ):
            await code_channels.reply(self.slack, self.message())
        self.assertEqual(
            await code_channels.slack_threads.find_channel(self.valkey, 'C9'),
            newer,
        )

    async def test_stop_pauses(self) -> None:
        await code_channels.stopped(
            self.slack, {'channel': 'C9', 'user': 'U1'}
        )
        (request,) = self.requests
        self.assertEqual(
            request.url.path, '/organizations/acme/tickets/T-7/pause'
        )

    async def test_a_reply_from_the_channel_is_not_posted_again(self) -> None:
        turn = event(
            'turn',
            actor_kind='human',
            channel='slack',
            payload={'body': 'Hi.', 'slack_channel_id': 'C1'},
        )
        with mock.patch.object(
            identity,
            'workspace_org_id',
            new=mock.AsyncMock(return_value='org-1'),
        ):
            await code_channels.post(self.slack, entry(turn))
        self.assertEqual(self.slack.calls, [])

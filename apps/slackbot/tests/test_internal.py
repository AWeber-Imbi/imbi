import asyncio
import typing
import uuid
from collections import abc
from unittest import mock

import fastapi
import httpx
from slack_sdk import errors
from valkey import asyncio as valkey_asyncio

import imbi.slackbot.app
from apps.slackbot.tests import helpers
from imbi.common import settings as imbi_settings
from imbi.common import slack_messages, slack_threads
from imbi.common.auth import core
from imbi.slackbot import internal

CHANNEL = 'C0123456789'
DM = 'D0123456789'
TS = '1700000000.000100'
PERMALINK = 'https://example.slack.com/archives/x'


def refused(code: str) -> errors.SlackApiError:
    return errors.SlackApiError(code, {'ok': False, 'error': code})


def raw_status(status: int) -> errors.SlackApiError:
    response = mock.Mock(status_code=status)
    response.get.return_value = None
    return errors.SlackApiError('failed', response)


class InternalTestCase(helpers.TestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        internal._client.cache_clear()
        self.addCleanup(internal._client.cache_clear)
        self.service = mock.Mock(enabled=True, slack_bot_token='xoxb-test')
        self.slack = mock.Mock()
        self.slack.chat_postMessage = mock.AsyncMock(
            return_value={'ok': True, 'channel': CHANNEL, 'ts': TS}
        )
        self.slack.chat_getPermalink = mock.AsyncMock(
            return_value={'ok': True, 'permalink': PERMALINK}
        )
        self.slack.files_upload_v2 = mock.AsyncMock(return_value={'ok': True})
        for patcher in (
            mock.patch.object(
                internal.settings,
                'get_slackbot_settings',
                side_effect=lambda: self.service,
            ),
            mock.patch.object(
                internal.async_client,
                'AsyncWebClient',
                return_value=self.slack,
            ),
        ):
            patched = patcher.start()
            self.addCleanup(patcher.stop)
        self.client_class = patched
        app = fastapi.FastAPI()
        app.include_router(internal.router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url='http://slackbot',
            headers={
                'Authorization': f'Bearer {core.create_slackbot_token()}'
            },
        )
        self.addAsyncCleanup(self.client.aclose)

    async def _post(self, **body: typing.Any) -> httpx.Response:
        return await self.client.post(
            slack_messages.POST_PATH,
            json={'channel': CHANNEL, 'text': 'Hi', **body},
        )

    async def _resolve(self, **body: typing.Any) -> httpx.Response:
        return await self.client.post(
            slack_messages.RESOLVE_PATH, json={'text': 'Hi', **body}
        )

    def _slack_user(self, **user: typing.Any) -> None:
        self.slack.users_lookupByEmail = mock.AsyncMock(
            return_value={'ok': True, 'user': {'id': 'U1', **user}}
        )
        self.slack.conversations_open = mock.AsyncMock(
            return_value={'ok': True, 'channel': {'id': DM}}
        )

    def _mentioned(self, **users: typing.Any) -> None:
        """Look up each email of ``users``: a user, or the code of a Slack
        refusal. Any other email has no Slack user."""

        async def lookup(email: str) -> dict[str, typing.Any]:
            user = users.get(email, 'users_not_found')
            if isinstance(user, str):
                raise refused(user)
            return {'ok': True, 'user': user}

        self.slack.users_lookupByEmail = mock.AsyncMock(side_effect=lookup)

    async def _real_valkey(self) -> typing.Any:
        client = valkey_asyncio.Valkey.from_url(
            str(imbi_settings.Valkey().url)
        )
        self.addAsyncCleanup(client.aclose)
        patcher = mock.patch.object(
            internal.valkey, 'get_client', return_value=client
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return client

    def _forget(self, client: typing.Any, *keys: str) -> None:
        async def forget() -> None:
            await client.delete(*keys)

        self.addAsyncCleanup(forget)

    def _assert_error(
        self, response: httpx.Response, status: int, detail: typing.Any
    ) -> None:
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()['detail'], detail)


class AuthTests(InternalTestCase):
    def test_app_has_the_routes(self) -> None:
        paths = {
            getattr(route, 'path', None)
            for route in imbi.slackbot.app.create_app().routes
        }
        self.assertIn(slack_messages.POST_PATH, paths)
        self.assertIn(slack_messages.RESOLVE_PATH, paths)

    async def test_no_token(self) -> None:
        del self.client.headers['Authorization']
        for path in (slack_messages.POST_PATH, slack_messages.RESOLVE_PATH):
            response = await self.client.post(
                path, json={'channel': CHANNEL, 'text': 'Hi'}
            )
            self.assertEqual(response.status_code, 401, response.text)
        self.slack.chat_postMessage.assert_not_awaited()

    async def test_access_token_is_refused(self) -> None:
        self.client.headers['Authorization'] = (
            f'Bearer {core.create_access_token("ada")}'
        )
        response = await self._post()
        self.assertEqual(response.status_code, 401, response.text)
        self.slack.chat_postMessage.assert_not_awaited()

    async def test_not_configured(self) -> None:
        for service in (
            mock.Mock(enabled=True, slack_bot_token=''),
            mock.Mock(enabled=False, slack_bot_token='xoxb-test'),
        ):
            self.service = service
            self._assert_error(
                await self._post(), 503, {'error': 'slack_not_configured'}
            )
            self._assert_error(
                await self._resolve(), 503, {'error': 'slack_not_configured'}
            )
        self.slack.chat_postMessage.assert_not_awaited()


class PostTests(InternalTestCase):
    async def test_posts(self) -> None:
        response = await self._post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'channel': CHANNEL,
                'ts': TS,
                'permalink': PERMALINK,
                'error': None,
            },
        )
        self.client_class.assert_called_once_with(
            token='xoxb-test', timeout=20, retry_handlers=[]
        )
        self.slack.chat_postMessage.assert_awaited_once_with(
            channel=CHANNEL,
            thread_ts=None,
            markdown_text='Hi',
            unfurl_links=False,
            unfurl_media=False,
        )
        self.slack.chat_getPermalink.assert_awaited_once_with(
            channel=CHANNEL, message_ts=TS
        )
        # The client is made once.
        await self._post()
        self.client_class.assert_called_once()

    async def test_thread_ts_posts_a_reply(self) -> None:
        response = await self._post(thread_ts='1.0')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            self.slack.chat_postMessage.await_args.kwargs['thread_ts'], '1.0'
        )

    async def test_permalink_failure_is_not_fatal(self) -> None:
        for error in (refused('ratelimited'), TimeoutError()):
            self.slack.chat_getPermalink.side_effect = error
            response = await self._post()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['ts'], TS)
            self.assertIsNone(response.json()['permalink'])

    async def test_slack_error_is_the_result(self) -> None:
        self.slack.chat_postMessage.side_effect = refused('not_in_channel')
        response = await self._post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'channel': CHANNEL,
                'ts': None,
                'permalink': None,
                'error': 'not_in_channel',
            },
        )

    async def test_unknown_outcome_is_502(self) -> None:
        """Slack may have posted: a transport error, an ambiguous error,
        a 5xx, or a body that is not JSON."""
        for error in (
            TimeoutError(),
            refused('internal_error'),
            raw_status(503),
            errors.SlackApiError('failed', object()),
        ):
            with self.subTest(error=error):
                self.slack.chat_postMessage.side_effect = error
                self._assert_error(
                    await self._post(), 502, {'error': 'slack_unreachable'}
                )

    async def test_rate_limit_is_429(self) -> None:
        for error in (refused('ratelimited'), raw_status(429)):
            with self.subTest(error=error):
                self.slack.chat_postMessage.side_effect = error
                self._assert_error(
                    await self._post(), 429, {'error': 'slack_ratelimited'}
                )

    async def test_failed_later_part_is_502(self) -> None:
        """A failure after the first part was posted is a 502: a retry
        would post the first part again."""
        self.slack.chat_postMessage.side_effect = [
            {'ok': True, 'channel': CHANNEL, 'ts': '1.1'},
            refused('not_in_channel'),
        ]
        paragraph = 'x' * 7000
        response = await self._post(text=f'{paragraph}\n\n{paragraph}')
        self._assert_error(response, 502, {'error': 'slack_unreachable'})
        self.assertEqual(self.slack.chat_postMessage.await_count, 2)
        # The later part goes in the thread of the first one.
        self.assertEqual(
            self.slack.chat_postMessage.await_args.kwargs['thread_ts'], '1.1'
        )

    async def test_block_over_the_limit_is_a_file(self) -> None:
        text = '```\n' + 'x' * 13000 + '\n```'
        response = await self._post(text=text)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {'channel': CHANNEL, 'ts': None, 'permalink': None, 'error': None},
        )
        self.slack.chat_postMessage.assert_not_awaited()
        self.slack.files_upload_v2.assert_awaited_once_with(
            channel=CHANNEL,
            thread_ts=None,
            content=text,
            filename='message.md',
            title='Message',
        )

    async def test_ticket_thread_is_kept(self) -> None:
        client = await self._real_valkey()
        ticket_id = str(uuid.uuid4())
        ticket = {'ticket_id': ticket_id, 'short_id': 'T-1', 'org_id': 'o'}
        key = f'{slack_threads.PREFIX}:{ticket_id}:ada@example.com'
        thread_key = f'{slack_threads.PREFIX}:dm:{DM}:{TS}'
        self._forget(client, key, thread_key)
        response = await self._post(
            channel=DM, ticket=ticket, user='Ada@example.com'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            await slack_threads.get(client, ticket_id, 'ada@example.com'),
            slack_threads.Thread(DM, TS),
        )
        self.assertEqual(
            await slack_threads.find(client, DM, TS),
            slack_threads.TicketThread(
                ticket_id, 'T-1', 'ada@example.com', 'o'
            ),
        )

    async def _ticket_post(
        self, **body: typing.Any
    ) -> tuple[httpx.Response, typing.Any, str]:
        """Post a direct message of a ticket and return the response,
        the Valkey client, and the ticket id."""
        client = await self._real_valkey()
        ticket_id = str(uuid.uuid4())
        self._forget(
            client,
            f'{slack_threads.PREFIX}:{ticket_id}:ada@example.com',
            f'{slack_threads.PREFIX}:dm:{DM}:{TS}',
            f'{slack_threads.PREFIX}:dm:{DM}:1.0',
        )
        response = await self._post(
            channel=DM,
            ticket={'ticket_id': ticket_id, 'short_id': 'T-1', 'org_id': 'o'},
            user='ada@example.com',
            **body,
        )
        return response, client, ticket_id

    async def test_failed_later_part_keeps_the_ticket_thread(self) -> None:
        """Slack has the first part: a reply to it is in the ticket."""
        self.slack.chat_postMessage.side_effect = [
            {'ok': True, 'channel': DM, 'ts': TS},
            TimeoutError(),
        ]
        paragraph = 'x' * 7000
        response, client, ticket_id = await self._ticket_post(
            text=f'{paragraph}\n\n{paragraph}'
        )
        self._assert_error(response, 502, {'error': 'slack_unreachable'})
        self.assertEqual(
            await slack_threads.get(client, ticket_id, 'ada@example.com'),
            slack_threads.Thread(DM, TS),
        )

    async def test_file_reply_keeps_the_ticket_thread(self) -> None:
        response, client, ticket_id = await self._ticket_post(
            text='```\n' + 'x' * 13000 + '\n```', thread_ts='1.0'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['ts'])
        self.assertEqual(
            await slack_threads.get(client, ticket_id, 'ada@example.com'),
            slack_threads.Thread(DM, '1.0'),
        )

    async def test_slow_send_is_502(self) -> None:
        async def slow(**_: typing.Any) -> dict[str, typing.Any]:
            await asyncio.sleep(1)
            return {'ok': True, 'ts': TS}

        self.slack.chat_postMessage.side_effect = slow
        with mock.patch.object(internal, '_SEND_TIMEOUT', 0.01):
            response = await self._post()
        self._assert_error(response, 502, {'error': 'slack_unreachable'})

    async def test_valkey_failure_does_not_fail_the_post(self) -> None:
        broken = mock.Mock()
        broken.pipeline.side_effect = ConnectionError
        with mock.patch.object(
            internal.valkey, 'get_client', return_value=broken
        ):
            response = await self._post(
                ticket={'ticket_id': 't', 'short_id': 'T-1', 'org_id': 'o'},
                user='ada@example.com',
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['ts'], TS)


class ResolveTests(InternalTestCase):
    async def test_text_without_mentions(self) -> None:
        response = await self._resolve()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {'text': 'Hi', 'channel': None, 'thread_ts': None},
        )

    async def test_user_gets_a_direct_channel(self) -> None:
        self._slack_user()
        response = await self._resolve(user='ada@example.com')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['channel'], DM)
        self.slack.users_lookupByEmail.assert_awaited_once_with(
            email='ada@example.com'
        )
        self.slack.conversations_open.assert_awaited_once_with(users='U1')

    async def test_no_slack_user(self) -> None:
        self._slack_user()
        self.slack.users_lookupByEmail.side_effect = refused('users_not_found')
        response = await self._resolve(user='ada@example.com')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['channel'])
        self.slack.conversations_open.assert_not_awaited()

    async def test_bot_user_has_no_channel(self) -> None:
        for flags in ({'is_bot': True}, {'deleted': True}):
            self._slack_user(**flags)
            response = await self._resolve(user='ada@example.com')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIsNone(response.json()['channel'])
            self.slack.conversations_open.assert_not_awaited()

    async def test_failed_user_lookup_is_503(self) -> None:
        self._slack_user()
        for error in (TimeoutError(), refused('missing_scope')):
            with self.subTest(error=error):
                self.slack.users_lookupByEmail.side_effect = error
                self._assert_error(
                    await self._resolve(user='ada@example.com'),
                    503,
                    {'error': 'slack_lookup_failed', 'retry': True},
                )
        self.slack.users_lookupByEmail.side_effect = None
        self.slack.conversations_open.side_effect = TimeoutError()
        self._assert_error(
            await self._resolve(user='ada@example.com'),
            503,
            {'error': 'slack_lookup_failed', 'retry': True},
        )

    async def test_user_message_mentions_become_slack_mentions(self) -> None:
        self._slack_user()
        user_ids = {'ada@example.com': 'U1', 'bob@example.com': 'U2'}
        self.slack.users_lookupByEmail.side_effect = lambda email: {
            'ok': True,
            'user': {'id': user_ids[email]},
        }
        response = await self._resolve(
            text='Review <@bob@example.com>', user='ada@example.com'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {'text': 'Review <@U2>', 'channel': DM, 'thread_ts': None},
        )
        self.slack.conversations_open.assert_awaited_once_with(users='U1')

    async def test_email_mentions_become_slack_mentions(self) -> None:
        self._mentioned(
            **{
                'ada@example.com': {'id': 'U1'},
                'bot@example.com': {'id': 'U2', 'is_bot': True},
                'gone@example.com': {'id': 'U3', 'deleted': True},
                'scope@example.com': 'missing_scope',
            }
        )
        response = await self._resolve(
            text='<@ada@example.com> <@bot@example.com> <@gone@example.com>'
            ' <@scope@example.com> <@nobody@example.com> <@ada@example.com>'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.slack.users_lookupByEmail.await_count, 5)
        self.assertEqual(
            response.json()['text'],
            '<@U1> bot@example.com gone@example.com scope@example.com'
            ' nobody@example.com <@U1>',
        )

    async def test_escaped_email_mention_is_looked_up_unescaped(
        self,
    ) -> None:
        self._mentioned(**{'a_b@example.com': {'id': 'U1'}})
        response = await self._resolve(
            text='<@a\\_b@example.com> <@c\\_d@example.com>'
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['text'], '<@U1> c\\_d@example.com')

    async def test_failed_mention_lookup_is_503(self) -> None:
        for error in (TimeoutError(), refused('internal_error')):
            with self.subTest(error=error):
                self.slack.users_lookupByEmail = mock.AsyncMock(
                    side_effect=error
                )
                self._assert_error(
                    await self._resolve(text='<@ada@example.com>'),
                    503,
                    {'error': 'slack_lookup_failed', 'retry': True},
                )

    async def test_rate_limited_mention_lookup_is_429(self) -> None:
        self.slack.users_lookupByEmail = mock.AsyncMock(
            side_effect=refused('ratelimited')
        )
        self._assert_error(
            await self._resolve(text='<@ada@example.com>'),
            429,
            {'error': 'slack_ratelimited'},
        )

    async def test_ticket_thread_is_reused(self) -> None:
        client = await self._real_valkey()
        self._slack_user()
        ticket_id = str(uuid.uuid4())
        ticket = {'ticket_id': ticket_id, 'short_id': 'T-1', 'org_id': 'o'}
        response = await self._resolve(user='ada@example.com', ticket=ticket)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['thread_ts'])

        key = f'{slack_threads.PREFIX}:{ticket_id}:ada@example.com'
        self._forget(client, key, f'{slack_threads.PREFIX}:dm:{DM}:{TS}')
        thread = slack_threads.TicketThread(
            ticket_id, 'T-1', 'ada@example.com', 'o'
        )
        await slack_threads.put(client, thread, slack_threads.Thread(DM, TS))
        response = await self._resolve(user='Ada@example.com', ticket=ticket)
        self.assertEqual(response.json()['thread_ts'], TS)

        # A thread in another channel is not used.
        self.slack.conversations_open.return_value = {
            'ok': True,
            'channel': {'id': 'D-other'},
        }
        response = await self._resolve(user='ada@example.com', ticket=ticket)
        self.assertEqual(response.json()['channel'], 'D-other')
        self.assertIsNone(response.json()['thread_ts'])

    async def test_valkey_failure_starts_a_thread(self) -> None:
        self._slack_user()
        broken = mock.AsyncMock()
        broken.get.side_effect = ConnectionError
        with mock.patch.object(
            internal.valkey, 'get_client', return_value=broken
        ):
            response = await self._resolve(
                user='ada@example.com',
                ticket={'ticket_id': 't', 'short_id': 'T-1', 'org_id': 'o'},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['channel'], DM)
        self.assertIsNone(response.json()['thread_ts'])


class ChannelsTests(InternalTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        internal._listed.clear()
        self.addCleanup(internal._listed.clear)
        patcher = mock.patch.object(
            internal.identity,
            'workspace_org_id',
            mock.AsyncMock(return_value='org-1'),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _channels(self, org_id: str = 'org-1') -> httpx.Response:
        return await self.client.post(
            slack_messages.CHANNELS_PATH, json={'organization_id': org_id}
        )

    async def test_refuses_another_organization(self) -> None:
        self.slack.conversations_list = mock.AsyncMock()
        response = await self._channels('org-2')
        self.assertEqual(503, response.status_code)
        self.slack.conversations_list.assert_not_awaited()

    async def test_lists_all_pages_sorted_and_cached(self) -> None:
        async def pages() -> abc.AsyncIterator[dict[str, typing.Any]]:
            yield {'channels': [{'id': 'C2', 'name': 'ops'}]}
            yield {'channels': [{'id': 'C1', 'name': 'dev'}]}

        self.slack.conversations_list = mock.AsyncMock(return_value=pages())
        expected = {
            'channels': [
                {'id': 'C1', 'name': 'dev'},
                {'id': 'C2', 'name': 'ops'},
            ]
        }
        self.assertEqual(expected, (await self._channels()).json())
        self.assertEqual(expected, (await self._channels()).json())
        self.slack.conversations_list.assert_awaited_once()
        kwargs = self.slack.conversations_list.await_args.kwargs
        self.assertEqual('public_channel', kwargs['types'])

    async def test_slack_refusal_is_not_cached(self) -> None:
        self.slack.conversations_list = mock.AsyncMock(
            side_effect=refused('ratelimited')
        )
        self.assertEqual(429, (await self._channels()).status_code)
        self.assertEqual(0, len(internal._listed))

    async def test_needs_a_token(self) -> None:
        response = await self.client.post(
            slack_messages.CHANNELS_PATH,
            json={'organization_id': 'org-1'},
            headers={'Authorization': 'Bearer nope'},
        )
        self.assertEqual(401, response.status_code)

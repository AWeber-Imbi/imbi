import asyncio
import typing
from unittest import mock

import httpx
import orjson
from slack_sdk import errors

from apps.slackbot.tests import helpers
from imbi.common import slack_threads
from imbi.slackbot import handoffs, identity, ticket_requests


class Resp(dict):
    @property
    def data(self):
        return self


class FakeSlack:
    def __init__(self, user: dict[str, typing.Any] | None = None) -> None:
        self.posts: list[dict[str, typing.Any]] = []
        self.reactions: list[dict[str, typing.Any]] = []
        self.user = {'id': 'U1'} if user is None else user
        #: An error for each post in a thread.
        self.thread_error: str | None = None

    async def chat_postMessage(self, channel, thread_ts=None, **kw):
        if thread_ts and self.thread_error:
            raise errors.SlackApiError(
                self.thread_error, {'error': self.thread_error}
            )
        self.posts.append({'channel': channel, 'thread_ts': thread_ts, **kw})
        return Resp(ts=f'1700000000.00000{len(self.posts)}')

    async def users_lookupByEmail(self, email):
        if email != 'ada@example.com':
            raise errors.SlackApiError(
                'users_not_found', {'error': 'users_not_found'}
            )
        return Resp(user=self.user)

    async def conversations_open(self, users):
        return Resp(channel={'id': f'D-{users}'})

    async def reactions_add(self, **kw):
        self.reactions.append(kw)


class FakePipeline:
    def __init__(self, valkey: 'FakeValkey') -> None:
        self._valkey = valkey
        self._calls: list[typing.Any] = []

    async def __aenter__(self) -> 'FakePipeline':
        return self

    async def __aexit__(self, *_: typing.Any) -> None:
        pass

    def set(self, key, value, ex=None):
        self._calls.append(lambda: self._valkey.values.update({key: value}))

    async def execute(self):
        for call in self._calls:
            call()


class FakeValkey:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def pipeline(self, transaction=True):
        return FakePipeline(self)

    async def get(self, key):
        return self.values.get(key)


def entry(**overrides: typing.Any) -> dict[str, typing.Any]:
    return {
        'handoff': True,
        'org_id': 'org-1',
        'ticket_id': 'id-7',
        'short_id': 'T-7',
        'ticket_title': 'Fix the build <!channel>',
        'recipient': 'ada@example.com',
        'by': 'grace@example.com',
        'by_kind': 'human',
        'note': 'Please review.\nThe PR is open.',
    } | overrides


class HandOffTestCase(helpers.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.slack = FakeSlack()
        self.valkey = FakeValkey()
        patcher = mock.patch.object(
            handoffs.valkey, 'get_client', return_value=self.valkey
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def keep_thread(
        self, channel: str = 'D-U1', org_id: str = 'org-1'
    ) -> None:
        await slack_threads.put(
            self.valkey,
            slack_threads.TicketThread(
                'id-7', 'T-7', 'ada@example.com', org_id
            ),
            slack_threads.Thread(channel, '1600000000.000001'),
        )


class PostTests(HandOffTestCase):
    async def test_first_hand_off_starts_a_thread(self) -> None:
        with self.override_environment(IMBI_UI_URL='https://imbi.test'):
            handoffs.links.settings._slackbot_settings = None
            try:
                await handoffs.post(self.slack, entry(), 'acme')
            finally:
                handoffs.links.settings._slackbot_settings = None
        (post,) = self.slack.posts
        self.assertEqual('D-U1', post['channel'])
        self.assertIsNone(post['thread_ts'])
        text = post['markdown_text']
        self.assertIn('**[T-7](https://imbi.test/tickets/acme/T-7)**', text)
        self.assertNotIn('<!channel>', text)
        self.assertIn('grace@example.com handed this ticket to you.', text)
        self.assertIn('> Please review.\n> The PR is open.', text)
        self.assertIn('Reply in this thread', text)
        self.assertEqual(
            slack_threads.Thread('D-U1', '1700000000.000001'),
            await slack_threads.get(self.valkey, 'id-7', 'ada@example.com'),
        )
        self.assertEqual(
            slack_threads.TicketThread(
                'id-7', 'T-7', 'ada@example.com', 'org-1'
            ),
            await slack_threads.find(self.valkey, 'D-U1', '1700000000.000001'),
        )

    async def test_next_hand_off_reuses_the_thread(self) -> None:
        await self.keep_thread()
        # The reverse key expired; the message keeps it again.
        del self.valkey.values[
            f'{slack_threads.PREFIX}:dm:D-U1:1600000000.000001'
        ]
        await handoffs.post(self.slack, entry(note=None), 'acme')
        (post,) = self.slack.posts
        self.assertEqual('1600000000.000001', post['thread_ts'])
        self.assertNotIn('Reply in this thread', post['markdown_text'])
        self.assertNotIn('\n> ', post['markdown_text'])
        # The thread is kept again, for another TTL.
        self.assertIsNotNone(
            await slack_threads.find(self.valkey, 'D-U1', '1600000000.000001')
        )

    async def test_rate_limit_is_not_sent(self) -> None:
        async def limited(**_kw: typing.Any) -> None:
            raise errors.SlackApiError(
                'ratelimited', {'ok': False, 'error': 'ratelimited'}
            )

        self.slack.users_lookupByEmail = limited
        with self.assertRaises(handoffs.NotSent):
            await handoffs.post(self.slack, entry(), 'acme')
        self.slack.users_lookupByEmail = FakeSlack().users_lookupByEmail
        self.slack.chat_postMessage = limited
        with self.assertRaises(handoffs.NotSent):
            await handoffs.post(self.slack, entry(), 'acme')

    async def test_rate_limit_after_a_sent_part_is_raised(self) -> None:
        """A retry of the entry would repeat the part that was sent."""
        post = self.slack.chat_postMessage
        uploads: list[dict[str, typing.Any]] = []

        async def limited_later(**kw: typing.Any) -> Resp:
            if self.slack.posts:
                raise errors.SlackApiError(
                    'ratelimited', {'ok': False, 'error': 'ratelimited'}
                )
            return await post(**kw)

        async def upload(**kw: typing.Any) -> None:
            uploads.append(kw)

        self.slack.chat_postMessage = limited_later
        self.slack.files_upload_v2 = upload
        note = '\n'.join(['word ' * 20] * 150)
        with self.assertRaises(errors.SlackApiError):
            await handoffs.post(self.slack, entry(note=note), 'acme')
        self.assertEqual(1, len(self.slack.posts))
        self.assertEqual(1, len(uploads))
        # The delivered first message is the thread of the ticket, so a
        # reply to it is a comment.
        self.assertEqual(
            slack_threads.Thread('D-U1', '1700000000.000001'),
            await slack_threads.get(self.valkey, 'id-7', 'ada@example.com'),
        )

    async def test_later_parts_go_in_the_new_thread(self) -> None:
        """A reply to any part is a reply in the thread of the ticket."""
        uploads: list[dict[str, typing.Any]] = []

        async def upload(**kw: typing.Any) -> None:
            uploads.append(kw)

        self.slack.files_upload_v2 = upload
        note = '\n'.join(['word ' * 20] * 150)
        await handoffs.post(self.slack, entry(note=note), 'acme')
        first, *later = self.slack.posts
        self.assertIsNone(first['thread_ts'])
        self.assertTrue(later)
        for post in later:
            self.assertEqual('1700000000.000001', post['thread_ts'])
        (uploaded,) = uploads
        self.assertEqual('1700000000.000001', uploaded['thread_ts'])
        self.assertIn('Reply in this thread', later[-1]['markdown_text'])
        self.assertEqual(
            slack_threads.Thread('D-U1', '1700000000.000001'),
            await slack_threads.get(self.valkey, 'id-7', 'ada@example.com'),
        )

    async def test_lookup_timeout_is_not_sent(self) -> None:
        async def timeout(**_kw: typing.Any) -> None:
            raise TimeoutError

        self.slack.users_lookupByEmail = timeout
        with self.assertRaises(handoffs.NotSent):
            await handoffs.post(self.slack, entry(), 'acme')

    async def test_refused_post_is_raised(self) -> None:
        """Slack can have sent it: a retry could send it twice."""

        async def refused(**_kw: typing.Any) -> None:
            raise errors.SlackApiError(
                'internal_error', {'ok': False, 'error': 'internal_error'}
            )

        self.slack.chat_postMessage = refused
        with self.assertRaises(errors.SlackApiError):
            await handoffs.post(self.slack, entry(), 'acme')

    async def test_gone_thread_starts_a_new_one(self) -> None:
        await self.keep_thread()
        self.slack.thread_error = 'channel_not_found'
        await handoffs.post(self.slack, entry(), 'acme')
        (post,) = self.slack.posts
        self.assertIsNone(post['thread_ts'])
        self.assertEqual(
            '1700000000.000001',
            (
                await slack_threads.get(self.valkey, 'id-7', 'ada@example.com')
            ).ts,
        )

    async def test_gone_thread_after_a_sent_part_is_raised(self) -> None:
        """A new thread would repeat the part that was sent."""
        await self.keep_thread()

        async def gone(**_kw: typing.Any) -> None:
            raise errors.SlackApiError(
                'message_not_found',
                {'ok': False, 'error': 'message_not_found'},
            )

        # The note is too long for a message, so it is a later part.
        self.slack.files_upload_v2 = gone
        note = '\n'.join(['word ' * 20] * 150)
        with self.assertRaises(errors.SlackApiError):
            await handoffs.post(self.slack, entry(note=note), 'acme')
        (sent,) = self.slack.posts
        self.assertEqual('1600000000.000001', sent['thread_ts'])

    async def test_thread_of_another_channel_starts_a_new_one(self) -> None:
        await self.keep_thread('D-OLD')
        await handoffs.post(self.slack, entry(), 'acme')
        (post,) = self.slack.posts
        self.assertIsNone(post['thread_ts'])

    async def test_nobody_to_tell(self) -> None:
        for slack, value in (
            # The person who made the change.
            (self.slack, entry(by='Ada@example.com')),
            # No Slack account.
            (self.slack, entry(recipient='nobody@example.com')),
            # A bot, as an agent would be.
            (FakeSlack({'id': 'B1', 'is_bot': True}), entry()),
            (FakeSlack({'id': 'U2', 'deleted': True}), entry()),
        ):
            await handoffs.post(slack, value, 'acme')
            self.assertEqual([], slack.posts, value)

    def test_who_handed_it_over(self) -> None:
        for by_kind, by in (
            ('human', 'grace@example.com'),
            ('agent', 'The agent'),
            ('system', 'Imbi'),
        ):
            self.assertIn(
                f'{by} handed this ticket to you.',
                handoffs.message(entry(by_kind=by_kind), 'acme'),
            )

    def test_nudge_asks_how_it_goes(self) -> None:
        text = handoffs.message(entry(nudge=True), 'acme')
        self.assertIn('grace@example.com asks how this ticket is going.', text)
        self.assertNotIn('handed this ticket', text)


class ConsumeTests(HandOffTestCase):
    async def consume(
        self, org_id: str, **overrides: typing.Any
    ) -> mock.AsyncMock:
        client = mock.AsyncMock()
        client.xautoclaim.return_value = ['0-0', [], []]
        message = (b'1-0', {b'request': orjson.dumps(entry(**overrides))})
        client.xreadgroup.side_effect = [
            [[b'imbi:ticket-requests', [message]]],
            asyncio.CancelledError(),
        ]
        post = mock.AsyncMock()
        with (
            mock.patch.object(
                ticket_requests.valkey, 'get_client', return_value=client
            ),
            mock.patch.object(
                ticket_requests.identity,
                'workspace_org_id',
                mock.AsyncMock(return_value=org_id),
            ),
            mock.patch.object(
                ticket_requests.identity,
                'workspace_org_slug',
                mock.AsyncMock(return_value='acme'),
            ),
            mock.patch.object(handoffs, 'post', post),
            self.assertRaises(asyncio.CancelledError),
        ):
            await ticket_requests.consume(self.slack, mock.Mock())
        client.xack.assert_awaited_once()
        return post

    async def test_hand_off_of_the_workspace_org_is_sent(self) -> None:
        post = await self.consume('org-1')
        post.assert_awaited_once_with(self.slack, entry(), 'acme')

    async def test_hand_off_with_no_recipient_goes_to_the_channel(
        self,
    ) -> None:
        for review, words in (
            (True, 'It needs a review.'),
            (False, 'The agent handed this ticket to the team.'),
        ):
            with (
                self.subTest(review=review),
                mock.patch.object(
                    ticket_requests, '_channel_id', return_value='C2'
                ),
            ):
                self.slack.posts.clear()
                await self.consume(
                    'org-1',
                    recipient=None,
                    slack_channel='ops',
                    review=review,
                    by_kind='agent',
                )
                (post,) = self.slack.posts
                self.assertEqual('C2', post['channel'])
                self.assertIn(words, post['markdown_text'])
                self.assertIn('> Please review.', post['markdown_text'])
                self.assertNotIn('<!channel>', post['markdown_text'])

    async def test_hand_off_of_another_org_is_skipped(self) -> None:
        post = await self.consume('org-2')
        post.assert_not_awaited()

    async def test_hand_off_not_sent_is_tried_again(self) -> None:
        with self.assertRaises(ticket_requests._Retry):
            with (
                mock.patch.object(
                    ticket_requests.identity,
                    'workspace_org_id',
                    mock.AsyncMock(return_value='org-1'),
                ),
                mock.patch.object(
                    ticket_requests.identity,
                    'workspace_org_slug',
                    mock.AsyncMock(return_value='acme'),
                ),
                mock.patch.object(
                    handoffs,
                    'post',
                    mock.AsyncMock(side_effect=handoffs.NotSent('429')),
                ),
            ):
                await ticket_requests._hand_off(self.slack, entry())


class ReplyTests(HandOffTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.calls: list[httpx.Request] = []
        self.response = httpx.Response(200, json={})
        self.user: identity.ImbiUser | None = identity.ImbiUser(
            'ada@example.com', 'Ada', 'acme', 'org-1'
        )

    async def reply(self, **event: typing.Any) -> bool:
        def handler(request: httpx.Request) -> httpx.Response:
            self.calls.append(request)
            return self.response

        transport = httpx.MockTransport(handler)

        class Client(handoffs.identity.api.Imbi):
            def __init__(self, **kw: typing.Any) -> None:
                super().__init__(**kw)
                self._transport = transport

        value = {
            'channel': 'D-U1',
            'user': 'U1',
            'ts': '1700000001.000001',
            'thread_ts': '1600000000.000001',
            'text': 'Looks good, ship it.',
        } | event
        with (
            mock.patch.object(handoffs.identity.api, 'Imbi', Client),
            mock.patch.object(
                handoffs.identity,
                'resolve',
                new=mock.AsyncMock(return_value=self.user),
            ),
            mock.patch.object(
                handoffs.identity, 'mint_token', return_value='tok'
            ),
        ):
            return await handoffs.reply(self.slack, value)

    async def test_reply_becomes_a_comment(self) -> None:
        await self.keep_thread()
        self.assertTrue(await self.reply())
        (request,) = self.calls
        self.assertTrue(
            request.url.path.endswith('/organizations/acme/tickets/T-7/reply')
        )
        self.assertEqual('Bearer tok', request.headers['Authorization'])
        self.assertEqual(
            {'body': 'Looks good, ship it.'}, orjson.loads(request.content)
        )
        self.assertEqual(
            [
                {
                    'channel': 'D-U1',
                    'timestamp': '1700000001.000001',
                    'name': handoffs.COMMENTED,
                }
            ],
            self.slack.reactions,
        )
        self.assertEqual([], self.slack.posts)

    async def test_other_messages_go_to_the_assistant(self) -> None:
        await self.keep_thread()
        # Not in a thread.
        self.assertFalse(await self.reply(thread_ts=None))
        # The first message of a thread.
        self.assertFalse(
            await self.reply(
                ts='1600000000.000001', thread_ts='1600000000.000001'
            )
        )
        # A thread that is not of a ticket.
        self.assertFalse(await self.reply(thread_ts='1500000000.000001'))
        self.assertEqual([], self.calls)

    async def test_refused_comment_is_explained(self) -> None:
        await self.keep_thread()
        for status, says in (
            (403, 'ticket:manage'),
            (409, 'closed'),
            (500, 'did not take'),
        ):
            self.slack.posts.clear()
            self.response = httpx.Response(
                status, json={'detail': "Task 'T-7' is closed"}
            )
            self.assertTrue(await self.reply())
            (post,) = self.slack.posts
            self.assertEqual('1600000000.000001', post['thread_ts'])
            self.assertIn(says, post['text'])
        self.assertEqual([], self.slack.reactions)

    async def test_thread_of_another_org_is_not_a_comment(self) -> None:
        await self.keep_thread(org_id='org-2')
        self.assertTrue(await self.reply())
        (post,) = self.slack.posts
        self.assertIn('not in the organization', post['text'])
        self.assertEqual([], self.calls)

    async def test_failed_thread_read_is_not_for_the_assistant(self) -> None:
        async def broken(_key: str) -> None:
            raise ConnectionError

        self.valkey.get = broken
        self.assertTrue(await self.reply())
        (post,) = self.slack.posts
        self.assertEqual(handoffs.UNAVAILABLE, post['text'])
        self.assertEqual([], self.calls)

    async def test_unknown_user_is_told(self) -> None:
        await self.keep_thread()
        self.user = None
        self.assertTrue(await self.reply())
        (post,) = self.slack.posts
        self.assertEqual(identity.NO_USER_MESSAGE, post['text'])
        self.assertEqual([], self.calls)

import unittest
from unittest import mock

import httpx

from imbi.slackbot import followups, identity

USER = identity.ImbiUser('ada@example.com', 'Ada', 'acme', 'org-1')
EVENT = {
    'channel': 'C1',
    'ts': '2',
    'thread_ts': '1',
    'user': 'U1',
    'text': 'and the staging one?',
}
THREAD = [
    {'ts': '1', 'user': 'U1', 'text': '<@BOT> what is deployed?'},
    {'ts': '1.5', 'bot_id': 'B_IMBI', 'text': 'v1.2 in production'},
    EVENT,
]


def answer(choice: str, probability: object) -> dict[str, object]:
    return {
        'answers': {
            'addressed': {
                'choice': choice,
                'probabilities': {choice: probability},
            }
        }
    }


class IsForBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.valkey = mock.AsyncMock()
        self.valkey.exists.return_value = 1
        self.config = mock.Mock(
            followup_model='jev', followup_min_confidence=0.9
        )
        self.decide = mock.AsyncMock(return_value=answer('imbi', 0.95))
        for target, name, value in (
            (followups.valkey, 'get_client', lambda: self.valkey),
            (followups.settings, 'get_slackbot_settings', lambda: self.config),
            (followups.identity, 'resolve', mock.AsyncMock(return_value=USER)),
            (followups.ingest, 'replies', mock.AsyncMock(return_value=THREAD)),
            (followups.client, 'decide', self.decide),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def check(self, event: dict[str, object] | None = None) -> bool:
        return await followups.is_for_bot(
            mock.Mock(), event or EVENT, 'BOT', 'B_IMBI'
        )

    async def test_a_reply_for_the_bot(self) -> None:
        self.assertTrue(await self.check())
        self.valkey.exists.assert_awaited_once_with(
            'imbi:slackbot:active-threads:C1:1'
        )
        email, org, model, state, questions = self.decide.await_args.args
        self.assertEqual(
            (email, org, model), ('ada@example.com', 'acme', 'jev')
        )
        self.assertEqual(questions, followups.QUESTIONS)
        self.assertEqual(
            state,
            {
                'imbi_user_id': '<@BOT>',
                'thread': [
                    {'from': '<@U1>', 'text': '<@BOT> what is deployed?'},
                    {'from': 'Imbi', 'text': 'v1.2 in production'},
                ],
                'new_message': {
                    'from': '<@U1>',
                    'text': 'and the staging one?',
                },
            },
        )

    async def test_below_the_confidence(self) -> None:
        self.decide.return_value = answer('imbi', 0.89)
        self.assertFalse(await self.check())

    async def test_for_someone_else(self) -> None:
        self.decide.return_value = answer('other', 0.99)
        self.assertFalse(await self.check())

    async def test_no_decision_call(self) -> None:
        mention = {**EVENT, 'text': '<@BOT> and staging?'}
        top_level = {**EVENT, 'thread_ts': None}
        thread_start = {**EVENT, 'thread_ts': '2'}
        for name, event in (
            ('mention', mention),
            ('top level', top_level),
            ('thread start', thread_start),
        ):
            with self.subTest(name):
                self.assertFalse(await self.check(event))
        self.valkey.exists.return_value = 0
        self.assertFalse(await self.check())
        self.config.followup_model = ''
        self.assertFalse(await self.check())
        self.decide.assert_not_awaited()

    async def test_unknown_user(self) -> None:
        with mock.patch.object(
            followups.identity, 'resolve', mock.AsyncMock(return_value=None)
        ):
            self.assertFalse(await self.check())
        self.decide.assert_not_awaited()

    async def test_a_failed_decision_is_no(self) -> None:
        self.decide.side_effect = httpx.ConnectError('down')
        self.assertFalse(await self.check())

    async def test_mark_active(self) -> None:
        await followups.mark_active('C1', '1')
        self.valkey.set.assert_awaited_once_with(
            'imbi:slackbot:active-threads:C1:1', '1', ex=followups.ACTIVE_TTL
        )

    async def test_mark_active_is_off_without_a_model(self) -> None:
        self.config.followup_model = ''
        await followups.mark_active('C1', '1')
        await followups.clear_active('C1', '1')
        self.valkey.set.assert_not_awaited()
        self.valkey.delete.assert_not_awaited()

    async def test_clear_active(self) -> None:
        await followups.clear_active('C1', '1')
        self.valkey.delete.assert_awaited_once_with(
            'imbi:slackbot:active-threads:C1:1'
        )

    async def test_a_valkey_failure_only_logs(self) -> None:
        self.valkey.set.side_effect = ConnectionError
        self.valkey.delete.side_effect = ConnectionError
        self.valkey.exists.side_effect = ConnectionError
        await followups.mark_active('C1', '1')
        await followups.clear_active('C1', '1')
        self.assertFalse(await self.check())
        self.decide.assert_not_awaited()

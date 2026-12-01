"""Tests for the Slack threads of tickets."""

import unittest
import uuid

import dotenv

from imbi.common import slack_threads
from imbi.common import valkey as imbi_valkey

dotenv.load_dotenv()


class SlackThreadsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        context = imbi_valkey.valkey_lifespan()
        self.client = await context.__aenter__()
        self.addAsyncCleanup(context.__aexit__, None, None, None)
        self.ticket_id = str(uuid.uuid4())
        self.ts = f'{uuid.uuid4().int % 10**10:010d}.000100'
        self.addAsyncCleanup(self._forget)

    async def _forget(self) -> None:
        await self.client.delete(
            f'{slack_threads.PREFIX}:{self.ticket_id}:ada@example.com',
            f'{slack_threads.PREFIX}:dm:D1:{self.ts}',
        )

    async def test_thread_by_ticket_and_by_message(self) -> None:
        self.assertIsNone(
            await slack_threads.get(self.client, self.ticket_id, 'a@b.c')
        )
        self.assertIsNone(await slack_threads.find(self.client, 'D1', self.ts))
        await slack_threads.put(
            self.client,
            slack_threads.TicketThread(
                self.ticket_id, 'T-7', 'Ada@Example.com', 'org-1'
            ),
            slack_threads.Thread('D1', self.ts),
        )
        # The email is matched without case.
        self.assertEqual(
            slack_threads.Thread('D1', self.ts),
            await slack_threads.get(
                self.client, self.ticket_id, 'ada@example.com'
            ),
        )
        self.assertIsNone(
            await slack_threads.get(self.client, self.ticket_id, 'x@b.c')
        )
        self.assertEqual(
            slack_threads.TicketThread(
                self.ticket_id, 'T-7', 'ada@example.com', 'org-1'
            ),
            await slack_threads.find(self.client, 'D1', self.ts),
        )
        # The two keys of the thread expire together.
        for key in (
            f'{slack_threads.PREFIX}:{self.ticket_id}:ada@example.com',
            f'{slack_threads.PREFIX}:dm:D1:{self.ts}',
        ):
            ttl = await self.client.ttl(key)
            self.assertGreater(ttl, slack_threads.TTL - 60, key)

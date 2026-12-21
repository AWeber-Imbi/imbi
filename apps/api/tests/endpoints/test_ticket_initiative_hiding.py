"""A caller without ``initiative:read`` gets no fact about an
initiative from the ticket events (PRD I2). No database is needed."""

import typing
import unittest
from unittest import mock

from imbi.api.endpoints import harness, tickets


class HideInitiativeEventsTests(unittest.TestCase):
    def test_log_events_lose_the_facts(self) -> None:
        events = [
            {
                'type': 'ticket.created',
                'payload': {'title': 'A', 'initiative': 'K'},
            },
            {'type': 'initiative.changed', 'payload': {'to': 'K'}},
            {'type': 'stage.decided', 'payload': {'note': 'No'}},
            {'type': 'state.changed', 'payload': {'to': 'open'}},
        ]
        self.assertEqual(
            tickets.hide_initiative_events(events),
            [
                {'type': 'ticket.created', 'payload': {'title': 'A'}},
                {'type': 'initiative.changed', 'payload': {}},
                {'type': 'stage.decided', 'payload': {}},
                {'type': 'state.changed', 'payload': {'to': 'open'}},
            ],
        )

    def test_feed_rows_of_initiative_events_are_dropped(self) -> None:
        rows = [
            {'type': 'stage.promotion', 'short_id': 'T-1'},
            {'type': 'ticket.created', 'short_id': 'T-1'},
        ]
        self.assertEqual(
            tickets.hide_initiative_events(rows),
            [{'type': 'ticket.created', 'short_id': 'T-1'}],
        )


class HarnessShownTests(unittest.IsolatedAsyncioTestCase):
    """The harness reads the role of the agent's service account: an
    agent token has no permissions of its own (issue #1632)."""

    ticket: typing.ClassVar[dict[str, typing.Any]] = {
        'short_id': 'T-1',
        'initiative': {'key': 'K'},
        'process_stage': 'build',
        'skipped_gates': ['review'],
    }

    async def shown(
        self, ticket: dict[str, typing.Any], reads: bool
    ) -> tuple[dict[str, typing.Any], mock.AsyncMock]:
        with mock.patch.object(
            tickets,
            'account_reads_initiatives',
            mock.AsyncMock(return_value=reads),
        ) as check:
            shown = await harness._shown(
                mock.Mock(), 'triage-sa', 'acme', ticket
            )
        return shown, check

    async def test_an_account_without_initiative_read_sees_none(
        self,
    ) -> None:
        shown, check = await self.shown(self.ticket, reads=False)
        self.assertEqual(
            shown,
            {
                'short_id': 'T-1',
                'initiative': None,
                'process_stage': None,
                'skipped_gates': None,
            },
        )
        check.assert_awaited_once_with(mock.ANY, 'acme', 'triage-sa')

    async def test_an_account_with_initiative_read_sees_them(self) -> None:
        shown, _ = await self.shown(self.ticket, reads=True)
        self.assertEqual(shown, self.ticket)

    async def test_a_ticket_with_no_initiative_needs_no_check(self) -> None:
        plain = {'short_id': 'T-2', 'initiative': None}
        shown, check = await self.shown(plain, reads=False)
        self.assertEqual(shown, plain)
        check.assert_not_awaited()

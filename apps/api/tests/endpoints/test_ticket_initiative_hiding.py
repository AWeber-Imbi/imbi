"""A caller without ``initiative:read`` gets no fact about an
initiative from the ticket events (PRD I2). No database is needed."""

import unittest

from imbi.api.endpoints import tickets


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

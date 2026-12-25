"""Unit tests for the cadence of an initiative. The DB tests are in
``endpoints/test_pm_proposals.py``."""

import datetime
import typing
import unittest
import uuid

import pydantic

from imbi.api import initiative_cadence, pm_proposals
from imbi.api.endpoints.initiatives import InitiativeCadence, StageHolder

DAY = {'limit': 1, 'per': 'day', 'timezone': 'America/New_York'}


def _at(value: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value)


class PeriodTests(unittest.TestCase):
    def test_a_day_is_local(self) -> None:
        # 03:00 UTC is the evening before in New York.
        start, end = initiative_cadence.period(
            DAY, _at('2026-12-26T03:00:00+00:00')
        )
        self.assertEqual(start, _at('2026-12-25T00:00:00-05:00'))
        self.assertEqual(end, _at('2026-12-26T00:00:00-05:00'))

    def test_a_week_starts_on_monday(self) -> None:
        start, end = initiative_cadence.period(
            DAY | {'per': 'week'}, _at('2026-12-25T12:00:00-05:00')
        )
        self.assertEqual(start, _at('2026-12-21T00:00:00-05:00'))
        self.assertEqual(end, _at('2026-12-28T00:00:00-05:00'))

    def test_the_day_of_a_clock_change(self) -> None:
        start, end = initiative_cadence.period(
            DAY, _at('2026-11-01T12:00:00-05:00')
        )
        self.assertEqual(end.timestamp() - start.timestamp(), 25 * 3600)

    def test_bad_time_zone(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            InitiativeCadence(limit=1, timezone='Mars/Olympus')


class LimitTests(unittest.TestCase):
    def test_the_cadence_limits_new_work_only(self) -> None:
        initiative: dict[str, typing.Any] = {
            'room': 10,
            'cadence': DAY,
            'cadence_room': 1,
            'cadence_next': _at('2026-12-26T00:00:00-05:00'),
        }
        take = pm_proposals._take_room  # pyright: ignore[reportPrivateUsage]
        new = pm_proposals.NewTicket(
            action='create_ticket', title='a', description='b', reason='c'
        )
        self.assertIsNone(take(new, initiative))
        self.assertIn('2026-12-26 00:00', take(new, initiative) or '')
        analysis = new.model_copy(
            update={'action': 'create_analysis_ticket', 'assignee': 'x'}
        )
        self.assertIsNone(take(analysis, initiative))
        self.assertEqual(initiative['room'], 8)

    def test_a_new_cycle_has_new_keys(self) -> None:
        new = pm_proposals.NewTicket(
            action='create_ticket', title='a', description='b', reason='c'
        )
        key = pm_proposals.idempotency_key
        one = uuid.uuid4()
        self.assertEqual(key(one, new), key(one, new, 1))
        self.assertNotEqual(key(one, new, 1), key(one, new, 2))


class HolderTests(unittest.TestCase):
    def test_owner_team_is_off_by_default(self) -> None:
        self.assertFalse(StageHolder().owner_team)

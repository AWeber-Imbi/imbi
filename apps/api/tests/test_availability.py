"""Tests for working hours and time off (PRD G3, plan slice 4.2), with no
database."""

import datetime
import typing
import unittest

import pydantic

from apps.api.tests import test_pm_routing
from imbi.api import preferences
from imbi.api.preferences import availability

Row = dict[str, typing.Any]

# A Monday, 14:00 UTC: 09:00 in New York.
MONDAY = datetime.datetime(2026, 12, 21, 14, tzinfo=datetime.UTC)


def _prefs(**fields: typing.Any) -> preferences.AvailabilityPreferences:
    return preferences.AvailabilityPreferences.model_validate(
        {'timezone': 'America/New_York'} | fields
    )


class ModelTests(unittest.TestCase):
    def test_defaults_and_json(self) -> None:
        value = preferences.normalize(
            preferences.Namespace.availability,
            {
                'days': [5, 1, 1],
                'time_off': [{'start': '2026-12-24', 'end': '2026-12-26'}],
            },
        )
        self.assertEqual(value['days'], [1, 5])
        self.assertEqual(value['start'], '09:00:00')
        self.assertEqual(value['time_off'][0]['end'], '2026-12-26')

    def test_refused(self) -> None:
        for body in (
            {'timezone': 'Mars/Base'},
            {'start': '17:00', 'end': '09:00'},
            {'days': [0]},
            {'start': '09:00+02:00'},
            {'time_off': [{'start': '2026-12-26', 'end': '2026-12-24'}]},
        ):
            with self.assertRaises(pydantic.ValidationError, msg=body):
                preferences.AvailabilityPreferences.model_validate(body)


class StateTests(unittest.TestCase):
    def test_at_work(self) -> None:
        found = availability.state(_prefs(), MONDAY)
        self.assertTrue(found['working_now'])
        self.assertIsNone(found['off_until'])
        self.assertEqual((found['start'], found['end']), ('09:00', '17:00'))

    def test_before_hours_and_on_a_day_off(self) -> None:
        early = MONDAY - datetime.timedelta(minutes=1)
        self.assertFalse(availability.state(_prefs(), early)['working_now'])
        self.assertFalse(
            availability.state(_prefs(days=[2, 3]), MONDAY)['working_now']
        )

    def test_time_off_in_the_local_day(self) -> None:
        prefs = _prefs(
            time_off=[
                {'start': '2026-12-21', 'end': '2026-12-23'},
                {'start': '2026-12-20', 'end': '2026-12-21'},
            ]
        )
        found = availability.state(prefs, MONDAY)
        self.assertFalse(found['working_now'])
        self.assertEqual(found['off_until'], '2026-12-23')
        # 01:00 UTC on the 21st is still the 20th in New York.
        night = datetime.datetime(2026, 12, 21, 1, tzinfo=datetime.UTC)
        late = _prefs(time_off=[{'start': '2026-12-21', 'end': '2026-12-21'}])
        self.assertIsNone(availability.state(late, night)['off_until'])


class RefusalTests(unittest.TestCase):
    """The PM agent cannot give a ticket to a person who is off."""

    def test_off(self) -> None:
        off = {'jo@example.com': '2026-12-23'}
        refusal = test_pm_routing._refusal  # pyright: ignore[reportPrivateUsage]
        for action in (
            {
                'action': 'change_ticket',
                'ticket': 'LEADS-1',
                'assignee': 'Jo@example.com',
                'reason': 'Jo knows it.',
            },
            {
                'action': 'create_ticket',
                'title': 'Fix',
                'description': 'Fix it.',
                'assignee': 'jo@example.com',
                'reason': 'Jo knows it.',
            },
        ):
            self.assertEqual(
                refusal(action, None, off),
                f'{action["assignee"]} is off until 2026-12-23',
            )
            self.assertIsNone(refusal(action))

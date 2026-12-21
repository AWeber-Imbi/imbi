"""When people work, from their ``availability`` preference (PRD G3).

A person with no stored preference has no entry: Imbi does not know
when they work, and treats them as available.
"""

import datetime
import logging
import typing
import zoneinfo
from collections import abc

import pydantic
from psycopg import rows

from imbi.api import preferences

LOGGER = logging.getLogger(__name__)

type Row = dict[str, typing.Any]


def state(
    prefs: preferences.AvailabilityPreferences, now: datetime.datetime
) -> Row:
    """The hours of a person, and whether they work at ``now``.
    ``off_until`` is the last day of the time off that ``now`` is in."""
    local = now.astimezone(zoneinfo.ZoneInfo(prefs.timezone))
    today = local.date()
    off = [p.end for p in prefs.time_off if p.start <= today <= p.end]
    return {
        'timezone': prefs.timezone,
        'days': prefs.days,
        'start': prefs.start.strftime('%H:%M'),
        'end': prefs.end.strftime('%H:%M'),
        'off_until': max(off).isoformat() if off else None,
        'working_now': not off
        and local.isoweekday() in prefs.days
        and prefs.start <= local.time() < prefs.end,
    }


async def of(
    conn: typing.Any,
    emails: abc.Iterable[str],
    now: datetime.datetime | None = None,
) -> dict[str, Row]:
    """The :func:`state` of each person of ``emails`` who set their
    availability, by lower-case email. An email matches as stored, as in
    :func:`preferences.get`."""
    wanted = sorted({e for e in emails if e})
    if not wanted:
        return {}
    now = now or datetime.datetime.now(datetime.UTC)
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(
            'SELECT email, value FROM preferences.user_preferences'
            ' WHERE email = ANY(%s) AND namespace = %s',
            (wanted, preferences.Namespace.availability.value),
        )
        found = await cursor.fetchall()
    result: dict[str, Row] = {}
    for row in found:
        try:
            prefs = preferences.AvailabilityPreferences.model_validate(
                row['value']
            )
        except pydantic.ValidationError:
            # A value from an older release: as if not set.
            LOGGER.warning('Bad availability of %s', row['email'])
            continue
        result[row['email'].lower()] = state(prefs, now)
    return result

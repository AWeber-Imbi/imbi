"""Tests for the numbers of initiatives (PRD O2, O3, N6), against the
live Postgres that ``root:services`` boots."""

import datetime
import decimal
import typing
import unittest
from unittest import mock

from apps.api.tests.endpoints import test_agent_task_log, test_order_of_work
from imbi.api.tickets import log, numbers, store

HOUR = datetime.timedelta(hours=1)
START = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)


class NumbersTests(test_order_of_work.OrderTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.changes: dict[str, list[log.FieldChange]] | None = {}
        patcher = mock.patch(
            'imbi.api.tickets.log.field_changes',
            mock.AsyncMock(side_effect=lambda *_: self.changes),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def get(self, path: str, **params: typing.Any) -> typing.Any:
        self.act_as_user()
        response = await self.client.get(self.path(path), params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def shares(self, **params: typing.Any) -> dict[str, typing.Any]:
        found = await self.get('pool-shares', **params)
        return {
            s['initiative']['key'] if s['initiative'] else None: (
                s['starts'],
                s['actual_share'],
                s['due_share'],
            )
            for s in found['shares']
        }

    async def test_the_starts_of_the_agents(self) -> None:
        for key in ('HIGH', 'LOW', None):
            for _ in range(2):
                await self.ticket(key)
        await self.take()
        await self.take()
        # A Critical ticket does not use a share.
        await self.ticket('LOW', priority='urgent')
        await self.take()
        shares = await self.shares()
        self.assertEqual(sum(s[0] for s in shares.values()), 2)
        self.assertEqual(sum(s[1] for s in shares.values()), 1)
        self.assertAlmostEqual(sum(s[2] or 0 for s in shares.values()), 1)
        numbers_ = await self.get('HIGH/numbers')
        self.assertEqual(len(numbers_['pools']), 1)
        pool = numbers_['pools'][0]
        self.assertEqual((pool['kind'], pool['team']), ('agents', None))
        self.assertEqual(
            (pool['starts'], pool['actual_share'], pool['due_share']),
            shares['HIGH'],
        )
        self.assertEqual([d['total'] for d in pool['by_day']], [2])

    async def test_the_starts_of_a_team(self) -> None:
        short_id = await self.person_ticket('LOW', team=self.team_id)
        self.assertEqual(
            await self.shares(team=self.team_id), {'LOW': (0, None, 1)}
        )
        response = await self.client.post(
            self.url(f'{short_id}/status'), json={'status': 'in_progress'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            await self.shares(team=self.team_id), {'LOW': (1, 1, None)}
        )
        # A different pool.
        self.assertEqual(await self.shares(), {})
        pool = (await self.get('LOW/numbers'))['pools'][0]
        self.assertEqual(pool['team']['slug'], self.team_id)
        self.assertEqual(pool['starts'], 1)

    async def test_no_such_team(self) -> None:
        response = await self.client.get(
            self.path('pool-shares'), params={'team': 'nobody'}
        )
        self.assertEqual(response.status_code, 404)

    async def test_the_cost_is_the_sum_of_the_tickets(self) -> None:
        made = [await self.ticket('HIGH') for _ in range(3)]
        other = await self.ticket('LOW')
        costs = dict(
            zip([*made, other], ('1.25', '0', '3.5', '9'), strict=True)
        )
        async with self.pool.connection() as conn:
            for short_id, cost in costs.items():
                await conn.execute(
                    'UPDATE tickets.tickets SET cost_total = %s'
                    ' WHERE organization_id = %s AND short_id = %s',
                    (cost, self.org, short_id),
                )
        found = await self.get('HIGH/numbers')
        self.assertEqual(
            [c['short_id'] for c in found['costs']], [made[2], made[0]]
        )
        self.assertEqual(
            decimal.Decimal((await self.get('HIGH'))['cost_total']),
            sum(decimal.Decimal(c['cost_total']) for c in found['costs']),
        )

    async def test_the_titles_need_ticket_read(self) -> None:
        self.permissions -= {'ticket:read'}
        self.assertIsNone((await self.get('HIGH/numbers'))['costs'])

    async def test_done_tickets(self) -> None:
        for outcome in ('done_acted', 'cancelled_by_human'):
            short_id = await self.person_ticket('HIGH')
            response = await self.client.post(
                self.url(f'{short_id}/status'),
                json={'status': 'closed', 'outcome': outcome},
            )
            self.assertEqual(response.status_code, 200, response.text)
        done = (await self.get('HIGH/numbers'))['done']
        self.assertEqual([(d['agents'], d['people']) for d in done], [(0, 1)])

    async def test_no_ticket_log(self) -> None:
        self.changes = None
        await self.ticket('HIGH')
        self.assertIsNone((await self.get('HIGH/numbers'))['stages'])


class FieldChangeTests(test_agent_task_log.ClickHouseTestCase):
    async def test_the_changes_of_the_stage(self) -> None:
        """Only a change of ``stage`` counts, and each one once."""
        await self.make_agent()
        ticket = (await self.create_task()).json()
        for before, after in (
            ({}, {'stage': 'build'}),
            ({'stage': 'build'}, {'stage': 'build', 'risk': 'low'}),
            ({'stage': 'build', 'risk': 'low'}, {'risk': 'low'}),
        ):
            async with self.store._write(self.org, 'T-1') as write:
                await write.event(
                    'custom_fields.changed',
                    {'from': before, 'to': after},
                    store.Actor(kind='human', id=self.email, channel='api'),
                )
        found = await log.field_changes(self.org, [ticket['id']], 'stage')
        assert found is not None
        self.assertEqual(
            [(c.before, c.after) for c in found[ticket['id']]],
            [('', 'build'), ('build', '')],
        )
        self.assertEqual(await log.field_changes(self.org, [], 'stage'), {})


class SpentTests(unittest.TestCase):
    """The time of one ticket in each stage."""

    def spent(
        self, stage: str | None, *changes: tuple[int, str, str]
    ) -> list[tuple[str, float]]:
        return list(
            numbers._spent(
                {
                    'stage': stage,
                    'created_at': START,
                    'until': START + 10 * HOUR,
                },
                [
                    log.FieldChange(START + at * HOUR, before, after)
                    for at, before, after in changes
                ],
            )
        )

    def test_no_change(self) -> None:
        self.assertEqual(self.spent('build'), [('build', 10)])
        self.assertEqual(self.spent(None), [])

    def test_changes(self) -> None:
        self.assertEqual(
            self.spent(
                'build',
                (2, '', 'build'),
                (5, 'build', 'review'),
                (6, 'review', 'build'),
            ),
            [('build', 3), ('review', 1), ('build', 4)],
        )

    def test_a_change_after_the_close(self) -> None:
        self.assertEqual(
            self.spent('done', (4, 'build', 'review'), (12, 'review', 'done')),
            [('build', 4), ('review', 6)],
        )

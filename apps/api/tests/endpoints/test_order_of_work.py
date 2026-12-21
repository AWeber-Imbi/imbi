"""Tests for the order of work (ADR 0038) in the agent claim, the Queued
list, and the place of a ticket, against the live Postgres that
``root:services`` boots."""

import collections
import random
import typing
from unittest import mock

from apps.api.tests.endpoints import test_harness, test_initiatives
from imbi.api import tickets
from imbi.api.tickets import order
from imbi.api.tickets import store as ticket_store


class OrderTestCase(test_harness.RunnerTestCase):
    """The initiatives ``HIGH``, ``MEDIUM``, and ``LOW``, and no ticket."""

    path = test_initiatives.InitiativeTestCase.path
    create = test_initiatives.InitiativeTestCase.create
    made = test_initiatives.InitiativeTestCase.made
    _drop_initiatives = test_initiatives.InitiativeTestCase._drop_initiatives

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= test_initiatives.ALL | {'organization:update'}
        self.claimed: list[str] = []
        self.addAsyncCleanup(self._drop_initiatives)
        self.act_as_user()
        for level in ('low', 'medium', 'high'):
            await self.made(key=level.upper(), level=level)
        await self.client.post(self.url('T-1/cancel'), json={})
        self.addAsyncCleanup(self._drop_pools)

    async def _drop_pools(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM tickets.share_pools WHERE organization_id'
                ' = ANY(%s)',
                ([self.org, self.other_org],),
            )

    async def ticket(
        self, initiative: str | None = None, **body: typing.Any
    ) -> str:
        self.act_as_user()
        response = await self.create_task(initiative=initiative, **body)
        self.assertEqual(response.status_code, 201, response.text)
        return str(response.json()['short_id'])

    async def person_ticket(
        self, initiative: str | None = None, **body: typing.Any
    ) -> str:
        return await self.ticket(
            initiative,
            agent_slug=None,
            assignee_kind='person',
            assignee=self.email,
            **body,
        )

    async def take(self, pool: str | None = None) -> str | None:
        """Claim with a new runner, and return the short id."""
        claim = await self.claim(await self.register(pool))
        if claim is None:
            return None
        self.claimed.append(claim['task']['short_id'])
        return self.claimed[-1]

    async def take_all(self) -> list[str]:
        taken: list[str] = []
        while short_id := await self.take():
            taken.append(short_id)
        return taken

    async def queued(self, **params: typing.Any) -> list[str]:
        self.act_as_user()
        response = await self.client.get(
            self.url(), params={'group': 'queued'} | params
        )
        self.assertEqual(response.status_code, 200, response.text)
        # A claimed ticket is queued until its runner opens a session.
        return [
            t['short_id']
            for t in response.json()
            if t['short_id'] not in self.claimed
        ]

    async def place(self, short_id: str) -> dict[str, typing.Any]:
        self.act_as_user()
        response = await self.client.get(self.url(f'{short_id}/place'))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def finish(self, short_ids: list[str]) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE harness.chains SET state = 'done' WHERE"
                ' root_ticket_id IN (SELECT id FROM tickets.tickets WHERE'
                ' organization_id = %s AND short_id = ANY(%s))',
                (self.org, short_ids),
            )

    async def rank(self, short_id: str, after: str | None) -> None:
        self.act_as_user()
        response = await self.client.post(
            self.url(f'{short_id}/rank'), json={'after': after}
        )
        self.assertEqual(response.status_code, 200, response.text)


class ClaimOrderTests(OrderTestCase):
    async def test_the_list_shows_the_order_of_the_claims(self) -> None:
        tickets = {
            key: [await self.ticket(key) for _ in range(6)]
            for key in ('LOW', 'MEDIUM', 'HIGH', None)
        }
        owner = {t: key for key, ts in tickets.items() for t in ts}
        expected = await self.queued()
        first = [await self.take() for _ in range(5)]
        self.assertEqual(first, expected[:5])
        # The same after some starts, when the counters are not equal.
        expected = await self.queued()
        taken = await self.take_all()
        self.assertEqual(taken, expected)
        taken = [*first, *taken]
        # While all have work: of 9 starts, 4 are High and 1 is Low. The
        # first one to join can be one start ahead.
        count = collections.Counter(owner[str(t)] for t in taken[:9])
        for key, due in (('HIGH', 4), ('MEDIUM', 2), (None, 2), ('LOW', 1)):
            self.assertAlmostEqual(count[key], due, delta=1)
        for own in tickets.values():
            self.assertEqual([t for t in taken if t in own], own)

    async def test_rank_then_priority_then_age(self) -> None:
        old = await self.ticket()
        high = await self.ticket(priority='high')
        low = await self.ticket(priority='low')
        ranked = await self.ticket(priority='low')
        await self.rank(ranked, None)
        order_ = [ranked, high, old, low]
        self.assertEqual(await self.queued(), order_)
        self.assertEqual(await self.take_all(), order_)

    async def test_critical_goes_first_and_is_free(self) -> None:
        low = await self.ticket('LOW')
        high = await self.ticket('HIGH')
        critical = await self.ticket('LOW', priority='urgent')
        self.assertTrue((await self.place(critical))['critical'])
        self.assertEqual(await self.queued(), [critical, low, high])
        self.assertEqual(await self.take(), critical)
        self.assertIsNone((await self.place(low))['actual_share'])
        self.assertEqual(await self.take_all(), [low, high])

    async def test_critical_tickets_follow_the_rank(self) -> None:
        # One of them has a ticket that takes turns.
        await self.ticket('LOW')
        old = await self.ticket('LOW', priority='urgent')
        new = await self.ticket('HIGH', priority='urgent')
        await self.rank(new, None)
        shown = await self.queued()
        self.assertEqual(shown[:2], [new, old])
        self.assertEqual(await self.take_all(), shown)

    async def test_the_rank_compares_critical_tickets(self) -> None:
        first = await self.ticket('LOW', priority='urgent')
        second = await self.ticket('LOW', priority='urgent')
        moved = await self.ticket('HIGH', priority='urgent')
        await self.rank(moved, first)
        self.assertEqual(await self.queued(), [first, moved, second])

    async def test_equal_levels_that_joined_at_different_times(self) -> None:
        for _ in range(5):
            await self.ticket('MEDIUM')
        first = await self.take()
        # This one joins one turn behind.
        for _ in range(5):
            await self.ticket()
        expected = await self.queued()
        taken = await self.take_all()
        self.assertEqual(taken, expected)
        self.assertNotIn(first, taken)

    async def test_random_levels_and_starts(self) -> None:
        pick = random.Random(7)
        for _ in range(6):
            for _ in range(pick.randint(2, 6)):
                await self.ticket(pick.choice(['LOW', 'MEDIUM', 'HIGH', None]))
            for _ in range(pick.randint(1, 3)):
                expected = await self.queued()
                self.assertEqual(await self.take(), next(iter(expected), None))
        expected = await self.queued()
        self.assertEqual(await self.take_all(), expected)

    async def test_a_failed_response_gives_the_start_back(self) -> None:
        low, _ = await self.ticket('LOW'), await self.ticket('LOW')
        high = await self.ticket('HIGH')
        runner = await self.register()
        with (
            mock.patch(
                'imbi.api.endpoints.harness._claim', side_effect=ValueError
            ),
            self.assertRaises(ValueError),
        ):
            await self.claim(runner)
        # Else HIGH goes first now.
        self.assertIsNone((await self.place(high))['actual_share'])
        self.assertEqual([await self.take(), await self.take()], [low, high])

    async def lose(self, *statements: str) -> None:
        """Claim a ticket with a runner that is lost before the response,
        and run ``statements`` with its id then."""
        runner = await self.register()

        async def fail(*_: typing.Any, **__: typing.Any) -> None:
            async with self.pool.connection() as conn:
                for statement in (
                    "UPDATE harness.runners SET state = 'fenced'"
                    ' WHERE id = %s',
                    *statements,
                ):
                    await conn.execute(statement, (runner['runner_id'],))
            raise ValueError

        with (
            mock.patch('imbi.api.endpoints.harness._claim', side_effect=fail),
            self.assertRaises(ValueError),
        ):
            await self.claim(runner)

    async def test_a_lost_runner_gives_the_start_back(self) -> None:
        await self.ticket('LOW')
        high = await self.ticket('HIGH')
        await self.lose()
        self.assertIsNone((await self.place(high))['actual_share'])

    async def test_a_later_attempt_keeps_the_start(self) -> None:
        await self.ticket('LOW')
        high = await self.ticket('HIGH')
        await self.lose(
            'INSERT INTO harness.claims'
            ' (ticket_id, attempt, chain_id, runner_id)'
            ' SELECT ticket_id, attempt + 1, chain_id, runner_id'
            ' FROM harness.claims WHERE runner_id = %s'
        )
        self.assertEqual((await self.place(high))['actual_share'], 0)

    async def test_a_locked_ticket_is_skipped(self) -> None:
        first, second = await self.ticket('HIGH'), await self.ticket('HIGH')
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                'SELECT 1 FROM tickets.tickets WHERE organization_id = %s'
                ' AND short_id = %s FOR UPDATE',
                (self.org, first),
            )
            self.assertEqual(await self.take(), second)
        self.assertEqual(await self.take(), first)

    async def test_an_empty_queue_resets_the_counters(self) -> None:
        for _ in range(3):
            await self.ticket('LOW')
        await self.take_all()
        low, high = await self.ticket('LOW'), await self.ticket('HIGH')
        # The three starts of LOW do not count now.
        self.assertEqual(await self.take_all(), [low, high])

    async def test_organizations_take_turns(self) -> None:
        pool = await self.make_pool(
            self.pool_labels, [self.org, self.other_org], 'both'
        )
        weights = await self._weights(self.other_org)
        self.assertEqual(weights.high, 4)
        mine = [await self.ticket(), await self.ticket()]
        # A start of the other organization, long ago and then now.
        for at, expected in (('1970-01-01', mine[0]), ('2999-01-01', mine[1])):
            async with self.pool.connection() as conn:
                await conn.execute(
                    'INSERT INTO tickets.share_pools VALUES'
                    " (%s, 'agents', '{}', %s) ON CONFLICT"
                    ' (organization_id, pool) DO UPDATE SET'
                    ' started_at = EXCLUDED.started_at',
                    (self.other_org, at),
                )
                turns = await order.load(
                    conn, [self.org, self.other_org], order.AGENTS
                )
                self.assertEqual(len(turns), 2)
            self.assertEqual(await self.take(pool), expected)

    async def test_a_rank_from_before_the_upgrade(self) -> None:
        ranked, beside = await self.ticket(), await self.ticket()
        running = await self.ticket()
        # The rank of this one comes from the ticket that goes after it.
        passed = await self.ticket()
        last = await self.ticket()
        await self.rank(last, passed)
        await self.rank(beside, None)
        await self.rank(ranked, None)
        await self.rank(running, None)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET rank_placed_by = NULL'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            # An agent made the last change of this one.
            await conn.execute(
                "UPDATE tickets.events SET actor_kind = 'agent'"
                " WHERE type = 'rank.changed' AND ticket_id = (SELECT id"
                ' FROM tickets.tickets WHERE organization_id = %s'
                ' AND short_id = %s)',
                (self.org, beside),
            )
            # This one runs during the upgrade, and then goes back.
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'running'"
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, running),
            )
        await tickets.initialize()
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'queued'"
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, running),
            )
        for placed in (ranked, running):
            self.assertEqual(
                (await self.place(placed))['rank_placed_by'], 'person'
            )
        for free in (beside, passed):
            place = await self.place(free)
            self.assertIsNotNone(place['backlog_rank'])
            self.assertIsNone(place['rank_placed_by'])

    async def _weights(self, org: str) -> typing.Any:
        async with self.pool.connection() as conn:
            return (await order.organization_weights(conn, [org]))[org]

    async def test_the_organization_sets_the_weights(self) -> None:
        response = await self.client.patch(
            f'/organizations/{self.org}',
            json=[
                {
                    'op': 'replace',
                    'path': '/initiative_weights',
                    'value': {
                        'low': 1,
                        'medium': 1,
                        'high': 3,
                        'no_initiative': 'high',
                    },
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        bucket, low = await self.ticket(), await self.ticket('LOW')
        place = await self.place(bucket)
        self.assertEqual((place['level'], place['weight']), ('high', 3))
        self.assertEqual(place['due_share'], 0.75)
        self.assertEqual((await self.place(low))['due_share'], 0.25)


class SharedAgentTests(OrderTestCase):
    async def test_no_initiative_starves_at_a_task_limit(self) -> None:
        """HIGH and LOW share an agent with one place, and MEDIUM uses
        another agent. LOW keeps its turn while the agent is busy."""
        await self.make_agent(
            'one', settings={'task_budget': '1', 'max_concurrent_tasks': 1}
        )
        high = [await self.ticket('HIGH', agent_slug='one') for _ in range(12)]
        low = await self.ticket('LOW', agent_slug='one')
        for _ in range(30):
            await self.ticket('MEDIUM')
        taken: list[str] = []
        for _ in range(8):
            # The agent has a free place, then it is busy.
            taken += [str(await self.take()) for _ in range(3)]
            await self.finish([t for t in taken if t in [*high, low]])
        self.assertIn(low, taken)
        self.assertIn(high[2], taken)

    async def test_a_new_claim_is_not_a_new_start(self) -> None:
        low, high = await self.ticket('LOW'), await self.ticket('HIGH')
        self.assertEqual(await self.take(), low)
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE harness.chains SET state = 'queued',"
                ' attempt = attempt + 1 WHERE organization_id = %s',
                (self.org,),
            )
        self.assertEqual({await self.take(), await self.take()}, {low, high})
        async with self.pool.connection() as conn:
            starts = await order.starts(conn, self.org, order.AGENTS)
        self.assertEqual(sum(starts.values()), 2)

    async def test_the_ticket_of_a_disabled_agent_is_last(self) -> None:
        await self.make_agent('off')
        off = await self.ticket('HIGH', agent_slug='off')
        low = await self.ticket('LOW')
        await self.graph.execute(
            'MATCH (a:Agent {{slug: {slug}, org_id: {org}}})'
            ' SET a.enabled = false RETURN a.id AS id',
            {'slug': 'off', 'org': self.org},
            ['id'],
        )
        self.assertEqual(await self.queued(), [low, off])
        self.assertIsNone((await self.place(off))['due_share'])
        self.assertEqual((await self.place(low))['due_share'], 1)
        self.assertEqual(await self.take_all(), [low])


class LabelOrderTests(OrderTestCase):
    async def test_an_initiative_for_other_runners_keeps_its_turn(
        self,
    ) -> None:
        """A runner without the label of the agent takes the others."""
        await self.make_agent(
            slug='gpu',
            settings={'task_budget': '1', 'required_labels': ['gpu']},
        )
        gpu = await self.make_pool(['general', 'gpu'], [self.org], 'gpu')
        waits = [await self.ticket('HIGH', agent_slug='gpu') for _ in range(2)]
        low = [await self.ticket('LOW') for _ in range(4)]
        self.assertEqual([await self.take(), await self.take()], low[:2])
        self.assertEqual(await self.take(gpu), waits[0])
        self.assertEqual(await self.take(gpu), waits[1])
        self.assertEqual(await self.take_all(), low[2:])


class PlaceTests(OrderTestCase):
    async def test_explains_the_place(self) -> None:
        for _ in range(2):
            await self.ticket('HIGH')
        low = await self.ticket('LOW')
        last = await self.ticket('LOW')
        await self.take()
        place = await self.place(last)
        self.assertEqual(
            place,
            {
                'pool': 'agents',
                'position': 3,
                'place': 2,
                'critical': False,
                'level': 'low',
                'weight': 1,
                'due_share': 0.2,
                'actual_share': 0,
                'waits_on': [],
                'backlog_rank': None,
                'rank_placed_by': None,
            },
        )
        self.assertEqual((await self.queued())[2], last)
        self.assertEqual((await self.place(low))['place'], 1)

    async def test_a_held_ticket_is_last(self) -> None:
        first = await self.person_ticket()
        held = await self.ticket(
            'HIGH',
            priority='urgent',
            requires=[{'short_id': first, 'gates': True}],
        )
        low = await self.ticket('LOW')
        self.assertEqual(await self.queued(), [first, low, held])
        place = await self.place(held)
        self.assertEqual(place['waits_on'], [first])
        self.assertIsNone(place['due_share'])

    async def test_a_started_ticket_has_no_place(self) -> None:
        ticket = await self.ticket()
        await self.take()
        self.act_as_user()
        response = await self.client.get(self.url(f'{ticket}/place'))
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'not_in_backlog')


class PersonOrderTests(OrderTestCase):
    async def start(self, short_id: str) -> None:
        self.act_as_user()
        response = await self.client.post(
            self.url(f'{short_id}/status'), json={'status': 'in_progress'}
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_people_take_turns_apart_from_agents(self) -> None:
        high = [await self.person_ticket('HIGH') for _ in range(3)]
        low = [await self.person_ticket('LOW') for _ in range(2)]
        await self.ticket('HIGH')
        await self.take()
        self.assertIsNone((await self.place(high[0]))['actual_share'])
        # A person can take a ticket that is not the next one.
        await self.start(low[0])
        self.assertEqual((await self.place(low[1]))['actual_share'], 1)
        self.assertEqual(await self.queued(), [*high, low[1]])

    async def test_critical_does_not_use_the_share(self) -> None:
        low = await self.person_ticket('LOW')
        await self.start(await self.person_ticket('LOW', priority='urgent'))
        self.assertIsNone((await self.place(low))['actual_share'])

    async def starts(self) -> int:
        async with self.pool.connection() as conn:
            return sum((await order.starts(conn, self.org, 'team:')).values())

    async def test_a_ticket_that_an_agent_had(self) -> None:
        ticket = await self.ticket('HIGH')
        await self.take()
        # The runner lets the chain go; its row stays.
        await self.finish([ticket])
        self.act_as_user()
        response = await self.client.post(
            self.url(f'{ticket}/hand-off'),
            json={'assignee_kind': 'person', 'assignee': self.email},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.claimed.clear()
        self.assertEqual((await self.place(ticket))['pool'], 'team')
        await self.start(ticket)
        self.assertEqual(await self.starts(), 1)

    async def test_a_blocked_ticket_that_starts_counts(self) -> None:
        ticket = await self.person_ticket()
        await self.client.post(
            self.url(f'{ticket}/status'),
            json={'status': 'blocked', 'reason': 'Waits'},
        )
        await self.start(ticket)
        self.assertEqual(await self.starts(), 1)

    async def test_the_last_start_resets_the_counters(self) -> None:
        await self.start(await self.person_ticket('LOW'))
        low = await self.person_ticket('LOW')
        high = await self.person_ticket('HIGH')
        self.assertEqual(await self.queued(), [low, high])

    async def test_only_the_first_start_counts(self) -> None:
        first, other = [await self.person_ticket('LOW') for _ in range(2)]
        await self.start(first)
        self.act_as_user()
        await self.client.post(
            self.url(f'{first}/status'),
            json={'status': 'blocked', 'reason': 'Waits'},
        )
        await self.start(first)
        self.assertEqual(await self.starts(), 1)
        self.assertEqual((await self.place(other))['actual_share'], 1)


class RankTests(OrderTestCase):
    async def test_ranks_merge_the_pools(self) -> None:
        """With no initiatives, the ranks give one order for all."""
        agent = [await self.ticket() for _ in range(2)]
        person = [await self.person_ticket() for _ in range(2)]
        want = [person[1], agent[1], agent[0], person[0]]
        after = None
        for short_id in want:
            await self.rank(short_id, after)
            after = short_id
        self.assertEqual(await self.queued(), want)
        self.assertEqual(await self.queued(group_by='run'), want)

    async def test_after_a_ticket_of_another_initiative(self) -> None:
        low = [await self.ticket('LOW') for _ in range(3)]
        high = [await self.ticket('HIGH') for _ in range(3)]
        shown = await self.queued()
        self.assertEqual(shown, [low[0], *high, *low[1:]])
        # After a HIGH ticket: behind the LOW ticket above it.
        await self.rank(low[2], high[1])
        self.assertEqual(await self.queued(), [low[0], *high, low[2], low[1]])
        # No ticket of its own is above: first in its initiative.
        await self.rank(high[2], low[0])
        self.assertEqual(
            [t for t in await self.queued() if t in high],
            [high[2], high[0], high[1]],
        )

    async def test_an_agent_does_not_move_the_place_of_a_person(self) -> None:
        one, two = await self.ticket(), await self.ticket()
        agent = ticket_store.Actor('agent', self.agent_id, 'harness')
        await self.store.rank(self.org, one, None, agent)
        self.assertEqual((await self.place(one))['rank_placed_by'], 'agent')
        await self.rank(one, None)
        self.assertEqual((await self.place(one))['rank_placed_by'], 'person')
        with self.assertRaises(ticket_store.PlacedByPerson):
            await self.store.rank(self.org, one, two, agent)
        with self.assertRaises(ticket_store.PlacedByPerson):
            await self.store.unrank(self.org, one, agent)
        self.assertEqual((await self.queued())[0], one)
        # The undo of a person lets the agent place it again.
        await self.client.delete(self.url(f'{one}/rank'))
        self.assertIsNone((await self.place(one))['rank_placed_by'])
        await self.store.rank(self.org, one, two, agent)


class QueryTests(OrderTestCase):
    async def test_the_claim_reads_no_more_than_it_needs(self) -> None:
        """An empty queue makes no row and takes no pool lock."""
        self.assertIsNone(await self.take())
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT count(*) FROM tickets.share_pools'
                ' WHERE organization_id = %s',
                (self.org,),
            )
            row = await cursor.fetchone()
        self.assertEqual(row, (0,))


class WorkNextTests(OrderTestCase):
    async def next(self) -> dict[str, typing.Any] | None:
        self.act_as_user()
        response = await self.client.get(self.url('next'))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['ticket']

    async def unassigned(
        self, initiative: str | None = None, **body: typing.Any
    ) -> str:
        return await self.ticket(
            initiative,
            agent_slug=None,
            assignee_kind='person',
            assignee=None,
            **body,
        )

    async def test_the_first_ticket_that_the_caller_can_start(self) -> None:
        self.assertIsNone(await self.next())
        await self.ticket('HIGH')  # of an agent
        self.assertIsNone(await self.next())
        mine = await self.person_ticket('LOW')
        free = await self.unassigned('HIGH')
        found = await self.next()
        assert found is not None
        self.assertEqual(found['short_id'], mine)
        self.assertEqual(
            (found['initiative']['key'], found['initiative']['level']),
            ('LOW', 'low'),
        )
        await self.client.post(
            self.url(f'{mine}/status'), json={'status': 'in_progress'}
        )
        found = await self.next()
        assert found is not None
        self.assertEqual((found['short_id'], found['assignee']), (free, None))

    async def test_a_ticket_that_waits_on_a_decision(self) -> None:
        await self.person_ticket('HIGH', labels=['parked'])
        undecided = await self.person_ticket()
        self.assertIsNone(await self.next())
        await self.rank(undecided, None)
        found = await self.next()
        assert found is not None
        self.assertEqual(found['short_id'], undecided)
        self.assertIsNone(found['initiative'])

    async def test_a_ticket_of_another_person_or_team(self) -> None:
        other = await self.unassigned('HIGH', team=self.team_id)
        self.assertIsNone(await self.next())
        await self.join_team()
        found = await self.next()
        assert found is not None
        self.assertEqual(found['short_id'], other)
        await self.store.hand_off(
            self.org,
            other,
            ticket_store.HandOff('person', self.member),
            ticket_store.Actor('human', self.email, 'web'),
        )
        self.assertIsNone(await self.next())

    async def test_the_level_changes_the_target(self) -> None:
        async def targets() -> dict[str, float]:
            body = (await self.client.get(self.url('todo'))).json()
            return {t['short_id']: t['target_hours'] for t in body['tickets']}

        tickets = {
            key: await self.person_ticket(key)
            for key in ('LOW', 'MEDIUM', 'HIGH', None)
        }
        for short_id in tickets.values():
            await self.client.post(
                self.url(f'{short_id}/status'),
                json={'status': 'needs_review'},
            )
        self.assertEqual(
            await targets(),
            dict(zip(tickets.values(), (48, 24, 12, 24), strict=True)),
        )
        response = await self.client.patch(
            f'/organizations/{self.org}',
            json=[
                {
                    'op': 'replace',
                    'path': '/stage_targets/by_level/high',
                    'value': 0.25,
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await targets())[tickets['HIGH']], 6)
        # A caller without initiative:read gets no factor (PRD I2).
        self.permissions = set(self.permissions) - {'initiative:read'}
        self.assertEqual(set((await targets()).values()), {24})
        body = (await self.client.get(self.url('todo'))).json()
        self.assertIsNone(body['targets']['by_level'])

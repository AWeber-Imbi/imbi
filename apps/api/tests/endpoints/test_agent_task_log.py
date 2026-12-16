"""Tests for the permanent agent task log in ClickHouse (ADR 0020).

These write through the real code and read the rows back from the live
ClickHouse that ``root:services`` boots.
:func:`apps.api.tests.support.sink_to_clickhouse` puts each publish
straight into its table, as the Iggy sink would.
"""

import datetime
import decimal
import typing
import uuid
from unittest import mock

from apps.api.tests import support
from apps.api.tests.endpoints import (
    test_agent_task_harness,
    test_agent_tasks,
)
from imbi.api import tickets
from imbi.api.endpoints import _feed
from imbi.api.tickets import sweeper
from imbi.common import clickhouse, iggy
from imbi.common.clickhouse import client
from scripts import ticket_client


class ClickHouseTestCase(test_agent_tasks.AgentTaskTestCase):
    """Agent task fixtures with a private ClickHouse client."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # The ClickHouse client binds to the loop that opened it, and each
        # test has its own loop, so each test takes its own client.
        previous = client.Clickhouse._instance
        client.Clickhouse._instance = None

        async def restore() -> None:
            await clickhouse.aclose()
            client.Clickhouse._instance = previous

        self.addAsyncCleanup(restore)
        await clickhouse.initialize()
        await clickhouse.setup_schema()
        sink = support.sink_to_clickhouse()
        sink.__enter__()
        self.addCleanup(sink.__exit__, None, None, None)

    async def stored_events(self, task_id: str) -> list[dict[str, typing.Any]]:
        """Return the ClickHouse rows of a task, with duplicates."""
        return await clickhouse.query(
            'SELECT * FROM imbi.ticket_events'
            ' WHERE ticket_id = {task_id:String} ORDER BY seq',
            {'task_id': task_id},
        )

    async def postgres_events(
        self, task_id: str
    ) -> list[dict[str, typing.Any]]:
        return await self.store.events(uuid.UUID(task_id), 0, 1000)


class PublishTests(ClickHouseTestCase):
    async def test_every_event_reaches_clickhouse_once(self) -> None:
        await self.make_agent()
        task = (await self.create_task(project_ids=[self.project_id])).json()
        for action in ('pause', 'resume', 'cancel'):
            response = await self.client.post(self.url(f'T-1/{action}'))
            self.assertEqual(response.status_code, 200, response.text)

        expected = await self.postgres_events(task['id'])
        stored = await self.stored_events(task['id'])
        self.assertEqual(len(expected), 8)
        self.assertEqual(
            [row['seq'] for row in stored], [e['seq'] for e in expected]
        )
        for event, row in zip(expected, stored, strict=True):
            self.assertEqual(row['event_id'], str(event['event_id']))
            self.assertEqual(row['type'], event['type'])
            self.assertEqual(row['organization_id'], self.org)
            self.assertEqual(row['short_id'], 'T-1')
            self.assertEqual(row['agent_id'], task['agent_id'])
            self.assertEqual(row['agent_version'], 3)
            self.assertEqual(row['project_id'], self.project_id)
            self.assertEqual(row['actor_id'], self.email)
            self.assertEqual(row['channel'], 'web')
            self.assertEqual(clickhouse.as_utc(row['at']), event['at'])

    async def test_publish_failure_does_not_fail_the_write(self) -> None:
        await self.make_agent()
        failing = mock.AsyncMock(side_effect=RuntimeError('Iggy is down'))
        with mock.patch.object(iggy, 'publish_rows', failing):
            response = await self.create_task()
        self.assertEqual(response.status_code, 201, response.text)
        failing.assert_awaited_once()
        self.assertEqual(await self.stored_events(response.json()['id']), [])
        self.assertEqual(
            len(await self.postgres_events(response.json()['id'])), 1
        )


class FeedTests(ClickHouseTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.enterContext(
            mock.patch.object(_feed, 'SETTLE', datetime.timedelta(seconds=-60))
        )

    async def feed(self, **params: typing.Any) -> dict[str, typing.Any]:
        response = await self.client.get(self.url('feed'), params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_reads_each_event_once_in_order(self) -> None:
        await self.make_agent()
        start = await self.feed()
        self.assertEqual([], start['data'])
        task = (await self.create_task()).json()
        await self.create_task()
        for action in ('pause', 'resume', 'cancel'):
            response = await self.client.post(self.url(f'T-1/{action}'))
            self.assertEqual(response.status_code, 200, response.text)
        # The sweep can publish an event again.
        await tickets.log.publish(
            {**task, 'organization_id': self.org},
            await self.postgres_events(task['id']),
        )
        seen: list[dict[str, typing.Any]] = []
        page = {**start, 'has_more': True}
        while page['has_more']:
            page = await self.feed(after=page['cursor'], limit=2)
            seen.extend(page['data'])
        self.assertEqual(
            [
                str(e['event_id'])
                for e in await self.postgres_events(task['id'])
            ],
            [e['event_id'] for e in seen if e['short_id'] == 'T-1'],
        )
        self.assertEqual(len(seen), len({e['event_id'] for e in seen}))
        self.assertIn('T-2', {e['short_id'] for e in seen})
        for event in seen:
            self.assertEqual(
                event['type'] == 'state.changed', event['status'] is not None
            )

    async def test_filters(self) -> None:
        await self.make_agent()
        start = (await self.feed())['cursor']
        await self.create_task()
        await self.create_task()
        page = await self.feed(
            after=start, ticket='t-2', type=['ticket.created', 'reopened']
        )
        self.assertEqual(
            [('T-2', 'ticket.created')],
            [(e['short_id'], e['type']) for e in page['data']],
        )
        response = await self.client.get(
            self.url('feed'), params={'ticket': 'T-99'}
        )
        self.assertEqual(404, response.status_code)

    async def test_has_comments_but_no_session_turns(self) -> None:
        await self.make_agent()
        await self.create_task()
        start = (await self.feed())['cursor']
        turns = [
            tickets.NewEvent(
                event_id=uuid.uuid4(),
                type='turn',
                payload={'kind': 'text', 'body': 'Hi'},
                actor=actor,
            )
            for actor in (
                tickets.Actor('agent', 'triage', 'harness'),
                tickets.Actor('human', self.email, 'web'),
            )
        ]
        await self.store.append_events(self.org, 'T-1', turns, None)
        page = await self.feed(after=start)
        self.assertEqual(
            [('turn', 'human')],
            [(e['type'], e['actor_kind']) for e in page['data']],
        )


class LastNoticeTests(ClickHouseTestCase):
    async def test_last_notices_reads_the_newest_warning(self) -> None:
        await self.make_agent()
        task = (await self.create_task()).json()
        actor = tickets.Actor('agent', 'triage', 'harness')
        turns = [
            tickets.NewEvent(
                event_id=uuid.uuid4(),
                type='turn',
                payload={'kind': kind, 'body': body},
                actor=actor,
            )
            for kind, body in (
                ('warning', 'The first warning.'),
                ('warning', 'The selection failed: 405'),
                ('text', 'I stopped.'),
            )
        ]
        await self.store.append_events(self.org, 'T-1', turns, None)
        self.assertEqual(
            await tickets.log.last_notices(self.org, [task['id'], 'other']),
            {task['id']: 'The selection failed: 405'},
        )
        # The organization scopes the read.
        self.assertEqual(
            await tickets.log.last_notices('other-org', [task['id']]), {}
        )
        self.assertEqual(await tickets.log.last_notices(self.org, []), {})

    async def test_last_notices_never_raises(self) -> None:
        failing = mock.AsyncMock(side_effect=RuntimeError('down'))
        with mock.patch.object(clickhouse, 'query', failing):
            self.assertEqual(
                await tickets.log.last_notices(self.org, ['x']), {}
            )


class SweepTests(ClickHouseTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.make_agent()
        self.task = (await self.create_task()).json()
        # The pause events never reach ClickHouse.
        failing = mock.AsyncMock(side_effect=RuntimeError('Iggy is down'))
        with mock.patch.object(iggy, 'publish_rows', failing):
            response = await self.client.post(self.url('T-1/pause'))
        self.assertEqual(response.status_code, 200, response.text)

    async def get_log(
        self, **params: typing.Any
    ) -> list[dict[str, typing.Any]]:
        response = await self.client.get(self.url('T-1/events'), params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_sweep_republishes_missing_rows(self) -> None:
        stored = await self.stored_events(self.task['id'])
        self.assertEqual([row['seq'] for row in stored], [1])
        result = await sweeper.sweep_once(self.store)
        self.assertGreaterEqual(result.republished_events, 2)
        stored = await self.stored_events(self.task['id'])
        self.assertEqual([row['seq'] for row in stored], [1, 2, 3])
        # A complete open task is not archived.
        await sweeper.sweep_once(self.store)
        task = await self.store.get(self.org, 'T-1')
        assert task is not None
        self.assertIsNone(task['log_archived_at'])
        self.assertEqual(len(await self.postgres_events(self.task['id'])), 3)
        self.assertEqual(len(await self.stored_events(self.task['id'])), 3)

    async def test_one_failed_task_does_not_stop_the_sweep(self) -> None:
        failing = mock.AsyncMock(side_effect=RuntimeError('Iggy is down'))
        with mock.patch.object(iggy, 'publish_rows', failing):
            other = (await self.create_task()).json()
        self.assertEqual(await self.stored_events(other['id']), [])
        # The sweep goes by task id, so the lower id is swept first.
        first, last = sorted((self.task['id'], other['id']))
        stored_seqs = sweeper.log.stored_seqs

        async def fail_first(task: dict[str, typing.Any]) -> set[int]:
            if str(task['id']) == first:
                raise RuntimeError('ClickHouse is down')
            return await stored_seqs(task)

        with mock.patch.object(sweeper.log, 'stored_seqs', fail_first):
            result = await sweeper.sweep_once(self.store)
        self.assertGreaterEqual(result.republished_events, 1)
        self.assertEqual(
            [row['seq'] for row in await self.stored_events(last)],
            [event['seq'] for event in await self.postgres_events(last)],
        )

    async def test_one_failed_session_close_does_not_stop_the_sweep(
        self,
    ) -> None:
        stale = [
            {
                'id': uuid.uuid4(),
                'organization_id': self.org,
                'short_id': 'T-1',
            }
            for _ in range(2)
        ]
        close = mock.AsyncMock(side_effect=RuntimeError('Postgres is down'))
        with (
            mock.patch.object(
                self.store,
                'stale_sessions',
                mock.AsyncMock(return_value=stale),
            ),
            mock.patch.object(self.store, 'close_session', close),
        ):
            result = await sweeper.sweep_once(self.store)
        self.assertEqual(close.await_count, 2)
        self.assertEqual(result.closed_sessions, 0)

    async def test_archive_moves_the_log_to_clickhouse(self) -> None:
        response = await self.client.post(self.url('T-1/cancel'))
        self.assertEqual(response.json()['status'], 'closed')
        before = await self.get_log()
        page = await self.get_log(after_seq=1, limit=2)
        self.assertEqual([e['seq'] for e in before], [1, 2, 3, 4, 5, 6])

        # The first round only republishes; the task is not complete.
        await sweeper.sweep_once(self.store)
        task = await self.store.get(self.org, 'T-1')
        assert task is not None
        self.assertIsNone(task['log_archived_at'])

        await sweeper.sweep_once(self.store)
        task = await self.store.get(self.org, 'T-1')
        assert task is not None
        self.assertIsNotNone(task['log_archived_at'])
        self.assertEqual(await self.postgres_events(self.task['id']), [])
        self.assertEqual(await self.get_log(), before)
        self.assertEqual(await self.get_log(after_seq=1, limit=2), page)
        self.assertEqual(await self.get_log(after_seq=6), [])
        # An archived task is not swept again.
        self.assertFalse(await self.store.archive(task['id'], 6))

    async def test_last_agent_turn_reads_the_archive(self) -> None:
        await self.without_review()
        actor = tickets.Actor('agent', 'triage', 'harness')
        turn = tickets.NewEvent(
            event_id=uuid.uuid4(),
            type='turn',
            payload={'body': 'I could not read the secret.'},
            actor=actor,
        )
        await self.store.append_events(self.org, 'T-1', [turn], None)
        await self.store.set_outcome(
            self.org, 'T-1', 'failed_external', 'secret_refused', actor
        )
        # Read the task before the archive, as a retry can.
        stale = await self.store.get(self.org, 'T-1')
        assert stale is not None
        await sweeper.sweep_once(self.store)
        await sweeper.sweep_once(self.store)
        self.assertEqual(await self.postgres_events(self.task['id']), [])
        self.assertIsNone(stale['log_archived_at'])
        self.assertEqual(
            await self.store.last_agent_turn(stale),
            'I could not read the secret.',
        )

    async def test_archived_last_agent_turn_skips_thinking(self) -> None:
        await self.without_review()
        actor = tickets.Actor('agent', 'triage', 'harness')
        turns = [
            tickets.NewEvent(
                event_id=uuid.uuid4(),
                type='turn',
                payload={'kind': kind, 'body': body},
                actor=actor,
            )
            for kind, body in (
                ('text', 'I opened the pull request.'),
                ('thinking', 'I am checking what the writer returned.'),
            )
        ]
        await self.store.append_events(self.org, 'T-1', turns, None)
        await self.store.set_outcome(
            self.org, 'T-1', 'done_acted', None, actor
        )
        await sweeper.sweep_once(self.store)
        await sweeper.sweep_once(self.store)
        task = await self.store.get(self.org, 'T-1')
        assert task is not None
        self.assertIsNotNone(task['log_archived_at'])
        self.assertEqual(
            await self.store.last_agent_turn(task),
            'I opened the pull request.',
        )

    async def test_sweep_republishes_usage_rows(self) -> None:
        actor = tickets.Actor('agent', 'agent-1', 'harness')
        prices: dict[str, decimal.Decimal | None] = {
            'input_cost_per_million': decimal.Decimal(3),
            'output_cost_per_million': decimal.Decimal(15),
            'cache_read_cost_per_million': None,
            'cache_write_cost_per_million': None,
            'cache_write_1h_cost_per_million': None,
        }
        failing = mock.AsyncMock(side_effect=RuntimeError('Iggy is down'))
        with mock.patch.object(iggy, 'publish_rows', failing):
            _task, row, _created = await self.store.report_usage(
                self.org,
                'T-1',
                tickets.Usage('u-1', 'opus', 1000, 100, None, None, None),
                prices,
                actor=actor,
                system=actor,
            )
        query = (
            'SELECT * FROM imbi.agent_usage WHERE task_id = {task_id:String}'
        )
        params = {'task_id': self.task['id']}
        self.assertEqual(await clickhouse.query(query, params), [])
        result = await sweeper.sweep_once(self.store)
        self.assertGreaterEqual(result.republished_reports, 1)
        (stored,) = await clickhouse.query(query, params)
        self.assertEqual(stored['report_id'], str(row['id']))
        self.assertEqual(stored['model_id'], 'opus')
        self.assertEqual(stored['tokens_in'], 1000)
        self.assertIsNone(stored['cache_read_tokens'])
        self.assertEqual(stored['input_cost_per_million'], 3)
        self.assertIsNone(stored['cache_read_cost_per_million'])
        self.assertEqual(stored['cost'], decimal.Decimal('0.0045'))
        self.assertEqual(stored['short_id'], 'T-1')


class ReferenceClientTests(
    test_agent_task_harness.HarnessTestCase, ClickHouseTestCase
):
    """The reference client drives a task from ``queued`` to ``closed``."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.slug = f'opus-{uuid.uuid4().hex[:8]}'
        await self.make_model(self.slug, self.slug)

    async def test_run_task_end_to_end(self) -> None:
        harness = ticket_client.HarnessClient(self.client, self.org, 'T-1')
        state = await ticket_client.run_task(harness, model_id=self.slug)
        # A person made T-1, so it goes to its owner for review.
        self.assertEqual(state['status'], 'needs_review')
        self.assertIsNone(state['outcome'])
        self.assertEqual(state['phase'], 'done')

        expected = await self.postgres_events(self.task['id'])
        self.assertEqual(
            [e['type'] for e in expected],
            [
                'ticket.created',
                'session.opened',
                'state.changed',
                'phase.changed',
                'turn',
                'tool.called',
                'usage.reported',
                'todos.updated',
                'check.reported',
                'phase.changed',
                'turn',
                'session.closed',
                'handed_off',
                'state.changed',
            ],
        )
        # Every Postgres event has exactly one ClickHouse row.
        stored = await self.stored_events(self.task['id'])
        self.assertEqual(
            [(row['seq'], row['event_id']) for row in stored],
            [(e['seq'], str(e['event_id'])) for e in expected],
        )

        # The usage totals in Postgres match ClickHouse.
        task = await self.task_row()
        (usage,) = await clickhouse.query(
            'SELECT sum(tokens_in) AS tokens_in,'
            ' sum(tokens_out) AS tokens_out,'
            ' sum(cache_read_tokens) AS cache_read_tokens,'
            ' sum(cache_write_tokens) AS cache_write_tokens,'
            ' sum(cost) AS cost, count() AS reports'
            ' FROM imbi.agent_usage WHERE task_id = {task_id:String}',
            {'task_id': self.task['id']},
        )
        self.assertEqual(usage['reports'], 1)
        for column in (
            'tokens_in',
            'tokens_out',
            'cache_read_tokens',
            'cache_write_tokens',
        ):
            self.assertEqual(usage[column], task[column], column)
        self.assertEqual(usage['cost'], task['cost_total'])
        self.assertGreater(task['cost_total'], 0)

    async def test_run_task_with_a_request_leaves_it_blocked(self) -> None:
        harness = ticket_client.HarnessClient(self.client, self.org, 'T-1')
        state = await ticket_client.run_task(
            harness, model_id=self.slug, ask=True
        )
        self.assertEqual(state['status'], 'blocked')
        self.assertEqual((await self.task_row())['status'], 'blocked')

    async def test_run_task_rich_writes_every_conversation_event(
        self,
    ) -> None:
        harness = ticket_client.HarnessClient(self.client, self.org, 'T-1')
        state = await ticket_client.run_rich_task(harness, model_id=self.slug)
        self.assertEqual(state['status'], 'needs_review')
        events = await self.postgres_events(self.task['id'])
        payloads = [e['payload'] for e in events]
        kinds = [p.get('kind') for p in payloads if 'kind' in p]
        self.assertIn('thinking', kinds)
        self.assertIn('warning', kinds)
        self.assertEqual([p['part'] for p in payloads if 'part' in p], [1, 2])
        task_call = next(p for p in payloads if p.get('tool') == 'Task')
        nested = [
            e
            for e in events
            if e['payload'].get('parent_call_id') == task_call['call_id']
        ]
        self.assertEqual(
            [e['actor_kind'] for e in nested], ['subagent', 'subagent']
        )
        self.assertIn(
            'rich_events_written',
            [
                e['payload'].get('reason')
                for e in events
                if e['type'] == 'session.closed'
            ],
        )


class StaleSessionTests(
    test_agent_task_harness.HarnessTestCase, ClickHouseTestCase
):
    agent_settings: typing.ClassVar[dict[str, typing.Any]] = {
        'max_concurrent_tasks': 2
    }

    async def backdate(self, session_id: str, opened: int, beat: int) -> None:
        """Move a session's opened_at and heartbeat_at minutes back."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.sessions'
                ' SET opened_at = NOW() - make_interval(mins => %s),'
                ' heartbeat_at = NOW() - make_interval(mins => %s)'
                ' WHERE id = %s',
                (opened, beat, uuid.UUID(session_id)),
            )

    async def test_sweep_closes_stale_sessions(self) -> None:
        self.act_as_user()
        for _ in range(2):
            await self.create_task()
        self.act_as(self.account)
        stale = (await self.open_session())['session']
        fresh = (await self.open_session(short_id='T-2'))['session']
        # The heartbeat, not the open time, is the last sign of life.
        await self.backdate(stale['id'], opened=10, beat=6)
        await self.backdate(fresh['id'], opened=10, beat=1)
        response = await self.post('sessions', {'session_key': 'c'}, 'T-3')
        self.assertEqual(response.status_code, 409, response.text)

        result = await sweeper.sweep_once(self.store)
        self.assertGreaterEqual(result.closed_sessions, 1)
        task = await self.task_row()
        self.assertEqual(task['status'], 'queued')
        events = await self.events()
        self.assertEqual(
            [e['type'] for e in events[-2:]],
            ['session.closed', 'state.changed'],
        )
        self.assertEqual(
            events[-2]['payload'],
            {'session_id': stale['id'], 'reason': 'heartbeat_lost'},
        )
        self.assertEqual(events[-2]['actor_kind'], 'system')
        self.assertEqual(
            events[-1]['payload'],
            {'from': 'running', 'to': 'queued', 'reason': 'session_closed'},
        )
        # The fresh session is not touched.
        state = await self.post(
            f'sessions/{fresh["id"]}/heartbeat', None, 'T-2'
        )
        self.assertEqual(state.status_code, 200, state.text)
        self.assertEqual(state.json()['status'], 'running')
        # The stale session no longer counts toward the limit.
        response = await self.post('sessions', {'session_key': 'c'}, 'T-3')
        self.assertEqual(response.status_code, 201, response.text)

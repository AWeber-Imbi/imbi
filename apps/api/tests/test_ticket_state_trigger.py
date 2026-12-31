"""Tests for the ``ticket_state_changed`` workflow trigger.

These run against the live Postgres that ``root:services`` boots.
"""

import asyncio
import datetime
import decimal
import typing
import unittest
import uuid
from unittest import mock

import pydantic
from psycopg.types import json as pg_json

from apps.api.tests import support
from apps.api.tests.endpoints.test_workflow_runs import HeldRunStore
from imbi.api import swarms, workflows
from imbi.api.workflows import runs as runs_module
from imbi.api.workflows import ticket_trigger, tickets
from imbi.common.workflows.registry import (
    ticket_fields_changed,
    ticket_labels_changed,
    ticket_state_changed,
)

# ``activated_at`` comes from the Postgres clock and the change time from
# the test clock. Fixed times far from now keep their order when the two
# clocks are not the same.
CLOSED_AFTER_ACTIVATION = datetime.datetime(2999, 1, 1, tzinfo=datetime.UTC)
CLOSED_BEFORE_ACTIVATION = datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC)


def _task(**changes: typing.Any) -> dict[str, typing.Any]:
    return {
        'id': uuid.uuid4(),
        'short_id': 'T-7',
        'agent_id': 'mender',
        'outcome': 'failed_external',
        'title': 'Fix the build',
        'cost_total': decimal.Decimal('1.250000'),
        'projects': [{'project_id': 'p1', 'project_slug': 'web'}],
        'outcome_reason': None,
        'origin_kind': 'human',
        'origin': {'kind': 'human'},
        'chain_id': None,
        'owner': 'owner@example.com',
        'assignee_kind': 'agent',
        'assignee': None,
        'description': 'The build fails on main.',
        **changes,
    }


class FakeTasks:
    """Returns chain roots and outbox rows from dicts, as the
    ``TicketStore``."""

    def __init__(self) -> None:
        self.roots: dict[uuid.UUID, dict[str, typing.Any]] = {}
        self.changes: dict[uuid.UUID, list[dict[str, typing.Any]]] = {}
        self.started: list[uuid.UUID] = []
        self.pending_comments: dict[
            uuid.UUID, list[dict[str, typing.Any]]
        ] = {}
        self.comments_done: list[uuid.UUID] = []
        self.pending_fields: dict[uuid.UUID, list[dict[str, typing.Any]]] = {}
        self.fields_done: list[uuid.UUID] = []
        #: The comments written by ``reply``, one per comment key.
        self.replies: list[dict[str, typing.Any]] = []
        self.reply_error: Exception | None = None

    async def reply(
        self,
        organization_id: str,
        short_id: str,
        body: str,
        actor: typing.Any,
        *,
        comment_key: str | None = None,
    ) -> dict[str, typing.Any]:
        """Write a comment once per ``comment_key``, as the store
        does."""
        if self.reply_error is not None:
            raise self.reply_error
        if not any(r['comment_key'] == comment_key for r in self.replies):
            self.replies.append(
                {
                    'organization_id': organization_id,
                    'short_id': short_id,
                    'body': body,
                    'actor': actor,
                    'comment_key': comment_key,
                }
            )
        return {}

    def fields(
        self,
        task: dict[str, typing.Any],
        *changes: tuple[str, typing.Any, typing.Any],
        status: str = 'open',
        created_at: datetime.datetime = CLOSED_AFTER_ACTIVATION,
        by_person: bool = False,
    ) -> dict[str, typing.Any]:
        """Add a ``fields_outbox`` row for ``task`` with each
        ``(field, from, to)`` of ``changes`` and return it."""
        row = {
            'by_person': by_person,
            'id': uuid.uuid4(),
            'ticket_id': task['id'],
            'status': status,
            'changes': [
                {'field': field, 'from': old, 'to': new}
                for field, old, new in changes
                or [('stage', 'triage', 'implementing')]
            ],
            'created_at': created_at,
        }
        self.pending_fields.setdefault(task['id'], []).append(row)
        return row

    def labels(
        self,
        task: dict[str, typing.Any],
        added: list[str] | None = None,
        removed: list[str] | None = None,
        created_at: datetime.datetime = CLOSED_AFTER_ACTIVATION,
        by_person: bool = False,
    ) -> dict[str, typing.Any]:
        """Add a ``fields_outbox`` row for ``task`` that only changed
        labels and return it."""
        row = {
            'by_person': by_person,
            'id': uuid.uuid4(),
            'ticket_id': task['id'],
            'status': 'open',
            'changes': [],
            'labels': {'added': added or [], 'removed': removed or []},
            'created_at': created_at,
        }
        self.pending_fields.setdefault(task['id'], []).append(row)
        return row

    async def field_changes(
        self, task_id: uuid.UUID
    ) -> list[dict[str, typing.Any]]:
        done = set(self.fields_done)
        return [
            f
            for f in self.pending_fields.get(task_id, [])
            if f['id'] not in done
        ]

    async def field_changes_started(self, change_ids: list[uuid.UUID]) -> None:
        self.fields_done.extend(change_ids)

    def comment(
        self,
        task: dict[str, typing.Any],
        body: str = 'Looks good, go ahead.',
        status: str = 'needs_review',
        created_at: datetime.datetime = CLOSED_AFTER_ACTIVATION,
    ) -> dict[str, typing.Any]:
        """Add a ``comment_outbox`` row for ``task`` and return it."""
        row = {
            'id': uuid.uuid4(),
            'ticket_id': task['id'],
            'seq': 9,
            'status': status,
            'body': body,
            'author': 'person@example.com',
            'channel': 'slack',
            'created_at': created_at,
        }
        self.pending_comments.setdefault(task['id'], []).append(row)
        return row

    async def comments(
        self, task_id: uuid.UUID
    ) -> list[dict[str, typing.Any]]:
        done = set(self.comments_done)
        return [
            c
            for c in self.pending_comments.get(task_id, [])
            if c['id'] not in done
        ]

    async def comments_started(self, comment_ids: list[uuid.UUID]) -> None:
        self.comments_done.extend(comment_ids)

    def change(
        self,
        task: dict[str, typing.Any],
        from_state: str | None = 'running',
        to_state: str = 'closed',
        created_at: datetime.datetime = CLOSED_AFTER_ACTIVATION,
        outcome: str | None = None,
        agent_id: str | None = None,
        reason: str | None = None,
        from_assignee_kind: str | None = None,
        from_assignee: str | None = None,
        legacy: bool = False,
        by_person: bool = False,
    ) -> dict[str, typing.Any]:
        """Add an outbox row for a change of ``task`` and return it.
        ``agent_id`` defaults to the agent of ``task``, and the holder
        after the change to the holder of ``task``. A ``legacy`` row,
        of a release before 2.67.0, has no holder after the change."""
        person = task['assignee_kind'] == 'person'
        holder = task['assignee'] if person else task['agent_id']
        row = {
            'to_assignee_kind': None if legacy else task['assignee_kind'],
            'to_assignee': None if legacy else holder,
            'id': uuid.uuid4(),
            'ticket_id': task['id'],
            'from_state': from_state,
            'to_state': to_state,
            'outcome': outcome,
            'reason': reason,
            'agent_id': agent_id or task['agent_id'],
            'from_assignee_kind': from_assignee_kind,
            'from_assignee': from_assignee,
            'by_person': by_person,
            'created_at': created_at,
        }
        self.changes.setdefault(task['id'], []).append(row)
        return row

    async def state_changes(
        self, task_id: uuid.UUID
    ) -> list[dict[str, typing.Any]]:
        started = set(self.started)
        return [
            c for c in self.changes.get(task_id, []) if c['id'] not in started
        ]

    async def chain_root(
        self, task: dict[str, typing.Any]
    ) -> dict[str, typing.Any] | None:
        chain_id = task['chain_id'] or task['id']
        return task if chain_id == task['id'] else self.roots.get(chain_id)

    async def triggers_started(self, change_ids: list[uuid.UUID]) -> None:
        self.started.extend(change_ids)


class FakeGraph:
    """Returns the slugs of the org and the agent of a task."""

    async def execute(
        self, _query: str, params: dict[str, str], _columns: list[str]
    ) -> list[dict[str, str]]:
        return [{'org_slug': '"eng"', 'agent_slug': f'"{params["agent"]}"'}]


class ParamsTestCase(unittest.TestCase):
    def test_unknown_state_is_refused(self) -> None:
        for state in ('open_', 'started', 'done'):
            with self.assertRaises(pydantic.ValidationError):
                ticket_state_changed.Params.model_validate({'states': [state]})

    def test_unknown_outcome_is_refused(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            ticket_state_changed.Params.model_validate({'outcomes': ['done']})

    def test_unknown_type_is_refused(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            ticket_state_changed.Params.model_validate({'types': ['story']})


class FieldsParamsTestCase(unittest.TestCase):
    def test_to_values_keep_their_type(self) -> None:
        params = ticket_fields_changed.Params.model_validate(
            {'to_values': ['implementing', '', None, 3, True]}
        )
        self.assertEqual(params.to_values, ['implementing', '', None, 3, True])
        self.assertIsInstance(params.to_values[4], bool)

    def test_nested_value_is_refused(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            ticket_fields_changed.Params.model_validate({'to_values': [['a']]})

    def test_sample_output_is_valid(self) -> None:
        ticket_fields_changed.Output.model_validate(
            ticket_fields_changed.STEP.sample_output
        )


class LabelsParamsTestCase(unittest.TestCase):
    def test_labels_are_normalized(self) -> None:
        params = ticket_labels_changed.Params.model_validate(
            {'added': ['Ticket Flow', 'ticket_flow'], 'removed': [' API ']}
        )
        self.assertEqual(params.added, ['ticket-flow'])
        self.assertEqual(params.removed, ['api'])

    def test_label_without_a_letter_is_refused(self) -> None:
        with self.assertRaises(pydantic.ValidationError):
            ticket_labels_changed.Params.model_validate({'added': ['--']})

    def test_sample_output_is_valid(self) -> None:
        ticket_labels_changed.Output.model_validate(
            ticket_labels_changed.STEP.sample_output
        )

    def test_step_is_a_trigger_with_one_port(self) -> None:
        step = ticket_labels_changed.STEP
        self.assertTrue(step.trigger)
        self.assertEqual(step.category, 'trigger')
        self.assertEqual(step.required_permissions({}), {'ticket:read'})


class TaskTriggerTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        suffix = uuid.uuid4().hex[:10]
        self.org = f'wft-{suffix}'
        self.slug = f'wf-{suffix}'
        await workflows.initialize()
        # The lineage count reads swarms.runs.
        await swarms.initialize()
        self.pool = workflows.create_pool()
        await self.pool.open()
        self.addAsyncCleanup(self._cleanup)
        self.definitions = workflows.WorkflowStore(self.pool)
        await self.definitions.create(
            self.org,
            self.slug,
            workflows.Definition(
                name='Follow up',
                description='',
                owner_team_id='team',
                graph={'nodes': [], 'edges': []},
                settings={},
                validation={'issues': []},
                author='ops@example.com',
            ),
        )
        self.tasks = FakeTasks()
        self.trigger = ticket_trigger.TaskTrigger(
            self.definitions,
            HeldRunStore(self.pool),
            typing.cast(typing.Any, self.tasks),
            lambda: typing.cast(typing.Any, FakeGraph()),
        )

    async def _cleanup(self) -> None:
        async with self.pool.connection() as conn:
            for table in (
                'workflow_runtime.runs',
                'workflows.trigger_bindings',
                'workflows.workflows',
            ):
                await conn.execute(
                    f'DELETE FROM {table} WHERE organization_id = %s',
                    (self.org,),
                )
        await self.pool.close()

    async def _activate(
        self, kind: str = ticket_trigger.KIND, **params: typing.Any
    ) -> None:
        await self.definitions.activate(
            self.org,
            self.slug,
            1,
            'ops@example.com',
            [workflows.Trigger('done', kind, params)],
        )

    async def _runs(self) -> list[dict[str, typing.Any]]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT trigger_node_id, origin_kind, origin_id, origin,'
                ' payload FROM workflow_runtime.runs'
                ' WHERE organization_id = %s ORDER BY created_at',
                (self.org,),
            )
            names = [c.name for c in cur.description or []]
            return [
                dict(zip(names, r, strict=True)) for r in await cur.fetchall()
            ]

    async def _trigger(
        self, task: dict[str, typing.Any], **change: typing.Any
    ) -> dict[str, typing.Any]:
        """Add a change of ``task``, call the trigger, and return the
        change."""
        row = self.tasks.change(task, **change)
        await self.trigger(task)
        return row

    async def test_close_starts_one_run(self) -> None:
        await self._activate(
            agent_id='mender', outcomes=['failed_external', 'failed_at_gate']
        )
        task = _task(organization_id=self.org)
        config = mock.Mock(ui_url='https://imbi.example.com')
        with mock.patch.object(
            tickets.settings, 'get_server_config', return_value=config
        ):
            await self._trigger(task)
        self.assertEqual(
            await self._runs(),
            [
                {
                    'trigger_node_id': 'done',
                    'origin_kind': 'ticket_state_changed',
                    'origin_id': str(task['id']),
                    'origin': {
                        'kind': 'ticket_state_changed',
                        'task_id': 'T-7',
                        'depth': 1,
                        'lineage': str(task['id']),
                    },
                    'payload': {
                        'task_id': 'T-7',
                        'agent_id': 'mender',
                        'outcome': 'failed_external',
                        'reason': None,
                        'from_state': 'running',
                        'to_state': 'closed',
                        'origin_kind': 'human',
                        'owner': 'owner@example.com',
                        'assignee_kind': 'agent',
                        'assignee': None,
                        'from_assignee_kind': None,
                        'from_assignee': None,
                        'description': 'The build fails on main.',
                        'title': 'Fix the build',
                        'url': 'https://imbi.example.com/tickets/eng/T-7',
                        'project': 'web',
                        'agent': 'mender',
                        'cost_usd': 1.25,
                        'type': None,
                        'priority': None,
                        'due_date': None,
                        'labels': None,
                        'roles': {},
                        'team': None,
                        'custom_fields': None,
                        'project_types': [],
                        'initiative': None,
                    },
                }
            ],
        )

    async def test_creation_starts_a_run_with_no_from_state(self) -> None:
        await self._activate(states=['created'])
        task = _task(organization_id=self.org, outcome=None)
        await self._trigger(task, from_state=None, to_state='queued')
        [run] = await self._runs()
        self.assertIsNone(run['payload']['from_state'])
        self.assertEqual(run['payload']['to_state'], 'queued')
        self.assertIsNone(run['payload']['outcome'])

    async def test_each_change_starts_its_own_run(self) -> None:
        await self._activate()
        task = _task(organization_id=self.org, outcome=None)
        self.tasks.change(task, from_state=None, to_state='queued')
        self.tasks.change(task, from_state='queued', to_state='running')
        await self.trigger(task)
        self.assertEqual(
            [
                (r['payload']['from_state'], r['payload']['to_state'])
                for r in await self._runs()
            ],
            [(None, 'queued'), ('queued', 'running')],
        )
        self.assertEqual(
            self.tasks.started,
            [c['id'] for c in self.tasks.changes[task['id']]],
        )

    async def test_retry_of_a_change_starts_no_second_run(self) -> None:
        await self._activate()
        task = _task(organization_id=self.org)
        change = self.tasks.change(task)
        await self.trigger(task)
        self.tasks.started.remove(change['id'])  # as if the delete failed
        await self.trigger(task)
        self.assertEqual(len(await self._runs()), 1)

    async def test_states_filter(self) -> None:
        await self._activate(states=['blocked', 'closed'])
        task = _task(organization_id=self.org, outcome=None)
        await self._trigger(task, from_state='queued', to_state='running')
        await self._trigger(task, from_state=None, to_state='queued')
        self.assertEqual(await self._runs(), [])
        await self._trigger(task, from_state='running', to_state='blocked')
        [run] = await self._runs()
        self.assertEqual(run['payload']['to_state'], 'blocked')

    async def test_types_filter(self) -> None:
        await self._activate(types=['bug', 'feature'])
        await self._trigger(
            _task(organization_id=self.org, type='task'),
            from_state=None,
            to_state='queued',
        )
        self.assertEqual(await self._runs(), [])
        await self._trigger(
            _task(organization_id=self.org, short_id='T-8', type='bug'),
            from_state=None,
            to_state='queued',
        )
        [run] = await self._runs()
        self.assertEqual(run['payload']['task_id'], 'T-8')

    async def test_initiatives_filter(self) -> None:
        await self._activate(initiatives=['leads'])
        for short_id, initiative in (
            ('T-7', None),
            ('T-8', {'key': 'OTHER'}),
            ('T-9', {'key': 'LEADS'}),
        ):
            await self._trigger(
                _task(
                    organization_id=self.org,
                    short_id=short_id,
                    initiative=initiative,
                ),
                from_state=None,
                to_state='queued',
            )
        [run] = await self._runs()
        self.assertEqual(run['payload']['task_id'], 'T-9')

    async def test_outcomes_apply_only_to_a_close(self) -> None:
        await self._activate(outcomes=['done_acted'])
        task = _task(organization_id=self.org)
        await self._trigger(task)  # closes with failed_external
        self.assertEqual(await self._runs(), [])
        await self._trigger(task, from_state='queued', to_state='paused')
        [run] = await self._runs()
        self.assertEqual(run['payload']['to_state'], 'paused')

    async def test_dedupe_key_skips_a_repeat(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflows.workflow_versions SET settings = %s'
                ' WHERE workflow_id = (SELECT id FROM workflows.workflows'
                ' WHERE organization_id = %s)',
                (
                    pg_json.Jsonb(
                        {
                            'dedupe_key': '{{ trigger.agent_id }}:'
                            '{{ trigger.outcome }}'
                        }
                    ),
                    self.org,
                ),
            )
        await self._activate(agent_id='mender')
        await self._trigger(_task(organization_id=self.org))
        await self._trigger(_task(organization_id=self.org))
        await self._trigger(
            _task(organization_id=self.org, outcome='done_acted')
        )
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT status, dedupe_key, duplicate_of IS NOT NULL'
                ' FROM workflow_runtime.runs WHERE organization_id = %s'
                ' ORDER BY created_at',
                (self.org,),
            )
            found = await cur.fetchall()
        self.assertEqual(
            found,
            [
                ('queued', 'mender:failed_external', False),
                ('skipped', 'mender:failed_external', True),
                ('queued', 'mender:done_acted', False),
            ],
        )

    async def test_empty_filters_match_any_change(self) -> None:
        await self._activate()
        await self._trigger(
            _task(organization_id=self.org, agent_id='x', outcome='done_acted')
        )
        self.assertEqual(len(await self._runs()), 1)

    async def test_other_agent_or_outcome_starts_nothing(self) -> None:
        await self._activate(agent_id='mender', outcomes=['done_acted'])
        await self._trigger(_task(organization_id=self.org, agent_id='other'))
        await self._trigger(_task(organization_id=self.org))
        self.assertEqual(await self._runs(), [])

    async def test_no_change_does_nothing(self) -> None:
        await self._activate()
        with mock.patch.object(
            self.definitions, 'active_bindings', mock.AsyncMock()
        ) as bindings:
            await self.trigger(_task(organization_id=self.org))
        bindings.assert_not_called()

    async def test_change_without_outbox_row_does_nothing(self) -> None:
        await self._activate()
        task = _task(organization_id=self.org)
        self.tasks.change(task)
        await self.trigger(task, False)
        self.assertEqual(await self._runs(), [])
        self.assertEqual(self.tasks.started, [])

    async def test_outbox_row_stays_until_the_runs_start(self) -> None:
        """A failed run start keeps the outbox row for the sweep."""
        await self._activate()
        task = _task(organization_id=self.org)
        change = self.tasks.change(task)
        runs = typing.cast(typing.Any, self.trigger)._runs
        with mock.patch.object(
            runs, 'create', mock.AsyncMock(side_effect=RuntimeError('down'))
        ):
            await self.trigger(task)
        self.assertEqual(self.tasks.started, [])
        await self.trigger(task)
        self.assertEqual(self.tasks.started, [change['id']])
        self.assertEqual(len(await self._runs()), 1)

    async def test_inactive_workflow_clears_the_outbox_row(self) -> None:
        await self._activate()
        task = _task(organization_id=self.org)
        runs = typing.cast(typing.Any, self.trigger)._runs
        with mock.patch.object(
            runs,
            'create',
            mock.AsyncMock(side_effect=runs_module.NotActive('gone')),
        ):
            change = await self._trigger(task)
        self.assertEqual(self.tasks.started, [change['id']])

    async def test_change_before_activation_starts_nothing(self) -> None:
        """The sweep calls the trigger again after the change; a
        workflow activated since then must not start a run."""
        await self._activate()
        await self._trigger(
            _task(organization_id=self.org),
            created_at=CLOSED_BEFORE_ACTIVATION,
        )
        self.assertEqual(await self._runs(), [])

    async def test_paused_workflow_starts_nothing(self) -> None:
        await self._activate()
        await self.definitions.pause(self.org, self.slug)
        await self._trigger(_task(organization_id=self.org))
        self.assertEqual(await self._runs(), [])

    async def test_chain_stops_at_max_depth(self) -> None:
        await self._activate()

        def chained(depth: int) -> dict[str, typing.Any]:
            return _task(
                organization_id=self.org,
                origin_kind=ticket_trigger.KIND,
                origin={'kind': ticket_trigger.KIND, 'depth': depth},
            )

        deepest = chained(ticket_trigger.MAX_DEPTH)
        change = await self._trigger(deepest)
        self.assertEqual(await self._runs(), [])
        self.assertEqual(self.tasks.started, [change['id']])
        await self._trigger(chained(ticket_trigger.MAX_DEPTH - 1))
        [run] = await self._runs()
        self.assertEqual(run['origin']['depth'], ticket_trigger.MAX_DEPTH)

    async def test_lineage_cap_stops_a_fan_out(self) -> None:
        """Every change of every ticket in a lineage can start a run, so
        the lineage caps the runs, not only the depth."""
        await self._activate()
        first = _task(organization_id=self.org)
        await self._trigger(first)
        [run] = await self._runs()
        lineage = run['origin']['lineage']
        self.assertEqual(lineage, str(first['id']))

        def made_by_a_run() -> dict[str, typing.Any]:
            # A ticket of an agent step copies the run origin.
            return _task(
                organization_id=self.org,
                origin_kind=ticket_trigger.KIND,
                origin={'kind': ticket_trigger.KIND, **run['origin']},
            )

        with mock.patch.object(ticket_trigger, 'MAX_LINEAGE_RUNS', 3):
            for _ in range(4):
                await self._trigger(made_by_a_run())
        found = await self._runs()
        self.assertEqual(len(found), 3)
        self.assertEqual({r['origin']['lineage'] for r in found}, {lineage})
        self.assertEqual(len(self.tasks.started), 5)  # every row cleared

    async def test_lineage_cap_applies_within_one_call(self) -> None:
        """One call with several changes stops at the cap."""
        await self._activate()
        task = _task(organization_id=self.org)
        for _ in range(3):
            self.tasks.change(task)
        with mock.patch.object(ticket_trigger, 'MAX_LINEAGE_RUNS', 2):
            await self.trigger(task)
        self.assertEqual(len(await self._runs()), 2)
        self.assertEqual(len(self.tasks.started), 3)  # every row cleared

    async def _lineage_runs(self, lineage: str) -> int:
        async with self.pool.connection() as conn:
            return await runs_module.lineage_runs(conn, self.org, lineage)

    async def test_person_comments_past_the_cap_start_runs(self) -> None:
        """A person's comments start runs past the cap, and those runs
        do not count in the lineage."""
        await self._activate(ticket_trigger.COMMENT_KIND)
        task = _task(organization_id=self.org)
        cap = ticket_trigger.MAX_LINEAGE_RUNS
        for _ in range(cap + 2):
            self.tasks.comment(task)
        await self.trigger(task)
        found = await self._runs()
        self.assertEqual(len(found), cap + 2)
        self.assertEqual({r['origin']['by_person'] for r in found}, {True})
        self.assertEqual(await self._lineage_runs(str(task['id'])), 0)

    async def test_comment_runs_before_by_person_do_not_count(
        self,
    ) -> None:
        """A comment run of an earlier release has no ``by_person``;
        only people's comments start one, so it does not count."""
        workflow = await self.definitions.get(self.org, self.slug)
        assert workflow is not None
        await support.seed_lineage(
            self.pool,
            self.org,
            workflow['id'],
            'ops@example.com',
            3,
            ticket_trigger.COMMENT_KIND,
            'first',
        )
        self.assertEqual(await self._lineage_runs('first'), 0)

    async def test_person_changes_past_the_cap_start_runs(self) -> None:
        """A person's own state, field, and label changes start runs
        past the cap."""
        await self.definitions.activate(
            self.org,
            self.slug,
            1,
            'ops@example.com',
            [
                workflows.Trigger('state', ticket_trigger.KIND, {}),
                workflows.Trigger('fields', ticket_trigger.FIELDS_KIND, {}),
                workflows.Trigger('labels', ticket_trigger.LABELS_KIND, {}),
            ],
        )
        task = _task(organization_id=self.org)
        for _ in range(2):
            self.tasks.change(task, by_person=True)
            self.tasks.fields(task, by_person=True)
            self.tasks.labels(task, added=['a'], by_person=True)
        with mock.patch.object(ticket_trigger, 'MAX_LINEAGE_RUNS', 1):
            await self.trigger(task)
        found = await self._runs()
        self.assertEqual(
            sorted(r['trigger_node_id'] for r in found),
            ['fields'] * 2 + ['labels'] * 2 + ['state'] * 2,
        )
        self.assertEqual(await self._lineage_runs(str(task['id'])), 0)

    async def test_workflow_changes_stop_at_the_cap(self) -> None:
        """The changes that a workflow makes still stop at the cap, and
        their runs record no ``by_person``."""
        await self._activate()
        task = _task(organization_id=self.org)
        for _ in range(4):
            self.tasks.change(task)
        with mock.patch.object(ticket_trigger, 'MAX_LINEAGE_RUNS', 2):
            await self.trigger(task)
        found = await self._runs()
        self.assertEqual(len(found), 2)
        self.assertTrue(all('by_person' not in r['origin'] for r in found))
        self.assertEqual(await self._lineage_runs(str(task['id'])), 2)

    async def _seed(
        self,
        lineage: str,
        count: int,
        age: datetime.timedelta = datetime.timedelta(0),
        kind: str = ticket_trigger.KIND,
    ) -> None:
        workflow = await self.definitions.get(self.org, self.slug)
        assert workflow is not None
        await support.seed_lineage(
            self.pool,
            self.org,
            workflow['id'],
            'ops@example.com',
            count,
            kind,
            lineage,
            age,
        )

    async def test_runs_older_than_the_window_do_not_count(self) -> None:
        """The cap counts the runs of the last hour only, so a lineage
        with many older runs still starts runs."""
        await self._activate()
        task = _task(organization_id=self.org)
        lineage = str(task['id'])
        old = runs_module.LINEAGE_WINDOW + datetime.timedelta(minutes=1)
        cap = ticket_trigger.MAX_LINEAGE_RUNS
        await self._seed(lineage, cap, old)
        await self._seed(lineage, cap, old, runs_module.CHILD_KIND)
        self.assertEqual(await self._lineage_runs(lineage), 0)
        await self._trigger(task)
        self.assertEqual(await self._lineage_runs(lineage), 1)
        self.assertEqual(self.tasks.replies, [])

    async def test_cap_within_the_window_stops_runs(self) -> None:
        """25 runs in the last hour stop the next change, which gets a
        comment on its ticket."""
        await self._activate()
        task = _task(organization_id=self.org)
        lineage = str(task['id'])
        cap = ticket_trigger.MAX_LINEAGE_RUNS
        await self._seed(lineage, cap - 1, datetime.timedelta(minutes=59))
        await self._trigger(task)
        self.assertEqual(await self._lineage_runs(lineage), cap)
        self.assertEqual(self.tasks.replies, [])
        change = await self._trigger(task)
        self.assertEqual(await self._lineage_runs(lineage), cap)
        self.assertIn(change['id'], self.tasks.started)
        [reply] = self.tasks.replies
        self.assertEqual(reply['short_id'], 'T-7')
        self.assertEqual(reply['actor'].kind, 'system')
        self.assertIn(f'{cap} workflow runs', reply['body'])
        self.assertIn('last hour', reply['body'])

    async def test_cap_comment_is_written_once_per_window(self) -> None:
        """Each stopped change asks for the comment with the key of the
        lineage and hour, so the ticket gets one comment."""
        await self._activate()
        task = _task(organization_id=self.org)
        lineage = str(task['id'])
        await self._seed(lineage, ticket_trigger.MAX_LINEAGE_RUNS)
        for _ in range(3):
            self.tasks.change(task)
        # A fixed hour, so the calls cannot cross an hour boundary.
        with mock.patch.object(
            ticket_trigger, '_hour', return_value='2026-01-02T03'
        ):
            await self.trigger(task)
            await self._trigger(task)
        [reply] = self.tasks.replies
        self.assertEqual(
            reply['comment_key'], f'lineage-cap-{lineage}-2026-01-02T03'
        )
        self.assertEqual(len(self.tasks.started), 4)  # every row cleared

    async def test_cap_comment_key_changes_with_the_hour(self) -> None:
        """The next hour has a new key, so a lineage that is still
        capped gets a new comment."""
        await self._activate()
        task = _task(organization_id=self.org)
        lineage = str(task['id'])
        await self._seed(lineage, ticket_trigger.MAX_LINEAGE_RUNS)
        for hour in ('2026-01-02T03', '2026-01-02T03', '2026-01-02T04'):
            with mock.patch.object(ticket_trigger, '_hour', return_value=hour):
                await self._trigger(task)
        self.assertEqual(
            [r['comment_key'] for r in self.tasks.replies],
            [
                f'lineage-cap-{lineage}-2026-01-02T03',
                f'lineage-cap-{lineage}-2026-01-02T04',
            ],
        )

    async def test_cap_comment_failure_does_not_stop_the_trigger(
        self,
    ) -> None:
        await self._activate()
        task = _task(organization_id=self.org)
        await self._seed(str(task['id']), ticket_trigger.MAX_LINEAGE_RUNS)
        self.tasks.reply_error = RuntimeError('down')
        for _ in range(2):
            self.tasks.change(task)
        with self.assertLogs(ticket_trigger.LOGGER, 'ERROR'):
            await self.trigger(task)
        self.assertEqual(len(self.tasks.started), 2)  # every row cleared
        self.assertEqual(self.tasks.replies, [])

    async def test_person_runs_in_the_window_do_not_count(self) -> None:
        """A person's changes in the last hour neither count nor stop at
        the cap, and get no cap comment."""
        await self._activate()
        task = _task(organization_id=self.org)
        lineage = str(task['id'])
        cap = ticket_trigger.MAX_LINEAGE_RUNS
        await self._seed(lineage, cap)
        for _ in range(2):
            self.tasks.change(task, by_person=True)
        await self.trigger(task)
        found = [
            r for r in await self._runs() if r['trigger_node_id'] == 'done'
        ]
        self.assertEqual(len(found), 2)
        self.assertEqual(await self._lineage_runs(lineage), cap)
        self.assertEqual(self.tasks.replies, [])

    async def test_mixed_lineage_counts_only_workflow_runs(self) -> None:
        """In a lineage of person and workflow runs, only the workflow
        runs count: the cap stops them, not the person's."""
        await self.definitions.activate(
            self.org,
            self.slug,
            1,
            'ops@example.com',
            [
                workflows.Trigger('state', ticket_trigger.KIND, {}),
                workflows.Trigger('comment', ticket_trigger.COMMENT_KIND, {}),
            ],
        )
        task = _task(organization_id=self.org)
        with mock.patch.object(ticket_trigger, 'MAX_LINEAGE_RUNS', 3):
            for _ in range(3):
                self.tasks.comment(task)
                self.tasks.change(task)
                await self.trigger(task)
            # Past the cap, a person's comment still starts its run.
            for _ in range(2):
                self.tasks.comment(task)
                self.tasks.change(task)
                await self.trigger(task)
        found = await self._runs()
        self.assertEqual(
            sorted(r['trigger_node_id'] for r in found),
            ['comment'] * 5 + ['state'] * 3,
        )
        self.assertEqual(await self._lineage_runs(str(task['id'])), 3)
        self.assertEqual(len(self.tasks.started), 5)  # every row cleared

    async def test_previous_release_close_is_not_a_creation(self) -> None:
        """A close row of the release before ``ticket_state_changed``
        has no ``from_state``; it must not match a creation filter."""
        await self._activate(states=['created'])
        await self._trigger(
            _task(organization_id=self.org), from_state=None, to_state='closed'
        )
        self.assertEqual(await self._runs(), [])

    async def test_outcome_comes_from_the_change(self) -> None:
        """A hook can get a snapshot of the ticket from before the
        close; the outbox row keeps the outcome of the close."""
        await self._activate(outcomes=['done_acted'])
        await self._trigger(
            _task(organization_id=self.org, outcome=None),
            outcome='done_acted',
        )
        [run] = await self._runs()
        self.assertEqual(run['payload']['outcome'], 'done_acted')

    async def test_review_carries_the_outcome_and_who_handed_it_back(
        self,
    ) -> None:
        """An agent ticket that a person made goes to its owner as
        ``needs_review``; the ticket keeps no outcome, so the run reads
        the outcome, the reason, and the agent from the change."""
        await self._activate(states=['needs_review'], outcomes=['done_acted'])
        task = _task(
            organization_id=self.org,
            agent_id=None,
            outcome=None,
            assignee_kind='person',
            assignee='owner@example.com',
        )
        await self._trigger(
            task,
            to_state='needs_review',
            outcome='done_acted',
            reason='pr_opened',
            agent_id='mender',
            from_assignee_kind='agent',
            from_assignee='mender',
        )
        [run] = await self._runs()
        payload = run['payload']
        self.assertEqual(payload['outcome'], 'done_acted')
        self.assertEqual(payload['reason'], 'pr_opened')
        self.assertEqual(payload['agent_id'], 'mender')
        self.assertEqual(payload['from_assignee_kind'], 'agent')
        self.assertEqual(payload['from_assignee'], 'mender')
        self.assertEqual(payload['assignee_kind'], 'person')
        self.assertEqual(payload['assignee'], 'owner@example.com')
        self.assertEqual(payload['origin_kind'], 'human')
        self.assertEqual(payload['owner'], 'owner@example.com')

    async def test_holder_comes_from_the_change(self) -> None:
        """A hand-off to an agent before a retry changes the holder of
        the ticket; the outbox row keeps the person who held it after
        the change."""
        await self._activate(states=['needs_review'])
        task = _task(
            organization_id=self.org,
            assignee_kind='person',
            assignee='owner@example.com',
        )
        self.tasks.change(task, to_state='needs_review')
        await self.trigger(
            {**task, 'assignee_kind': 'agent', 'assignee': None}
        )
        [run] = await self._runs()
        self.assertEqual(run['payload']['assignee_kind'], 'person')
        self.assertEqual(run['payload']['assignee'], 'owner@example.com')

    async def test_previous_release_row_has_no_holder(self) -> None:
        """A row of a release before 2.67.0 records no holder; the run
        does not read the holder of the ticket now."""
        await self._activate(states=['closed'])
        await self._trigger(_task(organization_id=self.org), legacy=True)
        [run] = await self._runs()
        self.assertIsNone(run['payload']['assignee_kind'])
        self.assertIsNone(run['payload']['assignee'])

    async def test_recorded_null_reason_is_kept(self) -> None:
        """A close without a reason whose row is still pending when the
        ticket closes again with one keeps its own NULL reason."""
        await self._activate(states=['closed'])
        await self._trigger(
            _task(organization_id=self.org, outcome_reason='later'),
            outcome='failed_external',
        )
        [run] = await self._runs()
        self.assertIsNone(run['payload']['reason'])

    async def test_previous_release_close_reads_the_reason(self) -> None:
        """A close row of a release before 2.67.0 has no reason column
        value; the run reads the reason of the ticket."""
        await self._activate(states=['closed'])
        await self._trigger(
            _task(organization_id=self.org, outcome_reason='ci_failed'),
            legacy=True,
        )
        [run] = await self._runs()
        self.assertEqual(run['payload']['reason'], 'ci_failed')

    async def test_outcomes_filter_a_review(self) -> None:
        await self._activate(states=['needs_review'], outcomes=['done_acted'])
        await self._trigger(
            _task(organization_id=self.org, outcome=None),
            to_state='needs_review',
            outcome='failed_external',
        )
        self.assertEqual(await self._runs(), [])

    async def test_other_changes_have_no_outcome(self) -> None:
        """A ticket that a person takes over keeps the outcome of an
        earlier close in its row; only a close or a review carries it."""
        await self._activate(states=['in_progress'])
        await self._trigger(
            _task(organization_id=self.org, outcome_reason='old'),
            from_state='needs_review',
            to_state='in_progress',
        )
        [run] = await self._runs()
        self.assertIsNone(run['payload']['outcome'])
        self.assertIsNone(run['payload']['reason'])

    async def test_agent_comes_from_the_change(self) -> None:
        """A handoff before the sweep changes the agent of the ticket;
        the outbox row keeps the agent that held it at the change."""
        await self._activate(agent_id='mender')
        await self._trigger(
            _task(organization_id=self.org, agent_id=None), agent_id='mender'
        )
        [run] = await self._runs()
        self.assertEqual(run['payload']['agent_id'], 'mender')
        self.assertEqual(run['payload']['agent'], 'mender')

    async def test_delegated_child_keeps_the_chain_depth(self) -> None:
        """A child ticket that an agent delegates has origin ``ticket``;
        its depth comes from the root of its chain, so delegation cannot
        reset the loop guard."""
        await self._activate()
        root = _task(
            organization_id=self.org,
            origin_kind=ticket_trigger.KIND,
            origin={
                'kind': ticket_trigger.KIND,
                'depth': ticket_trigger.MAX_DEPTH,
            },
        )
        self.tasks.roots[root['id']] = root
        child = _task(
            organization_id=self.org,
            origin_kind='ticket',
            origin={'kind': 'ticket'},
            chain_id=root['id'],
        )
        await self._trigger(child)
        self.assertEqual(await self._runs(), [])

    async def test_missing_chain_root_starts_nothing(self) -> None:
        await self._activate()
        await self._trigger(
            _task(organization_id=self.org, chain_id=uuid.uuid4())
        )
        self.assertEqual(await self._runs(), [])

    async def test_comment_starts_a_run(self) -> None:
        await self._activate(ticket_trigger.COMMENT_KIND)
        task = _task(
            organization_id=self.org,
            assignee_kind='person',
            assignee='owner@example.com',
        )
        self.tasks.comment(task)
        await self.trigger(task)
        [run] = await self._runs()
        self.assertEqual(run['origin_kind'], 'ticket_commented')
        self.assertEqual(run['origin']['lineage'], str(task['id']))
        payload = run['payload']
        self.assertEqual(
            {
                k: payload[k]
                for k in (
                    'task_id',
                    'comment',
                    'author',
                    'channel',
                    'seq',
                    'status',
                    'origin_kind',
                    'owner',
                    'assignee_kind',
                    'assignee',
                    'description',
                    'title',
                )
            },
            {
                'task_id': 'T-7',
                'comment': 'Looks good, go ahead.',
                'author': 'person@example.com',
                'channel': 'slack',
                'seq': 9,
                'status': 'needs_review',
                'origin_kind': 'human',
                'owner': 'owner@example.com',
                'assignee_kind': 'person',
                'assignee': 'owner@example.com',
                'description': 'The build fails on main.',
                'title': 'Fix the build',
            },
        )
        self.assertEqual(await self.tasks.comments(task['id']), [])

    async def test_comment_states_filter(self) -> None:
        await self._activate(ticket_trigger.COMMENT_KIND, states=['open'])
        task = _task(organization_id=self.org)
        self.tasks.comment(task, status='running')
        await self.trigger(task)
        self.assertEqual(await self._runs(), [])
        # The row is done: the binding does not match it.
        self.assertEqual(await self.tasks.comments(task['id']), [])

    async def test_comment_does_not_start_a_change_binding(self) -> None:
        await self._activate()
        task = _task(organization_id=self.org)
        self.tasks.comment(task)
        await self.trigger(task)
        self.assertEqual(await self._runs(), [])

    async def test_change_does_not_start_a_comment_binding(self) -> None:
        await self._activate(ticket_trigger.COMMENT_KIND)
        await self._trigger(_task(organization_id=self.org))
        self.assertEqual(await self._runs(), [])

    async def test_comment_before_activation_starts_nothing(self) -> None:
        await self._activate(ticket_trigger.COMMENT_KIND)
        task = _task(organization_id=self.org)
        self.tasks.comment(task, created_at=CLOSED_BEFORE_ACTIVATION)
        await self.trigger(task)
        self.assertEqual(await self._runs(), [])

    async def test_comment_run_ticket_keeps_the_chain_depth(self) -> None:
        """A ticket that a comment run's agent step makes carries the
        run origin; its own comment runs are one level deeper."""
        await self._activate(ticket_trigger.COMMENT_KIND)
        task = _task(
            organization_id=self.org,
            origin_kind='ticket_commented',
            origin={
                'kind': 'ticket_commented',
                'depth': 2,
                'lineage': 'first',
            },
        )
        self.tasks.comment(task)
        await self.trigger(task)
        [run] = await self._runs()
        self.assertEqual(run['origin']['depth'], 3)
        self.assertEqual(run['origin']['lineage'], 'first')

    async def test_child_run_ticket_keeps_the_chain_depth(self) -> None:
        """A ticket that an agent step of a ``run_workflow`` child run
        makes carries the child run's origin; its runs go on
        from the child run's depth and lineage."""
        await self._activate()
        task = _task(
            organization_id=self.org,
            origin_kind='workflow',
            origin={'kind': 'workflow', 'depth': 2, 'lineage': 'first'},
        )
        await self._trigger(task)
        [run] = await self._runs()
        self.assertEqual(run['origin']['depth'], 3)
        self.assertEqual(run['origin']['lineage'], 'first')

    async def _seed_child_runs(self, count: int) -> None:
        """Write ``count`` closed child runs in the lineage ``first``."""
        workflow = await self.definitions.get(self.org, self.slug)
        assert workflow is not None
        await support.seed_lineage(
            self.pool,
            self.org,
            workflow['id'],
            'ops@example.com',
            count,
            lineage='first',
        )

    async def test_lineage_cap_counts_child_runs(self) -> None:
        """The child runs of ``run_workflow`` steps count in the lineage
        cap."""
        await self._activate()
        await self._seed_child_runs(ticket_trigger.MAX_LINEAGE_RUNS)
        task = _task(
            organization_id=self.org,
            origin_kind='workflow',
            origin={'kind': 'workflow', 'depth': 1, 'lineage': 'first'},
        )
        await self._trigger(task)
        found = await self._runs()
        self.assertEqual(
            [r['origin_kind'] for r in found],
            ['workflow'] * ticket_trigger.MAX_LINEAGE_RUNS,
        )

    async def test_concurrent_calls_of_one_lineage_keep_the_cap(
        self,
    ) -> None:
        """Each run of a lineage is counted under its lock in the
        transaction of its write, so tickets of one lineage that trigger
        at the same time start no more runs than the cap allows."""
        await self._activate()
        await self._seed_child_runs(ticket_trigger.MAX_LINEAGE_RUNS - 2)
        tasks = [
            _task(
                organization_id=self.org,
                origin_kind='workflow',
                origin={'kind': 'workflow', 'depth': 1, 'lineage': 'first'},
            )
            for _ in range(4)
        ]
        for task in tasks:
            self.tasks.change(task)
        calls: list[asyncio.Task[None]] = []
        lock = workflows.RunStore(self.pool).lineage_lock(self.org, 'first')
        try:
            async with lock as holder:
                calls = [
                    asyncio.create_task(self.trigger(task)) for task in tasks
                ]
                await support.until_blocked_by(self.pool, holder, len(tasks))
        finally:
            await asyncio.gather(*calls)
        found = await self._runs()
        self.assertEqual(
            [r['origin_kind'] for r in found].count(ticket_trigger.KIND), 2
        )

    async def _fields(
        self,
        task: dict[str, typing.Any],
        *changes: tuple[str, typing.Any, typing.Any],
        **row: typing.Any,
    ) -> list[dict[str, typing.Any]]:
        """Add a ``fields_outbox`` row, call the trigger, and return the
        runs."""
        self.tasks.fields(task, *changes, **row)
        await self.trigger(task)
        return await self._runs()

    async def test_field_change_starts_one_run(self) -> None:
        """One write of several fields starts one run, with every
        change and the first one that matched."""
        await self._activate(
            ticket_trigger.FIELDS_KIND,
            fields=['stage'],
            to_values=['implementing'],
        )
        task = _task(
            organization_id=self.org,
            agent_id=None,
            assignee_kind='person',
            assignee='owner@example.com',
            custom_fields={'stage': 'implementing', 'sev': 'sev2'},
        )
        [run] = await self._fields(
            task,
            ('sev', 'sev3', 'sev2'),
            ('stage', 'triage', 'implementing'),
        )
        self.assertEqual(run['origin_kind'], 'ticket_fields_changed')
        self.assertEqual(
            run['origin'],
            {
                'kind': 'ticket_fields_changed',
                'task_id': 'T-7',
                'depth': 1,
                'lineage': str(task['id']),
            },
        )
        payload = run['payload']
        self.assertEqual(
            {
                k: payload[k]
                for k in (
                    'task_id',
                    'changes',
                    'field',
                    'from_value',
                    'to_value',
                    'status',
                    'origin_kind',
                    'owner',
                    'assignee_kind',
                    'assignee',
                    'description',
                    'title',
                    'custom_fields',
                )
            },
            {
                'task_id': 'T-7',
                'changes': [
                    {'field': 'sev', 'from': 'sev3', 'to': 'sev2'},
                    {'field': 'stage', 'from': 'triage', 'to': 'implementing'},
                ],
                'field': 'stage',
                'from_value': 'triage',
                'to_value': 'implementing',
                'status': 'open',
                'origin_kind': 'human',
                'owner': 'owner@example.com',
                'assignee_kind': 'person',
                'assignee': 'owner@example.com',
                'description': 'The build fails on main.',
                'title': 'Fix the build',
                'custom_fields': {'stage': 'implementing', 'sev': 'sev2'},
            },
        )
        ticket_fields_changed.Output.model_validate(payload)
        self.assertEqual(await self.tasks.field_changes(task['id']), [])

    async def test_empty_field_params_match_the_first_change(self) -> None:
        await self._activate(ticket_trigger.FIELDS_KIND)
        task = _task(organization_id=self.org)
        [run] = await self._fields(task, ('sev', None, 'sev1'), ('x', 1, 2))
        self.assertEqual(
            (run['payload']['field'], run['payload']['to_value']),
            ('sev', 'sev1'),
        )

    async def test_fields_and_to_values_filter(self) -> None:
        await self._activate(
            ticket_trigger.FIELDS_KIND,
            fields=['stage'],
            to_values=['implementing', 'review'],
        )
        task = _task(organization_id=self.org)
        # Another field, another value, and a value of another field.
        self.assertEqual(await self._fields(task, ('sev', 1, 2)), [])
        self.assertEqual(
            await self._fields(task, ('stage', 'triage', 'testing')), []
        )
        self.assertEqual(
            await self._fields(task, ('owner_team', None, 'review')), []
        )
        # The row is done: the binding does not match it.
        self.assertEqual(await self.tasks.field_changes(task['id']), [])
        [run] = await self._fields(task, ('stage', 'implementing', 'review'))
        self.assertEqual(run['payload']['to_value'], 'review')

    async def test_null_to_value_matches_a_cleared_field(self) -> None:
        await self._activate(
            ticket_trigger.FIELDS_KIND, fields=['stage'], to_values=[None]
        )
        task = _task(organization_id=self.org)
        self.assertEqual(
            await self._fields(task, ('stage', None, 'triage')), []
        )
        [run] = await self._fields(task, ('stage', 'triage', None))
        self.assertIsNone(run['payload']['to_value'])
        self.assertEqual(run['payload']['from_value'], 'triage')

    async def test_true_is_not_one(self) -> None:
        await self._activate(ticket_trigger.FIELDS_KIND, to_values=[1])
        task = _task(organization_id=self.org)
        self.assertEqual(await self._fields(task, ('flag', False, True)), [])
        [run] = await self._fields(task, ('count', 0, 1))
        self.assertEqual(run['payload']['field'], 'count')

    async def test_creation_counts_as_a_change_from_null(self) -> None:
        """The store writes a ticket made with custom fields as a change
        of each from ``None``; ``to_values`` matches it."""
        await self._activate(
            ticket_trigger.FIELDS_KIND,
            fields=['stage'],
            to_values=['analysis'],
        )
        task = _task(organization_id=self.org)
        [run] = await self._fields(task, ('stage', None, 'analysis'))
        self.assertIsNone(run['payload']['from_value'])

    async def test_field_change_before_activation_starts_nothing(
        self,
    ) -> None:
        await self._activate(ticket_trigger.FIELDS_KIND)
        task = _task(organization_id=self.org)
        self.assertEqual(
            await self._fields(task, created_at=CLOSED_BEFORE_ACTIVATION), []
        )

    async def test_field_change_starts_no_other_binding(self) -> None:
        """A field change starts no state or comment run, and a state
        change or a comment starts no fields run."""
        await self._activate()
        task = _task(organization_id=self.org)
        self.assertEqual(await self._fields(task), [])
        await self._activate(ticket_trigger.FIELDS_KIND)
        self.tasks.comment(task)
        await self._trigger(task)
        self.assertEqual(await self._runs(), [])

    async def test_field_change_failure_keeps_the_row(self) -> None:
        await self._activate(ticket_trigger.FIELDS_KIND)
        task = _task(organization_id=self.org)
        row = self.tasks.fields(task)
        runs = typing.cast(typing.Any, self.trigger)._runs
        with mock.patch.object(
            runs, 'create', mock.AsyncMock(side_effect=RuntimeError('down'))
        ):
            await self.trigger(task)
        self.assertEqual(self.tasks.fields_done, [])
        await self.trigger(task)
        self.assertEqual(self.tasks.fields_done, [row['id']])
        self.assertEqual(len(await self._runs()), 1)

    async def test_one_per_ticket_key(self) -> None:
        """The settings can key runs by ``task_id``: a dedupe key on the
        ticket and the new value skips a repeat of the same move."""
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE workflows.workflow_versions SET settings = %s'
                ' WHERE workflow_id = (SELECT id FROM workflows.workflows'
                ' WHERE organization_id = %s)',
                (
                    pg_json.Jsonb(
                        {
                            'concurrency_mode': 'one_per_key',
                            'concurrency_key': '{{ trigger.task_id }}',
                            'dedupe_key': '{{ trigger.task_id }}:'
                            '{{ trigger.to_value }}',
                        }
                    ),
                    self.org,
                ),
            )
        await self._activate(ticket_trigger.FIELDS_KIND)
        task = _task(organization_id=self.org)
        for _ in range(2):
            await self._fields(task, ('stage', 'triage', 'implementing'))
        await self._fields(task, ('stage', 'implementing', 'review'))
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                'SELECT status, concurrency_key, dedupe_key'
                ' FROM workflow_runtime.runs WHERE organization_id = %s'
                ' ORDER BY created_at',
                (self.org,),
            )
            found = await cur.fetchall()
        self.assertEqual(
            [(s, d) for s, _, d in found],
            [
                ('queued', 'T-7:implementing'),
                ('skipped', 'T-7:implementing'),
                ('queued', 'T-7:review'),
            ],
        )
        self.assertTrue(all(str(k).endswith('T-7') for _, k, _ in found))

    async def test_workflow_that_sets_its_own_field_stops(self) -> None:
        """A workflow whose ``update_ticket`` step moves the field that
        starts it writes a new row on the same ticket each run. The
        ticket's runs share one lineage, so the lineage cap stops the
        loop."""
        await self._activate(ticket_trigger.FIELDS_KIND, fields=['stage'])
        task = _task(organization_id=self.org)
        with mock.patch.object(ticket_trigger, 'MAX_LINEAGE_RUNS', 3):
            for n in range(6):
                await self._fields(task, ('stage', f's{n}', f's{n + 1}'))
        found = await self._runs()
        self.assertEqual(len(found), 3)
        self.assertEqual(
            {r['origin']['lineage'] for r in found}, {str(task['id'])}
        )
        # Every row is cleared, also past the cap.
        self.assertEqual(len(self.tasks.fields_done), 6)

    async def test_fields_run_ticket_keeps_the_chain_depth(self) -> None:
        """A ticket that an agent step of a fields run makes carries the
        run origin; its runs are one level deeper, and stop at
        :data:`ticket_trigger.MAX_DEPTH`."""
        await self._activate(ticket_trigger.FIELDS_KIND)

        def made_by_a_run(depth: int) -> dict[str, typing.Any]:
            return _task(
                organization_id=self.org,
                origin_kind='ticket_fields_changed',
                origin={
                    'kind': 'ticket_fields_changed',
                    'depth': depth,
                    'lineage': 'first',
                },
            )

        self.assertEqual(
            await self._fields(made_by_a_run(ticket_trigger.MAX_DEPTH)), []
        )
        [run] = await self._fields(made_by_a_run(2))
        self.assertEqual(run['origin']['depth'], 3)
        self.assertEqual(run['origin']['lineage'], 'first')

    async def _labels(
        self, task: dict[str, typing.Any], **row: typing.Any
    ) -> list[dict[str, typing.Any]]:
        """Add a label change row, call the trigger, and return the
        runs."""
        self.tasks.labels(task, **row)
        await self.trigger(task)
        return await self._runs()

    async def test_label_add_starts_one_run(self) -> None:
        await self._activate(ticket_trigger.LABELS_KIND, added=['ticket-flow'])
        task = _task(
            organization_id=self.org,
            agent_id=None,
            assignee_kind='person',
            assignee='owner@example.com',
            labels=['api', 'ticket-flow'],
        )
        [run] = await self._labels(
            task, added=['api', 'ticket-flow'], removed=['old']
        )
        self.assertEqual(run['origin_kind'], 'ticket_labels_changed')
        self.assertEqual(
            run['origin'],
            {
                'kind': 'ticket_labels_changed',
                'task_id': 'T-7',
                'depth': 1,
                'lineage': str(task['id']),
            },
        )
        payload = run['payload']
        self.assertEqual(
            {
                k: payload[k]
                for k in (
                    'task_id',
                    'added',
                    'removed',
                    'status',
                    'origin_kind',
                    'owner',
                    'assignee_kind',
                    'assignee',
                    'description',
                    'title',
                    'labels',
                )
            },
            {
                'task_id': 'T-7',
                'added': ['api', 'ticket-flow'],
                'removed': ['old'],
                'status': 'open',
                'origin_kind': 'human',
                'owner': 'owner@example.com',
                'assignee_kind': 'person',
                'assignee': 'owner@example.com',
                'description': 'The build fails on main.',
                'title': 'Fix the build',
                'labels': ['api', 'ticket-flow'],
            },
        )
        ticket_labels_changed.Output.model_validate(payload)
        self.assertEqual(await self.tasks.field_changes(task['id']), [])

    async def test_label_remove_starts_a_run(self) -> None:
        await self._activate(ticket_trigger.LABELS_KIND, removed=['blocked'])
        task = _task(organization_id=self.org)
        # An add of the label is not a remove.
        self.assertEqual(await self._labels(task, added=['blocked']), [])
        [run] = await self._labels(task, removed=['blocked'])
        self.assertEqual(run['payload']['removed'], ['blocked'])

    async def test_empty_label_params_match_any_change(self) -> None:
        await self._activate(ticket_trigger.LABELS_KIND)
        task = _task(organization_id=self.org)
        await self._labels(task, added=['x'])
        found = await self._labels(task, removed=['y'])
        self.assertEqual(len(found), 2)

    async def test_label_filter_that_does_not_match_starts_nothing(
        self,
    ) -> None:
        await self._activate(
            ticket_trigger.LABELS_KIND, added=['ticket-flow'], removed=['x']
        )
        task = _task(organization_id=self.org)
        self.assertEqual(
            await self._labels(task, added=['other'], removed=['ticket-flow']),
            [],
        )
        # The row is done: the binding does not match it.
        self.assertEqual(await self.tasks.field_changes(task['id']), [])

    async def test_label_params_match_by_their_stored_form(self) -> None:
        """A binding stored before its params were normalized still
        matches the stored label."""
        await self._activate(ticket_trigger.LABELS_KIND, added=['Ticket Flow'])
        task = _task(organization_id=self.org)
        self.assertEqual(
            len(await self._labels(task, added=['ticket-flow'])), 1
        )

    async def test_field_change_starts_no_labels_run(self) -> None:
        """A row of custom fields alone does not match a labels
        trigger, and a label row does not match a fields trigger."""
        await self.definitions.activate(
            self.org,
            self.slug,
            1,
            'ops@example.com',
            [
                workflows.Trigger('labels', ticket_trigger.LABELS_KIND, {}),
                workflows.Trigger('fields', ticket_trigger.FIELDS_KIND, {}),
            ],
        )
        task = _task(organization_id=self.org)
        [run] = await self._fields(task, ('stage', None, 'triage'))
        self.assertEqual(run['trigger_node_id'], 'fields')
        found = await self._labels(task, added=['a'])
        self.assertEqual(
            [r['trigger_node_id'] for r in found], ['fields', 'labels']
        )

    async def test_workflow_that_adds_its_own_label_stops(self) -> None:
        """A workflow that adds the label that starts it again on the
        same ticket stops at the lineage cap."""
        await self._activate(ticket_trigger.LABELS_KIND, added=['flow'])
        task = _task(organization_id=self.org)
        with mock.patch.object(ticket_trigger, 'MAX_LINEAGE_RUNS', 3):
            for _ in range(6):
                await self._labels(task, added=['flow'])
        found = await self._runs()
        self.assertEqual(len(found), 3)
        self.assertEqual(
            {r['origin']['lineage'] for r in found}, {str(task['id'])}
        )
        # Every row is cleared, also past the cap.
        self.assertEqual(len(self.tasks.fields_done), 6)

    async def test_lineage_cap_counts_labels_runs(self) -> None:
        await self._activate(ticket_trigger.LABELS_KIND)
        task = _task(organization_id=self.org)
        await self._labels(task, added=['a'])
        async with self.pool.connection() as conn:
            count = await runs_module.lineage_runs(
                conn, self.org, str(task['id'])
            )
        self.assertEqual(count, 1)

    async def test_lineage_cap_counts_fields_runs(self) -> None:
        """Fields runs count in the lineage of state change runs."""
        await self._activate(ticket_trigger.FIELDS_KIND)
        task = _task(organization_id=self.org)
        await self._fields(task)
        async with self.pool.connection() as conn:
            count = await runs_module.lineage_runs(
                conn, self.org, str(task['id'])
            )
        self.assertEqual(count, 1)

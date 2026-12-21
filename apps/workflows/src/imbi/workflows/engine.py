"""The workflow engine (ADR 0021, Execution).

Each worker claims one run, does one thing with it, and releases it:
starts it, closes it, marks steps ``skipped``, or makes one call of one
step. The steps of a run therefore run one at a time.

ponytail: one step at a time per run; parallel branches run in turn.
Run them at once when a workflow needs it.
"""

import asyncio
import contextlib
import datetime
import logging
import math
import random
import typing
import uuid
from collections import abc

import psycopg
from psycopg import sql
from psycopg.types import json as pg_json

from imbi.common import graph, models, slack_messages
from imbi.common import settings as common_settings
from imbi.common.auth import permissions as auth_permissions
from imbi.common.prompts import pool as render_pool
from imbi.common.prompts import rendering
from imbi.common.workflows import graph as wf
from imbi.common.workflows import registry, runtime, walk
from imbi.common.workflows.registry import agent as agent_step
from imbi.common.workflows.registry import (
    for_each,
    http,
    run_swarm,
    run_workflow,
    ticket_commented,
    ticket_fields_changed,
    ticket_labels_changed,
    ticket_state_changed,
)
from imbi.common.workflows.registry import slack as slack_step
from imbi.workflows import executors, settings, store

LOGGER = logging.getLogger(__name__)

#: The origin kinds of the runs that a ticket started: the ticket
#: triggers. ``origin.task_id`` holds the short id of the ticket.
TICKET_ORIGIN_KINDS = frozenset(
    {
        ticket_commented.TYPE,
        ticket_fields_changed.TYPE,
        ticket_labels_changed.TYPE,
        ticket_state_changed.TYPE,
    }
)

#: Seconds of the first retry backoff; it doubles per attempt.
RETRY_BACKOFF = 5

#: Seconds between the calls of a step that cannot connect to imbi-api
#: (connection refused or connect timeout, as while imbi-api restarts in
#: a deploy). These calls do not use the retries of the step (#1366): an
#: outage is not an error of the step. The request was not sent, so a
#: step with no retries also waits.
UNREACHABLE_BACKOFF = 30

#: The shortest time that a step waits for an unreachable imbi-api, in
#: seconds. A step with a longer timeout waits for its timeout. This
#: covers a deploy of imbi-api, which took 8 minutes in #1366, with a
#: large margin, and gives a step with no timeout (an agent step) a
#: limit.
UNREACHABLE_LIMIT = 30 * 60

#: The activator, only when an active member of the run's organization.
_ACTIVATOR_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {email}}})-[m:MEMBER_OF]->(:Organization {{id: {org}}})
WHERE u.is_active = true
RETURN u.is_admin AS is_admin, m.role AS role
"""

#: The activator, when a member of the owner team of the workflow.
_TEAM_MEMBER_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {email}}})-[:MEMBER_OF]->(t:Team {{id: {team}}})
RETURN t.id AS id
"""


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class Engine:
    def __init__(
        self,
        runs_store: store.Store,
        steps: executors.Executors,
        config: settings.Workflows,
    ) -> None:
        self.store = runs_store
        self.steps = steps
        self.config = config
        self._wake = asyncio.Event()

    def notify(self) -> None:
        """Wake idle workers early."""
        self._wake.set()

    # --- Loop ----------------------------------------------------------

    async def run_forever(self, stop: asyncio.Event) -> None:
        LOGGER.info('Workflow engine started')
        await asyncio.gather(
            *(self._worker(stop) for _ in range(self.config.workers))
        )
        LOGGER.info('Workflow engine stopped')

    async def _worker(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                worked = await self.tick()
            except Exception:
                LOGGER.exception('Workflow tick failed; continuing')
                worked = False
            if not worked:
                await self._sleep(stop)

    async def _sleep(self, stop: asyncio.Event) -> None:
        delay = self.config.poll_interval
        with contextlib.suppress(Exception):
            due = await self.store.next_due()
            if due is not None:
                delay = max(0.0, min(delay, (due - _now()).total_seconds()))
        self._wake.clear()
        waiters = [
            asyncio.create_task(stop.wait()),
            asyncio.create_task(self._wake.wait()),
        ]
        try:
            await asyncio.wait(
                waiters, timeout=delay, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)

    async def listen(
        self, bindings: abc.Callable[[], None] = lambda: None
    ) -> None:
        """Wake on ``NOTIFY``. A hint only: the workers always poll.

        ``bindings`` is called for a notice on the trigger bindings.
        """
        url = common_settings.Postgres().session_url
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(
                    url, autocommit=True
                ) as conn:
                    for channel in (
                        runtime.NOTIFY_CHANNEL,
                        runtime.BINDINGS_CHANNEL,
                    ):
                        await conn.execute(
                            sql.SQL('LISTEN {}').format(
                                sql.Identifier(channel)
                            )
                        )
                    async for note in conn.notifies():
                        if note.channel == runtime.BINDINGS_CHANNEL:
                            bindings()
                        else:
                            self.notify()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 -- polling covers the gap
                LOGGER.warning('Run listener stopped; retrying', exc_info=True)
            await asyncio.sleep(self.config.poll_interval)

    async def tick(self) -> bool:
        """Claim one run and do one thing with it. ``False``: no run."""
        run = await self.store.claim(
            datetime.timedelta(seconds=self.config.lease_seconds)
        )
        if run is None:
            return False
        due_at: datetime.datetime | None = _now()
        try:
            due_at = await self._process(run)
        except store.LeaseLost:
            LOGGER.warning('Lost the lease of run %s', run['id'])
            return True
        except Exception:
            LOGGER.exception('Run %s failed in the engine', run['id'])
            due_at = _now() + datetime.timedelta(seconds=RETRY_BACKOFF)
        await self.store.release(run['id'], due_at, run['due_at'])
        return True

    # --- One pass ------------------------------------------------------

    async def _process(  # noqa: PLR0911, PLR0912
        self, run: store.Row
    ) -> datetime.datetime | None:
        """Do the next thing for ``run``. Return when it is due again."""
        steps, version = await self.store.load(run)
        if version is None:
            # The workflow or its version was deleted while the run was
            # open (WFL-2). A retry cannot find it again.
            LOGGER.warning('Run %s: its workflow version is gone', run['id'])
            await self._close(run, steps, 'failed', 'workflow_version_missing')
            return None
        wf_graph = wf.Graph.model_validate(version['graph'])
        wf_settings = wf.Settings.model_validate(version['settings'])
        if run['cancel_requested']:
            await self._cancel_step_work(
                run, steps, version['slug'], every=True
            )
            await self._close(run, steps, 'cancelled')
            return None
        unknown = next(
            (n for n in wf_graph.nodes if registry.get(n.type) is None), None
        )
        if unknown is not None:
            # The plugin of a step type was removed after the workflow
            # was saved (ADR 0032).
            await self._unknown_type(run, steps, unknown)
            if wf_settings.on_failure == 'notify_owner_team':
                await self._notify_owner_team(run, version['slug'])
            await self._notify_ticket(run, wf_settings, version['slug'])
            return None
        if run['status'] == 'queued':
            if not await self._activator_allowed(
                run, wf_graph, version['owner_team_id']
            ):
                return None
            await self._start(run, wf_graph)
            return _now()
        # The limit counts from the start, not from the trigger: a run
        # that waited in the concurrency queue behind other runs of its
        # key still gets its whole run time.
        deadline = (run['started_at'] or run['created_at']) + (
            datetime.timedelta(seconds=wf_settings.max_run_time_seconds)
        )
        if _now() > deadline:
            await self._cancel_step_work(
                run, steps, version['slug'], every=True
            )
            await self._close(run, steps, 'timed_out')
            await self._notify_ticket(run, wf_settings, version['slug'])
            return None
        # A failure with no Failed port, or with a Failed port that has no
        # edge, fails the run at once: the steps that did not start are
        # cancelled, not run or skipped. A body step fails only its item.
        wired = {(e.source, e.port) for e in wf_graph.edges}
        node_ids = {n.id for n in wf_graph.nodes}
        failed = [
            s
            for s in steps.values()
            if s['status'] == 'failed'
            and s['node_id'] in node_ids
            and (s['node_id'], s['port']) not in wired
        ]
        if failed:
            await self._close(run, steps, 'failed', failed[0]['error'])
            if wf_settings.on_failure == 'notify_owner_team':
                await self._notify_owner_team(run, version['slug'])
            await self._notify_ticket(run, wf_settings, version['slug'])
            return None
        status = {n: s['status'] for n, s in steps.items()}
        ports = {n: s['port'] for n, s in steps.items()}
        # A for_each step is running while its items run; the engine
        # finishes it in _settle_items, it is never called.
        running = [
            n
            for n, s in steps.items()
            if s['status'] == 'running'
            and s['node_type'] != for_each.STEP.type
        ]
        if running:
            due = await self._call(run, wf_graph, steps, running[0], version)
            # A wait or a backoff past the deadline wakes at the deadline,
            # so the run times out on time.
            return min(due, deadline) if due else due
        if await self._settle_items(run, wf_graph, steps, wired):
            return _now()
        view, status, ports = walk.expand(wf_graph, status, ports)
        ready, skipped = walk.advance(view, status, ports)
        if skipped:
            async with self.store.write(run['id']) as conn:
                for node_id in skipped:
                    await self._finish(
                        conn, run, steps[node_id], 'skipped', None, None
                    )
            return _now()
        if not ready:
            await self._close(run, steps, 'succeeded')
            return None
        return await self._begin(run, wf_graph, steps, ready[0])

    async def _begin(
        self,
        run: store.Row,
        wf_graph: wf.Graph,
        steps: dict[str, store.Row],
        node_id: str,
    ) -> datetime.datetime:
        """Render the params of a ready step and start it."""
        node = _node(wf_graph, node_id)
        try:
            scope_steps, item = _item_scope(wf_graph, steps, node_id)
            nodes = {n.id: n for n in wf_graph.nodes}
            if node.type == 'slack':
                params = await _render_slack(
                    node.params, scope_steps, run['payload'], item, nodes
                )
            else:
                params = await _render(
                    node.params,
                    scope_steps,
                    {'trigger': run['payload'], **item},
                    nodes,
                    registry.require(node.type).raw_params,
                )
        except rendering.RenderError as e:
            LOGGER.info('Run %s: %s: %s', run['id'], node.key, e)
            async with self.store.write(run['id']) as conn:
                await self._fail(conn, run, steps[node_id], 'invalid_params')
            return _now()
        if node.type == for_each.STEP.type:
            await self._start_items(run, wf_graph, steps[node_id], params)
            return _now()
        async with self.store.write(run['id']) as conn:
            await store.update(
                conn,
                'step_runs',
                {'run_id': run['id'], 'node_id': node_id},
                status='running',
                attempt=1,
                input=params,
                started_at=_now(),
            )
            await runtime.append_step_event(
                conn, run['id'], node_id, 'step.started'
            )
        return _now()

    async def _unknown_type(
        self, run: store.Row, steps: dict[str, store.Row], node: wf.Node
    ) -> None:
        """Fail the step of ``node`` and the run with ``unknown_type``."""
        code = f'unknown_type:{node.type}'
        async with self.store.write(run['id']) as conn:
            step = steps.get(node.id)
            if step is not None and step['status'] in ('pending', 'running'):
                await self._finish(conn, run, step, 'failed', None, code)
            others = {k: v for k, v in steps.items() if k != node.id}
            await self._close_in(conn, run, others, 'failed', code)

    async def _activator_allowed(
        self, run: store.Row, wf_graph: wf.Graph, owner_team_id: str
    ) -> bool:
        """Check the activator again. Fail the run and pause if not.

        The person who activated the version must still be an active
        member of the run's organization and hold, through that
        membership, every permission that its steps need (ADR 0021).
        An admin passes only as a member too. For the secrets of its
        HTTP request steps, the activator must still be able to grant
        them to the workflow (:meth:`_may_grant`).
        """
        if await self._activator_holds(run, wf_graph, owner_team_id):
            return True
        async with self.store.write(run['id']) as conn:
            # Pause only the activation of the run. Another person can
            # have activated the workflow again since the run was made.
            cur = await conn.execute(
                "UPDATE workflows.workflows SET status = 'paused',"
                ' updated_at = NOW() WHERE id = %s'
                ' AND active_version = %s AND activated_by = %s',
                (run['workflow_id'], run['version'], run['activated_by']),
            )
            if cur.rowcount:
                await runtime.pause_bindings(conn, run['workflow_id'])
            await self._close_in(
                conn, run, {}, 'failed', 'activator_lacks_permission'
            )
        return False

    async def _activator_holds(
        self, run: store.Row, wf_graph: wf.Graph, owner_team_id: str
    ) -> bool:
        found = await self.steps.db.execute(
            _ACTIVATOR_QUERY,
            {'email': run['activated_by'], 'org': run['organization_id']},
            ['is_admin', 'role'],
        )
        if not found:
            return False
        if graph.parse_agtype(found[0]['is_admin']) is True:
            return True
        required: set[str] = set()
        for node in wf_graph.nodes:
            step = registry.require(node.type)
            required |= step.required_permissions(node.params)
        references = http.secret_references(wf_graph.nodes)
        if not (required or references):
            return True
        held = await auth_permissions.load_role_permissions(
            self.steps.db, str(graph.parse_agtype(found[0]['role']))
        )
        if not all(auth_permissions.holds(name, held) for name in required):
            return False
        return await self._may_grant(run, owner_team_id, references, held)

    async def _may_grant(
        self,
        run: store.Row,
        owner_team_id: str,
        references: set[str],
        held: set[str],
    ) -> bool:
        """The activator may still give the workflow the secrets of its
        HTTP request steps (:func:`http.may_grant`). An admin returned
        before this."""

        async def grantable(wanted: set[str]) -> set[str]:
            return await self.store.grantable_bindings(
                run['organization_id'], wanted
            )

        async def owner_team_member() -> bool:
            return bool(
                await self.steps.db.execute(
                    _TEAM_MEMBER_QUERY,
                    {'email': run['activated_by'], 'team': owner_team_id},
                    ['id'],
                )
            )

        return await http.may_grant(
            references,
            is_admin=False,
            held=held,
            grantable=grantable,
            owner_team_member=owner_team_member,
        )

    async def _start(self, run: store.Row, wf_graph: wf.Graph) -> None:
        """Write a step row per node and mark the run ``running``.

        The run stays ``queued`` when a run of its concurrency key became
        ``running`` after the claim: an operator reopened it
        (``imbi.api.workflows.runs._reopen``, which takes the same lock).
        """
        async with self.store.write(run['id']) as conn:
            if run['concurrency_key'] is not None:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s || ':' || %s))",
                    (str(run['workflow_id']), run['concurrency_key']),
                )
                cur = await conn.execute(
                    'SELECT 1 FROM workflow_runtime.runs'
                    ' WHERE workflow_id = %s AND concurrency_key = %s'
                    " AND id <> %s AND status = 'running'",
                    (run['workflow_id'], run['concurrency_key'], run['id']),
                )
                if await cur.fetchone() is not None:
                    return
            # A body node gets a step row per item when its for_each
            # step starts (_start_items).
            in_body = {n for b in walk.bodies(wf_graph).values() for n in b}
            for node in wf_graph.nodes:
                if node.id in in_body:
                    continue
                started = node.id == run['trigger_node_id']
                trigger = registry.require(node.type).trigger
                await conn.execute(
                    'INSERT INTO workflow_runtime.step_runs (run_id,'
                    ' node_id, node_key, node_type, title, status, port,'
                    ' output, started_at, finished_at)'
                    ' VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)'
                    ' ON CONFLICT DO NOTHING',
                    (
                        run['id'],
                        node.id,
                        node.key,
                        node.type,
                        node.title,
                        'succeeded'
                        if started
                        else ('skipped' if trigger else 'pending'),
                        0 if started else None,
                        pg_json.Jsonb(run['payload']) if started else None,
                        _now() if started else None,
                        _now() if trigger else None,
                    ),
                )
            await store.update(
                conn,
                'runs',
                {'id': run['id']},
                status='running',
                started_at=_now(),
            )
            await runtime.append_event(conn, run['id'], 'run.started', {})
            # Trigger steps get their status here, not from a call, so
            # history has an event for each of them too.
            for node in wf_graph.nodes:
                if registry.require(node.type).trigger:
                    started = node.id == run['trigger_node_id']
                    await runtime.append_step_event(
                        conn,
                        run['id'],
                        node.id,
                        'step.succeeded' if started else 'step.skipped',
                    )

    # --- For each -----------------------------------------------------

    async def _start_items(
        self,
        run: store.Row,
        wf_graph: wf.Graph,
        step: store.Row,
        params: dict[str, typing.Any],
    ) -> None:
        """Start a for_each step: write a step row per body node per item.

        The step fails with ``items_not_list`` when ``items`` is not a
        list, and with ``too_many_items`` past ``max_items``.
        """
        raw: typing.Any = params.get('items')
        items: list[typing.Any] = (
            list(typing.cast('abc.Iterable[typing.Any]', raw))
            if isinstance(raw, list)
            else []
        )
        # The static params passed validation at activation, which takes
        # a number in text too, so read the limit as validation does.
        node = next(n for n in wf_graph.nodes if n.id == step['node_id'])
        limit = for_each.Params.model_validate(node.params).max_items
        code = None
        if not isinstance(raw, list):
            code = 'items_not_list'
        elif len(items) > limit:
            code = 'too_many_items'
        async with self.store.write(run['id']) as conn:
            if code is not None:
                await store.update(
                    conn,
                    'step_runs',
                    {'run_id': run['id'], 'node_id': step['node_id']},
                    attempt=1,
                    input=params,
                    started_at=_now(),
                )
                await self._fail(conn, run, step, code)
                return
            body = walk.bodies(wf_graph)[step['node_id']]
            nodes = {n.id: n for n in wf_graph.nodes}
            for index in range(len(items)):
                for node_id in body:
                    node = nodes[node_id]
                    await conn.execute(
                        'INSERT INTO workflow_runtime.step_runs (run_id,'
                        ' node_id, node_key, node_type, title)'
                        ' VALUES (%s, %s, %s, %s, %s)'
                        ' ON CONFLICT DO NOTHING',
                        (
                            run['id'],
                            walk.item_id(node.id, index),
                            walk.item_id(node.key, index),
                            node.type,
                            f'{node.title} [{index}]',
                        ),
                    )
            await store.update(
                conn,
                'step_runs',
                {'run_id': run['id'], 'node_id': step['node_id']},
                status='running',
                attempt=1,
                input=params,
                started_at=_now(),
            )
            await runtime.append_step_event(
                conn, run['id'], step['node_id'], 'step.started'
            )

    async def _settle_items(
        self,
        run: store.Row,
        wf_graph: wf.Graph,
        steps: dict[str, store.Row],
        wired: set[tuple[str, int]],
    ) -> bool:
        """Close failed items and finish for_each steps whose items are
        done. Return whether anything changed.

        An item fails when one of its steps fails and does not take a
        ``Failed`` edge, as a step fails a run. The rest of its steps
        are ``cancelled``, and the next item starts. A for_each step
        takes ``Failed`` when an item failed, else ``Done``.
        """
        status = {n: s['status'] for n, s in steps.items()}
        cancel: list[store.Row] = []
        done: list[tuple[store.Row, list[str], set[int]]] = []
        for loop_id, body in walk.bodies(wf_graph).items():
            loop = steps.get(loop_id)
            if loop is None or loop['status'] != 'running':
                continue
            failed: set[int] = set()
            for index in range(len(loop['input']['items'])):
                rows = {n: steps[walk.item_id(n, index)] for n in body}
                if any(
                    r['status'] == 'failed' and (n, r['port']) not in wired
                    for n, r in rows.items()
                ):
                    failed.add(index)
                    open_rows = [
                        r
                        for r in rows.values()
                        if r['status'] in ('pending', 'running')
                    ]
                    cancel += open_rows
                    status.update(
                        (r['node_id'], 'cancelled') for r in open_rows
                    )
            if all(
                walk.item_done(body, i, status)
                for i in range(len(loop['input']['items']))
            ):
                done.append((loop, body, failed))
        if not cancel and not done:
            return False
        keys = {n.id: n.key for n in wf_graph.nodes}
        async with self.store.write(run['id']) as conn:
            for row in cancel:
                await self._finish(conn, run, row, 'cancelled', None, None)
            for loop, body, failed in done:
                items: list[typing.Any] = loop['input']['items']
                await store.update(
                    conn,
                    'step_runs',
                    {'run_id': run['id'], 'node_id': loop['node_id']},
                    output={
                        'results': [
                            {
                                'index': i,
                                'item': item,
                                'status': 'failed'
                                if i in failed
                                else 'succeeded',
                                'outputs': _item_outputs(keys, body, steps, i),
                            }
                            for i, item in enumerate(items)
                        ]
                    },
                )
                if failed:
                    await self._fail(conn, run, loop, 'item_failed')
                else:
                    await self._finish(
                        conn, run, loop, 'succeeded', for_each.DONE, None
                    )
        return True

    # --- Calls ---------------------------------------------------------

    async def _call(  # noqa: PLR0911
        self,
        run: store.Row,
        wf_graph: wf.Graph,
        steps: dict[str, store.Row],
        node_id: str,
        version: store.Row,
    ) -> datetime.datetime | None:
        """Make one call of a running step and record what it returns.
        ``version`` is the pinned version with the workflow's slug and
        owner team (:meth:`store.Store.load`)."""
        slug: str = version['slug']
        node = _node(wf_graph, node_id)
        step = steps[node_id]
        step_type = registry.require(node.type)
        started_at: datetime.datetime = step['started_at']
        if started_at > _now():
            # A retry whose backoff has not ended. The run can be claimed
            # early when the worker stopped before it released the run
            # with the retry time as its ``due_at``.
            return started_at
        if step['call_started_at'] is not None and (
            step_type.side_effect
            and not step_type.idempotent
            and step_type.plugin is None
        ):
            # A crash or a timeout cut the last call short, and this type
            # cannot find out whether it acted: do not act twice. A plugin
            # step sends the key of that call again, and imbi-api gives
            # its recorded result, call_in_progress, or outcome_unknown.
            async with self.store.write(run['id']) as conn:
                await self._fail(conn, run, step, 'outcome_unknown')
            return _now()
        timeout = node.timeout_seconds or step_type.timeout_seconds
        limit = float(self.config.lease_seconds - 30)
        remaining = math.inf
        deadline = None
        if timeout is not None:
            # The earlier attempts used part of the timeout (#990).
            deadline = started_at + datetime.timedelta(
                seconds=timeout - step['used_seconds']
            )
            remaining = (deadline - _now()).total_seconds()
            if remaining <= 0:
                # No time is left for a retry.
                return await self._error(
                    run, node, step, slug, 'timeout', False
                )
        async with self.store.write(run['id']) as conn:
            await store.update(
                conn,
                'step_runs',
                {'run_id': run['id'], 'node_id': node_id},
                call_started_at=_now(),
            )
        if deadline is not None:
            # The marker write used part of the time that is left.
            remaining = (deadline - _now()).total_seconds()
            if remaining <= 0:
                return await self._error(
                    run, node, step, slug, 'timeout', False
                )
            limit = min(limit, remaining)
        try:
            async with asyncio.timeout(limit):
                outcome = await self.steps.run(
                    executors.Call(
                        organization_id=run['organization_id'],
                        workflow_slug=slug,
                        owner_team_id=version['owner_team_id'],
                        run_id=run['id'],
                        node=node,
                        params=step['input'] or {},
                        state=step['state'],
                        idempotency_key=f'{run["id"]}:{step["node_key"]}',
                        attempt=step['attempt'],
                        time_limit=limit,
                    )
                )
        except executors.StepError as e:
            if e.detail is not None:
                # The step error is the code only; the log has the detail
                # of the API error, such as the fields that are not valid.
                LOGGER.warning(
                    'Run %s: %s failed: %s: %s',
                    run['id'],
                    node.key,
                    e.code,
                    _safe_detail(e.detail),
                )
            return await self._error(
                run,
                node,
                step,
                slug,
                e.code,
                e.retry,
                unreachable=e.unreachable,
                unknown=e.unknown,
                responded=e.responded,
            )
        except TimeoutError:
            # Retry only when the lease, not the step timeout, ended the
            # call, and time is left before the step deadline.
            return await self._error(
                run,
                node,
                step,
                slug,
                'timeout',
                limit < remaining and (deadline is None or _now() < deadline),
            )
        except Exception as e:
            LOGGER.exception('Run %s: %s raised', run['id'], node.key)
            return await self._error(
                run, node, step, slug, type(e).__name__, True, unknown=True
            )
        key = {'run_id': run['id'], 'node_id': node_id}
        # A response from imbi-api ends an outage. A call that yields
        # before it gets one keeps the start of the outage, so its
        # limit does not start again.
        state = {
            k: v
            for k, v in outcome.state.items()
            if k != 'unreachable_since' or not outcome.reached_api
        }
        async with self.store.write(run['id']) as conn:
            if outcome.resume_at is not None:
                await store.update(
                    conn,
                    'step_runs',
                    key,
                    state=state,
                    call_started_at=None,
                )
                if deadline is None:
                    return outcome.resume_at
                # A poll past the step timeout wakes at the timeout.
                return min(outcome.resume_at, deadline)
            await store.update(
                conn,
                'step_runs',
                key,
                state=state,
                output=outcome.output,
            )
            await self._finish(
                conn,
                run,
                step,
                'failed' if outcome.failed else 'succeeded',
                outcome.port,
                None,
            )
        return _now()

    async def _error(  # noqa: PLR0913
        self,
        run: store.Row,
        node: wf.Node,
        step: store.Row,
        slug: str,
        code: str,
        retry: bool,
        *,
        unreachable: bool = False,
        unknown: bool = False,
        responded: bool = False,
    ) -> datetime.datetime:
        """Retry the step after a backoff, or fail it.

        A retry keeps the agent task or the child run of the step; a
        failure cancels it first (best effort), so it does not outlive
        the step.
        ``unreachable`` (no connection to imbi-api, so the request was
        not sent) waits ``UNREACHABLE_BACKOFF`` and does not use a
        retry, until the outage is longer than the step timeout and
        ``UNREACHABLE_LIMIT``. A step with no retries also waits.
        ``unknown`` marks an error that does not tell whether the call
        acted, such as an exception in the engine.
        ``responded`` marks an error response from imbi-api, which ends
        an outage.
        """
        step_type = registry.require(node.type)
        retries = step_type.retries if node.retries is None else node.retries
        if code == 'plugin_timeout' and (
            step_type.side_effect and not step_type.idempotent
        ):
            # imbi-api records the timeout. A repeat of the key gets the
            # same timeout, and a new key can act a second time.
            retry = False
        timeout = node.timeout_seconds or step_type.timeout_seconds
        since = _now()
        first = step['state'].get('unreachable_since')
        answered = self.steps.api.answered_at
        # A response from imbi-api after the outage started (for example,
        # a token refresh) ends it. The state records the end, so a retry
        # on another worker does not count from the old start.
        responded = responded or bool(
            first
            and answered
            and answered > datetime.datetime.fromisoformat(first)
        )
        if unreachable:
            if first and not responded:
                since = datetime.datetime.fromisoformat(first)
            outage = (_now() - since).total_seconds()
            fail = not (
                retry and outage < max(timeout or 0, UNREACHABLE_LIMIT)
            )
        else:
            fail = not (retry and step['attempt'] <= retries)
        if fail:
            await self._cancel_step_work(run, {step['node_id']: step}, slug)
        async with self.store.write(run['id']) as conn:
            # The timeout counts the time of this attempt (#990), the
            # wait for the write lock included. A step that used all of
            # its timeout has no retry.
            used = (_now() - step['started_at']).total_seconds()
            exhausted = (
                not fail
                and timeout is not None
                and step['used_seconds'] + used >= timeout
            )
            if fail or exhausted:
                await self._fail(conn, run, step, code)
            else:
                # The state stays: a deploy or rollback resumes its run.
                # After a timeout, a lost response, or a 5xx with no
                # error code (for example, an HTML 502 page of a proxy),
                # the outcome of the last call is unknown.
                # ``key_attempt`` lets a step (LLM Call, a plugin step)
                # send the key of that call again; after a known error
                # it sends a new one. A failed token refresh or an
                # engine error does not answer for that key, so the key
                # stays. ``unreachable_since`` stays until imbi-api
                # responds (``Outcome.reached_api`` or an error
                # response), so a later outage starts a new limit.
                state = {
                    k: v
                    for k, v in step['state'].items()
                    if k != 'key_attempt'
                    and (k != 'unreachable_since' or not responded)
                }
                if (
                    code == 'timeout'
                    or code.startswith(('http_5', 'token_http_'))
                    or unreachable
                    or unknown
                ):
                    state['key_attempt'] = step['state'].get(
                        'key_attempt', step['attempt']
                    )
                if unreachable:
                    # An outage does not use a retry.
                    attempt = step['attempt']
                    state['unreachable_since'] = since.isoformat()
                    # The jitter spreads the calls of the steps that
                    # wait for the same outage.
                    backoff = UNREACHABLE_BACKOFF * random.uniform(0.8, 1.2)  # noqa: S311
                else:
                    attempt = step['attempt'] + 1
                    backoff = RETRY_BACKOFF * 2 ** (attempt - 2)
                resume_at = _now() + datetime.timedelta(seconds=backoff)
                # The next attempt starts when its backoff ends, so the
                # step timeout does not count the backoff: a timeout
                # shorter than UNREACHABLE_BACKOFF still leaves time for
                # the request.
                await store.update(
                    conn,
                    'step_runs',
                    {'run_id': run['id'], 'node_id': step['node_id']},
                    attempt=attempt,
                    error=code,
                    state=state,
                    call_started_at=None,
                    started_at=resume_at,
                    used_seconds=step['used_seconds'] + used,
                )
                if not (
                    unreachable
                    and not responded
                    and 'unreachable_since' in step['state']
                ):
                    # One event for each outage, not for each call.
                    await runtime.append_step_event(
                        conn,
                        run['id'],
                        step['node_id'],
                        'step.started',
                        retry_of=code,
                    )
                return resume_at
        if exhausted:
            await self._cancel_step_work(run, {step['node_id']: step}, slug)
        return _now()

    async def _fail(
        self, conn: store.Conn, run: store.Row, step: store.Row, code: str
    ) -> None:
        """Fail a step. It takes its ``Failed`` port when it has one."""
        names = registry.require(step['node_type']).ports or ()
        port = names.index('Failed') if 'Failed' in names else None
        await self._finish(conn, run, step, 'failed', port, code)

    async def _finish(  # noqa: PLR0913
        self,
        conn: store.Conn,
        run: store.Row,
        step: store.Row,
        status: walk.Status,
        port: int | None,
        error: str | None,
    ) -> None:
        await store.update(
            conn,
            'step_runs',
            {'run_id': run['id'], 'node_id': step['node_id']},
            status=status,
            port=port,
            error=error,
            call_started_at=None,
            finished_at=_now(),
        )
        await runtime.append_step_event(
            conn, run['id'], step['node_id'], f'step.{status}'
        )

    # --- Close ---------------------------------------------------------

    async def _cancel_step_work(
        self,
        run: store.Row,
        steps: dict[str, store.Row],
        slug: str,
        *,
        every: bool = False,
    ) -> None:
        """Cancel the task of each running agent step, and its open
        child tickets, and the child run of each running run workflow
        step that waits. Best effort.

        With ``every``, when the whole run closes (a cancel or the max
        run time), cancel the tickets of every agent step: a step that
        finished can leave child tickets open, and imbi-api walks the
        descendants of a closed task. A step that made no task or child
        run gets a ``204`` and nothing happens.

        An error is logged and never stops the close of the step or the
        run. The reconcile in imbi-api cancels a task that is still open
        (:func:`imbi.api.workflows.sweeper.cancel_orphan_agent_tasks`),
        and a child run whose step closed.
        """
        for step in steps.values():
            cancel = self._canceller(step, every=every)
            if cancel is None:
                continue
            try:
                await cancel(
                    run['organization_id'], slug, run['id'], step['node_id']
                )
            except Exception:  # noqa: BLE001 -- the reconcile cancels it
                LOGGER.warning(
                    'Run %s: could not cancel the work of %s',
                    run['id'],
                    step['node_key'],
                    exc_info=True,
                )

    def _canceller(
        self, step: store.Row, *, every: bool
    ) -> abc.Callable[[str, str, uuid.UUID, str], abc.Awaitable[None]] | None:
        """Return the cancel of what ``step`` started, if it needs one."""
        running = step['status'] == 'running'
        if step['node_type'] == 'agent' and (every or running):
            return self.steps.cancel_agent_task
        if step['node_type'] == run_workflow.STEP.type and (
            running and _waits(step)
        ):
            return self.steps.cancel_child_run
        if step['node_type'] == run_swarm.STEP.type and running:
            return self.steps.cancel_swarm_run
        return None

    async def _close(
        self,
        run: store.Row,
        steps: dict[str, store.Row],
        status: str,
        error: str | None = None,
    ) -> None:
        async with self.store.write(run['id']) as conn:
            await self._close_in(conn, run, steps, status, error)

    async def _close_in(
        self,
        conn: store.Conn,
        run: store.Row,
        steps: dict[str, store.Row],
        status: str,
        error: str | None,
    ) -> None:
        """Close the run. Open steps are ``cancelled``."""
        for step in steps.values():
            if step['status'] in ('pending', 'running'):
                await self._finish(conn, run, step, 'cancelled', None, None)
        await store.update(
            conn,
            'runs',
            {'id': run['id']},
            status=status,
            error=error,
            closed_at=_now(),
        )
        if status in ('failed', 'timed_out'):
            await runtime.store_failed_step(conn, run['id'])
        await runtime.append_event(
            conn, run['id'], 'run.closed', {'status': status, 'error': error}
        )

    async def _notify_owner_team(self, run: store.Row, slug: str) -> None:
        """The ``notify_owner_team`` failure policy. Best effort."""
        try:
            await self.steps.notify_failure(
                run['organization_id'], slug, run['id']
            )
        except Exception:  # noqa: BLE001 -- the run is closed already
            LOGGER.warning(
                'Could not tell the owner team that run %s failed',
                run['id'],
                exc_info=True,
            )

    async def _notify_ticket(
        self, run: store.Row, wf_settings: wf.Settings, slug: str
    ) -> None:
        """Comment on the ticket that started a failed or timed out
        run, with ``notify_ticket_on_failure``. Best effort."""
        if (
            not wf_settings.notify_ticket_on_failure
            or run['origin_kind'] not in TICKET_ORIGIN_KINDS
        ):
            return
        try:
            await self.steps.notify_ticket_failure(
                run['organization_id'], slug, run['id']
            )
        except (executors.StepError, psycopg.Error):
            # The run is closed already.
            LOGGER.warning(
                'Could not tell the ticket of run %s that it stopped',
                run['id'],
                exc_info=True,
            )


def _waits(step: store.Row) -> bool:
    """Whether a run workflow step waits for its child run. The parent
    never cancels a child run that it does not wait on."""
    params: dict[str, typing.Any] = step['input'] or {}
    return params.get('wait', True) is not False


# --- For each ------------------------------------------------------------


def _node(wf_graph: wf.Graph, row_id: str) -> wf.Node:
    """Return the node of a step row. The node of an item row has the
    row's id and key, so its calls and keys are the item's own."""
    node_id = walk.node_of(row_id, wf_graph)
    node = next(n for n in wf_graph.nodes if n.id == node_id)
    if node_id == row_id:
        return node
    index = int(row_id.rpartition('.')[2])
    return node.model_copy(
        update={'id': row_id, 'key': walk.item_id(node.key, index)}
    )


def _item_scope(
    wf_graph: wf.Graph, steps: dict[str, store.Row], row_id: str
) -> tuple[dict[str, store.Row], dict[str, typing.Any]]:
    """Return the step rows that a step can reference, and its item.

    A body step of item ``n`` sees the rows of item ``n`` under the ids
    and keys of their nodes, and ``item`` and ``index``. Other item rows
    are left out.
    """
    nodes = {n.id: n for n in wf_graph.nodes}
    scope = {k: v for k, v in steps.items() if k in nodes}
    for loop_id, body in walk.bodies(wf_graph).items():
        try:
            _, index = walk.item_of(row_id, set(body))
        except ValueError:
            continue
        for node_id in body:
            row = steps.get(walk.item_id(node_id, index))
            if row is not None:
                scope[node_id] = {
                    **row,
                    'node_id': node_id,
                    'node_key': nodes[node_id].key,
                }
        items: list[typing.Any] = steps[loop_id]['input']['items']
        return scope, {'item': items[index], 'index': index}
    return scope, {}


def _item_outputs(
    keys: dict[str, str],
    body: list[str],
    steps: dict[str, store.Row],
    index: int,
) -> dict[str, typing.Any]:
    """Return the output of each body step that ran for an item, by key."""
    outputs: dict[str, typing.Any] = {}
    for node_id in body:
        row = steps[walk.item_id(node_id, index)]
        if row['status'] in ('succeeded', 'failed'):
            outputs[keys[node_id]] = row['output'] or {}
    return outputs


# --- References ----------------------------------------------------------


def _safe_detail(detail: object) -> object:
    """Return the parts of an API error detail that are safe to log. A
    detail can hold request input, such as ticket text or custom field
    values in the ``input`` of a validation error, so only the error,
    the message, and the field names stay."""
    if isinstance(detail, dict):
        found = typing.cast('dict[str, typing.Any]', detail)
        safe: dict[str, typing.Any] = {
            k: found[k] for k in ('error', 'message') if k in found
        }
        if isinstance(found.get('missing'), list):
            safe['missing'] = [_item(m, 'field') for m in found['missing']]
        if isinstance(found.get('invalid'), list):
            safe['invalid'] = [
                {'field': _item(i, 'field'), 'message': _item(i, 'message')}
                for i in found['invalid']
            ]
        return safe
    if isinstance(detail, list):
        return [
            {'loc': _item(item, 'loc'), 'msg': _item(item, 'msg')}
            for item in typing.cast('list[object]', detail)
        ]
    if isinstance(detail, str):
        return detail[:200]
    return type(detail).__name__


def _item(item: object, key: str) -> typing.Any:
    """Return ``item[key]`` of a dict item, else ``None``."""
    if isinstance(item, dict):
        return typing.cast('dict[str, typing.Any]', item).get(key)
    return None


def _blank_output(
    node: wf.Node | None, node_type: str
) -> dict[str, typing.Any]:
    """Return empty text for each output field of a skipped node.

    The ``result`` of a step with structured output has empty text for
    each of its output fields too.
    """
    step = registry.require(node_type)
    blank: dict[str, typing.Any] = dict.fromkeys(step.output.model_fields, '')
    fields = agent_step.structured_fields(step, node.params) if node else None
    if fields is not None:
        blank['result'] = agent_step.blank_result(fields)
    return blank


def _scope(
    steps: dict[str, store.Row],
    roots: dict[str, typing.Any],
    nodes: abc.Mapping[str, wf.Node],
) -> tuple[dict[str, typing.Any], dict[str, typing.Any]]:
    """Return the values that references can name: typed, and for text.

    ``roots`` are the names that are not step keys: ``trigger``, and
    ``item`` and ``index`` for a step of a for_each body. A root wins
    over a step with the same key, so a skipped trigger node keyed
    ``trigger`` cannot hide the payload. A skipped node resolves to
    nothing: ``None`` as a whole value, and empty text for each of its
    output fields in a template.
    """
    typed: dict[str, typing.Any] = {}
    text: dict[str, typing.Any] = {}
    for node_id, step in steps.items():
        key = step['node_key']
        if step['status'] in ('succeeded', 'failed'):
            typed[key] = text[key] = step['output'] or {}
        elif step['status'] == 'skipped':
            typed[key] = None
            text[key] = _blank_output(nodes.get(node_id), step['node_type'])
    typed.update(roots)
    text.update(roots)
    return typed, text


def _escaped[T](value: T, escape: abc.Callable[[str], str]) -> T:
    """Return ``value`` with ``escape`` applied to each string in it.

    Keys take only the mrkdwn escape (:func:`slack_step.escape`): a
    template can print them with ``for`` or ``tojson``, and a Markdown
    escape would break a lookup such as ``trigger.pull_request``.
    """
    if isinstance(value, str):
        return typing.cast('T', escape(value))
    if isinstance(value, dict):
        mapping = typing.cast('dict[str, typing.Any]', value)
        return typing.cast(
            'T',
            {
                slack_step.escape(k): _escaped(v, escape)
                for k, v in mapping.items()
            },
        )
    if isinstance(value, list):
        items = typing.cast('list[typing.Any]', value)
        return typing.cast('T', [_escaped(v, escape) for v in items])
    return value


def _escaped_inputs(
    steps: dict[str, store.Row],
    payload: dict[str, typing.Any],
    escape: abc.Callable[[str], str],
) -> tuple[dict[str, store.Row], dict[str, typing.Any]]:
    """Return the values that references can name, escaped.

    ``escape`` applies to the trigger payload and to each step output,
    so it changes each value that a template puts in a parameter, and
    not the text of the template.
    """
    escaped = {
        node_id: {**step, 'output': _escaped(step['output'], escape)}
        for node_id, step in steps.items()
    }
    return escaped, _escaped(payload, escape)


async def _render_slack(
    params: dict[str, typing.Any],
    steps: dict[str, store.Row],
    payload: dict[str, typing.Any],
    item: dict[str, typing.Any],
    nodes: abc.Mapping[str, wf.Node],
) -> dict[str, typing.Any]:
    """Render the params of a slack step with each template value
    escaped. ``text`` is Markdown, so its values take
    :func:`slack_messages.escape_markdown` and a ticket title cannot add
    a link. The other params (an email, a channel id) take only
    :func:`slack_step.escape`, so an email such as ``a_b@x.com`` stays
    as written."""
    text = {k: v for k, v in params.items() if k == 'text'}
    other = {k: v for k, v in params.items() if k != 'text'}
    rendered: dict[str, typing.Any] = {}
    for part, escape in (
        (other, slack_step.escape),
        (text, slack_messages.escape_markdown),
    ):
        if not any('{{' in str(v) or '{%' in str(v) for v in part.values()):
            rendered |= part  # No template: skip the copy and the render.
            continue
        part_steps, part_payload = _escaped_inputs(steps, payload, escape)
        rendered |= await _render(
            part,
            part_steps,
            {'trigger': part_payload, **_escaped(item, escape)},
            nodes,
        )
    return rendered


def _lookup(path: str, scope: dict[str, typing.Any]) -> typing.Any:
    value: typing.Any = scope
    for part in path.split('.'):
        if not isinstance(value, dict):
            return None
        value = typing.cast('dict[str, typing.Any]', value).get(part)
    return value


async def _render(
    params: dict[str, typing.Any],
    steps: dict[str, store.Row],
    roots: dict[str, typing.Any],
    nodes: abc.Mapping[str, wf.Node],
    raw: frozenset[str] = frozenset(),
) -> dict[str, typing.Any]:
    """Resolve the references in ``params`` (ADR 0021, References).

    A value that is one reference resolves to the typed value. Any other
    template renders as text in the sandbox of the prompt CMS. The
    top-level keys in ``raw`` (a script's code) are kept as written.

    Raises:
        rendering.RenderError: A template fails.

    """
    scope, variables = _scope(steps, roots, nodes)
    sources: dict[str, str] = {}
    paths: dict[str, list[str]] = {}

    def collect(value: typing.Any, parts: list[str]) -> typing.Any:
        if isinstance(value, dict):
            mapping = typing.cast('dict[str, typing.Any]', value)
            return {k: collect(v, [*parts, k]) for k, v in mapping.items()}
        if isinstance(value, list):
            items = typing.cast('list[typing.Any]', value)  # type: ignore[redundant-cast]
            return [collect(v, [*parts, str(i)]) for i, v in enumerate(items)]
        if not isinstance(value, str) or (
            '{{' not in value and '{%' not in value
        ):
            return value
        whole = wf.WHOLE_REFERENCE.match(value)
        if whole:
            return _lookup(whole.group(1), scope)
        key = str(len(sources))
        sources[key] = value
        paths[key] = parts
        return value

    resolved = typing.cast(
        'dict[str, typing.Any]',
        collect({k: v for k, v in params.items() if k not in raw}, []),
    )
    resolved.update((k, v) for k, v in params.items() if k in raw)
    if not sources:
        return resolved
    schema = {
        k: models.PromptVariable(
            type='any' if k in for_each.ITEM_SCOPE else 'object'
        )
        for k in variables
    }
    if render_pool.in_process():
        rendered = await rendering.render_sources_local(
            schema, variables, {}, sources
        )
    else:
        rendered = await render_pool.get_pool().render_sources(
            schema, variables, {}, sources
        )
    for key, text in rendered.items():
        _assign(resolved, paths[key], text)
    return resolved


def _assign(target: typing.Any, parts: list[str], value: str) -> None:
    for part in parts[:-1]:
        target = target[int(part) if isinstance(target, list) else part]
    last = parts[-1]
    if isinstance(target, list):
        typing.cast('list[typing.Any]', target)[int(last)] = value  # type: ignore[redundant-cast]
    else:
        typing.cast('dict[str, typing.Any]', target)[last] = value

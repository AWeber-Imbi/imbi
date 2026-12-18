"""Start the ``ticket_state_changed`` triggers of a ticket that changes,
the ``ticket_commented`` triggers of a person's comment on it, the
``ticket_fields_changed`` triggers of a change of its custom fields, and
the ``ticket_labels_changed`` triggers of a change of its labels.

A comment works as a change does, with its own ``comment_outbox`` row
(the comment filter, :func:`has_comment_bindings`) and its own
bindings; its runs count in the same depth and lineage. A custom field
change works the same way, with a ``fields_outbox`` row (the fields
filter, :func:`has_fields_bindings`). A label change writes its
``labels`` to the ``fields_outbox`` row of the write (the labels
filter, :func:`has_labels_bindings`), and the row is done when the runs
of both triggers started.

A ticket change hook (:func:`imbi.api.tickets.store.
register_change_hook`). The transaction that creates a ticket or changes
its status writes a ``trigger_outbox`` row for the change, when the org
has a binding (:func:`has_bindings`, the outbox filter). The hook reads
the rows of the ticket, and for each one reads the enabled bindings of
the active workflows of the ticket's org and starts a run for each
trigger whose params match. The ticket id and the trigger node id with
the outbox row id are the idempotency key, so a repeat starts no second
run.

The trigger deletes a row when no run failed to start; else the
workflow sweep calls the trigger again
(:func:`imbi.api.workflows.sweeper.retry_task_triggers`).

A run that a ticket change starts can give an agent a ticket, which
changes (or delegates a child ticket that changes) and starts a run
again. :data:`MAX_DEPTH` stops such a chain: the run origin records its
depth, an agent step copies the run origin into its ticket, and the
depth is read from the root ticket of the changed ticket's chain, which
every delegated child shares.

Each ticket changes state many times, so each level can start several
runs, and the depth alone does not bound the work. The run origin also
records the lineage: the id of the first ticket, which no run started.
:data:`MAX_LINEAGE_RUNS` caps the runs of one lineage that workflows
cause in an hour (:data:`imbi.api.workflows.runs.LINEAGE_WINDOW`): a
rate limit, so a long-lived ticket keeps working while a loop of
workflows that start each other stops. The runs of a person's comment
or change record ``by_person`` in their origin: they neither count nor
stop at the cap, since people, not workflows, bound them. A change
that the cap stops gets one comment on its ticket per hour: each
ticket that the cap stops tells its own people
(:meth:`TaskTrigger._comment_capped`).
"""

import dataclasses
import datetime
import logging
import typing
import uuid
from collections import abc

from imbi.api.tickets import store as task_store
from imbi.api.workflows import runs as runs_module
from imbi.api.workflows import store, tickets
from imbi.common import graph as graph_db
from imbi.common.labels import normalize_labels
from imbi.common.workflows import graph, validation
from imbi.common.workflows.registry import (
    ticket_commented,
    ticket_fields_changed,
    ticket_labels_changed,
    ticket_state_changed,
)

LOGGER = logging.getLogger(__name__)

KIND = ticket_state_changed.TYPE
COMMENT_KIND = ticket_commented.TYPE
FIELDS_KIND = ticket_fields_changed.TYPE
LABELS_KIND = ticket_labels_changed.TYPE

#: The origin kinds of the runs that tickets start. A ticket that an
#: agent step of such a run makes carries the run origin, so each counts
#: in the depth and the lineage of a chain.
KINDS = frozenset({KIND, COMMENT_KIND, FIELDS_KIND, LABELS_KIND})

#: The origin kinds whose origin records a depth and a lineage: the
#: runs that tickets start, and the child runs of ``run_workflow``
#: steps. A ticket that an agent step of a child run makes
#: carries the child run's origin, so its chain goes on from there. The
#: tickets of a swarm run that a ``run_swarm`` step started carry its
#: depth and lineage; those of a run that a person started carry none,
#: so they start a chain at depth 1.
CHAINED_KINDS = KINDS | {runs_module.CHILD_KIND, task_store.SWARM_RUN_ORIGIN}

#: The most runs in one chain of ticket -> run -> ticket -> run.
MAX_DEPTH = 5

#: The most runs of one lineage in an hour
#: (:data:`imbi.api.workflows.runs.LINEAGE_WINDOW`), at all depths: the
#: runs that its tickets start, and the child runs and swarm runs of its
#: steps. The runs of a person's comment or change do not count
#: (:func:`imbi.api.workflows.runs.lineage_runs`). Each write counts the
#: lineage under its lock, so calls of one lineage at the same time
#: cannot go past it.
MAX_LINEAGE_RUNS = 25

#: Who writes the comment of a change that the lineage cap stops. A
#: system comment starts no ``ticket_commented`` run.
_ACTOR = task_store.Actor('system', 'imbi-workflows', 'api')


async def has_bindings(conn: task_store.Conn, organization_id: str) -> bool:
    """Return whether the org has an enabled ``ticket_state_changed``
    binding of an active workflow: the outbox filter of the ticket store
    (:func:`imbi.api.tickets.store.register_outbox_filter`). It runs in
    the transaction of each ticket change, so it reads one partial
    index (``trigger_bindings_ticket_state_changed_idx``)."""
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM workflows.trigger_bindings AS b'
        ' JOIN workflows.workflows AS w ON w.id = b.workflow_id'
        # A literal type, so the planner uses the partial index.
        " WHERE b.type = 'ticket_state_changed' AND b.organization_id = %s"
        " AND b.enabled AND NOT b.removed AND w.status = 'active')",
        (organization_id,),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


#: The states whose change carries an outcome: a close, and the end of
#: the agent of a ticket that goes to its owner for review.
OUTCOME_STATES = frozenset({'closed', 'needs_review'})


async def has_comment_bindings(
    conn: task_store.Conn, organization_id: str
) -> bool:
    """Return whether the org has an enabled ``ticket_commented``
    binding of an active workflow: the comment filter of the ticket
    store (:func:`imbi.api.tickets.store.register_comment_filter`)."""
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM workflows.trigger_bindings AS b'
        ' JOIN workflows.workflows AS w ON w.id = b.workflow_id'
        # A literal type, so the planner uses the partial index.
        " WHERE b.type = 'ticket_commented' AND b.organization_id = %s"
        " AND b.enabled AND NOT b.removed AND w.status = 'active')",
        (organization_id,),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def has_fields_bindings(
    conn: task_store.Conn, organization_id: str
) -> bool:
    """Return whether the org has an enabled ``ticket_fields_changed``
    binding of an active workflow: the fields filter of the ticket
    store (:func:`imbi.api.tickets.store.register_fields_filter`)."""
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM workflows.trigger_bindings AS b'
        ' JOIN workflows.workflows AS w ON w.id = b.workflow_id'
        # A literal type, so the planner uses the partial index.
        " WHERE b.type = 'ticket_fields_changed' AND b.organization_id = %s"
        " AND b.enabled AND NOT b.removed AND w.status = 'active')",
        (organization_id,),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


async def has_labels_bindings(
    conn: task_store.Conn, organization_id: str
) -> bool:
    """Return whether the org has an enabled ``ticket_labels_changed``
    binding of an active workflow: the labels filter of the ticket
    store (:func:`imbi.api.tickets.store.register_labels_filter`)."""
    cursor = await conn.execute(
        'SELECT EXISTS (SELECT 1 FROM workflows.trigger_bindings AS b'
        ' JOIN workflows.workflows AS w ON w.id = b.workflow_id'
        # A literal type, so the planner uses the partial index.
        " WHERE b.type = 'ticket_labels_changed' AND b.organization_id = %s"
        " AND b.enabled AND NOT b.removed AND w.status = 'active')",
        (organization_id,),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


def _same(value: typing.Any, wanted: typing.Any) -> bool:
    """Return whether a field ``value`` is the ``to_values`` entry
    ``wanted``. ``True`` is not ``1``."""
    return value == wanted and isinstance(value, bool) == isinstance(
        wanted, bool
    )


def _in_initiative(binding: store.Row, task: store.Row) -> bool:
    """Return whether the ticket is in one of the ``initiatives`` of
    ``binding``, as it was read."""
    keys: list[str] = binding['params'].get('initiatives') or []
    initiative: store.Row = task.get('initiative') or {}
    return not keys or initiative.get('key') in [k.upper() for k in keys]


def _field_match(
    binding: store.Row, row: store.Row
) -> dict[str, typing.Any] | None:
    """Return the first change of the ``fields_outbox`` ``row`` that
    starts a run of ``binding``, else ``None``. ``fields`` names the
    field and ``to_values`` its new value. A workflow activated after
    the write does not match, as for changes."""
    if binding['activated_at'] > row['created_at']:
        return None
    params: dict[str, typing.Any] = binding['params']
    fields: list[str] = params.get('fields') or []
    to_values: list[typing.Any] = params.get('to_values') or []
    change: dict[str, typing.Any]
    for change in row['changes']:
        if fields and change['field'] not in fields:
            continue
        if not to_values or any(_same(change['to'], v) for v in to_values):
            return change
    return None


def _label_matches(binding: store.Row, row: store.Row) -> bool:
    """Return whether the ``labels`` of the ``fields_outbox`` ``row``
    start a run of ``binding``: a label of ``added`` was added, or one
    of ``removed`` was removed. With both empty, any label change
    matches. A workflow activated after the write does not match, as
    for changes."""
    changes: dict[str, list[str]] | None = row.get('labels')
    if not changes or binding['activated_at'] > row['created_at']:
        return False
    params: dict[str, typing.Any] = binding['params']
    added: list[str] = normalize_labels(params.get('added') or [])
    removed: list[str] = normalize_labels(params.get('removed') or [])
    if not added and not removed:
        return True
    return any(label in added for label in changes['added']) or any(
        label in removed for label in changes['removed']
    )


def _comment_matches(binding: store.Row, comment: store.Row) -> bool:
    """Return whether a comment starts a run of ``binding``: its
    ``states`` name the status of the ticket at the comment. A workflow
    activated after the comment does not match, as for changes."""
    params: dict[str, typing.Any] = binding['params']
    states: list[str] = params.get('states') or []
    return binding['activated_at'] <= comment['created_at'] and (
        not states or comment['status'] in states
    )


def _outcome(task: store.Row, change: store.Row) -> str | None:
    """Return the outcome of a close or a review. The outbox row keeps
    it, as ``task`` can be a snapshot from before the close; a row of
    the release before ``ticket_state_changed`` has none. A ticket in
    review has no outcome of its own until the owner closes it."""
    if change.get('outcome'):
        return str(change['outcome'])
    if change['to_state'] == 'closed':
        closed: str | None = task['outcome']
        return closed
    return None


def _legacy(change: store.Row) -> bool:
    """Return whether ``change`` is a row of a release before 2.67.0,
    which records no reason and no holder."""
    return change.get('to_assignee_kind') is None


def _reason(task: store.Row, change: store.Row) -> str | None:
    """Return the reason of the outcome of ``change``. A row of 2.67.0
    or later keeps it, even when it is NULL, so a later close of the
    ticket does not lend its reason; an older close reads the ticket,
    as :func:`_outcome` does."""
    if not _legacy(change):
        recorded: str | None = change['reason']
        return recorded
    if change['to_state'] == 'closed':
        reason: str | None = task['outcome_reason']
        return reason
    return None


def _people(task: store.Row, change: store.Row) -> dict[str, typing.Any]:
    """Return the fields of the payload about where the ticket came from
    and who held it, before and after the change. The holders come from
    the outbox row, as a hand-off before a retry changes the ticket; an
    older row has none, so they are ``None``."""
    kind = change.get('to_assignee_kind')
    return {
        'origin_kind': task['origin_kind'],
        'owner': task['owner'],
        'assignee_kind': kind,
        'assignee': change['to_assignee'] if kind == 'person' else None,
        'from_assignee_kind': change.get('from_assignee_kind'),
        'from_assignee': change.get('from_assignee'),
        'description': task['description'],
    }


def _matches(binding: store.Row, task: store.Row, change: store.Row) -> bool:
    """Return whether a change of ``task`` starts a run of ``binding``.

    ``states`` names the new state; ``created`` also names a creation.
    A close row of the release before ``ticket_state_changed`` also has
    no ``from_state``, so a creation is a change to a state that is not
    ``closed``. ``outcomes`` applies only to a close and to a review
    (:data:`OUTCOME_STATES`). ``agent_id``
    matches the agent that held the ticket at the change, which a later
    handoff does not change. ``types`` matches the ticket's type. A
    workflow
    activated after the change does not match, so the sweep that calls
    the trigger again starts no run that the change hook could not have
    started.
    """
    params: dict[str, typing.Any] = binding['params']
    agent_id = params.get('agent_id')
    states: list[str] = params.get('states') or []
    outcomes: list[str] = params.get('outcomes') or []
    types: list[str] = params.get('types') or []
    to_state = change['to_state']
    created = change['from_state'] is None and to_state != 'closed'
    return (
        binding['activated_at'] <= change['created_at']
        and (not agent_id or agent_id == change['agent_id'])
        and (not types or task.get('type') in types)
        and (
            not states
            or to_state in states
            or (created and 'created' in states)
        )
        and (
            to_state not in OUTCOME_STATES
            or not outcomes
            or _outcome(task, change) in outcomes
        )
    )


def _lineage(root: store.Row) -> str:
    """Return the lineage of the runs that a ticket of the chain of
    ``root`` starts."""
    if root['origin_kind'] in CHAINED_KINDS:
        origin: dict[str, typing.Any] = root['origin'] or {}
        return str(origin.get('lineage') or root['id'])
    return str(root['id'])


def _depth(root: store.Row | None) -> int:
    """Return the depth of a run that a ticket of the chain of ``root``
    starts. A missing root counts as the deepest chain."""
    if root is None:
        return MAX_DEPTH + 1
    if root['origin_kind'] not in CHAINED_KINDS:
        return 1
    origin: dict[str, typing.Any] = root['origin'] or {}
    return int(origin.get('depth', 0)) + 1


def _hour() -> str:
    """Return the UTC hour of now, the window of a cap comment key."""
    return datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%dT%H')


@dataclasses.dataclass
class _Chain:
    """The depth and lineage of the runs that a ticket starts, and
    whether a person caused them: those runs do not count in the
    lineage cap."""

    depth: int
    lineage: str
    by_person: bool = False


class TaskTrigger:
    def __init__(
        self,
        definitions: store.WorkflowStore,
        runs: runs_module.RunStore,
        tasks: task_store.TicketStore,
        db: abc.Callable[[], graph_db.Graph | None],
    ) -> None:
        """``db`` returns the graph, for the slugs of the ticket's org
        and agent (:func:`tickets.attributes`)."""
        self._definitions = definitions
        self._runs = runs
        self._tasks = tasks
        self._db = db

    async def __call__(self, task: store.Row, outbox: bool = True) -> None:
        """Start the runs of each pending change and comment of
        ``task``. Without an outbox row from the transaction, there is
        nothing to start."""
        if not outbox:
            return
        changes = await self._tasks.state_changes(task['id'])
        comments = await self._tasks.comments(task['id'])
        fields = await self._tasks.field_changes(task['id'])
        if not changes and not comments and not fields:
            return
        root = await self._tasks.chain_root(task)
        depth = _depth(root)
        lineage = '' if root is None else _lineage(root)
        if depth > MAX_DEPTH:
            self._warn_capped(task, lineage)
            await self._tasks.triggers_started([c['id'] for c in changes])
            await self._tasks.comments_started([c['id'] for c in comments])
            await self._tasks.field_changes_started([f['id'] for f in fields])
            return
        bindings = [
            b
            for b in await self._definitions.active_bindings(
                task['organization_id'],
                [KIND, COMMENT_KIND, FIELDS_KIND, LABELS_KIND],
            )
            if _in_initiative(b, task)
        ]
        chain = _Chain(depth, lineage)
        started: list[uuid.UUID] = []
        for change in changes:
            if await self._start(
                task,
                change,
                [b for b in bindings if b['type'] == KIND],
                dataclasses.replace(chain, by_person=change['by_person']),
            ):
                started.append(change['id'])
        await self._tasks.triggers_started(started)
        started = []
        for comment in comments:
            # The comment outbox holds only the comments of people.
            if await self._start_comment(
                task,
                comment,
                [b for b in bindings if b['type'] == COMMENT_KIND],
                dataclasses.replace(chain, by_person=True),
            ):
                started.append(comment['id'])
        await self._tasks.comments_started(started)
        started = []
        for row in fields:
            row_chain = dataclasses.replace(chain, by_person=row['by_person'])
            # Both run, so a failure of one does not skip the other.
            fields_ok = await self._start_fields(
                task,
                row,
                [b for b in bindings if b['type'] == FIELDS_KIND],
                row_chain,
            )
            labels_ok = await self._start_labels(
                task,
                row,
                [b for b in bindings if b['type'] == LABELS_KIND],
                row_chain,
            )
            if fields_ok and labels_ok:
                started.append(row['id'])
        await self._tasks.field_changes_started(started)

    @staticmethod
    def _warn_capped(task: store.Row, lineage: str) -> None:
        LOGGER.warning(
            'Ticket %s starts no more workflow runs: its chain is past %d'
            ' deep or its lineage %s started %d runs in the last hour',
            task['id'],
            MAX_DEPTH,
            lineage,
            MAX_LINEAGE_RUNS,
        )

    async def _comment_capped(self, task: store.Row, lineage: str) -> None:
        """Tell the people of ``task`` that the lineage cap stopped its
        runs: one comment per ticket, lineage, and hour (the comment key
        is per ticket), by :data:`_ACTOR`. A
        failure is logged: the comment must not stop the trigger."""
        hour = _hour()
        body = (
            'Imbi stopped starting workflow runs for this ticket for now:'
            f' {MAX_LINEAGE_RUNS} workflow runs started for it and its'
            ' related tickets in the last hour. That usually means two'
            ' workflows are triggering each other. Changes start runs'
            ' again within an hour.'
        )
        try:
            await self._tasks.reply(
                task['organization_id'],
                task['short_id'],
                body,
                _ACTOR,
                comment_key=f'lineage-cap-{lineage}-{hour}',
            )
        except task_store.TaskClosed:
            # A closed ticket takes no new comment.
            LOGGER.debug(
                'Ticket %s is closed: no lineage cap comment', task['id']
            )
        except Exception:  # the comment must not stop the trigger
            LOGGER.exception(
                'Ticket %s got no lineage cap comment', task['id']
            )

    async def _start(
        self,
        task: store.Row,
        change: store.Row,
        bindings: list[store.Row],
        chain: _Chain,
    ) -> bool:
        """Start a run for each binding that ``change`` matches
        (:meth:`_run`). Return ``False`` when a run failed to start."""
        failed = False
        # Built for the first match only: most changes start no run.
        payload: dict[str, typing.Any] | None = None
        for binding in bindings:
            if not _matches(binding, task, change):
                continue
            if payload is None:
                ended = change['to_state'] in OUTCOME_STATES
                payload = {
                    'task_id': task['short_id'],
                    'agent_id': change['agent_id'],
                    'outcome': _outcome(task, change) if ended else None,
                    'reason': _reason(task, change) if ended else None,
                    'from_state': change['from_state'],
                    'to_state': change['to_state'],
                    **_people(task, change),
                    **await tickets.attributes(
                        self._db(), {**task, 'agent_id': change['agent_id']}
                    ),
                }
            failed = (
                not await self._run(
                    task, binding, KIND, change['id'], payload, chain
                )
                or failed
            )
        return not failed

    async def _start_comment(
        self,
        task: store.Row,
        comment: store.Row,
        bindings: list[store.Row],
        chain: _Chain,
    ) -> bool:
        """Start a run for each binding that ``comment`` matches, as
        :meth:`_start` does for a change."""
        failed = False
        payload: dict[str, typing.Any] | None = None
        for binding in bindings:
            if not _comment_matches(binding, comment):
                continue
            if payload is None:
                payload = await self._comment_payload(task, comment)
            failed = (
                not await self._run(
                    task, binding, COMMENT_KIND, comment['id'], payload, chain
                )
                or failed
            )
        return not failed

    async def _start_fields(
        self,
        task: store.Row,
        row: store.Row,
        bindings: list[store.Row],
        chain: _Chain,
    ) -> bool:
        """Start a run for each binding that the ``fields_outbox``
        ``row`` matches, as :meth:`_start` does for a change. The
        payload names the first change that matched each binding."""
        failed = False
        base: dict[str, typing.Any] | None = None
        for binding in bindings:
            change = _field_match(binding, row)
            if change is None:
                continue
            if base is None:
                base = await self._fields_payload(task, row)
            payload = {
                **base,
                'field': change['field'],
                'from_value': change['from'],
                'to_value': change['to'],
            }
            failed = (
                not await self._run(
                    task, binding, FIELDS_KIND, row['id'], payload, chain
                )
                or failed
            )
        return not failed

    async def _start_labels(
        self,
        task: store.Row,
        row: store.Row,
        bindings: list[store.Row],
        chain: _Chain,
    ) -> bool:
        """Start a run for each binding that the ``labels`` of the
        ``fields_outbox`` ``row`` match, as :meth:`_start` does for a
        change."""
        failed = False
        payload: dict[str, typing.Any] | None = None
        for binding in bindings:
            if not _label_matches(binding, row):
                continue
            if payload is None:
                payload = await self._labels_payload(task, row)
            failed = (
                not await self._run(
                    task, binding, LABELS_KIND, row['id'], payload, chain
                )
                or failed
            )
        return not failed

    async def _labels_payload(
        self, task: store.Row, row: store.Row
    ) -> dict[str, typing.Any]:
        person = task['assignee_kind'] == 'person'
        return {
            'task_id': task['short_id'],
            'added': row['labels']['added'],
            'removed': row['labels']['removed'],
            'status': row['status'],
            'origin_kind': task['origin_kind'],
            'owner': task['owner'],
            'assignee_kind': task['assignee_kind'],
            'assignee': task['assignee'] if person else None,
            'description': task['description'],
            **await tickets.attributes(self._db(), task),
        }

    async def _fields_payload(
        self, task: store.Row, row: store.Row
    ) -> dict[str, typing.Any]:
        person = task['assignee_kind'] == 'person'
        return {
            'task_id': task['short_id'],
            'changes': row['changes'],
            'status': row['status'],
            'origin_kind': task['origin_kind'],
            'owner': task['owner'],
            'assignee_kind': task['assignee_kind'],
            'assignee': task['assignee'] if person else None,
            'description': task['description'],
            **await tickets.attributes(self._db(), task),
        }

    async def _comment_payload(
        self, task: store.Row, comment: store.Row
    ) -> dict[str, typing.Any]:
        person = task['assignee_kind'] == 'person'
        return {
            'task_id': task['short_id'],
            'comment': comment['body'],
            'author': comment['author'],
            'channel': comment['channel'],
            'seq': comment['seq'],
            'status': comment['status'],
            'origin_kind': task['origin_kind'],
            'owner': task['owner'],
            'assignee_kind': task['assignee_kind'],
            'assignee': task['assignee'] if person else None,
            'description': task['description'],
            **await tickets.attributes(self._db(), task),
        }

    async def _run(
        self,
        task: store.Row,
        binding: store.Row,
        kind: str,
        key: uuid.UUID,
        payload: dict[str, typing.Any],
        chain: _Chain,
    ) -> bool:
        """Start the run of ``binding`` for the outbox row ``key``, unless
        its lineage holds :data:`MAX_LINEAGE_RUNS` runs and a workflow
        caused it. Return ``False`` when it failed to start for a reason
        other than an inactive workflow or the lineage cap."""
        workflow_id = binding['workflow_id']
        origin: dict[str, typing.Any] = {
            'kind': kind,
            'task_id': task['short_id'],
            'depth': chain.depth,
            'lineage': chain.lineage,
        }
        if chain.by_person:
            origin['by_person'] = True
        try:
            settings = graph.Settings.model_validate(binding['settings'])
            await self._runs.create(
                runs_module.NewRun(
                    organization_id=task['organization_id'],
                    workflow_id=workflow_id,
                    version=binding['active_version'],
                    trigger_node_id=binding['node_id'],
                    origin_kind=kind,
                    origin_id=str(task['id']),
                    origin=origin,
                    # One run per binding and outbox row.
                    idempotency_key=f'{binding["node_id"]}:{key}',
                    payload=payload,
                    concurrency_key=validation.concurrency_key(
                        settings, str(workflow_id), payload
                    ),
                    activated_by=binding['activated_by'],
                    dedupe_key=validation.dedupe_key(settings, payload),
                    dedupe_window_seconds=settings.dedupe_window_seconds,
                    skip_duplicate=True,
                ),
                None if chain.by_person else MAX_LINEAGE_RUNS,
            )
        except runs_module.LineageLimitReached:
            self._warn_capped(task, chain.lineage)
            await self._comment_capped(task, chain.lineage)
        except Exception as error:  # one workflow must not stop the rest
            LOGGER.exception(
                'Ticket %s did not start workflow %s',
                task['id'],
                workflow_id,
            )
            # A workflow that is no longer active has no run to start.
            return isinstance(error, runs_module.NotActive)
        return True

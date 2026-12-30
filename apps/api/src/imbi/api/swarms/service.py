"""Run a swarm: the planner ticket, the project run tickets, and the
state of the run (ADR 0029, Runs).

A run makes its tickets only while it has places (:func:`dispatch`), so
the concurrency of the run and of the organization hold, a pause stops
new claims, and ``exit_on_error`` can cancel what is not claimed. Each
ticket that closes ends its project run (:func:`ticket_closed`, a change
hook of the ticket store). :func:`reconcile` repeats what a lost hook
did not do; the store lifespan calls it for each open run, and for each
run that has an active project run with a closed ticket.
"""

import dataclasses
import decimal
import logging
import typing
import uuid

import orjson

from imbi.api import settings, tickets
from imbi.api.swarms import store as swarm_store
from imbi.api.tickets import announce
from imbi.api.tickets import store as ticket_store
from imbi.common import graph, iggy, models, slack_markdown, valkey

LOGGER = logging.getLogger(__name__)

type Row = dict[str, typing.Any]

#: The task kinds that the origin record of a ticket names: the planner
#: and a project run. The runner selects its engine by them (P3).
PLANNER_KIND = 'swarm_planner'
PROJECT_RUN_KIND = 'swarm'

#: The reasons of a ticket outcome that pause the run, not fail the
#: project runs that remain (ADR 0029).
PAUSE_REASONS = frozenset({'spend_cap', 'model_not_configured'})


#: The structured output that a project run ticket returns.
PROJECT_RUN_OUTPUT: Row = {
    'type': 'object',
    'properties': {
        'result': {'enum': ['succeeded', 'skipped', 'failed', 'conflict']},
        'pull_request_url': {'type': ['string', 'null']},
        'pull_request_number': {'type': ['integer', 'null']},
        'pushed_commit': {'type': ['string', 'null']},
        'no_change': {'type': 'boolean'},
        'detail': {'type': ['string', 'null']},
        # A dry run returns its change here: the harness has no upload
        # path. The runner cuts the patch to 192 KiB.
        'patch': {'type': ['string', 'null']},
        'diff_stat': {'type': ['string', 'null']},
    },
    'required': ['result'],
    'additionalProperties': False,
}

ACTOR = tickets.Actor('system', 'imbi', 'api')

_ORG_QUERY: typing.LiteralString = """
MATCH (o:Organization {{id: {id}}})
RETURN o.slug AS slug, o.swarm AS swarm
"""


async def organization(
    db: graph.Graph, org_id: str
) -> tuple[str, models.SwarmSettings]:
    """Return the slug and the swarm settings of an organization."""
    records = await db.execute(_ORG_QUERY, {'id': org_id}, ['slug', 'swarm'])
    if not records:
        raise LookupError(org_id)
    settings = models.SwarmSettings.model_validate(
        graph.parse_agtype(records[0]['swarm']) or {}
    )
    return str(graph.parse_agtype(records[0]['slug'])), settings


def _output(ticket: Row) -> Row | None:
    """The structured output of a ticket, when it is an object."""
    output: typing.Any = ticket.get('structured_output')
    return typing.cast(Row, output) if isinstance(output, dict) else None


def project_run_state(ticket: Row) -> str:
    """Return the end state of a project run from its closed ticket."""
    outcome, reason = ticket['outcome'], ticket['outcome_reason']
    output = _output(ticket)
    result = output.get('result') if output else None
    if reason == ticket_store.EXTERNAL_WRITE_REPORTED:
        return 'interrupted'
    if outcome in (
        'cancelled_by_human',
        'superseded',
        'interrupted_by_operator',
    ):
        return 'cancelled'
    if result is not None:
        return str(result)
    if outcome in ticket_store.DONE_OUTCOMES:
        return 'succeeded'
    if outcome == 'no_reason_to_run':
        return 'skipped'
    return 'failed'


def ticket_description(swarm: Row, run: Row) -> str:
    """Return the Markdown description of a ticket of ``run``, with links
    to the swarm, its version, and the run. Without ``IMBI_UI_URL``, it
    has no links."""
    name, version, run_id = swarm['name'], run['version'], run['id']
    base = settings.get_server_config().ui_url
    if not base:
        return f'Swarm {name!r} version {version}, run {run_id}.'
    url = f'{base}/agents/swarms/{swarm["slug"]}'
    return (
        f'Swarm [{slack_markdown.escape(name)}]({url})'
        f' [version {version}]({url}?tab=versions&version={version}),'
        f' run [{run_id}]({url}/runs/{run_id}).'
    )


async def make_ticket(
    db: graph.Graph,
    tasks: tickets.TicketStore,
    org_slug: str,
    swarm: Row,
    run: Row,
    *,
    kind: str,
    title: str,
    key: str,
    accountable: str,
    projects: list[tuple[str, str]] | None = None,
    extra: Row | None = None,
    initiative: str | None = None,
) -> Row:
    """Make a ticket of a run: the planner or one project run.
    ``initiative`` is the key of the initiative of a planner.

    The ticket has no prompt version, so the claim selects the model of
    the owner team of the swarm, then of the organization. The agent
    API token of its claim acts for ``accountable``.

    Raises:
        fastapi.HTTPException: 409 or 422, see
            :func:`tickets_api.agent_assignee`.

    """
    # Imported here: the endpoint modules import this package.
    from imbi.api.endpoints import tickets as tickets_api

    assignee = await tickets_api.agent_assignee(
        db, org_slug, swarm['agent_id'], by_id=True
    )
    origin: Row = run.get('origin') or {}
    record: Row = {
        'kind': ticket_store.SWARM_RUN_ORIGIN,
        'task_kind': kind,
        'swarm_id': str(swarm['id']),
        'swarm_slug': swarm['slug'],
        'swarm_run_id': str(run['id']),
        'version': run['version'],
        'accountable': accountable,
        'plugins': run['plugins'],
        # A run that a workflow step started: a ticket trigger reads
        # the depth and the lineage of the chain from here.
        **{k: origin[k] for k in ('depth', 'lineage') if k in origin},
        **(extra or {}),
    }
    description = ticket_description(swarm, run)
    task = tickets.NewTask(
        organization_id=run['organization_id'],
        agent_id=assignee.agent_id,
        agent_version=assignee.agent_version,
        prompt_version=None,
        service_account_id=assignee.service_account_id,
        title=title,
        description=description,
        origin_kind=ticket_store.SWARM_RUN_ORIGIN,
        origin_id=str(run['id']),
        origin=record,
        idempotency_key=key,
        owner=run['started_by'],
        budget=assignee.budget,
        projects=projects or (),
        output_schema=PROJECT_RUN_OUTPUT if kind == PROJECT_RUN_KIND else None,
        team_id=swarm['owner_team_id'],
        # A project run gets the initiative of its planner.
        initiative=initiative,
        parent=run['planner_ticket_short_id']
        if kind == PROJECT_RUN_KIND
        else None,
    )
    fields: Row = {
        'title': title,
        'description': description,
        'origin': record,
        'budget': None if assignee.budget is None else str(assignee.budget),
        'agent_version': assignee.agent_version,
        'prompt_version': None,
    }
    try:
        row, _ = await tasks.create(task, ACTOR, fields)
    except tickets.ParentNotFound:
        # A person deleted the closed planner after the caller read the
        # run. The link is for display only: make the ticket without it.
        task = dataclasses.replace(task, parent=None)
        row, _ = await tasks.create(task, ACTOR, fields)
    return row


async def dispatch(
    db: graph.Graph,
    store: swarm_store.SwarmStore,
    tasks: tickets.TicketStore,
    run: Row,
) -> None:
    """Make the tickets of the project runs that get a place now.

    A project run whose ticket cannot be made (the agent is disabled or
    gone) ends as ``failed``.
    """
    org_slug, settings = await organization(db, run['organization_id'])
    await store.dispatch(run, settings.max_concurrent_project_runs)
    unticketed = await store.unticketed(run['id'])
    swarm = await store.swarm(run['organization_id'], run['swarm_id'])
    if swarm is None:
        return
    for project_run in unticketed:
        # A resume can replace the planner after the caller read the
        # run: link the ticket to the planner that is current now.
        current = await store.run(run['organization_id'], run['id'])
        try:
            ticket = await make_ticket(
                db,
                tasks,
                org_slug,
                swarm,
                current or run,
                kind=PROJECT_RUN_KIND,
                title=f'{swarm["name"]}: {project_run["project_slug"]}',
                key=str(project_run['id']),
                accountable=run['accountable'],
                projects=[
                    (project_run['project_id'], project_run['project_slug'])
                ],
                extra={
                    'project_run_id': str(project_run['id']),
                    'attempt': project_run['attempt'],
                    'mode': project_run['mode'],
                },
            )
        except Exception as err:  # noqa: BLE001 - the project run ends
            LOGGER.warning(
                'Swarm run %s: no ticket for project run %s: %s',
                run['id'],
                project_run['id'],
                err,
            )
            ended = await store.end_project_run(
                project_run['id'], 'failed', {'detail': str(err)}
            )
            if ended is not None:
                await publish(run, [ended])
            continue
        state = await store.set_ticket(project_run, ticket['id'])
        # A pause or a cancel that came after the reservation did not
        # see this ticket: apply it here.
        if state is None or state == 'cancelled':
            await _control(
                tasks, run, ticket['short_id'], 'cancel', 'swarm_cancelled'
            )
        elif state == 'paused':
            await _control(tasks, run, ticket['short_id'], 'pause')
            # A resume that came before this pause did not see the
            # ticket paused: read the run again after the pause.
            now = await store.run(run['organization_id'], run['id'])
            if now is not None and now['state'] in swarm_store.DISPATCHING:
                await _control(tasks, run, ticket['short_id'], 'run')


async def ticket_closed(
    db: graph.Graph,
    store: swarm_store.SwarmStore,
    tasks: tickets.TicketStore,
    ticket: Row,
) -> None:
    """End the project run of a closed ticket, or the selection of a
    closed planner ticket, then reconcile the run."""
    found = await store.by_ticket(ticket['organization_id'], ticket['id'])
    if found is None:
        return
    run, project_run = found
    if project_run is None:
        if (
            run['selection_done_at'] is None
            and ticket['outcome_reason'] in PAUSE_REASONS
        ):
            # A person fixes the cause; resume makes a new planner.
            await pause(db, store, tasks, run, ticket['outcome_reason'])
            return
        if run['selection_done_at'] is None:
            # The planner ended before its last row.
            # The state changes first: a selection write that commits
            # after it sees the end, and the cancel sees the rows of
            # one that commits before it.
            failed = await store.set_run_state(
                run['id'],
                'failed',
                f'planner_{ticket["outcome"]}',
                ('selecting', 'paused'),
            )
            await store.cancel_pending(run['id'])
            if failed is not None:
                await publish(failed)
                return
        await reconcile(db, store, tasks, run['id'], run['organization_id'])
        return
    state = project_run_state(ticket)
    ended = await store.end_project_run(
        project_run['id'], state, _output(ticket)
    )
    if ended is None:
        return
    await publish(run, [ended])
    if ticket['outcome_reason'] in PAUSE_REASONS:
        await pause(db, store, tasks, run, ticket['outcome_reason'])
    elif state == 'failed' and run['options'].get('exit_on_error'):
        await _cancel_unclaimed(store, tasks, run)
    await reconcile(db, store, tasks, run['id'], run['organization_id'])


async def reconcile(
    db: graph.Graph,
    store: swarm_store.SwarmStore,
    tasks: tickets.TicketStore,
    run_id: uuid.UUID,
    organization_id: str,
) -> None:
    """Bring a run up to date: end the project runs whose tickets
    closed, pause it at its cost limit, start project runs in the free
    places, and end it when all project runs ended. A run that ended
    gets only the first step: a lost hook can leave its project runs
    open."""
    run = await store.run(organization_id, run_id)
    if run is None:
        return
    for project_run in await store.project_runs(organization_id, run_id):
        if (
            project_run['state'] == 'active'
            and project_run['ticket_status'] == 'closed'
        ):
            ticket = await tasks.get(organization_id, project_run['short_id'])
            if ticket is not None:
                await ticket_closed(db, store, tasks, ticket)
                return  # ticket_closed reconciles again
    if run['state'] in swarm_store.RUN_END_STATES:
        return
    limit = run['cost_limit']
    if (
        limit is not None
        and run['state'] in swarm_store.DISPATCHING
        and (await store.totals([run_id]))[run_id]['cost']
        >= decimal.Decimal(limit)
    ):
        await pause(db, store, tasks, run, 'cost_limit')
        return
    await dispatch(db, store, tasks, run)
    finished = await store.finish_if_done(run_id)
    if finished is not None:
        await publish(finished)
        await notify(db, store, finished)


async def pause(
    db: graph.Graph,
    store: swarm_store.SwarmStore,
    tasks: tickets.TicketStore,
    run: Row,
    reason: str,
) -> None:
    """Stop new claims: pause the run and its queued tickets."""
    paused = await store.set_run_state(
        run['id'], 'paused', reason, swarm_store.DISPATCHING
    )
    if paused is None:
        return
    await publish(paused)
    await _control_project_runs(store, tasks, paused, ('queued',), 'pause')
    await notify(db, store, paused)


#: The Slack channel of a team: its ``slack_channel``, else its slug, as
#: for the escalation of a ticket request. ``channel`` is null when the
#: team is gone.
_TEAM_CHANNEL_QUERY: typing.LiteralString = """
MATCH (o:Organization {{id: {org}}})
OPTIONAL MATCH (t:Team {{id: {id}}})-[:BELONGS_TO]->(o)
RETURN o.slug AS org_slug,
       CASE WHEN coalesce(t.slack_channel, '') = '' THEN t.slug
            ELSE t.slack_channel END AS channel
"""


async def notify(
    db: graph.Graph, store: swarm_store.SwarmStore, run: Row
) -> None:
    """Tell the owner team of the swarm, in its Slack channel, that
    ``run`` finished or paused (ADR 0029). The slackbot posts the entry.
    Only the change of state calls this, so each change sends one
    notice. The ``slack_channel`` of the swarm replaces the channel of
    the team; a swarm with ``slack_notify`` off sends no notice. Never
    raises: the run is in the UI."""
    org_id = run['organization_id']
    try:
        swarm = await store.swarm(org_id, run['swarm_id'])
        if swarm is None or not swarm['slack_notify']:
            return
        records = await db.execute(
            _TEAM_CHANNEL_QUERY,
            {'id': swarm['owner_team_id'], 'org': org_id},
            ['org_slug', 'channel'],
        )
        if not records:
            return
        channel = swarm['slack_channel'] or graph.parse_agtype(
            records[0]['channel']
        )
        if not channel:
            return
        totals = (await store.totals([run['id']]))[run['id']]
        client = valkey.get_client()
    except Exception:  # noqa: BLE001 - a notice only
        LOGGER.warning(
            'Swarm run %s: no notice to the owner team',
            run['id'],
            exc_info=True,
        )
        return
    await announce.publish(
        client,
        {
            'swarm_run': True,
            'org_slug': graph.parse_agtype(records[0]['org_slug']),
            'slack_channel': channel,
            'swarm_slug': swarm['slug'],
            'swarm_name': swarm['name'],
            'run_id': str(run['id']),
            'state': run['state'],
            'reason': run['reason'],
            'counts': totals['counts'],
            'cost': str(totals['cost']),
        },
    )


async def resume(
    db: graph.Graph,
    store: swarm_store.SwarmStore,
    tasks: tickets.TicketStore,
    run: Row,
) -> Row | None:
    """Let a paused run start project runs again. A run whose planner
    closed before the selection ended (it paused the run) gets a new
    planner."""
    resumed = await store.resume_run(run['id'])
    if resumed is None:
        return None
    if resumed['selection_done_at'] is None:
        stopped = await _replan(db, store, tasks, resumed)
        if stopped is not None:
            return stopped
    for ticket in await store.open_tickets(resumed):
        if ticket['status'] == 'paused':
            await _control(tasks, resumed, ticket['short_id'], 'run')
    await publish(resumed)
    await reconcile(db, store, tasks, run['id'], run['organization_id'])
    return resumed


async def cancel(
    store: swarm_store.SwarmStore, tasks: tickets.TicketStore, run: Row
) -> Row | None:
    """Cancel the run: its pending project runs and its open tickets.

    The state changes first, so dispatch starts nothing more. A call on
    a run that is already ``cancelled`` repeats the rest, so a cancel
    that stopped on an error can be sent again. A ``failed`` run stays
    ``failed``: the call cancels the tickets that still run. Return
    ``None`` for a run in another state, and for a ``failed`` run with
    no open ticket.
    """
    cancelled = await store.set_run_state(
        run['id'],
        'cancelled',
        None,
        ('selecting', 'running', 'paused'),
    )
    if cancelled is None:
        cancelled = await store.run(run['organization_id'], run['id'])
        if cancelled is None or cancelled['state'] not in (
            'cancelled',
            'failed',
        ):
            return None
    ended = await store.cancel_pending(run['id'])
    # Read the tickets after the cleanup. A dispatch that links a ticket
    # before the cleanup is in this read. A dispatch that links after it
    # finds its project run ended and cancels its ticket.
    open_tickets = await store.open_tickets(cancelled)
    if cancelled['state'] == 'failed' and not open_tickets and not ended:
        return None
    for ticket in open_tickets:
        await _control(
            tasks, cancelled, ticket['short_id'], 'cancel', 'swarm_cancelled'
        )
    await publish(cancelled, ended)
    return cancelled


async def _replan(
    db: graph.Graph,
    store: swarm_store.SwarmStore,
    tasks: tickets.TicketStore,
    run: Row,
) -> Row | None:
    """Make a new planner ticket when the planner of ``run`` closed. The
    key names the closed planner, so a repeat makes no second one.
    Return the cancelled run when the initiative of the closed planner
    was cancelled, else ``None``."""
    old = run['planner_ticket_id']
    if any(t['id'] == old for t in await store.open_tickets(run)):
        return None
    swarm = await store.swarm(run['organization_id'], run['swarm_id'])
    if swarm is None:
        return None
    org_slug, _ = await organization(db, run['organization_id'])
    # The run row of a resume has no short id of its planner.
    read = await store.run(run['organization_id'], run['id'])
    short_id = (read or {}).get('planner_ticket_short_id')
    closed = (
        await tasks.get(run['organization_id'], short_id) if short_id else None
    )
    # The new planner stays in the initiative of the closed one. A new
    # planner cannot join a cancelled initiative, and the sweep finds a
    # run only through its planner, so cancel the run here. When the
    # initiative is done, the new planner has no initiative.
    initiative: Row = (closed or {}).get('initiative') or {}
    if initiative.get('status') == 'cancelled':
        return await cancel(store, tasks, run)
    try:
        planner = await make_ticket(
            db,
            tasks,
            org_slug,
            swarm,
            run,
            kind=PLANNER_KIND,
            title=f'{swarm["name"]}: select projects',
            key=f'planner:{old}',
            accountable=run['started_by'],
            initiative=initiative.get('key')
            if initiative.get('status') == 'active'
            else None,
        )
    except tickets.InitiativeClosed:
        # The initiative ended after the read. Read it again: the rules
        # above then apply to its new status.
        return await _replan(db, store, tasks, run)
    await store.set_planner(run['id'], planner['id'])
    return None


async def _cancel_unclaimed(
    store: swarm_store.SwarmStore, tasks: tickets.TicketStore, run: Row
) -> None:
    """``exit_on_error``: cancel the project runs that are not claimed.
    A claimed project run finishes."""
    ended = await store.cancel_pending(run['id'])
    await _control_project_runs(
        store,
        tasks,
        run,
        ('queued', 'paused'),
        'cancel',
        'swarm_exit_on_error',
    )
    if ended:
        await publish(run, ended)


async def _control_project_runs(
    store: swarm_store.SwarmStore,
    tasks: tickets.TicketStore,
    run: Row,
    statuses: tuple[str, ...],
    control: typing.Literal['pause', 'cancel'],
    reason: tickets.CancelReason | None = None,
) -> None:
    """Set ``control`` on the project run tickets of ``run`` (not the
    planner) that are in ``statuses``."""
    for ticket in await store.open_tickets(run):
        if (
            ticket['status'] in statuses
            and ticket['id'] != run['planner_ticket_id']
        ):
            await _control(tasks, run, ticket['short_id'], control, reason)


async def _control(
    tasks: tickets.TicketStore,
    run: Row,
    short_id: str,
    control: typing.Literal['run', 'pause', 'cancel'],
    reason: tickets.CancelReason | None = None,
) -> None:
    try:
        await tasks.set_control(
            run['organization_id'], short_id, control, ACTOR, reason
        )
    except (tickets.TaskClosed, tickets.CancelPending, tickets.TaskNotFound):
        pass


async def publish(run: Row, project_runs: list[Row] | None = None) -> None:
    """Publish the history rows of a run and of project runs to
    ClickHouse. Never raises."""
    # ponytail: no sweep publishes a lost row again; add one as
    # workflows.sweeper does if the history must be complete.
    try:
        await iggy.publish_rows(STREAM_RUNS, TOPIC, [_run_row(run)])
        if project_runs:
            await iggy.publish_rows(
                STREAM_PROJECT_RUNS,
                TOPIC,
                [_project_run_row(run, p) for p in project_runs],
            )
    except Exception:  # noqa: BLE001 - history only
        LOGGER.warning(
            'Swarm run %s: history publish failed', run['id'], exc_info=True
        )


STREAM_RUNS = 'swarm_runs'
STREAM_PROJECT_RUNS = 'swarm_project_runs'
TOPIC = 'swarms'


def _version(row: Row) -> int:
    return int(row['updated_at'].timestamp() * 1_000_000)


def _run_row(run: Row) -> Row:
    return {
        'organization_id': run['organization_id'],
        'swarm_id': str(run['swarm_id']),
        'run_id': str(run['id']),
        'version': run['version'],
        'state': run['state'],
        'reason': run['reason'] or '',
        'started_by': run['started_by'],
        'dry_run': bool(run['options'].get('dry_run')),
        'target': orjson.dumps(run['target']).decode(),
        'run_created_at': run['created_at'],
        'ended_at': run['ended_at'],
        '_row_version': _version(run),
    }


def _project_run_row(run: Row, project_run: Row) -> Row:
    return {
        'organization_id': project_run['organization_id'],
        'swarm_id': str(project_run['swarm_id']),
        'run_id': str(project_run['run_id']),
        'project_run_id': str(project_run['id']),
        'project_id': project_run['project_id'],
        'attempt': project_run['attempt'],
        'state': project_run['state'],
        'ticket_id': str(project_run['ticket_id'] or ''),
        'result': orjson.dumps(project_run['result']).decode()
        if project_run['result'] is not None
        else '',
        'run_created_at': run['created_at'],
        'ended_at': project_run['ended_at'],
        '_row_version': _version(project_run),
    }

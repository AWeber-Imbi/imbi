"""Imbi promotes the work of the tickets of a process (ADR 0039).

A stage that waits for a deploy can promote. When the work of a ticket
runs in the environment of the ``deployed`` stage before it, Imbi
promotes that commit to the environment of the stage. :func:`plan` runs
in each round of :func:`initiative_facts.reconcile`, with the facts that it
read. It checks each candidate, records on the ticket why one waits, and
queues the others in ``tickets.promotions``.

imbi-workflows claims a queued promotion (:func:`claim`) and ships it
with the code of the release step, as the ``imbi-workflows`` service
account. imbi-api then applies the controls of ADR 0017, CI, release
blockers, the release periods, the gates, and the approvals of
environments, and a refusal comes back as ``refused`` (:func:`finish`).

There is one row for each commit of a project and environment, so Imbi
never ships one twice. A refused promotion is tried again after
:data:`RETRY_REFUSED`, because a release period or an approval can end. A
failed one is not: the holder of the ticket hears of the failed
deployment from the facts. :func:`claim` checks a promotion again until
the release step sends the deployment, because the project or the target
can change after Imbi queued it. A promotion that fails the check is
``held``, and :func:`plan` queues it again when the check passes.
"""

import dataclasses
import datetime
import logging
import typing
import uuid
from collections import abc

from psycopg import rows
from psycopg.types import json as pg_json

from imbi.api import initiative_facts, tickets
from imbi.api.tickets import stages
from imbi.common import deployments as deployment_nodes
from imbi.common import graph, models, versioning

LOGGER = logging.getLogger(__name__)

ACTOR = tickets.Actor('system', 'imbi-initiative-promote', 'api')

#: A claim with no result after this opens again.
CLAIM_TIMEOUT = datetime.timedelta(minutes=10)

#: How long a refused promotion waits before Imbi checks it again.
RETRY_REFUSED = datetime.timedelta(minutes=15)

type Row = dict[str, typing.Any]
type State = deployment_nodes.EnvironmentReleaseState

_ORGANIZATION: typing.LiteralString = """
MATCH (o:Organization {{id: {org_id}}})
RETURN o.promotion AS promotion
"""

_PROJECT: typing.LiteralString = """
MATCH (p:Project {{id: {project_id}}})
OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)
RETURN properties(p) AS props, collect(pt.slug) AS types
"""

_COLUMNS: typing.LiteralString = (
    'id, organization_id, project_id, from_environment, to_environment,'
    ' sha, status, attempt, state, output, reason, due_at,'
    ' updated_at'
)


@dataclasses.dataclass(frozen=True)
class Candidate:
    """A commit that the stage of a ticket asks Imbi to promote."""

    organization_id: str
    short_id: str
    project_id: str
    source: str
    target: str
    sha: str
    source_state: State
    target_state: State | None

    def note(self, status: str, reason: str | None = None) -> Row:
        """The payload of the ``stage.promotion`` event of the ticket."""
        return {
            'status': status,
            'project_id': self.project_id,
            'from_environment': self.source,
            'environment': self.target,
            'sha': self.sha,
            'reason': reason,
        }


def candidates(
    work: initiative_facts.Work, task: Row, source: str, target: str
) -> list[Candidate]:
    """The commits to promote for the work of a ticket: for each project
    of a merged pull request, what ``source`` serves, when it has the
    merge and ``target`` does not have it yet."""
    found: dict[tuple[str, str], Candidate] = {}
    for url in task['pr_urls']:
        pr = work.pull_requests.get(tickets.url_key(url))
        if pr is None or pr.state != 'merged':
            continue
        if pr.commit_at == initiative_facts.NEVER:
            continue  # Nothing to compare a deployment with yet.
        for project in sorted(pr.projects):
            places = work.environments.get(project, set())
            if source not in places or target not in places:
                continue
            serving = work.serving.get(
                (project, target), initiative_facts.NEVER
            )
            if serving >= pr.commit_at:
                continue  # Shipped: the facts move the ticket.
            there = work.states.get((project, source))
            if (
                there is None
                or there.current is None
                or work.serving.get((project, source), initiative_facts.NEVER)
                < pr.commit_at
            ):
                continue  # Not in the source yet.
            sha = initiative_facts.sha_of(there.current)
            if not sha:
                continue
            found.setdefault(
                (project, sha),
                Candidate(
                    task['organization_id'],
                    task['short_id'],
                    project,
                    source,
                    target,
                    sha,
                    there,
                    work.states.get((project, target)),
                ),
            )
    return list(found.values())


def _false(value: object) -> bool:
    return value is False or (
        isinstance(value, str) and value.strip().lower() == 'false'
    )


def _label(deployment: deployment_nodes.ProjectDeployment | None) -> str:
    if deployment is None:
        return 'nothing'
    release = deployment.release or {}
    tag = release.get('tag')
    sha = versioning.short_committish(initiative_facts.sha_of(deployment))
    return str(tag or sha or 'a release')


async def check(
    db: graph.Graph,
    policy: models.PromotionPolicy,
    candidate: Candidate,
) -> str | None:
    """Why Imbi must not promote the candidate now, or ``None``. These are
    the checks of the Deploybee gate that the promote route does not make.
    The route refuses the rest when Imbi ships: ``can_promote``,
    ``allow_autonomous``, release blockers, a promotion in flight, and red
    CI."""
    c = candidate
    found = await db.execute(
        _PROJECT, {'project_id': c.project_id}, ['props', 'types']
    )
    if not found:
        return 'the project is not found'
    props: Row = graph.parse_agtype(found[0]['props']) or {}
    names: list[object] = graph.parse_agtype(found[0]['types']) or []
    types = {str(t) for t in names}
    if props.get('archived'):
        return 'the project is archived'
    if policy.project_types and not types & set(policy.project_types):
        return 'Imbi does not promote projects of its type'
    if policy.opt_out_fact and _false(props.get(policy.opt_out_fact)):
        return f'the project opted out: {policy.opt_out_fact} is false'
    current = c.source_state.current
    latest = c.source_state.latest
    if current is None or latest.id != current.id:
        return f'the newest deployment to {c.source} is {latest.event.status}'
    if c.target_state is not None:
        there = c.target_state.latest
        who = there.event.performed_by
        if (
            deployment_nodes.started_at(there)
            > deployment_nodes.started_at(current)
            and who not in policy.principals
            and not await _shipped(db, c.organization_id, c.target, there)
        ):
            return (
                f'{who or "someone"} deployed {_label(there)} to {c.target} '
                f'after {_label(current)} reached {c.source}. It can be a '
                'rollback, so a person must promote'
            )
    return None


async def _shipped(
    db: graph.Graph,
    organization_id: str,
    environment: str,
    deployment: deployment_nodes.ProjectDeployment,
) -> bool:
    """Whether Imbi shipped the deployment with a promotion. Workflow
    steps deploy as ``imbi-workflows`` too, so the principal does not
    tell. The run of the deployment tells: a redeployment of the same
    commit, such as a rollback, has a different run."""
    run_id = deployment.event.external_run_id
    if not run_id:
        return False
    async with db.pool.connection() as conn:
        cursor = await conn.execute(
            'SELECT 1 FROM tickets.promotions WHERE organization_id = %s'
            ' AND project_id = %s AND to_environment = %s'
            " AND status = 'succeeded' AND deployment_run_id = %s",
            (organization_id, deployment.project_id, environment, run_id),
        )
        return await cursor.fetchone() is not None


async def plan(
    db: graph.Graph,
    tasks: tickets.TicketStore,
    org_id: str,
    work: initiative_facts.Work,
    found: abc.Iterable[Row],
) -> None:
    """Check each promotion that a ticket of the organization waits for,
    and queue it, or record on the ticket why it waits. ``found``: the
    tickets of :meth:`tickets.TicketStore.waits_for_facts`, and ``work``
    what Imbi knows of their pull requests."""
    waiting: list[tuple[Row, tuple[str, str]]] = []
    for task in found:
        table = task['stages']
        pair = stages.promotion(table, stages.place(table, task))
        if pair and task['pr_urls'] and not task['record_only']:
            waiting.append((task, pair))
    if not waiting:
        return
    policy = await _policy(db, org_id)
    for task, (source, target) in waiting:
        for candidate in candidates(work, task, source, target):
            try:
                await _consider(db, tasks, policy, candidate)
            except tickets.TaskNotFound, tickets.TaskClosed:
                continue
            except Exception:  # the next round tries again
                LOGGER.exception('No promotion for %s', candidate.short_id)


async def _policy(db: graph.Graph, org_id: str) -> models.PromotionPolicy:
    found = await db.execute(_ORGANIZATION, {'org_id': org_id}, ['promotion'])
    value = graph.parse_agtype(found[0]['promotion']) if found else None
    return models.PromotionPolicy.model_validate(value or {})


async def _consider(
    db: graph.Graph,
    tasks: tickets.TicketStore,
    policy: models.PromotionPolicy,
    candidate: Candidate,
) -> None:
    c = candidate
    row = await _row(db, c)
    if (
        row is None
        or row['status'] == 'held'
        or (
            row['status'] == 'refused'
            and row['updated_at'] <= _now() - RETRY_REFUSED
        )
    ):
        reason = await check(db, policy, c)
        if reason is None:
            await queue(db, c)
            note = c.note('queued')
        else:
            note = c.note('held', reason)
    elif row['status'] in ('queued', 'running', 'succeeded'):
        note = c.note('queued')
    else:
        note = c.note(row['status'], row['reason'])
    await tasks.note_promotion(c.organization_id, c.short_id, note, ACTOR)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


async def _row(db: graph.Graph, candidate: Candidate) -> Row | None:
    c = candidate
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            'SELECT ' + _COLUMNS + ' FROM tickets.promotions'  # noqa: S608
            ' WHERE organization_id = %s AND project_id = %s AND sha = %s'
            ' AND to_environment = %s',
            (c.organization_id, c.project_id, c.sha, c.target),
        )
        return await cursor.fetchone()


async def queue(db: graph.Graph, candidate: Candidate) -> None:
    """Queue the promotion, or queue a refused or held one again."""
    c = candidate
    async with db.pool.connection() as conn:
        await conn.execute(
            'INSERT INTO tickets.promotions AS p (organization_id,'
            ' project_id, from_environment, to_environment, sha)'
            ' VALUES (%s, %s, %s, %s, %s)'
            ' ON CONFLICT (organization_id, project_id, sha, to_environment)'
            " DO UPDATE SET status = 'queued', attempt = p.attempt + 1,"
            " state = '{}'::jsonb, output = NULL, reason = NULL,"
            ' from_environment = excluded.from_environment,'
            ' due_at = clock_timestamp(), claim = NULL, claimed_at = NULL,'
            ' updated_at = clock_timestamp()'
            " WHERE p.status IN ('refused', 'held')",
            (c.organization_id, c.project_id, c.source, c.target, c.sha),
        )


async def claim(db: graph.Graph) -> Row | None:
    """Claim the promotion that is due first, of any organization. A
    claim with no result after :data:`CLAIM_TIMEOUT` opens again.

    Until the release step sent the deployment, the checks of
    :func:`check` run again. A promotion that fails them is ``held``, and
    the next one is claimed. After the send (``run_id`` or
    ``artifact_run_id`` in ``state``), they do not run: the target can
    show our own deployment before ``deployment_run_id`` is recorded."""
    while (row := await _claim(db)) is not None:
        if {'run_id', 'artifact_run_id'} & row['state'].keys():
            return row
        reason = await recheck(db, row)
        if reason is None:
            return row
        await _hold(db, row, reason)
    return None


async def recheck(db: graph.Graph, row: Row) -> str | None:
    """Why Imbi must not ship the claimed promotion now, or ``None``."""
    found = await deployment_nodes.current_and_latest_from_state(
        db, [row['project_id']]
    )
    states = {str(s.environment.get('slug')): s for s in found}
    source = states.get(row['from_environment'])
    if source is None:
        return f'nothing is deployed to {row["from_environment"]}'
    return await check(
        db,
        await _policy(db, row['organization_id']),
        Candidate(
            row['organization_id'],
            '',
            row['project_id'],
            row['from_environment'],
            row['to_environment'],
            row['sha'],
            source,
            states.get(row['to_environment']),
        ),
    )


async def _hold(db: graph.Graph, row: Row, reason: str) -> None:
    async with db.pool.connection() as conn:
        await conn.execute(
            "UPDATE tickets.promotions SET status = 'held', reason = %s,"
            ' claim = NULL, claimed_at = NULL, updated_at = clock_timestamp()'
            " WHERE id = %s AND claim = %s AND status = 'running'",
            (reason, row['id'], row['claim']),
        )


async def _claim(db: graph.Graph) -> Row | None:
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(
            "UPDATE tickets.promotions SET status = 'running',"  # noqa: S608
            ' claim = gen_random_uuid(), claimed_at = clock_timestamp(),'
            ' updated_at = clock_timestamp()'
            ' WHERE id = (SELECT id FROM tickets.promotions'
            " WHERE status IN ('queued', 'running')"
            ' AND due_at <= clock_timestamp()'
            ' AND (claimed_at IS NULL OR claimed_at <= clock_timestamp() - %s)'
            ' ORDER BY due_at LIMIT 1 FOR UPDATE SKIP LOCKED)'
            ' RETURNING claim, ' + _COLUMNS,
            (CLAIM_TIMEOUT,),
        )
        return await cursor.fetchone()


@dataclasses.dataclass(frozen=True)
class Wait:
    """The release step is not done: call it again at ``resume_at`` with
    ``state``."""

    state: Row
    resume_at: datetime.datetime


@dataclasses.dataclass(frozen=True)
class Done:
    """The release step is done."""

    status: typing.Literal['succeeded', 'failed', 'refused']
    output: Row | None = None
    reason: str | None = None


async def finish(
    db: graph.Graph,
    promotion_id: uuid.UUID,
    claim_id: uuid.UUID,
    result: Wait | Done,
) -> bool:
    """Record the result of a claim. Return ``False`` when the claim is
    not open now: it timed out, and another one has the promotion."""
    if isinstance(result, Wait):
        sql: typing.LiteralString = (
            'UPDATE tickets.promotions SET state = %s, due_at = %s,'
            ' claim = NULL, claimed_at = NULL, updated_at = clock_timestamp()'
            " WHERE id = %s AND claim = %s AND status = 'running'"
        )
        params: abc.Sequence[object] = (
            pg_json.Jsonb(result.state),
            result.resume_at,
            promotion_id,
            claim_id,
        )
    else:
        sql = (
            'UPDATE tickets.promotions SET status = %s, output = %s,'
            ' reason = %s, deployment_run_id = %s, claim = NULL,'
            ' claimed_at = NULL, updated_at = clock_timestamp()'
            " WHERE id = %s AND claim = %s AND status = 'running'"
        )
        output = result.output or {}
        params = (
            result.status,
            None if result.output is None else pg_json.Jsonb(result.output),
            result.reason,
            output.get('deployment_run_id') or None,
            promotion_id,
            claim_id,
        )
    async with db.pool.connection() as conn:
        cursor = await conn.execute(sql, params)
        return cursor.rowcount == 1

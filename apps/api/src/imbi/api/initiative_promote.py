"""Imbi promotes the work of the tickets of a process (ADR 0039).

A stage that waits for a deploy can promote. When the work of a ticket
runs in the environment of the ``deployed`` stage before it, Imbi
promotes that commit to the environment of the stage. :func:`plan` runs
in each round of the workflow sweep, after
:func:`initiative_facts.reconcile`. It checks each candidate, records on
the ticket why one waits, and queues the others in
``tickets.promotions``.

imbi-workflows claims a queued promotion (:func:`claim`) and ships it
with the code of the release step, as the ``imbi-workflows`` service
account. The controls of ADR 0017, the release periods, the gates, and
the approvals of environments therefore still apply, and a refusal comes
back as ``refused`` (:func:`finish`).

There is one row for each commit of a project and environment, so Imbi
never ships one twice. A refused promotion is tried again after
:data:`RETRY_REFUSED`, because a release period or an approval can end. A
failed one is not: the holder of the ticket hears of the failed
deployment from the facts.
"""

import dataclasses
import datetime
import itertools
import logging
import typing
import uuid
from collections import abc

from psycopg import rows
from psycopg.types import json as pg_json

from imbi.api import clickhouse_orgs, initiative_facts, tickets
from imbi.api.tickets import stages
from imbi.common import deployments as deployment_nodes
from imbi.common import graph, models
from imbi.common.auth import permissions as common_permissions

LOGGER = logging.getLogger(__name__)

ACTOR = tickets.Actor('system', 'imbi-initiative-promote', 'api')

#: A claim with no result after this opens again.
CLAIM_TIMEOUT = datetime.timedelta(minutes=10)

#: How long a refused promotion waits before Imbi checks it again.
RETRY_REFUSED = datetime.timedelta(minutes=15)

#: The states of a promote of the project that another promote must not
#: run behind.
IN_FLIGHT = frozenset({'building', 'deploying'})

Status = typing.Literal['queued', 'running', 'succeeded', 'failed', 'refused']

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
    ' sha, ticket_id, status, attempt, state, output, reason, due_at,'
    ' updated_at'
)


@dataclasses.dataclass(frozen=True)
class Candidate:
    """A commit that the stage of a ticket asks Imbi to promote."""

    organization_id: str
    short_id: str
    ticket_id: uuid.UUID
    project_id: str
    source: str
    target: str
    sha: str
    source_state: State
    target_state: State | None

    def note(self, status: Status | str, reason: str | None = None) -> Row:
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
                    task['id'],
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
    return str(tag or initiative_facts.sha_of(deployment)[:7] or 'a release')


async def check(
    db: graph.Graph,
    org_slug: str,
    policy: models.PromotionPolicy,
    candidate: Candidate,
) -> str | None:
    """Why Imbi must not promote the candidate now, or ``None``. These are
    the checks of the Deploybee gate. Imbi refuses the rest when it ships:
    red CI, a release period, a gate, or a missing approval."""
    # It imports the workflows, which import this module.
    from imbi.api.endpoints import project_deployments
    from imbi.api.release_promote import service as promote_service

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
    trusted = {common_permissions.WORKFLOWS_ACCOUNT, *policy.principals}
    if c.target_state is not None:
        there = c.target_state.latest
        who = there.event.performed_by
        if (
            deployment_nodes.started_at(there)
            > deployment_nodes.started_at(current)
            and who not in trusted
        ):
            return (
                f'{who or "someone"} deployed {_label(there)} to {c.target} '
                f'after {_label(current)} reached {c.source}. It can be a '
                'rollback, so a person must promote'
            )
    flags = await project_deployments._load_env_flags(  # pyright: ignore[reportPrivateUsage]
        db, org_slug=org_slug, env_slug=c.target
    )
    if not flags.found or not flags.can_promote:
        return f'{c.target} does not take promotions'
    if not flags.allow_autonomous:
        return f'{c.target} needs a person to deploy (allow_autonomous)'
    blocked = await project_deployments._open_blockers(  # pyright: ignore[reportPrivateUsage]
        db, c.project_id, tag=None, committish=c.sha
    )
    if blocked:
        label, blockers = blocked
        return f'{label} is blocked: {blockers[0].description[:120]}'
    promote = await promote_service.read_status(db, c.project_id)
    if promote.status in IN_FLIGHT:
        return f'a promotion of the project is {promote.status}'
    try:
        (
            handler,
            ctx,
            credentials,
        ) = await project_deployments.watcher_capability(
            db, org_slug, c.project_id
        )
    except Exception:  # noqa: BLE001 -- any refusal: nothing can ship
        return 'Imbi cannot reach the deployments of the project'
    ci = await project_deployments._resolve_ci_status(  # pyright: ignore[reportPrivateUsage]
        handler, ctx, credentials, c.sha
    )
    if ci == 'fail':
        return f'CI fails on {c.sha[:7]}'
    return None


async def plan(db: graph.Graph, tasks: tickets.TicketStore) -> None:
    """Check each promotion that a ticket waits for, and queue it, or
    record on the ticket why it waits."""
    waiting: list[tuple[Row, tuple[str, str]]] = []
    for task in await tasks.waits_for_facts():
        if task['record_only']:
            continue
        table = task['stages']
        pair = stages.promotion(table, stages.place(table, task))
        if pair and task['pr_urls']:
            waiting.append((task, pair))
    if not waiting:
        return
    waiting.sort(key=lambda w: w[0]['organization_id'])
    slugs = {
        org_id: slug for slug, org_id in await clickhouse_orgs.org_slug_ids(db)
    }
    for org_id, group in itertools.groupby(
        waiting, key=lambda w: w[0]['organization_id']
    ):
        found = list(group)
        slug = slugs.get(org_id)
        if slug is None:
            continue
        try:
            policy = await _policy(db, org_id)
            work = await initiative_facts.read(
                db,
                slug,
                {url for task, _ in found for url in task['pr_urls']},
                {f'deployed:{env}' for _, pair in found for env in pair},
            )
        except Exception:  # the next round tries again
            LOGGER.exception('No promotions for organization %s', org_id)
            continue
        for task, (source, target) in found:
            for candidate in candidates(work, task, source, target):
                try:
                    await _consider(db, tasks, slug, policy, candidate)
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
    org_slug: str,
    policy: models.PromotionPolicy,
    candidate: Candidate,
) -> None:
    c = candidate
    row = await _row(db, c)
    if row is not None:
        status: str = row['status']
        if status in ('queued', 'running', 'succeeded'):
            await tasks.note_promotion(
                c.organization_id, c.short_id, c.note('queued'), ACTOR
            )
            return
        if status == 'failed' or (row['updated_at'] > _now() - RETRY_REFUSED):
            await tasks.note_promotion(
                c.organization_id,
                c.short_id,
                c.note(status, row['reason']),
                ACTOR,
            )
            return
    reason = await check(db, org_slug, policy, c)
    if reason is not None:
        await tasks.note_promotion(
            c.organization_id, c.short_id, c.note('held', reason), ACTOR
        )
        return
    await queue(db, c)
    await tasks.note_promotion(
        c.organization_id, c.short_id, c.note('queued'), ACTOR
    )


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


async def queue(db: graph.Graph, candidate: Candidate) -> bool:
    """Queue the promotion, or queue a refused one again. Return whether
    a promotion is queued now."""
    c = candidate
    async with db.pool.connection() as conn:
        cursor = await conn.execute(
            'INSERT INTO tickets.promotions AS p (organization_id,'
            ' project_id, from_environment, to_environment, sha, ticket_id)'
            ' VALUES (%s, %s, %s, %s, %s, %s)'
            ' ON CONFLICT (organization_id, project_id, sha, to_environment)'
            " DO UPDATE SET status = 'queued', attempt = p.attempt + 1,"
            " state = '{}'::jsonb, output = NULL, reason = NULL,"
            ' from_environment = excluded.from_environment,'
            ' due_at = clock_timestamp(), claim = NULL, claimed_at = NULL,'
            ' updated_at = clock_timestamp()'
            " WHERE p.status = 'refused' RETURNING id",
            (
                c.organization_id,
                c.project_id,
                c.source,
                c.target,
                c.sha,
                c.ticket_id,
            ),
        )
        return await cursor.fetchone() is not None


async def claim(db: graph.Graph) -> Row | None:
    """Claim the promotion that is due first, of any organization. A
    claim with no result after :data:`CLAIM_TIMEOUT` opens again."""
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
            ' reason = %s, claim = NULL, claimed_at = NULL,'
            ' updated_at = clock_timestamp()'
            " WHERE id = %s AND claim = %s AND status = 'running'"
        )
        params = (
            result.status,
            None if result.output is None else pg_json.Jsonb(result.output),
            result.reason,
            promotion_id,
            claim_id,
        )
    async with db.pool.connection() as conn:
        cursor = await conn.execute(sql, params)
        return cursor.rowcount == 1

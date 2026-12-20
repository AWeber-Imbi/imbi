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

A stage that waits for ``released`` promotes too: Imbi cuts a release at
the merge commit of each project that releases and has no release since
the merge. Such a row has no environments.

A stage can have a review agent. Imbi then makes a ticket for the agent
before it queues a commit, and the row is ``reviewing`` until the ticket
closes. When the agent finds the change safe, the row is queued. Else it
is ``declined``, and a person must promote.
"""

import dataclasses
import datetime
import logging
import typing
import uuid
from collections import abc

import fastapi
from psycopg import rows
from psycopg.types import json as pg_json

from imbi.api import agent_refs, initiative_facts, tickets
from imbi.api.endpoints import tickets as tickets_api
from imbi.api.tickets import stages
from imbi.api.tickets import store as ticket_store
from imbi.common import deployments as deployment_nodes
from imbi.common import graph, models, versioning
from imbi.common.workflows.registry import agent as agent_step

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
    ' sha, status, attempt, state, output, reason, review_task_id, due_at,'
    ' created_at, updated_at'
)

_NEWEST_RELEASE: typing.LiteralString = """
MATCH (p:Project {{id: {project_id}}})-[:HAS_RELEASE]->(r:Release)
WHERE r.tag IS NOT NULL AND r.tag <> {tag}
RETURN max(r.created_at) AS created_at
"""

#: What the review agent of a stage returns.
REVIEW_SCHEMA = agent_step.output_schema(
    [
        agent_step.OutputField(
            name='safe',
            type='boolean',
            description='True only when there are no blockers.',
        ),
        agent_step.OutputField(
            name='classification',
            type='string',
            description='What the change is, in one sentence.',
        ),
        agent_step.OutputField(
            name='blockers',
            type='array',
            items='object',
            fields=[
                agent_step.ObjectField(
                    name='kind',
                    type='string',
                    enum=[
                        'acceptance_coverage',
                        'new_setting_without_default',
                        'external_contract',
                        'breaking_change',
                        'other',
                    ],
                ),
                agent_step.ObjectField(name='detail', type='string'),
            ],
        ),
    ]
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
    #: ``None`` for a release, which has no environments.
    source_state: State | None
    target_state: State | None

    @property
    def is_release(self) -> bool:
        """Imbi cuts a release: there are no environments."""
        return not self.target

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


def _merged(
    work: initiative_facts.Work, task: Row
) -> abc.Iterator[tuple[initiative_facts.PullRequest, str]]:
    """Each merged pull request of the ticket with a known commit time,
    and each of its projects."""
    for url in task['pr_urls']:
        pr = work.pull_requests.get(tickets.url_key(url))
        if pr is None or pr.state != 'merged':
            continue
        if pr.commit_at == initiative_facts.NEVER:
            continue  # Nothing to compare a deployment with yet.
        for project in sorted(pr.projects):
            yield pr, project


def candidates(
    work: initiative_facts.Work, task: Row, source: str, target: str
) -> list[Candidate]:
    """The commits to promote for the work of a ticket: for each project
    of a merged pull request, what ``source`` serves, when it has the
    merge and ``target`` does not have it yet."""
    found: dict[tuple[str, str], Candidate] = {}
    for pr, project in _merged(work, task):
        places = work.environments.get(project, set())
        if source not in places or target not in places:
            continue
        serving = work.serving.get((project, target), initiative_facts.NEVER)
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


def releases(work: initiative_facts.Work, task: Row) -> list[Candidate]:
    """The releases to cut for the work of a ticket: for each project of
    a merged pull request that releases and has no release since the
    merge, the newest merge commit. An older one is never cut after it."""
    newest: dict[str, initiative_facts.PullRequest] = {}
    for pr, project in _merged(work, task):
        if not pr.sha:
            continue
        # As the released fact: by the time of the merge, not of the
        # commit, which can be older.
        if work.released.get(project, pr.merged_at) >= pr.merged_at:
            continue  # It does not release, or the facts move it.
        if project not in newest or pr.merged_at > newest[project].merged_at:
            newest[project] = pr
    return [
        Candidate(
            task['organization_id'],
            task['short_id'],
            project,
            '',
            '',
            pr.sha,
            None,
            None,
        )
        for project, pr in newest.items()
    ]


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
    if c.is_release or c.source_state is None:
        return None  # A release has no environments.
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
    org_slug: str,
    work: initiative_facts.Work,
    found: abc.Iterable[Row],
) -> None:
    """Check each promotion that a ticket of the organization waits for,
    and queue it, or record on the ticket why it waits. ``found``: the
    tickets of :meth:`tickets.TicketStore.waits_for_facts`, and ``work``
    what Imbi knows of their pull requests."""
    waiting: list[tuple[Row, tuple[str, str], str | None]] = []
    for task in found:
        table = task['stages']
        at = stages.place(table, task)
        pair = stages.promotion(table, at)
        if pair and task['pr_urls'] and not task['record_only']:
            waiting.append((task, pair, table[at].get('review_agent')))
    if not waiting:
        return
    policy = await _policy(db, org_id)
    slugs = await agent_refs.slugs_by_id(
        db, org_id, {agent for *_, agent in waiting if agent}
    )
    for task, (source, target), agent_id in waiting:
        found_ = (
            candidates(work, task, source, target)
            if target
            else releases(work, task)
        )
        for candidate in found_:
            try:
                await _consider(
                    db,
                    tasks,
                    policy,
                    candidate,
                    org_slug,
                    agent_id,
                    slugs.get(agent_id or ''),
                )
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
    org_slug: str,
    agent_id: str | None,
    agent_slug: str | None,
) -> None:
    """``agent_id``: the review agent of the stage, and ``agent_slug``
    its slug, ``None`` when it is not in the organization."""
    c = candidate
    row = await _row(db, c)
    if row is not None and row['status'] == 'reviewing':
        note = await _reviewed(db, tasks, c, row)
    elif (
        row is None
        or row['status'] == 'held'
        or (
            row['status'] == 'refused'
            and row['updated_at'] <= _now() - RETRY_REFUSED
        )
    ):
        reason = await check(db, policy, c)
        if reason is not None:
            note = c.note('held', reason)
        elif agent_id is not None and (
            row is None or not row['review_task_id']
        ):
            # A row from before the stage had its agent is reviewed too.
            note = await _review(db, tasks, c, org_slug, agent_id, agent_slug)
        else:
            await queue(db, c)
            note = c.note('queued')
    elif row['status'] in ('queued', 'running', 'succeeded'):
        note = c.note('queued')
    else:
        note = c.note(row['status'], row['reason'])
    await tasks.note_promotion(c.organization_id, c.short_id, note, ACTOR)


async def _review(
    db: graph.Graph,
    tasks: tickets.TicketStore,
    candidate: Candidate,
    org_slug: str,
    agent_id: str,
    agent_slug: str | None,
) -> Row:
    """Make the ticket of the review agent, a child of the ticket of the
    stage, and the ``reviewing`` row. The idempotency key is the commit
    and the target, so a round after a crash finds the same ticket."""
    c = candidate
    if agent_slug is None:
        return c.note('held', 'the review agent is not in the organization')
    owner = await _review_owner(db, tasks, c, org_slug, agent_id)
    if owner is None:
        return c.note(
            'held',
            'neither the owner of the ticket nor the review agent '
            'can make agent tickets',
        )
    origin = tickets_api.TaskOrigin(
        ticket_store.PROMOTION_REVIEW_ORIGIN,
        c.organization_id,
        {
            'kind': ticket_store.PROMOTION_REVIEW_ORIGIN,
            'ticket': c.short_id,
            'project_id': c.project_id,
            'environment': c.target,
            'sha': c.sha,
        },
    )
    title, description = _instruction(c)
    try:
        with tickets_api.write_errors(c.short_id):
            task, _ = await tickets_api.make_task(
                db,
                tasks,
                org_slug,
                c.organization_id,
                tickets_api.AgentTaskCreate(
                    agent_slug=agent_slug,
                    title=title,
                    description=description,
                    project_ids=[c.project_id],
                ),
                origin,
                f'{c.project_id}:{c.target}:{c.sha}',
                owner,
                ACTOR,
                REVIEW_SCHEMA,
                c.short_id,
            )
    except fastapi.HTTPException as e:
        return c.note('held', f'no review: {e.detail}')
    except (ValueError, LookupError) as e:  # the refusals of the store
        return c.note('held', f'no review: {type(e).__name__}: {e}')
    async with db.pool.connection() as conn:
        await conn.execute(
            'INSERT INTO tickets.promotions (organization_id, project_id,'
            ' from_environment, to_environment, sha, status, review_task_id)'
            " VALUES (%s, %s, %s, %s, %s, 'reviewing', %s)"
            ' ON CONFLICT (organization_id, project_id, sha, to_environment)'
            " DO UPDATE SET status = 'reviewing',"
            ' from_environment = EXCLUDED.from_environment,'
            ' review_task_id = EXCLUDED.review_task_id, reason = NULL,'
            ' updated_at = clock_timestamp()'
            ' WHERE promotions.review_task_id IS NULL'
            " AND promotions.status IN ('held', 'refused')",
            (
                c.organization_id,
                c.project_id,
                c.source,
                c.target,
                c.sha,
                task['short_id'],
            ),
        )
    return c.note('reviewing')


async def _review_owner(
    db: graph.Graph,
    tasks: tickets.TicketStore,
    candidate: Candidate,
    org_slug: str,
    agent_id: str,
) -> str | None:
    """The owner of the ticket of the stage owns the review, so that the
    hand-offs of the agent reach that person. Else the service account of
    the agent owns it."""
    ticket = await tasks.get(candidate.organization_id, candidate.short_id)
    owner = str(ticket['owner'] or '') if ticket else ''
    return await tickets_api.owner_or_service_account(
        db, org_slug, owner, agent_id
    )


def _instruction(candidate: Candidate) -> tuple[str, str]:
    """The title and the description of the review ticket."""
    c = candidate
    sha = versioning.short_committish(c.sha)
    if c.is_release:
        return f'Review the release of {sha}', (
            f'Imbi will cut a release of the project {c.project_id} at '
            f'commit {c.sha}. Review the diff from the newest release of '
            'the project to that commit.\n\n' + _ASK
        )
    serving = c.target_state.current if c.target_state else None
    base = initiative_facts.sha_of(serving) if serving else ''
    return f'Review the promotion of {sha} to {c.target}', (
        f'Imbi will promote the project {c.project_id} from {c.source} to '
        f'{c.target}.\n\n'
        f'- from_ref: {base or "none, nothing is deployed to " + c.target}\n'
        f'- to_ref: {c.sha}\n\n'
        'Review the diff from from_ref to to_ref.\n\n' + _ASK
    )


_ASK = (
    'Find what must stop the promotion: acceptance criteria that the '
    'tests do not cover (acceptance_coverage), a new setting with no '
    'default (new_setting_without_default), a change to an API, an '
    'event, or a schema that others use (external_contract), a change '
    'that breaks current users (breaking_change), or another risk '
    '(other). Return each one in blockers. Set safe to true only when '
    'there are no blockers. In classification, say what the change is, '
    'in one sentence.'
)


async def _reviewed(
    db: graph.Graph, tasks: tickets.TicketStore, candidate: Candidate, row: Row
) -> Row:
    """Queue the promotion when its review found it safe, or decline it.
    Imbi does not review or queue a declined promotion again."""
    c = candidate
    task = await tasks.get(c.organization_id, row['review_task_id'] or '')
    if task is not None and task['status'] != 'closed':
        return c.note('reviewing')
    result: Row = (task or {}).get('structured_output') or {}
    if (
        task is not None
        and task['outcome'] in agent_step.SUCCEEDED
        and result.get('safe') is True
        and not result.get('blockers')
    ):
        status, reason = 'queued', None
    else:
        status, reason = 'declined', _declined(task, result)
    async with db.pool.connection() as conn:
        await conn.execute(
            # As queue(): a refused or held row that was reviewed later
            # starts a new try.
            'UPDATE tickets.promotions SET status = %s, reason = %s,'
            " attempt = attempt + 1, state = '{}'::jsonb, output = NULL,"
            ' claim = NULL, claimed_at = NULL,'
            ' due_at = clock_timestamp(), updated_at = clock_timestamp()'
            " WHERE id = %s AND status = 'reviewing'",
            (status, reason, row['id']),
        )
    return c.note(status, reason)


def _declined(task: Row | None, result: Row) -> str:
    """Why the review declined the promotion, in short."""
    if task is None:
        return 'the review ticket is not found'
    if not result:
        return f'the review ended with {task["outcome"]} and no result'
    blockers: list[Row] = result.get('blockers') or []
    found = '; '.join(
        f'{b.get("kind")}: {b.get("detail")}' for b in blockers[:5]
    )
    text = str(result.get('classification') or '')
    return (f'{text} Blockers: {found}' if found else text)[:2000]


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
    states: dict[str, State] = {}
    if not row['to_environment']:
        # A release made since Imbi queued this one is newer: cutting this
        # one now would tag an older commit after it.
        # Not its own tag: a cut whose result was lost made that one.
        own = str(row['state'].get('tag') or '')
        if await _released_since(
            db, row['project_id'], own, row['created_at']
        ):
            return 'the project has a newer release'
    else:
        found = await deployment_nodes.current_and_latest_from_state(
            db, [row['project_id']]
        )
        states = {str(s.environment.get('slug')): s for s in found}
        if row['from_environment'] not in states:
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
            states.get(row['from_environment']),
            states.get(row['to_environment']),
        ),
    )


async def _released_since(
    db: graph.Graph, project_id: str, own: str, since: datetime.datetime
) -> bool:
    found = await db.execute(
        _NEWEST_RELEASE,
        {'project_id': project_id, 'tag': own},
        ['created_at'],
    )
    newest = graph.parse_agtype(found[0]['created_at']) if found else None
    return (
        bool(newest)
        and deployment_nodes.as_utc(
            datetime.datetime.fromisoformat(str(newest))
        )
        >= since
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

"""Tests for the promotions of the stages of processes (ADR 0039)."""

import contextlib
import dataclasses
import datetime
import typing
import unittest
import uuid
from collections import abc
from unittest import mock

import pydantic

from apps.api.tests.endpoints.test_initiative_stages import (
    ACTOR,
    ProcessTestCase,
    finished,
)
from apps.api.tests.test_initiative_facts import HOUR, MERGED, PR, fact, stored
from imbi.api import initiative_facts, initiative_promote, tickets
from imbi.api.endpoints import agents as agents_api
from imbi.api.endpoints import initiatives as initiative_endpoints
from imbi.api.endpoints import tickets as tickets_api
from imbi.api.initiative_facts import PullRequest, Work
from imbi.api.tickets import stages
from imbi.api.tickets import store as ticket_store
from imbi.common import deployments as deployment_nodes
from imbi.common import models

SHA = 'a' * 40


def deployment(
    env: str,
    at: datetime.datetime,
    status: str = 'success',
    sha: str = SHA,
    by: str | None = 'imbi-workflows',
) -> deployment_nodes.ProjectDeployment:
    return deployment_nodes.ProjectDeployment(
        'web',
        {'slug': env},
        {'committish': sha},
        models.DeploymentEvent(
            status=typing.cast('typing.Any', status),
            timestamp=at,
            performed_by=by,
        ),
        started_at=at,
        id=f'{env}-{at.isoformat()}-{status}',
    )


def state(
    current: deployment_nodes.ProjectDeployment | None,
    latest: deployment_nodes.ProjectDeployment | None = None,
) -> deployment_nodes.EnvironmentReleaseState:
    newest = latest or current
    assert newest
    return deployment_nodes.EnvironmentReleaseState(
        'web', newest.environment, current, newest
    )


def work(**serving: datetime.datetime) -> Work:
    """A merged pull request of ``web``, which staging and production
    serve at the times of ``serving``."""
    found = Work(
        {PR.format(1): PullRequest({'web'}, 'merged', MERGED, MERGED)},
        environments={'web': {'staging', 'production'}},
    )
    for env, at in serving.items():
        found.serving['web', env] = at
        found.states['web', env] = state(deployment(env, at))
    return found


TASK = {
    'organization_id': 'org',
    'short_id': 'T-1',
    'pr_urls': [PR.format(1)],
}


class PromotionTestCase(unittest.TestCase):
    table: typing.ClassVar = [
        stored(s)
        for s in (
            finished('build', agent='triage'),
            fact('merged'),
            fact('deployed:staging'),
            fact('deployed:production', promote=True),
        )
    ]

    def test_the_environments_of_a_stage_that_promotes(self) -> None:
        self.assertEqual(
            stages.promotion(self.table, 3), ('staging', 'production')
        )
        self.assertIsNone(stages.promotion(self.table, 2))
        self.assertIsNone(stages.promotion(self.table, 4))
        self.assertIsNone(stages.promotion(self.table, -1))

    def test_a_stage_that_promotes_needs_a_deploy_before_it(self) -> None:
        stage = initiative_endpoints.InitiativeStage
        with self.assertRaises(pydantic.ValidationError):
            stage.model_validate(fact('merged', promote=True))
        table = [
            stage.model_validate(fact('merged')),
            stage.model_validate(fact('deployed:production', promote=True)),
        ]
        with self.assertRaisesRegex(ValueError, 'must wait for a deploy'):
            initiative_endpoints._table(table)  # pyright: ignore[reportPrivateUsage]
        table.insert(1, stage.model_validate(fact('deployed:staging')))
        self.assertEqual(initiative_endpoints._table(table), table)  # pyright: ignore[reportPrivateUsage]

    def test_a_stage_that_waits_for_a_release_promotes(self) -> None:
        stage = initiative_endpoints.InitiativeStage
        # No deploy before it: it has no environments.
        table = [
            stage.model_validate(fact('merged')),
            stage.model_validate(fact('released', promote=True)),
        ]
        self.assertEqual(initiative_endpoints._table(table), table)  # pyright: ignore[reportPrivateUsage]
        stored_table = [stored(s.model_dump()) for s in table]
        self.assertEqual(stages.promotion(stored_table, 1), ('', ''))
        self.assertIsNone(stages.promotion(stored_table, 0))

    def test_only_a_stage_that_promotes_has_a_review_agent(self) -> None:
        stage = initiative_endpoints.InitiativeStage
        with self.assertRaisesRegex(ValueError, 'review agent'):
            stage.model_validate(
                fact('deployed:production', review_agent='reviewer')
            )
        found = stage.model_validate(
            fact('deployed:production', promote=True, review_agent='reviewer')
        )
        self.assertEqual(found.review_agent, 'reviewer')

    def test_only_a_stage_that_promotes_a_deploy_rolls_back(self) -> None:
        stage = initiative_endpoints.InitiativeStage
        for value in (
            fact('deployed:production', on_failed_check='rollback'),
            fact('released', promote=True, on_failed_check='rollback'),
        ):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, 'rolls back'),
            ):
                stage.model_validate(value)
        self.assertEqual(
            stage.model_validate(fact('merged')).on_failed_check, 'hold'
        )
        found = stage.model_validate(
            fact(
                'deployed:production', promote=True, on_failed_check='rollback'
            )
        )
        self.assertEqual(found.on_failed_check, 'rollback')

    def test_the_stage_that_builds_the_work(self) -> None:
        self.assertEqual(stages.build(self.table, 3), 0)
        table = [stored(fact('merged')), *self.table[1:]]
        # No stage of work before it: the first stage.
        self.assertEqual(stages.build(table, 3), 0)
        table = [*self.table[:2], stored(finished('fix', roles=['x']))]
        self.assertEqual(stages.build(table, 3), 2)


class CandidatesTestCase(unittest.TestCase):
    def candidates(self, found: Work) -> list[initiative_promote.Candidate]:
        return initiative_promote.candidates(
            found, TASK, 'staging', 'production'
        )

    def test_staging_has_the_merge(self) -> None:
        [found] = self.candidates(work(staging=MERGED))
        self.assertEqual(
            (found.project_id, found.sha, found.source, found.target),
            ('web', SHA, 'staging', 'production'),
        )
        self.assertIsNone(found.target_state)

    def test_nothing_to_promote(self) -> None:
        # Production has it: the facts move the ticket.
        self.assertEqual(
            self.candidates(work(staging=MERGED, production=MERGED)), []
        )
        # Staging does not have it yet.
        self.assertEqual(self.candidates(work(staging=MERGED - HOUR)), [])
        self.assertEqual(self.candidates(work()), [])
        # The time of the merge is not known.
        found = work(staging=MERGED)
        found.pull_requests[PR.format(1)].commit_at = initiative_facts.NEVER
        self.assertEqual(self.candidates(found), [])
        # Not merged.
        found = work(staging=MERGED)
        found.pull_requests[PR.format(1)].state = 'open'
        self.assertEqual(self.candidates(found), [])


def releasing(released: datetime.datetime | None, sha: str = SHA) -> Work:
    """A merged pull request of ``lib``, which releases and does not
    deploy, with its newest release at ``released``."""
    found = Work(
        {PR.format(1): PullRequest({'lib'}, 'merged', MERGED, MERGED, sha)}
    )
    found.released['lib'] = released or initiative_facts.NEVER
    return found


class ReleasesTestCase(unittest.TestCase):
    def test_no_release_since_the_merge(self) -> None:
        for released in (None, MERGED - HOUR):
            with self.subTest(released=released):
                [found] = initiative_promote.releases(
                    releasing(released), TASK
                )
                self.assertEqual(
                    (found.project_id, found.sha, found.source, found.target),
                    ('lib', SHA, '', ''),
                )
                self.assertIsNone(found.source_state)
                self.assertTrue(found.is_release)

    def test_by_the_time_of_the_merge(self) -> None:
        # The commit is older than the last release; the merge is not.
        found = Work(
            {
                PR.format(1): PullRequest(
                    {'lib'}, 'merged', MERGED, MERGED - 2 * HOUR, SHA
                )
            }
        )
        found.released['lib'] = MERGED - HOUR
        [candidate] = initiative_promote.releases(found, TASK)
        self.assertEqual(candidate.sha, SHA)

    def test_only_the_newest_merge_of_a_project(self) -> None:
        found = releasing(None)
        found.pull_requests[PR.format(2)] = PullRequest(
            {'lib'}, 'merged', MERGED + HOUR, MERGED + HOUR, 'b' * 40
        )
        task = {**TASK, 'pr_urls': [PR.format(2), PR.format(1)]}
        [newest] = initiative_promote.releases(found, task)
        self.assertEqual(newest.sha, 'b' * 40)

    def test_nothing_to_release(self) -> None:
        # A release since the merge: the facts move the ticket.
        self.assertEqual(
            initiative_promote.releases(releasing(MERGED), TASK), []
        )
        # No merge commit.
        self.assertEqual(
            initiative_promote.releases(releasing(None, sha=''), TASK), []
        )
        # The project does not release.
        found = releasing(None)
        del found.released['lib']
        self.assertEqual(initiative_promote.releases(found, TASK), [])


class CheckTestCase(unittest.IsolatedAsyncioTestCase):
    """The checks of the Deploybee gate that the promote route does not
    make hold the promotion."""

    async def asyncSetUp(self) -> None:
        self.props: dict[str, typing.Any] = {'agent_deployable': True}
        self.types = ['apis']
        self.policy = models.PromotionPolicy(
            project_types=['apis', 'consumers'],
            opt_out_fact='agent_deployable',
        )
        self.db = mock.Mock()
        self.db.execute = mock.AsyncMock(
            side_effect=lambda *_: [{'props': self.props, 'types': self.types}]
        )
        self.shipped = False
        self.failed: list[dict[str, typing.Any]] = []
        for name, value in (('_shipped', lambda *_: self.shipped),):
            patcher = mock.patch.object(
                initiative_promote, name, mock.AsyncMock(side_effect=value)
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        [self.candidate] = initiative_promote.candidates(
            work(staging=MERGED), TASK, 'staging', 'production'
        )

    async def check(self) -> str | None:
        return await initiative_promote.check(
            self.db, self.policy, self.candidate, self.failed
        )

    async def test_it_passes(self) -> None:
        self.assertIsNone(await self.check())
        self.policy = models.PromotionPolicy()
        self.types = []
        self.assertIsNone(await self.check())

    async def test_the_project(self) -> None:
        self.types = ['libraries']
        self.assertIn('type', await self.check() or '')
        self.types = ['apis']
        self.props['agent_deployable'] = 'false'
        self.assertIn('opted out', await self.check() or '')
        self.props['archived'] = True
        self.assertIn('archived', await self.check() or '')

    async def test_the_source(self) -> None:
        current = deployment('staging', MERGED)
        self.candidate = dataclasses.replace(
            self.candidate,
            source_state=state(
                current, deployment('staging', MERGED + HOUR, 'failed')
            ),
        )
        self.assertIn('failed', await self.check() or '')

    async def test_a_rollback_of_the_target(self) -> None:
        later = deployment('production', MERGED + HOUR, by='jane')
        self.candidate = dataclasses.replace(
            self.candidate, target_state=state(later)
        )
        self.assertIn('jane deployed', await self.check() or '')
        self.policy = models.PromotionPolicy(principals=['jane'])
        self.assertIsNone(await self.check())
        # imbi-workflows also runs the deploy steps of workflows: only a
        # promotion that Imbi shipped does not hold the next one.
        self.policy = models.PromotionPolicy()
        later = deployment('production', MERGED + HOUR)
        self.candidate = dataclasses.replace(
            self.candidate, target_state=state(later)
        )
        self.assertIn('imbi-workflows deployed', await self.check() or '')
        self.shipped = True
        self.assertIsNone(await self.check())

    async def test_a_failed_check(self) -> None:
        self.failed = [
            {'name': 'latency', 'verdict': 'fail'},
            {'name': 'error-rate', 'verdict': 'fail', 'sha': SHA[:7]},
            {'name': 'smoke', 'verdict': 'fail', 'sha': 'b' * 7},
        ]
        # A check with a sha holds only the promotion of that commit.
        self.assertEqual(
            await self.check(), 'checks failed: error-rate, latency'
        )
        # A release has no environments, but its checks apply.
        self.candidate = dataclasses.replace(
            self.candidate, source='', target='', source_state=None
        )
        self.assertIn('error-rate', await self.check() or '')

    async def test_a_full_sha_holds_a_short_commit(self) -> None:
        short = SHA[:7]
        self.candidate = dataclasses.replace(
            self.candidate,
            sha=short,
            source_state=state(deployment('staging', MERGED, sha=short)),
        )
        self.failed = [
            {'name': 'error-rate', 'verdict': 'fail', 'sha': SHA},
            {'name': 'smoke', 'verdict': 'fail', 'sha': 'b' * 40},
        ]
        self.assertEqual(await self.check(), 'checks failed: error-rate')

    async def test_a_pending_check(self) -> None:
        self.failed = [
            {'name': 'latency', 'verdict': 'pending'},
            {'name': 'smoke', 'verdict': 'pending', 'sha': 'b' * 7},
        ]
        self.assertEqual(await self.check(), 'checks still running: latency')
        self.failed.append({'name': 'error-rate', 'verdict': 'fail'})
        self.assertEqual(
            await self.check(),
            'checks failed: error-rate; checks still running: latency',
        )

    async def test_a_check_of_the_next_commit_does_not_hold(self) -> None:
        # The source serves B now; the queued promotion is still of A.
        later = deployment('staging', MERGED + HOUR, sha='b' * 40)
        self.candidate = dataclasses.replace(
            self.candidate, source_state=state(later)
        )
        self.failed = [{'name': 'smoke', 'verdict': 'fail', 'sha': 'b' * 7}]
        self.assertIsNone(await self.check())

    async def test_a_release_has_no_environments_to_check(self) -> None:
        later = deployment('production', MERGED + HOUR, by='jane')
        self.candidate = dataclasses.replace(
            self.candidate,
            source='',
            target='',
            source_state=None,
            target_state=state(later),
        )
        self.assertIsNone(await self.check())
        self.props['archived'] = True
        self.assertIn('archived', await self.check() or '')


ROW = {
    'id': uuid.uuid4(),
    'kind': 'promote',
    'claim': uuid.uuid4(),
    'organization_id': 'org',
    'project_id': 'web',
    'from_environment': 'staging',
    'to_environment': 'production',
    'sha': SHA,
    'state': {},
    'created_at': MERGED,
}


class ClaimTestCase(unittest.IsolatedAsyncioTestCase):
    """A claim checks a promotion again before the release step runs."""

    async def asyncSetUp(self) -> None:
        self.db = mock.Mock()
        self.rows: list[dict[str, typing.Any] | None] = []
        self.reasons: list[str | None] = []
        self.held: list[tuple[uuid.UUID, str]] = []
        for name, side_effect in (
            ('_claim', lambda *_: self.rows.pop(0)),
            ('recheck', lambda *_: self.reasons.pop(0)),
            ('_recheck_rollback', lambda *_: self.reasons.pop(0)),
            (
                '_hold',
                lambda _, row, reason: self.held.append((row['id'], reason)),
            ),
        ):
            patcher = mock.patch.object(
                initiative_promote,
                name,
                mock.AsyncMock(side_effect=side_effect),
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_it_passes(self) -> None:
        self.rows = [ROW]
        self.reasons = [None]
        self.assertIs(await initiative_promote.claim(self.db), ROW)
        self.assertEqual(self.held, [])

    async def test_a_held_one_is_skipped(self) -> None:
        other = {**ROW, 'id': uuid.uuid4()}
        self.rows = [ROW, other]
        self.reasons = ['the project is archived', None]
        self.assertIs(await initiative_promote.claim(self.db), other)
        self.assertEqual(self.held, [(ROW['id'], 'the project is archived')])
        self.rows = [ROW, None]
        self.reasons = ['the project is archived']
        self.assertIsNone(await initiative_promote.claim(self.db))

    async def test_again_until_the_deployment_is_sent(self) -> None:
        # The first call of the step only chooses the tag.
        row = {**ROW, 'state': {'tag': '1.2.0'}}
        self.rows = [row, None]
        self.reasons = ['the project is archived']
        self.assertIsNone(await initiative_promote.claim(self.db))
        self.assertEqual(self.held, [(ROW['id'], 'the project is archived')])

    async def test_a_rollback_has_its_own_check(self) -> None:
        row = {**ROW, 'kind': 'rollback'}
        self.rows = [row]
        self.reasons = [None]
        self.assertIs(await initiative_promote.claim(self.db), row)
        typing.cast(
            'mock.AsyncMock', initiative_promote.recheck
        ).assert_not_awaited()
        self.rows = [row, None]
        self.reasons = ['production serves 1.3.0 now']
        self.assertIsNone(await initiative_promote.claim(self.db))
        self.assertEqual(
            self.held, [(ROW['id'], 'production serves 1.3.0 now')]
        )

    async def test_not_again_after_the_deployment_is_sent(self) -> None:
        for sent in ('run_id', 'artifact_run_id'):
            with self.subTest(sent):
                row = {**ROW, 'state': {'tag': '1.2.0', sent: 'r1'}}
                self.rows = [row]
                self.assertIs(await initiative_promote.claim(self.db), row)
        self.assertEqual(self.held, [])


class RecheckTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = mock.Mock()
        self.states = [state(deployment('staging', MERGED))]
        self.check = mock.AsyncMock(return_value=None)
        for target, name, value in (
            (
                deployment_nodes,
                'current_and_latest_from_state',
                mock.AsyncMock(side_effect=lambda *_: self.states),
            ),
            (
                initiative_promote,
                '_policy',
                mock.AsyncMock(return_value=models.PromotionPolicy()),
            ),
            (initiative_promote, 'check', self.check),
            (
                initiative_promote,
                '_promotion_checks',
                mock.AsyncMock(return_value=[]),
            ),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_it_checks_the_candidate(self) -> None:
        target = state(deployment('production', MERGED - HOUR))
        self.states.append(target)
        self.assertIsNone(await initiative_promote.recheck(self.db, ROW))
        candidate = self.check.await_args.args[2]
        self.assertEqual(
            (candidate.project_id, candidate.sha, candidate.source),
            ('web', SHA, 'staging'),
        )
        self.assertEqual(candidate.source_state, self.states[0])
        self.assertEqual(candidate.target_state, target)

    async def test_a_release(self) -> None:
        row = {**ROW, 'from_environment': '', 'to_environment': ''}
        self.db.execute = mock.AsyncMock(
            return_value=[{'created_at': (MERGED - HOUR).isoformat()}]
        )
        self.assertIsNone(await initiative_promote.recheck(self.db, row))
        candidate = self.check.await_args.args[2]
        self.assertIsNone(candidate.source_state)
        self.assertIsNone(candidate.target_state)
        typing.cast(
            'mock.AsyncMock', deployment_nodes.current_and_latest_from_state
        ).assert_not_awaited()

    async def test_a_release_after_a_newer_one(self) -> None:
        row = {**ROW, 'from_environment': '', 'to_environment': ''}
        self.db.execute = mock.AsyncMock(
            return_value=[{'created_at': (MERGED + HOUR).isoformat()}]
        )
        self.assertEqual(
            await initiative_promote.recheck(self.db, row),
            'the project has a newer release',
        )
        self.check.assert_not_awaited()

    async def test_its_own_release_is_not_newer(self) -> None:
        # The cut made 1.5.0, and its result was lost.
        row = {
            **ROW,
            'from_environment': '',
            'to_environment': '',
            'state': {'tag': '1.5.0'},
        }
        self.db.execute = mock.AsyncMock(return_value=[{'created_at': None}])
        self.assertIsNone(await initiative_promote.recheck(self.db, row))
        query, params = self.db.execute.await_args.args[:2]
        self.assertEqual(params, {'project_id': 'web', 'tag': '1.5.0'})
        # shortcut: checks the query text only; a DB test with stored
        # releases would prove the filter, add one with the next DB tests.
        self.assertIn('r.tag <> {tag}', query)

    async def test_nothing_in_the_source(self) -> None:
        self.states = []
        self.assertIn(
            'nothing is deployed',
            await initiative_promote.recheck(self.db, ROW),
        )
        self.check.assert_not_awaited()


class RecheckRollbackTestCase(unittest.IsolatedAsyncioTestCase):
    """Imbi rolls back only while the environment serves the failed
    commit."""

    async def asyncSetUp(self) -> None:
        self.states: list[deployment_nodes.EnvironmentReleaseState] = []
        patcher = mock.patch.object(
            deployment_nodes,
            'current_and_latest_from_state',
            mock.AsyncMock(side_effect=lambda *_: self.states),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.row = {**ROW, 'kind': 'rollback', 'sha': SHA[:7]}

    async def recheck(self) -> str | None:
        return await initiative_promote._recheck_rollback(  # pyright: ignore[reportPrivateUsage]
            mock.Mock(), self.row
        )

    async def test_it_serves_the_failed_commit(self) -> None:
        self.states = [
            state(deployment('staging', MERGED, sha='c' * 40)),
            state(deployment('production', MERGED)),
        ]
        self.assertIsNone(await self.recheck())

    async def test_a_person_deployed_another_release(self) -> None:
        later = deployment('production', MERGED + HOUR, sha='b' * 40)
        self.states = [state(later)]
        self.assertEqual(
            await self.recheck(),
            'production serves bbbbbbb now, not aaaaaaa, so Imbi does not '
            'roll back',
        )

    async def test_nothing_is_deployed(self) -> None:
        self.assertIn('serves nothing now', await self.recheck() or '')


class _Pool:
    """Records each statement."""

    def __init__(self) -> None:
        self.sql: list[tuple[str, typing.Any]] = []

    @contextlib.asynccontextmanager
    async def connection(self) -> abc.AsyncGenerator[mock.Mock]:
        conn = mock.Mock()
        conn.execute = mock.AsyncMock(
            side_effect=lambda sql, params=None: self.sql.append((sql, params))
        )
        yield conn


class ReviewTestCase(unittest.IsolatedAsyncioTestCase):
    """The review agent of the stage reviews each new commit before Imbi
    queues it."""

    async def asyncSetUp(self) -> None:
        self.db = mock.Mock()
        self.db.pool = _Pool()
        self.row: dict[str, typing.Any] | None = None
        self.review: dict[str, typing.Any] = {
            'short_id': 'T-2',
            'status': 'queued',
            'outcome': None,
            'structured_output': None,
        }
        self.tasks = mock.Mock()
        self.tasks.note_promotion = mock.AsyncMock()
        self.tasks.get = mock.AsyncMock(
            side_effect=lambda _, short_id: {
                'T-1': {'owner': 'jane@x.com'}
            }.get(short_id, self.review if short_id == 'T-2' else None)
        )
        self.queue = mock.AsyncMock()
        self.make_task = mock.AsyncMock(return_value=(self.review, True))
        for target, name, value in (
            (
                initiative_promote,
                '_row',
                mock.AsyncMock(side_effect=lambda *_: self.row),
            ),
            (initiative_promote, 'check', mock.AsyncMock(return_value=None)),
            (initiative_promote, 'queue', self.queue),
            (tickets_api, 'may_create', mock.AsyncMock(return_value=True)),
            (tickets_api, 'make_task', self.make_task),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        [self.candidate] = initiative_promote.candidates(
            work(staging=MERGED), TASK, 'staging', 'production'
        )

    async def consider(self) -> dict[str, typing.Any]:
        await initiative_promote._consider(  # pyright: ignore[reportPrivateUsage]
            self.db,
            self.tasks,
            models.PromotionPolicy(),
            self.candidate,
            [],
            'org',
            'rev-id',
            'reviewer',
        )
        return self.tasks.note_promotion.await_args.args[2]

    def reviewed(self, outcome: str, **result: typing.Any) -> None:
        self.row = {
            'id': uuid.uuid4(),
            'kind': 'promote',
            'status': 'reviewing',
            'review_task_id': 'T-2',
        }
        self.review.update(
            status='closed', outcome=outcome, structured_output=result or None
        )

    async def test_a_new_commit_is_reviewed(self) -> None:
        note = await self.consider()
        self.assertEqual(note['status'], 'reviewing')
        self.queue.assert_not_awaited()
        args = self.make_task.await_args.args
        data, origin, key, owner = args[4], args[5], args[6], args[7]
        self.assertEqual(data.agent_slug, 'reviewer')
        self.assertEqual(data.project_ids, ['web'])
        self.assertIn(f'to_ref: {SHA}', data.description)
        self.assertEqual(origin.kind, 'promotion_review')
        self.assertEqual(key, f'web:production:{SHA}')
        self.assertEqual(owner, 'jane@x.com')
        self.assertEqual(args[9], initiative_promote.REVIEW_SCHEMA)
        self.assertEqual(args[10], 'T-1')
        [(sql, params)] = self.db.pool.sql
        self.assertIn("'reviewing'", sql)
        self.assertEqual(params[-1], 'T-2')

    async def test_the_agent_owns_the_review_after_the_owner(self) -> None:
        typing.cast('mock.AsyncMock', tickets_api.may_create).side_effect = (
            lambda _, __, owner: owner != 'jane@x.com'
        )
        with mock.patch.object(
            agents_api,
            'service_account_slug',
            mock.AsyncMock(return_value='reviewer-sa'),
        ):
            await self.consider()
        self.assertEqual(self.make_task.await_args.args[7], 'reviewer-sa')

    async def test_a_refusal_of_the_store_holds_it(self) -> None:
        self.make_task.side_effect = tickets.ParentNotFound('T-1')
        note = await self.consider()
        self.assertEqual(note['status'], 'held')
        self.assertIn('ParentNotFound', note['reason'])
        self.assertEqual(self.db.pool.sql, [])

    async def test_an_open_review_waits(self) -> None:
        self.row = {
            'id': uuid.uuid4(),
            'kind': 'promote',
            'status': 'reviewing',
            'review_task_id': 'T-2',
        }
        self.assertEqual((await self.consider())['status'], 'reviewing')
        self.assertEqual(self.db.pool.sql, [])
        self.make_task.assert_not_awaited()

    async def test_a_safe_change_is_queued(self) -> None:
        self.reviewed(
            'done_acted', safe=True, classification='A fix.', blockers=[]
        )
        self.assertEqual((await self.consider())['status'], 'queued')
        [(sql, params)] = self.db.pool.sql
        self.assertEqual(params[:2], ('queued', None))
        self.assertIn('tickets.promotions AS p', sql)
        self.assertIn('attempt = p.attempt + 1', sql)

    async def test_a_change_that_is_not_safe_is_declined(self) -> None:
        self.reviewed(
            'done_acted',
            safe=False,
            classification='Adds a setting.',
            blockers=[{'kind': 'new_setting_without_default', 'detail': 'X'}],
        )
        note = await self.consider()
        self.assertEqual(note['status'], 'declined')
        self.assertEqual(
            note['reason'],
            'Adds a setting. Blockers: new_setting_without_default: X',
        )
        [(_, params)] = self.db.pool.sql
        self.assertEqual(params[0], 'declined')

    async def test_a_failed_review_is_declined(self) -> None:
        self.reviewed('failed_external')
        note = await self.consider()
        self.assertEqual(note['status'], 'declined')
        self.assertIn('failed_external', note['reason'])

    async def test_a_declined_one_is_not_reviewed_or_queued_again(
        self,
    ) -> None:
        self.row = {
            'id': uuid.uuid4(),
            'kind': 'promote',
            'status': 'declined',
            'reason': 'Adds a setting.',
            'updated_at': initiative_promote._now()
            - datetime.timedelta(days=1),  # pyright: ignore[reportPrivateUsage]
        }
        note = await self.consider()
        self.assertEqual(
            (note['status'], note['reason']), ('declined', 'Adds a setting.')
        )
        self.make_task.assert_not_awaited()
        self.queue.assert_not_awaited()

    async def test_a_rolled_back_commit_needs_a_person(self) -> None:
        self.row = {
            'id': uuid.uuid4(),
            'kind': 'rollback',
            'status': 'succeeded',
            'review_task_id': None,
        }
        note = await self.consider()
        self.assertEqual(note['status'], 'held')
        self.assertIn('rolled it back', note['reason'])
        self.make_task.assert_not_awaited()
        self.queue.assert_not_awaited()

    async def test_a_held_rollback_says_why(self) -> None:
        self.row = {
            'id': uuid.uuid4(),
            'kind': 'rollback',
            'status': 'held',
            'reason': 'production serves bbbbbbb now',
            'review_task_id': None,
        }
        note = await self.consider()
        self.assertEqual(note['status'], 'held')
        self.assertEqual(
            note['reason'],
            'Imbi did not roll it back from production: production serves '
            'bbbbbbb now. A person must promote it',
        )
        self.queue.assert_not_awaited()

    async def test_a_held_one_is_not_reviewed_again(self) -> None:
        # It passed its review before the claim held it.
        self.row = {
            'id': uuid.uuid4(),
            'kind': 'promote',
            'status': 'held',
            'reason': 'x',
            'review_task_id': 'T-2',
        }
        self.assertEqual((await self.consider())['status'], 'queued')
        self.make_task.assert_not_awaited()
        self.queue.assert_awaited_once()

    async def test_a_held_one_with_no_review_is_reviewed(self) -> None:
        # Imbi held it before the stage had its review agent.
        self.row = {
            'id': uuid.uuid4(),
            'kind': 'promote',
            'status': 'held',
            'reason': 'x',
            'review_task_id': None,
        }
        self.assertEqual((await self.consider())['status'], 'reviewing')
        self.queue.assert_not_awaited()
        [(sql, _)] = self.db.pool.sql
        self.assertIn('DO UPDATE', sql)


class _Rows:
    """A pool whose cursor returns ``rows``."""

    def __init__(self, found: list[dict[str, typing.Any]]) -> None:
        self.found = found

    @contextlib.asynccontextmanager
    async def connection(self) -> abc.AsyncGenerator[mock.Mock]:
        cursor = mock.Mock()
        cursor.execute = mock.AsyncMock()
        cursor.fetchall = mock.AsyncMock(return_value=self.found)

        @contextlib.asynccontextmanager
        async def make(**_: typing.Any) -> abc.AsyncGenerator[mock.Mock]:
            yield cursor

        conn = mock.Mock()
        conn.cursor = make
        yield conn


class ReactTestCase(unittest.IsolatedAsyncioTestCase):
    """A check failed in production after Imbi promoted ``T-1``."""

    async def asyncSetUp(self) -> None:
        self.table = [
            stored(s)
            for s in (
                finished('build', agent='builder'),
                fact('deployed:staging'),
                fact('deployed:production', promote=True),
                finished('verify', roles=['engineer']),
            )
        ]
        self.task: dict[str, typing.Any] = {
            'short_id': 'T-1',
            'initiative_id': uuid.uuid4(),
            'record_only': False,
            'stages': self.table,
            'custom_fields': {stages.FIELD: 'verify'},
            'skipped_gates': [],
            'owner': 'jane@x.com',
        }
        self.id = uuid.uuid4()
        self.checks = [{'name': 'error-rate', 'verdict': 'fail'}]
        self.rows = [self.row(self.id, 'web')]
        self.db = mock.Mock()
        self.db.pool = _Rows(self.rows)
        self.calls: list[str] = []
        self.tasks = mock.Mock()
        self.tasks.fail_checks = mock.AsyncMock(
            side_effect=lambda *_: self.calls.append('fail_checks')
        )
        self.tasks.reopen = mock.AsyncMock(
            side_effect=lambda *_: self.calls.append('reopen')
        )

    def row(self, promotion: uuid.UUID, project: str) -> dict[str, typing.Any]:
        return {
            'short_id': 'T-1',
            'id': promotion,
            'project_id': project,
            'to_environment': 'production',
            'sha': SHA,
            'checks': self.checks,
        }

    async def react(self) -> dict[str, typing.Any]:
        await initiative_promote.react(self.db, self.tasks, 'org', [self.task])
        return self.tasks.fail_checks.await_args.args[3]

    async def test_hold(self) -> None:
        failure = await self.react()
        org, short_id, initiative = self.tasks.fail_checks.await_args.args[:3]
        self.assertEqual(
            (org, short_id, initiative),
            ('org', 'T-1', self.task['initiative_id']),
        )
        self.assertEqual(
            failure,
            {
                'stage': 'deployed-production',
                'environment': 'production',
                'action': 'hold',
                'promotions': [
                    {
                        'promotion_id': str(self.id),
                        'project_id': 'web',
                        'sha': SHA,
                    }
                ],
                'checks': self.checks,
            },
        )
        self.tasks.reopen.assert_not_awaited()

    async def test_rollback(self) -> None:
        self.table[2]['on_failed_check'] = 'rollback'
        self.assertEqual((await self.react())['action'], 'rollback')

    async def test_projects_that_fail_together_go_back_once(self) -> None:
        other = uuid.uuid4()
        self.rows.append(self.row(other, 'api'))
        failure = await self.react()
        self.tasks.fail_checks.assert_awaited_once()
        self.assertEqual(
            [p['promotion_id'] for p in failure['promotions']],
            [str(self.id), str(other)],
        )
        self.assertEqual(failure['checks'], self.checks)

    async def test_a_ticket_that_the_deploy_closed_opens_again(self) -> None:
        self.task['status'] = 'closed'
        self.task['custom_fields'] = {stages.FIELD: 'deployed-production'}
        await self.react()
        self.assertEqual(self.calls, ['reopen', 'fail_checks'])
        to = self.tasks.reopen.await_args.args[4]
        self.assertEqual(
            (to.assignee_kind, to.assignee), ('person', 'jane@x.com')
        )
        # A person opened it first.
        self.calls.clear()
        self.tasks.reopen.side_effect = tickets.TaskOpen('T-1')
        await self.react()
        self.assertEqual(self.calls, ['fail_checks'])
        # Refused: nothing goes back, and the next round tries again.
        self.calls.clear()
        self.tasks.reopen.side_effect = tickets.ReopenRefused(
            'T-1', 'chain_pinned'
        )
        await initiative_promote.react(self.db, self.tasks, 'org', [self.task])
        self.assertEqual(self.calls, [])

    async def test_not_before_the_stage_that_promotes(self) -> None:
        self.task['custom_fields'] = {stages.FIELD: 'deployed-staging'}
        await initiative_promote.react(self.db, self.tasks, 'org', [self.task])
        self.tasks.fail_checks.assert_not_awaited()

    async def test_an_initiative_that_only_records(self) -> None:
        self.task['record_only'] = True
        await initiative_promote.react(self.db, self.tasks, 'org', [self.task])
        self.tasks.fail_checks.assert_not_awaited()


class PlanTestCase(ProcessTestCase):
    """A ticket waits for production, and Imbi promotes from staging."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.permissions |= {'initiative:promote'}
        async with self.graph.pool.connection() as conn:
            # The claim serves every organization.
            await conn.execute('DELETE FROM tickets.promotions')
        self.url_ = PR.format(uuid.uuid4().int % 10**8)
        self.act_as_user()
        for env in ('staging', 'production'):
            await self.graph.execute(
                'MATCH (o:Organization {{id: {org}}})'
                ' MERGE (e:Environment {{slug: {env}}})'
                '-[:BELONGS_TO]->(o) RETURN e.slug AS slug',
                {'org': self.org, 'env': env},
                ['slug'],
            )
        response = await self.patch(
            'LEADS',
            stages=[
                fact('merged', stage='merge'),
                fact('deployed:staging', stage='staging'),
                fact('deployed:production', stage='production', promote=True),
                finished('verify', roles=['engineer']),
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.lead = await self.ticket('LEADS')
        await self.store.add_link(
            self.org,
            self.lead,
            tickets.Link(self.url_, kind='pull_request'),
            ACTOR,
        )
        self.work_ = work(staging=MERGED)
        self.work_.pull_requests[self.url_] = self.work_.pull_requests.pop(
            PR.format(1)
        )
        self.reason: str | None = None
        # The facts move the ticket to production. The next round plans.
        await self.sweep()

    async def sweep(self) -> None:
        with (
            mock.patch.object(
                initiative_facts,
                '_read',
                mock.AsyncMock(return_value=self.work_),
            ),
            mock.patch.object(
                initiative_promote,
                'check',
                mock.AsyncMock(side_effect=lambda *_: self.reason),
            ),
        ):
            await initiative_facts.reconcile(self.graph, self.store)

    async def promotions(self) -> list[dict[str, typing.Any]]:
        return [
            e['payload']
            for e in await self.events(self.lead)
            if e['type'] == 'stage.promotion'
        ]

    async def as_engine(self) -> None:
        await self.act_as_internal_service(
            'imbi-workflows', ['initiative:promote']
        )
        self.addCleanup(self.act_as_user)

    async def claim(self) -> dict[str, typing.Any] | None:
        await self.as_engine()
        with (
            mock.patch.object(
                initiative_promote,
                'recheck',
                mock.AsyncMock(side_effect=lambda *_: self.reason),
            ),
            mock.patch.object(
                initiative_promote,
                '_recheck_rollback',
                mock.AsyncMock(side_effect=lambda *_: self.reason),
            ),
        ):
            response = await self.client.post('/promotions/claims')
        if response.status_code == 204:
            return None
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def finish(
        self, claim: dict[str, typing.Any], **body: typing.Any
    ) -> int:
        await self.as_engine()
        response = await self.client.post(
            f'/promotions/{claim["id"]}/claims/{claim["claim"]}/result',
            json=body,
        )
        return response.status_code

    async def test_held_then_queued_then_shipped_once(self) -> None:
        self.reason = 'CI fails on aaaaaaa'
        await self.sweep()
        await self.sweep()
        held = await self.promotions()
        self.assertEqual([p['status'] for p in held], ['held'])
        self.assertEqual(held[0]['reason'], self.reason)
        self.assertIsNone(await self.claim())

        self.reason = None
        await self.sweep()
        await self.sweep()
        self.assertEqual(
            [p['status'] for p in await self.promotions()], ['held', 'queued']
        )
        claim = await self.claim()
        assert claim
        self.assertEqual(
            (
                claim['project_id'],
                claim['sha'],
                claim['from_environment'],
                claim['to_environment'],
                claim['attempt'],
            ),
            ('web', SHA, 'staging', 'production', 1),
        )
        # Claimed: nobody else gets it.
        self.assertIsNone(await self.claim())
        resume = datetime.datetime.now(datetime.UTC)
        self.assertEqual(
            await self.finish(
                claim,
                status='running',
                state={'tag': '1.2.0'},
                resume_at=resume.isoformat(),
            ),
            204,
        )
        again = await self.claim()
        assert again
        self.assertEqual(again['state'], {'tag': '1.2.0'})
        # The old claim is closed.
        self.assertEqual(await self.finish(claim, status='succeeded'), 404)
        self.assertEqual(await self.finish(again, status='succeeded'), 204)
        self.assertIsNone(await self.claim())
        # It shipped: the next round queues nothing new.
        await self.sweep()
        self.assertIsNone(await self.claim())

    async def test_held_at_the_claim_then_queued_again(self) -> None:
        await self.sweep()
        self.reason = 'the project is archived'
        self.assertIsNone(await self.claim())
        async with self.graph.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT status, reason FROM tickets.promotions'
            )
            self.assertEqual(
                await cursor.fetchall(), [('held', 'the project is archived')]
            )
        await self.sweep()
        self.assertEqual(
            [p['status'] for p in await self.promotions()], ['queued', 'held']
        )
        self.reason = None
        await self.sweep()
        self.assertEqual(
            [p['status'] for p in await self.promotions()],
            ['queued', 'held', 'queued'],
        )
        claim = await self.claim()
        assert claim
        self.assertEqual(claim['attempt'], 2)

    async def test_shipped_by_the_run_of_the_deployment(self) -> None:
        await self.sweep()
        claim = await self.claim()
        assert claim
        self.assertEqual(
            await self.finish(
                claim,
                status='succeeded',
                output={'deployment_id': 'a1', 'deployment_run_id': 'r1'},
            ),
            204,
        )
        ours = deployment('production', MERGED + HOUR)
        for env, run_id, shipped in (
            ('production', 'r1', True),
            ('production', 'r2', False),
            ('production', None, False),
            # The run vouches only for the environment of the promotion.
            ('staging', 'r1', False),
        ):
            with self.subTest(env=env, run_id=run_id):
                found = ours._replace(
                    event=ours.event.model_copy(
                        update={'external_run_id': run_id}
                    )
                )
                self.assertEqual(
                    await initiative_promote._shipped(  # pyright: ignore[reportPrivateUsage]
                        self.graph, self.org, env, found
                    ),
                    shipped,
                )

    async def test_a_refusal_is_tried_again_later(self) -> None:
        await self.sweep()
        claim = await self.claim()
        assert claim
        self.assertEqual(
            await self.finish(
                claim, status='refused', reason='release_period'
            ),
            204,
        )
        await self.sweep()
        self.assertEqual(
            [p['status'] for p in await self.promotions()],
            ['queued', 'refused'],
        )
        self.assertIsNone(await self.claim())
        async with self.graph.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.promotions SET updated_at = now() - %s',
                (initiative_promote.RETRY_REFUSED,),
            )
        await self.sweep()
        claim = await self.claim()
        assert claim
        self.assertEqual(claim['attempt'], 2)

    async def test_a_failure_is_not_tried_again(self) -> None:
        await self.sweep()
        claim = await self.claim()
        assert claim
        await self.finish(claim, status='failed', reason='deployment_failed')
        async with self.graph.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.promotions SET updated_at = now() - %s',
                (initiative_promote.RETRY_REFUSED,),
            )
        await self.sweep()
        self.assertIsNone(await self.claim())
        self.assertEqual((await self.promotions())[-1]['status'], 'failed')

    async def test_an_initiative_that_only_records(self) -> None:
        response = await self.patch('LEADS', record_only=True)
        self.assertEqual(response.status_code, 200, response.text)
        await self.sweep()
        self.assertIsNone(await self.claim())
        self.assertEqual(await self.promotions(), [])

    async def test_only_imbi_workflows_claims(self) -> None:
        # A person with the permission, such as an administrator.
        response = await self.client.post('/promotions/claims')
        self.assertEqual(response.status_code, 403)
        await self.act_as_internal_service('imbi-workflows', ['project:read'])
        response = await self.client.post('/promotions/claims')
        self.assertEqual(response.status_code, 403)

    async def report(self, **check: typing.Any) -> None:
        await self.store.append_events(
            self.org,
            self.lead,
            [tickets.NewEvent(uuid.uuid4(), 'check.reported', check, ACTOR)],
            None,
        )

    async def claim_status(self, promotion_id: str) -> tuple[str, str]:
        async with self.graph.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT kind, status FROM tickets.promotions WHERE id = %s',
                (promotion_id,),
            )
            row = await cursor.fetchone()
            assert row
            return row[0], row[1]

    async def stage_of(self) -> str | None:
        task = await self.store.get(self.org, self.lead)
        assert task
        return stages.current(task)

    async def test_a_failed_check_holds_the_promotion(self) -> None:
        candidate = initiative_promote.Candidate(
            self.org,
            self.lead,
            'web',
            'staging',
            'production',
            SHA,
            None,
            None,
        )

        async def failed() -> list[str]:
            if candidate.short_id:
                rows = await initiative_promote._holding_checks(  # pyright: ignore[reportPrivateUsage]
                    self.graph, self.org, [self.lead]
                )
                checks = initiative_promote._checks_of(rows, candidate)  # pyright: ignore[reportPrivateUsage]
            else:
                checks = await initiative_promote._promotion_checks(  # pyright: ignore[reportPrivateUsage]
                    self.graph, candidate
                )
            return initiative_promote._holding(checks, candidate)  # pyright: ignore[reportPrivateUsage]

        await self.report(name='error-rate', verdict='fail')
        self.assertEqual(await failed(), ['error-rate'])
        # A new run of it does not hide the failure.
        await self.report(name='error-rate', verdict='pending')
        self.assertEqual(await failed(), ['error-rate'])
        # The latest report of a check counts.
        await self.report(name='error-rate', verdict='pass')
        self.assertEqual(await failed(), [])
        await self.report(name='latency', verdict='fail', sha='b' * 7)
        self.assertEqual(await failed(), [])
        await self.report(name='smoke', verdict='fail', sha=SHA[:7])
        self.assertEqual(await failed(), ['smoke'])
        # The claim has no ticket: the promotions of the ticket find it.
        await self.sweep()
        candidate = dataclasses.replace(candidate, short_id='')
        self.assertEqual(await failed(), ['smoke'])
        await self.report(name='smoke', verdict='pending', sha=SHA[:7])
        self.assertEqual(await failed(), ['smoke'])

    async def test_a_failed_check_after_the_promotion_rolls_back(
        self,
    ) -> None:
        response = await self.patch(
            'LEADS',
            stages=[
                fact('merged', stage='merge'),
                fact('deployed:staging', stage='staging'),
                fact(
                    'deployed:production',
                    stage='production',
                    promote=True,
                    on_failed_check='rollback',
                ),
                finished('verify', roles=['engineer']),
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        await self.sweep()
        claim = await self.claim()
        assert claim
        self.assertEqual(claim['kind'], 'promote')
        self.assertEqual(await self.finish(claim, status='succeeded'), 204)
        # A check of another environment does nothing.
        await self.report(name='error-rate', verdict='fail', environment='qa')
        await self.sweep()
        self.assertEqual(await self.stage_of(), 'production')
        # So does a check of another commit.
        await self.report(
            name='latency',
            verdict='fail',
            sha='b' * 7,
            environment='production',
        )
        await self.sweep()
        self.assertEqual(await self.stage_of(), 'production')
        await self.report(
            name='error-rate',
            verdict='fail',
            value=4.2,
            source='https://grafana.example.com/d/web',
            environment='production',
        )
        await self.sweep()
        await self.sweep()
        events = await self.events(self.lead)
        [failed] = [e for e in events if e['type'] == 'stage.check_failed']
        self.assertEqual(
            (
                failed['payload']['action'],
                failed['payload']['to'],
                failed['payload']['stopped'],
            ),
            ('rollback', 'merge', False),
        )
        self.assertEqual(await self.stage_of(), 'merge')
        note = [e for e in events if e['type'] == 'handed_off'][-1]
        self.assertIn('error-rate = 4.2', note['payload']['note'])
        self.assertIn('Imbi rolls back production', note['payload']['note'])
        rollback = await self.claim()
        assert rollback
        self.assertEqual(
            (
                rollback['kind'],
                rollback['to_environment'],
                rollback['attempt'],
            ),
            ('rollback', 'production', 1),
        )
        # The promotion stays as Imbi shipped it.
        self.assertEqual(
            await self.claim_status(claim['id']), ('promote', 'succeeded')
        )
        self.assertEqual(await self.finish(rollback, status='succeeded'), 204)
        await self.sweep()
        self.assertIsNone(await self.claim())

    async def test_a_check_with_no_result_does_not_send_it_back(self) -> None:
        await self.sweep()
        claim = await self.claim()
        assert claim
        self.assertEqual(await self.finish(claim, status='succeeded'), 204)
        for check in (
            {'verdict': 'pending'},
            {'verdict': 'fail', 'timed_out': True},
        ):
            await self.report(
                name='error-rate', environment='production', **check
            )
            await self.sweep()
            await self.fail_checks([claim['id']], ['error-rate'])
            self.assertEqual(await self.stage_of(), 'production')
            self.assertEqual(await self.check_failed(), [])
        # A harness can write the flag as false: that is a real failure.
        await self.report(
            name='error-rate',
            environment='production',
            verdict='fail',
            timed_out=False,
        )
        await self.sweep()
        self.assertEqual(len(await self.check_failed()), 1)

    async def test_a_check_before_the_success_is_recorded(self) -> None:
        # The check fails while the deploy runs, before imbi-workflows
        # records the success of the promotion.
        await self.sweep()
        claim = await self.claim()
        assert claim
        await self.report(
            name='error-rate', verdict='fail', environment='production'
        )
        self.assertEqual(await self.finish(claim, status='succeeded'), 204)
        await self.sweep()
        self.assertEqual(await self.stage_of(), 'merge')

    async def promotion(self, sha: str) -> str:
        """A promotion that Imbi shipped to production."""
        async with self.graph.pool.connection() as conn:
            cursor = await conn.execute(
                'INSERT INTO tickets.promotions (organization_id,'
                ' project_id, from_environment, to_environment, sha, status)'
                " VALUES (%s, 'web', 'staging', 'production', %s,"
                " 'succeeded') RETURNING id::text",
                (self.org, sha),
            )
            row = await cursor.fetchone()
            assert row
            return str(row[0])

    async def fail_checks(
        self, promotions: list[str], names: list[str]
    ) -> None:
        """Act on failed checks in production, as react does."""
        task = await self.store.get(self.org, self.lead)
        assert task
        # Each failure is after a new deploy to production.
        async with self.graph.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET custom_fields ='
                ' jsonb_set(custom_fields, ARRAY[%s], \'"production"\')'
                ' WHERE organization_id = %s AND short_id = %s',
                (stages.FIELD, self.org, self.lead),
            )
        await self.store.fail_checks(
            self.org,
            self.lead,
            task['initiative_id'],
            {
                'stage': 'production',
                'environment': 'production',
                'action': 'hold',
                'promotions': [
                    {'promotion_id': p, 'project_id': 'web', 'sha': SHA}
                    for p in promotions
                ],
                'checks': [{'name': n, 'verdict': 'fail'} for n in names],
            },
            ACTOR,
        )

    async def check_failed(self) -> list[dict[str, typing.Any]]:
        return [
            e['payload']
            for e in await self.events(self.lead)
            if e['type'] == 'stage.check_failed'
        ]

    async def test_send_backs_stop_after_the_limit(self) -> None:
        task = await self.store.get(self.org, self.lead)
        assert task
        ids = [
            await self.promotion(str(n) * 7)
            for n in range(ticket_store.MAX_AGENT_NOS + 2)
        ]
        await self.report(
            name='error-rate', verdict='fail', environment='production'
        )
        for promotion in ids[: ticket_store.MAX_AGENT_NOS]:
            await self.fail_checks([promotion], ['error-rate'])
            self.assertEqual(await self.stage_of(), 'merge')
        last, passed = ids[ticket_store.MAX_AGENT_NOS :]
        await self.fail_checks([last], ['error-rate'])
        await self.fail_checks([last], ['error-rate'])  # One time each.
        self.assertEqual(
            [p['stopped'] for p in await self.check_failed()],
            [False, False, False, True],
        )
        # The check passes before the lock: nothing changes.
        await self.report(
            name='error-rate', verdict='pass', environment='production'
        )
        await self.fail_checks([passed], ['error-rate'])
        self.assertEqual(len(await self.check_failed()), 4)
        found = await self.store.get(self.org, self.lead)
        assert found
        self.assertEqual(
            (found['status'], found['assignee_kind'], found['assignee']),
            ('needs_review', 'person', task['owner']),
        )

    async def test_a_check_counts_only_for_its_promotion(self) -> None:
        old = await self.promotion('1111111')
        await self.report(
            name='error-rate', verdict='fail', environment='production'
        )
        await self.report(
            name='latency',
            verdict='fail',
            environment='production',
            sha='2222222',
        )
        new = await self.promotion('3333333')  # After both checks.
        await self.fail_checks([new], ['error-rate', 'latency'])
        self.assertEqual(await self.check_failed(), [])
        await self.fail_checks([old, new], ['error-rate', 'latency'])
        [failed] = await self.check_failed()
        self.assertEqual(
            [p['promotion_id'] for p in failed['promotions']], [old]
        )
        self.assertEqual([c['name'] for c in failed['checks']], ['error-rate'])

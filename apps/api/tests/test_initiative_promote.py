"""Tests for the promotions of the stages of processes (ADR 0039)."""

import dataclasses
import datetime
import typing
import unittest
import uuid
from unittest import mock

import pydantic

from apps.api.tests.endpoints.test_initiative_stages import (
    ACTOR,
    ProcessTestCase,
    finished,
)
from apps.api.tests.test_initiative_facts import HOUR, MERGED, PR, fact, stored
from imbi.api import initiative_facts, initiative_promote, tickets
from imbi.api.endpoints import initiatives as initiative_endpoints
from imbi.api.initiative_facts import PullRequest, Work
from imbi.api.tickets import stages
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
        patcher = mock.patch.object(
            initiative_promote,
            '_shipped',
            mock.AsyncMock(side_effect=lambda *_: self.shipped),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        [self.candidate] = initiative_promote.candidates(
            work(staging=MERGED), TASK, 'staging', 'production'
        )

    async def check(self) -> str | None:
        return await initiative_promote.check(
            self.db, self.policy, self.candidate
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


ROW = {
    'id': uuid.uuid4(),
    'claim': uuid.uuid4(),
    'organization_id': 'org',
    'project_id': 'web',
    'from_environment': 'staging',
    'to_environment': 'production',
    'sha': SHA,
    'state': {},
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

    async def test_nothing_in_the_source(self) -> None:
        self.states = []
        self.assertIn(
            'nothing is deployed',
            await initiative_promote.recheck(self.db, ROW),
        )
        self.check.assert_not_awaited()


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
        with mock.patch.object(
            initiative_promote,
            'recheck',
            mock.AsyncMock(side_effect=lambda *_: self.reason),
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

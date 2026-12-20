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
from imbi.api.endpoints import project_deployments
from imbi.api.initiative_facts import PullRequest, Work
from imbi.api.release_promote import service as promote_service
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
    'id': uuid.uuid4(),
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
    """Each check of the Deploybee gate holds the promotion."""

    async def asyncSetUp(self) -> None:
        self.props: dict[str, typing.Any] = {'agent_deployable': True}
        self.types = ['apis']
        self.flags = project_deployments._EnvFlags(  # pyright: ignore[reportPrivateUsage]
            found=True, can_deploy=True, can_promote=True, allow_autonomous=True
        )
        self.blocked: typing.Any = None
        self.promote = 'idle'
        self.ci = 'pass'
        self.policy = models.PromotionPolicy(
            project_types=['apis', 'consumers'], opt_out_fact='agent_deployable'
        )
        self.db = mock.Mock()
        self.db.execute = mock.AsyncMock(
            side_effect=lambda *_: [
                {'props': self.props, 'types': self.types}
            ]
        )
        for name, value in (
            ('_load_env_flags', lambda *_, **__: self.flags),
            ('_open_blockers', lambda *_, **__: self.blocked),
            ('_resolve_ci_status', lambda *_: self.ci),
            ('watcher_capability', lambda *_: (None, None, {})),
        ):
            patcher = mock.patch.object(
                project_deployments,
                name,
                mock.AsyncMock(side_effect=value),
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            promote_service,
            'read_status',
            mock.AsyncMock(
                side_effect=lambda *_: mock.Mock(status=self.promote)
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        [self.candidate] = initiative_promote.candidates(
            work(staging=MERGED), TASK, 'staging', 'production'
        )

    async def check(self) -> str | None:
        return await initiative_promote.check(
            self.db, 'acme', self.policy, self.candidate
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

    async def test_the_environment(self) -> None:
        self.flags = self.flags._replace(allow_autonomous=False)
        self.assertIn('allow_autonomous', await self.check() or '')
        self.flags = self.flags._replace(can_promote=False)
        self.assertIn('does not take promotions', await self.check() or '')

    async def test_a_blocker_a_promotion_in_flight_and_red_ci(self) -> None:
        self.ci = 'fail'
        self.assertIn('CI fails', await self.check() or '')
        self.promote = 'building'
        self.assertIn('building', await self.check() or '')
        self.blocked = ('1.2.0', [mock.Mock(description='Bad migration')])
        self.assertIn('Bad migration', await self.check() or '')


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

    async def sweep(self) -> None:
        with (
            mock.patch.object(
                initiative_facts,
                'read',
                mock.AsyncMock(return_value=self.work_),
            ),
            mock.patch.object(
                initiative_promote,
                'check',
                mock.AsyncMock(side_effect=lambda *_: self.reason),
            ),
        ):
            await initiative_facts.reconcile(self.graph, self.store)
            await initiative_promote.plan(self.graph, self.store)

    async def promotions(self) -> list[dict[str, typing.Any]]:
        return [
            e['payload']
            for e in await self.events(self.lead)
            if e['type'] == 'stage.promotion'
        ]

    async def claim(self) -> dict[str, typing.Any] | None:
        response = await self.client.post('/promotions/claims')
        if response.status_code == 204:
            return None
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def finish(
        self, claim: dict[str, typing.Any], **body: typing.Any
    ) -> int:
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
        self.assertEqual(
            (await self.promotions())[-1]['status'], 'failed'
        )

    async def test_an_initiative_that_only_records(self) -> None:
        response = await self.patch('LEADS', record_only=True)
        self.assertEqual(response.status_code, 200, response.text)
        await self.sweep()
        self.assertIsNone(await self.claim())
        self.assertEqual(await self.promotions(), [])

    async def test_the_claim_needs_the_permission(self) -> None:
        self.permissions -= {'initiative:promote'}
        response = await self.client.post('/promotions/claims')
        self.assertEqual(response.status_code, 403)

"""Tests for the facts that move the tickets of initiatives (ADR 0039)."""

import datetime
import typing
import unittest
import uuid
from unittest import mock

from apps.api.tests import support
from apps.api.tests.endpoints.test_initiative_stages import (
    ACTOR,
    ProcessTestCase,
    decision,
    finished,
)
from imbi.api import initiative_facts, stage_approvals, tickets
from imbi.api.initiative_facts import PullRequest, Work
from imbi.api.tickets import stages
from imbi.common import clickhouse, iggy, models
from imbi.common import deployments as deployment_nodes
from imbi.common.clickhouse import client
from imbi.common.models import CommitRecord, PullRequestRecord

MERGED = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
HOUR = datetime.timedelta(hours=1)
PR = 'https://github.com/acme/web/pull/{}'


def fact(name: str, **extra: typing.Any) -> dict[str, typing.Any]:
    kind, _, env = name.partition(':')
    return {
        'stage': kind.replace('_', '-') + (f'-{env}' if env else ''),
        'exit': 'fact',
        'fact': kind,
        'environment': env or None,
        **extra,
    }


def stored(stage: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {'approver': {'agent': None, 'role': None}, **stage}


class FollowTestCase(unittest.TestCase):
    """``build`` waits for ready pull requests, then come a gate, the
    merge, a second gate, and production."""

    table: typing.ClassVar = [
        stored(s)
        for s in (
            finished('triage'),
            fact('pr_ready'),
            decision('review', role='lead'),
            fact('merged'),
            decision('approve', role='lead'),
            fact('deployed:production'),
        )
    ]
    ready: typing.ClassVar = {'pr_ready': True}
    merged: typing.ClassVar = ready | {'merged': True}
    live: typing.ClassVar = merged | {'deployed:production': True}

    def follow(
        self, stage: str, known: stages.Facts, facts: stages.Facts
    ) -> str | None:
        at = stages.index(self.table, stage)
        to = stages.follow(self.table, at, known, facts)
        names = [*(s['stage'] for s in self.table), 'end']
        return None if to is None else names[to]

    def test_a_fact_moves_the_ticket_one_time(self) -> None:
        self.assertEqual(self.follow('pr-ready', {}, self.ready), 'review')
        # A no sent it back, and the pull request is still ready.
        self.assertIsNone(self.follow('pr-ready', self.ready, self.ready))
        self.assertIsNone(self.follow('pr-ready', self.merged, self.merged))

    def test_a_ready_pull_request_does_not_start_the_work(self) -> None:
        self.assertIsNone(self.follow('triage', {}, self.ready))

    def test_a_ready_pull_request_before_the_first_stage(self) -> None:
        self.table = self.table[1:]
        self.assertEqual(self.follow('none', {}, self.ready), 'review')

    def test_the_stage_shows_the_truth(self) -> None:
        self.assertEqual(self.follow('triage', {}, self.merged), 'approve')
        self.assertEqual(self.follow('review', self.ready, self.live), 'end')

    def test_what_does_not_apply_passes_no_gate(self) -> None:
        facts = self.merged | {'deployed:production': False}
        self.assertEqual(self.follow('merged', self.ready, facts), 'approve')
        self.assertEqual(
            self.follow('deployed-production', self.merged, facts), 'end'
        )

    def test_a_fact_that_starts_to_apply_moves_it(self) -> None:
        facts = self.merged | {'deployed:production': False}
        known = stages.true_keys(facts)
        self.assertEqual(
            self.follow('approve', dict.fromkeys(known, True), self.live),
            'end',
        )

    def test_a_rollback(self) -> None:
        self.table = [*self.table, stored(finished('verify'))]
        self.assertEqual(
            self.follow('verify', self.live, self.merged),
            'deployed-production',
        )
        # A new pull request is not a rollback.
        self.assertIsNone(self.follow('verify', self.live, self.ready))

    def test_an_environment_that_the_work_skips(self) -> None:
        self.table = [
            stored(fact('merged')),
            stored(fact('deployed:staging')),
            stored(fact('deployed:production')),
            stored(finished('verify')),
        ]
        self.assertEqual(self.follow('merged', {}, self.live), 'verify')
        self.assertIsNone(self.follow('verify', self.live, self.live))
        later = self.live | {'deployed:staging': True}
        self.assertIsNone(self.follow('verify', self.live, later))


class FactsTestCase(unittest.TestCase):
    keys = (
        'pr_ready',
        'merged',
        'released',
        'deployed:staging',
        'deployed:production',
    )

    def setUp(self) -> None:
        self.work = Work(
            {
                PR.format(1): self.pr('web'),
                PR.format(2): self.pr('lib'),
                PR.format(3): self.pr('docs'),
                PR.format(4): PullRequest({'web'}, 'draft'),
                PR.format(5): PullRequest({'web'}, 'open'),
                PR.format(6): PullRequest({'web'}, 'closed'),
            },
            environments={'web': {'staging', 'production'}},
            released={'lib': MERGED - HOUR},
            serving={
                ('web', 'staging'): MERGED,
                ('web', 'production'): MERGED - HOUR,
            },
        )

    @staticmethod
    def pr(project: str) -> PullRequest:
        return PullRequest({project}, 'merged', MERGED, MERGED)

    def facts(self, *numbers: int) -> dict[str, bool]:
        urls = [PR.format(n).upper() + '/' for n in numbers]
        return initiative_facts.facts_of(self.work, urls, self.keys)

    def test_the_project_decides_what_shipped_means(self) -> None:
        merged = {'pr_ready': True, 'merged': True}
        # It deploys. Production has an older commit.
        self.assertEqual(
            self.facts(1),
            merged | {'released': False, 'deployed:staging': True},
        )
        # It releases, and not yet.
        self.assertEqual(self.facts(2), merged)
        self.work.released['lib'] = MERGED + HOUR
        self.assertEqual(
            self.facts(2),
            merged
            | {
                'released': True,
                'deployed:staging': False,
                'deployed:production': False,
            },
        )
        # It does neither.
        self.assertEqual(
            self.facts(3),
            merged | dict.fromkeys(self.keys[2:], False),
        )

    def test_a_merge_with_no_known_time_waits(self) -> None:
        self.work.pull_requests[PR.format(7)] = PullRequest({'web'}, 'merged')
        self.work.released['web'] = MERGED
        self.assertEqual(self.facts(7), {'pr_ready': True, 'merged': True})

    def test_every_pull_request_counts(self) -> None:
        self.assertEqual(self.facts(1, 5), {'pr_ready': True})
        self.assertEqual(self.facts(1, 4), {})
        self.assertEqual(self.facts(), {})
        self.assertEqual(self.facts(99, 1), {})
        # Except one that closed with no merge.
        self.assertIn('merged', self.facts(1, 6))
        self.assertEqual(self.facts(6), {})

    def test_a_failed_deployment_of_the_work(self) -> None:
        self.work.failed['web', 'production'] = ('d1', MERGED - HOUR)
        urls = [PR.format(1)]
        self.assertIsNone(
            initiative_facts.failed_of(self.work, urls, 'production')
        )
        self.work.failed['web', 'production'] = ('d2', MERGED)
        failed = initiative_facts.failed_of(self.work, urls, 'production')
        assert failed
        self.assertEqual(failed['deployment_id'], 'd2')
        # The holder knows of it.
        self.assertIsNone(
            initiative_facts.failed_of(self.work, urls, 'production', ['d2'])
        )


class ReconcileTestCase(ProcessTestCase):
    """A process that follows one pull request to production."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.url_ = PR.format(uuid.uuid4().int % 10**8)
        self.work_ = Work({}, environments={'web': {'production'}})
        self.act_as_user()
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            " MERGE (e:Environment {{slug: 'production'}})"
            '-[:BELONGS_TO]->(o) RETURN e.slug AS slug',
            {'org': self.org},
            ['slug'],
        )
        await self.stages(
            fact('pr_ready', stage='build', holder={'agent': 'triage'}),
            decision('review', 'build', role='product-owner'),
            fact('merged', stage='merge'),
            fact('deployed:production', stage='production'),
            finished('verify', roles=['engineer']),
        )
        self.lead = await self.ticket('LEADS')
        await self.store.add_link(
            self.org,
            self.lead,
            tickets.Link(self.url_, kind='pull_request'),
            ACTOR,
        )

    async def stages(
        self, *table: dict[str, typing.Any], **fields: typing.Any
    ) -> None:
        response = await self.patch('LEADS', stages=[*table], **fields)
        self.assertEqual(response.status_code, 200, response.text)

    async def sweep(self, state: typing.Any = None) -> None:
        """Run a round, with the pull request in ``state``."""
        if state:
            self.work_.pull_requests[self.url_] = PullRequest(
                {'web'}, state, MERGED, MERGED
            )
        with mock.patch.object(
            initiative_facts, '_read', mock.AsyncMock(return_value=self.work_)
        ):
            await initiative_facts.reconcile(self.graph, self.store)

    def serve(self, at: datetime.datetime) -> None:
        self.work_.serving['web', 'production'] = at

    async def test_from_build_to_production(self) -> None:
        await self.sweep('draft')
        await self.at(self.lead, 'build', 'queued', self.agent_id)
        # The agent ends before the pull request is ready.
        await self.work(self.lead)
        await self.at(self.lead, 'build', 'open', self.email)
        await self.sweep()
        await self.at(self.lead, 'build', 'open', self.email)
        await self.sweep('open')
        await self.at(self.lead, 'review', 'needs_review', self.member)
        # A no: the same pull request does not finish the stage again.
        await self.decide(self.lead, 'review', 'no', note='Add a test')
        await self.sweep()
        await self.at(self.lead, 'build', 'queued', self.agent_id)
        await self.work(self.lead)
        await self.sweep()
        await self.at(self.lead, 'review', 'needs_review', self.member)
        await self.decide(self.lead, 'review')
        await self.at(self.lead, 'merge', 'open', self.email)
        await self.sweep('merged')
        await self.at(self.lead, 'production', 'open', self.email)
        self.serve(MERGED)
        await self.sweep()
        await self.at(self.lead, 'verify', 'open', self.email)
        # A rollback moves it back, and the next deployment forward.
        self.serve(MERGED - HOUR)
        await self.sweep()
        await self.at(self.lead, 'production', 'open', self.email)
        note = (await self.events(self.lead))[-1]['payload']['note']
        self.assertIn('rollback', note)
        self.serve(MERGED + HOUR)
        await self.sweep()
        await self.at(self.lead, 'verify', 'open', self.email)

    async def test_a_skipped_gate_waits_before_the_end(self) -> None:
        self.serve(MERGED)
        await self.sweep('merged')
        await self.at(self.lead, 'verify', 'open', self.email)
        row = await self.task_row(self.lead)
        self.assertEqual(row['skipped_gates'], ['review'])
        done = {'status': 'closed', 'outcome': 'done_acted'}
        await self.client.post(self.url(f'{self.lead}/status'), json=done)
        await self.at(self.lead, 'review', 'needs_review', self.member)
        # Nothing moves it on but the approver.
        await self.sweep()
        self.refused(
            await self.client.post(self.url(f'{self.lead}/status'), json=done),
            'gate_open',
        )
        await self.decide(self.lead, 'review')
        row = await self.task_row(self.lead)
        self.assertEqual(
            (row['status'], row['outcome']), ('closed', 'done_acted')
        )

    async def test_a_skipped_gate_goes_back_to_a_fact_that_ended(
        self,
    ) -> None:
        self.serve(MERGED)
        await self.sweep('merged')
        done = {'status': 'closed', 'outcome': 'done_acted'}
        await self.client.post(self.url(f'{self.lead}/status'), json=done)
        await self.at(self.lead, 'review', 'needs_review', self.member)
        # The ticket now has a pull request that is not merged.
        await self.sweep('open')
        await self.decide(self.lead, 'review')
        await self.at(self.lead, 'merge', 'open', self.email)

    async def test_a_rollback_before_the_decision_of_a_skipped_gate(
        self,
    ) -> None:
        self.serve(MERGED)
        await self.sweep('merged')
        done = {'status': 'closed', 'outcome': 'done_acted'}
        await self.client.post(self.url(f'{self.lead}/status'), json=done)
        await self.at(self.lead, 'review', 'needs_review', self.member)
        self.serve(MERGED - HOUR)
        await self.sweep()
        row = await self.at(self.lead, 'production', 'open', self.email)
        self.assertEqual(row['skipped_gates'], ['review'])
        self.serve(MERGED)
        await self.sweep()
        row = await self.at(self.lead, 'verify', 'open', self.email)
        self.assertEqual(row['skipped_gates'], ['review'])
        # A gate with no approver does not hold the end.
        await self.stages(
            decision('review'),
            fact('deployed:production', stage='production'),
            finished('verify', roles=['engineer']),
        )
        row = await self.task_row(self.lead)
        self.assertEqual(row['skipped_gates'], [])

    async def test_a_no_at_a_skipped_gate_does_the_work_again(self) -> None:
        self.serve(MERGED)
        await self.sweep('merged')
        await self.client.post(
            self.url(f'{self.lead}/status'),
            json={'status': 'closed', 'outcome': 'done_acted'},
        )
        await self.decide(self.lead, 'review', 'no')
        await self.sweep()
        row = await self.at(self.lead, 'build', 'queued', self.agent_id)
        self.assertEqual(row['skipped_gates'], [])

    async def test_only_a_person_who_can_change_the_process_takes_it_out(
        self,
    ) -> None:
        await self.sweep('merged')
        self.permissions -= {'initiative:process'}
        self.act_as_user()
        response = await self.client.put(
            self.url(f'{self.lead}/initiative'), json={'initiative': None}
        )
        self.refused(response, 'gate_open')

    async def test_a_person_cannot_report_a_fact(self) -> None:
        await self.work(self.lead)
        response = await self.client.post(
            self.url(f'{self.lead}/status'),
            json={'status': 'closed', 'outcome': 'done_acted'},
        )
        self.refused(response, 'stage_refused')

    async def test_a_fact_while_the_agent_works(self) -> None:
        await self.act_as_agent(self.agent_id)
        await self.open_session('s', self.lead)
        self.serve(MERGED)
        await self.stages_as_user(
            fact('pr_ready', stage='build', holder={'agent': 'triage'}),
            fact('merged', stage='merge'),
        )
        await self.sweep('merged')
        await self.at(self.lead, 'merge', 'running', self.agent_id)
        await self.act_as_agent(self.agent_id)
        await self.post('outcome', {'outcome': 'done_acted'}, self.lead)
        row = await self.task_row(self.lead)
        self.assertEqual(row['status'], 'closed')

    async def stages_as_user(self, *table: dict[str, typing.Any]) -> None:
        self.act_as_user()
        await self.stages(*table)

    async def test_a_failed_deployment_is_told_one_time(self) -> None:
        await self.stages(fact('deployed:production', stage='production'))
        self.work_.failed['web', 'production'] = ('d1', MERGED)
        await self.sweep('merged')
        await self.sweep()
        failed = [
            e['payload']['deployment_id']
            for e in await self.events(self.lead)
            if e['type'] == 'stage.deploy_failed'
        ]
        self.assertEqual(failed, ['d1'])
        last = (await self.events(self.lead))[-1]
        self.assertIn('failed', last['payload']['note'])

    async def test_record_only(self) -> None:
        table = [
            fact('pr_ready', stage='build'),
            decision('review', role='product-owner'),
        ]
        await self.stages(*table, record_only=True)
        before = await self.task_row(self.lead)
        await self.sweep('open')
        await self.sweep()
        after = await self.task_row(self.lead)
        for field in ('status', 'assignee', 'agent_id', 'custom_fields'):
            self.assertEqual(before[field], after[field])
        observed = [
            e['payload']
            for e in await self.events(self.lead)
            if e['type'] == 'stage.observed'
        ]
        self.assertEqual(
            observed,
            [
                {
                    'fact': 'pr_ready',
                    'from': 'build',
                    'to': 'review',
                    'gates': [],
                    'record_only': True,
                    'rollback': False,
                    'fallback': False,
                }
            ],
        )
        # Then the facts move what is behind.
        self.act_as_user()
        response = await self.patch('LEADS', record_only=False)
        self.assertEqual(response.status_code, 200, response.text)
        await self.sweep()
        await self.at(self.lead, 'review', 'needs_review', self.member)

    async def test_a_release_moves_a_ticket_past_production(self) -> None:
        # The project only releases: production does not apply to it.
        await self.stages(
            fact('merged', stage='merge'),
            fact('deployed:production', stage='production'),
            finished('verify', roles=['engineer']),
        )
        self.work_.environments = {}
        self.work_.released['web'] = MERGED - HOUR
        await self.sweep('merged')
        await self.at(self.lead, 'production', 'open', self.email)
        self.work_.released['web'] = MERGED + HOUR
        await self.sweep()
        await self.at(self.lead, 'verify', 'open', self.email)

    async def test_only_record_tells_a_move_one_time(self) -> None:
        await self.stages(
            fact('merged', stage='merge'),
            fact('deployed:production', stage='production'),
            finished('verify', roles=['engineer']),
            record_only=True,
        )
        self.work_.environments = {}
        self.work_.released['web'] = MERGED + HOUR
        await self.sweep('merged')
        await self.sweep()
        await self.sweep()
        observed = [
            e['payload']
            for e in await self.events(self.lead)
            if e['type'] == 'stage.observed'
        ]
        self.assertEqual(len(observed), 1, observed)
        self.assertTrue(observed[0]['fallback'])

    async def test_a_failure_is_told_before_the_ticket_moves(self) -> None:
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            " MERGE (e:Environment {{slug: 'staging'}})"
            '-[:BELONGS_TO]->(o) RETURN e.slug AS slug',
            {'org': self.org},
            ['slug'],
        )
        await self.stages(
            fact('deployed:staging', stage='staging'),
            fact('deployed:production', stage='production'),
            finished('verify', roles=['engineer']),
        )
        self.work_.environments['web'] = {'staging', 'production'}
        self.work_.failed['web', 'staging'] = ('d1', MERGED)
        self.serve(MERGED)
        await self.sweep('merged')
        await self.at(self.lead, 'verify', 'open', self.email)
        failed = [
            e['payload']['deployment_id']
            for e in await self.events(self.lead)
            if e['type'] == 'stage.deploy_failed'
        ]
        self.assertEqual(failed, ['d1'])

    async def test_facts_of_other_pull_requests_do_not_count(self) -> None:
        row = await self.task_row(self.lead)
        before = await self.events(self.lead)
        await self.store.observe_facts(
            self.org,
            self.lead,
            row['initiative_id'],
            [],
            {'pr_ready': True, 'merged': True},
            None,
            ACTOR,
        )
        self.assertEqual(await self.events(self.lead), before)

    async def test_the_end_of_only_record_hands_the_ticket_on(self) -> None:
        await self.at(self.lead, 'build', 'queued', self.agent_id)
        table = [
            fact('pr_ready', stage='build'),
            decision('review', role='product-owner'),
        ]
        await self.stages(*table, record_only=True)
        await self.at(self.lead, 'build', 'queued', self.agent_id)
        await self.stages(*table, record_only=False)
        await self.at(self.lead, 'build', 'open', self.email)

    async def test_the_table_is_checked(self) -> None:
        for stage, status in (
            (fact('deployed:moon'), 422),
            (fact('deployed'), 400),
            (fact('merged', environment='production'), 400),
            (finished('a', agent='triage') | {'fact': 'merged'}, 400),
            (fact('merged', holder={'agent': 'triage', 'roles': ['x']}), 400),
        ):
            with self.subTest(stage=stage):
                response = await self.patch('LEADS', stages=[stage])
                self.assertEqual(response.status_code, status, response.text)


class ReadTestCase(ProcessTestCase):
    """The reads from ClickHouse and the graph."""

    async def test_read(self) -> None:
        previous = client.Clickhouse._instance
        client.Clickhouse._instance = None

        async def restore() -> None:
            await clickhouse.aclose()
            client.Clickhouse._instance = previous

        self.addAsyncCleanup(restore)
        await clickhouse.initialize()
        await clickhouse.setup_schema()
        suffix = uuid.uuid4().hex
        sha = suffix + '0' * 8
        await self.graph.execute(
            "MATCH (p:Project {{id: {id}}}) SET p.delivery_mode = 'deployable'"
            ' CREATE (p)-[:DEPLOYED_IN]->'
            "(:Environment {{id: {id}, slug: 'production'}})"
            ' RETURN p.id AS id',
            {'id': self.project_id},
            ['id'],
        )
        url = f'https://github.com/acme/{suffix}/pull/1'
        with support.sink_to_clickhouse():
            await iggy.publish(
                'pull_requests',
                'github',
                [
                    PullRequestRecord(
                        project_id=self.project_id,
                        pr_id='1',
                        pr_number=1,
                        title='PR',
                        url=url,
                        state='closed',
                        author='ada',
                        draft=False,
                        merged=True,
                        created_at=MERGED,
                        updated_at=MERGED,
                        merged_at=MERGED + HOUR,
                        merge_commit_sha=sha,
                        head_sha='f' * 40,
                        recorded_at=MERGED,
                    )
                ],
            )
            await iggy.publish(
                'commits',
                'github',
                [
                    CommitRecord(
                        project_id=self.project_id,
                        sha=sha,
                        short_sha=sha[:7],
                        ref='main',
                        message='x',
                        authored_at=MERGED,
                        committed_at=MERGED,
                        pushed_at=MERGED,
                        recorded_at=MERGED,
                    )
                ],
            )
        node = deployment_nodes.ProjectDeployment(
            self.project_id,
            {'slug': 'production'},
            {'committish': sha[:7]},
            models.DeploymentEvent(status='success', timestamp=MERGED),
            id='d1',
        )
        state = deployment_nodes.EnvironmentReleaseState(
            self.project_id, node.environment, node, node
        )
        with mock.patch.object(
            deployment_nodes,
            'current_and_latest_from_state',
            mock.AsyncMock(return_value=[state]),
        ):
            work = await initiative_facts._read(
                self.graph, self.org, {url.upper(), f'{url}0'}, {'deployed:x'}
            )
        self.assertEqual(
            initiative_facts.facts_of(
                work, [url], ['merged', 'deployed:production']
            ),
            {'merged': True, 'deployed:production': True},
        )
        self.assertEqual(work.pull_requests[url].commit_at, MERGED)
        self.assertEqual(
            await stage_approvals.approved_commits([url.upper()]),
            {url: 'f' * 40},
        )
        # The same project, when it releases and does not deploy.
        await self.graph.execute(
            "MATCH (p:Project {{id: {id}}}) SET p.delivery_mode = 'releasable'"
            ' CREATE (p)-[:HAS_RELEASE]->(:Release {{id: {id}, tag: {tag},'
            ' created_at: {at}}}) RETURN p.id AS id',
            {
                'id': self.project_id,
                'tag': '1.0.0',
                'at': (MERGED + 2 * HOUR).isoformat(),
            },
            ['id'],
        )
        work = await initiative_facts._read(
            self.graph, self.org, {url}, {'released'}
        )
        self.assertEqual(
            initiative_facts.facts_of(work, [url], ['released']),
            {'released': True},
        )

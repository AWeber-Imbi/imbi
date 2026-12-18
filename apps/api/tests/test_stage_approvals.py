"""Tests for the gates that refuse a deployment or a release (ADR 0039)."""

import datetime
import typing
from unittest import mock

import fastapi

from apps.api.tests.endpoints.test_initiative_stages import (
    ACTOR,
    ProcessTestCase,
    decision,
    finished,
)
from apps.api.tests.test_initiative_facts import HOUR, MERGED, PR, fact
from imbi.api import (
    initiative_facts,
    release_periods,
    stage_approvals,
    tickets,
)
from imbi.common import clickhouse, models
from imbi.common import deployments as deployment_nodes
from imbi.common.auth import core

OLD, NEW, MERGE = 'a' * 40, 'b' * 40, 'c' * 40
TARGET = 'd' * 40
LIVE = '1' * 40


class ApprovalTestCase(ProcessTestCase):
    """``review`` is before the merge, and ``approve`` before production.
    The pull request is merged, and production does not have it."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tickets.register_commit_reader(stage_approvals.approved_commits)
        self.addCleanup(tickets.register_commit_reader, None)
        await self.graph.execute(
            'MATCH (p:Project {{id: {id}}}), (o:Organization {{id: {org}}})'
            ' CREATE (p)-[:DEPLOYED_IN]->(:Environment {{id: {id}, slug:'
            " 'production'}})-[:BELONGS_TO]->(o) RETURN p.id AS id",
            {'id': self.project_id, 'org': self.org},
            ['id'],
        )
        self.table = [
            decision('review', role='product-owner'),
            fact('merged', stage='merge'),
            decision('approve', role='product-owner'),
            fact('deployed:production', stage='production'),
            finished('verify', roles=['engineer']),
        ]
        await self.stages(*self.table)
        self.lead = await self.ticket('LEADS')
        self.pr: dict[str, typing.Any] = {
            'link': PR.format(1),
            'project_id': self.project_id,
            'state': 'closed',
            'draft': False,
            'merged': True,
            'merged_at': MERGED,
            'sha': MERGE,
            'head_sha': NEW,
            'head_ref': 'fix',
        }
        await self.store.add_link(
            self.org,
            self.lead,
            tickets.Link(PR.format(1), kind='pull_request'),
            ACTOR,
        )
        self.times = {
            MERGE: MERGED,
            TARGET: MERGED + HOUR,
            LIVE: MERGED - HOUR,
        }
        self.sha: str | None = TARGET
        self.branch = 'main'
        self.live = LIVE
        self.repositories: set[str] = set()

        async def query(
            *_: object, **__: object
        ) -> list[dict[str, typing.Any]]:
            return [{'ref': self.branch}]

        async def pull_requests(
            *_: object,
        ) -> list[dict[str, typing.Any]]:
            return [dict(self.pr)] if self.pr else []

        async def repositories(*_: object) -> set[str]:
            return self.repositories

        async def times(
            _: list[str], shas: set[str]
        ) -> dict[str, datetime.datetime]:
            return {s: self.times[s] for s in shas if s in self.times}

        async def one_commit(*_: object) -> str | None:
            return self.sha

        async def states(*_: object) -> list[object]:
            node = deployment_nodes.ProjectDeployment(
                self.project_id,
                {'slug': 'production'},
                {'committish': self.live},
                models.DeploymentEvent(status='success', timestamp=MERGED),
                id='d1',
            )
            return [
                deployment_nodes.EnvironmentReleaseState(
                    self.project_id, node.environment, node, node
                )
            ]

        for target, name, fake in (
            (clickhouse, 'query', query),
            (initiative_facts, 'commit_times', times),
            (initiative_facts, 'pull_requests', pull_requests),
            (initiative_facts, 'repositories', repositories),
            (release_periods, 'one_commit', one_commit),
            (deployment_nodes, 'current_and_latest_from_state', states),
        ):
            patcher = mock.patch.object(target, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def check(
        self, environment: str | None = 'production', **kwargs: typing.Any
    ) -> str | None:
        return await stage_approvals.assert_approved(
            self.graph, self.project_id, environment, ['main'], **kwargs
        )

    async def refuses(self, *expected: str, **kwargs: typing.Any) -> None:
        with self.assertRaises(fastapi.HTTPException) as caught:
            await self.check(**kwargs)
        self.assertEqual(caught.exception.status_code, 409)
        detail = typing.cast('dict[str, typing.Any]', caught.exception.detail)
        self.assertEqual(detail['error'], 'stage_approval_required')
        self.assertEqual(
            [a['stage'] for a in detail['approvals']], [*expected]
        )

    async def stages(
        self, *table: dict[str, typing.Any], **fields: typing.Any
    ) -> None:
        self.act_as_user()
        response = await self.patch('LEADS', stages=[*table], **fields)
        self.assertEqual(response.status_code, 200, response.text)

    async def approve(self) -> None:
        await self.decide(self.lead, 'review')
        self.act_as_user()
        await self.patch_stage('approve')
        await self.decide(self.lead, 'approve')
        self.act_as_user()

    async def patch_stage(self, stage: str) -> None:
        response = await self.client.patch(
            self.url(self.lead), json={'custom_fields': {'stage': stage}}
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_an_unread_pull_request_of_the_project_waits(self) -> None:
        self.pr = {}
        self.assertIsNone(await self.check())  # Another repository.
        self.repositories = {PR.format(1).lower().rsplit('/pull/', 1)[0]}
        await self.refuses('approve')
        self.sha = self.live  # A deployment of what is there now.
        self.assertEqual(await self.check(), LIVE)
        self.sha = TARGET
        await self.approve()
        await self.refuses('approve')  # Imbi cannot check what it ships.
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.ticket_links'
                " SET added_at = now() - '2h'::interval"
            )
        self.assertIsNone(await self.check())  # It never synced.

    async def test_each_gate_needs_its_approval(self) -> None:
        await self.refuses('review', 'approve')
        await self.decide(self.lead, 'review')
        self.act_as_user()
        await self.refuses('approve')
        await self.patch_stage('approve')
        await self.refuses('approve')
        await self.decide(self.lead, 'approve')
        self.assertEqual(await self.check(), TARGET)

    async def test_an_approval_is_for_one_commit(self) -> None:
        self.pr['head_sha'] = OLD
        await self.approve()
        self.assertEqual(await self.check(), TARGET)
        self.pr['head_sha'] = NEW
        await self.refuses('review', 'approve')

    async def test_an_open_pull_request_with_no_known_commit(self) -> None:
        self.pr |= {'state': 'open', 'merged': False, 'head_sha': ''}
        await self.approve()
        self.sha = None
        await self.refuses('review', 'approve')

    async def test_a_ticket_that_goes_back_waits_again(self) -> None:
        await self.approve()
        await self.patch_stage('approve')
        await self.refuses('approve')

    async def test_a_no_stays_after_the_ticket_closes(self) -> None:
        await self.decide(self.lead, 'review', 'no')
        row = await self.task_row(self.lead)
        self.assertEqual(row['status'], 'closed')
        await self.refuses('review', 'approve')

    async def test_what_is_there_has_no_gate(self) -> None:
        self.live = TARGET
        self.assertEqual(await self.check(), TARGET)
        # A rollback to a commit from before the merge.
        self.live, self.sha = TARGET, LIVE
        self.assertEqual(await self.check(), LIVE)

    async def test_a_commit_from_before_the_merge(self) -> None:
        self.times[TARGET] = MERGED - HOUR / 2
        self.assertEqual(await self.check(), TARGET)

    async def test_an_unknown_commit_is_refused(self) -> None:
        self.sha = None
        await self.refuses('review', 'approve')

    async def test_a_commit_of_an_open_pull_request(self) -> None:
        self.pr |= {'state': 'open', 'merged': False}
        self.assertEqual(await self.check(), TARGET)
        self.branch = 'fix'
        await self.refuses('review', 'approve')
        self.branch, self.sha = 'main', NEW
        await self.refuses('review', 'approve')

    async def test_an_approval_of_an_open_pull_request(self) -> None:
        self.pr |= {'state': 'open', 'merged': False}
        self.branch = 'fix'
        await self.approve()
        # The branch has a newer commit than the approved one.
        await self.refuses('review', 'approve')
        self.sha = NEW
        self.assertEqual(await self.check(), NEW)
        # Imbi does not know the commit, and its head commit is old.
        self.sha, self.branch = OLD, ''
        await self.refuses('review', 'approve')
        # A build made a commit that Imbi does not know, from main.
        self.assertEqual(await self.check(built=True), OLD)

    async def test_a_promotion_that_releases(self) -> None:
        await self.stages(
            decision('review', role='product-owner'),
            fact('released', stage='release'),
        )
        self.assertIsNone(await self.check())
        await self.refuses('review', new_tag='1.0.0')

    async def test_an_agent_records_nothing_before_the_approval(self) -> None:
        for token, refused in (
            ('Bearer agent', True),
            ('Bearer person', False),
        ):
            # A query parameter cannot choose the environment.
            request = mock.Mock(
                headers={'authorization': token},
                path_params={'env_slug': 'production'},
                query_params={'env_slug': 'bogus'},
            )
            with (
                self.subTest(token=token),
                mock.patch.object(
                    core, 'is_agent_api_token', lambda t: t == 'agent'
                ),
            ):
                call = stage_approvals.agent_record(
                    request, self.project_id, self.graph
                )
                if refused:
                    self.sha = None
                    with self.assertRaises(fastapi.HTTPException):
                        await call
                else:
                    await call

    async def test_a_merge_with_no_known_time_ships(self) -> None:
        del self.times[MERGE]
        self.pr['merged_at'] = None
        await self.refuses('review', 'approve')

    async def test_an_agent_release_record_checks_the_release(self) -> None:
        request = mock.Mock(
            headers={'authorization': 'Bearer agent'},
            path_params={},
            query_params={'env_slug': 'bogus'},
        )
        with (
            mock.patch.object(core, 'is_agent_api_token', lambda _: True),
            mock.patch.object(
                stage_approvals, 'assert_approved', mock.AsyncMock()
            ) as gate,
        ):
            await stage_approvals.agent_record(
                request, self.project_id, self.graph
            )
        gate.assert_awaited_once_with(self.graph, self.project_id, None, [])

    async def test_git_tells_what_ships(self) -> None:
        # Git, not the times of the commits: TARGET has a date from
        # before the merge, but it has the merge.
        self.times[TARGET] = MERGED - HOUR / 2
        has = {(TARGET, MERGE)}

        async def contains(head: str, commit: str) -> bool:
            return (head, commit) in has

        await self.refuses('review', 'approve', contains=contains)
        # The environment has it already.
        has.add((LIVE, MERGE))
        self.assertEqual(await self.check(contains=contains), TARGET)
        # A failed compare ships it.
        has.discard((LIVE, MERGE))

        async def fails(head: str, commit: str) -> bool:
            raise RuntimeError

        await self.refuses('review', 'approve', contains=fails)

    async def test_git_finds_an_open_pull_request_on_a_branch(self) -> None:
        self.pr |= {'state': 'open', 'merged': False, 'head_sha': NEW}

        async def contains(head: str, commit: str) -> bool:
            return (head, commit) == (TARGET, NEW)

        await self.refuses('review', 'approve', contains=contains)
        # After a force push, the old head is not in the branch.
        self.branch = 'fix'

        async def never(head: str, commit: str) -> bool:
            return False

        await self.refuses('review', 'approve', contains=never)

    async def test_the_gate_names_the_environment(self) -> None:
        self.assertIsNone(await self.check('staging'))

    async def test_a_release(self) -> None:
        # The project deploys, so its release is not its deployment.
        self.assertIsNone(await self.check(None))
        await self.stages(
            decision('review', role='product-owner'),
            fact('released', stage='release'),
        )
        await self.refuses('review', environment=None)

    async def test_a_refused_build_is_no_baseline(self) -> None:
        await self.graph.execute(
            'MATCH (p:Project {{id: {project_id}}})'
            ' CREATE (p)-[:HAS_RELEASE]->(:Release {{id: {id},'
            " tag: 'v1', committish: 'abc', created_at: 'now'}})",
            {'project_id': self.project_id, 'id': 'r1'},
            [],
        )
        await self.stages(
            decision('review', role='product-owner'),
            fact('released', stage='release'),
        )
        await self.refuses('review', environment=None, release_id='r1')
        found = await self.graph.execute(
            stage_approvals._RELEASES,
            {'project_id': self.project_id, 'tag': 'v2'},
            ['committish'],
        )
        self.assertEqual(found, [])

    async def test_record_only_refuses_nothing(self) -> None:
        await self.stages(*self.table, record_only=True)
        self.assertIsNone(await self.check())

    async def test_an_override_counts(self) -> None:
        for stage in ('review', 'approve'):
            self.act_as_user()
            if stage == 'approve':
                await self.patch_stage(stage)
            response = await self.client.post(
                self.url(f'{self.lead}/override'),
                json={'stage': stage, 'reason': 'Outage'},
            )
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(await self.check(), TARGET)

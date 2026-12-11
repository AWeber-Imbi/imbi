"""Tests for the To do list (``GET …/tickets/todo``)."""

import datetime
import typing
from unittest import mock

from apps.api.tests.endpoints import test_agent_tasks
from imbi.api import tickets
from imbi.api.endpoints import projects, ticket_todo
from imbi.common import models

PR_URL = 'https://github.com/octo/demo/pull/7'


class TicketTodoTests(test_agent_tasks.AgentTaskTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.make_agent()
        self.agent = tickets.Actor('agent', 'triage', 'harness')
        # No ClickHouse here: the PR states come from this map.
        self.prs: dict[str, ticket_todo.TodoPullRequest] = {}

        async def pull_requests(
            _db: object,
            _org_slug: str,
            urls: list[str],
            _envs: list[dict[str, typing.Any]],
        ) -> dict[str, ticket_todo.TodoPullRequest]:
            return {
                u: self.prs.get(u)
                or ticket_todo.TodoPullRequest(url=u, state='unknown')
                for u in urls
            }

        patcher = mock.patch.object(
            ticket_todo, '_pull_requests', new=pull_requests
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def todo(self) -> dict[str, typing.Any]:
        response = await self.client.get(self.url('todo'))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def sql(self, query: str, *params: object) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(query, params)  # type: ignore[arg-type]

    async def age(self, short_id: str, hours: float) -> None:
        """Make the ticket ``hours`` old."""
        await self.sql(
            'UPDATE tickets.tickets SET created_at = NOW() - make_interval('
            'secs => %s) WHERE organization_id = %s AND short_id = %s',
            hours * 3600,
            self.org,
            short_id,
        )

    async def test_pull_requests_of_descendants(self) -> None:
        await self.create_task()  # T-1: the parent
        await self.create_task()  # T-2: its child
        await self.sql(
            'UPDATE tickets.tickets SET parent_id = (SELECT id FROM'
            " tickets.tickets WHERE organization_id = %s AND short_id = 'T-1')"
            " WHERE organization_id = %s AND short_id = 'T-2'",
            self.org,
            self.org,
        )
        other = PR_URL.replace('/7', '/8')
        for short_id, url in (
            ('T-2', PR_URL),
            ('T-2', other),
            ('T-1', other + '/'),
        ):
            await self.store.add_link(
                self.org,
                short_id,
                tickets.Link(url=url, kind='pull_request'),
                self.agent,
            )
        rows = {
            row['short_id']: row['pr_urls']
            for row in await self.store.todo(self.org, self.email)
        }
        # The child's pull requests too, each exact URL once: the pull
        # request lookup matches exact URLs.
        self.assertEqual(rows['T-1'], [PR_URL, other, other + '/'])
        self.assertEqual(rows['T-2'], [PR_URL, other])

    async def test_each_stage(self) -> None:
        await self.create_task()  # T-1: answer
        await self.store.open_request(
            self.org,
            'T-1',
            tickets.NewRequest(
                kind='feedback',
                title='Which branch?',
                why=None,
                options=None,
                artifacts=None,
                artifact_digests=None,
                expires_at=None,
                session_id=None,
            ),
            self.agent,
        )
        await self.create_task()  # T-2: review
        await self.store.set_outcome(
            self.org, 'T-2', 'done_acted', 'done', self.agent
        )
        await self.create_task()  # T-3: ship
        await self.store.add_link(
            self.org,
            'T-3',
            tickets.Link(url=PR_URL, kind='pull_request'),
            self.agent,
        )
        merged_at = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            hours=30
        )
        self.prs[PR_URL] = ticket_todo.TodoPullRequest(
            url=PR_URL, state='merged', merged_at=merged_at, unshipped=True
        )
        await self.create_task()  # T-4: go / no-go
        await self.without_review()
        await self.create_task()  # T-5 fails ...
        await self.store.set_outcome(
            self.org, 'T-5', 'failed_external', 'down', self.agent
        )
        # ... and holds T-6: held.
        await self.create_task(requires=[{'short_id': 'T-5', 'gates': True}])
        await self.create_task()  # T-7: ranked, so not waiting
        await self.sql(
            'UPDATE tickets.tickets SET backlog_rank = 1'
            " WHERE organization_id = %s AND short_id = 'T-7'",
            self.org,
        )
        await self.create_task()  # T-8: someone else's
        await self.sql(
            "UPDATE tickets.tickets SET owner = 'x@example.com'"
            " WHERE organization_id = %s AND short_id = 'T-8'",
            self.org,
        )
        response = await self.client.post(  # T-9: person go / no-go
            self.url(),
            json={
                'assignee_kind': 'person',
                'assignee': self.email,
                'title': 'Rotate',
                'description': 'Rotate the key.',
            },
        )
        self.assertEqual(response.status_code, 201, response.text)

        body = await self.todo()
        self.assertEqual(
            body['targets'],
            {'answer': 4, 'review': 24, 'ship': 24, 'go_no_go': 168},
        )
        stages = {t['short_id']: t['stage'] for t in body['tickets']}
        self.assertEqual(
            stages,
            {
                'T-1': 'answer',
                'T-2': 'review',
                'T-3': 'ship',
                'T-4': 'go_no_go',
                'T-6': 'held',
                'T-9': 'go_no_go',
            },
        )
        rows = {t['short_id']: t for t in body['tickets']}
        self.assertEqual(rows['T-1']['request_title'], 'Which branch?')
        self.assertEqual(rows['T-1']['target_hours'], 4)
        # T-5 is closed; T-6 depends on it but T-5 has no open
        # dependents to count, and the review clock is the event time.
        self.assertEqual(rows['T-2']['dependents'], 0)
        self.assertEqual(rows['T-3']['pull_requests'][0]['state'], 'merged')
        self.assertGreater(rows['T-3']['waited_hours'], 29.9)
        self.assertIsNone(rows['T-6']['score'])
        # Held follows every scored stage.
        self.assertEqual(body['tickets'][-1]['short_id'], 'T-6')

    async def test_person_ticket_set_to_needs_review(self) -> None:
        """A person ticket that moves to ``needs_review`` is in the
        ``review`` stage, its clock at the move."""
        response = await self.client.post(
            self.url(),
            json={
                'assignee_kind': 'person',
                'assignee': self.email,
                'title': 'Rotate',
                'description': 'Rotate the key.',
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        short_id = response.json()['short_id']
        await self.age(short_id, 48)
        response = await self.client.post(
            self.url(f'{short_id}/status'), json={'status': 'in_progress'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.todo())['tickets'], [])
        moved = datetime.datetime.now(datetime.UTC)
        response = await self.client.post(
            self.url(f'{short_id}/status'), json={'status': 'needs_review'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        [row] = (await self.todo())['tickets']
        self.assertEqual(row['stage'], 'review')
        since = datetime.datetime.fromisoformat(row['since'])
        self.assertGreaterEqual(since, moved - datetime.timedelta(seconds=5))

    async def test_order_puts_urgent_then_blocking_first(self) -> None:
        await self.create_task()  # T-1: plain, 100h
        await self.create_task()  # T-2: blocks T-4, 60h
        await self.create_task(priority='urgent')  # T-3: urgent, new
        await self.create_task(requires=[{'short_id': 'T-2'}])  # T-4
        await self.age('T-1', 100)
        await self.age('T-2', 60)
        body = await self.todo()
        self.assertEqual(
            [t['short_id'] for t in body['tickets']],
            ['T-3', 'T-2', 'T-1', 'T-4'],
        )
        rows = {t['short_id']: t for t in body['tickets']}
        self.assertEqual(rows['T-2']['dependents'], 1)
        # 60h of 168h, doubled for the dependent.
        self.assertAlmostEqual(rows['T-2']['score'], 60 / 168 * 2, places=2)

    async def test_stage_targets_come_from_the_org(self) -> None:
        self.permissions |= {'organization:read', 'organization:update'}
        response = await self.client.patch(
            f'/organizations/{self.org}',
            json=[
                {
                    'op': 'replace',
                    'path': '/stage_targets/go_no_go',
                    'value': 10,
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['stage_targets']['go_no_go'], 10)
        await self.create_task()
        await self.age('T-1', 20)
        body = await self.todo()
        self.assertEqual(body['targets']['go_no_go'], 10)
        self.assertAlmostEqual(body['tickets'][0]['score'], 2.0, places=2)
        response = await self.client.get(f'/organizations/{self.org}')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['stage_targets']['go_no_go'], 10)

    async def test_parked_ticket_leaves_go_no_go(self) -> None:
        await self.create_task()
        park = await self.client.patch(
            self.url('T-1'), json={'labels': ['infra', 'Parked']}
        )
        self.assertEqual(park.status_code, 200, park.text)
        self.assertEqual((await self.todo())['tickets'], [])
        unpark = await self.client.patch(
            self.url('T-1'), json={'labels': ['infra']}
        )
        self.assertEqual(unpark.status_code, 200, unpark.text)
        self.assertEqual(
            [t['stage'] for t in (await self.todo())['tickets']],
            ['go_no_go'],
        )

    async def test_service_account_has_none(self) -> None:
        await self.act_as_service_account(member=True)
        self.assertEqual((await self.todo())['tickets'], [])

    async def test_release_version_and_track(self) -> None:
        await self.create_task()  # T-1: ship
        await self.store.associate_project(
            self.org, 'T-1', 'p1', 'demo', self.agent
        )
        await self.store.add_link(
            self.org,
            'T-1',
            tickets.Link(url=PR_URL, kind='pull_request'),
            self.agent,
        )
        now = datetime.datetime.now(datetime.UTC)
        self.prs[PR_URL] = ticket_todo.TodoPullRequest(
            url=PR_URL,
            state='merged',
            merged_at=now - datetime.timedelta(days=3),
            unshipped=True,
            project_id='p1',
        )
        releases = {
            'p1': [
                (now - datetime.timedelta(days=5), 'v1.0.0'),
                (now - datetime.timedelta(days=2), 'v1.1.0'),
                (now - datetime.timedelta(days=1), 'v1.2.0'),
            ]
        }
        envs = [
            {'slug': 'testing', 'name': 'Testing', 'sort_order': 1},
            {'slug': 'staging', 'name': 'Staging', 'sort_order': 2},
            {'slug': 'production', 'name': 'Prod', 'sort_order': 3},
        ]

        def running(tag: str) -> projects.ReleaseInfo:
            return projects.ReleaseInfo(
                tag=tag, committish='abc1234', deployed_at=now
            )

        current = projects.CurrentReleaseState(
            current={
                'p1': {
                    'testing': running('v1.2.0'),
                    'staging': running('v1.1.0'),
                    'production': running('v1.0.0'),
                }
            },
            latest={},
        )
        with (
            mock.patch.object(
                ticket_todo,
                '_releases',
                new=mock.AsyncMock(return_value=releases),
            ),
            mock.patch.object(
                ticket_todo,
                '_org_settings',
                new=mock.AsyncMock(return_value=(models.StageTargets(), envs)),
            ),
            mock.patch.object(
                projects,
                '_fetch_current_releases',
                new=mock.AsyncMock(return_value=current),
            ),
        ):
            body = await self.todo()
        (ticket,) = body['tickets']
        self.assertEqual(
            ticket['pull_requests'][0]['release_version'], 'v1.1.0'
        )
        self.assertEqual(
            {e['slug']: e['has_change'] for e in ticket['track']},
            {'testing': True, 'staging': True, 'production': False},
        )

    def test_release_rule(self) -> None:
        now = datetime.datetime.now(datetime.UTC)
        releases = [(now, 'v1'), (now + datetime.timedelta(hours=1), 'v2')]
        self.assertEqual(ticket_todo._release_index(releases, now), 0)
        self.assertIsNone(
            ticket_todo._release_index(
                releases, now + datetime.timedelta(hours=2)
            )
        )
        self.assertEqual(ticket_todo._needed_release([0, 1]), 1)
        self.assertIsNone(ticket_todo._needed_release([0, None]))
        self.assertIsNone(ticket_todo._needed_release([]))

    async def test_releases_from_the_graph(self) -> None:
        now = datetime.datetime.now(datetime.UTC)
        await self.graph.execute(
            """
            MATCH (p:Project {{id: {project}}})
            CREATE (p)-[:HAS_RELEASE]->(:Release {{tag: 'v2',
                    committish: 'bbbbbbb', created_at: {late}}})
            CREATE (p)-[:HAS_RELEASE]->(:Release {{tag: 'v1',
                    committish: 'aaaaaaa', created_at: {early}}})
            CREATE (p)-[:HAS_RELEASE]->(:Release {{
                    committish: 'ccccccc', created_at: {late}}})
            RETURN p.id AS id
            """,
            {
                'project': self.project_id,
                'early': (now - datetime.timedelta(days=1)).isoformat(),
                'late': now.isoformat(),
            },
            ['id'],
        )
        found = await ticket_todo._releases(
            self.graph, self.org, [self.project_id]
        )
        self.assertEqual(
            [tag for _, tag in found[self.project_id]], ['v1', 'v2']
        )
        # Another org sees none.
        self.assertEqual(
            await ticket_todo._releases(
                self.graph, self.other_org, [self.project_id]
            ),
            {},
        )

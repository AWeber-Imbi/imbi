"""Tests for the approval of each deploy to an environment (J24)."""

from unittest import mock

import fastapi

from apps.api.tests.endpoints.test_initiative_stages import ProcessTestCase
from imbi.api import deploy_approvals, release_periods
from imbi.api.auth import permissions
from imbi.api.endpoints import environments
from imbi.common import graph, models

SHA = 'e' * 40


class DeployApprovalTestCase(ProcessTestCase):
    """``production`` needs an approval of the team ``ops``, and the user
    is a member of it."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}})'
            ' CREATE (:Environment {{id: {org}, slug: {slug},'
            ' name: {slug},'
            " approval_team: 'ops'}})-[:BELONGS_TO]->(o)"
            " CREATE (:Team {{id: 'ops', slug: 'ops', name: 'Ops'}})"
            '-[:BELONGS_TO]->(o)'
            " CREATE (:Team {{id: 'security', slug: 'security',"
            " name: 'Security'}})-[:BELONGS_TO]->(o) RETURN o.id AS id",
            {'org': self.org, 'slug': 'production'},
            ['id'],
        )
        await self.graph.execute(
            "MATCH (u:User {{email: {email}}}), (t:Team {{id: 'ops'}})"
            ' CREATE (u)-[:MEMBER_OF]->(t) RETURN t.id AS id',
            {'email': self.email},
            ['id'],
        )
        await deploy_approvals.stamp_join_times(self.graph)
        for name in ('resolve_sha', 'one_commit'):
            patcher = mock.patch.object(
                release_periods, name, mock.AsyncMock(return_value=SHA)
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        self.permissions |= {'project:read', 'environment:update'}
        (self.account,) = await self.service_accounts(self.agent_id)
        self.act_as_user()

    def as_account(self, *granted: str) -> None:
        """A service account with ``granted``, so only the rule of a
        person can refuse it."""

        async def account() -> permissions.AuthContext:
            return permissions.AuthContext(
                service_account=models.ServiceAccount(
                    id=self.account['id'],
                    slug=self.account['slug'],
                    display_name='Agent',
                ),
                auth_method='client_credentials',
                permissions=set(granted),
            )

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            account
        )

    def approvals_url(self) -> str:
        return (
            f'/organizations/{self.org}/projects/{self.project_id}'
            '/deploy-approvals'
        )

    async def check(self, environment: str = 'production') -> str | None:
        return await deploy_approvals.assert_approved(
            self.graph, self.org, self.project_id, environment, [SHA]
        )

    async def approve(self, **body: object) -> int:
        response = await self.client.post(
            self.approvals_url(),
            json={'environment': 'production', 'committish': SHA} | body,
        )
        return response.status_code

    async def test_a_member_approves_the_deploy(self) -> None:
        with self.assertRaises(fastapi.HTTPException) as caught:
            await self.check()
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(
            caught.exception.detail['error'],  # type: ignore[index]
            deploy_approvals.ERROR,
        )
        self.assertEqual(await self.approve(), 201)
        self.assertEqual(await self.check(), SHA)
        response = await self.client.get(self.approvals_url())
        self.assertEqual(response.json()[0]['override'], False)

    async def test_the_team_time_is_from_the_database(self) -> None:
        url = f'/organizations/{self.org}/environments/production'
        before = await deploy_approvals.database_now(self.graph)
        response = await self.client.patch(
            url,
            json=[
                {
                    'op': 'replace',
                    'path': '/approval_team',
                    'value': 'security',
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        team = await deploy_approvals.team_of(
            self.graph, self.org, 'production'
        )
        self.assertIsNotNone(team)
        self.assertGreaterEqual(team.since, before)  # type: ignore[union-attr]
        self.assertLessEqual(
            team.since,  # type: ignore[union-attr]
            await deploy_approvals.database_now(self.graph),
        )

    async def test_a_new_team_needs_a_new_approval(self) -> None:
        self.assertEqual(await self.approve(), 201)
        await self.graph.execute(
            "MATCH (e:Environment {{slug: 'production'}})"
            " SET e.approval_team = 'security' RETURN e.slug AS slug",
            {},
            ['slug'],
        )
        with self.assertRaises(fastapi.HTTPException):
            await self.check()

    async def test_a_build_adds_one_commit(self) -> None:
        self.assertEqual(await self.approve(), 201)
        built = 'f' * 40

        async def ship(ahead: int) -> None:
            await deploy_approvals.assert_build_can_ship(
                self.graph,
                self.org,
                self.project_id,
                'production',
                approved=SHA,
                tagged_sha=built,
                compare=mock.AsyncMock(
                    return_value=mock.Mock(ahead=ahead, behind=0)
                ),
            )

        await ship(1)
        with self.assertRaises(fastapi.HTTPException):
            await ship(2)

    async def test_an_environment_with_no_team_needs_nothing(self) -> None:
        self.assertIsNone(await self.check('staging'))
        self.assertEqual(await self.approve(environment='staging'), 400)

    async def test_others_need_an_override_with_a_reason(self) -> None:
        await self.graph.execute(
            'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->'
            "(:Team {{id: 'ops'}}) DELETE m RETURN 1 AS one",
            {'email': self.email},
            ['one'],
        )
        self.permissions -= {'initiative:override'}
        self.assertEqual(await self.approve(reason='Hotfix'), 403)
        self.permissions |= {'initiative:override'}
        self.assertEqual(await self.approve(), 403)
        self.assertEqual(await self.approve(reason='Hotfix'), 201)
        response = await self.client.get(self.approvals_url())
        self.assertEqual(response.json()[0]['override'], True)

    async def test_an_agent_cannot_approve(self) -> None:
        self.as_account('project:read', 'initiative:override')
        self.assertEqual(await self.approve(reason='Me'), 403)
        self.as_bot('project:read', 'initiative:override')
        self.assertEqual(await self.approve(reason='Me'), 403)

    async def test_only_a_person_sets_the_team(self) -> None:
        url = f'/organizations/{self.org}/environments/production'
        self.as_account('environment:update')
        response = await self.client.patch(
            url, json=[{'op': 'remove', 'path': '/approval_team'}]
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('person', response.text)
        self.act_as_user()
        response = await self.client.patch(
            url, json=[{'op': 'remove', 'path': '/approval_team'}]
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(await self.check())

    async def test_the_team_must_exist(self) -> None:
        response = await self.client.patch(
            f'/organizations/{self.org}/environments/production',
            json=[
                {'op': 'replace', 'path': '/approval_team', 'value': 'nobody'}
            ],
        )
        self.assertEqual(response.status_code, 400, response.text)

    async def test_a_team_set_again_needs_a_new_approval(self) -> None:
        self.assertEqual(await self.approve(), 201)
        url = f'/organizations/{self.org}/environments/production'
        for team in ('security', 'ops'):
            response = await self.client.patch(
                url,
                json=[
                    {'op': 'replace', 'path': '/approval_team', 'value': team}
                ],
            )
            self.assertEqual(response.status_code, 200, response.text)
        with self.assertRaises(fastapi.HTTPException):
            await self.check()
        self.assertEqual(await self.listed_counts(), [False])
        self.assertEqual(await self.approve(), 201)
        self.assertEqual(await self.check(), SHA)
        self.assertEqual(await self.listed_counts(), [True])

    async def test_only_imbi_sets_the_time_of_the_team(self) -> None:
        response = await self.client.patch(
            f'/organizations/{self.org}/environments/production',
            json=[
                {
                    'op': 'add',
                    'path': '/approval_team_since',
                    'value': '2000-01-01T00:00:00+00:00',
                }
            ],
        )
        self.assertEqual(response.status_code, 200, response.text)
        team = await deploy_approvals.team_of(
            self.graph, self.org, 'production'
        )
        self.assertEqual(team and team.since, deploy_approvals._EPOCH)

    async def test_a_second_approval_returns_the_first(self) -> None:
        self.assertEqual(await self.approve(), 201)
        self.permissions |= {'initiative:override'}
        response = await self.client.post(
            self.approvals_url(),
            json={
                'environment': 'production',
                'committish': SHA,
                'reason': 'Again',
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIsNone(response.json()['reason'])

    async def test_a_stale_write_keeps_the_team(self) -> None:
        self.permissions |= {'environment:delete'}
        await self.graph.execute(
            "MATCH (e:Environment {{slug: 'production'}})"
            " SET e.approval_team = 'security' RETURN e.slug AS slug",
            {},
            ['slug'],
        )
        # A write that read the team 'ops' does not apply.
        with mock.patch.object(
            deploy_approvals, 'team_of', mock.AsyncMock(return_value=None)
        ):
            response = await self.client.delete(
                f'/organizations/{self.org}/environments/production'
            )
        self.assertEqual(response.status_code, 404, response.text)
        team = await deploy_approvals.team_of(
            self.graph, self.org, 'production'
        )
        self.assertEqual(team and team.slug, 'security')

    def as_bot(self, *granted: str) -> None:
        """A user that is a service account, with ``granted``."""

        async def account() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=models.User(
                    email='bot@example.com',
                    display_name='Bot',
                    is_service_account=True,
                ),
                auth_method='jwt',
                permissions=set(granted),
            )

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            account
        )

    async def test_a_service_account_user_cannot_set_the_team(self) -> None:
        self.as_bot('environment:update')
        response = await self.client.patch(
            f'/organizations/{self.org}/environments/production',
            json=[{'op': 'remove', 'path': '/approval_team'}],
        )
        self.assertEqual(response.status_code, 403, response.text)

    async def test_a_stale_write_keeps_the_time_of_the_team(self) -> None:
        later = '2030-01-01T00:00:00Z'
        real = environments._persist_environment

        async def racing(*args: object, **kwargs: object) -> object:
            # A person sets the team again after the read.
            await self.graph.execute(
                "MATCH (e:Environment {{slug: 'production'}})"
                ' SET e.approval_team_since = {later} RETURN e.slug AS slug',
                {'later': later},
                ['slug'],
            )
            return await real(*args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(environments, '_persist_environment', racing):
            response = await self.client.patch(
                f'/organizations/{self.org}/environments/production',
                json=[{'op': 'add', 'path': '/description', 'value': 'Live'}],
            )
        self.assertEqual(response.status_code, 404, response.text)
        records = await self.graph.execute(
            "MATCH (e:Environment {{slug: 'production'}})"
            ' RETURN e.approval_team_since AS since',
            {},
            ['since'],
        )
        self.assertEqual(graph.parse_agtype(records[0]['since']), later)

    async def test_an_agent_cannot_delete_the_environment(self) -> None:
        self.as_account('environment:delete')
        response = await self.client.delete(
            f'/organizations/{self.org}/environments/production'
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('person', response.text)

    async def test_a_team_that_approves_stays(self) -> None:
        self.permissions |= {'team:update', 'team:delete'}
        url = f'/organizations/{self.org}/teams/ops'
        response = await self.client.patch(
            url, json=[{'op': 'replace', 'path': '/slug', 'value': 'ops2'}]
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('production', response.text)
        response = await self.client.delete(url)
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.client.delete(
            f'/organizations/{self.org}/teams/security'
        )
        self.assertEqual(response.status_code, 204, response.text)

    async def test_only_a_person_changes_the_approvers(self) -> None:
        self.as_account('team:update')
        teams = f'/organizations/{self.org}/teams'
        response = await self.client.post(
            f'{teams}/ops/members', json={'email': self.email}
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('person', response.text)
        response = await self.client.delete(
            f'{teams}/ops/members/{self.email}'
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn('person', response.text)
        response = await self.client.post(
            f'{teams}/security/members', json={'email': self.email}
        )
        self.assertEqual(response.status_code, 201, response.text)

    async def test_a_member_who_leaves_voids_the_approval(self) -> None:
        self.permissions |= {'team:update'}
        self.assertEqual(await self.approve(), 201)
        self.assertEqual(await self.check(), SHA)
        response = await self.client.delete(
            f'/organizations/{self.org}/teams/ops/members/{self.email}'
        )
        self.assertEqual(response.status_code, 204, response.text)
        with self.assertRaises(fastapi.HTTPException):
            await self.check()

    async def test_a_deleted_user_approves_nothing(self) -> None:
        self.assertEqual(await self.approve(), 201)
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}}) DETACH DELETE u'
            ' RETURN 1 AS done',
            {'email': self.email},
            ['done'],
        )
        with self.assertRaises(fastapi.HTTPException):
            await self.check()

    async def test_an_approval_that_stopped_counting_is_replaced(
        self,
    ) -> None:
        self.assertEqual(await self.approve(), 201)
        await self.graph.execute(
            'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)'
            ' DELETE m RETURN 1 AS done',
            {'email': self.email},
            ['done'],
        )
        self.permissions |= {'initiative:override'}
        response = await self.client.post(
            self.approvals_url(),
            json={
                'environment': 'production',
                'committish': SHA,
                'reason': 'The approver left',
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertTrue(response.json()['override'])
        self.assertEqual(await self.check(), SHA)

    async def listed_counts(self) -> list[bool]:
        response = await self.client.get(self.approvals_url())
        self.assertEqual(response.status_code, 200, response.text)
        return [row['counts'] for row in response.json()]

    async def test_the_list_shows_what_the_gate_counts(self) -> None:
        self.permissions |= {'team:update'}
        self.assertEqual(await self.approve(), 201)
        self.assertEqual(await self.listed_counts(), [True])
        teams = f'/organizations/{self.org}/teams/ops/members'
        response = await self.client.delete(f'{teams}/{self.email}')
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(await self.listed_counts(), [False])
        response = await self.client.post(teams, json={'email': self.email})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(await self.listed_counts(), [False])
        self.assertEqual(await self.approve(), 201)
        self.assertEqual(await self.listed_counts(), [True])
        await self.graph.execute(
            "MATCH (e:Environment {{slug: 'production'}})"
            " SET e.approval_team = 'security' RETURN e.slug AS slug",
            {},
            ['slug'],
        )
        self.assertEqual(await self.listed_counts(), [False])

    async def test_a_member_who_joins_again_approves_again(self) -> None:
        self.permissions |= {'team:update'}
        self.assertEqual(await self.approve(), 201)
        teams = f'/organizations/{self.org}/teams/ops/members'
        response = await self.client.delete(f'{teams}/{self.email}')
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.post(teams, json={'email': self.email})
        self.assertEqual(response.status_code, 201, response.text)
        with self.assertRaises(fastapi.HTTPException):
            await self.check()
        self.assertEqual(await self.approve(), 201)
        self.assertEqual(await self.check(), SHA)

    async def test_a_later_write_keeps_an_override(self) -> None:
        await self.graph.execute(
            'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)'
            ' DELETE m RETURN 1 AS done',
            {'email': self.email},
            ['done'],
        )
        self.permissions |= {'initiative:override'}
        self.assertEqual(await self.approve(reason='Urgent'), 201)
        # A member's write that read no row before the override stored.
        with mock.patch.object(
            deploy_approvals, '_counting', mock.AsyncMock(return_value=[])
        ):
            response = await self.client.post(
                self.approvals_url(),
                json={
                    'environment': 'production',
                    'committish': SHA,
                    'reason': 'Again',
                },
            )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['reason'], 'Urgent')

    async def test_a_locked_team_refuses_at_once(self) -> None:
        self.permissions |= {'team:delete'}
        async with deploy_approvals.team_lock(
            self.graph, self.org, 'security'
        ):
            response = await self.client.delete(
                f'/organizations/{self.org}/teams/security'
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('in progress', response.text)

    async def test_a_repeated_add_keeps_the_membership(self) -> None:
        self.permissions |= {'team:update'}
        self.assertEqual(await self.approve(), 201)
        response = await self.client.post(
            f'/organizations/{self.org}/teams/ops/members',
            json={'email': self.email},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(await self.check(), SHA)

    async def test_an_unchanged_team_is_not_checked(self) -> None:
        await self.graph.execute(
            "MATCH (e:Environment {{slug: 'production'}})"
            " SET e.approval_team = 'gone' RETURN e.slug AS slug",
            {},
            ['slug'],
        )
        async with deploy_approvals.team_lock(self.graph, self.org, 'gone'):
            response = await self.client.patch(
                f'/organizations/{self.org}/environments/production',
                json=[{'op': 'add', 'path': '/description', 'value': 'Live'}],
            )
        self.assertEqual(response.status_code, 200, response.text)

    async def test_an_approval_saved_while_absent_does_not_count(
        self,
    ) -> None:
        self.permissions |= {'team:update'}
        members = f'/organizations/{self.org}/teams/ops/members'
        response = await self.client.delete(f'{members}/{self.email}')
        self.assertEqual(response.status_code, 204, response.text)
        # An approval that passed the member check before the removal.
        team = await deploy_approvals.team_of(
            self.graph, self.org, 'production'
        )
        assert team is not None
        stored = await deploy_approvals.approve(
            self.graph,
            self.org,
            self.org,
            self.project_id,
            deploy_approvals.DeployApproval(
                environment='production',
                sha=SHA,
                team='ops',
                approved_by=self.email,
                reason=None,
                override=False,
                counts=True,
            ),
            team.since,
        )
        self.assertFalse(stored.counts)
        response = await self.client.post(members, json={'email': self.email})
        self.assertEqual(response.status_code, 201, response.text)
        with self.assertRaises(fastapi.HTTPException):
            await self.check()

    async def test_an_approval_saved_after_a_team_change_does_not_count(
        self,
    ) -> None:
        # The request read the team 'ops' before the change.
        team = await deploy_approvals.team_of(
            self.graph, self.org, 'production'
        )
        assert team is not None
        await self.graph.execute(
            "MATCH (e:Environment {{slug: 'production'}})"
            " SET e.approval_team = 'security' RETURN e.slug AS slug",
            {},
            ['slug'],
        )
        stored = await deploy_approvals.approve(
            self.graph,
            self.org,
            self.org,
            self.project_id,
            deploy_approvals.DeployApproval(
                environment='production',
                sha=SHA,
                team='ops',
                approved_by=self.email,
                reason=None,
                override=False,
                counts=True,
            ),
            team.since,
        )
        self.assertFalse(stored.counts)

    async def test_a_repeated_add_finishes_the_join_time(self) -> None:
        self.permissions |= {'team:update'}
        await self.graph.execute(
            'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)'
            " SET m.since = '9999-12-31T00:00:00+00:00'"
            ' RETURN m.since AS since',
            {'email': self.email},
            ['since'],
        )
        response = await self.client.post(
            f'/organizations/{self.org}/teams/ops/members',
            json={'email': self.email},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(await self.approve(), 201)
        self.assertEqual(await self.check(), SHA)

    async def test_a_stale_add_keeps_the_new_join_time(self) -> None:
        self.permissions |= {'team:update'}
        members = f'/organizations/{self.org}/teams/ops/members'
        await self.graph.execute(
            'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)'
            " SET m.since = '9999-12-31T00:00:00+00:00'"
            ' RETURN m.since AS since',
            {'email': self.email},
            ['since'],
        )
        real_now = deploy_approvals.database_now
        early = await real_now(self.graph)

        async def replaced(*_: object) -> object:
            # The person leaves and joins again after the stale add
            # marked the membership, and approves while away.
            await self.graph.execute(
                'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)'
                ' DELETE m RETURN 1 AS done',
                {'email': self.email},
                ['done'],
            )
            await self.graph.execute(
                "MATCH (u:User {{email: {email}}}), (t:Team {{id: 'ops'}})"
                " CREATE (u)-[:MEMBER_OF {{since: '9999-12-31T00:00:00"
                "+00:00'}}]->(t) RETURN 1 AS done",
                {'email': self.email},
                ['done'],
            )
            return early

        with mock.patch.object(deploy_approvals, 'database_now', replaced):
            response = await self.client.post(
                members, json={'email': self.email}
            )
        self.assertEqual(response.status_code, 201, response.text)
        found = await self.graph.execute(
            'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)'
            ' RETURN m.since AS since',
            {'email': self.email},
            ['since'],
        )
        self.assertEqual(
            graph.parse_agtype(found[0]['since']),
            '9999-12-31T00:00:00+00:00',
        )

    async def test_a_membership_with_no_time_gets_one(self) -> None:
        self.assertEqual(await self.approve(), 201)
        await self.graph.execute(
            'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->(:Team)'
            ' REMOVE m.since RETURN m AS m',
            {'email': self.email},
            ['m'],
        )
        # Fails closed before the stamp: no time approves nothing.
        with self.assertRaises(fastapi.HTTPException):
            await self.check()
        self.assertGreaterEqual(
            await deploy_approvals.stamp_join_times(self.graph), 1
        )
        # The approval from before the stamp still does not count.
        with self.assertRaises(fastapi.HTTPException):
            await self.check()
        self.assertEqual(await self.approve(), 201)
        # A second run does not change a membership that has a time.
        await deploy_approvals.stamp_join_times(self.graph)
        self.assertEqual(await self.check(), SHA)

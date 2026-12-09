"""Release periods, approvals, and the deploy gate against a real AGE graph."""

import datetime
import types
import typing
import unittest
import uuid
import zoneinfo
from unittest import mock

import fastapi

from imbi.api import release_periods as core
from imbi.api.endpoints import environments, projects
from imbi.api.endpoints import release_periods as endpoints
from imbi.common import graph
from imbi.common import patch as json_patch
from imbi.common.plugins.base import CompareResult

ZONE = 'America/New_York'
FULL = 'abcdef0123456789abcdef0123456789abcdef01'
OTHER = '1234567890123456789012345678901234567890'
_TAGS = {'v2.36.0': FULL, 'v9.9.9': OTHER}


async def _candidates(_project_id: str, ref: str) -> set[str]:
    """A stand-in for the ClickHouse lookup of synced commits and tags."""
    for sha in (FULL, OTHER):
        if len(ref) >= 7 and sha.startswith(ref.lower()):
            return {sha}
    return {_TAGS[ref]} if ref in _TAGS else set()


def _today() -> datetime.date:
    return datetime.datetime.now(zoneinfo.ZoneInfo(ZONE)).date()


def _days(n: int) -> str:
    return (_today() + datetime.timedelta(days=n)).isoformat()


class ReleasePeriodGraphTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        suffix = uuid.uuid4().hex[:10]
        self.org = f'rp-org-{suffix}'
        self.project = f'rp-project-{suffix}'
        self.team = f'rp-team-{suffix}'
        self.auth = types.SimpleNamespace(principal_name='admin@example.com')
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        resolver = mock.patch.object(core, 'candidates', new=_candidates)
        resolver.start()
        self.addCleanup(resolver.stop)
        await self.graph.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org},
                                     timezone: {zone}}})
            CREATE (t:Team {{id: {team}, slug: {team}, name: {team}}})
            CREATE (p:Project {{id: {project}, slug: {project},
                                name: 'imbi-api'}})
            CREATE (t)-[:BELONGS_TO]->(o)
            CREATE (p)-[:OWNED_BY]->(t)
            CREATE (:Environment {{id: {org} + '-stg', slug: 'staging',
                                   name: 'Staging'}})-[:BELONGS_TO]->(o)
            CREATE (:Environment {{id: {org} + '-prd', slug: 'production',
                                   name: 'Production'}})-[:BELONGS_TO]->(o)
            RETURN o.id AS id
            """,
            {
                'org': self.org,
                'team': self.team,
                'project': self.project,
                'zone': ZONE,
            },
            ['id'],
        )

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (n:ReleaseApproval {{org_id: {org}}}) DETACH DELETE n',
            {'org': self.org},
        )
        await self.graph.execute(
            """
            MATCH (n)-[:BELONGS_TO]->(:Organization {{slug: {org}}})
            DETACH DELETE n
            """,
            {'org': self.org},
        )
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n',
            {'ids': [self.org, self.project]},
        )
        await self.graph.close()

    async def create_period(
        self, name: str, start: int, end: int, envs: list[str]
    ) -> endpoints.ReleasePeriodResponse:
        return await endpoints.create_release_period(
            self.org,
            endpoints.ReleasePeriodCreate.model_validate(
                {
                    'name': name,
                    'start_date': _days(start),
                    'end_date': _days(end),
                    'environments': envs,
                }
            ),
            self.graph,
            self.auth,  # type: ignore[arg-type]
        )

    async def gate(self, env: str, *refs: str) -> None:
        await core.assert_not_in_release_period(
            self.graph, self.org, self.project, env, refs
        )

    async def approve(
        self, sha: str, tag: str | None = None
    ) -> endpoints.ReleaseApprovalResponse:
        (result,) = await endpoints.bulk_create_approvals(
            self.org,
            endpoints.ReleaseApprovalBulkCreate(
                items=[
                    endpoints.ReleaseApprovalItem(
                        project_id=self.project,
                        environment='production',
                        committish=sha,
                        tag=tag,
                    )
                ],
                reason='customer incident fix',
            ),
            self.graph,
            self.auth,  # type: ignore[arg-type]
        )
        if result.error:
            raise fastapi.HTTPException(status_code=400, detail=result.error)
        assert result.approval is not None
        return result.approval

    async def test_create_computes_state_and_timezone(self) -> None:
        active = await self.create_period('Freeze', -1, 2, ['production'])
        upcoming = await self.create_period('Year end', 5, 9, ['production'])
        self.assertEqual(active.state, 'active')
        self.assertEqual(active.slug, 'freeze')
        self.assertEqual(upcoming.state, 'upcoming')

    async def test_unknown_environment_is_refused(self) -> None:
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self.create_period('Freeze', 0, 1, ['nope'])
        self.assertEqual(ctx.exception.status_code, 422)

    async def test_gate_refuses_until_the_exact_change_is_approved(
        self,
    ) -> None:
        await self.create_period('Freeze', 0, 2, ['production'])
        sha = FULL
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self.gate('production', sha)
        self.assertEqual(ctx.exception.status_code, 409)
        detail = ctx.exception.detail
        self.assertEqual(detail['error'], core.BLOCKED_ERROR)  # type: ignore[index]
        self.assertEqual(detail['periods'][0]['slug'], 'freeze')  # type: ignore[index]

        await self.gate('staging', sha)  # not in the period

        first = await self.approve(sha)
        self.assertEqual(first.committish, FULL)
        await self.gate('production', sha)
        await self.gate('production', 'abcdef0', 'v2.36.0')

        # A tag that names another commit ships that commit.
        with self.assertRaises(fastapi.HTTPException):
            await self.gate('production', 'abcdef0', 'v9.9.9')
        # A ref that names no synced commit cannot match an approval.
        with self.assertRaises(fastapi.HTTPException):
            await self.gate('production', 'abcdef0', 'v0.0.0-unsynced')

        again = await self.approve('abcdef0')
        self.assertEqual(again.id, first.id)  # idempotent

        with self.assertRaises(fastapi.HTTPException):
            await self.gate('production', '1234567')  # another change

        await endpoints.revoke_approval(
            self.org,
            first.id,
            self.graph,
            self.auth,  # type: ignore[arg-type]
        )
        with self.assertRaises(fastapi.HTTPException):
            await self.gate('production', sha)

    async def test_promote_may_cut_a_new_tag(self) -> None:
        await self.create_period('Freeze', 0, 2, ['production'])
        await self.approve(FULL)

        async def promote(tag: str) -> None:
            await core.assert_not_in_release_period(
                self.graph,
                self.org,
                self.project,
                'production',
                ['abcdef0'],
                new_tag=tag,
            )

        await promote('v3.0.0')  # not cut yet
        await promote('v2.36.0')  # exists, names the approved commit
        with self.assertRaises(fastapi.HTTPException):
            await promote('v9.9.9')  # exists, names another commit
        with self.assertRaises(fastapi.HTTPException):
            await promote(OTHER[:12])  # a hex sha of another commit
        with mock.patch.object(
            core, 'candidates', new=mock.AsyncMock(return_value={FULL, OTHER})
        ):
            with self.assertRaises(fastapi.HTTPException):
                await promote('v2.36.0')  # ambiguous

    async def test_approval_of_a_release_covers_its_build(self) -> None:
        """#1292: the build's tag ships on an approval that names it."""
        await self.create_period('Freeze', 0, 2, ['production'])

        async def ship(tag: str) -> None:
            await core.assert_promote_can_ship(
                self.graph,
                self.org,
                self.project,
                'production',
                approved=FULL,
                tag=tag,
                tagged_sha=OTHER,
                compare=mock.AsyncMock(
                    return_value=CompareResult(
                        base_sha=FULL, head_sha=OTHER, ahead=1, behind=0
                    )
                ),
            )

        plain = await self.approve(FULL)
        with (
            mock.patch.object(
                core, 'approvals', wraps=core.approvals
            ) as read_approvals,
            self.assertRaises(fastapi.HTTPException),
        ):
            await ship('v3.0.0')  # the sha approval names no Release
        read_approvals.assert_awaited_once()
        release = await self.approve(FULL, ' v3.0.0 ')
        self.assertNotEqual(release.id, plain.id)
        self.assertEqual(release.tag, 'v3.0.0')
        await ship('v3.0.0')
        with self.assertRaises(fastapi.HTTPException):
            await ship('v3.0.1')
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self.approve(FULL, 'v9.9.9')  # names another commit
        self.assertIn('another commit', str(ctx.exception.detail))

    async def test_started_period_cannot_become_upcoming(self) -> None:
        await self.create_period('Freeze', -1, 5, ['production'])
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await endpoints.patch_release_period(
                self.org,
                'freeze',
                [
                    json_patch.PatchOperation(
                        op='replace', path='/start_date', value=_days(1)
                    )
                ],
                self.graph,
                self.auth,  # type: ignore[arg-type]
            )
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_rename_of_held_environment_is_refused(self) -> None:
        await self.create_period('Later', 3, 4, ['production'])
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await environments.patch_environment(
                self.org,
                'production',
                [
                    json_patch.PatchOperation(
                        op='replace', path='/slug', value='prod'
                    )
                ],
                mock.Mock(),
                self.graph,  # type: ignore[arg-type]
                self.auth,  # type: ignore[arg-type]
            )
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_upcoming_period_does_not_block(self) -> None:
        await self.create_period('Later', 3, 4, ['production'])
        await self.gate('production', 'abcdef0')

    async def test_approval_outside_any_period_is_refused(self) -> None:
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self.approve('abcdef0')
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_approval_expires_at_end_of_period(self) -> None:
        period = await self.create_period('Freeze', 0, 2, ['production'])
        approval = await self.approve('abcdef0')
        expected = datetime.datetime.combine(
            period.end_date + datetime.timedelta(days=1),
            datetime.time(),
            tzinfo=zoneinfo.ZoneInfo(ZONE),
        )
        self.assertEqual(approval.expires_at, expected)

    async def test_ended_period_keeps_dates_and_environments(self) -> None:
        await self.create_period('Old', -5, -2, ['production'])
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await endpoints.patch_release_period(
                self.org,
                'old',
                [
                    json_patch.PatchOperation(
                        op='replace', path='/end_date', value=_days(3)
                    )
                ],
                self.graph,
                self.auth,  # type: ignore[arg-type]
            )
        self.assertEqual(ctx.exception.status_code, 400)
        renamed = await endpoints.patch_release_period(
            self.org,
            'old',
            [
                json_patch.PatchOperation(
                    op='replace', path='/description', value='Done'
                )
            ],
            self.graph,
            self.auth,  # type: ignore[arg-type]
        )
        self.assertEqual(renamed.description, 'Done')
        self.assertEqual(renamed.state, 'past')

    async def test_end_before_start_is_refused(self) -> None:
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self.create_period('Bad', 3, 1, ['production'])
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_started_period_cannot_be_deleted(self) -> None:
        await self.create_period('Freeze', 0, 2, ['production'])
        await self.create_period('Later', 4, 5, ['production'])
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await endpoints.delete_release_period(
                self.org,
                'freeze',
                self.graph,
                self.auth,  # type: ignore[arg-type]
            )
        self.assertEqual(ctx.exception.status_code, 409)
        await endpoints.delete_release_period(
            self.org,
            'later',
            self.graph,
            self.auth,  # type: ignore[arg-type]
        )
        org = await core.load(self.graph, self.org)
        self.assertEqual([p.slug for p in org.periods], ['freeze'])

    async def test_pending_lists_unapproved_drift_into_blocked_envs(
        self,
    ) -> None:
        await self.create_period('Freeze', 0, 2, ['production'])
        env = projects.ProjectListEnvironmentRef

        def drifted(pid: str) -> dict:
            return {
                'id': pid,
                'name': pid,
                'slug': pid,
                'team': {'name': 'Platform', 'slug': 'platform'},
                'current_releases': {
                    'testing': projects.ReleaseInfo(
                        deployed_at=datetime.datetime.now(datetime.UTC),
                        committish='1111111',
                    ),
                    'staging': projects.ReleaseInfo(
                        deployed_at=datetime.datetime.now(datetime.UTC),
                        committish='abcdef0',
                        tag='v2.36.0',
                    ),
                    'production': projects.ReleaseInfo(
                        deployed_at=datetime.datetime.now(datetime.UTC),
                        committish='0000000',
                        tag='v2.35.1',
                    ),
                },
                'drift_pairs': [
                    projects.DriftPair(
                        head=env(name='Testing', slug='testing'),
                        base=env(name='Staging', slug='staging'),
                    ),
                    projects.DriftPair(
                        head=env(name='Staging', slug='staging'),
                        base=env(name='Production', slug='production'),
                    ),
                ],
            }

        data = drifted(self.project)
        # The slim project list reads the same rule as the queue.
        inputs = await projects._held_inputs(self.graph, self.org)
        self.assertEqual(
            ['production'],
            [p.base.slug for p in projects.held_pairs(data, *inputs)],
        )
        with (
            mock.patch.object(
                projects,
                'promotion_drift',
                return_value=[data],
            ),
            mock.patch.object(
                projects,
                'range_commit_counts',
                return_value={(self.project, '0000000', 'abcdef0'): (7, 2)},
            ),
        ):
            org = await core.load(self.graph, self.org)
            rows = await endpoints._pending(self.graph, self.org, org)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row.environment.slug, 'production')
            self.assertEqual(row.from_.tag, 'v2.36.0')
            self.assertEqual(row.current.tag, 'v2.35.1')
            self.assertEqual((row.ahead, row.unanswered_commits), (7, 2))
            self.assertEqual(row.periods[0].name, 'Freeze')

            await self.approve('abcdef0')
            self.assertEqual(
                await endpoints._pending(self.graph, self.org, org), []
            )
        inputs = await projects._held_inputs(self.graph, self.org)
        self.assertEqual([], projects.held_pairs(data, *inputs))

    async def test_status_reads_the_same_approvals_as_the_gate(
        self,
    ) -> None:
        await self.create_period('Freeze', 0, 2, ['production'])
        await self.approve('abcdef0')
        found = await endpoints.project_release_period_status(
            self.org,
            self.project,
            self.graph,
            self.auth,  # type: ignore[arg-type]
        )
        self.assertEqual([s.environment for s in found], ['production'])
        self.assertEqual(found[0].approvals[0].committish, FULL)

    async def test_other_org_approval_does_not_open_the_gate(self) -> None:
        """A period and approval in this org leave another org alone,
        and an approval stored under another org id opens nothing here."""
        await self.create_period('Freeze', 0, 2, ['production'])
        other = f'{self.org}-other'
        await self.graph.execute(
            """
            CREATE (:ReleaseApproval {{
                id: {id}, org_id: {other}, project_id: {project},
                environment: 'production', committish: {sha},
                reason: 'x', period_ids: [], approved_by: 'x',
                created_at: '2026-01-01T00:00:00+00:00',
                expires_at: '2999-01-01T00:00:00+00:00'
            }})
            """,
            {
                'id': other,
                'other': other,
                'project': self.project,
                'sha': FULL,
            },
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (a:ReleaseApproval {{org_id: {other}}}) DETACH DELETE a',
            {'other': other},
        )
        with self.assertRaises(fastapi.HTTPException):
            await self.gate('production', FULL)

    async def _stale(self, change: str) -> mock._patch[typing.Any]:
        """Read the periods, then change the period behind the read."""
        stale = await core.load(self.graph, self.org)
        await self.graph.execute(
            'MATCH (rp:ReleasePeriod {{org_id: {org}}}) ' + change,
            {'org': self.org, 'today': _days(0)},
        )
        return mock.patch.object(
            endpoints.periods_core, 'load', mock.AsyncMock(return_value=stale)
        )

    async def test_delete_refuses_a_period_that_started_since_the_read(
        self,
    ) -> None:
        await self.create_period('Later', 3, 5, ['production'])
        with (
            await self._stale('SET rp.start_date = {today}'),
            self.assertRaises(fastapi.HTTPException) as ctx,
        ):
            await endpoints.delete_release_period(
                self.org,
                'later',
                self.graph,
                self.auth,  # type: ignore[arg-type]
            )
        self.assertEqual(ctx.exception.status_code, 409)
        org = await core.load(self.graph, self.org)
        self.assertEqual([p.slug for p in org.periods], ['later'])

    async def _patch(self, path: str, value: str) -> None:
        await endpoints.patch_release_period(
            self.org,
            'later',
            [json_patch.PatchOperation(op='replace', path=path, value=value)],
            self.graph,
            self.auth,  # type: ignore[arg-type]
        )

    async def test_patch_refuses_a_period_changed_since_the_read(
        self,
    ) -> None:
        await self.create_period('Later', 3, 5, ['production'])
        stale = await core.load(self.graph, self.org)
        await self._patch('/description', 'by admin A')
        with (
            mock.patch.object(
                endpoints.periods_core,
                'load',
                mock.AsyncMock(return_value=stale),
            ),
            self.assertRaises(fastapi.HTTPException) as ctx,
        ):
            await self._patch('/name', 'Renamed')
        self.assertEqual(ctx.exception.status_code, 409)
        org = await core.load(self.graph, self.org)
        self.assertEqual(org.periods[0].description, 'by admin A')
        self.assertEqual(org.periods[0].name, 'Later')

    async def test_patch_after_patch_matches_the_stored_updated_at(
        self,
    ) -> None:
        # The CAS compares the dump of the read updated_at with the
        # stored string, so the 2 must be the same after a round trip.
        await self.create_period('Later', 3, 5, ['production'])
        await self._patch('/description', 'first')
        await self._patch('/description', 'second')
        await self._patch('/name', 'Third')
        org = await core.load(self.graph, self.org)
        self.assertEqual(org.periods[0].description, 'second')
        self.assertEqual(org.periods[0].name, 'Third')


class ResolveShaTestCase(unittest.IsolatedAsyncioTestCase):
    """``resolve_sha`` against scripted ClickHouse answers."""

    async def resolve(self, ref: str, tags: list[str], commits: list[str]):
        async def query(sql: str, _params: dict) -> list[dict]:
            shas = tags if 'FROM tags' in sql else commits
            return [{'sha': s} for s in shas]

        with mock.patch.object(core.clickhouse, 'query', new=query):
            return await core.resolve_sha('p', ref)

    async def test_prefix_resolves_to_its_one_commit(self) -> None:
        self.assertEqual(await self.resolve('abcdef0', [], [FULL]), FULL)

    async def test_ambiguous_prefix_is_refused(self) -> None:
        self.assertIsNone(await self.resolve('abcdef0', [], [FULL, OTHER]))

    async def test_hex_tag_of_another_commit_is_refused(self) -> None:
        self.assertIsNone(await self.resolve('abcdef0', [OTHER], [FULL]))

    async def test_tag_resolves_to_its_commit(self) -> None:
        self.assertEqual(await self.resolve('v2.36.0', [FULL], []), FULL)

    async def test_unknown_ref_is_refused(self) -> None:
        self.assertIsNone(await self.resolve('v0.0.0', [], []))

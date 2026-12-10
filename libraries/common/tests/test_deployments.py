"""Tests for ``Deployment`` node reads and writes.

These run against the live graph: the upsert leans on AGE-specific
behaviour (``MERGE`` on a path, list concatenation, ``WITH`` capturing
the pre-``SET`` state in place of ``ON CREATE SET``) that a mocked
connection would not exercise.

"""

import asyncio
import datetime
import json
import typing
import unittest
from unittest import mock

import dotenv

from imbi.common import deployments, graph

dotenv.load_dotenv()

ORG = 'test-deployments-org'
PROJECT_ID = 'test-deployments-project'
OTHER_PROJECT_ID = 'test-deployments-project-2'
RELEASE_ID = 'test-deployments-release'
OTHER_RELEASE_ID = 'test-deployments-release-2'
ENV = 'test-deployments-env'
OTHER_ENV = 'test-deployments-env-2'
NOW = datetime.datetime(2026, 8, 18, tzinfo=datetime.UTC)


class DeploymentNodeTestCase(unittest.IsolatedAsyncioTestCase):
    """Fixtures for one project, environment, and release."""

    async def asyncSetUp(self) -> None:
        self.graph = graph.Graph()
        await self.graph.open()
        await self._cleanup()
        await self.graph.execute(
            """
            MERGE (o:Organization {{slug: {org}}})
            MERGE (p:Project {{id: {project_id}}})
            MERGE (e:Environment {{slug: {env}}})
            MERGE (e)-[:BELONGS_TO]->(o)
            MERGE (r:Release {{id: {release_id}}})
            MERGE (p)-[:HAS_RELEASE]->(r)
            RETURN p.id AS id
            """,
            {
                'org': ORG,
                'project_id': PROJECT_ID,
                'env': ENV,
                'release_id': RELEASE_ID,
            },
            ['id'],
        )

    async def asyncTearDown(self) -> None:
        await self._cleanup()
        await self.graph.close()

    async def _cleanup(self) -> None:
        await self.graph.execute(
            """
            MATCH (p:Project {{id: {project_id}}})
            OPTIONAL MATCH (p)<-[:BELONGS_TO]-(d:Deployment)
            DETACH DELETE d
            RETURN 1 AS ok
            """,
            {'project_id': PROJECT_ID},
            ['ok'],
        )
        for label, key, value in (
            ('Project', 'id', PROJECT_ID),
            ('Project', 'id', OTHER_PROJECT_ID),
            ('Release', 'id', RELEASE_ID),
            ('Release', 'id', OTHER_RELEASE_ID),
            ('Environment', 'slug', ENV),
            ('Environment', 'slug', OTHER_ENV),
            ('Organization', 'slug', ORG),
        ):
            await self.graph.execute(
                f'MATCH (n:{label} {{{{{key}: {{value}}}}}}) '
                'DETACH DELETE n RETURN 1 AS ok',
                {'value': value},
                ['ok'],
            )

    async def upsert(
        self, **overrides: typing.Any
    ) -> deployments.UpsertResult | None:
        kwargs: dict[str, typing.Any] = {
            'org_slug': ORG,
            'project_id': PROJECT_ID,
            'env_slug': ENV,
            'release_id': RELEASE_ID,
            'status': 'in_progress',
            'external_run_id': '4242',
        }
        kwargs.update(overrides)
        return await deployments.upsert_deployment(self.graph, **kwargs)

    async def add_release(
        self, release_id: str, tag: str | None = None
    ) -> None:
        """Attach a second ``Release`` to the fixture project.

        ``asyncSetUp`` creates only ``RELEASE_ID``, and
        ``upsert_deployment`` MATCHes the named release -- so an upsert
        against an uncreated one writes nothing and returns ``None``
        rather than failing loudly.

        *tag* names the release; leaving it ``None`` builds the untagged
        placeholder the gateway creates for a branch deploy, which is
        the losing side of the single-release rule.
        """
        await self.graph.execute(
            """
            MATCH (p:Project {{id: {project_id}}})
            MERGE (r:Release {{id: {release_id}}})
            SET r.tag = COALESCE({tag}, r.tag)
            MERGE (p)-[:HAS_RELEASE]->(r)
            RETURN r.id AS id
            """,
            {
                'project_id': PROJECT_ID,
                'release_id': release_id,
                'tag': tag,
            },
            ['id'],
        )

    async def attached_releases(self, deployment_id: str) -> list[str]:
        """Release ids holding ``HAS_DEPLOYMENT`` on *deployment_id*."""
        rows = await self.graph.execute(
            """
            MATCH (r:Release)-[:HAS_DEPLOYMENT]->
                  (d:Deployment {{id: {deployment_id}}})
            RETURN r.id AS id
            """,
            {'deployment_id': deployment_id},
            ['id'],
        )
        return sorted(str(graph.parse_agtype(row['id'])) for row in rows)

    async def nodes(self) -> list[dict[str, typing.Any]]:
        rows = await self.graph.execute(
            """
            MATCH (:Project {{id: {project_id}}})
                  <-[:BELONGS_TO]-(d:Deployment)
            RETURN d AS deployment
            """,
            {'project_id': PROJECT_ID},
            ['deployment'],
        )
        return [graph.parse_agtype(row['deployment']) for row in rows]


class UpsertTests(DeploymentNodeTestCase):
    async def test_run_id_identity_is_idempotent(self) -> None:
        first = await self.upsert(status='in_progress')
        second = await self.upsert(status='success')
        assert first is not None
        assert second is not None
        self.assertEqual('created', first.outcome)
        self.assertEqual('updated', second.outcome)
        self.assertEqual(first.id, second.id)
        nodes = await self.nodes()
        self.assertEqual(1, len(nodes))
        self.assertEqual('success', nodes[0]['status'])
        self.assertEqual(
            ['in_progress', 'success'],
            [entry['status'] for entry in nodes[0]['history']],
        )

    async def test_replay_is_a_noop(self) -> None:
        first = await self.upsert(status='success', note='shipped')
        second = await self.upsert(status='success', note='shipped')
        assert first is not None
        assert second is not None
        self.assertEqual('created', first.outcome)
        self.assertEqual('noop', second.outcome)
        nodes = await self.nodes()
        self.assertEqual(1, len(nodes))
        self.assertEqual(1, len(nodes[0]['history']))

    async def test_null_run_url_does_not_clear_a_known_one(self) -> None:
        await self.upsert(
            status='in_progress', external_run_url='https://example/run'
        )
        await self.upsert(status='success', external_run_url=None)
        nodes = await self.nodes()
        self.assertEqual('https://example/run', nodes[0]['external_run_url'])

    async def test_without_run_id_every_call_creates_a_node(self) -> None:
        await self.upsert(external_run_id=None, status='in_progress')
        await self.upsert(external_run_id=None, status='success')
        self.assertEqual(2, len(await self.nodes()))

    async def test_environment_change_moves_the_deployment(self) -> None:
        """One run id means one deployment, in one environment.

        ``MERGE`` only ever adds an edge, so without deleting the stale
        one the node would target both environments and read back
        twice.
        """
        await self.graph.execute(
            """
            MATCH (o:Organization {{slug: {org}}})
            MERGE (e:Environment {{slug: {env}}})
            MERGE (e)-[:BELONGS_TO]->(o)
            RETURN e.slug AS slug
            """,
            {'org': ORG, 'env': OTHER_ENV},
            ['slug'],
        )
        first = await self.upsert(status='in_progress')
        second = await self.upsert(status='success', env_slug=OTHER_ENV)
        assert first is not None
        assert second is not None
        self.assertEqual(first.id, second.id)
        rows = await deployments.deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(rows))
        self.assertEqual(OTHER_ENV, rows[0].environment['slug'])

    async def test_orphan_deployment_has_no_release(self) -> None:
        result = await self.upsert(release_id=None)
        assert result is not None
        by_project = await deployments.deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(by_project))
        self.assertIsNone(by_project[0].release)
        self.assertEqual(ENV, by_project[0].environment['slug'])
        self.assertEqual('in_progress', by_project[0].event.status)

    async def test_missing_environment_returns_none(self) -> None:
        self.assertIsNone(await self.upsert(env_slug='nope'))

    async def test_missing_release_returns_none(self) -> None:
        self.assertIsNone(await self.upsert(release_id='nope'))


class _RecordingAnnouncer:
    def __init__(self) -> None:
        self.statuses: list[str] = []

    async def write(
        self, execute: typing.Any, conn: typing.Any, event: typing.Any
    ) -> bool:
        del execute, conn
        self.statuses.append(event.status)
        return False

    async def recorded(self, event: typing.Any) -> None:
        del event


class StatusOrderTests(DeploymentNodeTestCase):
    """SYN-3: a late in-flight event does not move a status back."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.announcer = _RecordingAnnouncer()
        deployments.register_announcer(self.announcer)
        self.addCleanup(deployments.register_announcer, None)

    async def test_late_in_progress_keeps_success(self) -> None:
        await self.upsert(status='success', note='shipped', announce=True)
        late = await self.upsert(
            status='in_progress', note='started', announce=True
        )
        assert late is not None
        self.assertEqual('noop', late.outcome)
        nodes = await self.nodes()
        self.assertEqual('success', nodes[0]['status'])
        self.assertEqual('shipped', nodes[0]['note'])
        self.assertEqual(['success'], self.announcer.statuses)

    async def test_late_pending_keeps_in_progress(self) -> None:
        await self.upsert(status='in_progress')
        await self.upsert(status='pending')
        self.assertEqual('in_progress', (await self.nodes())[0]['status'])

    async def test_a_finished_status_can_still_change(self) -> None:
        await self.upsert(status='success', announce=True)
        await self.upsert(status='failed', announce=True)
        nodes = await self.nodes()
        self.assertEqual('failed', nodes[0]['status'])
        self.assertEqual(['success', 'failed'], self.announcer.statuses)


class UpsertLockTests(DeploymentNodeTestCase):
    async def test_unannounced_upsert_waits_for_the_run_lock(
        self,
    ) -> None:
        # SYN-9: a resync or sweeper write takes the same lock as the
        # webhook write, so 2 MERGEs of one run cannot both create.
        held = asyncio.Event()
        release = asyncio.Event()

        async def hold(execute: typing.Any) -> None:
            del execute
            held.set()
            await release.wait()

        holder = asyncio.create_task(
            self.graph.locked(f'deployment-upsert:{PROJECT_ID}:4242', hold)
        )
        await held.wait()
        writer = asyncio.create_task(self.upsert(status='success'))
        await asyncio.sleep(0.5)
        self.assertFalse(writer.done())
        release.set()
        await holder
        await writer
        await self.upsert(status='success', announce=True)
        self.assertEqual(1, len(await self.nodes()))


class ReadTests(DeploymentNodeTestCase):
    async def test_node_renders_as_an_event(self) -> None:
        await self.upsert(
            status='success',
            note='via github',
            external_run_url='https://example/run',
            performed_by='alice@example.com',
        )
        rows = await deployments.deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        event = rows[0].event
        self.assertEqual('success', event.status)
        self.assertEqual('via github', event.note)
        self.assertEqual('4242', event.external_run_id)
        self.assertEqual('https://example/run', event.external_run_url)
        self.assertEqual('alice@example.com', event.performed_by)

    async def test_deployments_by_project_carries_release(self) -> None:
        await self.upsert(status='success')
        rows = await deployments.deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(rows))
        assert rows[0].release is not None
        self.assertEqual(RELEASE_ID, rows[0].release['id'])

    async def test_deployments_by_project_empty_without_ids(self) -> None:
        self.assertEqual(
            [], await deployments.deployments_by_project(self.graph, [])
        )

    async def _add_other_env(self) -> None:
        await self.graph.execute(
            """
            MATCH (o:Organization {{slug: {org}}})
            MERGE (e:Environment {{slug: {env}}})
            MERGE (e)-[:BELONGS_TO]->(o)
            RETURN e.slug AS slug
            """,
            {'org': ORG, 'env': OTHER_ENV},
            ['slug'],
        )

    async def test_latest_by_project_keeps_quiet_environments(self) -> None:
        """A busy environment must not crowd out a quiet one.

        The set-wide cap on :func:`deployments_by_project` is what made
        the projects list report staging and production as "not
        deployed": testing deploys far more often, so its rows filled
        the window and the older -- but still current -- staging and
        production rows fell outside it.
        """
        await self._add_other_env()
        await self.upsert(
            status='success',
            env_slug=OTHER_ENV,
            external_run_id=None,
            timestamp=NOW,
        )
        for offset in range(1, 4):
            await self.upsert(
                status='success',
                external_run_id=None,
                timestamp=NOW + datetime.timedelta(hours=offset),
            )

        capped = await deployments.deployments_by_project(
            self.graph, [PROJECT_ID], limit=2
        )
        self.assertEqual({ENV}, {row.environment['slug'] for row in capped})

        rows = await deployments.latest_deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(
            {ENV, OTHER_ENV}, {row.environment['slug'] for row in rows}
        )

    async def test_latest_by_project_is_newest_per_environment(self) -> None:
        await self.upsert(status='failed', external_run_id=None, timestamp=NOW)
        await self.upsert(
            status='success',
            external_run_id=None,
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        rows = await deployments.latest_deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(rows))
        self.assertEqual('success', rows[0].event.status)

    async def test_latest_by_project_breaks_timestamp_ties(self) -> None:
        """A tie must not leave the answer up to AGE's row order.

        Two rollouts can share an environment's newest timestamp, and
        every caller keeps the first row it sees for an environment, so
        an unresolved tie would let the current release and status
        change between two identical requests.
        """
        await self.upsert(status='failed', external_run_id=None, timestamp=NOW)
        await self.upsert(
            status='success', external_run_id=None, timestamp=NOW
        )
        nodes = await self.nodes()
        self.assertEqual(2, len(nodes))
        expected = max(nodes, key=lambda node: node['id'])
        for _ in range(2):
            rows = await deployments.latest_deployments_by_project(
                self.graph, [PROJECT_ID]
            )
            self.assertEqual(1, len(rows))
            self.assertEqual(expected['status'], rows[0].event.status)

    async def test_latest_by_project_breaks_release_fan_out(self) -> None:
        """Two releases on one node must not fan out into two rows.

        The ``OPTIONAL MATCH`` for the release multiplies a deployment
        carrying two ``HAS_DEPLOYMENT`` edges, and neither the
        timestamp nor the deployment id separates those rows -- they
        are the same node.  Unlike a timestamp tie this is not
        hypothetical: 37 projects' current deployments have two
        releases attached in production.
        """
        result = await self.upsert(status='success')
        assert result is not None
        await self.graph.execute(
            """
            MATCH (p:Project {{id: {project_id}}})
            MATCH (d:Deployment {{id: {deployment_id}}})
            MERGE (r:Release {{id: {release_id}}})
            MERGE (p)-[:HAS_RELEASE]->(r)
            MERGE (r)-[:HAS_DEPLOYMENT]->(d)
            RETURN r.id AS id
            """,
            {
                'project_id': PROJECT_ID,
                'deployment_id': result.id,
                'release_id': OTHER_RELEASE_ID,
            },
            ['id'],
        )
        expected = max(RELEASE_ID, OTHER_RELEASE_ID)
        for _ in range(2):
            rows = await deployments.latest_deployments_by_project(
                self.graph, [PROJECT_ID]
            )
            self.assertEqual(1, len(rows))
            assert rows[0].release is not None
            self.assertEqual(expected, rows[0].release['id'])

    async def test_latest_released_skips_a_newer_orphan(self) -> None:
        """A newer release-less node must not blank the environment.

        An orphan is a deployment whose tag could not be resolved to a
        Release, not evidence that nothing is deployed -- and it never
        heals, because ``attach_release`` runs only over aged in-flight
        runs.  Taking the newest node and then discarding it for having
        no release would leave the environment reading "not deployed"
        for good with a perfectly good release one row down.
        """
        await self.upsert(
            status='success', external_run_id=None, timestamp=NOW
        )
        await self.upsert(
            status='in_progress',
            release_id=None,
            external_run_id=None,
            timestamp=NOW + datetime.timedelta(hours=1),
        )

        # The unfiltered reader still answers with the true newest, which
        # is what scoring a deployment's status wants.
        newest = await deployments.latest_deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(newest))
        self.assertIsNone(newest[0].release)
        self.assertEqual('in_progress', newest[0].event.status)

        rows = await deployments.latest_released_deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(rows))
        assert rows[0].release is not None
        self.assertEqual(RELEASE_ID, rows[0].release['id'])
        self.assertEqual('success', rows[0].event.status)

    async def test_latest_released_ignores_a_newer_failed_close_out(
        self,
    ) -> None:
        """A superseded rollout's close-out must not win the pointer.

        The exact production shape: a release goes out and succeeds,
        a newer release supersedes it, and only then does the older
        deployment get closed out -- by the sweeper, from a remote
        status stamped when the *successor* went live.  That write is
        the newest one in the environment, so ranking on recency alone
        handed production back to the release it had already replaced.
        """
        await self.add_release(OTHER_RELEASE_ID)
        await self.upsert(
            status='success',
            release_id=OTHER_RELEASE_ID,
            external_run_id='newer-run',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        await self.upsert(
            status='failed',
            note='closed by sweeper: run cancelled',
            external_run_id='older-run',
            timestamp=NOW + datetime.timedelta(hours=2),
        )

        rows = await deployments.latest_released_deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(rows))
        assert rows[0].release is not None
        self.assertEqual(OTHER_RELEASE_ID, rows[0].release['id'])
        self.assertEqual('success', rows[0].event.status)

    async def test_latest_released_ignores_a_newer_rolled_back(self) -> None:
        """``rolled_back`` says outright that it is not serving."""
        await self.add_release(OTHER_RELEASE_ID)
        await self.upsert(
            status='success',
            release_id=OTHER_RELEASE_ID,
            external_run_id='newer-run',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        await self.upsert(
            status='rolled_back',
            external_run_id='older-run',
            timestamp=NOW + datetime.timedelta(hours=2),
        )

        rows = await deployments.latest_released_deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(rows))
        assert rows[0].release is not None
        self.assertEqual(OTHER_RELEASE_ID, rows[0].release['id'])

    async def test_latest_released_still_surfaces_a_rollout_in_flight(
        self,
    ) -> None:
        """Excluding failures must not also hide a live rollout.

        ``_hydrate_release_train`` selects ``pending``/``in_progress``
        events to poll and self-heal, so filtering the reader down to
        ``success`` would strand every in-flight deployment with the
        null ``external_run_url`` that pass exists to fill in.
        """
        await self.add_release(OTHER_RELEASE_ID)
        await self.upsert(
            status='success', external_run_id='older-run', timestamp=NOW
        )
        await self.upsert(
            status='in_progress',
            release_id=OTHER_RELEASE_ID,
            external_run_id='newer-run',
            timestamp=NOW + datetime.timedelta(hours=1),
        )

        rows = await deployments.latest_released_deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(rows))
        assert rows[0].release is not None
        self.assertEqual(OTHER_RELEASE_ID, rows[0].release['id'])
        self.assertEqual('in_progress', rows[0].event.status)

    async def test_latest_released_empty_without_ids(self) -> None:
        self.assertEqual(
            [],
            await deployments.latest_released_deployments_by_project(
                self.graph, []
            ),
        )

    async def test_latest_by_project_carries_release(self) -> None:
        await self.upsert(status='success')
        rows = await deployments.latest_deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(rows))
        assert rows[0].release is not None
        self.assertEqual(RELEASE_ID, rows[0].release['id'])

    async def test_latest_by_project_empty_without_ids(self) -> None:
        self.assertEqual(
            [], await deployments.latest_deployments_by_project(self.graph, [])
        )


class CurrentAndLatestTests(DeploymentNodeTestCase):
    """The reader both "current release" surfaces derive from.

    Every case here is a row of the plan's test matrix: what the
    provider serves is the newest attempt whose *latest* status is
    success, and the newest attempt of any status is reported beside it
    rather than in place of it.
    """

    async def _add_release(self) -> None:
        await self.add_release(OTHER_RELEASE_ID)

    async def _state(self) -> deployments.EnvironmentReleaseState:
        rows = await deployments.current_and_latest_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(rows))
        return rows[0]

    async def test_failed_attempt_does_not_displace_a_success(self) -> None:
        """Matrix 1: the newest attempt failed."""
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        await self.upsert(
            status='failed',
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        state = await self._state()
        assert state.current is not None
        self.assertEqual('1', state.current.event.external_run_id)
        self.assertEqual('success', state.current.event.status)
        self.assertEqual('2', state.latest.event.external_run_id)
        self.assertEqual('failed', state.latest.event.status)

    async def test_older_attempt_failed_late_is_not_news(self) -> None:
        # 3.4.3 starts, 3.4.4 starts and succeeds, then 3.4.3 is closed
        # as failed (e.g. by the stuck-deployment sweep).  Its last
        # change is the newest, but it started first: nothing to report.
        await self._add_release()
        await self.upsert(
            status='in_progress',
            release_id=OTHER_RELEASE_ID,
            external_run_id='1',
            timestamp=NOW,
        )
        await self.upsert(
            status='success',
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        await self.upsert(
            status='failed',
            release_id=OTHER_RELEASE_ID,
            external_run_id='1',
            timestamp=NOW + datetime.timedelta(hours=2),
        )
        state = await self._state()
        assert state.current is not None
        self.assertEqual('2', state.current.event.external_run_id)
        self.assertEqual(state.current, state.latest)

    async def test_older_attempt_failed_late_does_not_hide_newer(
        self,
    ) -> None:
        # Run 1 starts, run 2 succeeds, run 3 starts, then run 1 fails
        # late.  Run 3 is the newest attempt and must stay the latest.
        await self._add_release()
        await self.upsert(
            status='in_progress',
            release_id=OTHER_RELEASE_ID,
            external_run_id='1',
            timestamp=NOW,
        )
        await self.upsert(
            status='success',
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        await self.upsert(
            status='in_progress',
            release_id=OTHER_RELEASE_ID,
            external_run_id='3',
            timestamp=NOW + datetime.timedelta(hours=2),
        )
        await self.upsert(
            status='failed',
            release_id=OTHER_RELEASE_ID,
            external_run_id='1',
            timestamp=NOW + datetime.timedelta(hours=3),
        )
        state = await self._state()
        assert state.current is not None
        self.assertEqual('2', state.current.event.external_run_id)
        self.assertEqual('3', state.latest.event.external_run_id)
        self.assertEqual('in_progress', state.latest.event.status)

    async def test_simultaneous_rollouts_rank_run_ids_numerically(
        self,
    ) -> None:
        # Same timestamp, so the provider run id breaks the tie -- and
        # GitHub's ids are decimal, so 10 has to outrank 9.  Sorted as
        # text it did not, which made the one meaningful tie breaker no
        # better than the nanoids after it.
        await self.upsert(status='success', external_run_id='9', timestamp=NOW)
        await self.upsert(
            status='success', external_run_id='10', timestamp=NOW
        )
        state = await self._state()
        assert state.current is not None
        self.assertEqual('10', state.current.event.external_run_id)

    async def test_tied_start_keeps_the_newer_in_flight_run(self) -> None:
        # Run 10 outranks run 9 on the tie, so it stays the latest
        # attempt; a non-strict guard replaced it with the serving run.
        await self.upsert(status='success', external_run_id='9', timestamp=NOW)
        await self.upsert(
            status='in_progress', external_run_id='10', timestamp=NOW
        )
        state = await self._state()
        assert state.current is not None
        self.assertEqual('9', state.current.event.external_run_id)
        self.assertEqual('10', state.latest.event.external_run_id)

    async def test_pending_attempt_does_not_displace_a_success(self) -> None:
        """Matrix 2: the newest attempt is still in flight."""
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        await self.upsert(
            status='pending',
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        state = await self._state()
        assert state.current is not None
        self.assertEqual('1', state.current.event.external_run_id)
        self.assertEqual('pending', state.latest.event.status)

    async def test_newer_success_takes_over(self) -> None:
        """Matrix 3: a success of B inactivates A."""
        await self._add_release()
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        await self.upsert(
            status='success',
            release_id=OTHER_RELEASE_ID,
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        await self.upsert(
            status='rolled_back',
            external_run_id='1',
            timestamp=NOW + datetime.timedelta(hours=2),
        )
        state = await self._state()
        assert state.current is not None
        assert state.current.release is not None
        self.assertEqual(OTHER_RELEASE_ID, state.current.release['id'])
        # A started before B, so its late status change is not news.
        self.assertEqual(state.current, state.latest)

    async def test_rollback_is_a_new_success_of_the_old_release(self) -> None:
        """Matrix 4: rolling back means deploying A again."""
        await self._add_release()
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        await self.upsert(
            status='success',
            release_id=OTHER_RELEASE_ID,
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        await self.upsert(
            status='success',
            external_run_id='3',
            timestamp=NOW + datetime.timedelta(hours=2),
        )
        state = await self._state()
        assert state.current is not None
        assert state.current.release is not None
        self.assertEqual(RELEASE_ID, state.current.release['id'])
        self.assertEqual(state.current, state.latest)

    async def test_late_inactive_does_not_demote_a_newer_attempt(
        self,
    ) -> None:
        """Matrix 5: an old attempt of A goes inactive after a newer one."""
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        await self.upsert(
            status='success',
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        await self.upsert(
            status='rolled_back',
            external_run_id='1',
            timestamp=NOW + datetime.timedelta(hours=2),
        )
        state = await self._state()
        assert state.current is not None
        assert state.current.release is not None
        self.assertEqual('2', state.current.event.external_run_id)
        self.assertEqual(RELEASE_ID, state.current.release['id'])

    async def test_one_release_deployed_twice_is_stable(self) -> None:
        """Matrix 6: two attempts, one release, current unchanged."""
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        await self.upsert(
            status='success',
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        self.assertEqual(2, len(await self.nodes()))
        state = await self._state()
        assert state.current is not None
        assert state.current.release is not None
        self.assertEqual(RELEASE_ID, state.current.release['id'])
        self.assertEqual(state.current, state.latest)

    async def test_newest_of_two_active_deployments_wins(self) -> None:
        """Matrix 11: the provider left both deployments active.

        Imbi's policy is the newest attempt whose latest status is
        success, whatever else the provider still calls active.
        """
        await self._add_release()
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        await self.upsert(
            status='success',
            release_id=OTHER_RELEASE_ID,
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        state = await self._state()
        assert state.current is not None
        assert state.current.release is not None
        self.assertEqual(OTHER_RELEASE_ID, state.current.release['id'])
        self.assertEqual(state.current, state.latest)

    async def test_in_flight_orphan_is_the_latest_attempt(self) -> None:
        """An in-flight rollout with no Release still gates a deploy.

        The newest in-flight orphan is *latest* with the tag from the
        node.  A terminal orphan is not a candidate, even when newer.
        """
        await self.upsert(
            status='in_progress',
            release_id=None,
            external_run_id='orphan-old',
            release_tag='1.0.0',
            timestamp=NOW,
        )
        await self.upsert(
            status='pending',
            release_id=None,
            external_run_id='orphan-new',
            external_run_url='https://example.com/runs/2',
            release_tag='1.1.0',
            release_committish='abc1234',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        await self.upsert(
            status='failed',
            release_id=None,
            external_run_id='orphan-done',
            timestamp=NOW + datetime.timedelta(hours=2),
        )
        state = await self._state()
        self.assertIsNone(state.current)
        self.assertEqual('orphan-new', state.latest.event.external_run_id)
        self.assertEqual(
            'https://example.com/runs/2', state.latest.event.external_run_url
        )
        self.assertEqual(
            {'tag': '1.1.0', 'committish': 'abc1234'}, state.latest.release
        )

    async def test_orphan_after_a_success_is_latest_not_current(
        self,
    ) -> None:
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        await self.upsert(
            status='in_progress',
            release_id=None,
            external_run_id='2',
            release_tag='1.1.0',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        state = await self._state()
        assert state.current is not None
        self.assertEqual('1', state.current.event.external_run_id)
        self.assertEqual('2', state.latest.event.external_run_id)

    async def test_orphan_older_than_a_released_attempt_is_not_latest(
        self,
    ) -> None:
        await self.upsert(
            status='in_progress',
            release_id=None,
            external_run_id='1',
            timestamp=NOW,
        )
        await self.upsert(
            status='failed',
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        state = await self._state()
        self.assertEqual('2', state.latest.event.external_run_id)

    async def test_no_success_leaves_current_unset(self) -> None:
        await self.upsert(status='failed', external_run_id='1', timestamp=NOW)
        state = await self._state()
        self.assertIsNone(state.current)
        self.assertEqual('failed', state.latest.event.status)

    async def test_empty_without_ids(self) -> None:
        self.assertEqual(
            [], await deployments.current_and_latest_by_project(self.graph, [])
        )


class LifecycleTests(DeploymentNodeTestCase):
    async def test_close_in_flight_marks_terminal(self) -> None:
        await self.upsert(status='in_progress')
        closed = await deployments.close_in_flight(
            self.graph,
            project_id=PROJECT_ID,
            release_id=RELEASE_ID,
            env_slug=ENV,
            status='failed',
            note='promote abandoned',
            source='promote-queue',
        )
        self.assertEqual(1, len(closed))
        node = (await self.nodes())[0]
        self.assertEqual('failed', node['status'])
        self.assertEqual('promote abandoned', node['note'])
        self.assertEqual(
            ['in_progress', 'failed'],
            [entry['status'] for entry in node['history']],
        )

    async def test_close_in_flight_skips_deployments_outside_window(
        self,
    ) -> None:
        # #1401: a newer promote's deployment, created after the
        # abandon, stays in flight.
        await self.upsert(external_run_id='old', timestamp=NOW)
        later = NOW + datetime.timedelta(minutes=5)
        await self.upsert(external_run_id='new', timestamp=later)
        closed = await deployments.close_in_flight(
            self.graph,
            project_id=PROJECT_ID,
            release_id=RELEASE_ID,
            env_slug=ENV,
            status='failed',
            created_after=(NOW - datetime.timedelta(minutes=1)).isoformat(),
            created_before=(NOW + datetime.timedelta(minutes=1)).isoformat(),
        )
        self.assertEqual(1, len(closed))
        statuses = {
            node['external_run_id']: node['status']
            for node in await self.nodes()
        }
        self.assertEqual({'old': 'failed', 'new': 'in_progress'}, statuses)

    async def test_close_in_flight_normalizes_bounds(self) -> None:
        # ``Z`` sorts after ``+`` and ``.``: unnormalized, a node half a
        # second after the bound passed ``created_at < bound``.
        await self.upsert(timestamp=NOW + datetime.timedelta(seconds=0.5))
        closed = await deployments.close_in_flight(
            self.graph,
            project_id=PROJECT_ID,
            release_id=RELEASE_ID,
            env_slug=ENV,
            status='failed',
            created_before=NOW.strftime('%Y-%m-%dT%H:%M:%SZ'),
        )
        self.assertEqual([], closed)

    async def test_close_in_flight_leaves_terminal_alone(self) -> None:
        await self.upsert(status='success')
        closed = await deployments.close_in_flight(
            self.graph,
            project_id=PROJECT_ID,
            release_id=RELEASE_ID,
            env_slug=ENV,
            status='failed',
        )
        self.assertEqual([], closed)
        self.assertEqual('success', (await self.nodes())[0]['status'])

    async def test_stuck_selects_only_aged_in_flight_runs(self) -> None:
        old = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        await self.upsert(status='in_progress', timestamp=old)
        await self.upsert(
            status='in_progress', external_run_id='fresh', timestamp=NOW
        )
        await self.upsert(
            status='success', external_run_id='done', timestamp=old
        )
        await self.upsert(
            status='in_progress', external_run_id=None, timestamp=old
        )
        stuck = await deployments.stuck_deployments(
            self.graph,
            project_id=PROJECT_ID,
            cutoff=datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC),
        )
        self.assertEqual(1, len(stuck))
        self.assertEqual('4242', stuck[0].external_run_id)
        self.assertEqual(RELEASE_ID, stuck[0].release_id)
        self.assertEqual(ENV, stuck[0].env_slug)
        self.assertEqual(ORG, stuck[0].org_slug)

    async def test_stuck_reports_an_unattached_deployment(self) -> None:
        old = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        await self.upsert(
            status='in_progress',
            release_id=None,
            release_tag='1.2.3',
            release_committish='abc1234',
            timestamp=old,
        )
        stuck = await deployments.stuck_deployments(
            self.graph,
            project_id=PROJECT_ID,
            cutoff=NOW,
        )
        self.assertEqual(1, len(stuck))
        self.assertIsNone(stuck[0].release_id)
        self.assertEqual('1.2.3', stuck[0].release_tag)
        self.assertEqual('abc1234', stuck[0].release_committish)

    async def test_attach_release(self) -> None:
        result = await self.upsert(release_id=None)
        assert result is not None
        self.assertTrue(
            await deployments.attach_release(
                self.graph,
                project_id=PROJECT_ID,
                deployment_id=result.id,
                release_id=RELEASE_ID,
            )
        )
        rows = await deployments.deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        assert rows[0].release is not None
        self.assertEqual(RELEASE_ID, rows[0].release['id'])

    async def test_attach_release_missing_release(self) -> None:
        result = await self.upsert(release_id=None)
        assert result is not None
        self.assertFalse(
            await deployments.attach_release(
                self.graph,
                project_id=PROJECT_ID,
                deployment_id=result.id,
                release_id='nope',
            )
        )


class SingleReleaseTests(DeploymentNodeTestCase):
    """One deployment belongs to one release, tagged for preference.

    Two writers can resolve the same rollout to different ``Release``
    nodes -- a deploy of the untagged "Deploy <branch>" placeholder, and
    the tagged release the gateway creates for the tag that rollout
    carries.  ``MERGE`` alone left both edges on the node, which fanned
    every reader out into two rows and made "what does this environment
    run" a coin flip on the release nanoid.
    """

    async def test_a_new_release_moves_the_edge(self) -> None:
        await self.add_release(OTHER_RELEASE_ID, tag='2.0.0')
        first = await self.upsert(status='in_progress')
        second = await self.upsert(
            status='success', release_id=OTHER_RELEASE_ID
        )
        assert first is not None
        assert second is not None
        self.assertEqual(first.id, second.id)
        self.assertEqual(
            [OTHER_RELEASE_ID], await self.attached_releases(second.id)
        )
        rows = await deployments.deployments_by_project(
            self.graph, [PROJECT_ID]
        )
        self.assertEqual(1, len(rows))

    async def test_untagged_release_does_not_displace_a_tagged_one(
        self,
    ) -> None:
        """Arrival order must not decide which release is reported.

        The untagged placeholder is what the *commit* was deployed as;
        the tagged release names it.  A late-arriving placeholder write
        -- resync, or the sweeper attaching by committish -- would
        otherwise blank the tag the UI shows for the environment.
        """
        await self.add_release(RELEASE_ID, tag='2.0.0')
        await self.add_release(OTHER_RELEASE_ID)
        first = await self.upsert(status='in_progress')
        second = await self.upsert(
            status='success', release_id=OTHER_RELEASE_ID
        )
        self.assertIsNotNone(first)
        assert second is not None
        self.assertEqual([RELEASE_ID], await self.attached_releases(second.id))
        # Losing the edge must not cost the writer its status write: the
        # rollout still happened, and the tail's SET is what records it.
        # A closing filter on the surviving edge (rather than
        # ``attach_release``'s ``EXISTS``) would empty the pipeline here
        # and drop the transition silently.
        node = (await self.nodes())[0]
        self.assertEqual('success', node['status'])
        self.assertEqual(
            ['in_progress', 'success'],
            [entry['status'] for entry in node['history']],
        )

    async def test_attach_release_moves_the_edge(self) -> None:
        await self.add_release(OTHER_RELEASE_ID, tag='2.0.0')
        result = await self.upsert(status='in_progress')
        assert result is not None
        self.assertTrue(
            await deployments.attach_release(
                self.graph,
                project_id=PROJECT_ID,
                deployment_id=result.id,
                release_id=OTHER_RELEASE_ID,
            )
        )
        self.assertEqual(
            [OTHER_RELEASE_ID], await self.attached_releases(result.id)
        )

    async def test_attach_release_keeps_a_tagged_release(self) -> None:
        await self.add_release(RELEASE_ID, tag='2.0.0')
        await self.add_release(OTHER_RELEASE_ID)
        result = await self.upsert(status='in_progress')
        assert result is not None
        # A rejected attachment is not an attachment: the sweeper counts
        # the return value, so it has to say the edge did not land.
        self.assertFalse(
            await deployments.attach_release(
                self.graph,
                project_id=PROJECT_ID,
                deployment_id=result.id,
                release_id=OTHER_RELEASE_ID,
            )
        )
        self.assertEqual([RELEASE_ID], await self.attached_releases(result.id))


class OriginTests(DeploymentNodeTestCase):
    async def test_origin_records_the_creating_writer(self) -> None:
        await self.upsert(status='in_progress', source='promote')
        await self.upsert(status='success', source='gateway')
        node = (await self.nodes())[0]
        # Create-only: the webhook confirming a promote's rollout does
        # not make the deployment the webhook's.
        self.assertEqual('promote', node['origin'])
        self.assertEqual(
            ['promote', 'gateway'],
            [entry['source'] for entry in node['history']],
        )

    async def test_stuck_reports_the_origin(self) -> None:
        await self.upsert(
            status='in_progress',
            source='promote',
            timestamp=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        )
        stuck = await deployments.stuck_deployments(
            self.graph, project_id=PROJECT_ID, cutoff=NOW
        )
        self.assertEqual('promote', stuck[0].origin)


class DeploymentStateTests(DeploymentNodeTestCase):
    """``Project.deployment_state`` follows every write (issue #998)."""

    async def stored(self) -> dict[str, typing.Any] | None:
        rows = await self.graph.execute(
            'MATCH (p:Project) WHERE p.id = {project_id}'
            ' RETURN p.deployment_state AS state',
            {'project_id': PROJECT_ID},
            ['state'],
        )
        raw = graph.parse_agtype(rows[0]['state'])
        return json.loads(raw) if isinstance(raw, str) else None

    async def test_upsert_stores_current_and_latest(self) -> None:
        first = await self.upsert(
            status='success', external_run_id='1', timestamp=NOW
        )
        second = await self.upsert(
            status='failed',
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        assert first is not None and second is not None
        self.assertEqual(
            {ENV: {'current': first.id, 'latest': second.id}},
            await self.stored(),
        )
        # Nothing changed since the last write, so nothing to store.
        self.assertFalse(
            await deployments.sync_deployment_state(self.graph, PROJECT_ID)
        )

    async def test_moved_deployment_leaves_its_old_environment(self) -> None:
        await self.graph.execute(
            """
            MATCH (o:Organization {{slug: {org}}})
            MERGE (e:Environment {{slug: {env}}})
            MERGE (e)-[:BELONGS_TO]->(o)
            RETURN e.slug AS slug
            """,
            {'org': ORG, 'env': OTHER_ENV},
            ['slug'],
        )
        await self.upsert(status='success', external_run_id='1')
        moved = await self.upsert(
            status='success', external_run_id='1', env_slug=OTHER_ENV
        )
        assert moved is not None
        self.assertEqual(
            {OTHER_ENV: {'current': moved.id, 'latest': moved.id}},
            await self.stored(),
        )

    async def test_close_in_flight_refreshes(self) -> None:
        started = await self.upsert(status='in_progress', external_run_id='1')
        assert started is not None
        self.assertEqual(
            {ENV: {'current': None, 'latest': started.id}},
            await self.stored(),
        )
        await deployments.close_in_flight(
            self.graph,
            project_id=PROJECT_ID,
            release_id=RELEASE_ID,
            env_slug=ENV,
            status='success',
        )
        self.assertEqual(
            {ENV: {'current': started.id, 'latest': started.id}},
            await self.stored(),
        )

    async def test_sync_detects_a_write_without_refresh(self) -> None:
        written = await self.upsert(status='success', external_run_id='1')
        assert written is not None
        await self.graph.execute(
            'MATCH (p:Project)<-[:BELONGS_TO]-(d:Deployment)'
            " WHERE p.id = {project_id} SET d.status = 'failed'"
            ' RETURN d.id AS id',
            {'project_id': PROJECT_ID},
            ['id'],
        )
        before = await self.stored()
        # A dry run reports the difference and writes nothing.
        self.assertTrue(
            await deployments.sync_deployment_state(
                self.graph, PROJECT_ID, dry_run=True
            )
        )
        self.assertEqual(before, await self.stored())
        self.assertTrue(
            await deployments.sync_deployment_state(self.graph, PROJECT_ID)
        )
        self.assertEqual(
            {ENV: {'current': None, 'latest': written.id}},
            await self.stored(),
        )
        self.assertFalse(
            await deployments.sync_deployment_state(self.graph, PROJECT_ID)
        )

    async def test_stale_projects_skips_a_current_state(self) -> None:
        # #1286: the hourly backfill must not queue a current project.
        await self.upsert(status='success', external_run_id='1')
        self.assertEqual(
            [],
            await deployments.stale_deployment_state_projects(
                self.graph, [PROJECT_ID, 'no-such-project']
            ),
        )

    async def test_stale_projects_finds_a_write_without_refresh(self) -> None:
        await self.upsert(status='success', external_run_id='1')
        await self.graph.execute(
            'MATCH (p:Project)<-[:BELONGS_TO]-(d:Deployment)'
            " WHERE p.id = {project_id} SET d.status = 'failed'"
            ' RETURN d.id AS id',
            {'project_id': PROJECT_ID},
            ['id'],
        )
        self.assertEqual(
            [PROJECT_ID],
            await deployments.stale_deployment_state_projects(
                self.graph, [PROJECT_ID]
            ),
        )
        await deployments.sync_deployment_state(self.graph, PROJECT_ID)
        self.assertEqual(
            [],
            await deployments.stale_deployment_state_projects(
                self.graph, [PROJECT_ID]
            ),
        )

    async def test_sync_refuses_a_deployment_without_an_id(self) -> None:
        await self.upsert(status='success', external_run_id='1')
        before = await self.stored()
        combine = deployments._combine_states

        def without_ids(
            *rows: list[dict[str, typing.Any]],
        ) -> list[deployments.EnvironmentReleaseState]:
            return [
                entry._replace(latest=entry.latest._replace(id=None))
                for entry in combine(*rows)
            ]

        with (
            mock.patch.object(deployments, '_combine_states', without_ids),
            self.assertRaisesRegex(ValueError, PROJECT_ID),
        ):
            await deployments.sync_deployment_state(self.graph, PROJECT_ID)
        self.assertEqual(before, await self.stored())

    async def test_failed_refresh_removes_the_stale_state(self) -> None:
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        self.assertIsNotNone(await self.stored())
        # The next write commits, but its refresh fails.
        with (
            mock.patch.object(
                deployments,
                'sync_deployment_state',
                mock.AsyncMock(side_effect=RuntimeError('lock timeout')),
            ),
            self.assertLogs(deployments.LOGGER, 'ERROR'),
        ):
            await self.upsert(
                status='success',
                external_run_id='2',
                timestamp=NOW + datetime.timedelta(hours=1),
            )
        self.assertIsNone(await self.stored())
        # The reader falls back, so it shows the new deployment.
        self.assertEqual(
            await deployments.current_and_latest_by_project(
                self.graph, [PROJECT_ID]
            ),
            await deployments.current_and_latest_from_state(
                self.graph, [PROJECT_ID]
            ),
        )

    async def linked(self) -> int:
        rows = await self.graph.execute(
            """
            MATCH (:Project {{id: {project_id}}})
                  -[l:DEPLOYED_IN]->(:Environment {{slug: {env}}})
            RETURN count(l) AS n
            """,
            {'project_id': PROJECT_ID, 'env': ENV},
            ['n'],
        )
        return int(graph.parse_agtype(rows[0]['n']))

    async def test_success_links_environment_in_the_upsert(self) -> None:
        await self.upsert(status='failed', external_run_id='1')
        self.assertEqual(0, await self.linked())
        await self.upsert(status='success', external_run_id='1')
        await self.upsert(status='success', external_run_id=None)
        self.assertEqual(1, await self.linked())


class StateReaderTests(DeploymentNodeTestCase):
    """``current_and_latest_from_state`` answers like the reader."""

    async def both(
        self,
    ) -> tuple[
        list[deployments.EnvironmentReleaseState],
        list[deployments.EnvironmentReleaseState],
    ]:
        return (
            await deployments.current_and_latest_by_project(
                self.graph, [PROJECT_ID]
            ),
            await deployments.current_and_latest_from_state(
                self.graph, [PROJECT_ID]
            ),
        )

    async def test_matches_the_reader(self) -> None:
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        await self.upsert(
            status='failed',
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        old, new = await self.both()
        self.assertEqual(old, new)

    async def test_in_flight_orphan_keeps_its_recorded_release(self) -> None:
        await self.upsert(status='success', external_run_id='1', timestamp=NOW)
        await self.upsert(
            status='in_progress',
            release_id=None,
            release_tag='1.0.0',
            release_committish='abc1234',
            external_run_id='2',
            timestamp=NOW + datetime.timedelta(hours=1),
        )
        old, new = await self.both()
        self.assertEqual(old, new)
        self.assertEqual(
            {'tag': '1.0.0', 'committish': 'abc1234'}, new[0].latest.release
        )

    async def test_two_releases_keep_the_highest_release_id(self) -> None:
        await self.add_release(OTHER_RELEASE_ID, tag='2.0.0')
        await self.upsert(status='success', external_run_id='1')
        # The single-release rule stops writers doing this; build it raw
        # to check the tie-break both readers share.
        await self.graph.execute(
            'MATCH (r:Release), (d:Deployment)'
            ' WHERE r.id = {release_id} AND d.external_run_id = {run}'
            ' MERGE (r)-[:HAS_DEPLOYMENT]->(d) RETURN d.id AS id',
            {'release_id': OTHER_RELEASE_ID, 'run': '1'},
            ['id'],
        )
        old, new = await self.both()
        self.assertEqual(old, new)
        assert new[0].current is not None and new[0].current.release
        self.assertEqual(
            max(RELEASE_ID, OTHER_RELEASE_ID), new[0].current.release['id']
        )

    async def test_deleted_environment_does_not_show(self) -> None:
        await self.upsert(status='success', external_run_id='1')
        await self.graph.execute(
            'MATCH (e:Environment) WHERE e.slug = {env}'
            ' DETACH DELETE e RETURN 1 AS ok',
            {'env': ENV},
            ['ok'],
        )
        old, new = await self.both()
        self.assertEqual([], old)
        self.assertEqual([], new)

    async def test_project_without_state_falls_back(self) -> None:
        await self.upsert(status='success', external_run_id='1')
        await self.graph.execute(
            'MATCH (p:Project) WHERE p.id = {project_id}'
            ' REMOVE p.deployment_state RETURN p.id AS id',
            {'project_id': PROJECT_ID},
            ['id'],
        )
        old, new = await self.both()
        self.assertEqual(1, len(new))
        self.assertEqual(old, new)

    async def test_another_projects_ids_do_not_show(self) -> None:
        await self.upsert(status='success', external_run_id='1')
        # A second project whose stored state names the first project's
        # deployments.
        await self.graph.execute(
            'MATCH (p:Project) WHERE p.id = {project_id}'
            ' CREATE (o:Project {{id: {other},'
            ' deployment_state: p.deployment_state}})'
            ' RETURN o.id AS id',
            {'project_id': PROJECT_ID, 'other': OTHER_PROJECT_ID},
            ['id'],
        )
        self.assertEqual(
            [],
            await deployments.current_and_latest_from_state(
                self.graph, [OTHER_PROJECT_ID]
            ),
        )

    async def test_no_projects(self) -> None:
        self.assertEqual(
            [],
            await deployments.current_and_latest_from_state(self.graph, []),
        )


class FieldsTests(DeploymentNodeTestCase):
    """The blueprint properties of a ``Deployment`` node."""

    TEAM = 'test-deployments-team'

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.graph.execute(
            """
            MATCH (p:Project {{id: {project_id}}})
            MATCH (o:Organization {{slug: {org}}})
            MERGE (t:Team {{slug: {team}}})
            MERGE (t)-[:BELONGS_TO]->(o)
            MERGE (p)-[:OWNED_BY]->(t)
            RETURN t.slug AS slug
            """,
            {'project_id': PROJECT_ID, 'org': ORG, 'team': self.TEAM},
            ['slug'],
        )

    async def asyncTearDown(self) -> None:
        await self.graph.execute(
            'MATCH (t:Team {{slug: {team}}}) DETACH DELETE t RETURN 1 AS ok',
            {'team': self.TEAM},
            ['ok'],
        )
        await super().asyncTearDown()

    async def fields(
        self, deployment_id: str, **kwargs: typing.Any
    ) -> typing.Any:
        args = {
            'org_slug': ORG,
            'project_id': PROJECT_ID,
            'env_slug': ENV,
            'deployment_id': deployment_id,
        }
        args.update(kwargs)
        return await deployments.get_fields(self.graph, **args)

    async def set_fields(
        self, deployment_id: str, changes: dict[str, typing.Any]
    ) -> dict[str, typing.Any]:
        def update(stored: dict[str, typing.Any]) -> dict[str, typing.Any]:
            merged = {**stored, **changes}
            return {k: v for k, v in merged.items() if v is not None}

        return await deployments.update_fields(
            self.graph, deployment_id, update
        )

    async def test_set_and_read_back(self) -> None:
        result = await self.upsert()
        assert result is not None
        snapshots = {'2026-11-24T10:00:00Z': {'error_count': 3}}
        await self.set_fields(result.id, {'monitoring': snapshots})
        stored = await self.set_fields(result.id, {'verdict': 'healthy'})
        expected = {'monitoring': snapshots, 'verdict': 'healthy'}
        self.assertEqual(stored, expected)
        node = await self.fields(result.id)
        assert node is not None
        self.assertEqual(node.fields, expected)
        self.assertEqual(node.status, 'in_progress')
        self.assertEqual(node.project_types, [])
        # The blueprint values never touch the properties of the writers.
        [props] = await self.nodes()
        self.assertEqual(props['status'], 'in_progress')

    async def test_none_removes_the_property(self) -> None:
        result = await self.upsert()
        assert result is not None
        await self.set_fields(result.id, {'verdict': 'x'})
        await self.set_fields(result.id, {'verdict': None})
        node = await self.fields(result.id)
        assert node is not None
        self.assertEqual(node.fields, {})

    async def test_concurrent_updates_keep_every_change(self) -> None:
        result = await self.upsert()
        assert result is not None
        await asyncio.gather(
            *(self.set_fields(result.id, {f'k{i}': i}) for i in range(5))
        )
        node = await self.fields(result.id)
        assert node is not None
        self.assertEqual(node.fields, {f'k{i}': i for i in range(5)})

    async def test_an_update_that_raises_writes_nothing(self) -> None:
        result = await self.upsert()
        assert result is not None
        await self.set_fields(result.id, {'verdict': 'x'})

        def fail(stored: dict[str, typing.Any]) -> dict[str, typing.Any]:
            raise ValueError(stored)

        with self.assertRaises(ValueError):
            await deployments.update_fields(self.graph, result.id, fail)
        node = await self.fields(result.id)
        assert node is not None
        self.assertEqual(node.fields, {'verdict': 'x'})

    async def test_other_org_or_environment_is_none(self) -> None:
        result = await self.upsert()
        assert result is not None
        self.assertIsNone(await self.fields(result.id, org_slug='other'))
        self.assertIsNone(await self.fields(result.id, env_slug=OTHER_ENV))


class MergeEventsTests(unittest.TestCase):
    def test_naive_legacy_timestamps_sort_alongside_node_ones(self) -> None:
        """A legacy entry written without an offset must not raise.

        The array stored whatever its writer produced; the node always
        stores aware UTC.  Comparing the two is a ``TypeError`` unless
        the naive one is read as UTC.
        """
        from imbi.common import models

        naive = models.DeploymentEvent(
            timestamp=datetime.datetime(2026, 1, 1),  # noqa: DTZ001
            status='pending',
        )
        aware = models.DeploymentEvent(
            timestamp=datetime.datetime(2026, 2, 1, tzinfo=datetime.UTC),
            status='success',
        )
        self.assertEqual(
            [naive, aware], deployments.merge_events([aware], [naive])
        )

    def test_one_run_in_both_shapes_collapses_to_the_newest(self) -> None:
        """A rollout can exist as an array entry and as a node.

        It started before the node cutover and a later webhook wrote it
        as a node; returning it twice would double-count one rollout.
        """
        from imbi.common import models

        legacy = models.DeploymentEvent(
            timestamp=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
            status='in_progress',
            external_run_id='42',
        )
        node = models.DeploymentEvent(
            timestamp=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC),
            status='success',
            external_run_id='42',
        )
        other = models.DeploymentEvent(
            timestamp=datetime.datetime(2026, 1, 3, tzinfo=datetime.UTC),
            status='success',
        )
        self.assertEqual(
            [node, other], deployments.merge_events([legacy, other], [node])
        )

    def test_orders_by_timestamp(self) -> None:
        from imbi.common import models

        older = models.DeploymentEvent(
            timestamp=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
            status='pending',
        )
        newer = models.DeploymentEvent(
            timestamp=datetime.datetime(2026, 2, 1, tzinfo=datetime.UTC),
            status='success',
        )
        self.assertEqual(
            [older, newer], deployments.merge_events([newer], [older])
        )

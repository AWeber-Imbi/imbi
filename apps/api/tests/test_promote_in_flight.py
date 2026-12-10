"""A reclaimed promote job finds the deployment it already started.

Runs against the live graph: the guard is a Cypher filter.
"""

import datetime
import unittest

import dotenv

from imbi.api.endpoints import project_deployments
from imbi.api.release_promote import service
from imbi.common import deployments, graph

dotenv.load_dotenv()

ORG = 'test-promote-in-flight-org'
PROJECT_ID = 'test-promote-in-flight-project'
RELEASE_ID = 'test-promote-in-flight-release'
ENV = 'test-promote-in-flight-env'
REQUESTED = datetime.datetime(2026, 12, 4, 12, tzinfo=datetime.UTC)


class InFlightDeploymentTests(unittest.IsolatedAsyncioTestCase):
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
            ('Release', 'id', RELEASE_ID),
            ('Environment', 'slug', ENV),
            ('Organization', 'slug', ORG),
        ):
            await self.graph.execute(
                f'MATCH (n:{label} {{{{{key}: {{value}}}}}}) '
                'DETACH DELETE n RETURN 1 AS ok',
                {'value': value},
                ['ok'],
            )

    async def _deployment(
        self,
        status: deployments.DeploymentStatus,
        at: datetime.datetime,
        source: str = 'promote',
    ) -> None:
        await deployments.upsert_deployment(
            self.graph,
            org_slug=ORG,
            project_id=PROJECT_ID,
            env_slug=ENV,
            release_id=RELEASE_ID,
            status=status,
            external_run_id='run-1',
            timestamp=at,
            source=source,
        )

    async def _find(self, requested_at: str) -> object:
        return await project_deployments._in_flight_deployment(
            self.graph,
            project_id=PROJECT_ID,
            release_id=RELEASE_ID,
            env_slug=ENV,
            requested_at=requested_at,
        )

    async def test_finds_its_own_finished_deployment(self) -> None:
        # SYN-2: the webhook set the deployment to success before the
        # reclaimed job got here.  It is still this promote's.
        await self._deployment(
            'success', REQUESTED + datetime.timedelta(minutes=5)
        )
        run = await self._find(REQUESTED.isoformat())
        self.assertIsNotNone(run)

    async def test_ignores_an_earlier_promotes_deployment(self) -> None:
        await self._deployment(
            'success', REQUESTED - datetime.timedelta(days=1)
        )
        self.assertIsNone(await self._find(REQUESTED.isoformat()))

    async def test_a_job_without_requested_at_ignores_terminal(self) -> None:
        await self._deployment(
            'success', REQUESTED + datetime.timedelta(minutes=5)
        )
        self.assertIsNone(await self._find(''))

    async def test_finds_its_deployment_a_webhook_created(self) -> None:
        # #1390: the gateway webhook created the node before the
        # watcher recorded the run, so it carries the webhook's origin.
        await self._deployment(
            'in_progress', REQUESTED + datetime.timedelta(minutes=5), 'gateway'
        )
        self.assertIsNotNone(await self._find(REQUESTED.isoformat()))

    async def test_a_job_without_requested_at_ignores_direct_deploys(
        self,
    ) -> None:
        await self._deployment(
            'in_progress', REQUESTED + datetime.timedelta(minutes=5), 'api'
        )
        self.assertIsNone(await self._find(''))

    async def test_does_not_adopt_a_direct_deploy(self) -> None:
        # A direct deploy Imbi recorded keeps its own deployer.
        await self._deployment(
            'in_progress', REQUESTED + datetime.timedelta(minutes=5), 'api'
        )
        self.assertIsNone(await self._find(REQUESTED.isoformat()))

    async def _fill(self) -> object:
        await self.graph.execute(
            service._FILL_PERFORMED_BY_QUERY,  # pyright: ignore[reportPrivateUsage]
            {
                'project_id': PROJECT_ID,
                'run_id': 'run-1',
                'requester': 'requester@example.com',
            },
            ['id'],
        )
        rows = await self.graph.execute(
            """
            MATCH (:Project {{id: {project_id}}})<-[:BELONGS_TO]-(d:Deployment)
            RETURN d.performed_by AS performed_by
            """,
            {'project_id': PROJECT_ID},
            ['performed_by'],
        )
        return graph.parse_agtype(rows[0]['performed_by'])

    async def test_close_out_fill_keeps_a_recorded_deployer(self) -> None:
        await deployments.upsert_deployment(
            self.graph,
            org_slug=ORG,
            project_id=PROJECT_ID,
            env_slug=ENV,
            release_id=RELEASE_ID,
            status='success',
            external_run_id='run-1',
            performed_by='remote-user',
            source='gateway',
        )
        self.assertEqual('remote-user', await self._fill())

    async def test_close_out_fill_names_the_requester(self) -> None:
        await self._deployment('success', REQUESTED, 'gateway')
        self.assertEqual('requester@example.com', await self._fill())

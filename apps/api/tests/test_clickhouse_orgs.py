"""``clickhouse_orgs.backfill`` against a live ClickHouse and graph."""

import datetime
import unittest
import uuid

from apps.api.tests import support
from imbi.api import clickhouse_orgs
from imbi.common import clickhouse, graph, iggy, models
from imbi.common.clickhouse import client


class BackfillTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # The client binds to the loop that opened it; take a private
        # instance, as test_document_reads_sql does.
        self._previous = client.Clickhouse._instance
        client.Clickhouse._instance = None
        self.addAsyncCleanup(self._restore_singleton)
        await clickhouse.initialize()
        await clickhouse.setup_schema()
        await graph.initialize()
        self.db = graph.Graph()
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        suffix = uuid.uuid4().hex
        self.org_id = f'org-{suffix}'
        self.project_id = f'project-{suffix}'
        self.gone_id = f'gone-{suffix}'
        await self.db.execute(
            'CREATE (o:Organization {{id: {org_id}, slug: {org_id},'
            ' name: {org_id}}})'
            ' CREATE (t:Team {{id: {org_id}, slug: {org_id},'
            ' name: {org_id}}})-[:BELONGS_TO]->(o)'
            ' CREATE (:Project {{id: {project_id}, slug: {project_id},'
            ' name: {project_id}}})-[:OWNED_BY]->(t)'
            ' RETURN 1 AS ok',
            {'org_id': self.org_id, 'project_id': self.project_id},
            ['ok'],
        )
        self.addAsyncCleanup(
            self.db.execute,
            'MATCH (n) WHERE n.id IN [{org_id}, {project_id}]'
            ' DETACH DELETE n RETURN 1 AS ok',
            {'org_id': self.org_id, 'project_id': self.project_id},
            ['ok'],
        )

    async def _restore_singleton(self) -> None:
        await clickhouse.aclose()
        client.Clickhouse._instance = self._previous

    async def _org_ids(self, table: str) -> dict[str, str]:
        rows = await clickhouse.query(
            f'SELECT project_id, organization_id FROM imbi.{table}'
            ' WHERE project_id IN {ids:Array(String)}',
            {'ids': [self.project_id, self.gone_id]},
        )
        return {str(r['project_id']): str(r['organization_id']) for r in rows}

    async def test_fills_rows_of_projects_in_the_graph(self) -> None:
        now = datetime.datetime.now(datetime.UTC)
        with support.sink_to_clickhouse():
            await iggy.publish(
                'commits',
                'github',
                [
                    models.CommitRecord(
                        project_id=project_id,
                        sha=uuid.uuid4().hex,
                        short_sha='abc1234',
                        ref='main',
                        message='m',
                        authored_at=now,
                        pushed_at=now,
                    )
                    for project_id in (self.project_id, self.gone_id)
                ],
            )
            # ``events`` has JSON columns, which a mutation must keep.
            await iggy.publish(
                'events',
                'projects',
                [
                    models.Event(
                        project_id=self.project_id,
                        integration='internal',
                        payload={'field': 'name'},
                    )
                ],
            )

            await iggy.publish_rows(
                'score_history',
                'scoring',
                [
                    {
                        'project_id': self.project_id,
                        'timestamp': now,
                        'score': 80.0,
                        'previous_score': 70.0,
                        'change_reason': 'attribute_change',
                        'breakdown': {},
                    }
                ],
            )

        self.assertGreaterEqual(await clickhouse_orgs.backfill(self.db), 3)
        filled = {self.project_id: self.org_id, self.gone_id: ''}
        self.assertEqual(filled, await self._org_ids('commits'))
        self.assertEqual(
            {self.project_id: self.org_id}, await self._org_ids('events')
        )
        self.assertEqual(
            {self.project_id: self.org_id}, await self._org_ids('score_latest')
        )
        # A second run changes nothing of these rows.
        await clickhouse_orgs.backfill(self.db)
        self.assertEqual(filled, await self._org_ids('commits'))
        latest = await clickhouse.query(
            'SELECT latest_score FROM imbi.score_latest'
            ' WHERE project_id = {id:String}',
            {'id': self.project_id},
        )
        self.assertEqual([{'latest_score': 80.0}], latest)

    async def test_score_latest_has_the_latest_organization(self) -> None:
        # A project that moved from org A to org B shows B, whichever
        # org ID sorts first.
        now = datetime.datetime.now(datetime.UTC)
        with support.sink_to_clickhouse():
            await iggy.publish_rows(
                'score_history',
                'scoring',
                [
                    {
                        'project_id': self.gone_id,
                        'timestamp': now + datetime.timedelta(seconds=age),
                        'score': 50.0,
                        'previous_score': 0.0,
                        'change_reason': 'attribute_change',
                        'breakdown': {},
                        'organization_id': org_id,
                    }
                    for age, org_id in ((0, 'zzz-org-a'), (1, 'aaa-org-b'))
                ],
            )
        await clickhouse_orgs.backfill(self.db)
        self.assertEqual(
            {self.gone_id: 'aaa-org-b'}, await self._org_ids('score_latest')
        )

    async def test_deletes_only_workflow_email_rows_with_no_org(self) -> None:
        entity = uuid.uuid4().hex
        now = datetime.datetime.now(datetime.UTC)

        def row(template: str, org_id: str) -> dict[str, object]:
            return {
                'sent_at': now,
                'template_name': template,
                'subject': 's',
                'status': 'sent',
                'to_email_hash': 'h',
                'to_email_domain': 'example.com',
                'related_entity_id': entity,
                'organization_id': org_id,
            }

        with support.sink_to_clickhouse():
            await iggy.publish_rows(
                'email_audit',
                'email',
                [
                    row('workflow', ''),
                    row('workflow', self.org_id),
                    row('password_reset', ''),
                ],
            )
        await clickhouse_orgs.backfill(self.db)
        rows = await clickhouse.query(
            'SELECT template_name, organization_id FROM imbi.email_audit'
            ' WHERE related_entity_id = {id:String}'
            ' ORDER BY template_name',
            {'id': entity},
        )
        self.assertEqual(
            [
                {'template_name': 'password_reset', 'organization_id': ''},
                {'template_name': 'workflow', 'organization_id': self.org_id},
            ],
            rows,
        )

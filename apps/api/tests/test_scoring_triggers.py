"""Tests for scoring recompute triggers."""

from __future__ import annotations

import unittest
from unittest import mock


class AffectedProjectsTests(unittest.IsolatedAsyncioTestCase):
    async def test_affected_projects_returns_ids(self) -> None:
        from imbi.api.scoring import queue
        from imbi.common.scoring import AttributePolicy

        policy = AttributePolicy(
            name='Lang',
            slug='lang',
            attribute_name='programming_language',
            weight=10,
            value_score_map={'Python': 100},
        )
        db = mock.AsyncMock()
        # blueprints.get_model returns model whose model_fields includes
        # the attribute_name.
        fake_model = mock.MagicMock()
        fake_model.model_fields = {'programming_language': object()}
        with mock.patch(
            'imbi.api.scoring.queue.blueprints.get_model',
            mock.AsyncMock(return_value=fake_model),
        ):
            db.execute = mock.AsyncMock(
                return_value=[{'id': 'p1'}, {'id': 'p2'}]
            )
            ids = await queue.affected_projects(db, policy)
        self.assertEqual(ids, ['p1', 'p2'])

    async def test_affected_projects_empty_when_attr_missing(self) -> None:
        from imbi.api.scoring import queue
        from imbi.common.scoring import AttributePolicy

        policy = AttributePolicy(
            name='Lang',
            slug='lang',
            attribute_name='nonexistent',
            weight=10,
            value_score_map={'a': 100},
        )
        db = mock.AsyncMock()
        fake_model = mock.MagicMock()
        fake_model.model_fields = {'name': object()}
        with mock.patch(
            'imbi.api.scoring.queue.blueprints.get_model',
            mock.AsyncMock(return_value=fake_model),
        ):
            ids = await queue.affected_projects(db, policy)
        self.assertEqual(ids, [])

    async def test_edge_attribute_policy_skips_attr_check(self) -> None:
        # The attribute lives on the DEPLOYED_IN edge, not the Project.
        from imbi.api.scoring import queue
        from imbi.common.scoring import EdgeAttributePolicy

        policy = EdgeAttributePolicy(
            name='URL', slug='url', attribute_name='url', weight=10
        )
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(return_value=[{'id': 'p1'}])
        with mock.patch(
            'imbi.api.scoring.queue.blueprints.get_model',
            mock.AsyncMock(side_effect=AssertionError('should not be called')),
        ):
            ids = await queue.affected_projects(db, policy)
        self.assertEqual(ids, ['p1'])

    async def test_deployment_status_policy_skips_attr_check(self) -> None:
        # deployment_status policies key off the deployment edge, not a
        # Project attribute, so affected_projects must not gate on a
        # blueprint attribute (and must not call get_model at all).
        from imbi.api.scoring import queue
        from imbi.common.scoring import DeploymentStatusPolicy

        policy = DeploymentStatusPolicy(
            name='Prod deploy health',
            slug='prod-deploy-health',
            environment_slug='production',
            weight=30,
        )
        db = mock.AsyncMock()
        db.execute = mock.AsyncMock(return_value=[{'id': 'p1'}, {'id': 'p2'}])
        with mock.patch(
            'imbi.api.scoring.queue.blueprints.get_model',
            mock.AsyncMock(side_effect=AssertionError('should not be called')),
        ):
            ids = await queue.affected_projects(db, policy)
        self.assertEqual(ids, ['p1', 'p2'])

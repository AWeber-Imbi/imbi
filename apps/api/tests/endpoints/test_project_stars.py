"""Tests for the project star endpoints."""

import datetime
import unittest
from unittest import mock

from fastapi import testclient

from apps.api.tests import support
from imbi.api import models
from imbi.api.auth import organizations as org_auth
from imbi.api.auth import permissions
from imbi.api.endpoints import project_stars
from imbi.common import graph

URL = '/organizations/engineering/projects/p1/star'


class ProjectStarEndpointsTestCase(support.SharedAppTestCase):
    def setUp(self) -> None:
        self.auth_context = permissions.AuthContext(
            user=models.User(
                email='reader@example.com',
                display_name='Reader',
                password_hash='$argon2id$hashed',
                is_active=True,
                is_admin=False,
                created_at=datetime.datetime.now(datetime.UTC),
            ),
            session_id='test-session',
            auth_method='jwt',
            permissions={'project:read'},
        )

        async def mock_get_current_user() -> permissions.AuthContext:
            return self.auth_context

        self.test_app.dependency_overrides[org_auth.member_project_org_id] = (
            lambda: 'org-1'
        )
        support.as_org_member(self.test_app, 'org-1')
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = lambda: (
            self.mock_db
        )
        self.client = testclient.TestClient(self.test_app)

    def test_star_merges_edge(self) -> None:
        self.mock_db.execute.return_value = [{'id': 'p1'}]
        response = self.client.put(URL)
        self.assertEqual(response.status_code, 204)
        query, params = self.mock_db.execute.call_args.args[:2]
        self.assertIn('MERGE (me)-[s:STARRED]->(p)', query)
        self.assertIn('SET s.at = coalesce(s.at, {now})', query)
        self.assertEqual(params['principal'], 'reader@example.com')
        self.assertEqual(params['project_id'], 'p1')

    def test_star_without_user_vertex_is_404(self) -> None:
        self.mock_db.execute.return_value = []
        self.assertEqual(self.client.put(URL).status_code, 404)

    def test_unstar_is_idempotent(self) -> None:
        self.mock_db.execute.return_value = []
        response = self.client.delete(URL)
        self.assertEqual(response.status_code, 204)
        self.assertIn('DELETE s', self.mock_db.execute.call_args.args[0])

    def test_star_requires_project_read(self) -> None:
        self.auth_context.permissions = set()
        self.assertEqual(self.client.put(URL).status_code, 403)


class StarredProjectIdsTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_to_principal_and_listed_ids(self) -> None:
        db = mock.AsyncMock(spec=graph.Graph)
        db.execute.return_value = [{'id': 'a'}, {'id': 'b'}]
        with mock.patch.object(graph, 'parse_agtype', side_effect=str):
            ids = await project_stars.starred_project_ids(
                db, 'reader@example.com', ['a', 'b', 'c']
            )
        self.assertEqual(ids, {'a', 'b'})
        self.assertEqual(
            db.execute.call_args.args[1],
            {
                'principal': 'reader@example.com',
                'project_ids': ['a', 'b', 'c'],
            },
        )

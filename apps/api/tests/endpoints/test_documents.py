"""Tests for documents CRUD endpoints."""

import datetime
import typing
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from apps.api.tests import support
from imbi.api import models
from imbi.api.endpoints import documents
from imbi.common import graph
from imbi.common import models as common_models


class DocumentEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for documents CRUD + the org-wide index."""

    def setUp(self) -> None:
        from imbi.api.auth import permissions

        self.admin_user = models.User(
            email='admin@example.com',
            display_name='Admin User',
            password_hash='$argon2id$hashed',
            is_active=True,
            is_admin=True,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.auth_context = permissions.AuthContext(
            user=self.admin_user,
            session_id='test-session',
            auth_method='jwt',
            permissions={
                'document:create',
                'document:read',
                'document:write',
                'document:delete',
            },
        )

        async def mock_get_current_user():
            return self.auth_context

        support.as_org_member(self.test_app)
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = (
            lambda: self.mock_db
        )

        # Version snapshots are published to Iggy best-effort on
        # create/patch; keep these tests hermetic by mocking the producer.
        self.publish = mock.AsyncMock()
        self.ch_query = mock.AsyncMock(return_value=[{'v': 1, 'c': 1}])
        for target, replacement in (
            ('imbi.common.iggy.publish', self.publish),
            ('imbi.common.clickhouse.query', self.ch_query),
            # The wake of the PM agent reads the graph and Postgres.
            ('imbi.api.initiatives.wake_for_document', mock.AsyncMock()),
        ):
            patcher = mock.patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.client = TestClient(self.test_app)

    def _document_data(self, **overrides: typing.Any) -> dict:
        data: dict[str, typing.Any] = {
            'id': 'document-1',
            'title': 'DB lock runbook',
            'content': 'Watch out for DB locks',
            'created_by': 'admin@example.com',
            'created_at': '2026-03-17T12:00:00Z',
            'updated_by': None,
            'updated_at': None,
        }
        data.update(overrides)
        return data

    def _project(self, **overrides: typing.Any) -> dict:
        data: dict[str, typing.Any] = {
            'id': 'proj-abc',
            'slug': 'billing-api',
            'name': 'Billing API',
        }
        data.update(overrides)
        return data

    def _row(
        self,
        n: dict | None = None,
        p: dict | None = None,
        team: dict | None = None,
        pt: dict | None = None,
        u: dict | None = None,
        ag: dict | None = None,
        ptype_names: list[str] | None = None,
        tags: list[dict] | None = None,
        comment_count: int = 0,
        like_count: int = 0,
        liked_by_me: bool = False,
        author: dict | None = None,
    ) -> dict[str, typing.Any]:
        """A full document row as returned by the enriched queries."""
        return {
            'n': n if n is not None else self._document_data(),
            'p': p,
            'team': team,
            'pt': pt,
            'u': u,
            'ag': ag,
            'ini': None,
            'ptype_names': ptype_names or [],
            'tags': tags or [],
            'comment_count': comment_count,
            'like_count': like_count,
            'liked_by_me': liked_by_me,
            'author': author,
        }

    def _project_row(self, n: dict | None = None, **kwargs) -> dict:
        kwargs.setdefault('p', self._project())
        kwargs.setdefault('team', {'name': 'Platform', 'slug': 'platform'})
        return self._row(n=n, **kwargs)

    # -- Create --------------------------------------------------------

    def test_create_success_no_tags(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._project_row()],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/projects/proj-abc/documents/',
                json={
                    'title': 'DB lock runbook',
                    'content': 'Watch out for DB locks',
                },
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['project_id'], 'proj-abc')
        self.assertEqual(response.json()['title'], 'DB lock runbook')
        self.assertEqual(response.json()['tags'], [])
        attached = response.json()['attached_to']
        self.assertEqual(attached['kind'], 'project')
        self.assertEqual(attached['id'], 'proj-abc')
        self.assertEqual(attached['name'], 'Billing API')
        self.assertEqual(attached['team'], 'Platform')

    def test_create_with_tags(self) -> None:
        # Calls: validate_tags, create_document, attach_tags, fetch_document
        self.mock_db.execute.side_effect = [
            [
                {'slug': 'runbook', 'id': 'runbook'},
                {'slug': 'alert', 'id': 'alert'},
            ],
            [{'attached': 2}],
            [
                self._project_row(
                    tags=[
                        {
                            'name': 'Runbook',
                            'slug': 'runbook',
                            'color': '#3B82F6',
                        },
                        {'name': 'Alert', 'slug': 'alert'},
                    ],
                )
            ],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/projects/proj-abc/documents/',
                json={
                    'title': 't',
                    'content': 'x',
                    'tags': ['runbook', 'alert'],
                },
            )
        self.assertEqual(response.status_code, 201)
        tags = {t['slug']: t['color'] for t in response.json()['tags']}
        self.assertEqual(tags, {'runbook': '#3B82F6', 'alert': None})
        attach_call = self.mock_db.execute.await_args_list[1]
        self.assertEqual(
            attach_call.args[1]['tag_slugs'], ['runbook', 'alert']
        )

    def test_create_unknown_tag_returns_422(self) -> None:
        self.mock_db.execute.return_value = [
            {'slug': 'runbook', 'id': 'runbook'},
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/projects/proj-abc/documents/',
                json={
                    'title': 't',
                    'content': 'x',
                    'tags': ['runbook', 'ghost'],
                },
            )
        self.assertEqual(response.status_code, 422)
        self.assertIn('ghost', response.json()['detail'])

    def test_create_project_not_found(self) -> None:
        self.mock_db._execute_batch.side_effect = (
            graph.StatementMatchedNothing('create')
        )
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/projects/missing/documents/',
                json={'title': 't', 'content': 'x'},
            )
        self.assertEqual(response.status_code, 404)

    def test_create_empty_content_rejected(self) -> None:
        response = self.client.post(
            '/organizations/engineering/projects/proj-abc/documents/',
            json={'title': 't', 'content': ''},
        )
        self.assertEqual(response.status_code, 422)

    def test_create_missing_title_rejected(self) -> None:
        response = self.client.post(
            '/organizations/engineering/projects/proj-abc/documents/',
            json={'content': 'x'},
        )
        self.assertEqual(response.status_code, 422)

    def test_create_empty_title_rejected(self) -> None:
        response = self.client.post(
            '/organizations/engineering/projects/proj-abc/documents/',
            json={'title': '', 'content': 'x'},
        )
        self.assertEqual(response.status_code, 422)

    def test_create_user_document(self) -> None:
        self.mock_db.execute.side_effect = [
            [
                self._row(
                    u={
                        'email': 'gavinr@example.com',
                        'display_name': 'Gavin M. Roy',
                    },
                )
            ],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/users/gavinr@example.com'
                '/documents/',
                json={'title': 't', 'content': 'x'},
            )
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertIsNone(body['project_id'])
        self.assertEqual(body['attached_to']['kind'], 'user')
        self.assertEqual(body['attached_to']['id'], 'gavinr@example.com')
        self.assertEqual(body['attached_to']['name'], 'Gavin M. Roy')
        (create_call,) = self.mock_db._execute_batch.await_args.args[0]
        self.assertEqual(create_call.params['email'], 'gavinr@example.com')

    def test_create_user_document_user_not_found(self) -> None:
        self.mock_db._execute_batch.side_effect = (
            graph.StatementMatchedNothing('create')
        )
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/users/ghost@example.com'
                '/documents/',
                json={'title': 't', 'content': 'x'},
            )
        self.assertEqual(response.status_code, 404)

    def test_create_project_type_document(self) -> None:
        # Calls: project type id lookup, fetch_document
        self.mock_db.execute.side_effect = [
            [{'id': 'pt-1'}],
            [
                self._row(
                    pt={'slug': 'http-api', 'name': 'HTTP API'},
                )
            ],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/project-types/http-api/documents/',
                json={'title': 't', 'content': 'x'},
            )
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertIsNone(body['project_id'])
        self.assertEqual(body['attached_to']['kind'], 'project_type')
        self.assertEqual(body['attached_to']['id'], 'http-api')
        self.assertEqual(body['attached_to']['name'], 'HTTP API')
        lookup = self.mock_db.execute.await_args_list[0]
        self.assertIn('n:ProjectType', lookup.args[0])
        self.assertIn('Organization {{slug: {org_slug}}}', lookup.args[0])
        self.assertEqual(
            lookup.args[1], {'slug': 'http-api', 'org_slug': 'engineering'}
        )
        (create_call,) = self.mock_db._execute_batch.await_args.args[0]
        self.assertEqual(create_call.params['type_id'], 'pt-1')
        self.assertEqual(
            self.mock_db._execute_batch.await_args.kwargs['shared_lock'],
            documents.attachment_lock_key('project_type', 'pt-1'),
        )

    def test_create_takes_the_attachment_lock_shared(self) -> None:
        self.mock_db.execute.side_effect = [[self._project_row()]]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/projects/proj-abc/documents/',
                json={'title': 't', 'content': 'x'},
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            self.mock_db._execute_batch.await_args.kwargs['shared_lock'],
            documents.attachment_lock_key('project', 'proj-abc'),
        )

    def test_create_agent_document(self) -> None:
        # Calls: agent id lookup, fetch_document
        self.mock_db.execute.side_effect = [
            [{'id': 'agent-1'}],
            [self._row(ag={'slug': 'triage', 'name': 'Triage'})],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/agents/triage/documents/',
                json={'title': 't', 'content': 'x'},
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.json()['attached_to'],
            {
                'kind': 'agent',
                'id': 'triage',
                'name': 'Triage',
                'team': None,
                'project_types': [],
            },
        )
        lookup = self.mock_db.execute.await_args_list[0]
        self.assertIn('n:Agent', lookup.args[0])
        self.assertIn('Organization {{slug: {org_slug}}}', lookup.args[0])
        self.assertEqual(
            lookup.args[1], {'slug': 'triage', 'org_slug': 'engineering'}
        )
        (create_call,) = self.mock_db._execute_batch.await_args.args[0]
        self.assertIn('target:Agent', create_call.cypher)
        self.assertEqual(create_call.params['agent_id'], 'agent-1')
        # The key is the id, so a rename does not split the lock.
        self.assertEqual(
            self.mock_db._execute_batch.await_args.kwargs['shared_lock'],
            documents.attachment_lock_key('agent', 'agent-1'),
        )

    def test_create_agent_document_agent_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        response = self.client.post(
            '/organizations/engineering/agents/ghost/documents/',
            json={'title': 't', 'content': 'x'},
        )
        self.assertEqual(response.status_code, 404)
        self.mock_db._execute_batch.assert_not_awaited()

    # -- List ----------------------------------------------------------

    def test_list_agent_documents(self) -> None:
        self.mock_db.execute.return_value = [
            self._row(ag={'slug': 'triage', 'name': 'Triage'})
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/agents/triage/documents/'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['data']), 1)
        call = self.mock_db.execute.await_args_list[0]
        self.assertEqual(call.args[1]['agent_slug'], 'triage')
        self.assertNotIn('ag IS NULL', call.args[0])

    def test_org_index_hides_agent_documents_by_default(self) -> None:
        self.mock_db.execute.return_value = []
        for query, hidden in (
            ('', True),
            ('?include_agents=true', False),
        ):
            self.mock_db.execute.reset_mock()
            response = self.client.get(
                '/organizations/engineering/documents/' + query
            )
            self.assertEqual(response.status_code, 200)
            cypher = self.mock_db.execute.await_args.args[0]
            self.assertEqual('ag IS NULL' in cypher, hidden, query)

    def test_list_project_documents(self) -> None:
        self.mock_db.execute.return_value = [
            self._project_row(n=self._document_data(id='n1')),
            self._project_row(
                n=self._document_data(id='n2'),
                tags=[{'name': 'Runbook', 'slug': 'runbook'}],
            ),
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/projects/proj-abc/documents/'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['data']), 2)

    def test_list_cross_project_by_tag(self) -> None:
        self.mock_db.execute.return_value = [
            self._project_row(
                n=self._document_data(id='n1'),
                p=self._project(id='proj-a', slug='a'),
                tags=[{'name': 'Runbook', 'slug': 'runbook'}],
            ),
            self._project_row(
                n=self._document_data(id='n2'),
                p=self._project(id='proj-b', slug='b'),
                tags=[{'name': 'Runbook', 'slug': 'runbook'}],
            ),
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/documents/?tag=runbook'
            )
        self.assertEqual(response.status_code, 200)
        projects = {n['project_id'] for n in response.json()['data']}
        self.assertEqual(projects, {'proj-a', 'proj-b'})

    def test_list_mixed_attachments(self) -> None:
        """The org index returns project, project-type, and user docs."""
        self.mock_db.execute.return_value = [
            self._project_row(
                n=self._document_data(id='n1'),
                ptype_names=['API', 'Consumer'],
                comment_count=3,
                author={
                    'email': 'admin@example.com',
                    'display_name': 'Admin User',
                },
            ),
            self._row(
                n=self._document_data(id='n2'),
                pt={'slug': 'http-api', 'name': 'HTTP API'},
            ),
            self._row(
                n=self._document_data(id='n3'),
                u={
                    'email': 'gavinr@example.com',
                    'display_name': 'Gavin M. Roy',
                },
            ),
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get('/organizations/engineering/documents/')
        self.assertEqual(response.status_code, 200)
        data = response.json()['data']
        self.assertEqual(len(data), 3)
        self.assertEqual(data[0]['attached_to']['kind'], 'project')
        self.assertEqual(
            data[0]['attached_to']['project_types'], ['API', 'Consumer']
        )
        self.assertEqual(data[0]['comment_count'], 3)
        self.assertEqual(data[0]['created_by_name'], 'Admin User')
        self.assertEqual(data[1]['attached_to']['kind'], 'project_type')
        self.assertEqual(data[2]['attached_to']['kind'], 'user')

    def test_list_user_documents(self) -> None:
        self.mock_db.execute.return_value = [
            self._row(
                u={
                    'email': 'gavinr@example.com',
                    'display_name': 'Gavin M. Roy',
                },
            )
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/users/gavinr@example.com'
                '/documents/'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['data']), 1)
        call = self.mock_db.execute.await_args_list[0]
        self.assertEqual(call.args[1]['user_email'], 'gavinr@example.com')

    def test_list_project_type_documents(self) -> None:
        self.mock_db.execute.return_value = [
            self._row(pt={'slug': 'http-api', 'name': 'HTTP API'})
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/project-types/http-api/documents/'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['data']), 1)
        call = self.mock_db.execute.await_args_list[0]
        self.assertEqual(call.args[1]['project_type_slug'], 'http-api')

    def test_list_invalid_limit(self) -> None:
        response = self.client.get(
            '/organizations/engineering/documents/?limit=99999'
        )
        self.assertEqual(response.status_code, 400)

    def test_list_mutually_exclusive_filters(self) -> None:
        response = self.client.get(
            '/organizations/engineering/documents/'
            '?project_id=proj-abc&project_type=http-api'
        )
        self.assertEqual(response.status_code, 400)
        self.mock_db.execute.assert_not_called()

    def test_list_invalid_cursor(self) -> None:
        response = self.client.get(
            '/organizations/engineering/documents/?cursor=!!not-base64!!'
        )
        # malformed base64 decodes to empty/garbage -> 400 via _decode_cursor
        self.assertIn(response.status_code, {400})

    # -- Get -----------------------------------------------------------

    def test_get_single(self) -> None:
        self.mock_db.execute.return_value = [self._project_row()]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/projects/proj-abc/documents/document-1'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['id'], 'document-1')

    def test_get_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        response = self.client.get(
            '/organizations/engineering/projects/proj-abc/documents/ghost'
        )
        self.assertEqual(response.status_code, 404)

    def test_get_org_document(self) -> None:
        """The generic route resolves a user-attached document."""
        self.mock_db.execute.return_value = [
            self._row(
                u={
                    'email': 'gavinr@example.com',
                    'display_name': 'Gavin M. Roy',
                },
            )
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/documents/document-1'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['attached_to']['kind'], 'user')

    def test_get_org_document_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        response = self.client.get(
            '/organizations/engineering/documents/ghost'
        )
        self.assertEqual(response.status_code, 404)

    # -- Patch ---------------------------------------------------------

    def test_patch_content(self) -> None:
        # 1: _fetch_document (existing), 2: SET query,
        # 3: _fetch_document (final)
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'id': 'document-1', 'version': 2}],
            [self._project_row(n=self._document_data(content='Updated text'))],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/content',
                        'value': 'Updated text',
                    }
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['content'], 'Updated text')

    def test_patch_org_document(self) -> None:
        """The generic route patches a user-attached document."""
        user = {
            'email': 'gavinr@example.com',
            'display_name': 'Gavin M. Roy',
        }
        self.mock_db.execute.side_effect = [
            [self._row(u=user)],
            [{'id': 'document-1', 'version': 2}],
            [
                self._row(
                    n=self._document_data(content='Updated text'),
                    u=user,
                )
            ],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/content',
                        'value': 'Updated text',
                    }
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['content'], 'Updated text')

    def test_patch_replace_tags(self) -> None:
        # fetch-existing, validate, SET, detach, attach, fetch-final
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'slug': 'runbook', 'id': 'runbook'}],
            [{'id': 'document-1', 'version': 2}],
            [{'removed': 0}],
            [{'attached': 1}],
            [
                self._project_row(
                    n=self._document_data(updated_by='admin@example.com'),
                    tags=[{'name': 'Runbook', 'slug': 'runbook'}],
                )
            ],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/tags',
                        'value': ['runbook'],
                    }
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [t['slug'] for t in response.json()['tags']], ['runbook']
        )

    def test_create_defaults_is_pinned_false(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._project_row()],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/projects/proj-abc/documents/',
                json={
                    'title': 'DB lock runbook',
                    'content': 'Watch out for DB locks',
                },
            )
        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.json()['is_pinned'])
        (create_call,) = self.mock_db._execute_batch.await_args.args[0]
        self.assertFalse(create_call.params['is_pinned'])

    def test_patch_title(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'id': 'document-1', 'version': 2}],
            [self._project_row(n=self._document_data(title='New title'))],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/title',
                        'value': 'New title',
                    }
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['title'], 'New title')
        # SET query is the second call (after the initial _fetch_document).
        write_call = self.mock_db.execute.await_args_list[1]
        self.assertEqual(write_call.args[1]['title'], 'New title')

    def test_patch_is_pinned(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'id': 'document-1', 'version': 2}],
            [self._project_row(n=self._document_data(is_pinned=True))],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/is_pinned',
                        'value': True,
                    }
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['is_pinned'])
        # SET query is the second call (after the initial _fetch_document).
        write_call = self.mock_db.execute.await_args_list[1]
        self.assertTrue(write_call.args[1]['is_pinned'])

    def test_patch_title_null_rejected(self) -> None:
        """Explicit ``replace /title -> null`` must 400, not silently no-op."""
        self.mock_db.execute.return_value = [self._project_row()]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[{'op': 'replace', 'path': '/title', 'value': None}],
            )
        self.assertEqual(response.status_code, 400)

    def test_patch_is_pinned_null_rejected(self) -> None:
        """Explicit ``replace /is_pinned -> null`` must 400."""
        self.mock_db.execute.return_value = [self._project_row()]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[{'op': 'replace', 'path': '/is_pinned', 'value': None}],
            )
        self.assertEqual(response.status_code, 400)

    def test_patch_content_null_rejected(self) -> None:
        """Explicit ``replace /content -> null`` must 400."""
        self.mock_db.execute.return_value = [self._project_row()]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[{'op': 'replace', 'path': '/content', 'value': None}],
            )
        self.assertEqual(response.status_code, 400)

    def test_patch_readonly_path_rejected(self) -> None:
        self.mock_db.execute.return_value = [self._project_row()]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/created_by',
                        'value': 'attacker',
                    }
                ],
            )
        self.assertEqual(response.status_code, 400)

    def test_patch_attached_to_rejected(self) -> None:
        """The attachment is immutable over the PATCH API."""
        self.mock_db.execute.return_value = [self._project_row()]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/attached_to',
                        'value': {'kind': 'user', 'id': 'x'},
                    }
                ],
            )
        self.assertEqual(response.status_code, 400)

    def test_patch_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        response = self.client.patch(
            '/organizations/engineering/projects/proj-abc/documents/ghost',
            json=[{'op': 'replace', 'path': '/content', 'value': 'x'}],
        )
        self.assertEqual(response.status_code, 404)

    # -- Version history capture ----------------------------------------

    def test_create_records_version_snapshot(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._project_row()],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/projects/proj-abc/documents/',
                json={
                    'title': 'DB lock runbook',
                    'content': 'Watch out for DB locks',
                },
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['version'], 1)
        self.publish.assert_awaited_once()
        stream, topic, rows = self.publish.await_args.args
        self.assertEqual(('document_versions', 'documents'), (stream, topic))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].version, 1)
        self.assertEqual(rows[0].change_kind, 'create')
        self.assertEqual(rows[0].content, 'Watch out for DB locks')

    def test_patch_content_bumps_version_and_snapshots(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'id': 'document-1', 'version': 2}],
            [
                self._project_row(
                    n=self._document_data(content='Updated text', version=2)
                )
            ],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/content',
                        'value': 'Updated text',
                    }
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['version'], 2)
        # The SET query (second call) bumps the version atomically.
        write_call = self.mock_db.execute.await_args_list[1]
        self.assertEqual(write_call.args[1]['version_bump'], 1)
        self.publish.assert_awaited_once()
        _stream, _topic, rows = self.publish.await_args.args
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].version, 2)
        self.assertEqual(rows[0].change_kind, 'update')

    def test_patch_is_pinned_does_not_bump_version(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'id': 'document-1', 'version': 2}],
            [self._project_row(n=self._document_data(is_pinned=True))],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[{'op': 'replace', 'path': '/is_pinned', 'value': True}],
            )
        self.assertEqual(response.status_code, 200)
        write_call = self.mock_db.execute.await_args_list[1]
        self.assertEqual(write_call.args[1]['version_bump'], 0)
        self.publish.assert_not_awaited()

    def test_patch_writes_baseline_for_document_without_history(self) -> None:
        """First edit of a pre-versioning document retains its old state."""
        self.ch_query.return_value = [{'v': 0, 'c': 0}]
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'id': 'document-1', 'version': 2}],
            [
                self._project_row(
                    n=self._document_data(content='Updated text', version=2)
                )
            ],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/content',
                        'value': 'Updated text',
                    }
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.publish.assert_awaited_once()
        _stream, _topic, rows = self.publish.await_args.args
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].version, 1)
        self.assertEqual(rows[0].change_kind, 'baseline')
        self.assertEqual(rows[0].content, 'Watch out for DB locks')
        self.assertEqual(rows[1].version, 2)
        self.assertEqual(rows[1].change_kind, 'update')

    def test_patch_succeeds_when_publish_fails(self) -> None:
        """Snapshot capture is best-effort; the graph write must land."""
        self.publish.side_effect = RuntimeError('iggy down')
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'id': 'document-1', 'version': 2}],
            [
                self._project_row(
                    n=self._document_data(content='Updated text', version=2)
                )
            ],
        ]
        with (
            mock.patch(
                'imbi.common.graph.parse_agtype', side_effect=lambda x: x
            ),
            self.assertLogs(
                'imbi.api.endpoints._document_history', level='ERROR'
            ),
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/content',
                        'value': 'Updated text',
                    }
                ],
            )
        self.assertEqual(response.status_code, 200)

    # -- Delete --------------------------------------------------------

    def test_delete_success(self) -> None:
        self.mock_db.execute.return_value = [{'deleted': 1}]
        response = self.client.delete(
            '/organizations/engineering/projects/proj-abc/documents/document-1'
        )
        self.assertEqual(response.status_code, 204)
        # A deleted document must not linger in search results.
        self.mock_db.delete_node_embeddings.assert_awaited_once_with(
            'Document', 'document-1'
        )

    def test_delete_not_found(self) -> None:
        self.mock_db.execute.return_value = []
        response = self.client.delete(
            '/organizations/engineering/projects/proj-abc/documents/ghost'
        )
        self.assertEqual(response.status_code, 404)
        self.mock_db.delete_node_embeddings.assert_not_awaited()

    def test_delete_org_document(self) -> None:
        self.mock_db.execute.return_value = [{'deleted': 1}]
        response = self.client.delete(
            '/organizations/engineering/documents/document-1'
        )
        self.assertEqual(response.status_code, 204)

    # -- Search embeddings ---------------------------------------------

    def _embedded_document(self) -> typing.Any:
        """The node passed to the single expected ``embed_node`` call."""
        self.mock_db.embed_node.assert_awaited_once()
        return self.mock_db.embed_node.await_args.args[0]

    def _persisted_document(self, **fields: typing.Any) -> typing.Any:
        """Stub the re-read the background index task performs."""
        node = common_models.Document.model_construct(**fields)
        self.mock_db.match.return_value = [node]
        return node

    def test_create_embeds_document(self) -> None:
        """Creation is raw Cypher, so it must embed the document itself."""
        self.mock_db.execute.side_effect = [
            [self._project_row()],
        ]
        persisted = self._persisted_document(
            id='document-1',
            title='DB lock runbook',
            content='Watch out for DB locks',
        )
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.post(
                '/organizations/engineering/projects/proj-abc/documents/',
                json={
                    'title': 'DB lock runbook',
                    'content': 'Watch out for DB locks',
                },
            )
        self.assertEqual(response.status_code, 201)
        # The task re-reads the node instead of embedding the queued
        # payload, so assert it looked up the id the CREATE wrote.
        (create_call,) = self.mock_db._execute_batch.await_args.args[0]
        self.mock_db.match.assert_awaited_once_with(
            common_models.Document, {'id': create_call.params['id']}
        )
        self.assertIs(persisted, self._embedded_document())

    def test_patch_content_re_embeds_document(self) -> None:
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'id': 'document-1', 'version': 2}],
            [self._project_row(n=self._document_data(content='New content'))],
        ]
        persisted = self._persisted_document(
            id='document-1', content='New content'
        )
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/content',
                        'value': 'New content',
                    }
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.mock_db.match.assert_awaited_once_with(
            common_models.Document, {'id': 'document-1'}
        )
        self.assertIs(persisted, self._embedded_document())

    def test_patch_skips_embedding_when_the_document_is_gone(self) -> None:
        """A document deleted before the task runs is skipped quietly."""
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'id': 'document-1', 'version': 2}],
            [self._project_row(n=self._document_data(content='New content'))],
        ]
        self.mock_db.match.return_value = []
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/content',
                        'value': 'New content',
                    }
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.mock_db.embed_node.assert_not_awaited()

    def test_patch_is_pinned_does_not_re_embed(self) -> None:
        """A pin toggle leaves title/content alone, so nothing to re-embed."""
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [{'id': 'document-1', 'version': 2}],
            [self._project_row(n=self._document_data(is_pinned=True))],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[{'op': 'replace', 'path': '/is_pinned', 'value': True}],
            )
        self.assertEqual(response.status_code, 200)
        self.mock_db.embed_node.assert_not_awaited()

    # -- Pagination + cursor edge cases --------------------------------

    def test_list_pagination_emits_next_cursor(self) -> None:
        """Returning limit+1 rows emits a Link header with rel=next."""
        rows = [
            self._project_row(
                n=self._document_data(
                    id=f'n{i}',
                    created_at=f'2026-03-1{i % 10}T12:00:00Z',
                ),
            )
            for i in range(3)
        ]
        self.mock_db.execute.return_value = rows
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                '/organizations/engineering/documents/?limit=2'
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['data']), 2)
        self.assertIn('rel="next"', response.headers.get('Link', ''))

    def test_list_cursor_roundtrip(self) -> None:
        """A valid cursor decodes and paginates."""
        import base64

        cursor = (
            base64.urlsafe_b64encode(b'2026-03-17T12:00:00+00:00|n-prev')
            .rstrip(b'=')
            .decode()
        )
        self.mock_db.execute.return_value = [
            self._project_row(n=self._document_data(id='n-next'))
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.get(
                f'/organizations/engineering/documents/?cursor={cursor}'
            )
        self.assertEqual(response.status_code, 200)

    def test_patch_validation_error(self) -> None:
        """Patching /content to an empty string returns 400."""
        self.mock_db.execute.return_value = [self._project_row()]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[{'op': 'replace', 'path': '/content', 'value': ''}],
            )
        self.assertEqual(response.status_code, 400)

    def test_patch_concurrent_delete_returns_404(self) -> None:
        """Update query returning no rows after fetch yields 404."""
        self.mock_db.execute.side_effect = [
            [self._project_row()],
            [],
        ]
        with mock.patch(
            'imbi.common.graph.parse_agtype', side_effect=lambda x: x
        ):
            response = self.client.patch(
                '/organizations/engineering/projects/proj-abc/documents/document-1',
                json=[
                    {
                        'op': 'replace',
                        'path': '/content',
                        'value': 'new',
                    }
                ],
            )
        self.assertEqual(response.status_code, 404)


if __name__ == '__main__':
    unittest.main()

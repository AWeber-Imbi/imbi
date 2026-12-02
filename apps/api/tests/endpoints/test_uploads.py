"""Tests for upload CRUD endpoints."""

import datetime
from unittest import mock

from fastapi import testclient

from apps.api.tests import support
from imbi.api import models
from imbi.api.auth import organizations as org_auth
from imbi.api.storage.client import StorageClient
from imbi.api.storage.dependencies import _get_storage_client
from imbi.common import graph


class UploadEndpointsTestCase(support.SharedAppTestCase):
    """Test cases for upload CRUD endpoints."""

    def setUp(self) -> None:
        from imbi.api.auth import permissions

        self.admin_user = models.User(
            email='admin@example.com',
            display_name='Admin User',
            is_active=True,
            is_admin=True,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        self.auth_context = permissions.AuthContext(
            user=self.admin_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def mock_get_current_user():
            """Return test auth context."""
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        # The byte-serving GETs authenticate via the cookie-fallback
        # resolver so they can be loaded as <img> subresources; override
        # it too so those endpoints see the same test auth context.
        self.test_app.dependency_overrides[
            permissions.get_current_user_cookie_fallback
        ] = mock_get_current_user

        self.mock_db = mock.AsyncMock(spec=graph.Graph)
        self.test_app.dependency_overrides[graph._inject_graph] = (
            lambda: self.mock_db
        )

        # Create a mock storage client for DI override
        self.mock_storage = mock.AsyncMock(spec=StorageClient)

        def mock_get_storage():
            return self.mock_storage

        self.test_app.dependency_overrides[_get_storage_client] = (
            mock_get_storage
        )

        support.as_org_member(self.test_app)
        self.test_app.dependency_overrides[org_auth.cookie_member_org_id] = (
            lambda: 'org-1'
        )

        self.client = testclient.TestClient(self.test_app)

        self.test_upload = models.Upload(
            id='test-uuid-1234',
            filename='test.png',
            content_type='image/png',
            size=1024,
            s3_key='uploads/test-uuid-1234/test.png',
            has_thumbnail=True,
            thumbnail_s3_key=('uploads/test-uuid-1234/thumbnail.webp'),
            uploaded_by='admin@example.com',
            created_at=datetime.datetime.now(datetime.UTC),
        )

    @mock.patch(
        'imbi.api.endpoints.uploads.thumbnails.can_thumbnail',
        return_value=False,
    )
    @mock.patch(
        'imbi.api.endpoints.uploads.validation.validate_upload',
    )
    def test_create_upload_success(
        self,
        mock_validate,
        mock_can_thumb,
    ) -> None:
        """Test successful file upload."""
        self.mock_db.merge.return_value = mock.MagicMock()

        response = self.client.post(
            '/organizations/org-1/uploads/',
            files={
                'file': (
                    'test.txt',
                    b'hello world',
                    'image/png',
                ),
            },
        )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data['filename'], 'test.txt')
        self.assertEqual(data['content_type'], 'image/png')
        self.assertEqual(data['size'], 11)
        self.assertFalse(data['has_thumbnail'])
        mock_validate.assert_called_once()
        self.mock_storage.upload.assert_called_once()
        key = self.mock_storage.upload.call_args.args[0]
        self.assertEqual(
            key, f'organizations/org-1/uploads/{data["id"]}/test.txt'
        )
        self.assertEqual(self.mock_db.merge.call_args.args[0].org_id, 'org-1')

    @mock.patch(
        'imbi.api.endpoints.uploads.validation.validate_upload',
    )
    def test_create_upload_validation_error(
        self,
        mock_validate,
    ) -> None:
        """Test upload with invalid file returns 400."""
        from imbi.api.storage import validation

        mock_validate.side_effect = validation.UploadValidationError(
            'bad file'
        )

        response = self.client.post(
            '/organizations/org-1/uploads/',
            files={
                'file': (
                    'bad.exe',
                    b'data',
                    'text/plain',
                ),
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('bad file', response.json()['detail'])

    @mock.patch(
        'imbi.api.endpoints.uploads.thumbnails.can_thumbnail',
        return_value=True,
    )
    @mock.patch(
        'imbi.api.endpoints.uploads.thumbnails.generate_thumbnail',
        new_callable=mock.AsyncMock,
        return_value=b'thumb-data',
    )
    @mock.patch(
        'imbi.api.endpoints.uploads.validation.validate_upload',
    )
    def test_create_upload_with_thumbnail(
        self,
        mock_validate,
        mock_gen_thumb,
        mock_can_thumb,
    ) -> None:
        """Test upload generates thumbnail for images."""
        self.mock_db.merge.return_value = mock.MagicMock()

        response = self.client.post(
            '/organizations/org-1/uploads/',
            files={
                'file': (
                    'photo.jpg',
                    b'image-data',
                    'image/jpeg',
                ),
            },
        )

        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertTrue(data['has_thumbnail'])
        # Two uploads: original + thumbnail
        self.assertEqual(self.mock_storage.upload.call_count, 2)
        self.assertEqual(
            self.mock_storage.upload.call_args.args[0],
            f'organizations/org-1/uploads/{data["id"]}/thumbnail.webp',
        )

    def test_list_uploads_empty(self) -> None:
        """Test listing uploads when none exist."""
        self.mock_db.match.return_value = []

        response = self.client.get('/organizations/org-1/uploads/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_list_uploads_with_data(self) -> None:
        """Test listing uploads returns data."""
        self.mock_db.match.return_value = [self.test_upload]

        response = self.client.get('/organizations/org-1/uploads/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['id'], 'test-uuid-1234')

    def test_list_uploads_with_filter(self) -> None:
        """Test listing uploads with content_type filter."""
        self.mock_db.match.return_value = [self.test_upload]

        response = self.client.get(
            '/organizations/org-1/uploads/?content_type=image/png',
        )

        self.assertEqual(response.status_code, 200)
        call_args = self.mock_db.match.call_args
        self.assertEqual(
            call_args[0][1]['content_type'],
            'image/png',
        )

    def test_get_upload_serves_content(self) -> None:
        """Test getting upload serves file content."""
        self.mock_storage.download.return_value = b'file-data'
        self.mock_db.match.return_value = [self.test_upload]

        response = self.client.get(
            '/organizations/org-1/uploads/test-uuid-1234'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'file-data')
        self.assertEqual(
            response.headers['content-type'],
            'image/png',
        )
        self.assertIn(
            'private, max-age=3600',
            response.headers['cache-control'],
        )
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
        self.assertNotIn('content-security-policy', response.headers)

    def test_get_upload_sandboxes_svg(self) -> None:
        """An SVG is served under a sandbox CSP so its script stays inert."""
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        self.mock_storage.download.return_value = svg
        self.mock_db.match.return_value = [
            self.test_upload.model_copy(
                update={'content_type': 'image/svg+xml'}
            )
        ]

        response = self.client.get(
            '/organizations/org-1/uploads/test-uuid-1234'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, svg)
        csp = response.headers['content-security-policy']
        self.assertIn('sandbox', csp)
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn('script-src', csp)
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')

    def test_get_upload_s3_missing(self) -> None:
        """Test getting upload when S3 object is missing."""
        from botocore import (  # pyright: ignore[reportMissingTypeStubs]
            exceptions as botocore_exceptions,
        )

        self.mock_storage.download.side_effect = (
            botocore_exceptions.ClientError(
                {
                    'Error': {
                        'Code': 'NoSuchKey',
                        'Message': 'Not found',
                    },
                },
                'GetObject',
            )
        )
        self.mock_db.match.return_value = [self.test_upload]

        response = self.client.get(
            '/organizations/org-1/uploads/test-uuid-1234'
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn(
            'content not found',
            response.json()['detail'],
        )

    def test_get_upload_not_found(self) -> None:
        """Test getting non-existent upload returns 404."""
        self.mock_db.match.return_value = []

        response = self.client.get('/organizations/org-1/uploads/nonexistent')

        self.assertEqual(response.status_code, 404)
        # Only an upload of the organization in the path is found.
        self.assertEqual(
            self.mock_db.match.call_args.args[1],
            {'id': 'nonexistent', 'org_id': 'org-1'},
        )

    def test_routes_outside_an_organization_are_gone(self) -> None:
        for method, path in (
            ('GET', '/uploads/'),
            ('GET', '/uploads/test-uuid-1234'),
            ('DELETE', '/uploads/test-uuid-1234'),
        ):
            response = self.client.request(method, path)
            self.assertEqual(response.status_code, 404, path)

    def test_get_upload_meta(self) -> None:
        """Test getting upload metadata."""
        self.mock_db.match.return_value = [self.test_upload]

        response = self.client.get(
            '/organizations/org-1/uploads/test-uuid-1234/meta',
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['id'], 'test-uuid-1234')
        self.assertEqual(data['filename'], 'test.png')
        self.assertTrue(data['has_thumbnail'])

    def test_get_thumbnail_serves_content(self) -> None:
        """Test getting thumbnail serves image content."""
        self.mock_storage.download.return_value = b'thumb-data'
        self.mock_db.match.return_value = [self.test_upload]

        response = self.client.get(
            '/organizations/org-1/uploads/test-uuid-1234/thumbnail',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'thumb-data')
        self.assertEqual(
            response.headers['content-type'],
            'image/webp',
        )
        self.assertIn(
            'private, max-age=3600',
            response.headers['cache-control'],
        )
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')

    def test_get_thumbnail_s3_missing(self) -> None:
        """Test getting thumbnail when S3 object is missing."""
        from botocore import (  # pyright: ignore[reportMissingTypeStubs]
            exceptions as botocore_exceptions,
        )

        self.mock_storage.download.side_effect = (
            botocore_exceptions.ClientError(
                {
                    'Error': {
                        'Code': 'NoSuchKey',
                        'Message': 'Not found',
                    },
                },
                'GetObject',
            )
        )
        self.mock_db.match.return_value = [self.test_upload]

        response = self.client.get(
            '/organizations/org-1/uploads/test-uuid-1234/thumbnail',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn(
            'thumbnail not found',
            response.json()['detail'],
        )

    def test_get_thumbnail_no_thumbnail(self) -> None:
        """Test getting thumbnail when none exists returns 404."""
        upload_no_thumb = models.Upload(
            id='no-thumb',
            filename='doc.pdf',
            content_type='application/pdf',
            size=1024,
            s3_key='uploads/no-thumb/doc.pdf',
            has_thumbnail=False,
            uploaded_by='admin@example.com',
            created_at=datetime.datetime.now(datetime.UTC),
        )
        self.mock_db.match.return_value = [upload_no_thumb]

        response = self.client.get(
            '/organizations/org-1/uploads/no-thumb/thumbnail',
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn(
            'no thumbnail',
            response.json()['detail'],
        )

    def test_delete_upload(self) -> None:
        """Test deleting an upload."""
        self.mock_db.match.return_value = [self.test_upload]
        self.mock_db.execute.return_value = [{'n': 1}]

        response = self.client.delete(
            '/organizations/org-1/uploads/test-uuid-1234',
        )

        self.assertEqual(response.status_code, 204)
        # One S3 request for the original + thumbnail, then the node.
        self.mock_storage.delete_many.assert_awaited_once_with(
            [
                'uploads/test-uuid-1234/test.png',
                'uploads/test-uuid-1234/thumbnail.webp',
            ]
        )
        self.assertEqual(
            self.mock_db.execute.call_args.args[1],
            {'ids': ['test-uuid-1234']},
        )

    def test_delete_upload_not_found(self) -> None:
        """Test deleting non-existent upload returns 404."""
        self.mock_db.match.return_value = []

        response = self.client.delete(
            '/organizations/org-1/uploads/nonexistent',
        )

        self.assertEqual(response.status_code, 404)

    def test_read_paths_require_upload_read_permission(self) -> None:
        """GET / GET-meta / GET-thumbnail all require upload:read."""
        from imbi.api.auth import permissions

        non_admin_user = models.User(
            email='basic@example.com',
            display_name='Basic User',
            is_active=True,
            is_admin=False,
            is_service_account=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )
        non_admin_ctx = permissions.AuthContext(
            user=non_admin_user,
            session_id='test-session',
            auth_method='jwt',
            permissions=set(),
        )

        async def _non_admin():
            return non_admin_ctx

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            _non_admin
        )
        self.test_app.dependency_overrides[
            permissions.get_current_user_cookie_fallback
        ] = _non_admin
        try:
            for path in (
                '/organizations/org-1/uploads/test-uuid-1234',
                '/organizations/org-1/uploads/test-uuid-1234/meta',
                '/organizations/org-1/uploads/test-uuid-1234/thumbnail',
            ):
                response = self.client.get(path)
                self.assertEqual(
                    response.status_code, 403, f'expected 403 for {path}'
                )
        finally:

            async def _restore():
                return self.auth_context

            self.test_app.dependency_overrides[
                permissions.get_current_user
            ] = _restore
            self.test_app.dependency_overrides[
                permissions.get_current_user_cookie_fallback
            ] = _restore

    def test_requires_authentication(self) -> None:
        """Test that upload endpoints reject unauthenticated."""
        from imbi.api.auth import permissions

        # Remove auth override only; keep graph + storage DI
        del self.test_app.dependency_overrides[permissions.get_current_user]

        unauth_client = testclient.TestClient(self.test_app)

        response = unauth_client.get('/organizations/org-1/uploads/')
        self.assertEqual(response.status_code, 401)

        response = unauth_client.post(
            '/organizations/org-1/uploads/',
            files={
                'file': (
                    'test.txt',
                    b'data',
                    'text/plain',
                ),
            },
        )
        self.assertEqual(response.status_code, 401)

        # Restore overrides
        async def mock_get_current_user():
            """Return test auth context."""
            return self.auth_context

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            mock_get_current_user
        )
        self.test_app.dependency_overrides[graph._inject_graph] = (
            lambda: self.mock_db
        )

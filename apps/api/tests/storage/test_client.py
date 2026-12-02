"""Tests for StorageClient with mocked S3."""

import unittest
from unittest import mock

from imbi.api.storage import client


class StorageClientOperationsTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    """Test cases for StorageClient S3 operations."""

    async def asyncSetUp(self) -> None:
        self.client = client.StorageClient()

    async def test_initialize_creates_bucket(self) -> None:
        """Test that initialize creates the bucket."""
        mock_s3 = mock.AsyncMock()
        mock_s3.head_bucket.side_effect = (
            client.botocore_exceptions.ClientError(
                {'Error': {'Code': '404'}},
                'HeadBucket',
            )
        )

        with mock.patch.object(
            self.client._session,
            'client',
            return_value=_async_ctx(mock_s3),
        ):
            await self.client.initialize()

        mock_s3.create_bucket.assert_called_once()
        await self.client.aclose()

    async def test_initialize_skips_existing_bucket(self) -> None:
        """Test that initialize skips if bucket exists."""
        mock_s3 = mock.AsyncMock()

        with mock.patch.object(
            self.client._session,
            'client',
            return_value=_async_ctx(mock_s3),
        ):
            await self.client.initialize()

        mock_s3.create_bucket.assert_not_called()
        await self.client.aclose()

    async def test_upload(self) -> None:
        """Test uploading bytes to S3."""
        mock_s3 = mock.AsyncMock()
        self.client._s3 = mock_s3

        await self.client.upload(
            'test/key',
            b'data',
            'text/plain',
        )

        mock_s3.put_object.assert_called_once_with(
            Bucket=self.client._settings.bucket,
            Key='test/key',
            Body=b'data',
            ContentType='text/plain',
        )

    async def test_download(self) -> None:
        """Test downloading bytes from S3."""
        mock_body = mock.AsyncMock()
        mock_body.read.return_value = b'file-data'
        mock_body.__aenter__.return_value = mock_body
        mock_body.__aexit__.return_value = None
        mock_s3 = mock.AsyncMock()
        mock_s3.get_object.return_value = {'Body': mock_body}
        self.client._s3 = mock_s3

        result = await self.client.download('test/key')

        self.assertEqual(result, b'file-data')

    async def test_stream(self) -> None:
        """Test reading an object from S3 in chunks."""
        mock_body = mock.AsyncMock()
        mock_body.read.side_effect = [b'ab', b'c', b'']
        mock_body.__aenter__.return_value = mock_body
        mock_s3 = mock.AsyncMock()
        mock_s3.get_object.return_value = {'Body': mock_body}
        self.client._s3 = mock_s3

        chunks = [chunk async for chunk in self.client.stream('k', 2)]

        self.assertEqual(chunks, [b'ab', b'c'])
        mock_body.read.assert_called_with(2)

    async def test_delete(self) -> None:
        """Test deleting an object from S3."""
        mock_s3 = mock.AsyncMock()
        self.client._s3 = mock_s3

        await self.client.delete('test/key')

        mock_s3.delete_object.assert_called_once_with(
            Bucket=self.client._settings.bucket,
            Key='test/key',
        )

    async def test_delete_many_batches_by_1000(self) -> None:
        mock_s3 = mock.AsyncMock()
        mock_s3.delete_objects.return_value = {}
        self.client._s3 = mock_s3
        keys = [f'k{n}' for n in range(1001)]

        await self.client.delete_many(keys)

        self.assertEqual(
            [
                len(call.kwargs['Delete']['Objects'])
                for call in mock_s3.delete_objects.await_args_list
            ],
            [1000, 1],
        )

    async def test_delete_many_raises_on_errors(self) -> None:
        mock_s3 = mock.AsyncMock()
        mock_s3.delete_objects.return_value = {'Errors': [{'Key': 'k'}]}
        self.client._s3 = mock_s3

        with self.assertRaises(RuntimeError):
            await self.client.delete_many(['k'])

    async def test_aclose(self) -> None:
        """Test that aclose resets initialization state."""
        self.client._initialized = True
        await self.client.aclose()
        self.assertFalse(self.client._initialized)
        self.assertIsNone(self.client._s3)
        self.assertIsNone(self.client._exit_stack)

    async def test_operations_require_initialization(self) -> None:
        """Operations must raise when client is not initialized."""
        with self.assertRaises(RuntimeError):
            await self.client.upload('k', b'data', 'text/plain')
        with self.assertRaises(RuntimeError):
            await self.client.download('k')
        with self.assertRaises(RuntimeError):
            await self.client.delete('k')


class _AsyncContextManager:
    """Helper to wrap a mock as an async context manager."""

    def __init__(self, value: mock.AsyncMock) -> None:
        self._value = value

    async def __aenter__(self) -> mock.AsyncMock:
        return self._value

    async def __aexit__(self, *args: object) -> None:
        pass


def _async_ctx(value: mock.AsyncMock) -> _AsyncContextManager:
    return _AsyncContextManager(value)

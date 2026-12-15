"""S3 client for object storage operations."""

import asyncio
import contextlib
import logging
import typing
from collections import abc

import aioboto3  # pyright: ignore[reportMissingTypeStubs]
from botocore import (  # pyright: ignore[reportMissingTypeStubs]
    exceptions as botocore_exceptions,
)

from imbi.api import settings

LOGGER = logging.getLogger(__name__)


class StorageClient:
    """S3 client for object storage operations.

    Uses aioboto3 for native async S3 operations. Supports both
    real AWS S3 and S3-compatible services like LocalStack.

    Lifecycle is managed by :func:`storage_hook`.

    """

    def __init__(self) -> None:
        self._settings = settings.get_storage_settings()
        self._session = aioboto3.Session(
            aws_access_key_id=self._settings.access_key or None,
            aws_secret_access_key=self._settings.secret_key or None,
            region_name=self._settings.region,
        )
        self._initialized = False
        self._lock = asyncio.Lock()
        self._exit_stack: contextlib.AsyncExitStack | None = None
        self._s3: typing.Any = None

    async def initialize(self) -> None:
        """Initialize the storage client and ensure the bucket exists.

        Raises:
            Exception: If S3 connection or bucket creation fails.

        """
        if self._initialized:
            return

        async with self._lock:
            if self._initialized:
                return

            kwargs: dict[str, typing.Any] = {}
            if self._settings.endpoint_url:
                kwargs['endpoint_url'] = self._settings.endpoint_url
            stack = contextlib.AsyncExitStack()
            await stack.__aenter__()
            try:
                self._s3 = await stack.enter_async_context(
                    self._session.client('s3', **kwargs)  # pyright: ignore[reportUnknownMemberType,reportUnknownArgumentType,reportArgumentType]
                )
            except BaseException:
                await stack.aclose()
                raise
            self._exit_stack = stack

            if self._settings.create_bucket_on_init:
                await self._ensure_bucket()

            self._initialized = True

    async def aclose(self) -> None:
        """Clean up storage client resources."""
        async with self._lock:
            if self._exit_stack is not None:
                await self._exit_stack.aclose()
            self._s3 = None
            self._exit_stack = None
            self._initialized = False
            LOGGER.debug('Storage client closed')

    async def upload(
        self,
        key: str,
        data: bytes | typing.BinaryIO,
        content_type: str,
    ) -> None:
        """Upload bytes, or a file read from its position, to S3.

        Args:
            key: S3 object key
            data: File content as bytes, or a binary file
            content_type: MIME type of the file

        """
        if self._s3 is None:
            raise RuntimeError('StorageClient not initialized')
        await self._s3.put_object(
            Bucket=self._settings.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )
        LOGGER.debug('Uploaded %s', key)

    async def download(self, key: str) -> bytes:
        """Download bytes from S3.

        Args:
            key: S3 object key

        Returns:
            File content as bytes

        """
        if self._s3 is None:
            raise RuntimeError('StorageClient not initialized')
        response = await self._s3.get_object(
            Bucket=self._settings.bucket,
            Key=key,
        )
        async with response['Body'] as body:
            data: bytes = await body.read()
        LOGGER.debug('Downloaded %s (%d bytes)', key, len(data))
        return data

    async def stream(
        self, key: str, chunk_size: int = 1024 * 1024
    ) -> typing.AsyncIterator[bytes]:
        """Yield the content of an object in chunks."""
        if self._s3 is None:
            raise RuntimeError('StorageClient not initialized')
        response = await self._s3.get_object(
            Bucket=self._settings.bucket,
            Key=key,
        )
        # ``async with`` gives the raw aiohttp response, whose ``read``
        # takes no size, so read from the botocore body itself.
        body = response['Body']
        async with body:
            while chunk := await body.read(chunk_size):
                yield chunk

    async def delete(self, key: str) -> None:
        """Delete an object from S3.

        Args:
            key: S3 object key

        """
        if self._s3 is None:
            raise RuntimeError('StorageClient not initialized')
        await self._s3.delete_object(
            Bucket=self._settings.bucket,
            Key=key,
        )
        LOGGER.debug('Deleted %s', key)

    async def delete_many(self, keys: abc.Sequence[str]) -> None:
        """Delete objects from S3, up to 1000 keys per request.

        Raises:
            RuntimeError: S3 did not delete some of the keys.

        """
        if self._s3 is None:
            raise RuntimeError('StorageClient not initialized')
        for start in range(0, len(keys), 1000):
            response = await self._s3.delete_objects(
                Bucket=self._settings.bucket,
                Delete={
                    'Objects': [
                        {'Key': key} for key in keys[start : start + 1000]
                    ],
                    'Quiet': True,
                },
            )
            if errors := response.get('Errors'):
                raise RuntimeError(f'S3 did not delete {len(errors)} keys')
        LOGGER.debug('Deleted %d objects', len(keys))

    async def _ensure_bucket(self) -> None:
        """Create the S3 bucket if it does not exist."""
        try:
            await self._s3.head_bucket(Bucket=self._settings.bucket)
            LOGGER.debug(
                'Bucket %s already exists',
                self._settings.bucket,
            )
        except botocore_exceptions.ClientError:
            params: dict[str, typing.Any] = {
                'Bucket': self._settings.bucket,
            }
            if self._settings.region and self._settings.region != 'us-east-1':
                params['CreateBucketConfiguration'] = {
                    'LocationConstraint': self._settings.region,
                }
            await self._s3.create_bucket(**params)
            LOGGER.info('Created bucket %s', self._settings.bucket)


_storage: StorageClient | None = None


def get_storage() -> StorageClient | None:
    """Return the storage client, while the storage hook holds it."""
    return _storage


@contextlib.asynccontextmanager
async def storage_hook() -> abc.AsyncGenerator[StorageClient]:
    """Initialize and manage S3 storage."""
    global _storage
    storage_client = StorageClient()
    await storage_client.initialize()
    async with contextlib.aclosing(storage_client):
        _storage = storage_client
        try:
            yield storage_client
        finally:
            _storage = None

"""FastAPI dependency injection for StorageClient."""

import typing

import fastapi

from imbi.common.lifespan import InjectLifespan

from .client import StorageClient, storage_hook


def _get_storage_client(
    context: InjectLifespan,
) -> StorageClient:
    return context.get_state(storage_hook)


InjectStorageClient = typing.Annotated[
    StorageClient, fastapi.Depends(_get_storage_client)
]
